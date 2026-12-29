"""
Fine-tuning del detector de keypoints sobre 'keypoints-propio': dataset
etiquetado a mano por el usuario en Roboflow (7.890 imágenes reales,
variedad de partidos/ángulos/calidades), remapeado al orden canónico de
clases con scripts/remap_keypoints_propio.py.

Mismo schedule suave que v1/v2 (probado: lr0=0.001, warmup=1 epoch),
partiendo de los pesos de producción actuales.

Uso:
    python scripts/train_field_kp_propio.py
"""

import argparse
from pathlib import Path

from ultralytics import YOLO

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "datasets" / "field_kp_propio" / "data.yaml"
BASE = REPO / "weights" / "field_kp_merged_fast" / "weights" / "best.pt"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fine-tuning del detector de keypoints sobre keypoints-propio (+ Veo/amateur)."
    )
    parser.add_argument("--data", type=Path, default=DATA, help="Ruta a data.yaml")
    parser.add_argument("--base", type=Path, default=BASE, help="Pesos base (.pt)")
    parser.add_argument("--epochs", type=int, default=60)
    parser.add_argument("--patience", type=int, default=15)
    parser.add_argument("--imgsz", type=int, default=960, help="960 (o 1280 si cabe en VRAM)")
    parser.add_argument("--batch", type=float, default=0.85)
    parser.add_argument("--device", default=0)
    parser.add_argument("--lr0", type=float, default=0.001)
    parser.add_argument("--name", type=str, default="field_kp_propio")
    return parser.parse_args()


def main():
    args = parse_args()
    model = YOLO(str(args.base))
    model.train(
        data=str(args.data),
        epochs=args.epochs,
        patience=args.patience,
        imgsz=args.imgsz,
        batch=args.batch,
        device=args.device,
        project=str(REPO / "runs"),
        name=args.name,
        exist_ok=True,
        lr0=args.lr0,
        warmup_epochs=1.0,
        cos_lr=True,
        scale=0.35,
        degrees=8.0,         # Soporta iPad/cámaras laterales inclinadas
        translate=0.10,
        shear=3.0,           # Variación de ángulo lateral oblicuo
        perspective=0.0006,  # Simula cambios de altura de cámara (grada alta vs baja)
        mosaic=1.0,
        close_mosaic=15,
        fliplr=0.0,          # NO voltear: rompería la semántica top/bottom
        flipud=0.0,
        hsv_h=0.015,
        hsv_s=0.5,
        hsv_v=0.5,
        plots=True,
    )

    best = REPO / "runs" / args.name / "weights" / "best.pt"
    print(f"\nEntrenamiento terminado. Mejor checkpoint: {best}")

    # Gate de despliegue: evaluar por dominio para detectar olvido en broadcast
    # y confirmar mejora real en Veo/amateur.
    v2_dir = REPO / "datasets" / "field_kp_v2"
    candidates = [
        ("AMATEUR / VEO", args.data.parent / "eval_amateur.yaml"),
        ("BROADCAST (holdout)", args.data.parent / "eval_broadcast.yaml"),
        ("REAL LIMPIO", v2_dir / "eval_real_clean.yaml"),
        ("REAL DEGRADADO", v2_dir / "eval_real_lowq.yaml"),
    ]
    eval_sets = [(tag, yp) for tag, yp in candidates if yp.exists()]

    for tag, yaml_path in eval_sets:
        for mtag, mpath in [("ACTUAL", str(args.base)), ("NUEVO", str(best))]:
            m = YOLO(mpath)
            r = m.val(data=str(yaml_path), imgsz=args.imgsz, device=args.device,
                      verbose=False, plots=False)
            print(f"[{tag}] {mtag}: mAP50={r.box.map50:.4f} mAP50-95={r.box.map:.4f} "
                  f"P={r.box.mp:.4f} R={r.box.mr:.4f}")


if __name__ == "__main__":
    main()
