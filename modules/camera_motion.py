"""
Camera Motion Estimation (Sparse Global Motion Compensation - GMC)
==================================================================

Estimador ligero de movimiento global de cámara (estilo BoT-SORT) basado en
flujo óptico disperso (Shi-Tomasi + Lucas-Kanade piramidal) sobre una copia
reducida en escala de grises (~1.5-2.5 ms/frame en CPU).

Sirve para:
1. Compensar el movimiento de cámara (paneos, vibración de iPad en mano, zoom)
   en los filtros de Kalman del tracker de jugadores y balón.
2. Warpear keypoints acumulados y homografías entre frames en lugar de asumir
   cámara fija.
3. Detectar cortes de escena abruptos (cambios de cámara / repeticiones).
"""

from dataclasses import dataclass, field
from typing import Optional

import cv2
import numpy as np


def _identity_affine() -> np.ndarray:
    return np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float64)


@dataclass
class CameraMotion:
    """Movimiento afín estimado entre frame t-1 y frame t (en píxeles full-res)."""

    affine_2x3: np.ndarray = field(default_factory=_identity_affine)
    translation_px: float = 0.0
    scale_change: float = 0.0
    rotation_deg: float = 0.0
    is_scene_cut: bool = False
    inlier_ratio: float = 1.0
    valid: bool = False


