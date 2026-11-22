"""Inference service for the backend (контракт v2, без requestId/createdAt — их ставит backend).

MODEL_TOKEN=... python serve/model_server.py --bundle bundles/v1 --catalog catalog.json [--port 18702]

Listens on 127.0.0.1 only. All routes except GET /health need `Authorization: Bearer $MODEL_TOKEN`.
  POST /detect    multipart: image                       -> {imageW, imageH, instances[], model_version}
  POST /identify  multipart: image, box (JSON, доли 0..1) -> {side, candidates[], isNewSuspected, target, model_version}
  POST /register  multipart: name, individualId, image_0..image_9 (3-10 фото), boxes (JSON-массив рамок, опц.)
                  -> {individualId, name, n_used, model_version, warnings[]}  новая особь без дообучения энкодера
  POST /feedback  multipart: featureId (из ответа /identify), individualId (пусто = отменить выбор) -> {ok, n_confirmed}
                  выбор человека учитывается сразу и без переобучения: подтверждённое фото становится эталоном
                  (подтягивает похожие снимки к этой особи); повторный вызов с тем же featureId меняет выбор.
  PUT/GET /catalog-jobs/{jobId}, POST /catalog-jobs/{jobId}/activate: асинхронный режим --catalog-jobs (см. README).
GPU work is serialized with one lock (batch=1); requests queue instead of competing for VRAM.
"""
import argparse
import re
import hmac
import io
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid.detect import Detection, HorseDetector, make_crops  # noqa: E402
from serve.catalog_jobs import CatalogError, CatalogJobs, LIMITS  # noqa: E402
from serve.catalog_snapshot import Snapshot, base_fingerprint, catalog_ids  # noqa: E402

MAX_BODY = 25 * 1024 * 1024
MAX_PIXELS = 60_000_000
MAX_POLY = 64
REG_MIN, REG_MAX = 3, 10


