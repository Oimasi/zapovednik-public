"""Step 1b: перерезать кропы существующего crops.csv детекцией в двух масштабах (reid.detect.multiscale).

python scripts/01b_recrop.py --src ~/lead-run/crops.csv --work ~/lead-run-ms
Порядок строк и цель сохраняются: для каждой строки берётся новая детекция с наибольшим IoU к старой рамке
(та же лошадь, но целиком), иначе — старая рамка без маски. Так манифесты/флаги target_verified остаются валидны.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.detect import Detection, HorseDetector, _iou, load_rgb, make_crops, save_jpg  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--src", required=True)
ap.add_argument("--work", required=True)
ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="корень для относительных path")
ap.add_argument("--shard", default="0/1", help="i/n: обработать каждую n-ю строку, начиная с i (параллельно)")
a = ap.parse_args()
si, sn = map(int, a.shard.split("/"))
work = Path(a.work)
src = pd.read_csv(a.src, keep_default_na=False)
src = src.iloc[si::sn]
det = HorseDetector()
rows, changed = [], 0
for r in tqdm(src.itertuples(), total=len(src), desc="recrop"):
    p = Path(r.path) if Path(r.path).is_absolute() else Path(a.root) / r.path
    img = load_rgb(p)
    old = (int(r.x1), int(r.y1), int(r.x2), int(r.y2))
    whole = old == (0, 0, img.size[0], img.size[1]) and int(r.n_dets) == 0
    dets = det.multiscale(img)
    best, iou = None, 0.0
    for d in dets:
        v = _iou(old, d.box)
        if v > iou:
            best, iou = d, v
    if best is None or (iou < 0.3 and not whole):
        best = None if whole else Detection(old, float(r.det_conf), -1, None)
    if whole and dets:
        best = dets[0]
    raw, masked = make_crops(img, best)
    rp, mp = work / "crops/raw" / f"{r.crop_id}.jpg", work / "crops/masked" / f"{r.crop_id}.jpg"
    save_jpg(raw, rp)
    save_jpg(masked, mp)
    row = r._asdict()
    row.pop("Index")
    if best is not None:
        box = best.box
        changed += box != old
        row.update(x1=box[0], y1=box[1], x2=box[2], y2=box[3], w=box[2] - box[0], h=box[3] - box[1],
                   det_conf=best.conf, n_dets=len(dets))
    row.update(raw_path=str(rp), masked_path=str(mp))
    rows.append(row)
out = work / ("crops.csv" if sn == 1 else f"crops.shard{si}.csv")
pd.DataFrame(rows).to_csv(out, index=False)
print(f"строк {len(rows)}, рамка изменилась у {changed}")
