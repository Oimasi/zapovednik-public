"""Unsupervised left/right profile detection (case requirement: separate reference sets for left and right flanks,
automatic viewpoint detection before comparison).

Idea: for a crop x and its mirror flip(x), d(x) = E(x) - E(flip(x)) changes sign under flipping: d(flip x) = -d(x).
For horses facing one way the difference vectors point roughly one way, for the other side the opposite way.
The first principal direction of {d(x)} (made symmetric by adding -d) separates the two profiles without any labels.
Frontal / rear / ambiguous views project near 0 -> 'unknown' (compared against everything).
Which sign is "left" is decided by one look at a few examples (or --flip-sign), it only matters for display.
"""
from __future__ import annotations

import numpy as np


def fit_axis(d: np.ndarray) -> np.ndarray:
    """d: (N, D) difference vectors. Returns unit axis (D,)."""
    X = np.concatenate([d, -d])  # symmetric -> mean 0, PCA finds the facing direction
    X = X - X.mean(0)
    # power iteration on covariance (cheap, no sklearn needed)
    v = np.random.default_rng(0).normal(size=X.shape[1])
    for _ in range(50):
        v = X.T @ (X @ v)
        v /= np.linalg.norm(v) + 1e-12
    return v


def assign_sides(d: np.ndarray, axis: np.ndarray, unknown_quantile: float = 0.15):
    """Returns (side array of 'A'/'B'/'unknown', projection scores)."""
    s = d @ axis
    thr = np.quantile(np.abs(s), unknown_quantile)
    side = np.where(s > thr, "A", np.where(s < -thr, "B", "unknown"))
    return side, s


def same_side_mask(q_side: np.ndarray, g_side: np.ndarray) -> np.ndarray:
    """(Q, G) True where comparison is allowed: same side, or either is unknown."""
    q = np.asarray(q_side)[:, None]
    g = np.asarray(g_side)[None, :]
    return (q == g) | (q == "unknown") | (g == "unknown")
