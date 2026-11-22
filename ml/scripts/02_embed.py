"""Step 2: global embeddings for every crop, for every backbone and crop variant.

python scripts/02_embed.py --work work --backbones miewid mega dinov2 --variants masked raw
Result: work/emb/<backbone>_<variant>.npy, rows aligned with work/crops.csv
"""
import argparse
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.backbones import Backbone  # noqa: E402
from reid.detect import load_rgb  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", default="work")
ap.add_argument("--backbones", nargs="+", default=["miewid", "mega", "dinov2"])
ap.add_argument("--variants", nargs="+", default=["masked", "raw"])
ap.add_argument("--batch", type=int, default=16)
ap.add_argument("--flip-tta", action="store_true")
ap.add_argument("--ckpt", default=None, help="дообученные веса (только для одного бэкбона)")
ap.add_argument("--suffix", default="", help="добавить к имени файла, напр. _ft")
a = ap.parse_args()

work = Path(a.work)
crops = pd.read_csv(work / "crops.csv")
(work / "emb").mkdir(exist_ok=True)
for bb in a.backbones:
    try:
        model = Backbone(bb, ckpt=a.ckpt)
    except Exception as e:
        print(f"!! {bb} не загрузился: {e}")
        continue
    for var in a.variants:
        col = f"{var}_path"
        out = work / "emb" / f"{bb}{a.suffix}_{var}.npy"
        t0 = time.time()
        feats = []
        paths = crops[col].tolist()
        for i in tqdm(range(0, len(paths), 256), desc=f"{bb}/{var}"):
            ims = [load_rgb(p) for p in paths[i:i + 256]]
            feats.append(model.embed(ims, a.batch, a.flip_tta))
        E = np.concatenate(feats)
        np.save(out, E)
        print(f"{out.name}: {E.shape}, {time.time() - t0:.0f}s")
    del model