class CameraMotionEstimator:
    """Estima la transformación afín parcial (traslación + rotación + escala) de la cámara."""

    def __init__(
        self,
        downscale_width: int = 320,
        max_corners: int = 200,
        quality_level: float = 0.01,
        min_distance: int = 8,
        ransac_reproj_thresh: float = 3.0,
        scene_cut_shift_frac: float = 0.25,
        scene_cut_min_inliers: int = 8,
    ):
        self.downscale_width = downscale_width
        self.max_corners = max_corners
        self.quality_level = quality_level
        self.min_distance = min_distance
        self.ransac_reproj_thresh = ransac_reproj_thresh
        self.scene_cut_shift_frac = scene_cut_shift_frac
        self.scene_cut_min_inliers = scene_cut_min_inliers

        self.prev_gray: Optional[np.ndarray] = None
        self.prev_shape: Optional[tuple[int, int]] = None

    def reset(self) -> None:
        self.prev_gray = None
        self.prev_shape = None

    def _to_small_gray(self, frame_bgr: np.ndarray) -> tuple[np.ndarray, float, float]:
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY) if frame_bgr.ndim == 3 else frame_bgr
        h, w = gray.shape[:2]
        if w > self.downscale_width:
            scale = self.downscale_width / float(w)
            small_w = self.downscale_width
            small_h = max(1, int(round(h * scale)))
            small_gray = cv2.resize(gray, (small_w, small_h), interpolation=cv2.INTER_AREA)
            sx = w / float(small_w)
            sy = h / float(small_h)
        else:
            small_gray = gray
            sx = 1.0
            sy = 1.0
        return small_gray, sx, sy

    def estimate(
        self,
        frame_bgr: np.ndarray,
        exclude_bboxes: Optional[np.ndarray] = None,
    ) -> CameraMotion:
        """Estima el movimiento de cámara desde el frame anterior hasta `frame_bgr`.

        Args:
            frame_bgr: Frame actual en formato BGR (o escala de grises).
            exclude_bboxes: Array Nx4 `[x1, y1, x2, y2]` de objetos móviles
                (jugadores, balón, árbitro) a enmascarar para no sesgar el fondo.
        """
        h, w = frame_bgr.shape[:2]
        curr_gray, sx, sy = self._to_small_gray(frame_bgr)
        small_h, small_w = curr_gray.shape[:2]

        if self.prev_gray is None or self.prev_shape != (h, w):
            was_initialized = self.prev_gray is not None
            self.prev_gray = curr_gray
            self.prev_shape = (h, w)
            return CameraMotion(is_scene_cut=was_initialized, valid=False)

        # Máscara de fondo: excluir bounding boxes de objetos móviles (+10% margen)
        mask = np.full((small_h, small_w), 255, dtype=np.uint8)
        if exclude_bboxes is not None and len(exclude_bboxes) > 0:
            boxes = np.asarray(exclude_bboxes, dtype=np.float64)
            if boxes.ndim == 2 and boxes.shape[1] >= 4:
                for b in boxes:
                    bw = b[2] - b[0]
                    bh = b[3] - b[1]
                    if bw <= 0 or bh <= 0:
                        continue
                    pad_x = 0.10 * bw
                    pad_y = 0.10 * bh
                    x1 = max(0, int(np.floor((b[0] - pad_x) / sx)))
                    y1 = max(0, int(np.floor((b[1] - pad_y) / sy)))
                    x2 = min(small_w, int(np.ceil((b[2] + pad_x) / sx)))
                    y2 = min(small_h, int(np.ceil((b[3] + pad_y) / sy)))
                    if x2 > x1 and y2 > y1:
                        mask[y1:y2, x1:x2] = 0
                if np.count_nonzero(mask) < 0.20 * mask.size:
                    mask.fill(255)

        prev_pts = cv2.goodFeaturesToTrack(
            self.prev_gray,
            maxCorners=self.max_corners,
            qualityLevel=self.quality_level,
            minDistance=self.min_distance,
            mask=mask,
        )

        mean_diff = float(np.mean(cv2.absdiff(self.prev_gray, curr_gray)))

        if prev_pts is None or len(prev_pts) < 6:
            self.prev_gray = curr_gray
            self.prev_shape = (h, w)
            return CameraMotion(is_scene_cut=False, inlier_ratio=0.0, valid=False)

        curr_pts, status, _ = cv2.calcOpticalFlowPyrLK(
            self.prev_gray,
            curr_gray,
            prev_pts,
            None,
            winSize=(15, 15),
            maxLevel=2,
        )

        if curr_pts is None or status is None:
            self.prev_gray = curr_gray
            self.prev_shape = (h, w)
            is_cut = len(prev_pts) >= 25 and mean_diff > 35.0
            return CameraMotion(is_scene_cut=is_cut, inlier_ratio=0.0, valid=False)

        good_mask = status.reshape(-1) == 1
        p0 = prev_pts[good_mask].reshape(-1, 2)
        p1 = curr_pts[good_mask].reshape(-1, 2)

        if len(p0) < 6:
            self.prev_gray = curr_gray
            self.prev_shape = (h, w)
            is_cut = len(prev_pts) >= 25 and mean_diff > 35.0
            return CameraMotion(is_scene_cut=is_cut, inlier_ratio=0.0, valid=False)

        M_small, inliers = cv2.estimateAffinePartial2D(
            p0,
            p1,
            method=cv2.RANSAC,
            ransacReprojThreshold=self.ransac_reproj_thresh,
            maxIters=500,
            confidence=0.99,
        )

        if M_small is None or not np.isfinite(M_small).all():
            self.prev_gray = curr_gray
            self.prev_shape = (h, w)
            is_cut = len(prev_pts) >= 25 and mean_diff > 35.0
            return CameraMotion(is_scene_cut=is_cut, inlier_ratio=0.0, valid=False)

        # Reescalar matriz afín de coordenadas reducidas a resolución completa
        M_full = M_small.astype(np.float64).copy()
        M_full[0, 1] *= sx / sy
        M_full[1, 0] *= sy / sx
        M_full[0, 2] *= sx
        M_full[1, 2] *= sy

        center = np.array([w / 2.0, h / 2.0, 1.0], dtype=np.float64)
        warped_center = M_full @ center
        translation_px = float(np.linalg.norm(warped_center - center[:2]))
        scale = float(np.hypot(M_full[0, 0], M_full[1, 0]))
        scale_change = abs(scale - 1.0)
        rotation_deg = float(np.degrees(np.arctan2(M_full[1, 0], M_full[0, 0])))

        num_inliers = int(inliers.sum()) if inliers is not None else 0
        inlier_ratio = num_inliers / float(max(1, len(p0)))
        diag = float(np.hypot(w, h))

        is_scene_cut = (
            (
                len(prev_pts) >= 25
                and (num_inliers < self.scene_cut_min_inliers or inlier_ratio < 0.15)
                and mean_diff > 25.0
            )
            or (translation_px > self.scene_cut_shift_frac * diag)
            or (scale_change > 0.35)
        )

        self.prev_gray = curr_gray
        self.prev_shape = (h, w)

        if is_scene_cut or num_inliers < 4 or not np.isfinite(M_full).all():
            return CameraMotion(
                is_scene_cut=is_scene_cut,
                inlier_ratio=inlier_ratio,
                valid=False,
            )

        return CameraMotion(
            affine_2x3=M_full,
            translation_px=translation_px,
            scale_change=scale_change,
            rotation_deg=rotation_deg,
            is_scene_cut=False,
            inlier_ratio=inlier_ratio,
            valid=True,
        )


