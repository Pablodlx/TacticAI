"""
ReID Tracker v2 — Tracking multi-objeto estilo BoT-SORT / ByteTrack + GMC + ReID
================================================================================

Combina:
1. Filtro de Kalman 8D ([cx, cy, w, h, vx, vy, vw, vh]) con compensación de
   movimiento global de cámara (GMC) para sobrevivir a paneos rápidos y
   vibraciones de iPad en mano.
2. Asociación óptima 1-a-1 mediante algoritmo Húngaro
   (`scipy.optimize.linear_sum_assignment`) en tres etapas:
   - Etapa 1: detecciones de alta confianza ↔ tracks activos (IoU + apariencia).
   - Etapa 2 (ByteTrack): detecciones de baja confianza ↔ tracks activos no
     asociados (solo IoU, sin contaminar apariencia en oclusiones).
   - Etapa 3: detecciones de alta confianza aún libres ↔ tracks perdidos
     (recuperación Re-ID de larga duración por apariencia).
3. Descriptor espacial ligero de color (3 franjas torso-alto / torso-bajo /
   pantalón) en LAB/HSV (<0.1 ms/jugador) + extractor profundo ResNet18
   selectivo/con throttling y soporte FP16 en GPU.
4. Envejecimiento por fotogramas (no reloj de pared) y manejo de cortes de escena.
"""

from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import time

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment
import torch
import torch.nn as nn

from modules.camera_motion import CameraMotionEstimator


