"""Local keypoint matching (ALIKED + LightGlue) for re-ranking the shortlist and for *explaining* a match.

Global descriptors find "a horse that looks similar"; local matches check that specific details
(scars, mane shape, leg stripes, dorsal stripe pattern, ear notches) line up. In the WildFusion
paper adding local matching gave +8.5 pp average accuracy over MegaDescriptor alone.
The match visualisation is also the best "why" picture for the jury and the specialist.

pip install git+https://github.com/cvg/LightGlue.git
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import torch
from PIL import Image


class LocalMatcher:
    def __init__(self, device=None, max_kp: int = 2048, resize: int = 768, cache_dir: str | None = None):
        from lightglue import ALIKED, LightGlue
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.extractor = ALIKED(max_num_keypoints=max_kp).eval().to(self.device)
        self.matcher = LightGlue(features="aliked").eval().to(self.device)
        self.resize = resize
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._mem = {}

    @staticmethod
    def _to_tensor(im: Image.Image) -> torch.Tensor:
        a = np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
        return torch.from_numpy(a).permute(2, 0, 1)

    @torch.inference_mode()
    def features(self, im: Image.Image, key: str | None = None):
        if key is not None:
            if key in self._mem:
                return self._mem[key]
            if self.cache_dir is not None and (self.cache_dir / f"{key}.pt").exists():
                f = torch.load(self.cache_dir / f"{key}.pt", map_location=self.device)
                self._mem[key] = f
                return f
        f = self.extractor.extract(self._to_tensor(im).to(self.device), resize=self.resize)
        if key is not None:
            self._mem[key] = f
            if self.cache_dir is not None:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                torch.save({k: v.cpu() for k, v in f.items()}, self.cache_dir / f"{key}.pt")
        return f

    @torch.inference_mode()
    def match(self, f0, f1, min_conf: float = 0.2):
        """Returns (n_confident_matches, kpts0 (K,2), kpts1 (K,2), scores (K,))."""
        f0 = {k: v.to(self.device) for k, v in f0.items()}
        f1 = {k: v.to(self.device) for k, v in f1.items()}
        out = self.matcher({"image0": f0, "image1": f1})
        m = out["matches"][0]
        s = out["scores"][0]
        keep = s > min_conf
        m, s = m[keep], s[keep]
        k0 = f0["keypoints"][0][m[:, 0]].cpu().numpy()
        k1 = f1["keypoints"][0][m[:, 1]].cpu().numpy()
        return int(len(m)), k0, k1, s.cpu().numpy()

    def score(self, im0, im1, key0=None, key1=None) -> float:
        n, *_ = self.match(self.features(im0, key0), self.features(im1, key1))
        return float(n)


def draw_matches(im0: Image.Image, im1: Image.Image, k0: np.ndarray, k1: np.ndarray, scores=None,
                 max_lines: int = 80, height: int = 360) -> Image.Image:
    """Side-by-side picture with match lines (for the UI / slides)."""
    import cv2
    def rs(im):
        w, h = im.size
        s = height / h
        return im.resize((int(w * s), height)), s
    a, sa = rs(im0)
    b, sb = rs(im1)
    canvas = np.concatenate([np.asarray(a), np.asarray(b)], axis=1).copy()
    off = a.size[0]
    order = np.argsort(-scores)[:max_lines] if scores is not None and len(scores) else np.arange(min(len(k0), max_lines))
    for i in order:
        p0 = (int(k0[i, 0] * sa), int(k0[i, 1] * sa))
        p1 = (int(k1[i, 0] * sb) + off, int(k1[i, 1] * sb))
        c = scores[i] if scores is not None else 1.0
        col = (int(255 * (1 - c)), int(255 * c), 60)
        cv2.line(canvas, p0, p1, col, 1, cv2.LINE_AA)
        cv2.circle(canvas, p0, 2, col, -1)
        cv2.circle(canvas, p1, 2, col, -1)
    return Image.fromarray(canvas)
