"""
Pitch & Crowd Filter — Filtro anti-público y banquillos para grabación lateral
==============================================================================

En grabaciones laterales desde grada baja o banquillo (iPad, trípode bajo),
YOLO suele detectar espectadores, entrenadores y suplentes fuera de la banda
como `player`. Eso contamina el KMeans de equipos, el tracking y los heatmaps.

Este filtro opera en dos capas rápidas (<0.5 ms/frame):
1. **Capa geométrica (si hay homografía válida H):** proyecta el punto de pies
   `(cx, y2)` al campo (105×68 m) y descarta `player`/`referee`/`goalkeeper`
   que caigan fuera de `[-margin_m, L + margin_m] × [-margin_m, W + margin_m]`.
   El margen por defecto (`3.5 m`) conserva jugadores sacando de banda o córner.
2. **Capa visual de césped (si no hay homografía):** verifica que el entorno de
   los pies tenga un mínimo de píxeles verdes de césped. Incluye salvaguarda:
   solo se activa si el frame tiene suficiente césped global (`>= 15%`), para
   no filtrar erróneamente en campos sin césped verde o frames sintéticos.

El balón (`class_id == 1`) nunca se descarta por este filtro (puede ir en el aire
sobre gradas o vallas).
"""

from typing import Optional, Tuple

import cv2
import numpy as np

from modules.field_heatmap_system import FIELD_LENGTH, FIELD_WIDTH, project_points


class SidelinePitchFilter:
    """Filtra falsos positivos de público/banquillos fuera del terreno de juego."""

    def __init__(
        self,
        field_margin_m: float = 3.5,
        min_frame_grass_ratio: float = 0.15,
        min_foot_grass_ratio: float = 0.08,
        green_h_low: int = 28,
        green_h_high: int = 98,
        green_s_min: int = 30,
        green_v_min: int = 30,
    ):
        self.field_margin_m = field_margin_m
        self.min_frame_grass_ratio = min_frame_grass_ratio
        self.min_foot_grass_ratio = min_foot_grass_ratio
        self.green_h_low = green_h_low
        self.green_h_high = green_h_high
        self.green_s_min = green_s_min
        self.green_v_min = green_v_min
        self.stats = {"filtered_homography": 0, "filtered_grass": 0, "kept": 0}

    def _compute_green_mask(self, img_bgr: np.ndarray) -> np.ndarray:
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        return cv2.inRange(
            hsv,
            np.array([self.green_h_low, self.green_s_min, self.green_v_min], dtype=np.uint8),
            np.array([self.green_h_high, 255, 255], dtype=np.uint8),
        )

    def filter_detections(
        self,
        frame_bgr: np.ndarray,
        boxes: np.ndarray,
        scores: np.ndarray,
        cls_ids: np.ndarray,
        homography: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Filtra detecciones fuera de campo manteniendo intacto el balón (`cls_id == 1`)."""
        if len(boxes) == 0:
            return boxes, scores, cls_ids

        boxes = np.asarray(boxes, dtype=np.float64)
        scores = np.asarray(scores, dtype=np.float64)
        cls_ids = np.asarray(cls_ids, dtype=int)

        keep = np.ones(len(boxes), dtype=bool)
        person_indices = np.where(cls_ids != 1)[0]
        if len(person_indices) == 0:
            self.stats["kept"] += len(boxes)
            return boxes, scores, cls_ids

        # Capa 1: filtro geométrico por homografía (más preciso)
        if homography is not None:
            feet = np.column_stack([
                (boxes[person_indices, 0] + boxes[person_indices, 2]) * 0.5,
                boxes[person_indices, 3],
            ])
            try:
                projected = project_points(homography, feet)
                m = self.field_margin_m
                for idx, proj in zip(person_indices, projected):
                    if np.isnan(proj).any():
                        continue  # Si falla proyección en un punto concreto, no descartar
                    x_m, y_m = float(proj[0]), float(proj[1])
                    if not (-m <= x_m <= FIELD_LENGTH + m and -m <= y_m <= FIELD_WIDTH + m):
                        keep[idx] = False
                        self.stats["filtered_homography"] += 1
            except Exception:
                pass
        else:
            # Capa 2: filtro visual de césped alrededor de los pies (en imagen reducida para velocidad)
            h, w = frame_bgr.shape[:2]
            scale = min(1.0, 320.0 / float(max(1, w)))
            sw = max(1, int(round(w * scale)))
            sh = max(1, int(round(h * scale)))
            small = cv2.resize(frame_bgr, (sw, sh), interpolation=cv2.INTER_AREA) if scale < 1.0 else frame_bgr
            green_mask = self._compute_green_mask(small)
            frame_grass_ratio = float(np.count_nonzero(green_mask)) / float(max(1, green_mask.size))

            if frame_grass_ratio >= self.min_frame_grass_ratio:
                for idx in person_indices:
                    x1, y1, x2, y2 = boxes[idx]
                    bw = max(4.0, x2 - x1)
                    bh = max(8.0, y2 - y1)
                    # Parche alrededor de los pies: ancho 1.5*bw, desde 80% de altura hasta +20% debajo
                    px0 = max(0, int(np.floor((x1 - 0.25 * bw) * scale)))
                    px1 = min(sw, int(np.ceil((x2 + 0.25 * bw) * scale)))
                    py0 = max(0, int(np.floor((y1 + 0.80 * bh) * scale)))
                    py1 = min(sh, int(np.ceil((y2 + 0.20 * bh) * scale)))
                    if px1 <= px0 or py1 <= py0:
                        continue
                    foot_patch = green_mask[py0:py1, px0:px1]
                    foot_grass_ratio = float(np.count_nonzero(foot_patch)) / float(max(1, foot_patch.size))
                    if foot_grass_ratio < self.min_foot_grass_ratio:
                        keep[idx] = False
                        self.stats["filtered_grass"] += 1

        self.stats["kept"] += int(np.sum(keep))
        return boxes[keep], scores[keep], cls_ids[keep]
