"""Подготовка одноэнкодерного holdout и guard из проверенных v1-артефактов. Только non-production."""
import argparse
import csv
import hashlib
import re
import sys
import unicodedata
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from serve.model_server import parse_box  # noqa: E402


def key(path):
    return unicodedata.normalize("NFC", re.sub(r"^.*?data/raw/", "", path.replace("\\", "/")))


def crop_identity(value):
    return unicodedata.normalize("NFC", re.sub(r" \(\d+ фото\)$", "", value))


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def index(items):
    result = {key(row["path"]): row for row in items}
    if len(items) != len(result):
        raise ValueError("duplicate manifest/crop path")
    return result


def fit_rows(manifest, encoder_crops, holdout):
    index(manifest)
    enc = index(encoder_crops)
    if (any(crop_identity(row["identity"]) == holdout for row in enc.values()) or
            any(r["identity"] == holdout and key(r["path"]) in enc for r in manifest)):
        raise ValueError("encoder crop list contains the holdout identity")
    fit = [r for r in manifest if r["split"] == "train" and r["label_suspect"] == "0" and r["identity"] != holdout]
    if not fit or not any(r["split"] == "train" and r["identity"] == holdout for r in manifest):
        raise ValueError("holdout identity missing from train manifest")
    matched = [r for r in manifest if key(r["path"]) in enc]
    if any(r["identity"] != crop_identity(enc[key(r["path"])]["identity"]) for r in matched):
        raise ValueError("manifest/crop identity mismatch")
    if any(key(r["path"]) not in enc for r in fit):
        raise ValueError("encoder crop list does not cover expected train rows")
    return fit


def validate_guard(manifest, fit, audited):
    original = index(manifest)
    index(audited)
    identities = {r["identity"] for r in fit}
    blocked = [r for r in manifest if r["split"] != "val"]  # весь train и embargo test — только метаданные
    checks = ("sha256", "date_group", "session")
    embargo = {column: {r[column] for r in blocked if r[column]} for column in checks}
    selected = []
    for mark in audited:
        r = original.get(key(mark["path"]))
        if r is None or r["split"] != "val" or r["label_suspect"] != "0" or r["identity"] not in identities:
            raise ValueError("guard must use only non-suspect val rows of existing classes")
        if (mark["target_confirmed"] != "1" or mark["duplicates_cleared"] != "1" or
                not re.fullmatch(r"[0-9a-f]{64}", r["sha256"]) or r["sha256"] != mark["sha256"]):
            raise ValueError("guard audit missing confirmed target, duplicate clearance, or matching SHA256")
        if r["date_trusted"] != "1" or any(not r[c] or r[c] in embargo[c] for c in checks):
            raise ValueError("guard overlap with train/test SHA, date group or session")
        embargo["sha256"].add(r["sha256"])
        selected.append((r, parse_box(mark["box"])))
    missing = identities - {r["identity"] for r, _ in selected}
    if missing:
        raise ValueError(f"guard coverage missing: {', '.join(sorted(missing))}")
    return selected


def validate_unknown(manifest, audited):
    index(audited)
    local_ids = {unicodedata.normalize("NFC", r["identity"]).strip().casefold() for r in manifest}
    hashes = {r["sha256"] for r in manifest}
    sessions = {r["session"] for r in manifest}
    identities, selected = set(), []
    for r in audited:
        identity = unicodedata.normalize("NFC", r["identity"]).strip().casefold()
        if not identity or identity in local_ids:
            raise ValueError("unknown control identity is missing or present in the local manifest")
        if (r["target_confirmed"] != "1" or r["duplicates_cleared"] != "1" or not r["license"].strip()
                or not r["source"].strip() or not re.fullmatch(r"[0-9a-f]{64}", r["sha256"])):
            raise ValueError("unknown control audit requires target, duplicate clearance, SHA256 and photo rights")
        if not r["session"].strip() or r["session"] in sessions or r["sha256"] in hashes:
            raise ValueError("unknown control overlap by SHA256 or session")
        hashes.add(r["sha256"])
        sessions.add(r["session"])
        identities.add(identity)
        selected.append((r, parse_box(r["box"])))
    if len(identities) < 2:
        raise ValueError("unknown control needs at least two independent identities")
    return selected


def write_rows(path, items):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(items[0]))
        writer.writeheader()
        writer.writerows(items)


