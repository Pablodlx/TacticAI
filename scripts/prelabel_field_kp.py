"""
Pre-etiqueta frames de campo (Veo / iPad / amateur) usando el modelo actual
(`weights/field_kp_merged_fast/weights/best.pt`) en orden canónico de clases.

Genera una carpeta lista para abrir y corregir en local (X-AnyLabeling,
MakeSense.ai, CVAT o Label Studio) o subir a Roboflow:
  <dst>/
    images/      (copias de las imágenes originales, sin redimensionar)
    labels/      (.txt en formato YOLO con IDs en orden canónico)
    review/      (imágenes con las detecciones dibujadas para revisión rápida)
    classes.txt  (orden canónico de las 15 clases)
    data.yaml    (configuración YOLO)

Uso (Windows PowerShell):
  python scripts/prelabel_field_kp.py --src "C:\\Users\\pj64d\\datasets\\veo_frames_all" --dst "C:\\Users\\pj64d\\datasets\\veo_prelabeled"

Uso (Linux):
  python scripts/prelabel_field_kp.py --src ~/datasets/veo_frames_all --dst datasets/veo_prelabeled
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import List, Tuple

import cv2

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

CANONICAL = [
    "corner",
    "top_arc_area_intersection",
    "bottom_arc_area_intersection",
    "bigarea_bottom_inner",
    "midline_top_intersection",
    "halfcircle_top",
    "halfcircle_bottom",
    "midline_bottom_intersection",
    "bigarea_top_outter",
    "smallarea_top_outter",
    "smallarea_bottom_outter",
    "bigarea_bottom_outter",
    "smallarea_top_inner",
    "smallarea_bottom_inner",
    "bigarea_top_inner",
]

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def collect_images(src: Path) -> List[Path]:
    files = [
        p for p in sorted(src.rglob("*"))
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and "Zone.Identifier" not in p.name
    ]
    return files


def draw_detections(frame, dets: List[Tuple[int, str, float, float, float, float, float]]):
    vis = frame.copy()
    for cls_id, name, conf, x1, y1, x2, y2 in dets:
        cx, cy = int((x1 + x2) / 2), int((y1 + y2) / 2)
        cv2.rectangle(vis, (int(x1), int(y1)), (int(x2), int(y2)), (0, 255, 0), 2)
        cv2.circle(vis, (cx, cy), 4, (0, 0, 255), -1)
        cv2.putText(
            vis,
            f"{cls_id}:{name[:12]} {conf:.2f}",
            (int(x1), max(14, int(y1) - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (0, 255, 0),
            1,
            cv2.LINE_AA,
        )
    return vis


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pre-etiqueta frames Veo/amateur con el modelo actual de keypoints."
    )
    parser.add_argument("--src", type=Path, required=True, help="Carpeta con imágenes originales")
    parser.add_argument(
        "--dst",
        type=Path,
        default=REPO / "datasets" / "veo_prelabeled",
        help="Carpeta de salida (images/, labels/, review/, classes.txt, data.yaml)",
    )
    parser.add_argument(
        "--weights",
        type=Path,
        default=REPO / "weights" / "field_kp_merged_fast" / "weights" / "best.pt",
        help="Ruta al checkpoint .pt actual",
    )
    parser.add_argument("--imgsz", type=int, default=960, help="Resolución de inferencia (960 o 1280)")
    parser.add_argument("--conf", type=float, default=0.18, help="Umbral de confianza para pre-etiquetar")
    parser.add_argument("--device", type=str, default=None, help="'cuda', '0' o 'cpu' (auto si se omite)")
    parser.add_argument(
        "--no-validate-lines",
        action="store_true",
        help="Desactivar validación de líneas blancas",
    )
    parser.add_argument(
        "--no-reject-yellow",
        action="store_true",
        help="No descartar keypoints sobre líneas amarillas (útil si el campo tiene líneas amarillas reales de F11)",
    )
    parser.add_argument(
        "--no-review",
        action="store_true",
        help="No generar carpeta review/ con vistas previas anotadas",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.src.exists():
        raise SystemExit(f"No existe la carpeta origen: {args.src}")
    if not args.weights.exists():
        raise SystemExit(f"No existe el archivo de pesos: {args.weights}")

    import torch
    from modules.field_keypoints_yolo import FieldKeypointsYOLO

    device = args.device or ("cuda" if torch.cuda.is_available() else "cpu")
    detector = FieldKeypointsYOLO(
        model_path=str(args.weights),
        confidence_threshold=args.conf,
        device=device,
        imgsz=args.imgsz,
        validate_white_lines=not args.no_validate_lines,
        reject_yellow_lines=not args.no_reject_yellow,
    )

    images = collect_images(args.src)
    if not images:
        raise SystemExit(f"No se encontraron imágenes en {args.src}")

    img_out = args.dst / "images"
    lbl_out = args.dst / "labels"
    rev_out = args.dst / "review"
    img_out.mkdir(parents=True, exist_ok=True)
    lbl_out.mkdir(parents=True, exist_ok=True)
    if not args.no_review:
        rev_out.mkdir(parents=True, exist_ok=True)

    # Mapeo de nombres del modelo -> ID canónico (por si se cargase un modelo reordenado)
    canon_idx = {name: i for i, name in enumerate(CANONICAL)}

    total_boxes = 0
    with_boxes = 0
    for i, img_path in enumerate(images, start=1):
        frame = cv2.imread(str(img_path))
        if frame is None:
            print(f"[SKIP] No se pudo leer: {img_path}")
            continue

        h, w = frame.shape[:2]
        predict_kwargs = {"conf": args.conf, "imgsz": args.imgsz, "verbose": False}
        if getattr(detector, "use_half", False):
            predict_kwargs["half"] = True
        results = detector.model(frame, **predict_kwargs)

        candidates = []  # (cls_id, name, conf, x1, y1, x2, y2)
        if results and results[0].boxes is not None and len(results[0].boxes) > 0:
            boxes = results[0].boxes.cpu().numpy()
            for box in boxes:
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0]]
                raw_cls = int(box.cls[0])
                conf = float(box.conf[0])
                name = str(detector.class_names.get(raw_cls, raw_cls))
                cls_id = canon_idx.get(name, raw_cls)
                candidates.append((cls_id, name, conf, x1, y1, x2, y2))

        if detector.validate_white_lines and candidates:
            valid = [
                c for c in candidates
                if detector._is_on_white_line(frame, (c[3] + c[5]) / 2.0, (c[4] + c[6]) / 2.0)
            ]
            if len(valid) >= detector.min_keypoints_after_filter:
                candidates = valid

        # Mantener solo la detección de mayor confianza por clase
        best_by_cls = {}
        for item in candidates:
            prev = best_by_cls.get(item[0])
            if prev is None or item[2] > prev[2]:
                best_by_cls[item[0]] = item
        final_dets = sorted(best_by_cls.values(), key=lambda x: x[0])

        dst_img = img_out / img_path.name
        if img_path.resolve() != dst_img.resolve():
            shutil.copy2(img_path, dst_img)

        lines = []
        for cls_id, _name, _conf, x1, y1, x2, y2 in final_dets:
            cx = max(0.0, min(1.0, ((x1 + x2) / 2.0) / w))
            cy = max(0.0, min(1.0, ((y1 + y2) / 2.0) / h))
            bw = max(0.0, min(1.0, (x2 - x1) / w))
            bh = max(0.0, min(1.0, (y2 - y1) / h))
            if bw > 0 and bh > 0:
                lines.append(f"{cls_id} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")

        (lbl_out / f"{img_path.stem}.txt").write_text(
            "\n".join(lines) + ("\n" if lines else ""),
            encoding="utf-8",
        )
        total_boxes += len(lines)
        if lines:
            with_boxes += 1

        if not args.no_review:
            vis = draw_detections(frame, final_dets)
            cv2.imwrite(str(rev_out / img_path.name), vis)

        if i % 25 == 0 or i == len(images):
            print(f"[{i}/{len(images)}] procesadas | con keypoints: {with_boxes} | cajas: {total_boxes}")

    (args.dst / "classes.txt").write_text("\n".join(CANONICAL) + "\n", encoding="utf-8")
    (args.dst / "data.yaml").write_text(
        f"path: {args.dst.resolve()}\n"
        "train: images\n"
        "val: images\n"
        f"nc: {len(CANONICAL)}\n"
        f"names: {CANONICAL}\n",
        encoding="utf-8",
    )

    print(f"\nListo: {args.dst}")
    print(f"  Imágenes con pre-etiquetas: {with_boxes}/{len(images)}")
    print(f"  Total de keypoints propuestos: {total_boxes}")
    if not args.no_review:
        print(f"  Inspección visual rápida: {rev_out}")
    print(f"  Orden canónico de clases: {args.dst / 'classes.txt'}")


if __name__ == "__main__":
    main()
