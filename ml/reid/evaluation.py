"""Honest evaluation protocol + reports.

Protocol ("leave-one-session-out"):
  * every labeled crop is a query;
  * the gallery for that query = all labeled crops EXCEPT those from the same session
    (same burst / same encounter / near-duplicate) and the same source photo;
  * if the query's identity has no other session, the correct answer is "not in the archive"
    -> these queries test the open-set threshold ("возможно, новая особь").
Without this, consecutive frames of a burst make any model look ~100% accurate — the jury
explicitly asks about errors "из-за похожих кадров".
"""
from __future__ import annotations

import base64
import io
import json
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from .matching import (Calibrator, fuse, identity_scores, l2n, open_set_threshold, ranks_of_truth, topk_hits,
                       weight_grid)


# ----------------------------------------------------------------------------- sessions
def merge_near_duplicates(crops: pd.DataFrame, emb: np.ndarray, thr: float = 0.95) -> np.ndarray:
    """Union sessions of same-identity crops whose embeddings are near-identical."""
    sess = crops["session"].astype(str).to_numpy().copy()
    parent = {s: s for s in set(sess)}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    E = l2n(emb)
    for ident, g in crops.groupby("identity"):
        if ident == "" or len(g) < 2:
            continue
        idx = g.index.to_numpy()
        S = E[idx] @ E[idx].T
        ii, jj = np.where(np.triu(S, 1) > thr)
        for a, b in zip(idx[ii], idx[jj]):
            ra, rb = find(sess[a]), find(sess[b])
            if ra != rb:
                parent[ra] = rb
    return np.array([find(s) for s in sess])


def build_mask(crops: pd.DataFrame, sessions: np.ndarray) -> np.ndarray:
    """(Q, G) allowed-gallery mask for all labeled crops acting as queries."""
    sess = np.asarray(sessions)
    img = crops["image_id"].to_numpy()
    allowed = (sess[:, None] != sess[None, :]) & (img[:, None] != img[None, :])
    return allowed


