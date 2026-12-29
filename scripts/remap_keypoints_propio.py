"""
Prepara el dataset 'keypoints-propio' (export Roboflow) para entrenar:

1. Remapea las clases del orden alfabético de Roboflow al orden canónico
   que usa el resto de datasets del repo y el modelo de producción
   (field_kp_merged_fast) -- si no, la transferencia de pesos asignaría
   cada clase a la cabeza equivocada.
2. Corrige la fuga de datos entre splits: Roboflow generó 2/4/6 copias
   aumentadas (rotación, brillo...) de cada imagen fuente y las repartió
   con un split ALEATORIO POR ARCHIVO, así que copias de la misma imagen
   original acababan a la vez en train y en valid/test (28% de las
   imágenes de valid tenían una copia hermana en train). Aquí se agrupa
   por imagen fuente y el split se hace por grupo completo, nunca
   partiendo un grupo entre dos splits.

Las imágenes se enlazan (symlink), solo se generan los .txt de labels.

Uso:
    python scripts/remap_keypoints_propio.py
"""

import argparse
import os
import random
import shutil
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "keypoints-propio.v1i.yolov11"
DST = REPO / "datasets" / "field_kp_propio"
SEED = 42
RATIOS = {"train": 0.83, "valid": 0.11, "test": 0.06}
# Fracción de imágenes 'robo_A_'/'robo_B_' (ya vistas en rondas anteriores)
# que se conservan como repaso anti-olvido. El resto se descarta para que
# el grueso del entrenamiento vaya a la distribución real/amateur nueva.
REHEARSAL_FRACTION = 0.2

BROADCAST_PREFIXES = ("robo_A_", "robo_B_", "bcast_")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

CANONICAL = [
    "corner", "top_arc_area_intersection", "bottom_arc_area_intersection",
    "bigarea_bottom_inner", "midline_top_intersection", "halfcircle_top",
    "halfcircle_bottom", "midline_bottom_intersection", "bigarea_top_outter",
    "smallarea_top_outter", "smallarea_bottom_outter", "bigarea_bottom_outter",
    "smallarea_top_inner", "smallarea_bottom_inner", "bigarea_top_inner",
]

SRC_NAMES = [
    "bigarea_bottom_inner", "bigarea_bottom_outter", "bigarea_top_inner",
    "bigarea_top_outter", "bottom_arc_area_intersection", "corner",
    "halfcircle_bottom", "halfcircle_top", "midline_bottom_intersection",
    "midline_top_intersection", "smallarea_bottom_inner",
    "smallarea_bottom_outter", "smallarea_top_inner", "smallarea_top_outter",
    "top_arc_area_intersection",
]

assert set(SRC_NAMES) == set(CANONICAL)
SRC_TO_CANON = {i: CANONICAL.index(name) for i, name in enumerate(SRC_NAMES)}


def source_key(filename: str) -> str:
    stem = Path(filename).stem
    for marker in ("_png.rf.", "_jpg.rf.", "_jpeg.rf.", ".rf."):
        idx = stem.find(marker)
        if idx != -1:
            return stem[:idx]
    return stem


def is_amateur_key(key: str) -> bool:
    return not key.startswith(BROADCAST_PREFIXES)


def link_or_copy(src: Path, dst: Path) -> None:
    if dst.exists():
        return
    try:
        os.symlink(src.resolve(), dst)
    except OSError:
        shutil.copy2(src, dst)


def collect_all_files(src_dir: Path) -> List[Tuple[str, Path, Path, bool]]:
    """Devuelve (orig_split, image_path, label_path, needs_remap)."""
    files = []
    for split in ("train", "valid", "test"):
        images_dir = src_dir / split / "images"
        labels_dir = src_dir / split / "labels"
        if not images_dir.exists():
            continue
        for img_path in sorted(images_dir.iterdir()):
            if not img_path.is_file() or img_path.suffix.lower() not in IMAGE_EXTS:
                continue
            if "Zone.Identifier" in img_path.name:
                continue
            lbl_path = labels_dir / (img_path.stem + ".txt")
            files.append((split, img_path, lbl_path, True))
    return files