def warp_points(points_xy: np.ndarray, affine_2x3: np.ndarray) -> np.ndarray:
    """Aplica una transformación afín 2x3 a un punto `(2,)` o lista `(N, 2)`."""
    pts = np.asarray(points_xy, dtype=np.float64)
    M = np.asarray(affine_2x3, dtype=np.float64)
    single = pts.ndim == 1
    if single:
        pts = pts.reshape(1, 2)
    if len(pts) == 0:
        return pts.copy()
    warped = pts @ M[:, :2].T + M[:, 2]
    return warped[0] if single else warped


def warp_bboxes(bboxes_xyxy: np.ndarray, affine_2x3: np.ndarray) -> np.ndarray:
    """Warpea cajas `[x1, y1, x2, y2]` moviendo el centro y escalando `(w, h)`.

    Evita inflar artificialmente los bounding boxes axis-aligned cuando hay
    rotación (típico de grabaciones con iPad en mano).
    """
    boxes = np.asarray(bboxes_xyxy, dtype=np.float64)
    M = np.asarray(affine_2x3, dtype=np.float64)
    single = boxes.ndim == 1
    if single:
        boxes = boxes.reshape(1, 4)
    if len(boxes) == 0:
        return boxes.copy()

    cx = (boxes[:, 0] + boxes[:, 2]) * 0.5
    cy = (boxes[:, 1] + boxes[:, 3]) * 0.5
    w = boxes[:, 2] - boxes[:, 0]
    h = boxes[:, 3] - boxes[:, 1]

    centers_warped = warp_points(np.column_stack([cx, cy]), M)
    scale = float(np.hypot(M[0, 0], M[1, 0]))
    nw = w * scale
    nh = h * scale

    out = np.column_stack([
        centers_warped[:, 0] - nw * 0.5,
        centers_warped[:, 1] - nh * 0.5,
        centers_warped[:, 0] + nw * 0.5,
        centers_warped[:, 1] + nh * 0.5,
    ])
    return out[0] if single else out


def compose_homography_with_motion(
    H_prev: np.ndarray,
    affine_prev_to_curr: np.ndarray,
) -> Optional[np.ndarray]:
    """Propaga una homografía imagen→campo desde `t-1` a `t` usando GMC `t-1 → t`.

    Si `p_curr = A · p_prev` y `x_field = H_prev · p_prev`, entonces
    `x_field = H_prev · A⁻¹ · p_curr`.
    """
    if H_prev is None or affine_prev_to_curr is None:
        return None
    H = np.asarray(H_prev, dtype=np.float64)
    M = np.asarray(affine_prev_to_curr, dtype=np.float64)
    if H.shape != (3, 3) or M.shape != (2, 3):
        return None
    A = np.vstack([M, [0.0, 0.0, 1.0]])
    det_a = float(np.linalg.det(A))
    if not np.isfinite(det_a) or abs(det_a) < 1e-9:
        return None
    try:
        H_new = H @ np.linalg.inv(A)
    except np.linalg.LinAlgError:
        return None
    if not np.isfinite(H_new).all() or abs(H_new[2, 2]) < 1e-12:
        return None
    return H_new / H_new[2, 2]
