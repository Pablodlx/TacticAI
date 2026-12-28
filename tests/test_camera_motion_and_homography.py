"""Tests de GMC disperso, warp geométrico y calibración de homografía multi-ángulo."""

import cv2
import numpy as np

from modules.camera_motion import (
    CameraMotionEstimator,
    compose_homography_with_motion,
    warp_bboxes,
    warp_points,
)
from modules.field_calibrator_keypoints import FieldCalibratorKeypoints
from modules.field_heatmap_system import (
    FIELD_POINTS,
    estimate_homography_with_flip_resolution,
    flip_field_points,
    project_points,
)
from modules.field_model_keypoints import FieldModel as FieldModelKeypoints


def _make_textured_frame(h: int = 720, w: int = 1280, seed: int = 42) -> np.ndarray:
    """Genera un campo sintético con textura rica (esquinas y líneas blancas)."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), (45, 130, 50), dtype=np.uint8)
    # Textura de fondo tipo césped/grada
    for _ in range(120):
        x = int(rng.integers(20, w - 20))
        y = int(rng.integers(20, h - 20))
        r = int(rng.integers(6, 22))
        val = int(rng.integers(80, 220))
        cv2.circle(img, (x, y), r, (val // 2, val, val // 3), -1)
    cv2.line(img, (60, 80), (w - 60, 80), (240, 240, 240), 3)
    cv2.line(img, (60, h - 80), (w - 60, h - 80), (240, 240, 240), 3)
    cv2.line(img, (w // 2, 80), (w // 2, h - 80), (240, 240, 240), 3)
    cv2.circle(img, (w // 2, h // 2), 90, (240, 240, 240), 3)
    return img


class TestCameraMotionEstimator:
    def test_static_frame_zero_motion(self):
        frame = _make_textured_frame()
        est = CameraMotionEstimator()
        m0 = est.estimate(frame)
        assert not m0.valid
        assert not m0.is_scene_cut

        m1 = est.estimate(frame)
        assert m1.valid
        assert not m1.is_scene_cut
        assert m1.translation_px < 1.0
        assert m1.scale_change < 0.01

    def test_recovers_camera_pan_translation(self):
        frame1 = _make_textured_frame(seed=7)
        dx, dy = 18.0, -9.0
        M_true = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
        frame2 = cv2.warpAffine(frame1, M_true, (frame1.shape[1], frame1.shape[0]), borderMode=cv2.BORDER_REFLECT)

        est = CameraMotionEstimator()
        est.estimate(frame1)
        motion = est.estimate(frame2)

        assert motion.valid
        assert not motion.is_scene_cut
        assert abs(motion.affine_2x3[0, 2] - dx) < 2.5
        assert abs(motion.affine_2x3[1, 2] - dy) < 2.5

    def test_foreground_mask_prevents_bias(self):
        frame1 = _make_textured_frame(seed=11)
        frame2 = frame1.copy()
        # Pintar un "jugador" gigante moviéndose +60 px mientras el fondo sigue quieto
        cv2.rectangle(frame1, (500, 200), (700, 500), (255, 40, 40), -1)
        cv2.circle(frame1, (600, 350), 40, (255, 255, 255), -1)
        cv2.rectangle(frame2, (560, 200), (760, 500), (255, 40, 40), -1)
        cv2.circle(frame2, (660, 350), 40, (255, 255, 255), -1)

        est = CameraMotionEstimator()
        est.estimate(frame1, exclude_bboxes=np.array([[500, 200, 700, 500]]))
        motion = est.estimate(frame2, exclude_bboxes=np.array([[560, 200, 760, 500]]))

        assert motion.valid
        assert motion.translation_px < 2.0

    def test_detects_abrupt_scene_cut(self):
        frame1 = _make_textured_frame(seed=1)
        rng = np.random.default_rng(999)
        frame2 = rng.integers(0, 255, frame1.shape, dtype=np.uint8)

        est = CameraMotionEstimator()
        est.estimate(frame1)
        motion = est.estimate(frame2)

        assert motion.is_scene_cut
        assert not motion.valid


class TestGeometricWarpHelpers:
    def test_warp_points_and_bboxes(self):
        M = np.array([[1.0, 0.0, 20.0], [0.0, 1.0, -10.0]], dtype=np.float64)
        p = warp_points(np.array([100.0, 50.0]), M)
        assert np.allclose(p, [120.0, 40.0])

        box = warp_bboxes(np.array([10.0, 20.0, 50.0, 100.0]), M)
        assert np.allclose(box, [30.0, 10.0, 70.0, 90.0])

    def test_compose_homography_with_motion_exact(self):
        # Homografía sintética simple: pixel → metros (escala 0.1 + offset)
        H_prev = np.array([[0.1, 0.0, 2.0], [0.0, 0.1, 5.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        # Cámara se desplaza dx=+30, dy=-15
        M = np.array([[1.0, 0.0, 30.0], [0.0, 1.0, -15.0]], dtype=np.float64)
        H_curr = compose_homography_with_motion(H_prev, M)
        assert H_curr is not None

        pt_prev = np.array([[400.0, 300.0]], dtype=np.float64)
        pt_curr = warp_points(pt_prev, M)
        field_prev = project_points(H_prev, pt_prev)
        field_curr = project_points(H_curr, pt_curr)
        assert np.allclose(field_prev, field_curr, atol=1e-4)


class TestMotionAwareHomography:
    def test_calibrator_warps_accumulated_keypoints_and_resets_on_cut(self):
        model = FieldModelKeypoints(field_length=105.0, field_width=68.0, use_normalized=False)
        cal = FieldCalibratorKeypoints(field_model=model, min_keypoints=4)

        kps_t0 = {
            "corner_top_left": (100.0, 100.0),
            "corner_top_right": (900.0, 100.0),
            "corner_bottom_left": (100.0, 500.0),
            "corner_bottom_right": (900.0, 500.0),
        }
        cal.accumulated_keypoints = dict(kps_t0)
        cal.keypoint_age = {k: 0 for k in kps_t0}
        cal.H = np.array([[0.1, 0.0, 0.0], [0.0, 0.1, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        cal.H_inv = np.linalg.inv(cal.H)

        # Paneo +40 px horizontal, +20 px vertical
        M = np.array([[1.0, 0.0, 40.0], [0.0, 1.0, 20.0]], dtype=np.float64)
        pt_before = cal.image_to_field(300.0, 200.0)
        cal.apply_camera_motion(M, is_scene_cut=False, frame_shape=(720, 1280), translation_px=44.7)
        pt_after = cal.image_to_field(340.0, 220.0)

        assert np.allclose(cal.accumulated_keypoints["corner_top_left"], (140.0, 120.0))
        assert np.allclose(pt_before, pt_after, atol=1e-4)

        # Corte de escena limpia todo
        cal.apply_camera_motion(M, is_scene_cut=True, frame_shape=(720, 1280))
        assert not cal.has_valid_calibration()
        assert len(cal.accumulated_keypoints) == 0

    def test_flip_resolution_normal_and_flipped_and_fallback(self):
        # Construir proyección sintética perspectiva suave desde campo (metros) -> imagen (px)
        names = [
            "smallarea_top_inner",
            "smallarea_bottom_inner",
            "bigarea_top_inner",
            "bigarea_bottom_inner",
            "midline_top_intersection",
            "midline_bottom_intersection",
        ]
        H_f2i = np.array([
            [10.0, 0.5, 100.0],
            [0.0, 8.0, 60.0],
            [0.0005, 0.0, 1.0],
        ], dtype=np.float64)

        # Normal
        kps_normal = []
        for n in names:
            xy = project_points(H_f2i, np.array([FIELD_POINTS[n]], dtype=np.float64))[0]
            kps_normal.append({"cls_name": n, "xy": (float(xy[0]), float(xy[1])), "conf": 0.9})
        H_n, flipped_n = estimate_homography_with_flip_resolution(kps_normal, FIELD_POINTS, min_points=4)
        assert H_n is not None
        assert flipped_n is False

        # Flipped (portería derecha)
        flipped_map = flip_field_points(FIELD_POINTS)
        kps_flip = []
        for n in names:
            xy = project_points(H_f2i, np.array([flipped_map[n]], dtype=np.float64))[0]
            kps_flip.append({"cls_name": n, "xy": (float(xy[0]), float(xy[1])), "conf": 0.9})
        H_f, flipped_f = estimate_homography_with_flip_resolution(kps_flip, FIELD_POINTS, min_points=4)
        assert H_f is not None
        assert flipped_f is True

        # Ángulo sin votos X claros (p. ej. solo outter/inner del área sin small vs midline → usar ambos y elegir menor error)
        subset_names = ["bigarea_top_inner", "bigarea_bottom_inner", "bigarea_top_outter", "bigarea_bottom_outter"]
        kps_behind = []
        for n in subset_names:
            xy = project_points(H_f2i, np.array([FIELD_POINTS[n]], dtype=np.float64))[0]
            kps_behind.append({"cls_name": n, "xy": (float(xy[0]), float(xy[1])), "conf": 0.9})
        H_b, _ = estimate_homography_with_flip_resolution(kps_behind, FIELD_POINTS, min_points=4)
        assert H_b is not None

    def test_project_points_guards_zero_w(self):
        H_bad = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 0.0]], dtype=np.float64)
        out = project_points(H_bad, np.array([[10.0, 20.0]]))
        assert np.isnan(out).all()