class Model:
    def __init__(self, bundle: Path, catalog: Path | None, state: Path | None = None,
                 catalog_jobs: Path | None = None, detector_weights="yolo11x-seg.pt", detector_device=None):
        from reid.backbones import Backbone

        self.cfg = json.loads((bundle / "config.json").read_text(encoding="utf-8"))
        head = np.load(bundle / "head.npz", allow_pickle=False)
        self.W, self.b, self.classes = head["coef"], head["intercept"], [str(c) for c in head["classes"]]
        self.axis = np.load(bundle / "side_axis.npy")
        g = bundle / "gallery.npz"
        self.gallery, self.gallery_y = None, None
        if g.exists():
            gz = np.load(g, allow_pickle=False)
            self.gallery = gz["X"].astype(np.float32)
            if "ids" in gz.files:
                self.gallery_y = np.array([str(v) for v in gz["ids"]])
        self.lock = threading.Lock()
        self.reg_lock = threading.Lock()  # регистрации по одной; узнавание при этом не блокируется
        self.id_of = catalog_ids(self.classes, catalog)
        self.n_base = len(self.classes)
        self.recent = OrderedDict()  # featureId -> признаки последних /identify (для /feedback без повторной загрузки фото)
        self.fb = {}  # featureId -> (x, individualId): подтверждения людей
        self.state = state
        self.jobs = None
        if catalog_jobs is not None:
            self._init_catalog(bundle, catalog_jobs, detector_weights)
        elif state is not None:
            state.mkdir(parents=True, exist_ok=True)
            self._replay()
            for f in sorted(state.glob("fb_*.npz")):
                z = np.load(f, allow_pickle=False)
                self.fb[f.stem[3:]] = (z["X"].astype(np.float32), str(z["iid"]))
            if self.fb:
                print(f"confirmations restored: {len(self.fb)}", flush=True)
        self.det = HorseDetector(weights=detector_weights, device=detector_device)
        self.bb = Backbone(self.cfg["backbone"], ckpt=self.cfg.get("ckpt"))
        # ансамбль дообученных моделей: первая = self.bb (по ней и ось ракурса), остальные — дополнительные
        self.extra = [Backbone(self.cfg["backbone"], ckpt=m["ckpt"]) for m in (self.cfg.get("members") or [])[1:]]

    def _init_catalog(self, bundle, root, detector_weights):
        if self.gallery_y is None or len(set(self.id_of.values())) != len(self.id_of):
            raise CatalogError("incompatible_base")
        self.catalog_lock = threading.Lock()
        self.activation_lock = threading.Lock()
        serving_device = os.environ.get("CUDA_VISIBLE_DEVICES")
        if serving_device is None or serving_device and not re.fullmatch(r"GPU-[0-9a-fA-F-]{36}", serving_device):
            raise CatalogError("managed serving requires one CUDA UUID or empty CUDA_VISIBLE_DEVICES for CPU")
        serving_device = serving_device.lower()
        self.fingerprint = base_fingerprint(bundle, self.cfg, self.id_of, self.state, detector_weights)
        self.jobs = CatalogJobs(root)
        if not self.jobs.initialized():
            if self.state and self.state.is_dir():
                self._replay()  # однократный перенос исходной головы и уже опубликованных регистраций
            base = Snapshot(self.fingerprint, 0, self.cfg["model_version"], self.gallery,
                            [self.id_of[c] for c in self.gallery_y], self.W, self.b, [self.id_of[c] for c in self.classes],
                            [], {}, [])
            self.jobs.initialize(base, serving_device)
        self.jobs.require_separate_device(self.fingerprint, serving_device=serving_device)
        self.snapshot = self.jobs.active()
        if self.snapshot.base != self.fingerprint:
            raise CatalogError("incompatible_base")
        self.managed_feedback = root / "feedback"
        self.managed_feedback.mkdir(mode=0o700, exist_ok=True)
        # Управляемый inference не переписывает legacy feedback и не подхватывает его после миграции.
        for f in self.managed_feedback.glob("fb_*.npz"):
            with np.load(f, allow_pickle=False) as z:
                x, iid, rev = z["X"], str(z["iid"]), int(z["revision"])
                if (str(z["base"]) == self.fingerprint and self.snapshot.accepts_feedback(iid, rev) and
                        x.shape == self.snapshot.X.shape[1:] and np.isfinite(x).all()):
                    self.fb[f.stem[3:]] = (x, iid, rev)

    def version(self):
        if self.jobs is None:
            return self.cfg["model_version"]
        with self.catalog_lock:
            return self.snapshot.version

    def activate_catalog(self, key):
        with self.activation_lock:
            status = self.jobs.status(key)
            if status["state"] == "completed":
                return status
            try:
                candidate, parent = self.jobs.candidate(key)
            except CatalogError as exc:
                if str(exc) in ("incompatible_artifact", "stale_artifact"):
                    self.jobs.fail(key, str(exc))
                raise
            if self.snapshot.revision != parent:
                raise CatalogError("stale_artifact")
            status = self.jobs.activate(key, parent)
            with self.catalog_lock:
                self.snapshot = candidate
                self.fb = {fid: (x, iid, rev) for fid, (x, iid, rev) in self.fb.items()
                           if candidate.accepts_feedback(iid, rev)}
            return status

    def _managed_feedback(self, fid, iid):
        f = self.managed_feedback / f"fb_{fid}.npz"
        with self.activation_lock:
            if not iid:
                f.unlink(missing_ok=True)
                with self.catalog_lock:
                    self.fb.pop(fid, None)
            else:
                if iid not in self.snapshot.classes:
                    raise ValueError("unknown_individual")
                previous = self.fb.get(fid)
                with self.catalog_lock:
                    source = self.recent.get(fid)
                if source is None and previous is not None:
                    source = (previous[0], previous[2])
                if source is None or not self.snapshot.accepts_feedback(iid, source[1]):
                    raise KeyError("feature_expired")
                x, rev = source
                tmp = f.with_suffix(".tmp")
                with tmp.open("wb") as stream:
                    np.savez(stream, X=x, iid=iid, revision=rev, base=self.fingerprint)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, f)
                with self.catalog_lock:
                    self.fb[fid] = (x, iid, rev)
            return dict(ok=True, n_confirmed=len(self.fb))

    # ---------- обратная связь: подтверждённые людьми фото = эталоны kNN поверх головы (без переобучения)
    def feedback(self, fid, iid):
        if not re.fullmatch(r"[0-9a-f]{32}", fid):
            raise ValueError("invalid_input")
        if self.jobs is not None:
            return self._managed_feedback(fid, iid)
        if self.state is None:
            raise RuntimeError("registration_unavailable")
        f = self.state / f"fb_{fid}.npz"
        with self.lock:
            if not iid:  # отмена выбора
                self.fb.pop(fid, None)
                f.unlink(missing_ok=True)
                return dict(ok=True, n_confirmed=len(self.fb))
            if iid not in self.id_of.values():
                raise ValueError("unknown_individual")
            x = self.recent.get(fid)
            if x is None:
                x = self.fb.get(fid, (None,))[0]
            if x is None:
                raise KeyError("feature_expired")
            self.fb[fid] = (x, iid)
        tmp = self.state / f".fb_{fid}.npz"
        np.savez(tmp, X=x, iid=np.array(iid))
        os.replace(tmp, f)
        return dict(ok=True, n_confirmed=len(self.fb))

    def _fb_boost(self, x, p, classes):
        """p *= exp(beta * max(0, cos - s0)) по лучшему подтверждённому эталону каждой особи."""
        if not self.fb:
            return p
        beta, s0 = float(self.cfg.get("fb_beta", 12.0)), float(self.cfg.get("fb_s0", 0.6))
        cls_of = {v: k for k, v in self.id_of.items()}
        best = {}
        for xf, iid in list(self.fb.values()):
            c = cls_of.get(iid)
            if c is not None:
                best[c] = max(best.get(c, -1.0), float(xf @ x))
        idx = {c: i for i, c in enumerate(classes)}
        boost = np.zeros(len(classes))
        for c, sim in best.items():
            if c in idx:
                boost[idx[c]] = beta * max(0.0, sim - s0)
        q = p * np.exp(boost - boost.max())
        return q / q.sum()

    # ---------- новая особь: признаки в галерею + переобучение головы (секунды), энкодер не трогаем
    def _refit(self, X, y):
        from sklearn.linear_model import LogisticRegression

        clf = LogisticRegression(C=float(self.cfg.get("C", 1.0)), max_iter=5000, class_weight="balanced").fit(X, y)
        return clf.coef_.astype(np.float32), clf.intercept_.astype(np.float32), [str(c) for c in clf.classes_]

    def _replay(self):
        """После перезапуска подхватить ранее зарегистрированных особей из state/*.npz."""
        files = sorted(self.state.glob("reg_*.npz"))
        if not files or self.gallery_y is None:
            return
        X, y = [self.gallery], [self.gallery_y]
        for f in files:
            z = np.load(f, allow_pickle=False)
            cls = f"reg:{z['iid']}"
            X.append(z["X"].astype(np.float32)), y.append(np.array([cls] * len(z["X"])))
            self.id_of[cls] = str(z["iid"])
        X, y = np.concatenate(X), np.concatenate(y)
        self.W, self.b, self.classes = self._refit(X, y)
        self.gallery, self.gallery_y = X, y
        self.cfg["model_version"] = f"{self.cfg['model_version']}+reg{len(files)}"
        print(f"registered individuals restored: {len(files)}", flush=True)

    def register(self, name, iid, images, boxes):
        if self.gallery is None or self.gallery_y is None or self.state is None:
            raise RuntimeError("registration_unavailable")
        if iid in self.id_of.values():
            raise ValueError("individual_exists")
        warnings, Xn = [], []
        for i, (img, box) in enumerate(zip(images, boxes)):
            if box is None:  # рамка не задана: самая крупная лошадь на фото
                with self.lock:
                    dets = self._dets(img)
                if not dets:
                    warnings.append(f"image_{i}: лошадь не найдена, фото пропущено")
                    continue
                d = max(dets, key=lambda d: (d.box[2] - d.box[0]) * (d.box[3] - d.box[1]))
                W, H = img.size
                box = dict(x=d.box[0] / W, y=d.box[1] / H, w=(d.box[2] - d.box[0]) / W, h=(d.box[3] - d.box[1]) / H)
            Xn.append(self.features(img, box)[0])
        if len(Xn) < REG_MIN:
            raise ValueError("too_few_images")
        Xn = np.stack(Xn).astype(np.float32)
        # проверки точности: фото не похожи на уже известную особь и похожи друг на друга (одна и та же лошадь)
        for i, x in enumerate(Xn):
            p = self._proba(x)
            j = int(np.argmax(p))
            if p[j] >= 0.6:
                warnings.append(f"image_{i}: похоже на известную особь {self.id_of[self.classes[j]]} ({p[j]:.0%})")
        C = Xn @ Xn.T
        mean_sim = (C.sum() - np.trace(C)) / (len(Xn) * (len(Xn) - 1))
        for i in range(len(Xn)):
            s = (C[i].sum() - C[i, i]) / (len(Xn) - 1)
            if s < mean_sim - 0.15:
                warnings.append(f"image_{i}: не похоже на остальные фото (другая лошадь?)")
        cls = f"reg:{iid}"
        X = np.concatenate([self.gallery, Xn])
        y = np.concatenate([self.gallery_y, np.array([cls] * len(Xn))])
        W, b, classes = self._refit(X, y)
        tmp = self.state / f".reg_{iid}.npz"
        np.savez(tmp, X=Xn, iid=np.array(iid), name=np.array(name))
        os.replace(tmp, self.state / f"reg_{iid}.npz")
        with self.lock:  # атомарная подмена головы для /identify
            self.W, self.b, self.classes = W, b, classes
            self.gallery, self.gallery_y = X, y
            self.id_of[cls] = iid
            n = len(classes) - self.n_base
            self.cfg["model_version"] = re.sub(r"\+reg\d+$", "", self.cfg["model_version"]) + f"+reg{n}"
        return dict(individualId=iid, name=name, n_used=int(len(Xn)),
                    model_version=self.cfg["model_version"], warnings=warnings)

    def _proba(self, x):
        z = (self.W @ x + self.b) / self.cfg.get("temperature", 1.0)
        p = np.exp(z - z.max())
        return p / p.sum()

    @staticmethod
    def load(data: bytes) -> Image.Image:
        im = Image.open(io.BytesIO(data))
        if im.width * im.height > MAX_PIXELS:
            raise ValueError("image_too_large")
        w0, h0 = im.size
        if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):  # поворот на 90°: стороны меняются местами
            w0, h0 = h0, w0
        im.draft("RGB", (2560, 2560))  # быстрое уменьшение JPEG при декодировании; ответ — в долях
        out = ImageOps.exif_transpose(im).convert("RGB")
        out.info["orig_size"] = (w0, h0)  # backend сверяет imageW/imageH с исходным снимком
        return out

    def _polygon(self, mask, W, H):
        if mask is None:
            return None
        import cv2
        cs, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cs:
            return None
        c = max(cs, key=cv2.contourArea)
        eps = 0.002 * cv2.arcLength(c, True)
        while True:
            p = cv2.approxPolyDP(c, eps, True)[:, 0, :]
            if len(p) <= MAX_POLY:
                break
            eps *= 1.5
        if len(p) < 3:
            return None
        return [[round(float(x) / W, 4), round(float(y) / H, 4)] for x, y in p]

    def _box(self, d, W, H):
        x1, y1, x2, y2 = d.box
        return dict(x=round(x1 / W, 4), y=round(y1 / H, 4), w=round((x2 - x1) / W, 4), h=round((y2 - y1) / H, 4))

    def _dets(self, img):
        """Два масштаба YOLO (1280 + 640) со слиянием: целые крупные лошади и мелкие в группе (reid.detect)."""
        return self.det.multiscale(img)

    def detect(self, img):
        W, H = img.size
        with self.lock:
            dets = self._dets(img)
        # одна лошадь иногда приходит двумя классами (horse+cow) с IoU ~0.6 — для выбора на фото это дубль
        keep = []
        for d in sorted(dets, key=lambda d: -d.conf):
            if all(_iou(d.box, k.box) < 0.5 for k in keep):
                keep.append(d)
        dets = sorted(keep, key=lambda d: d.box[0])
        inst = [dict(instanceId=f"h{i + 1}", box=self._box(d, W, H), polygon=self._polygon(d.mask, W, H),
                     score=round(float(d.conf), 4)) for i, d in enumerate(dets[:100])]
        w0, h0 = img.info.get("orig_size", (W, H))
        return dict(imageW=w0, imageH=h0, instances=inst, model_version=self.version())

    def features(self, img, box):
        """Признаки снимка по рамке — общий путь для /identify и /register. -> (x, E, ef, d)."""
        import torch

        W, H = img.size
        bx = (box["x"] * W, box["y"] * H, (box["x"] + box["w"]) * W, (box["y"] + box["h"]) * H)
        with self.lock:
            dets = self._dets(img)
            # маска берётся у детекции, лучше всего совпадающей с выбранной рамкой; иначе — кроп по рамке без маски
            best, iou = None, 0.0
            for d in dets:
                v = _iou(bx, d.box)
                if v > iou:
                    best, iou = d, v
            d = best if iou >= 0.3 else Detection(tuple(int(v) for v in bx), 1.0, -1, None)
            raw, masked = make_crops(img, d)
            parts = {"raw": raw, "masked": masked}  # варианты в config: dinov2[_ft]_raw / _masked
            with torch.no_grad():
                E = {k: self.bb.embed([im], 1)[0] for k, im in parts.items()}
                ef = self.bb.embed([raw.transpose(Image.FLIP_LEFT_RIGHT)], 1)[0]
        if self.cfg.get("members"):
            with self.lock, torch.no_grad():
                feats = [np.concatenate([E["raw"], E["masked"]]) / np.sqrt(2)]
                for bb in self.extra:
                    feats.append(np.concatenate([bb.embed([raw], 1)[0], bb.embed([masked], 1)[0]]) / np.sqrt(2))
            x = np.concatenate(feats) / np.sqrt(len(feats))
        else:
            x = np.concatenate([E[v.rsplit("_", 1)[1]] for v in self.cfg["variants"]]) / np.sqrt(len(self.cfg["variants"]))
        return x, E, ef, d

    def identify(self, img, box):
        W, H = img.size
        x, E, ef, d = self.features(img, box)
        if self.jobs is not None:
            return self._identify_catalog(img, box, x, E, ef, d)
        with self.lock:  # голова может подмениться регистрацией — берём согласованный снимок
            Wm, bm, classes, gal = self.W, self.b, self.classes, self.gallery
        z = (Wm @ x + bm) / self.cfg.get("temperature", 1.0)  # калибровка процентов (T из leave-one-date-out)
        p = np.exp(z - z.max())
        p /= p.sum()
        p = self._fb_boost(x, p, classes)
        fid = uuid.uuid4().hex
        with self.lock:
            self.recent[fid] = x.astype(np.float32)
            while len(self.recent) > 2000:
                self.recent.popitem(last=False)
        top = np.argsort(-p)[:3]
        cands = [dict(individualId=self.id_of[classes[i]], confidence=round(float(p[i]), 4)) for i in top]
        s = float((E["raw"] - ef) @ self.axis)
        raw_side = "A" if s > self.cfg["side_threshold"] else ("B" if s < -self.cfg["side_threshold"] else "unknown")
        side = self.cfg["side_map"].get(raw_side, "unknown")
        target = dict(box=self._box(d, W, H) if d.cls != -1 else box,
                      polygon=self._polygon(d.mask, W, H) if d.mask is not None else None)
        if self.gallery is not None and self.cfg.get("new_cos_threshold") is not None:
            # open-set: на снимке нет ничего похожего ни на один эталон (AUROC 0.78 по leave-one-ID-out)
            new = float((gal @ x).max()) < self.cfg["new_cos_threshold"]
        else:
            new = p[top[0]] < self.cfg["new_threshold"]
        if self.fb and new:  # фото почти совпадает с подтверждённым людьми эталоном — не «новая»
            new = max(float(xf @ x) for xf, _ in list(self.fb.values())) < float(self.cfg.get("fb_s0", 0.6)) + 0.1
        return dict(side=side, candidates=cands, isNewSuspected=bool(new), featureId=fid,
                    target=target, model_version=self.cfg["model_version"])

    def _identify_catalog(self, img, box, x, E, ef, d):
        fid = uuid.uuid4().hex
        with self.catalog_lock:
            snap = self.snapshot
            fb = list(self.fb.values())
            self.recent[fid] = (x.astype(np.float32), snap.revision)
            while len(self.recent) > 2000:
                self.recent.popitem(last=False)
        z = (snap.W @ x + snap.b) / self.cfg.get("temperature", 1.0)
        beta, s0 = float(self.cfg.get("fb_beta", 12.0)), float(self.cfg.get("fb_s0", 0.6))
        best = {}
        for xf, iid, _ in fb:
            best[iid] = max(best.get(iid, -1.0), float(xf @ x))
        z += np.asarray([beta * max(0.0, best.get(iid, -1.0) - s0) for iid in snap.classes])
        p = np.exp(z - z.max())
        p /= p.sum()
        top = np.argsort(-p)[:3]
        cands = [dict(individualId=snap.classes[i], confidence=round(float(p[i]), 4)) for i in top]
        cos = self.cfg.get("new_cos_threshold")
        new = (float((snap.X @ x)[snap.active].max()) < cos if cos is not None
               else p[top[0]] < self.cfg["new_threshold"])
        if new and best:
            new = max(best.values()) < s0 + 0.1
        s = float((E["raw"] - ef) @ self.axis)
        raw_side = "A" if s > self.cfg["side_threshold"] else ("B" if s < -self.cfg["side_threshold"] else "unknown")
        W, H = img.size
        return dict(side=self.cfg["side_map"].get(raw_side, "unknown"), candidates=cands, isNewSuspected=bool(new),
                    featureId=fid, target=dict(box=self._box(d, W, H) if d.cls != -1 else box,
                                              polygon=self._polygon(d.mask, W, H)), model_version=snap.version)


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def parse_box(raw: str):
    b = json.loads(raw)
    vals = [float(b[k]) for k in ("x", "y", "w", "h")]
    if not all(np.isfinite(vals)) or min(vals) < 0 or vals[2] <= 0 or vals[3] <= 0 \
            or vals[0] + vals[2] > 1.0001 or vals[1] + vals[3] > 1.0001:
        raise ValueError("invalid_box")
    return dict(zip("xywh", vals))


