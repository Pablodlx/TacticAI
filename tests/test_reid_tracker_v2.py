"""Tests de ReIDTracker v2 (BoT-SORT / ByteTrack + Kalman + GMC + Hungarian + ReID)."""

import numpy as np
import cv2

from modules.reid_tracker import ReIDTracker


def _paint_player(frame: np.ndarray, bbox, torso_bgr, shorts_bgr):
    x1, y1, x2, y2 = map(int, bbox)
    h = y2 - y1
    mid = y1 + int(h * 0.62)
    cv2.rectangle(frame, (x1, y1), (x2, mid), torso_bgr, -1)
    cv2.rectangle(frame, (x1, mid), (x2, y2), shorts_bgr, -1)


def _blank_field(h=720, w=1280):
    return np.full((h, w, 3), (45, 130, 50), dtype=np.uint8)


def _make_tracker(**kwargs) -> ReIDTracker:
    defaults = dict(
        max_age=10,
        max_lost_time=10.0,
        fps=30.0,
        high_conf_thresh=0.40,
        low_conf_thresh=0.15,
        similarity_threshold=0.55,
        use_reid_backbone=False,
        use_gmc=False,
    )
    defaults.update(kwargs)
    return ReIDTracker(**defaults)


class TestReIDTrackerV2:
    def test_camera_whip_pan_preserves_all_ids(self):
        tracker = _make_tracker()
        b0 = np.array([[100, 200, 150, 340], [350, 220, 400, 360], [600, 210, 650, 350]], dtype=float)
        colors = [((20, 20, 230), (240, 240, 240)), ((230, 40, 20), (20, 20, 20)), ((0, 220, 240), (20, 20, 120))]
        scores = np.array([0.9, 0.9, 0.9])
        classes = np.array([0, 0, 0])

        f1 = _blank_field()
        for box, (t, s) in zip(b0, colors):
            _paint_player(f1, box, t, s)
        out1 = tracker.update(f1, b0, scores, classes, frame_idx=0)
        ids_t0 = [tid for tid, _, _ in out1]
        assert len(set(ids_t0)) == 3

        # Paneo brusco de +80 px en 1 solo frame (con GMC correcto)
        dx = 80.0
        b1 = b0 + np.array([dx, 0.0, dx, 0.0])
        affine = np.array([[1.0, 0.0, dx], [0.0, 1.0, 0.0]], dtype=np.float64)
        f2 = _blank_field()
        for box, (t, s) in zip(b1, colors):
            _paint_player(f2, box, t, s)
        out2 = tracker.update(f2, b1, scores, classes, camera_affine=affine, frame_idx=1)
        ids_t1 = [tid for tid, _, _ in out2]
        assert ids_t1 == ids_t0

    def test_bytetrack_stage2_recovers_low_conf_without_spawning_fp(self):
        tracker = _make_tracker()
        box = np.array([[300, 200, 350, 340]], dtype=float)
        f = _blank_field()
        _paint_player(f, box[0], (20, 20, 230), (240, 240, 240))

        out0 = tracker.update(f, box, np.array([0.85]), np.array([0]), frame_idx=0)
        tid = out0[0][0]

        # Durante 3 frames la confianza cae a 0.20 + aparece un FP de baja confianza lejos
        det_low = np.array([[304, 200, 354, 340], [900, 400, 950, 540]], dtype=float)
        scores_low = np.array([0.20, 0.20])
        classes_low = np.array([0, 0])
        for fi in (1, 2, 3):
            out = tracker.update(f, det_low, scores_low, classes_low, frame_idx=fi)
            assert [t for t, _, _ in out] == [tid]
        assert tracker.next_track_id == 2  # El FP de baja conf NO creó track

    def test_crossing_trajectories_keep_distinct_ids(self):
        tracker = _make_tracker()
        red = ((20, 20, 230), (240, 240, 240))
        blue = ((230, 40, 20), (20, 20, 20))

        # Jugador A (rojo) va de izq->der, jugador B (azul) de der->izq y se cruzan en x=500
        init_ids = None
        for step in range(9):
            ax = 340 + step * 40
            bx = 660 - step * 40
            boxes = np.array([[ax, 200, ax + 50, 340], [bx, 200, bx + 50, 340]], dtype=float)
            f = _blank_field()
            _paint_player(f, boxes[0], *red)
            _paint_player(f, boxes[1], *blue)
            out = tracker.update(f, boxes, np.array([0.9, 0.9]), np.array([0, 0]), frame_idx=step)
            by_x = sorted([(float(b[0]), tid) for tid, b, _ in out])
            if step == 0:
                id_red, id_blue = by_x[0][1], by_x[1][1]
                init_ids = (id_red, id_blue)
                assert id_red != id_blue
            elif step == 8:
                # Tras el cruce, azul está a la izquierda y rojo a la derecha
                assert by_x[0][1] == init_ids[1]
                assert by_x[1][1] == init_ids[0]

    def test_long_term_reid_recovers_lost_track(self):
        tracker = _make_tracker(max_age=3, max_lost_time=10.0, fps=10.0)
        box = np.array([[200, 200, 260, 360]], dtype=float)
        f = _blank_field()
        _paint_player(f, box[0], (20, 20, 230), (0, 220, 240))

        tid = tracker.update(f, box, np.array([0.9]), np.array([0]), frame_idx=0)[0][0]
        # Desaparece > max_age frames → pasa a lost_tracks
        for fi in range(1, 7):
            tracker.update(_blank_field(), np.empty((0, 4)), np.array([]), np.array([]), frame_idx=fi)
        assert tid in tracker.lost_tracks
        assert tid not in tracker.active_tracks

        # Reaparece en otra posición con la misma equipación
        box_reappear = np.array([[750, 220, 810, 380]], dtype=float)
        f2 = _blank_field()
        _paint_player(f2, box_reappear[0], (20, 20, 230), (0, 220, 240))
        out = tracker.update(f2, box_reappear, np.array([0.9]), np.array([0]), frame_idx=7)
        assert out[0][0] == tid
        assert tid in tracker.active_tracks

    def test_active_priority_over_lost_and_class_gating(self):
        tracker = _make_tracker(max_age=2, max_lost_time=10.0, fps=10.0)
        box = np.array([[200, 200, 260, 360]], dtype=float)
        f = _blank_field()
        _paint_player(f, box[0], (20, 20, 230), (240, 240, 240))

        tid_player = tracker.update(f, box, np.array([0.9]), np.array([0]), frame_idx=0)[0][0]
        for fi in range(1, 5):
            tracker.update(_blank_field(), np.empty((0, 4)), np.array([]), np.array([]), frame_idx=fi)
        assert tid_player in tracker.lost_tracks

        # Un árbitro (class_id=2) con colores idénticos NO debe recuperar el track de un player
        out_ref = tracker.update(f, box, np.array([0.9]), np.array([2]), frame_idx=5)
        assert out_ref[0][0] != tid_player

    def test_scene_cut_moves_active_tracks_to_lost(self):
        tracker = _make_tracker(max_age=30)
        box = np.array([[200, 200, 260, 360]], dtype=float)
        f = _blank_field()
        _paint_player(f, box[0], (20, 20, 230), (240, 240, 240))
        tid = tracker.update(f, box, np.array([0.9]), np.array([0]), frame_idx=0)[0][0]

        tracker.update(_blank_field(), np.empty((0, 4)), np.array([]), np.array([]), frame_idx=1, is_scene_cut=True)
        assert tid not in tracker.active_tracks
        assert tid in tracker.lost_tracks

    def test_frame_based_aging_not_wall_clock(self):
        tracker = _make_tracker(max_age=5, max_lost_time=0.5, fps=10.0)  # max_lost_frames = 5
        box = np.array([[200, 200, 260, 360]], dtype=float)
        f = _blank_field()
        _paint_player(f, box[0], (20, 20, 230), (240, 240, 240))
        tid = tracker.update(f, box, np.array([0.9]), np.array([0]), frame_idx=0)[0][0]

        # Pasa 0 → 7 (salto a lost), luego 7 → 20 (expira por frame_idx, aunque en <0.01s reales)
        tracker.update(_blank_field(), np.empty((0, 4)), np.array([]), np.array([]), frame_idx=7)
        assert tid in tracker.lost_tracks
        tracker.update(_blank_field(), np.empty((0, 4)), np.array([]), np.array([]), frame_idx=20)
        assert tid not in tracker.lost_tracks
