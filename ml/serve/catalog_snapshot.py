"""Версионированные head/gallery без pickle. Исключённые строки сохраняются только для восстановления."""
import hashlib
import json
import os
from pathlib import Path

import numpy as np


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def base_fingerprint(bundle, cfg, mapping, state, detector_weights):
    digest = hashlib.sha256(json.dumps(mapping, sort_keys=True).encode())
    paths = [bundle / name for name in ("config.json", "head.npz", "gallery.npz", "side_axis.npy")]
    paths += [Path(detector_weights)]
    checkpoints = dict.fromkeys([cfg.get("ckpt"), *(m["ckpt"] for m in cfg.get("members") or [])])
    if None in checkpoints:
        raise ValueError("managed catalog requires local frozen checkpoints")
    paths += [Path(ckpt) for ckpt in checkpoints]
    paths += sorted(state.glob("reg_*.npz")) if state else []
    for path in paths:
        digest.update(bytes.fromhex(sha256(path)))
    return digest.hexdigest()


def catalog_ids(classes, catalog):
    name = {c: c.split(" (")[0].strip() for c in classes}
    if catalog is None:
        return name
    cat = json.loads(Path(catalog).read_text(encoding="utf-8"))
    by_name = {i["name"].strip().lower(): i["id"] for i in cat["individuals"]}
    missing = [n for n in name.values() if n.lower() not in by_name]
    if missing:
        raise ValueError(f"в каталоге нет особей: {missing}")
    return {c: by_name[name[c].lower()] for c in classes}


class Snapshot:
    def __init__(self, base, revision, version, X, y, W, b, classes, excluded, epochs, photo_hashes):
        self.base, self.revision, self.version = base, revision, version
        self.X, self.y = np.asarray(X, np.float32), np.asarray(y, dtype=str)
        self.W, self.b = np.asarray(W, np.float32), np.asarray(b, np.float32)
        self.classes = tuple(classes)
        self.excluded, self.epochs, self.photo_hashes = frozenset(excluded), dict(epochs), frozenset(photo_hashes)
        self.ids = frozenset(self.y)
        if (self.X.ndim != 2 or self.y.shape != (len(self.X),) or not len(self.X) or
                self.W.shape != (len(self.classes), self.X.shape[1]) or self.b.shape != (len(self.classes),) or
                len(self.classes) < 2 or len(set(self.classes)) != len(self.classes) or
                set(self.classes) != self.ids - self.excluded or not self.excluded <= self.ids or
                not self.epochs.keys() <= self.ids or not self.excluded <= self.epochs.keys() or
                any(type(r) is not int or not 0 < r <= revision for r in self.epochs.values()) or
                not all(np.isfinite(x).all() for x in (self.X, self.W, self.b))):
            raise ValueError("incompatible_artifact")
        self.active = np.isin(self.y, self.classes)
        for x in (self.X, self.y, self.W, self.b, self.active):
            x.setflags(write=False)

    def accepts_feedback(self, iid, source_revision):
        return iid in self.classes and self.epochs.get(iid, 0) <= source_revision <= self.revision

    def save(self, path):
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as f:
            np.savez(f, X=self.X, y=self.y, W=self.W, b=self.b, classes=self.classes,
                     meta=json.dumps(dict(schema=1, base=self.base, revision=self.revision, version=self.version,
                                          excluded=sorted(self.excluded), epochs=self.epochs,
                                          photo_hashes=sorted(self.photo_hashes))))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return sha256(path)

    @classmethod
    def load(cls, path, digest):
        if sha256(path) != digest:
            raise ValueError("incompatible_artifact")
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
            if meta.pop("schema") != 1:
                raise ValueError("incompatible_artifact")
            return cls(X=z["X"], y=z["y"], W=z["W"], b=z["b"], classes=z["classes"], **meta)