def do_register(model: Model, fields: dict):
    name = (fields.get("name") or b"").decode().strip()
    iid = (fields.get("individualId") or b"").decode().strip()
    if not name or len(name) > 80 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", iid or ""):
        raise ValueError("invalid_name")
    keys = sorted((k for k in fields if k and re.fullmatch(r"image_\d+", k)), key=lambda k: int(k[6:]))
    if len(keys) > REG_MAX:
        raise ValueError("too_many_images")
    if len(keys) < REG_MIN:
        raise ValueError("too_few_images")
    boxes = json.loads(fields["boxes"].decode()) if fields.get("boxes") else [None] * len(keys)
    if not isinstance(boxes, list) or len(boxes) != len(keys):
        raise ValueError("invalid_box")
    boxes = [parse_box(json.dumps(b)) if b is not None else None for b in boxes]
    images = [model.load(fields[k]) for k in keys]
    with model.reg_lock:
        return model.register(name, iid, images, boxes)


def catalog_submission(jobs, key, fields):
    op = (fields.get("operation") or b"").decode().strip()
    iid = (fields.get("individualId") or b"").decode().strip()
    name = (fields.get("name") or b"").decode().strip()
    keys = sorted(k for k in fields if re.fullmatch(r"image_[0-9]", k))
    if (op not in LIMITS or set(fields) - {"operation", "individualId", "name", "boxes", *keys} or
            keys != [f"image_{i}" for i in range(len(keys))]):
        raise CatalogError("invalid_input")
    boxes = json.loads(fields.get("boxes") or b"[]")
    if (not isinstance(boxes, list) or len(boxes) != len(keys) or
            any(not isinstance(b, dict) or set(b) != set("xywh") or
                any(type(v) not in (float, int) for v in b.values()) for b in boxes)):
        raise CatalogError("invalid_box")
    try:
        boxes = [parse_box(json.dumps(b)) for b in boxes]
    except (KeyError, TypeError, ValueError) as exc:
        raise CatalogError("invalid_box") from exc
    if any(not fields[k] or len(fields[k]) > MAX_BODY for k in keys):
        raise CatalogError("body_too_large")
    return jobs.put(key, op, iid, name, [(fields[k], boxes[i]) for i, k in enumerate(keys)])


