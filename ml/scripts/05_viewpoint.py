"""Step 5 (optional, recommended by the case): detect left/right profile for every crop, no labels needed.

python scripts/05_viewpoint.py --work work            # adds columns side, side_score to crops.csv
                                                      # and saves model/viewpoint.npz for the app
python scripts/03_evaluate.py --work work --side-aware   # compare only same-side photos
Look at work/report/sides.html: if side 'A' are horses facing right, run again with --a-is right (display only).
"""
import argparse
import base64
import io
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.backbones import Backbone  # noqa: E402
from reid.viewpoint import assign_sides, fit_axis  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", default="work")
ap.add_argument("--backbone", default="dinov2")
ap.add_argument("--variant", default="masked")
ap.add_argument("--unknown-quantile", type=float, default=0.15)
ap.add_argument("--a-is", default="left", choices=["left", "right"])
a = ap.parse_args()

work = Path(a.work)
crops = pd.read_csv(work / "crops.csv", keep_default_na=False)
bb = Backbone(a.backbone)
d = []
paths = crops[f"{a.variant}_path"].tolist()
for i in range(0, len(paths), 128):
    ims = [Image.open(p).convert("RGB") for p in paths[i:i + 128]]
    e = bb.embed(ims, 32)
    ef = bb.embed([ImageOps.mirror(im) for im in ims], 32)
    d.append(e - ef)
    print(f"{min(i + 128, len(paths))}/{len(paths)}")
d = np.concatenate(d)
axis = fit_axis(d)
side, score = assign_sides(d, axis, a.unknown_quantile)
names = {"A": a.a_is, "B": "right" if a.a_is == "left" else "left", "unknown": "unknown"}
crops["side"] = [names[s] for s in side]
crops["side_score"] = np.round(score, 4)
crops.to_csv(work / "crops.csv", index=False)
(work / "model").mkdir(exist_ok=True)
thr = float(np.quantile(np.abs(score), a.unknown_quantile))
np.savez(work / "model" / "viewpoint.npz", axis=axis, thr=thr, a_is=a.a_is, backbone=a.backbone, variant=a.variant)
print(crops.side.value_counts().to_dict())


def b64(p):
    im = Image.open(p).convert("RGB")
    im.thumbnail((160, 160))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


html = ["<html><meta charset='utf-8'><body style='font-family:sans-serif'>"]
for s in ["left", "right", "unknown"]:
    sub = crops[crops.side == s].sample(min(24, (crops.side == s).sum()), random_state=0)
    html.append(f"<h2>{s} ({(crops.side == s).sum()})</h2>")
    html += [f"<img src='{b64(p)}' title='{r}' style='margin:2px'>" for p, r in zip(sub.raw_path, sub.identity)]
(work / "report").mkdir(exist_ok=True)
(work / "report" / "sides.html").write_text("\n".join(html), encoding="utf-8")
print("проверьте глазами:", work / "report" / "sides.html")
