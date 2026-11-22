"""Offline test of the numpy part (no torch/GPU): synthetic "horses" with session-level drift.

python tests/test_offline.py
Checks that: discovery works on a folder layout; burst near-duplicates are excluded; fusion of two
noisy descriptors beats each single one; the calibrator gives probabilities; the HTML report is written.
"""
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.data import discover, summarize  # noqa: E402
from reid.evaluation import evaluate, write_report  # noqa: E402

rng = np.random.default_rng(0)
tmp = Path(tempfile.mkdtemp())
n_id, D = 25, 64
rows, A, B = [], [], []
proto = rng.normal(size=(n_id, D))
for i in range(n_id):
    n_sess = 1 if i < 3 else rng.integers(2, 5)  # 3 horses seen only once -> "unknown" queries
    for s in range(n_sess):
        drift = rng.normal(size=D) * 0.9  # season / angle change between sessions
        for k in range(rng.integers(2, 5)):  # burst: near-identical frames
            base = proto[i] + drift + rng.normal(size=D) * 0.05
            A.append(base + rng.normal(size=D) * 1.2)  # descriptor A
            B.append(base + rng.normal(size=D) * 1.2)  # descriptor B (independent noise)
            p = tmp / "data" / f"horse_{i:02d}" / f"s{s}_{k}.jpg"
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.fromarray((rng.random((40, 60, 3)) * 255).astype("uint8")).save(p)
            rows.append(dict(identity=f"horse_{i:02d}", session=f"horse_{i:02d}|s{s}", path=str(p),
                             raw_path=str(p), image_id=f"{i}_{s}_{k}", season="summer" if s % 2 else "winter",
                             w=300, h=200, n_dets=1))

meta = discover(str(tmp / "data"))
print(summarize(meta))
assert meta.identity.nunique() == n_id

crops = pd.DataFrame(rows)
embs = {"A": np.array(A, np.float32), "B": np.array(B, np.float32)}
out = evaluate(crops, embs, dup_thr=0.999)
m = out["metrics"]
print("single:", m["single"])
print("fused:", m["fused"])
print("weights:", m["weights_final"], "open_set:", m["open_set"])
assert m["n_queries_unknown"] > 0
assert m["fused"]["equal_weights"]["top1"] >= max(v["top1"] for v in m["single"].values()) - 0.02
assert 0 <= out["S_final"][np.isfinite(out["S_final"])].max() <= 1

# leakage check: WITHOUT session exclusion bursts make accuracy look much higher
crops_leaky = crops.assign(session=[f"x{i}" for i in range(len(crops))], image_id=[f"y{i}" for i in range(len(crops))])
leaky = evaluate(crops_leaky, embs, dup_thr=1.01)["metrics"]["single"]["A"]["top1"]
print(f"top1 descriptor A: честно={m['single']['A']['top1']:.3f}  с утечкой серий={leaky:.3f}")
assert leaky > m["single"]["A"]["top1"]

write_report(out, embs, "raw_path", tmp / "report.html", n_fail=5, n_ok=3)
assert (tmp / "report.html").stat().st_size > 1000
print("OK", tmp)

# viewpoint: synthetic "facing" direction must be recovered without labels
from reid.viewpoint import assign_sides, fit_axis  # noqa: E402
face = rng.normal(size=32); face /= np.linalg.norm(face)
true = rng.choice([1, -1], size=300)
dvec = true[:, None] * face[None] * 0.5 + rng.normal(size=(300, 32)) * 0.1
side, sc = assign_sides(dvec, fit_axis(dvec), 0.1)
known = side != "unknown"
agree = ((side[known] == "A") == (true[known] == 1)).mean()
agree = max(agree, 1 - agree)
print(f"viewpoint agreement: {agree:.3f}")
assert agree > 0.95
