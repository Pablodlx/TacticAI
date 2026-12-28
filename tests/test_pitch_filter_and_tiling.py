"""Tests del filtro anti-público lateral (SidelinePitchFilter) y del tiling 2×1."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import cv2
import numpy as np

from modules.pitch_filter import SidelinePitchFilter
from modules.tiled_inference import (
    class_aware_nms,
    compute_horizontal_tiles,
    predict_batch_with_tiling,
)


class _Arr:
    def __init__(self, a):
        self._a = np.asarray(a, dtype=np.float32)

    def cpu(self):
        return self

    def numpy(self):
        return self._a


class _FakeBoxes:
    def __init__(self, xyxy, conf, cls):
        self.xyxy = _Arr(xyxy)
        self.conf = _Arr(conf)
        self.cls = _Arr(cls)

    def __len__(self):
        return len(self.xyxy._a)


class TestSidelinePitchFilter:
    def test_filters_crowd_in_stands_by_grass_check_keeps_players_and_ball(self):
        # Mitad superior = grada gris (sin césped); mitad inferior = césped verde
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        frame[:280, :] = (120, 120, 120)
        frame[280:, :] = (40, 140, 45)

        boxes = np.array([
            [200, 60, 240, 160],   # espectador en la grada (debe filtrarse)
            [500, 350, 540, 470],  # jugador en el césped (debe quedarse)
            [210, 90, 224, 104],   # balón en el aire sobre la grada (NUNCA filtrar)
        ], dtype=np.float64)
        scores = np.array([0.85, 0.90, 0.60])
        cls_ids = np.array([0, 0, 1])

        pf = SidelinePitchFilter()
        fb, fs, fc = pf.filter_detections(frame, boxes, scores, cls_ids, homography=None)

        assert len(fb) == 2
        assert list(fc) == [0, 1]
        assert np.allclose(fb[0], boxes[1])
        assert pf.stats["filtered_grass"] == 1

    def test_filters_out_of_bounds_by_homography_with_margin(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        # Homografía directa: 10 px = 1 metro
        H = np.array([[0.1, 0.0, 0.0], [0.0, 0.1, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        boxes = np.array([
            [500, 300, 540, 400],    # pies en (52m, 40m) -> dentro
            [500, 600, 540, 700],    # pies en (52m, 70m) -> saque de banda (+2m <= 3.5m margin) -> dentro
            [500, 750, 540, 820],    # pies en (52m, 82m) -> banquillo (+14m fuera) -> filtrar
        ], dtype=np.float64)
        scores = np.array([0.9, 0.9, 0.9])
        cls_ids = np.array([0, 0, 0])

        pf = SidelinePitchFilter(field_margin_m=3.5)
        fb, fs, fc = pf.filter_detections(frame, boxes, scores, cls_ids, homography=H)

        assert len(fb) == 2
        assert pf.stats["filtered_homography"] == 1

    def test_safeguard_skips_grass_filter_when_frame_has_no_grass(self):
        # Frame negro (p.ej. tests sintéticos o campo sin césped verde) → no descarta nada
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        boxes = np.array([[100, 100, 150, 220]], dtype=np.float64)
        scores = np.array([0.9])
        cls_ids = np.array([0])

        pf = SidelinePitchFilter()
        fb, _, _ = pf.filter_detections(frame, boxes, scores, cls_ids, homography=None)
        assert len(fb) == 1


class TestTiledInference:
    def test_compute_horizontal_tiles_overlap(self):
        tiles = compute_horizontal_tiles(1920, 1080, overlap_ratio=0.15, include_full_frame=True)
        assert len(tiles) == 3
        left, right, full = tiles
        assert left[0] == 0 and left[2] > 960
        assert right[0] < 960 and right[2] == 1920
        assert full == (0, 0, 1920, 1080)

    def test_class_aware_nms_merges_same_class_keeps_different_class(self):
        boxes = np.array([
            [100, 100, 140, 200],  # player high conf
            [102, 101, 141, 201],  # player duplicate from overlap
            [101, 100, 140, 200],  # goalkeeper same spot (different class -> keep)
        ], dtype=np.float32)
        scores = np.array([0.9, 0.7, 0.8], dtype=np.float32)
        cls_ids = np.array([0, 0, 3], dtype=np.int64)

        mb, ms, mc = class_aware_nms(boxes, scores, cls_ids, iou_threshold=0.5)
        assert len(mb) == 2
        assert set(mc.tolist()) == {0, 3}

    def test_predict_batch_with_tiling_remaps_offsets_and_deduplicates(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        # 3 crops por frame: left (ox=0), right (ox=816), full (ox=0)
        # Jugador en zona de solape (x=900..940): detectado en left (x=900..940) y en right (x=84..124)
        # Balón pequeño solo detectado en right (x=500..514 -> global x=1316..1330)
        res_left = SimpleNamespace(boxes=_FakeBoxes([[900, 400, 940, 500]], [0.88], [0]))
        res_right = SimpleNamespace(
            boxes=_FakeBoxes([[84, 400, 124, 500], [500, 600, 514, 614]], [0.80, 0.55], [0, 1])
        )
        res_full = SimpleNamespace(boxes=_FakeBoxes([[902, 401, 941, 499]], [0.75], [0]))

        fake_model = MagicMock()
        fake_model.predict.return_value = [res_left, res_right, res_full]

        out = predict_batch_with_tiling(fake_model, [frame], {"imgsz": 640}, overlap_ratio=0.15, nms_iou=0.5)
        assert len(out) == 1
        b = out[0].boxes.xyxy.cpu().numpy()
        c = out[0].boxes.cls.cpu().numpy()
        assert len(b) == 2  # jugador deduplicado + balón recuperado
        assert set(c.tolist()) == {0, 1}
        ball_box = b[c == 1][0]
        assert ball_box[0] > 1200  # offset de la mitad derecha aplicado correctamente