# ----------------------------------------------------------------------------- main eval
def evaluate(crops: pd.DataFrame, embs: dict[str, np.ndarray], local: np.ndarray | None = None,
             dup_thr: float = 0.95, agg: str = "max", seed: int = 0, side_aware: bool = False):
    """crops: labeled crops only (index 0..N-1). embs: name -> (N, D).
    local: optional (N, I) matrix of local-match counts (0 where not computed).
    Returns dict with metrics, per-query results, chosen weights, fitted calibrator."""
    crops = crops.reset_index(drop=True)
    ids = crops["identity"].to_numpy()
    identities = np.array(sorted(set(ids)))
    id2i = {k: i for i, k in enumerate(identities)}
    ref = embs[next(iter(embs))]
    sessions = merge_near_duplicates(crops, ref, dup_thr)
    mask = build_mask(crops, sessions)
    if side_aware and "side" in crops.columns:
        from .viewpoint import same_side_mask
        mask &= same_side_mask(crops["side"].to_numpy(), crops["side"].to_numpy())

    score_mats = {}
    for name, E in embs.items():
        E = l2n(E)
        score_mats[name] = identity_scores(E @ E.T, ids, identities, mask, agg=agg)
    if local is not None:
        avail = np.isfinite(score_mats[next(iter(embs))])
        score_mats["local"] = np.where(avail, np.log1p(local), -np.inf)

    true_idx = np.array([id2i[k] for k in ids])
    # identity reachable in gallery?
    reachable = np.isfinite(score_mats[next(iter(embs))][np.arange(len(ids)), true_idx])
    true_eval = np.where(reachable, true_idx, -1)

    res = {"n_crops": int(len(crops)), "n_identities": int(len(identities)),
           "n_queries_known": int(reachable.sum()), "n_queries_unknown": int((~reachable).sum()),
           "n_sessions": int(len(set(sessions))), "single": {}, "fused": {}}
    for name, S in score_mats.items():
        res["single"][name] = topk_hits(S, true_eval)

    # --- fusion weights: 2-fold by session so weights are never tuned on the queries they score
    names = list(score_mats)
    rng = np.random.default_rng(seed)
    uniq = np.array(sorted(set(sessions)))
    fold_of_sess = dict(zip(uniq, rng.integers(0, 2, len(uniq))))
    fold = np.array([fold_of_sess[s] for s in sessions])
    grid = list(weight_grid(names, 0.1 if len(names) <= 4 else 0.2))

    def best_w(sel):
        best, bw = -1, None
        te = np.where(sel, true_eval, -1)
        for w in grid:
            m = topk_hits(fuse(score_mats, w), te)
            key = m["top1"] + 0.3 * m["top5"]
            if key > best:
                best, bw = key, w
        return bw

    S_oof = np.full(score_mats[names[0]].shape, -np.inf)
    fold_w = []
    for f in (0, 1):
        w = best_w(fold != f)
        fold_w.append(w)
        S_f = fuse(score_mats, w)
        S_oof[fold == f] = S_f[fold == f]
    res["fused"]["equal_weights"] = topk_hits(fuse(score_mats, {n: 1.0 for n in names}), true_eval)
    res["fused"]["tuned_out_of_fold"] = topk_hits(S_oof, true_eval)
    final_w = best_w(np.ones(len(fold), bool))
    res["weights_final"] = final_w
    res["weights_per_fold"] = fold_w

    # --- calibration (out-of-fold) + open-set threshold
    P_oof = np.zeros_like(S_oof)
    try:
        for f in (0, 1):
            cal = Calibrator(names).fit(score_mats, true_eval, valid=(fold != f))
            P_f = cal.predict(score_mats)
            P_oof[fold == f] = P_f[fold == f]
        res["fused"]["calibrated_out_of_fold"] = topk_hits(np.where(np.isfinite(S_oof), P_oof, -np.inf), true_eval)
        calibrator = Calibrator(names).fit(score_mats, true_eval)
        p_best = P_oof.max(1)
        thr = open_set_threshold(p_best, reachable, 0.95)
        unk_flagged = float((p_best[~reachable] < thr).mean()) if (~reachable).any() else float("nan")
        res["open_set"] = {"threshold": thr, "known_kept": 0.95, "unknown_flagged": unk_flagged}
        S_final = np.where(np.isfinite(S_oof), P_oof, -np.inf)
    except Exception as e:  # e.g. too few positives
        print("calibration skipped:", e)
        calibrator, S_final = None, S_oof
        p_best = np.zeros(len(ids))
        res["open_set"] = None

    ranks = ranks_of_truth(S_final, true_eval)
    order = np.argsort(-S_final, axis=1)[:, :5]
    per_q = crops.copy()
    per_q["session_merged"] = sessions
    per_q["reachable"] = reachable
    per_q["rank"] = ranks
    per_q["pred1"] = identities[order[:, 0]]
    per_q["top5"] = [";".join(identities[r]) for r in order]
    per_q["p_best"] = p_best
    res["breakdown"] = breakdowns(per_q)
    return dict(metrics=res, per_query=per_q, identities=identities, score_mats=score_mats,
                S_final=S_final, mask=mask, calibrator=calibrator, names=names)


def _acc(g):
    g = g[g.reachable]
    if len(g) == 0:
        return pd.Series({"n": 0, "top1": np.nan, "top5": np.nan})
    return pd.Series({"n": len(g), "top1": (g["rank"] == 0).mean(), "top5": (g["rank"] < 5).mean()})


def breakdowns(pq: pd.DataFrame) -> dict:
    out = {}
    out["by_season"] = pq.groupby("season")[["reachable", "rank"]].apply(_acc).round(3).to_dict("index")
    size = np.sqrt(pq["w"] * pq["h"])
    pq = pq.assign(size_bucket=pd.cut(size, [0, 150, 300, 600, 1e9], labels=["<150px", "150-300", "300-600", ">600"]))
    out["by_crop_size"] = pq.groupby("size_bucket", observed=True)[["reachable", "rank"]].apply(_acc).round(3).to_dict("index")
    pq = pq.assign(group_photo=pq["n_dets"] > 1)
    if "side" in pq.columns:
        out["by_side"] = pq.groupby("side")[["reachable", "rank"]].apply(_acc).round(3).to_dict("index")
    out["by_group_photo"] = pq.groupby("group_photo")[["reachable", "rank"]].apply(_acc).round(3).to_dict("index")
    per_id = pq.groupby("identity")[["reachable", "rank"]].apply(_acc).sort_values("top1")
    out["worst_identities"] = per_id[per_id.n > 0].head(10).round(3).to_dict("index")
    wrong = pq[(pq.reachable) & (pq["rank"] > 0)]
    out["confusions"] = [f"{a} -> {b}: {c}" for (a, b), c in Counter(zip(wrong.identity, wrong.pred1)).most_common(15)]
    return out


