"""Inference engine shared by the Streamlit app and the batch CLI.

Gallery = labeled crops in work/crops.csv + their embeddings in work/emb.
Confirmed answers from the specialist are appended to the gallery (the archive grows and
the system gets better with use — "human in the loop").
"""
from __future__ import annotations

import json
import pickle
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image

from .matching import fuse, identity_scores, l2n


@dataclass
class Candidate:
    identity: str
    score: float  # calibrated probability if available, else fused z-score
    raw: dict = field(default_factory=dict)  # per-descriptor identity scores
    ref_crops: list = field(default_factory=list)  # gallery row indices, best first
    local_matches: int | None = None


class Engine:
    def __init__(self, work: str, device=None, load_local: bool = True):
        self.work = Path(work)
        self.crops = pd.read_csv(self.work / "crops.csv", keep_default_na=False)
        self.fusion = json.loads((self.work / "model" / "fusion.json").read_text())
        cal_p = self.work / "model" / "calibrator.pkl"
        self.cal = pickle.load(open(cal_p, "rb")) if cal_p.exists() else None
        self.emb_names = [n for n in self.fusion["names"] if n != "local"]
        self.embs = {n: np.load(self.work / "emb" / f"{n}.npy") for n in self.emb_names}
        self.device = device
        self._backbones = {}
        self._detector = None
        self.local = None
        if load_local and self.fusion.get("use_local"):
            try:
                from .local import LocalMatcher
                self.local = LocalMatcher(device=device, cache_dir=str(self.work / "local_cache"))
            except Exception as e:
                print("local matcher unavailable:", e)
        if self.local is None and self.cal is not None and "local" in self.cal.names:
            print("calibrator expects local matches but they are off -> showing fused scores instead of %")
            self.cal = None
        self.vp = None
        vp_p = self.work / "model" / "viewpoint.npz"
        if self.fusion.get("side_aware") and vp_p.exists() and "side" in self.crops.columns:
            z = np.load(vp_p, allow_pickle=True)
            self.vp = dict(axis=z["axis"], thr=float(z["thr"]), a_is=str(z["a_is"]), backbone=str(z["backbone"]))
        self._refresh()

    def query_side(self, masked: Image.Image) -> str:
        if self.vp is None:
            return "unknown"
        from PIL import ImageOps
        bb = self.backbone(self.vp["backbone"] + "_x")
        e = bb.embed([masked, ImageOps.mirror(masked)])
        s = float((e[0] - e[1]) @ self.vp["axis"])
        a, b = self.vp["a_is"], ("right" if self.vp["a_is"] == "left" else "left")
        return a if s > self.vp["thr"] else b if s < -self.vp["thr"] else "unknown"

    # ------------------------------------------------------------------ gallery
    def _refresh(self):
        self.gal = np.where(self.crops.identity.to_numpy() != "")[0]
        self.gal_ids = self.crops.identity.to_numpy()[self.gal]
        self.identities = np.array(sorted(set(self.gal_ids)))
        self.gal_E = {n: l2n(self.embs[n][self.gal]) for n in self.emb_names}

    def backbone(self, name):
        bb = name.rsplit("_", 1)[0]
        if bb not in self._backbones:
            from .backbones import Backbone
            ckpt = self.work / "model" / f"{bb}_ft.pt"
            base = bb[:-3] if bb.endswith("_ft") else bb
            self._backbones[bb] = Backbone(base, self.device, ckpt=str(ckpt) if bb.endswith("_ft") else None)
        return self._backbones[bb]

    def detector(self):
        if self._detector is None:
            from .detect import HorseDetector
            self._detector = HorseDetector()
        return self._detector

    def detect(self, img: Image.Image):
        return self.detector()(img)

    def embed_crop(self, raw: Image.Image, masked: Image.Image) -> dict:
        out = {}
        for n in self.emb_names:
            var = n.rsplit("_", 1)[1]
            out[n] = l2n(self.backbone(n).embed([masked if var == "masked" else raw])[0])
        return out

    # ------------------------------------------------------------------ identify
    def identify(self, raw: Image.Image, masked: Image.Image, k: int = 5, q_emb: dict | None = None):
        q_emb = q_emb or self.embed_crop(raw, masked)
        self.last_side = self.query_side(masked)
        allow = None
        if self.vp is not None and self.last_side != "unknown":
            gs = self.crops["side"].astype(str).to_numpy()[self.gal]
            allow = ((gs == self.last_side) | (gs == "unknown") | (gs == "") | (gs == "nan"))[None, :]
            if not allow.any():
                allow = None
        sims = {n: (self.gal_E[n] @ q_emb[n])[None, :] for n in self.emb_names}
        mats = {n: identity_scores(sims[n], self.gal_ids, self.identities, allow, agg=self.fusion.get("agg", "max"))
                for n in self.emb_names}
        w = {n: v for n, v in self.fusion["weights"].items() if n != "local"}
        S = fuse(mats, w)[0] if any(w.values()) else mats[self.emb_names[0]][0]
        ref_sim = sum(sims[n][0] * max(w.get(n, 0), 1e-3) for n in self.emb_names)

        local_counts = None
        if self.local is not None:
            local_counts = np.zeros(len(self.identities), np.float32)
            fq = self.local.features(masked)
            for j in np.argsort(-S)[: self.fusion.get("shortlist", 10)]:
                if not np.isfinite(S[j]):
                    continue
                cols = np.where(self.gal_ids == self.identities[j])[0]
                if allow is not None:
                    cols = cols[allow[0, cols]]
                cols = cols[np.argsort(-ref_sim[cols])[: self.fusion.get("local_per_id", 2)]]
                best = 0
                for c in cols:
                    row = self.crops.iloc[self.gal[c]]
                    fc = self.local.features(Image.open(row.masked_path).convert("RGB"), row.crop_id)
                    best = max(best, self.local.match(fq, fc)[0])
                local_counts[j] = best
            mats["local"] = np.log1p(local_counts)[None, :]
            if self.fusion["weights"].get("local", 0) > 0:
                S = fuse(mats, self.fusion["weights"])[0]

        P = self.cal.predict(mats)[0] if self.cal is not None else None
        final = P if P is not None else S
        order = np.argsort(-final)[:k]
        cands = []
        for j in order:
            cols = np.where(self.gal_ids == self.identities[j])[0]
            if allow is not None and allow[0, cols].any():
                cols = cols[allow[0, cols]]
            cols = cols[np.argsort(-ref_sim[cols])][:4]
            cands.append(Candidate(identity=str(self.identities[j]), score=float(final[j]),
                                   raw={n: float(mats[n][0, j]) for n in mats},
                                   ref_crops=[int(self.gal[c]) for c in cols],
                                   local_matches=None if local_counts is None else int(local_counts[j])))
        thr = (self.fusion.get("open_set") or {}).get("threshold")
        maybe_new = P is not None and thr is not None and cands and cands[0].score < thr
        return cands, maybe_new, q_emb

    # ------------------------------------------------------------------ feedback loop
    def add_to_gallery(self, raw: Image.Image, masked: Image.Image, identity: str, q_emb: dict,
                       source: str = "app", user_choice_rank: int | None = None):
        cid = f"user_{uuid.uuid4().hex[:10]}"
        rp, mp = self.work / "crops/raw" / f"{cid}.jpg", self.work / "crops/masked" / f"{cid}.jpg"
        rp.parent.mkdir(parents=True, exist_ok=True)
        mp.parent.mkdir(parents=True, exist_ok=True)
        raw.save(rp, quality=92)
        masked.save(mp, quality=92)
        row = dict(crop_id=cid, image_id=cid, path=source, identity=identity, session=f"{identity}|{cid}",
                   season="unknown", timestamp="", det_idx=0, n_dets=1, det_conf=1.0, x1=0, y1=0,
                   x2=raw.size[0], y2=raw.size[1], w=raw.size[0], h=raw.size[1], raw_path=str(rp), masked_path=str(mp),
                   side=getattr(self, "last_side", "unknown"))
        self.crops = pd.concat([self.crops, pd.DataFrame([row])], ignore_index=True)
        for n in self.emb_names:
            self.embs[n] = np.concatenate([self.embs[n], q_emb[n][None].astype(np.float32)])
            np.save(self.work / "emb" / f"{n}.npy", self.embs[n])
        self.crops.to_csv(self.work / "crops.csv", index=False)
        log = self.work / "feedback_log.csv"
        pd.DataFrame([dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), crop_id=cid, identity=identity,
                           chosen_rank=user_choice_rank, source=source)]).to_csv(
            log, mode="a", header=not log.exists(), index=False)
        self._refresh()
        return cid
