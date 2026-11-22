"""Pure-numpy matching, fusion and calibration (no torch needed — testable anywhere).

Terminology:
  gallery - crops with known identity (the reference archive)
  query   - a new crop to identify
Score of an identity for a query = max cosine similarity over that identity's gallery crops
(optionally mean of top-2, more robust to a single lucky match).
"""
from __future__ import annotations

import numpy as np


def l2n(x: np.ndarray) -> np.ndarray:
    return x / (np.linalg.norm(x, axis=-1, keepdims=True) + 1e-12)


def identity_scores(sim: np.ndarray, gal_ids: np.ndarray, identities: np.ndarray, mask: np.ndarray | None = None,
                    agg: str = "max") -> np.ndarray:
    """sim: (Q, G) similarities; mask: (Q, G) bool, False = gallery item not allowed for this query.
    Returns (Q, I) per-identity scores; -inf where an identity has no allowed gallery item."""
    Q = sim.shape[0]
    out = np.full((Q, len(identities)), -np.inf, dtype=np.float32)
    s = sim if mask is None else np.where(mask, sim, -np.inf)
    for j, ident in enumerate(identities):
        cols = np.where(gal_ids == ident)[0]
        if len(cols) == 0:
            continue
        sub = s[:, cols]
        if agg == "top2" and len(cols) >= 2:
            part = -np.sort(-sub, axis=1)[:, :2]
            v = np.where(np.isfinite(part[:, 1]), part.mean(1), part[:, 0])
        else:
            v = sub.max(1)
        out[:, j] = v
    return out


def best_gallery_items(sim_row: np.ndarray, gal_ids: np.ndarray, ident, k: int = 3, allowed=None):
    cols = np.where(gal_ids == ident)[0]
    if allowed is not None:
        cols = cols[allowed[cols]]
    return cols[np.argsort(-sim_row[cols])[:k]]


def zscore_rows(S: np.ndarray) -> np.ndarray:
    """Per-query standardisation over finite identity scores. Makes different descriptors comparable."""
    S = S.astype(np.float64)
    fin = np.isfinite(S)
    Z = np.full_like(S, -np.inf)
    for i in range(S.shape[0]):
        v = S[i, fin[i]]
        if len(v) == 0:
            continue
        sd = v.std() if len(v) > 1 else 1.0
        Z[i, fin[i]] = (v - v.mean()) / (sd + 1e-6)
    return Z


def fuse(score_mats: dict[str, np.ndarray], weights: dict[str, float]) -> np.ndarray:
    tot = None
    for k, w in weights.items():
        if w == 0:
            continue
        z = zscore_rows(score_mats[k]) * w
        tot = z if tot is None else tot + z
    return tot


def topk_hits(S: np.ndarray, true_idx: np.ndarray, ks=(1, 3, 5)) -> dict[str, float]:
    """true_idx: index of the correct identity per query (-1 = not in gallery; excluded here)."""
    ok = true_idx >= 0
    S, t = S[ok], true_idx[ok]
    if len(t) == 0:
        return {f"top{k}": float("nan") for k in ks}
    true_s = S[np.arange(len(t)), t]
    rank = (S > true_s[:, None]).sum(1)  # 0 = first
    res = {f"top{k}": float((rank < k).mean()) for k in ks}
    res["mrr"] = float((1.0 / (rank + 1)).mean())
    res["n"] = int(len(t))
    return res


def ranks_of_truth(S: np.ndarray, true_idx: np.ndarray) -> np.ndarray:
    r = np.full(len(true_idx), -1)
    ok = true_idx >= 0
    ts = S[ok, true_idx[ok]]
    r[ok] = (S[ok] > ts[:, None]).sum(1)
    return r


def weight_grid(names: list[str], step: float = 0.1):
    """All weight vectors on the simplex with given step."""
    n = len(names)
    units = int(round(1 / step))

    def rec(k, left):
        if k == n - 1:
            yield [left]
            return
        for a in range(left + 1):
            for rest in rec(k + 1, left - a):
                yield [a] + rest
    for v in rec(0, units):
        yield {nm: x / units for nm, x in zip(names, v)}


def pair_features(score_mats: dict[str, np.ndarray], names: list[str]) -> np.ndarray:
    """(Q, I, F): raw score + z-score + rank-gap-to-best per descriptor -> features for calibration."""
    feats = []
    for k in names:
        S = score_mats[k].astype(np.float64)
        Z = zscore_rows(S)
        best = np.where(np.isfinite(S), S, -np.inf).max(1, keepdims=True)
        S_f = np.where(np.isfinite(S), S, 0.0)
        Z_f = np.where(np.isfinite(Z), Z, -5.0)
        gap = np.where(np.isfinite(S), best - S, 2.0)
        feats += [S_f, Z_f, gap]
    return np.stack(feats, axis=-1)


class Calibrator:
    """Logistic regression over pair features -> P(query is this identity).

    This is the WildFusion idea in miniature: put heterogeneous similarity scores (several deep
    descriptors, local keypoint matches) on a common probabilistic scale, fit on held-out pairs.
    The probability is what we show to the specialist and what drives "new / unknown horse".
    """

    def __init__(self, names: list[str]):
        self.names = names
        self.lr = None

    def fit(self, score_mats, true_idx, valid=None):
        from sklearn.linear_model import LogisticRegression
        X = pair_features(score_mats, self.names)
        Q, I, Fd = X.shape
        y = np.zeros((Q, I))
        ok = true_idx >= 0
        y[np.where(ok)[0], true_idx[ok]] = 1
        avail = np.isfinite(score_mats[self.names[0]])
        if valid is not None:
            avail &= valid[:, None]
        Xf, yf = X[avail], y[avail]
        self.lr = LogisticRegression(C=1.0, class_weight="balanced", max_iter=2000).fit(Xf, yf)
        return self

    def predict(self, score_mats) -> np.ndarray:
        X = pair_features(score_mats, self.names)
        Q, I, Fd = X.shape
        p = self.lr.predict_proba(X.reshape(-1, Fd))[:, 1].reshape(Q, I)
        p[~np.isfinite(score_mats[self.names[0]])] = 0.0
        return p


def open_set_threshold(p_best: np.ndarray, is_known: np.ndarray, target_known_recall: float = 0.95) -> float:
    """Pick threshold on top-1 probability: below it we say "возможно новая/неизвестная особь".
    Chosen so that `target_known_recall` of known horses stay above it."""
    kp = np.sort(p_best[is_known])
    if len(kp) == 0:
        return 0.5
    return float(kp[int((1 - target_known_recall) * len(kp))])