class _TrackKalman:
    """Filtro de Kalman 8D de velocidad constante para `[cx, cy, w, h, vx, vy, vw, vh]`."""

    def __init__(self, bbox_xyxy: np.ndarray):
        b = np.asarray(bbox_xyxy, dtype=np.float64)
        w = max(4.0, b[2] - b[0])
        h = max(4.0, b[3] - b[1])
        cx = (b[0] + b[2]) * 0.5
        cy = (b[1] + b[3]) * 0.5

        self.x = np.array([cx, cy, w, h, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
        self.P = np.diag([25.0, 25.0, 25.0, 25.0, 400.0, 400.0, 100.0, 100.0]).astype(np.float64)
        self._H = np.zeros((4, 8), dtype=np.float64)
        self._H[:4, :4] = np.eye(4, dtype=np.float64)

    def apply_camera_motion(self, affine_2x3: np.ndarray) -> None:
        """Transforma posición, escala y velocidad al sistema de coordenadas del frame actual."""
        M = np.asarray(affine_2x3, dtype=np.float64)
        R = M[:, :2]
        t = M[:, 2]
        scale = max(0.2, float(np.hypot(R[0, 0], R[1, 0])))

        self.x[:2] = R @ self.x[:2] + t
        self.x[2] = max(4.0, self.x[2] * scale)
        self.x[3] = max(4.0, self.x[3] * scale)
        self.x[4:6] = R @ self.x[4:6]
        self.x[6:8] *= scale

    def predict(self, dt: float = 1.0) -> np.ndarray:
        F = np.eye(8, dtype=np.float64)
        F[0, 4] = dt
        F[1, 5] = dt
        F[2, 6] = dt
        F[3, 7] = dt

        h_ref = max(20.0, float(self.x[3]))
        pos_q = (0.05 * h_ref) ** 2
        size_q = (0.03 * h_ref) ** 2
        vel_q = (0.08 * h_ref) ** 2
        svel_q = (0.02 * h_ref) ** 2
        Q = np.diag([pos_q, pos_q, size_q, size_q, vel_q, vel_q, svel_q, svel_q])

        self.x = F @ self.x
        self.x[2] = max(4.0, self.x[2])
        self.x[3] = max(4.0, self.x[3])
        self.P = F @ self.P @ F.T + Q
        return self.bbox

    def update(self, bbox_xyxy: np.ndarray) -> None:
        b = np.asarray(bbox_xyxy, dtype=np.float64)
        w = max(4.0, b[2] - b[0])
        h = max(4.0, b[3] - b[1])
        cx = (b[0] + b[2]) * 0.5
        cy = (b[1] + b[3]) * 0.5
        z = np.array([cx, cy, w, h], dtype=np.float64)

        pos_r = max(4.0, (0.04 * h) ** 2)
        size_r = max(9.0, (0.06 * h) ** 2)
        R = np.diag([pos_r, pos_r, size_r, size_r])

        y = z - self._H @ self.x
        S = self._H @ self.P @ self._H.T + R
        K = self.P @ self._H.T @ np.linalg.inv(S)
        self.x = self.x + K @ y
        self.x[2] = max(4.0, self.x[2])
        self.x[3] = max(4.0, self.x[3])
        I_KH = np.eye(8, dtype=np.float64) - K @ self._H
        self.P = I_KH @ self.P

    @property
    def bbox(self) -> np.ndarray:
        cx, cy, w, h = self.x[:4]
        return np.array([cx - w * 0.5, cy - h * 0.5, cx + w * 0.5, cy + h * 0.5], dtype=np.float64)


def _extract_color_descriptor(image: np.ndarray, bbox: np.ndarray) -> np.ndarray:
    """Descriptor espacial rápido de 3 franjas (torso alto, torso bajo, pantalón).

    Usa histogramas de crominancia LAB (a*, b*, 8 bins cada uno) por franja →
    vector L2-normalizado de 48 dimensiones (<0.1 ms/jugador en CPU).
    """
    h_img, w_img = image.shape[:2]
    x1, y1, x2, y2 = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
    x1 = max(0, min(w_img - 1, x1))
    y1 = max(0, min(h_img - 1, y1))
    x2 = max(x1 + 1, min(w_img, x2))
    y2 = max(y1 + 1, min(h_img, y2))

    crop = image[y1:y2, x1:x2]
    if crop.size == 0 or crop.shape[0] < 3 or crop.shape[1] < 2:
        return np.zeros(48, dtype=np.float32)

    ch, cw = crop.shape[:2]
    mx0 = int(cw * 0.20)
    mx1 = max(mx0 + 1, int(cw * 0.80))
    strips = [
        (0.15, 0.40),
        (0.40, 0.65),
        (0.65, 0.85),
    ]
    lab = cv2.cvtColor(crop[:, mx0:mx1], cv2.COLOR_BGR2LAB)
    parts: List[np.ndarray] = []
    for f0, f1 in strips:
        r0 = max(0, min(ch - 1, int(ch * f0)))
        r1 = max(r0 + 1, min(ch, int(ch * f1)))
        strip = lab[r0:r1]
        h_a = cv2.calcHist([strip], [1], None, [8], [0, 256]).reshape(-1)
        h_b = cv2.calcHist([strip], [2], None, [8], [0, 256]).reshape(-1)
        parts.append(h_a)
        parts.append(h_b)

    vec = np.concatenate(parts).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    if norm > 1e-6:
        vec /= norm
    return vec


def _compute_iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    """Matriz IoU vectorizada de forma `(len(boxes_a), len(boxes_b))`."""
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float64)

    a = np.asarray(boxes_a, dtype=np.float64)
    b = np.asarray(boxes_b, dtype=np.float64)

    ix1 = np.maximum(a[:, None, 0], b[None, :, 0])
    iy1 = np.maximum(a[:, None, 1], b[None, :, 1])
    ix2 = np.minimum(a[:, None, 2], b[None, :, 2])
    iy2 = np.minimum(a[:, None, 3], b[None, :, 3])

    iw = np.maximum(0.0, ix2 - ix1)
    ih = np.maximum(0.0, iy2 - iy1)
    inter = iw * ih

    area_a = np.maximum(0.0, a[:, 2] - a[:, 0]) * np.maximum(0.0, a[:, 3] - a[:, 1])
    area_b = np.maximum(0.0, b[:, 2] - b[:, 0]) * np.maximum(0.0, b[:, 3] - b[:, 1])
    union = area_a[:, None] + area_b[None, :] - inter
    return inter / (union + 1e-6)


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 1e-6 else arr


@dataclass
class TrackState:
    """Estado de un track individual."""

    track_id: int
    last_seen: float
    last_bbox: np.ndarray
    feature_history: deque  # Últimas N features para matching robusto
    trajectory: deque  # Últimas posiciones
    team_id: int = -1  # 0=local, 1=visitante, -1=árbitro/desconocido
    color_signature: np.ndarray = None
    original_class: int = 0  # Clase YOLO (0=player, 2=referee, 3=goalkeeper)
    kalman: Optional[_TrackKalman] = None
    last_seen_frame: int = 0
    time_since_update: int = 0
    hits: int = 1
    ema_feature: Optional[np.ndarray] = None
    color_descriptor: Optional[np.ndarray] = None
    last_reid_frame: int = -999


class OSNetFeatureExtractor(nn.Module):
    """
    Feature Extractor ligero basado en ResNet18 con fallback seguro sin red
    y soporte FP16 en CUDA.
    """

    def __init__(self, pretrained: bool = True, use_half: bool = False):
        super().__init__()
        from torchvision.models import resnet18, ResNet18_Weights

        backbone = None
        if pretrained:
            try:
                backbone = resnet18(weights=ResNet18_Weights.DEFAULT)
            except Exception as exc:
                print(f"⚠ No se pudieron descargar pesos ResNet18 ({exc}); usando sin preentrenar")
                backbone = resnet18(weights=None)
        else:
            backbone = resnet18(weights=None)

        self.backbone = nn.Sequential(*list(backbone.children())[:-1])
        self.feature_dim = 512
        self.use_half = use_half
        self.eval()

    def forward(self, x):
        features = self.backbone(x)
        features = features.view(features.size(0), -1)
        features = torch.nn.functional.normalize(features, p=2, dim=1)
        return features


class ReIDTracker:
    """
    Tracker multi-objeto avanzado estilo BoT-SORT / ByteTrack + GMC + ReID.
    Mantiene la interfaz pública compatible con versiones anteriores.
    """

    def __init__(
        self,
        max_age: int = 30,
        max_lost_time: float = 120.0,
        feature_buffer_size: int = 20,
        similarity_threshold: float = 0.55,
        fps: float = 30.0,
        high_conf_thresh: float = 0.30,
        low_conf_thresh: float = 0.12,
        iou_weight: float = 0.60,
        use_reid_backbone: bool = True,
        reid_every_n: int = 5,
        use_gmc: bool = True,
        ema_alpha: float = 0.15,
    ):
        self.max_age = max_age
        self.max_lost_time = max_lost_time
        self.fps = float(fps) if fps and fps > 0 else 30.0
        self.max_lost_frames = max(1, int(round(max_lost_time * self.fps)))
        self.feature_buffer_size = feature_buffer_size
        self.similarity_threshold = similarity_threshold
        self.high_conf_thresh = high_conf_thresh
        self.low_conf_thresh = low_conf_thresh
        self.iou_weight = iou_weight
        self.use_reid_backbone = use_reid_backbone
        self.reid_every_n = max(1, int(reid_every_n))
        self.use_gmc = use_gmc
        self.ema_alpha = ema_alpha

        # Estado del tracker
        self.active_tracks: Dict[int, TrackState] = {}
        self.lost_tracks: Dict[int, TrackState] = {}
        self.next_track_id = 1
        self.frame_count = 0

        # Estimador GMC interno (solo se usa si el llamador no aporta camera_affine)
        self.gmc = CameraMotionEstimator() if use_gmc else None

        # Feature extractor profundo (opcional)
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.use_half = self.device.type == "cuda"
        self.feature_extractor: Optional[OSNetFeatureExtractor] = None
        if use_reid_backbone:
            try:
                extractor = OSNetFeatureExtractor(pretrained=True, use_half=self.use_half).to(self.device)
                if self.use_half:
                    extractor = extractor.half()
                extractor.eval()
                self.feature_extractor = extractor
            except Exception as exc:
                print(f"⚠ ReID backbone desactivado ({exc}); usando descriptor espacial de color")
                self.feature_extractor = None

        # Hook externo opcional (compatibilidad con app.py)
        self.team_classifier = None

        # Constantes ImageNet para normalización vectorizada (sin PIL)
        self._img_mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 1, 3)
        self._img_std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 1, 3)

        # Compatibilidad con atributos antiguos
        self.team_signatures = []
        self.team_update_alpha = 0.2
        self.team_init_buffer = []
        self.team_initialized = False
        self.team_init_samples = 40
        self.team_distance_threshold = 25.0
        self.team_min_chroma = 8.0
        self.team_min_bbox_area_ratio = 0.002
        self.team_confirm_samples = 3

        mode = "ResNet18+Color" if self.feature_extractor is not None else "ColorDescriptor"
        print(f"✓ ReID Tracker v2 (BoT-SORT/ByteTrack + Hungarian, {mode}) en {self.device}")

    def extract_features(self, image: np.ndarray, bboxes: np.ndarray) -> np.ndarray:
        """Extrae embeddings normalizados de múltiples bboxes de forma vectorizada."""
        if len(bboxes) == 0:
            return np.array([], dtype=np.float32)

        if self.feature_extractor is None:
            return np.vstack([_extract_color_descriptor(image, b) for b in bboxes]).astype(np.float32)

        h, w = image.shape[:2]
        batch_np = np.zeros((len(bboxes), 3, 256, 128), dtype=np.float32)
        valid_any = False

        for idx, bbox in enumerate(bboxes):
            x1, y1, x2, y2 = map(int, bbox)
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            if x2 <= x1 or y2 <= y1:
                continue
            crop = image[y1:y2, x1:x2]
            if crop.size == 0:
                continue
            crop_rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
            resized = cv2.resize(crop_rgb, (128, 256), interpolation=cv2.INTER_LINEAR)
            normed = (resized.astype(np.float32) / 255.0 - self._img_mean) / self._img_std
            batch_np[idx] = np.transpose(normed, (2, 0, 1))
            valid_any = True

        if not valid_any:
            return np.zeros((len(bboxes), self.feature_extractor.feature_dim), dtype=np.float32)

        batch_t = torch.from_numpy(batch_np).to(self.device)
        if self.use_half:
            batch_t = batch_t.half()
        with torch.no_grad():
            features = self.feature_extractor(batch_t)
        return features.float().cpu().numpy()

    def compute_color_signature(self, image: np.ndarray, bbox: np.ndarray) -> np.ndarray:
        """Firma mediana LAB del centro del bbox."""
        h_img, w_img = image.shape[:2]
        x1, y1, x2, y2 = map(int, bbox)
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w_img - 1, x2), min(h_img - 1, y2)
        if x2 <= x1 or y2 <= y1:
            return np.array([0.0, 0.0, 0.0], dtype=np.float32)
        crop = image[y1:y2, x1:x2]
        if crop.size == 0:
            return np.array([0.0, 0.0, 0.0], dtype=np.float32)
        ch, cw = crop.shape[:2]
        mh, mw = int(ch * 0.2), int(cw * 0.2)
        core = crop[mh:ch - mh or ch, mw:cw - mw or cw]
        if core.size == 0:
            core = crop
        lab = cv2.cvtColor(core, cv2.COLOR_BGR2LAB)
        return np.array(
            [np.median(lab[:, :, 0]), np.median(lab[:, :, 1]), np.median(lab[:, :, 2])],
            dtype=np.float32,
        )

    def compute_similarity(self, feat1: np.ndarray, feat2: np.ndarray) -> float:
        """Similitud coseno entre dos embeddings."""
        if feat1 is None or feat2 is None:
            return 0.0
        n1 = float(np.linalg.norm(feat1))
        n2 = float(np.linalg.norm(feat2))
        if n1 < 1e-6 or n2 < 1e-6:
            return 0.0
        return float(np.dot(feat1, feat2) / (n1 * n2))

    def _appearance_similarity(
        self,
        det_color: np.ndarray,
        det_deep: Optional[np.ndarray],
        track: TrackState,
    ) -> float:
        color_sim = self.compute_similarity(det_color, track.color_descriptor)
        if det_deep is not None and track.ema_feature is not None:
            deep_sim = self.compute_similarity(det_deep, track.ema_feature)
            return 0.65 * deep_sim + 0.35 * color_sim
        return color_sim

    def _update_ema(self, current: Optional[np.ndarray], new_vec: Optional[np.ndarray]) -> Optional[np.ndarray]:
        if new_vec is None:
            return current
        norm_new = float(np.linalg.norm(new_vec))
        if norm_new < 1e-6:
            return current
        vec = _l2_normalize(new_vec)
        if current is None or float(np.linalg.norm(current)) < 1e-6:
            return vec
        blended = (1.0 - self.ema_alpha) * current + self.ema_alpha * vec
        return _l2_normalize(blended)

    def _notify_external_classifier(self, track: TrackState, bbox: np.ndarray, image: np.ndarray, cls_id: int) -> None:
        if self.team_classifier is None:
            return
        try:
            self.team_classifier.add_detection(track.track_id, bbox, image, class_id=cls_id)
            team_assigned = self.team_classifier.get_team(track.track_id)
            if team_assigned != -1:
                track.team_id = team_assigned
        except Exception:
            pass

    def _prune_lost_tracks(self) -> None:
        expired = [
            tid for tid, t in self.lost_tracks.items()
            if (self.frame_count - t.last_seen_frame) > self.max_lost_frames
        ]
        for tid in expired:
            del self.lost_tracks[tid]

    def update(
        self,
        image: np.ndarray,
        detections: np.ndarray,
        scores: np.ndarray,
        classes: np.ndarray,
        camera_affine: Optional[np.ndarray] = None,
        frame_idx: Optional[int] = None,
        is_scene_cut: bool = False,
    ) -> List[Tuple[int, np.ndarray, int]]:
        """
        Actualiza el tracker con las detecciones de un frame.

        Returns:
            Lista de `(track_id, bbox_xyxy, class_id)` para los tracks detectados.
        """
        current_time = time.time()
        prev_frame = self.frame_count
        self.frame_count = int(frame_idx) if frame_idx is not None else (self.frame_count + 1)
        dt_frames = max(1.0, float(self.frame_count - prev_frame)) if self.active_tracks else 1.0

        detections = np.asarray(detections, dtype=np.float64)
        scores = np.asarray(scores, dtype=np.float64)
        classes = np.asarray(classes, dtype=int)
        if detections.size == 0:
            detections = np.empty((0, 4), dtype=np.float64)

        # Separar jugadores/árbitros/porteros del balón
        player_mask = (classes == 0) | (classes == 2) | (classes == 3)
        player_dets = detections[player_mask]
        player_scores = scores[player_mask]
        player_classes = classes[player_mask]

        # GMC interno si el llamador no ha proporcionado matriz de cámara
        if camera_affine is None and self.gmc is not None:
            cam = self.gmc.estimate(image, exclude_bboxes=player_dets if len(player_dets) else None)
            if cam.valid:
                camera_affine = cam.affine_2x3
            if cam.is_scene_cut:
                is_scene_cut = True

        # Corte de escena: pasar tracks activos a perdidos para no arrastrar IoU
        if is_scene_cut:
            for tid in list(self.active_tracks.keys()):
                self.lost_tracks[tid] = self.active_tracks.pop(tid)

        # Paso B: Compensar cámara y predecir Kalman en todos los tracks activos
        active_ids = list(self.active_tracks.keys())
        pred_boxes = []
        for tid in active_ids:
            track = self.active_tracks[tid]
            if track.kalman is None:
                track.kalman = _TrackKalman(track.last_bbox)
            if camera_affine is not None:
                track.kalman.apply_camera_motion(camera_affine)
            pred_boxes.append(track.kalman.predict(dt_frames))
            track.time_since_update = self.frame_count - track.last_seen_frame
        pred_boxes_arr = np.array(pred_boxes, dtype=np.float64) if pred_boxes else np.empty((0, 4), dtype=np.float64)

        # Paso C: Separar alta y baja confianza (ByteTrack)
        high_idx = np.where(player_scores >= self.high_conf_thresh)[0]
        low_idx = np.where(
            (player_scores >= self.low_conf_thresh) & (player_scores < self.high_conf_thresh)
        )[0]

        high_dets = player_dets[high_idx]
        high_classes = player_classes[high_idx]
        low_dets = player_dets[low_idx]

        # Descriptores de color rápidos para todas las detecciones de alta confianza
        high_colors = [_extract_color_descriptor(image, b) for b in high_dets]
        high_deep: List[Optional[np.ndarray]] = [None] * len(high_dets)

        matched_active_ids = set()
        unmatched_high_indices = list(range(len(high_dets)))
        results: List[Tuple[int, np.ndarray, int]] = []

        # Paso D: Etapa 1 — Alta confianza ↔ Tracks activos (Húngaro IoU + Apariencia)
        if len(high_dets) > 0 and len(active_ids) > 0:
            iou_mat = _compute_iou_matrix(high_dets, pred_boxes_arr)

            # Extracción profunda selectiva: solo si hay solapamiento ambiguo,
            # IoU bajo o toca refresco periódico por throttling.
            if self.feature_extractor is not None:
                need_deep = []
                for di in range(len(high_dets)):
                    overlaps = int(np.sum(iou_mat[di] > 0.10))
                    best_ti = int(np.argmax(iou_mat[di]))
                    max_iou = float(iou_mat[di, best_ti])
                    track_stale = (
                        self.frame_count - self.active_tracks[active_ids[best_ti]].last_reid_frame
                        >= self.reid_every_n
                    )
                    if overlaps >= 2 or max_iou < 0.45 or track_stale:
                        need_deep.append(di)
                if need_deep:
                    deep_feats = self.extract_features(image, high_dets[need_deep])
                    for k, di in enumerate(need_deep):
                        high_deep[di] = deep_feats[k]

            cost = np.full((len(high_dets), len(active_ids)), 1e5, dtype=np.float64)
            for di in range(len(high_dets)):
                det_b = high_dets[di]
                det_c = self._bbox_center(det_b)
                det_h = max(10.0, float(det_b[3] - det_b[1]))
                det_cls = int(high_classes[di])
                for ti, tid in enumerate(active_ids):
                    track = self.active_tracks[tid]
                    iou = float(iou_mat[di, ti])
                    app_sim = self._appearance_similarity(high_colors[di], high_deep[di], track)

                    # Gating para descartar parejas físicamente imposibles
                    trk_b = pred_boxes_arr[ti]
                    trk_c = self._bbox_center(trk_b)
                    trk_h = max(10.0, float(trk_b[3] - trk_b[1]))
                    center_dist = float(np.linalg.norm(det_c - trk_c))
                    if iou < 0.05 and (app_sim < 0.72 or center_dist > 3.0 * max(det_h, trk_h)):
                        continue

                    pair_cost = (
                        self.iou_weight * (1.0 - iou)
                        + (1.0 - self.iou_weight) * (1.0 - float(np.clip(app_sim, 0.0, 1.0)))
                    )
                    if det_cls != track.original_class:
                        pair_cost += 0.35
                    cost[di, ti] = pair_cost

            row_ind, col_ind = linear_sum_assignment(cost)
            matched_det_set = set()
            for r, c in zip(row_ind, col_ind):
                if cost[r, c] >= 0.72:
                    continue
                tid = active_ids[c]
                track = self.active_tracks[tid]
                bbox = high_dets[r]
                cls_id = int(high_classes[r])

                track.kalman.update(bbox)
                track.last_bbox = bbox.copy()
                track.last_seen = current_time
                track.last_seen_frame = self.frame_count
                track.time_since_update = 0
                track.hits += 1
                track.original_class = cls_id
                track.trajectory.append(self._bbox_center(bbox))
                track.color_descriptor = self._update_ema(track.color_descriptor, high_colors[r])
                if high_deep[r] is not None:
                    track.ema_feature = self._update_ema(track.ema_feature, high_deep[r])
                    track.feature_history.append(high_deep[r])
                    track.last_reid_frame = self.frame_count
                else:
                    track.feature_history.append(high_colors[r])

                self._notify_external_classifier(track, bbox, image, cls_id)
                matched_active_ids.add(tid)
                matched_det_set.add(r)
                results.append((tid, bbox, cls_id))

            unmatched_high_indices = [i for i in range(len(high_dets)) if i not in matched_det_set]

        # Paso E: Etapa 2 (ByteTrack) — Baja confianza ↔ Tracks activos libres (solo IoU)
        rem_active_ids = [
            tid for tid in active_ids
            if tid not in matched_active_ids and self.active_tracks[tid].time_since_update <= 5
        ]
        if len(low_dets) > 0 and len(rem_active_ids) > 0:
            rem_indices = [active_ids.index(tid) for tid in rem_active_ids]
            rem_pred_boxes = pred_boxes_arr[rem_indices]
            iou_low = _compute_iou_matrix(low_dets, rem_pred_boxes)
            cost_low = 1.0 - iou_low
            row_ind, col_ind = linear_sum_assignment(cost_low)
            for r, c in zip(row_ind, col_ind):
                if iou_low[r, c] < 0.20:
                    continue
                tid = rem_active_ids[c]
                track = self.active_tracks[tid]
                bbox = low_dets[r]
                # No actualizar apariencia en baja confianza (evita contaminar con el oclusor)
                track.kalman.update(bbox)
                track.last_bbox = bbox.copy()
                track.last_seen = current_time
                track.last_seen_frame = self.frame_count
                track.time_since_update = 0
                track.hits += 1
                track.trajectory.append(self._bbox_center(bbox))

                matched_active_ids.add(tid)
                results.append((tid, bbox, track.original_class))

        # Paso F: Etapa 3 — Recuperación Re-ID de larga duración con lost_tracks
        self._prune_lost_tracks()
        if unmatched_high_indices and self.lost_tracks:
            if self.feature_extractor is not None:
                missing_deep = [di for di in unmatched_high_indices if high_deep[di] is None]
                if missing_deep:
                    deep_feats = self.extract_features(image, high_dets[missing_deep])
                    for k, di in enumerate(missing_deep):
                        high_deep[di] = deep_feats[k]

            lost_ids = list(self.lost_tracks.keys())
            sim_mat = np.full((len(unmatched_high_indices), len(lost_ids)), -1.0, dtype=np.float64)
            for ri, di in enumerate(unmatched_high_indices):
                det_cls = int(high_classes[di])
                for ci, tid in enumerate(lost_ids):
                    track = self.lost_tracks[tid]
                    if det_cls != track.original_class:
                        continue
                    sim_mat[ri, ci] = self._appearance_similarity(high_colors[di], high_deep[di], track)

            cost_lost = 1.0 - np.clip(sim_mat, -1.0, 1.0)
            row_ind, col_ind = linear_sum_assignment(cost_lost)
            recovered_det_indices = set()
            for r, c in zip(row_ind, col_ind):
                if sim_mat[r, c] < self.similarity_threshold:
                    continue
                di = unmatched_high_indices[r]
                tid = lost_ids[c]
                track = self.lost_tracks.pop(tid)
                bbox = high_dets[di]
                cls_id = int(high_classes[di])

                track.kalman = _TrackKalman(bbox)
                track.last_bbox = bbox.copy()
                track.last_seen = current_time
                track.last_seen_frame = self.frame_count
                track.time_since_update = 0
                track.hits += 1
                track.original_class = cls_id
                track.trajectory.append(self._bbox_center(bbox))
                track.color_descriptor = self._update_ema(track.color_descriptor, high_colors[di])
                if high_deep[di] is not None:
                    track.ema_feature = self._update_ema(track.ema_feature, high_deep[di])
                    track.feature_history.append(high_deep[di])
                    track.last_reid_frame = self.frame_count
                else:
                    track.feature_history.append(high_colors[di])

                self.active_tracks[tid] = track
                self._notify_external_classifier(track, bbox, image, cls_id)
                matched_active_ids.add(tid)
                recovered_det_indices.add(di)
                results.append((tid, bbox, cls_id))

            unmatched_high_indices = [di for di in unmatched_high_indices if di not in recovered_det_indices]

        # Paso G: Etapa 4 — Nuevos tracks solo para detecciones de alta confianza sin asignar
        if unmatched_high_indices:
            if self.feature_extractor is not None:
                missing_deep = [di for di in unmatched_high_indices if high_deep[di] is None]
                if missing_deep:
                    deep_feats = self.extract_features(image, high_dets[missing_deep])
                    for k, di in enumerate(missing_deep):
                        high_deep[di] = deep_feats[k]

            for di in unmatched_high_indices:
                bbox = high_dets[di]
                cls_id = int(high_classes[di])
                track_id = self.next_track_id
                self.next_track_id += 1

                init_feat = high_deep[di] if high_deep[di] is not None else high_colors[di]
                color_sig = self.compute_color_signature(image, bbox)
                track = TrackState(
                    track_id=track_id,
                    last_seen=current_time,
                    last_bbox=bbox.copy(),
                    feature_history=deque([init_feat], maxlen=self.feature_buffer_size),
                    trajectory=deque([self._bbox_center(bbox)], maxlen=300),
                    team_id=-1,
                    color_signature=color_sig,
                    original_class=cls_id,
                    kalman=_TrackKalman(bbox),
                    last_seen_frame=self.frame_count,
                    time_since_update=0,
                    hits=1,
                    ema_feature=_l2_normalize(high_deep[di]) if high_deep[di] is not None else None,
                    color_descriptor=high_colors[di],
                    last_reid_frame=self.frame_count if high_deep[di] is not None else -999,
                )
                track.color_history = deque([color_sig], maxlen=self.team_confirm_samples)
                self.active_tracks[track_id] = track
                self._notify_external_classifier(track, bbox, image, cls_id)
                results.append((track_id, bbox, cls_id))

        # Paso H: Mover tracks activos expirados (por fotogramas, no reloj) a lost_tracks
        for tid in list(self.active_tracks.keys()):
            if self.active_tracks[tid].time_since_update > self.max_age:
                self.lost_tracks[tid] = self.active_tracks.pop(tid)

        # Paso I: Balón (ID único = 0)
        ball_mask = classes == 1
        if np.any(ball_mask):
            ball_bbox = detections[ball_mask][0]
            results.append((0, ball_bbox, 1))

        return results

    def _bbox_center(self, bbox: np.ndarray) -> np.ndarray:
        return np.array([(bbox[0] + bbox[2]) * 0.5, (bbox[1] + bbox[3]) * 0.5], dtype=np.float64)

    def _compute_iou(self, bbox1: np.ndarray, bbox2: np.ndarray) -> float:
        return float(_compute_iou_matrix(np.atleast_2d(bbox1), np.atleast_2d(bbox2))[0, 0])

    def get_track_trajectory(self, track_id: int, seconds: float = 10.0) -> Optional[np.ndarray]:
        if track_id in self.active_tracks:
            return np.array(list(self.active_tracks[track_id].trajectory))
        return None

    def get_active_tracks_count(self) -> Dict[str, int]:
        return {
            "active": len(self.active_tracks),
            "lost": len(self.lost_tracks),
            "total_ids": self.next_track_id - 1,
        }