def collect_extra_canonical_files(extra_dir: Path) -> List[Tuple[str, Path, Path, bool]]:
    """Recolecta imágenes+labels YA en orden canónico (p.ej. prelabel_field_kp.py)."""
    images_dir = extra_dir / "images" if (extra_dir / "images").exists() else extra_dir
    labels_dir = extra_dir / "labels" if (extra_dir / "labels").exists() else extra_dir
    files = []
    for img_path in sorted(images_dir.iterdir()):
        if not img_path.is_file() or img_path.suffix.lower() not in IMAGE_EXTS:
            continue
        if "Zone.Identifier" in img_path.name:
            continue
        lbl_path = labels_dir / (img_path.stem + ".txt")
        if not lbl_path.exists():
            continue
        files.append(("extra", img_path, lbl_path, False))
    return files


def assign_splits(groups: Dict[str, list], seed: int) -> Dict[str, str]:
    keys = sorted(groups.keys())
    random.Random(seed).shuffle(keys)
    n = len(keys)
    n_train = int(n * RATIOS["train"])
    n_valid = int(n * RATIOS["valid"])
    assignment = {}
    for k in keys[:n_train]:
        assignment[k] = "train"
    for k in keys[n_train:n_train + n_valid]:
        assignment[k] = "valid"
    for k in keys[n_train + n_valid:]:
        assignment[k] = "test"
    return assignment


