"""Step 6: build the inference bundle for ml/serve/model_server.py from cached embeddings.

python scripts/06_build_bundle.py --work work --manifest .../v1/manifest.csv --out bundles/v1 \
    [--fit-splits train] [--catalog catalog.json] [--side-flip]

Bundle = config.json + head.npz (logistic regression on concatenated DINOv2-L raw+masked embeddings) +
side_axis.npy (unsupervised left/right axis, reid/viewpoint.py). No pickle: the server loads plain arrays.
--fit-splits train            -> the model that was evaluated on val (honest numbers);
--fit-splits train val        -> release model after the freeze (more references, val numbers no longer clean).
"""
import argparse
import json
import sys
import time
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from PIL import Image
from sklearn.linear_model import LogisticRegression

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.backbones import Backbone  # noqa: E402
from reid.viewpoint import fit_axis  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", required=True)
ap.add_argument("--manifest", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--fit-splits", nargs="+", default=["train"])
ap.add_argument("--variants", nargs="+", default=["dinov2_raw", "dinov2_masked"])
ap.add_argument("--C", type=float, default=10.0)
ap.add_argument("--new-threshold", type=float, default=0.30,
                help="top-1 вероятность ниже порога -> isNewSuspected (порог проверяется на val отдельно)")
ap.add_argument("--new-cos", type=float, default=None,
                help="порог новизны по галерее: max косинус к эталонам < порога -> isNewSuspected (вместо proba)")
ap.add_argument("--ckpt", default=None, help="дообученные веса DINOv2 (тогда эмбеддинги должны быть от них же)")
ap.add_argument("--members", nargs="+", default=None,
                help="ансамбль: рабочие папки дообучений (emb/dinov2_ft_{raw,masked}.npy + model/dinov2_ft.pt); "
                     "признак = concat по моделям [raw, masked]/sqrt2, затем /sqrt(M); ось ракурса — по первой модели")
a = ap.parse_args()

nfc = lambda s: unicodedata.normalize("NFC", s)  # noqa: E731
work, out = Path(a.work), Path(a.out)
out.mkdir(parents=True, exist_ok=False)  # bundles are immutable: a new version gets a new directory

crops = pd.read_csv(work / "crops.csv", keep_default_na=False)
crops["row"] = np.arange(len(crops))
crops["key"] = crops.path.str.replace(r"^.*?data/raw/", "", regex=True).map(nfc)
man = pd.read_csv(a.manifest, keep_default_na=False)
man = man[man.label_suspect.astype(str) == "0"]
man["key"] = man.path.map(nfc)
df = man.merge(crops[["key", "row", "raw_path"]], on="key", how="inner")
fit = df[df.split.isin(a.fit_splits)]
print(f"fit rows {len(fit)} from splits {a.fit_splits}; ids {fit.identity.nunique()}")

if a.members:
    a.ckpt = str(Path(a.members[0]) / "model" / "dinov2_ft.pt")
    parts = []
    for m in a.members:
        e = [np.load(Path(m) / "emb" / f"dinov2_ft_{v}.npy")[fit.row.values] for v in ("raw", "masked")]
        parts.append(np.concatenate(e, 1) / np.sqrt(2))
    X = np.concatenate(parts, 1) / np.sqrt(len(parts))
else:
    emb = {v: np.load(work / "emb" / f"{v}.npy") for v in a.variants}
    X = np.concatenate([emb[v][fit.row.values] for v in a.variants], 1) / np.sqrt(len(a.variants))
clf = LogisticRegression(C=a.C, max_iter=5000, class_weight="balanced").fit(X, fit.identity.values)

# side axis from DINOv2 raw-crop flip differences on the fit crops (no labels needed)
bb = Backbone("dinov2", ckpt=a.ckpt)
ims = [Image.open(p).convert("RGB") for p in fit.raw_path]
with torch.no_grad():
    e = bb.embed(ims, 32)
    ef = bb.embed([im.transpose(Image.FLIP_LEFT_RIGHT) for im in ims], 32)
d = e - ef
axis = fit_axis(d)
proj = d @ axis
side_thr = float(np.quantile(np.abs(proj), 0.15))

np.savez(out / "head.npz", coef=clf.coef_.astype(np.float32), intercept=clf.intercept_.astype(np.float32),
         classes=np.array(clf.classes_, dtype=str))  # str, не object: сервер грузит с allow_pickle=False
np.save(out / "side_axis.npy", axis.astype(np.float32))
# галерея: признаки всех эталонов (для новизны по сходству и регистрации новой особи без переобучения)
np.savez(out / "gallery.npz", X=X.astype(np.float16), ids=np.array(fit.identity.values, dtype=str))
version = f"dinov2L-raw+masked-logreg-{'+'.join(a.fit_splits)}-{time.strftime('%Y%m%dT%H%MZ', time.gmtime())}"
members = [dict(ckpt=str(Path(m) / "model" / "dinov2_ft.pt")) for m in a.members] if a.members else None
if members:
    version = version.replace("dinov2L-", f"dinov2L-ens{len(members)}-")
cfg = dict(model_version=version, backbone="dinov2", ckpt=a.ckpt, members=members, variants=a.variants, C=a.C,
           new_threshold=a.new_threshold, new_cos_threshold=a.new_cos, side_threshold=side_thr,
           side_positive="A", side_map={"A": "unknown", "B": "unknown"},  # задаётся после просмотра примеров
           fit_splits=a.fit_splits, manifest=a.manifest, n_fit=int(len(fit)))
(out / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
# examples for the human who sets side_map: strongest crops on each side of the axis
order = np.argsort(proj)
pd.DataFrame({"raw_path": fit.raw_path.values[np.r_[order[:6], order[-6:]]],
              "proj": proj[np.r_[order[:6], order[-6:]]]}).to_csv(out / "side_examples.csv", index=False)
print("bundle:", out, "version:", version)
