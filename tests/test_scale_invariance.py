"""Tests de invariancia de escala (720p/1080p/4K, iPad cercano, Veo abierto)."""

import cv2
import numpy as np

from modules.ball_tracker import BallTracker
from modules.batch_processor import distance_ball_to_player_feet
from modules.team_classifier_v2 import TeamClassifierV2


def _bbox_centered(cx, cy, size):
    half = size / 2.0
    return np.array([cx - half, cy - half, cx + half, cy + half], dtype=np.float64)


class TestBallTrackerScaleAndGMC:
    def test_4k_accepts_larger_ball_and_tracks(self):
        tracker = BallTracker(min_confidence=0.12)
        shape_4k = (2160, 3840)
        # 90x90 px -> area 8100 (> 4900 fijo de 1080p, pero válida en 4K)
        res = None
        for f in range(8):
            b = _bbox_centered(400 + 20 * f, 600 + 5 * f, 90.0)
            res = tracker.update([(b, 0.45)], f, frame_shape=shape_4k)
        assert res is not None
        assert tracker.stats["rejected_geometry"] == 0
        assert res[2] is False

    def test_gmc_cancels_static_fp_motion_during_pan(self):
        tracker = BallTracker(min_confidence=0.12)
        pan_dx = 25.0
        affine = np.array([[1.0, 0.0, pan_dx], [0.0, 1.0, 0.0]], dtype=np.float64)

        ball_pos = np.array([400.0, 300.0])
        fp_pos = np.array([900.0, 500.0])
        last_err = None
        for f in range(25):
            # FP está fijo en el campo → en imagen solo se mueve por el paneo de cámara
            fp_pos = fp_pos + np.array([pan_dx, 0.0])
            # Balón real se mueve en el campo (+10 px/frame) además del paneo
            ball_pos = ball_pos + np.array([pan_dx + 10.0, 2.0])
            cands = [
                (_bbox_centered(ball_pos[0], ball_pos[1], 14.0), 0.35),
                (_bbox_centered(fp_pos[0], fp_pos[1], 14.0), 0.60),
            ]
            res = tracker.update(
                cands, f, frame_shape=(1080, 1920), camera_affine=affine if f > 0 else None
            )
            if res is not None and f >= 15:
                bbox = res[0]
                center = np.array([(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0])
                last_err = float(np.linalg.norm(center - ball_pos))
        assert last_err is not None and last_err < 10.0


class TestTeamClassifierV2MultiCamera:
    def test_small_distant_players_and_backfill_on_init(self):
        img = np.full((1080, 1920, 3), (45, 130, 50), dtype=np.uint8)
        tc = TeamClassifierV2(kmeans_min_tracks=6, kmeans_min_samples_per_track=2, vote_history=3)

        # 3 jugadores rojos y 3 azules pequeños (12x26 px, plano abierto Veo/iPad)
        bboxes = {}
        for i in range(6):
            x = 100 + i * 80
            y = 400
            color = (20, 20, 230) if i < 3 else (230, 40, 20)
            cv2.rectangle(img, (x, y), (x + 12, y + 26), color, -1)
            bboxes[i + 1] = (x, y, x + 12, y + 26)

        for _ in range(3):
            for tid, bbox in bboxes.items():
                tc.add_detection(tid, bbox, img, class_id=0)

        assert tc.is_ready()
        # Todos los tracks previos deben estar clasificados por backfill
        teams = {tid: tc.get_team(tid) for tid in bboxes}
        assert all(t in (0, 1) for t in teams.values())
        assert len({teams[1], teams[2], teams[3]}) == 1
        assert len({teams[4], teams[5], teams[6]}) == 1
        assert teams[1] != teams[4]

    def test_green_jersey_vs_white_jersey_separated(self):
        img = np.full((720, 1280, 3), (40, 120, 45), dtype=np.uint8)
        tc = TeamClassifierV2(kmeans_min_tracks=6, kmeans_min_samples_per_track=2, vote_history=3)

        bboxes = {}
        for i in range(6):
            x = 80 + i * 120
            y = 260
            # Equipo A: verde brillante; equipo B: blanco
            color = (30, 190, 40) if i < 3 else (235, 235, 235)
            cv2.rectangle(img, (x, y), (x + 40, y + 90), color, -1)
            bboxes[i + 1] = (x, y, x + 40, y + 90)

        for _ in range(3):
            for tid, bbox in bboxes.items():
                tc.add_detection(tid, bbox, img, class_id=0)

        assert tc.is_ready()
        teams = {tid: tc.get_team(tid) for tid in bboxes}
        assert all(t in (0, 1) for t in teams.values())
        assert len({teams[1], teams[2], teams[3]}) == 1
        assert len({teams[4], teams[5], teams[6]}) == 1
        assert teams[1] != teams[4]


class TestScaleIndependentPossession:
    def test_closeup_ipad_player_ball_at_feet(self):
        # Jugador cercano en iPad: 240 px de alto, balón a 115 px bajo el centro (en sus botas)
        player_bbox = np.array([400.0, 200.0, 500.0, 440.0])
        ball_center = np.array([455.0, 445.0])
        player_h = player_bbox[3] - player_bbox[1]
        dist = distance_ball_to_player_feet(ball_center, player_bbox)
        assert dist < 10.0
        assert dist <= max(20.0, 0.65 * player_h)

    def test_distant_veo_player_rejects_far_ball(self):
        # Jugador lejano en Veo: 30 px de alto, balón a 45 px de sus pies
        player_bbox = np.array([400.0, 200.0, 414.0, 230.0])
        ball_center = np.array([459.0, 230.0])
        player_h = player_bbox[3] - player_bbox[1]
        dist = distance_ball_to_player_feet(ball_center, player_bbox)
        assert dist == 45.0
        assert dist > max(20.0, 0.65 * player_h)