def write_label(dst_path: Path, src_label_path: Path, needs_remap: bool = True) -> int:
    n_boxes = 0
    out_lines = []
    if src_label_path.exists():
        with open(src_label_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split()
                cls_id = SRC_TO_CANON[int(parts[0])] if needs_remap else int(parts[0])
                out_lines.append(" ".join([str(cls_id)] + parts[1:]))
                n_boxes += 1
    dst_path.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return n_boxes


def filter_rehearsal(groups: Dict[str, list], rehearsal_fraction: float, seed: int) -> Dict[str, list]:
    new_keys = [k for k in groups if not k.startswith("robo_")]
    robo_keys = sorted(k for k in groups if k.startswith("robo_"))
    rng = random.Random(seed)
    rng.shuffle(robo_keys)
    n_keep = round(len(robo_keys) * rehearsal_fraction)
    kept_robo = robo_keys[:n_keep]
    dropped = len(robo_keys) - n_keep
    print(f"robo_A/B: conservadas {n_keep}/{len(robo_keys)} como repaso "
          f"({rehearsal_fraction:.0%}), descartadas {dropped}")
    keep_keys = set(new_keys) | set(kept_robo)
    return {k: v for k, v in groups.items() if k in keep_keys}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Remapea keypoints-propio al orden canónico, elimina fuga entre splits "
                    "y opcionalmente fusiona frames Veo/amateur con oversampling."
    )
    parser.add_argument("--src", type=Path, default=SRC, help="Carpeta export Roboflow yolov11")
    parser.add_argument("--dst", type=Path, default=DST, help="Carpeta destino del dataset")
    parser.add_argument(
        "--extra-dir",
        type=Path,
        default=None,
        help="Carpeta extra YA en orden canónico (images/ + labels/) p.ej. datasets/veo_prelabeled",
    )
    parser.add_argument(
        "--amateur-oversample",
        type=int,
        default=1,
        help="Factor de repetición en train.txt para imágenes Veo/amateur (recomendado: 4-6)",
    )
    parser.add_argument(
        "--rehearsal-fraction",
        type=float,
        default=REHEARSAL_FRACTION,
        help="Fracción de robo_A/B conservada como repaso anti-olvido",
    )
    parser.add_argument("--seed", type=int, default=SEED, help="Semilla aleatoria")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    all_files = collect_all_files(args.src)
    if args.extra_dir is not None:
        if not args.extra_dir.exists():
            raise SystemExit(f"No existe --extra-dir: {args.extra_dir}")
        extra_files = collect_extra_canonical_files(args.extra_dir)
        print(f"Extra canónico ({args.extra_dir}): {len(extra_files)} imágenes con label")
        all_files.extend(extra_files)

    groups: Dict[str, list] = {}
    for _orig_split, img_path, lbl_path, needs_remap in all_files:
        groups.setdefault(source_key(img_path.name), []).append((img_path, lbl_path, needs_remap))

    print(f"{len(all_files)} archivos, {len(groups)} imágenes fuente distintas")

    groups = filter_rehearsal(groups, args.rehearsal_fraction, args.seed)
    print(f"tras sub-muestreo de repaso: {len(groups)} imágenes fuente, "
          f"{sum(len(v) for v in groups.values())} archivos")

    assignment = assign_splits(groups, args.seed)

    counts = {"train": [0, 0], "valid": [0, 0], "test": [0, 0]}  # [imgs, boxes]
    train_paths: List[str] = []
    valid_amateur_paths: List[str] = []
    valid_broadcast_paths: List[str] = []
    n_amateur_train = 0

    for split in ("train", "valid", "test"):
        (args.dst / split / "images").mkdir(parents=True, exist_ok=True)
        (args.dst / split / "labels").mkdir(parents=True, exist_ok=True)

    oversample = max(1, int(args.amateur_oversample))

    for key, items in groups.items():
        split = assignment[key]
        amateur = is_amateur_key(key)
        for img_path, lbl_path, needs_remap in items:
            link = args.dst / split / "images" / img_path.name
            link_or_copy(img_path, link)
            dst_label = args.dst / split / "labels" / (img_path.stem + ".txt")
            n_boxes = write_label(dst_label, lbl_path, needs_remap=needs_remap)
            counts[split][0] += 1
            counts[split][1] += n_boxes

            resolved = str(link.resolve())
            if split == "train":
                reps = oversample if amateur else 1
                train_paths.extend([resolved] * reps)
                if amateur:
                    n_amateur_train += 1
            elif split == "valid":
                if amateur:
                    valid_amateur_paths.append(resolved)
                else:
                    valid_broadcast_paths.append(resolved)

    for split in ("train", "valid", "test"):
        imgs, boxes = counts[split]
        n_groups = sum(1 for _k, s in assignment.items() if s == split)
        print(f"[{split}] {n_groups} imágenes fuente -> {imgs} archivos, {boxes} cajas")

    if oversample > 1:
        train_txt = args.dst / "train.txt"
        train_txt.write_text("\n".join(train_paths) + "\n", encoding="utf-8")
        train_ref = "train.txt"
        print(f"[oversample x{oversample}] {n_amateur_train} archivos amateur en train -> "
              f"{len(train_paths)} entradas totales en {train_txt.name}")
    else:
        train_ref = "train/images"

    yaml_content = (
        f"path: {args.dst.resolve()}\n"
        f"train: {train_ref}\n"
        "val: valid/images\n"
        "test: test/images\n"
        "nc: 15\n"
        f"names: {CANONICAL}\n"
    )
    (args.dst / "data.yaml").write_text(yaml_content, encoding="utf-8")
    print(f"\ndata.yaml escrito en {args.dst / 'data.yaml'}")

    if valid_amateur_paths:
        (args.dst / "valid_amateur.txt").write_text(
            "\n".join(valid_amateur_paths) + "\n", encoding="utf-8"
        )
        (args.dst / "eval_amateur.yaml").write_text(
            f"path: {args.dst.resolve()}\n"
            "train: valid_amateur.txt\n"
            "val: valid_amateur.txt\n"
            "nc: 15\n"
            f"names: {CANONICAL}\n",
            encoding="utf-8",
        )
        print(f"eval_amateur.yaml escrito ({len(valid_amateur_paths)} imágenes)")

    if valid_broadcast_paths:
        (args.dst / "valid_broadcast.txt").write_text(
            "\n".join(valid_broadcast_paths) + "\n", encoding="utf-8"
        )
        (args.dst / "eval_broadcast.yaml").write_text(
            f"path: {args.dst.resolve()}\n"
            "train: valid_broadcast.txt\n"
            "val: valid_broadcast.txt\n"
            "nc: 15\n"
            f"names: {CANONICAL}\n",
            encoding="utf-8",
        )
        print(f"eval_broadcast.yaml escrito ({len(valid_broadcast_paths)} imágenes)")


if __name__ == "__main__":
    main()