def make_handler(model: Model, token: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # без путей/токенов/фото в логах: только метод, путь, код
            pass

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _err(self, code, c):
            self._send(code, {"error": {"code": c, "message": c}})

        def _authorized(self):
            return hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode())

        def _catalog_route(self):
            if not self._authorized():
                return self._err(401, "unauthorized")
            match = re.fullmatch(r"/catalog-jobs/([0-9a-f]{32})(/activate)?", self.path)
            if not match:
                return self._err(404, "not_found")
            if model.jobs is None:
                return self._err(501, "catalog_not_configured")
            key, activate = match.groups()
            try:
                if self.command == "GET" and not activate:
                    status = model.jobs.status(key)
                    if status["state"] == "completed":
                        # Completion may be committed just before the in-memory swap.
                        with model.activation_lock:
                            pass
                    return self._send(200, status)
                if self.command == "POST" and activate:
                    if self.headers.get("Content-Length") not in (None, "0"):
                        return self._err(400, "invalid_input")
                    return self._send(200, model.activate_catalog(key))
                if self.command != "PUT" or activate:
                    return self._err(405, "method_not_allowed")
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= MAX_BODY * 5:
                    return self._err(413, "body_too_large")
                ctype = self.headers.get("Content-Type", "")
                if not ctype.startswith("multipart/form-data"):
                    return self._err(400, "multipart_required")
                body = self.rfile.read(n)
                msg = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {ctype}\r\n\r\n".encode() + body)
                fields = {}
                if msg.defects or not msg.is_multipart() or len(body) != n:
                    return self._err(400, "invalid_input")
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    data = part.get_payload(decode=True)
                    if not name or name in fields or not isinstance(data, bytes) or part.defects or len(fields) >= 14:
                        return self._err(400, "invalid_input")
                    fields[name] = data
                return self._send(202, catalog_submission(model.jobs, key, fields))
            except CatalogError as exc:
                code = str(exc)
                status = {"job_not_found": 404, "job_conflict": 409, "job_not_ready": 409, "stale_artifact": 409,
                          "incompatible_artifact": 409, "body_too_large": 413, "queue_full": 503}.get(code, 400)
                return self._err(status, code)
            except (ValueError, TypeError):
                return self._err(400, "invalid_input")
            except sqlite3.Error as exc:
                print(f"catalog storage: {type(exc).__name__}", flush=True)
                return self._err(503, "catalog_unavailable")

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"status": "ok", "model_version": model.version()})
            if self.path.startswith("/catalog-jobs/"):
                return self._catalog_route()
            self._err(404, "not_found")

        def do_PUT(self):
            if self.path.startswith("/catalog-jobs/"):
                return self._catalog_route()
            self._err(404, "not_found")

        def do_POST(self):
            if self.path.startswith("/catalog-jobs/"):
                return self._catalog_route()
            t0 = time.perf_counter()
            if not self._authorized():
                return self._err(401, "unauthorized")
            if self.path not in ("/detect", "/identify", "/register", "/feedback"):
                return self._err(404, "not_found")
            if self.path == "/register" and model.jobs is not None:
                return self._err(503, "use_catalog_jobs")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > (MAX_BODY * 5 if self.path == "/register" else MAX_BODY):
                return self._err(413, "body_too_large")
            ctype = self.headers.get("Content-Type", "")
            if not ctype.startswith("multipart/form-data"):
                return self._err(400, "multipart_required")
            msg = BytesParser(policy=HTTP).parsebytes(
                f"Content-Type: {ctype}\r\n\r\n".encode() + self.rfile.read(n))
            fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                      for p in msg.iter_parts()}
            try:
                if self.path == "/feedback":
                    out = model.feedback((fields.get("featureId") or b"").decode().strip(),
                                         (fields.get("individualId") or b"").decode().strip())
                    return self._send(200, out)
                if self.path == "/register":
                    out = do_register(model, fields)
                    out["latency_ms"] = round((time.perf_counter() - t0) * 1000)
                    print(f"/register 200 {out['latency_ms']} ms n={out['n_used']}", flush=True)
                    return self._send(200, out)
                img = model.load(fields["image"])
                if self.path == "/detect":
                    out = model.detect(img)
                else:
                    out = model.identify(img, parse_box(fields["box"].decode()))
            except KeyError as e:
                if e.args and e.args[0] == "feature_expired":
                    return self._err(404, "feature_expired")
                return self._err(400, "missing_field")
            except ValueError as e:
                c = str(e) if str(e) in ("too_few_images", "too_many_images", "individual_exists", "invalid_box",
                                         "invalid_name", "image_too_large", "unknown_individual") else "invalid_input"
                return self._err(409 if c == "individual_exists" else 400, c)
            except (OSError, json.JSONDecodeError):
                return self._err(400, "invalid_input")
            except RuntimeError as e:
                if str(e) == "registration_unavailable":
                    return self._err(503, "registration_unavailable")
                print(f"{self.path} error: RuntimeError", flush=True)
                return self._err(500, "inference_failed")
            except Exception as e:  # noqa: BLE001 — сервис не должен падать; backend ответит 503
                print(f"{self.path} error: {type(e).__name__}", flush=True)
                return self._err(500, "inference_failed")
            out["latency_ms"] = round((time.perf_counter() - t0) * 1000)
            print(f"{self.path} 200 {out['latency_ms']} ms", flush=True)
            self._send(200, out)

    return H


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--port", type=int, default=18702)
    ap.add_argument("--state", default=None, help="каталог зарегистрированных особей (переживает перезапуск)")
    ap.add_argument("--catalog-jobs", type=Path, help="приватный локальный каталог очереди и артефактов worker")
    ap.add_argument("--detector-weights", default="yolo11x-seg.pt")
    a = ap.parse_args()
    token = os.environ.get("MODEL_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("MODEL_TOKEN (≥32 символов) обязателен")
    def serve():
        model = Model(Path(a.bundle), Path(a.catalog) if a.catalog else None, Path(a.state) if a.state else None,
                      a.catalog_jobs, a.detector_weights)
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(model, token))
        print(f"ready on 127.0.0.1:{a.port} model={model.version()}", flush=True)
        srv.serve_forever()

    if a.catalog_jobs is None:
        serve()
    else:
        import fcntl  # managed inference + worker: локальная файловая система Linux

        a.catalog_jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (a.catalog_jobs / ".serving.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            serve()
