"""Dataset discovery: works with folder-per-horse layouts or a CSV with labels.

Output is a single table `meta.csv` with one row per source image:
    image_id, path, identity, timestamp, month, season, session
`identity` is "" for unlabeled images (query-only).
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path

import pandas as pd
from PIL import Image

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

PATH_COL_CANDIDATES = ["path", "file", "filename", "file_name", "image", "img", "photo", "фото", "файл"]
ID_COL_CANDIDATES = ["identity", "id", "individual", "horse", "horse_id", "name", "label",
                     "кличка", "имя", "особь", "лошадь"]
DATE_COL_CANDIDATES = ["date", "datetime", "timestamp", "дата", "time"]


def _pick_col(df: pd.DataFrame, candidates, explicit=None):
    if explicit:
        return explicit
    lower = {c.lower().strip(): c for c in df.columns}
    for c in candidates:
        if c in lower:
            return lower[c]
    return None


def exif_datetime(path: str | os.PathLike):
    """DateTimeOriginal from EXIF, or None."""
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            sub = exif.get_ifd(0x8769)  # Exif sub-IFD
            raw = sub.get(36867) or sub.get(36868) or exif.get(306)
        if raw:
            return datetime.strptime(str(raw).strip()[:19], "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    return None


def season_of(month):
    if month is None or pd.isna(month):
        return "unknown"
    m = int(month)
    if m in (12, 1, 2):
        return "winter"
    if m in (3, 4, 5):
        return "spring"
    if m in (6, 7, 8):
        return "summer"
    return "autumn"


def _image_id(path: str) -> str:
    return hashlib.md5(path.encode("utf-8")).hexdigest()[:12]


def discover(root: str, labels_csv: str | None = None, path_col=None, id_col=None, date_col=None,
             id_from: str = "parent") -> pd.DataFrame:
    """Build the meta table.

    id_from: 'parent' -> identity = name of the image's parent folder;
             'first'  -> identity = first sub-folder under root (for root/<horse>/<season>/img.jpg).
    Images lying directly in root get identity "".
    """
    root_p = Path(root)
    rows = []
    if labels_csv:
        sep = ";" if open(labels_csv, encoding="utf-8", errors="ignore").readline().count(";") > 0 else ","
        lab = pd.read_csv(labels_csv, sep=sep)
        pc = _pick_col(lab, PATH_COL_CANDIDATES, path_col)
        ic = _pick_col(lab, ID_COL_CANDIDATES, id_col)
        dc = _pick_col(lab, DATE_COL_CANDIDATES, date_col)
        if pc is None or ic is None:
            raise ValueError(f"Не нашёл колонки пути/особи в {labels_csv}: {list(lab.columns)}. "
                             f"Укажи --path-col и --id-col явно.")
        # index all files once so that CSV can contain bare file names
        by_name = {}
        for p in root_p.rglob("*"):
            if p.suffix.lower() in IMG_EXT:
                by_name.setdefault(p.name, str(p))
        for _, r in lab.iterrows():
            raw = str(r[pc])
            cand = [root_p / raw, Path(raw)]
            path = next((str(c) for c in cand if c.is_file()), by_name.get(Path(raw).name))
            if path is None:
                continue
            ts = None
            if dc and not pd.isna(r[dc]):
                ts = pd.to_datetime(r[dc], errors="coerce", dayfirst=True)
                ts = None if pd.isna(ts) else ts.to_pydatetime()
            rows.append(dict(path=path, identity=str(r[ic]).strip(), timestamp=ts))
    else:
        for p in sorted(root_p.rglob("*")):
            if p.suffix.lower() not in IMG_EXT or p.name.startswith("."):
                continue
            rel = p.relative_to(root_p)
            if len(rel.parts) == 1:
                ident = ""
            elif id_from == "first":
                ident = rel.parts[0]
            else:
                ident = p.parent.name
            rows.append(dict(path=str(p), identity=ident, timestamp=None))

    df = pd.DataFrame(rows)
    if df.empty:
        raise ValueError(f"Не нашёл изображений в {root}")
    # EXIF timestamps where missing
    df["timestamp"] = [t if t is not None else exif_datetime(p) for p, t in zip(df.path, df.timestamp)]
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df["month"] = df["timestamp"].dt.month
    df["season"] = [season_of(m) for m in df["month"]]
    df["image_id"] = [_image_id(p) for p in df.path]
    df = df.drop_duplicates("image_id").reset_index(drop=True)
    df["session"] = time_sessions(df)
    return df[["image_id", "path", "identity", "timestamp", "month", "season", "session"]]


def time_sessions(df: pd.DataFrame, gap_minutes: float = 30.0) -> list[str]:
    """Group photos of the same identity taken within `gap_minutes` of each other into one session.

    Photos from one burst/encounter are near-duplicates; if one is the query and the other is in the
    gallery the accuracy is inflated. Evaluation always excludes the query's own session.
    Photos without a timestamp get their own session here; evaluate.py additionally merges
    near-duplicate images by embedding similarity.
    """
    sess = [""] * len(df)
    for ident, g in df.groupby("identity", sort=False):
        g = g.sort_values("timestamp")
        k, prev = 0, None
        for idx, ts in zip(g.index, g.timestamp):
            if pd.isna(ts):
                sess[idx] = f"{ident}|img{idx}"
                continue
            if prev is not None and (ts - prev).total_seconds() > gap_minutes * 60:
                k += 1
            sess[idx] = f"{ident}|s{k}"
            prev = ts
    return sess


def summarize(df: pd.DataFrame) -> str:
    lab = df[df.identity != ""]
    per = lab.groupby("identity").size()
    lines = [
        f"изображений: {len(df)}, размечено: {len(lab)}, неразмечено: {len(df) - len(lab)}",
        f"особей: {lab.identity.nunique()}",
        f"фото на особь: min={per.min() if len(per) else 0}, median={per.median() if len(per) else 0}, "
        f"max={per.max() if len(per) else 0}",
        f"с датой (EXIF/CSV): {df.timestamp.notna().sum()}",
        f"сезоны: {df.season.value_counts().to_dict()}",
        f"сессий (серий съёмки): {lab.session.nunique()}"
        + ("  [дат нет: каждое фото пока отдельная серия, дубли склеятся по эмбеддингам на шаге 3]"
           if df.timestamp.notna().sum() == 0 else ""),
        f"особей с >=2 сессиями (пригодны для честной проверки): "
        f"{(lab.groupby('identity').session.nunique() >= 2).sum()}",
    ]
    return "\n".join(lines)