# ----------------------------------------------------------------------------- HTML report
def _thumb_b64(path, side=220):
    from PIL import Image
    try:
        im = Image.open(path).convert("RGB")
        im.thumbnail((side, side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return ""


def write_report(out: dict, embs: dict, img_col: str, path: str | Path, n_fail: int = 80, n_ok: int = 30, seed: int = 0):
    """Self-contained HTML (images inlined): metrics, breakdowns, failure gallery, success gallery."""
    pq, identities, S, mask = out["per_query"], out["identities"], out["S_final"], out["mask"]
    E = l2n(embs[next(iter(embs))])
    ids = pq["identity"].to_numpy()
    m = out["metrics"]

    def best_crop(qi, ident):
        cols = np.where((ids == ident) & mask[qi])[0]
        if len(cols) == 0:
            return None
        return cols[np.argmax(E[cols] @ E[qi])]

    def row(qi):
        r = pq.iloc[qi]
        order = np.argsort(-S[qi])[:5]
        cells = [f"<td><img src='{_thumb_b64(r[img_col])}'><br><b>запрос</b><br>{r.identity}<br>"
                 f"{r.season}, {int(r.w)}x{int(r.h)}px</td>"]
        for j in order:
            c = best_crop(qi, identities[j])
            ok = identities[j] == r.identity
            img = _thumb_b64(pq.iloc[c][img_col]) if c is not None else ""
            cells.append(f"<td class='{'ok' if ok else ''}'><img src='{img}'><br>{identities[j]}<br>"
                         f"score={S[qi, j]:.3f}</td>")
        if r.reachable and r["rank"] >= 5:
            c = best_crop(qi, r.identity)
            if c is not None:
                cells.append(f"<td class='ok'><img src='{_thumb_b64(pq.iloc[c][img_col])}'><br>истинная: "
                             f"{r.identity}<br>ранг {r['rank'] + 1}</td>")
        return "<tr>" + "".join(cells) + "</tr>"

    rng = np.random.default_rng(seed)
    fails = np.where(pq.reachable & (pq["rank"] > 0))[0]
    oks = np.where(pq.reachable & (pq["rank"] == 0))[0]
    fails = rng.permutation(fails)[:n_fail]
    oks = rng.permutation(oks)[:n_ok]
    css = ("body{font-family:sans-serif;margin:20px} td{vertical-align:top;font-size:12px;padding:4px;"
           "text-align:center} img{max-width:220px;max-height:220px} .ok{background:#cfc} pre{background:#f4f4f4;"
           "padding:10px}")
    html = [f"<html><head><meta charset='utf-8'><style>{css}</style></head><body>",
            "<h1>Отчёт: распознавание лошадей Пржевальского</h1>",
            "<p>Протокол: запрос сравнивается только с фото из <b>других</b> серий съёмки "
            "(серии и почти-дубликаты исключены).</p>",
            f"<pre>{json.dumps({k: m[k] for k in m if k != 'breakdown'}, ensure_ascii=False, indent=2, default=str)}</pre>",
            "<h2>Разбивки</h2>",
            f"<pre>{json.dumps(m['breakdown'], ensure_ascii=False, indent=2, default=str)}</pre>",
            f"<h2>Ошибки ({len(fails)} из {int((pq.reachable & (pq['rank'] > 0)).sum())})</h2><table>"]
    html += [row(i) for i in fails]
    html += [f"</table><h2>Удачные примеры</h2><table>"] + [row(i) for i in oks] + ["</table></body></html>"]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(html), encoding="utf-8")
