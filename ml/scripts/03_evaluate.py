"""Step 3: honest evaluation, choose fusion weights, fit calibrator, write HTML report.

python scripts/03_evaluate.py --work work                       # all embeddings found in work/emb
python scripts/03_evaluate.py --work work --use miewid_masked mega_masked dinov2_masked
python scripts/03_evaluate.py --work work --local --shortlist 10  # + ALIKED/LightGlue re-ranking

Saves work/model/{fusion.json, calibrator.pkl} used by the app, and work/report/report.html.
"""
import argparse
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.evaluation import evaluate, write_report  # noqa: E402
from reid.matching import fuse, l2n  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", default="work")
ap.add_argument("--use", nargs="*", default=None, help="имена файлов из work/emb без .npy")
ap.add_argument("--agg", default="max", choices=["max", "top2"])
ap.add_argument("--dup-thr", type=float, default=0.95)
ap.add_argument("--local", action="store_true")
ap.add_argument("--shortlist", type=int, default=10)
ap.add_argument("--local-per-id", type=int, default=2, help="сколько эталонов каждой особи матчить локально")
ap.add_argument("--max-queries", type=int, default=0, help="ограничить число запросов для local (0 = все)")
ap.add_argument("--report-img", default="raw_path")
ap.add_argument("--side-aware", action="store_true", help="сравнивать только фото одного бока (нужен 05_viewpoint.py)")
ap.add_argument("--ablation", action="store_true", help="напечатать все одиночные эмбеддинги отдельно")
a = ap.parse_args()

work = Path(a.work)
crops_all = pd.read_csv(work / "crops.csv", keep_default_na=False)
lab = crops_all[crops_all.identity != ""].index.to_numpy()
crops = crops_all.loc[lab].reset_index(drop=True)
names = a.use or sorted(p.stem for p in (work / "emb").glob("*.npy"))
embs = {n: np.load(work / "emb" / f"{n}.npy")[lab] for n in names}
print("эмбеддинги:", {k: v.shape for k, v in embs.items()})

if a.ablation:
    for n in names:
        o = evaluate(crops, {n: embs[n]}, dup_thr=a.dup_thr, agg=a.agg, side_aware=a.side_aware)
        print(f"{n:28s}", o["metrics"]["single"][n])

out = evaluate(crops, embs, dup_thr=a.dup_thr, agg=a.agg, side_aware=a.side_aware)
m = out["metrics"]
print(json.dumps({k: m[k] for k in ("n_crops", "n_identities", "n_queries_known", "n_queries_unknown",
                                    "n_sessions", "single", "fused", "weights_final", "open_set")},
                 ensure_ascii=False, indent=1, default=str))

if a.local:
    from PIL import Image
    from reid.local import LocalMatcher
    lm = LocalMatcher(cache_dir=str(work / "local_cache"))
    ids = crops.identity.to_numpy()
    identities = out["identities"]
    S_glob = fuse(out["score_mats"], m["weights_final"])
    E = l2n(embs[names[0]])
    L = np.zeros(S_glob.shape, np.float32)
    qs = np.arange(len(crops))
    if a.max_queries:
        qs = np.random.default_rng(0).permutation(qs)[:a.max_queries]
    img_col = "masked_path"
    for qi in tqdm(qs, desc="local"):
        fq = lm.features(Image.open(crops.loc[qi, img_col]).convert("RGB"), crops.loc[qi, "crop_id"])
        for j in np.argsort(-S_glob[qi])[:a.shortlist]:
            if not np.isfinite(S_glob[qi, j]):
                continue
            cols = np.where((ids == identities[j]) & out["mask"][qi])[0]
            cols = cols[np.argsort(-(E[cols] @ E[qi]))[:a.local_per_id]]
            best = 0
            for c in cols:
                fc = lm.features(Image.open(crops.loc[c, img_col]).convert("RGB"), crops.loc[c, "crop_id"])
                best = max(best, lm.match(fq, fc)[0])
            L[qi, j] = best
    if a.max_queries:  # evaluate only on matched subset
        sub = np.sort(qs)
        crops_s = crops.loc[sub].reset_index(drop=True)
        out = evaluate(crops_s, {k: v[sub] for k, v in embs.items()}, local=L[sub], dup_thr=a.dup_thr, agg=a.agg, side_aware=a.side_aware)
        crops = crops_s
        embs = {k: v[sub] for k, v in embs.items()}
    else:
        out = evaluate(crops, embs, local=L, dup_thr=a.dup_thr, agg=a.agg, side_aware=a.side_aware)
    m = out["metrics"]
    print("== с локальным матчингом ==")
    print(json.dumps({k: m[k] for k in ("single", "fused", "weights_final", "open_set")}, ensure_ascii=False,
                     indent=1, default=str))

(work / "model").mkdir(exist_ok=True)
fusion = dict(names=[n for n in out["names"]], weights=m["weights_final"], agg=a.agg,
              open_set=m.get("open_set"), use_local="local" in out["names"], shortlist=a.shortlist,
              local_per_id=a.local_per_id, side_aware=a.side_aware)
(work / "model" / "fusion.json").write_text(json.dumps(fusion, ensure_ascii=False, indent=1, default=str))
if out["calibrator"] is not None:
    pickle.dump(out["calibrator"], open(work / "model" / "calibrator.pkl", "wb"))
(work / "report").mkdir(exist_ok=True)
(work / "report" / "metrics.json").write_text(json.dumps(m, ensure_ascii=False, indent=1, default=str))
out["per_query"].to_csv(work / "report" / "per_query.csv", index=False)
write_report(out, embs, a.report_img, work / "report" / "report.html")
print("отчёт:", work / "report" / "report.html")
