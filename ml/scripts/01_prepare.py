"""Step 1: discover images, detect & segment horses, save crops.

python scripts/01_prepare.py --data /path/to/dataset --work work
python scripts/01_prepare.py --data imgs/ --labels labels.csv --work work
"""
import argparse
import sys
from pathlib import Path

import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.data import discover, summarize  # noqa: E402
from reid.detect import HorseDetector, load_rgb, make_crops, save_jpg  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True)
ap.add_argument("--labels", default=None, help="CSV с колонками путь/особь (если разметка не папками)")
ap.add_argument("--path-col"), ap.add_argument("--id-col"), ap.add_argument("--date-col")
ap.add_argument("--id-from", default="parent", choices=["parent", "first"])
ap.add_argument("--work", default="work")
ap.add_argument("--yolo", default="yolo11x-seg.pt")
ap.add_argument("--conf", type=float, default=0.25)
ap.add_argument("--labeled-policy", default="largest", choices=["largest", "all"],
                help="размеченное фото с несколькими лошадьми: брать самую крупную (largest) или все (all)")
ap.add_argument("--no-detect", action="store_true", help="данные уже кропнуты — берём кадр целиком")
a = ap.parse_args()

work = Path(a.work)
work.mkdir(parents=True, exist_ok=True)
meta = discover(a.data, a.labels, a.path_col, a.id_col, a.date_col, a.id_from)
meta.to_csv(work / "meta.csv", index=False)
print(summarize(meta))

det = None if a.no_detect else HorseDetector(a.yolo, a.conf)
rows = []
for r in tqdm(meta.itertuples(), total=len(meta), desc="detect"):
    try:
        img = load_rgb(r.path)
    except Exception as e:
        print("skip", r.path, e)
        continue
    dets = det(img) if det else []
    n = len(dets)
    if n == 0:
        chosen = [(0, None)]  # fallback: whole image (flagged)
    elif r.identity and a.labeled_policy == "largest":
        chosen = [(0, dets[0])]  # detections are sorted by area
    else:
        chosen = list(enumerate(dets))
    for k, d in chosen:
        raw, masked = make_crops(img, d)
        cid = f"{r.image_id}_{k}"
        rp, mp = work / "crops/raw" / f"{cid}.jpg", work / "crops/masked" / f"{cid}.jpg"
        save_jpg(raw, rp)
        save_jpg(masked, mp)
        box = d.box if d else (0, 0, img.size[0], img.size[1])
        rows.append(dict(crop_id=cid, image_id=r.image_id, path=r.path, identity=r.identity, session=r.session,
                         season=r.season, timestamp=r.timestamp, det_idx=k, n_dets=n,
                         det_conf=d.conf if d else 0.0, x1=box[0], y1=box[1], x2=box[2], y2=box[3],
                         w=box[2] - box[0], h=box[3] - box[1], raw_path=str(rp), masked_path=str(mp)))

crops = pd.DataFrame(rows)
crops.to_csv(work / "crops.csv", index=False)
print(f"кропов: {len(crops)}; фото без детекции: {(crops.n_dets == 0).sum()}; "
      f"групповых фото: {(crops.drop_duplicates('image_id').n_dets > 1).sum()}")
