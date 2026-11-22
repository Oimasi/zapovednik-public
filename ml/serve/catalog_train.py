"""Отдельный Linux worker: извлечение признаков и оптимизация головы только на выделенной CUDA."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from serve.catalog_jobs import CatalogError, CatalogJobs  # noqa: E402
from serve.catalog_snapshot import Snapshot, base_fingerprint, catalog_ids, sha256  # noqa: E402


class Guard:
    def __init__(self, X, y, photo_hashes):
        self.X, self.y, self.photo_hashes = np.asarray(X, np.float32), np.asarray(y, dtype=str), photo_hashes
        if self.X.ndim != 2 or self.y.shape != (len(self.X),) or not len(self.X) or not np.isfinite(self.X).all():
            raise ValueError("invalid_guard")

    @classmethod
    def load(cls, path, digest, base):
        if sha256(path) != digest:
            raise ValueError("invalid_guard")
        with np.load(path, allow_pickle=False) as z:
            if str(z["base"]) != base.base or len(z["sha256"]) != len(z["y"]):
                raise ValueError("invalid_guard")
            guard = cls(z["X"], z["y"], set(z["sha256"]))
        if (guard.X.shape[1] != base.X.shape[1] or not set(base.classes) <= set(guard.y) or
                len(guard.photo_hashes) != len(guard.y) or
                not all(re.fullmatch(r"[0-9a-f]{64}", h) for h in guard.photo_hashes)):
            raise ValueError("invalid_guard")
        return guard

    def compare(self, candidate, reference):
        common = set(candidate.classes) & set(reference.classes)
        covered = np.isin(self.y, sorted(common))
        if not covered.any():
            raise CatalogError("quality_gate_failed")
        X, y = self.X[covered], self.y[covered]
        keep = np.isin(reference.classes, sorted(common))
        before = np.asarray(reference.classes)[keep][np.argmax(X @ reference.W[keep].T + reference.b[keep], axis=1)]
        after = np.asarray(candidate.classes)[np.argmax(X @ candidate.W.T + candidate.b, axis=1)]
        if ((before == y) & (after != y)).any():
            raise CatalogError("quality_gate_failed")
        added = set(candidate.classes) - set(reference.classes) - reference.excluded
        if added:
            # Пустой ID отмечает проверенную лошадь вне всего обновляемого каталога.
            unknown = self.X[self.y == ""]
            if not len(unknown):
                raise CatalogError("quality_gate_failed")
            first = np.asarray(candidate.classes)[np.argmax(unknown @ candidate.W.T + candidate.b, axis=1)]
            if np.isin(first, sorted(added)).any():
                raise CatalogError("quality_gate_failed")


def fit_cuda(X, y, previous, progress, C):
    import torch
    from torch.nn import functional as F

    if not torch.cuda.is_available() or torch.cuda.device_count() != 1 or not np.isfinite(C) or C <= 0:
        raise RuntimeError("invalid CUDA worker configuration")
    classes, target, counts = np.unique(y, return_inverse=True, return_counts=True)
    X = torch.tensor(X, dtype=torch.float32, device="cuda")
    target = torch.tensor(target, dtype=torch.long, device="cuda")
    weight = torch.tensor(len(y) / (len(classes) * counts), dtype=torch.float32, device="cuda")
    W = np.zeros((len(classes), X.shape[1]), np.float32)
    b = np.zeros(len(classes), np.float32)
    for j, c in enumerate(classes):
        if c in previous.classes:
            k = previous.classes.index(c)
            W[j], b[j] = previous.W[k], previous.b[k]
    coef = torch.tensor(W, device="cuda", requires_grad=True)
    intercept = torch.tensor(b, device="cuda", requires_grad=True)
    optimizer = torch.optim.LBFGS([coef, intercept], max_iter=1, max_eval=8, history_size=12,
                                  line_search_fn="strong_wolfe")

    def closure():
        optimizer.zero_grad()
        # Multinomial LogisticRegression(C=C, class_weight='balanced'): mean loss + L2 (без intercept).
        loss = F.cross_entropy(X @ coef.T + intercept, target, weight=weight) + coef.square().sum() / (2 * C * len(y))
        loss.backward()
        return loss

    steps = 24
    progress(0, steps)
    for step in range(1, steps + 1):
        if not torch.isfinite(optimizer.step(closure)).item():
            raise CatalogError("nonfinite_training")
        torch.cuda.synchronize()
        progress(step, steps)
    new_W, new_b = coef.detach().cpu().numpy(), intercept.detach().cpu().numpy()
    if not np.any(new_W != W) and not np.any(new_b != b):
        raise CatalogError("parameters_unchanged")
    print(f"cuda head steps={steps} changed_parameters={np.count_nonzero(new_W != W) + np.count_nonzero(new_b != b)} "
          f"head_sha256={hashlib.sha256(new_W.tobytes() + new_b.tobytes()).hexdigest()}", flush=True)
    return new_W, new_b, classes.tolist()


def process_one(jobs, base, guard, embed, fit, device_ready):
    job = jobs.claim(device_ready)
    if job is None:
        return False
    key, op, iid, total = job["jobId"], job["op"], job["iid"], job["total"]
    try:
        previous = jobs.active()
        if previous.base != base.base or previous.revision != job["parent"]:
            raise CatalogError("stale_artifact")
        rev = previous.revision + 1
        excluded, epochs = set(previous.excluded), dict(previous.epochs)
        keep_head = op == "restore" and iid in previous.classes
        if op == "create":
            if iid in previous.ids:
                raise CatalogError("individual_exists")
            epochs[iid] = rev
        elif op in ("append", "exclude"):
            if iid not in previous.classes:
                raise CatalogError("unknown_individual")
            if op == "exclude":
                if len(previous.classes) == 2:
                    raise CatalogError("too_few_classes")
                excluded.add(iid)
                epochs[iid] = rev
        elif op == "restore":
            if iid not in previous.ids:
                raise CatalogError("unknown_individual")
            excluded.discard(iid)
            epochs[iid] = rev
        feature_rows, hashes = [], set(previous.photo_hashes)
        for i in range(total):
            data, box = jobs.photo(key, i)
            checksum = hashlib.sha256(data).hexdigest()
            if checksum in hashes or checksum in guard.photo_hashes:
                raise CatalogError("duplicate_photo")
            hashes.add(checksum)
            x = np.asarray(embed(data, box), dtype=np.float32)
            if x.shape != previous.X.shape[1:] or not np.isfinite(x).all() or not 0.95 < np.linalg.norm(x) < 1.05:
                raise CatalogError("invalid_features")
            feature_rows.append(x)
            jobs.progress(key, "running", "embedding", i + 1, total, (i + 1) * 30 // total)
        X, y = previous.X, previous.y
        if feature_rows:
            X = np.concatenate((X, np.stack(feature_rows)))
            y = np.concatenate((y, np.array([iid] * total)))
        active = ~np.isin(y, sorted(excluded))

        def report(done, steps):
            jobs.progress(key, "running", "training", done, steps, 30 + done * 60 // steps)

        # Backend скрывает особь сразу; если её исключение не активировалось, голове нечего восстанавливать.
        if keep_head:
            W, b, classes = previous.W, previous.b, previous.classes
        else:
            W, b, classes = fit(X[active], y[active], previous, report)
        jobs.progress(key, "validating", "validation", 0, 3, 91)
        snapshot = Snapshot(base.base, rev, f"{base.version}+cat.{key}", X, y, W, b, classes,
                            excluded, epochs, hashes)
        guard.compare(snapshot, previous)
        jobs.progress(key, "validating", "validation", 1, 3, 94)
        guard.compare(snapshot, base)
        if feature_rows:
            matches = np.asarray(classes)[np.argmax(np.stack(feature_rows) @ W.T + b, axis=1)] == iid
            if np.count_nonzero(matches) * 2 < total:
                raise CatalogError("quality_gate_failed")
        jobs.progress(key, "validating", "validation", 2, 3, 97)
        path = jobs.artifact(key)
        digest = snapshot.save(path)
        Snapshot.load(path, digest)  # проверяем пригодность формата после записи до ready
        jobs.ready(key, snapshot, digest, 3)
    except CatalogError as exc:
        jobs.fail(key, str(exc))
    except Exception as exc:
        print(f"catalog job failed: {type(exc).__name__}", flush=True)
        jobs.fail(key, "worker_failed")
    return True


def idle_gpu(uuid):
    try:
        result = subprocess.run(["nvidia-smi", "-i", uuid, "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
                                check=True, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return all(pid.strip() == str(os.getpid()) for pid in result.stdout.splitlines() if pid.strip())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", type=Path, required=True)
    ap.add_argument("--catalog", type=Path)
    ap.add_argument("--legacy-state", type=Path)
    ap.add_argument("--jobs", type=Path, required=True)
    ap.add_argument("--guard", type=Path, required=True)
    ap.add_argument("--guard-sha256", required=True)
    ap.add_argument("--detector-weights", type=Path, default=Path("yolo11x-seg.pt"))
    ap.add_argument("--device", required=True, help="UUID выделенной NVIDIA GPU")
    a = ap.parse_args()
    if sys.platform != "linux":
        ap.error("catalog worker requires Linux")
    import fcntl  # Linux service; kernel releases the worker lock on process exit.

    if not re.fullmatch(r"GPU-[0-9a-fA-F-]{36}", a.device) or os.environ.get("CUDA_VISIBLE_DEVICES") != a.device:
        ap.error("CUDA_VISIBLE_DEVICES must be the exact dedicated --device UUID")
    if not (a.jobs / "catalog.sqlite3").is_file():
        ap.error("initialize --catalog-jobs in inference first")
    jobs = CatalogJobs(a.jobs)
    cfg = json.loads((a.bundle / "config.json").read_text(encoding="utf-8"))
    with np.load(a.bundle / "head.npz", allow_pickle=False) as z:
        mapping = catalog_ids(z["classes"], a.catalog)
    fingerprint = base_fingerprint(a.bundle, cfg, mapping, a.legacy_state, a.detector_weights)
    jobs.require_separate_device(fingerprint, worker_device=a.device.lower())
    base = jobs.baseline(fingerprint)
    guard = Guard.load(a.guard, a.guard_sha256, base)
    with (a.jobs / ".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs.recover()
        while True:
            encoder = None

            def embed(data, box):
                nonlocal encoder
                from serve.model_server import Model
                import torch
                if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
                    raise RuntimeError("worker CUDA unavailable")
                if encoder is None:
                    encoder = Model(a.bundle, None, detector_weights=str(a.detector_weights), detector_device=0)
                return encoder.features(encoder.load(data), box)[0]

            started = time.monotonic()
            if process_one(jobs, base, guard, embed,
                           lambda X, y, prev, progress: fit_cuda(X, y, prev, progress, float(cfg["C"])), idle_gpu(a.device)):
                import torch
                del encoder
                if torch.cuda.is_initialized():
                    torch.cuda.synchronize()
                    print(f"worker time_s={time.monotonic() - started:.3f} cuda={a.device} "
                          f"peak_allocated={torch.cuda.max_memory_allocated()} peak_reserved={torch.cuda.max_memory_reserved()}",
                          flush=True)
                    torch.cuda.empty_cache()
                    torch.cuda.reset_peak_memory_stats()
            time.sleep(1)


if __name__ == "__main__":
    main()
