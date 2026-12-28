"""
Tiled Inference (SAHI-lite 2×1) para planos laterales abiertos HD/4K
====================================================================

En grabaciones laterales abiertas con iPad/Veo (1080p/4K), reducir el frame
completo a 640px hace que los jugadores de la banda lejana midan ~12px y el
balón ~3px.

Este módulo divide cada frame ancho en 2 mitades horizontales solapadas (15%
de solape) + opcionalmente la vista global, ejecuta una única pasada batch de
YOLO (FP16 en GPU) y fusiona todas las cajas con NMS por clase.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np


@dataclass
class _MergedBoxes:
    """Objeto ligero compatible con la lectura `results.boxes.{xyxy,conf,cls}.cpu().numpy()`."""

    xyxy: "_ArrayAdapter"
    conf: "_ArrayAdapter"
    cls: "_ArrayAdapter"

    def __len__(self) -> int:
        return len(self.xyxy._arr)


class _ArrayAdapter:
    def __init__(self, arr: np.ndarray):
        self._arr = arr

    def cpu(self):
        return self

    def numpy(self) -> np.ndarray:
        return self._arr


@dataclass
class _MergedResult:
    boxes: _MergedBoxes


def compute_horizontal_tiles(
    width: int,
    height: int,
    overlap_ratio: float = 0.15,
    include_full_frame: bool = True,
) -> List[Tuple[int, int, int, int]]:
    """Devuelve lista de recortes `(x1, y1, x2, y2)` para tiling horizontal 2×1."""
    overlap_px = int(round(width * overlap_ratio))
    mid = width // 2
    left_x2 = min(width, mid + overlap_px // 2)
    right_x1 = max(0, mid - overlap_px // 2)
    tiles = [
        (0, 0, left_x2, height),
        (right_x1, 0, width, height),
    ]
    if include_full_frame:
        tiles.append((0, 0, width, height))
    return tiles


def class_aware_nms(
    boxes: np.ndarray,
    scores: np.ndarray,
    cls_ids: np.ndarray,
    iou_threshold: float = 0.50,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """NMS vectorizado en NumPy separado por clase para fusionar tiles solapados."""
    if len(boxes) == 0:
        return (
            np.empty((0, 4), dtype=np.float32),
            np.array([], dtype=np.float32),
            np.array([], dtype=np.int64),
        )

    boxes = np.asarray(boxes, dtype=np.float32)
    scores = np.asarray(scores, dtype=np.float32)
    cls_ids = np.asarray(cls_ids, dtype=np.int64)

    keep_indices: List[int] = []
    for cls_val in np.unique(cls_ids):
        idxs = np.where(cls_ids == cls_val)[0]
        c_boxes = boxes[idxs]
        c_scores = scores[idxs]
        order = np.argsort(-c_scores)

        x1 = c_boxes[:, 0]
        y1 = c_boxes[:, 1]
        x2 = c_boxes[:, 2]
        y2 = c_boxes[:, 3]
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)

        while order.size > 0:
            i = int(order[0])
            keep_indices.append(int(idxs[i]))
            if order.size == 1:
                break
            rest = order[1:]
            xx1 = np.maximum(x1[i], x1[rest])
            yy1 = np.maximum(y1[i], y1[rest])
            xx2 = np.minimum(x2[i], x2[rest])
            yy2 = np.minimum(y2[i], y2[rest])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            union = areas[i] + areas[rest] - inter + 1e-6
            iou = inter / union
            order = rest[iou <= iou_threshold]

    keep_indices.sort(key=lambda idx: -float(scores[idx]))
    return boxes[keep_indices], scores[keep_indices], cls_ids[keep_indices]


def predict_batch_with_tiling(
    model,
    frames: List[np.ndarray],
    predict_kwargs: dict,
    overlap_ratio: float = 0.15,
    nms_iou: float = 0.50,
    include_full_frame: bool = True,
    min_width_for_tiling: int = 1280,
) -> List[_MergedResult]:
    """Ejecuta inferencia YOLO con tiling horizontal 2×1 y devuelve resultados fusionados.

    Si los frames son estrechos (`width < min_width_for_tiling`), hace una pasada
    directa sin trocear para no desperdiciar cómputo.
    """
    if not frames:
        return []

    h, w = frames[0].shape[:2]
    if w < min_width_for_tiling:
        return model.predict(frames, **predict_kwargs)

    tiles_spec = compute_horizontal_tiles(
        width=w,
        height=h,
        overlap_ratio=overlap_ratio,
        include_full_frame=include_full_frame,
    )

    crops: List[np.ndarray] = []
    crop_meta: List[Tuple[int, int, int]] = []  # (frame_idx, offset_x, offset_y)
    for fi, frame in enumerate(frames):
        fh, fw = frame.shape[:2]
        frame_tiles = (
            tiles_spec
            if (fh == h and fw == w)
            else compute_horizontal_tiles(fw, fh, overlap_ratio, include_full_frame)
        )
        for tx1, ty1, tx2, ty2 in frame_tiles:
            crops.append(frame[ty1:ty2, tx1:tx2])
            crop_meta.append((fi, tx1, ty1))

    raw_results = model.predict(crops, **predict_kwargs)

    per_frame_boxes: List[List[np.ndarray]] = [[] for _ in frames]
    per_frame_scores: List[List[np.ndarray]] = [[] for _ in frames]
    per_frame_cls: List[List[np.ndarray]] = [[] for _ in frames]

    for res, (fi, ox, oy) in zip(raw_results, crop_meta):
        if res is None or res.boxes is None or len(res.boxes) == 0:
            continue
        b = res.boxes.xyxy.cpu().numpy().astype(np.float32).copy()
        s = res.boxes.conf.cpu().numpy().astype(np.float32)
        c = res.boxes.cls.cpu().numpy().astype(np.int64)
        b[:, [0, 2]] += float(ox)
        b[:, [1, 3]] += float(oy)
        per_frame_boxes[fi].append(b)
        per_frame_scores[fi].append(s)
        per_frame_cls[fi].append(c)

    merged_results: List[_MergedResult] = []
    for fi in range(len(frames)):
        if per_frame_boxes[fi]:
            all_b = np.concatenate(per_frame_boxes[fi], axis=0)
            all_s = np.concatenate(per_frame_scores[fi], axis=0)
            all_c = np.concatenate(per_frame_cls[fi], axis=0)
            mb, ms, mc = class_aware_nms(all_b, all_s, all_c, iou_threshold=nms_iou)
        else:
            mb = np.empty((0, 4), dtype=np.float32)
            ms = np.array([], dtype=np.float32)
            mc = np.array([], dtype=np.int64)
        merged_results.append(
            _MergedResult(
                boxes=_MergedBoxes(
                    xyxy=_ArrayAdapter(mb),
                    conf=_ArrayAdapter(ms),
                    cls=_ArrayAdapter(mc),
                )
            )
        )
    return merged_results