def stage(fit, cache, out):
    crops = rows(cache / "crops.csv")
    positions = {p: i for i, p in enumerate(index(crops))}
    indices = [positions[key(r["path"])] for r in fit]
    ordered = [crops[i] for i in indices]
    if any(r["identity"] != crop_identity(c["identity"]) for r, c in zip(fit, ordered)):
        raise ValueError("holdout cache identity mismatch")
    arrays = []
    for variant in ("raw", "masked"):
        name = f"dinov2_ft_{variant}.npy"
        src = np.load(cache / "emb" / name, mmap_mode="r", allow_pickle=False)
        if src.shape != (len(crops), 2048):
            raise ValueError("unexpected holdout DINOv2-L cache shape")
        features = src[indices]  # только train данного holdout; sealed rows не читаем
        if not np.isfinite(features).all() or not np.allclose(np.linalg.norm(features, axis=1), 1.0, atol=0.02):
            raise ValueError("invalid selected cache features")
        arrays.append((name, features))
    (out / "emb").mkdir(parents=True, exist_ok=False)
    write_rows(out / "crops.csv", ordered)
    write_rows(out / "train.csv", fit)
    for name, features in arrays:
        np.save(out / "emb" / name, features, allow_pickle=False)
    print(f"staged fit/gallery: {len(fit)} rows, {len({r['identity'] for r in fit})} identities")


def build_guard(fit, selection, bundle, catalog, detector, source, out, unknown=(), unknown_source=None):
    import json
    from serve.catalog_snapshot import Snapshot, base_fingerprint, catalog_ids, sha256
    from serve.catalog_train import Guard
    from serve.model_server import Model

    cfg = json.loads((bundle / "config.json").read_text(encoding="utf-8"))
    if cfg.get("members") or cfg.get("fit_splits") != ["train"]:
        raise ValueError("the guard recipe is for a standalone train-only holdout bundle, not v6")
    if index(rows(Path(cfg["manifest"]))) != index(fit):
        raise ValueError("bundle fit manifest does not match audited holdout fit rows")
    with np.load(bundle / "head.npz", allow_pickle=False) as z:
        mapping = catalog_ids(z["classes"], catalog)
        W, b = z["coef"], z["intercept"]
    with np.load(bundle / "gallery.npz", allow_pickle=False) as z:
        X, y = z["X"], z["ids"]
    expected = {r["identity"] for r in fit}
    if set(mapping) != set(y) or set(mapping) != expected or len(y) != len(fit) or len(set(mapping.values())) != len(mapping):
        raise ValueError("head/gallery do not match holdout fit roster")
    stamp = base_fingerprint(bundle, cfg, mapping, None, detector)
    base = Snapshot(stamp, 0, cfg["model_version"], X, [mapping[c] for c in y], W, b,
                    list(mapping.values()), [], {}, [])
    model = Model(bundle, catalog, detector_weights=str(detector.resolve(strict=True)))
    source = source.resolve(strict=True)
    vectors, labels, hashes = [], [], []
    photos = [(row, box, source, mapping[row["identity"]]) for row, box in selection]
    if unknown:
        external = unknown_source.resolve(strict=True)
        photos.extend((row, box, external, "") for row, box in unknown)
    for row, box, directory, label in photos:
        file = (directory / key(row["path"])).resolve(strict=True)
        if not file.is_relative_to(directory):
            raise ValueError("guard source path outside approved root")
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError("guard source bytes do not match approved SHA256")
        vectors.append(model.features(model.load(raw), box)[0])
        labels.append(label)
        hashes.append(row["sha256"])
    with out.open("xb") as stream:
        np.savez(stream, base=stamp, X=np.asarray(vectors, np.float32), y=labels, sha256=hashes)
    digest = sha256(out)
    Guard.load(out, digest, base)
    print(f"guard verified: {len(labels)} rows, {len(set(labels) - {''})} known identities, "
          f"{len(unknown)} unknown photos, sha256={digest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="канонический v1/manifest.csv")
    parser.add_argument("--encoder-crops", type=Path, required=True, help="crops.csv исходного holdout FT")
    parser.add_argument("--holdout", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    staging = sub.add_parser("stage")
    staging.add_argument("--cache", type=Path, required=True, help="embed_all соответствующего holdout checkpoint")
    staging.add_argument("--out", type=Path, required=True)
    guard = sub.add_parser("guard")
    for arg in ("audit", "bundle", "catalog", "detector", "source", "out"):
        guard.add_argument(f"--{arg}", type=Path, required=True)
    guard.add_argument("--unknown-audit", type=Path)
    guard.add_argument("--unknown-source", type=Path)
    a = parser.parse_args()
    manifest = rows(a.manifest)
    fit = fit_rows(manifest, rows(a.encoder_crops), a.holdout)
    if a.action == "stage":
        stage(fit, a.cache, a.out)
    else:
        if bool(a.unknown_audit) != bool(a.unknown_source):
            parser.error("--unknown-audit and --unknown-source must be supplied together")
        selection = validate_guard(manifest, fit, rows(a.audit))
        unknown = validate_unknown(manifest, rows(a.unknown_audit)) if a.unknown_audit else ()
        build_guard(fit, selection, a.bundle, a.catalog, a.detector, a.source, a.out, unknown, a.unknown_source)


if __name__ == "__main__":
    main()
