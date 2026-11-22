"""Долговечная очередь и атомарный указатель на принятый артефакт. Общий локальный диск, один worker."""
import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager

from serve.catalog_snapshot import Snapshot


class CatalogError(ValueError):
    pass


JOB_ID = re.compile(r"[0-9a-f]{32}")
INDIVIDUAL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LIMITS = {"create": (3, 10), "append": (1, 10), "exclude": (0, 0), "restore": (0, 0), "retrain": (0, 0)}


class CatalogJobs:
    def __init__(self, root):
        self.root = root

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.root / "catalog.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def artifact(self, key):
        if key != "base" and not JOB_ID.fullmatch(key):
            raise CatalogError("invalid_input")
        return self.root / f"{key}.npz"

    def initialize(self, base, serving_device):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS baseline (
                    base TEXT PRIMARY KEY, sha TEXT NOT NULL, serving_device TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS active (
                    id INTEGER PRIMARY KEY CHECK(id = 1), base TEXT NOT NULL,
                    job TEXT NOT NULL, sha TEXT NOT NULL, revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, op TEXT NOT NULL, iid TEXT NOT NULL,
                    state TEXT NOT NULL, phase TEXT NOT NULL, completed INTEGER NOT NULL,
                    total INTEGER NOT NULL, percent INTEGER NOT NULL, error TEXT, parent INTEGER,
                    sha TEXT, version TEXT
                );
                CREATE TABLE IF NOT EXISTS photos (
                    job TEXT NOT NULL, step INTEGER NOT NULL, box TEXT NOT NULL, data BLOB NOT NULL,
                    PRIMARY KEY (job, step)
                );
            """)
        with self.db(write=True) as db:
            row = db.execute("SELECT base FROM active WHERE id=1").fetchone()
            if row is None:
                digest = base.save(self.artifact("base"))
                db.execute("INSERT INTO active VALUES (1, ?, 'base', ?, 0)", (base.base, digest))
                db.execute("INSERT INTO baseline VALUES (?, ?, ?)", (base.base, digest, serving_device))
            elif row["base"] != base.base:
                raise CatalogError("incompatible_base")

    def initialized(self):
        if not (self.root / "catalog.sqlite3").is_file():
            return False
        with self.db() as db:
            schema = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='active'").fetchone()
            return schema is not None and db.execute("SELECT 1 FROM active WHERE id=1").fetchone() is not None

    def require_separate_device(self, fingerprint, worker_device=None, serving_device=None):
        with self.db() as db:
            row = db.execute("SELECT serving_device FROM baseline WHERE base=?", (fingerprint,)).fetchone()
        if row is None or row[0] == worker_device or (serving_device is not None and row[0] != serving_device):
            raise CatalogError("incompatible_device")

    def baseline(self, fingerprint):
        with self.db() as db:
            row = db.execute("SELECT sha FROM baseline WHERE base=?", (fingerprint,)).fetchone()
        if row is None:
            raise CatalogError("incompatible_base")
        snapshot = Snapshot.load(self.artifact("base"), row["sha"])
        if snapshot.base != fingerprint or snapshot.revision:
            raise CatalogError("incompatible_base")
        return snapshot

    def active(self):
        with self.db() as db:
            row = db.execute("SELECT * FROM active WHERE id=1").fetchone()
        if row is None:
            raise CatalogError("uninitialized_catalog")
        snap = Snapshot.load(self.artifact(row["job"]), row["sha"])
        if snap.base != row["base"] or snap.revision != row["revision"]:
            raise CatalogError("incompatible_artifact")
        return snap

    @staticmethod
    def _row(db, key):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        if row is None:
            raise CatalogError("job_not_found")
        return row

    @staticmethod
    def _public(row):
        result = dict(jobId=row["id"], state=row["state"], phase=row["phase"], completed=row["completed"],
                      total=row["total"], percent=row["percent"])
        if row["state"] == "completed":
            result["modelVersion"] = row["version"]
        if row["error"]:
            result["errorCode"] = row["error"]
        return result

    def put(self, key, op, iid, name, photos):
        if (not JOB_ID.fullmatch(key) or op not in LIMITS or len(name) > 80 or
                (op == "retrain" and iid) or (op != "retrain" and not INDIVIDUAL_ID.fullmatch(iid)) or
                (op == "create" and not name)):
            raise CatalogError("invalid_input")
        low, high = LIMITS[op]
        if len(photos) < low:
            raise CatalogError("too_few_images")
        if len(photos) > high:
            raise CatalogError("too_many_images")
        boxes = [json.dumps(box, sort_keys=True) for _, box in photos]
        digest = hashlib.sha256(json.dumps([op, iid, name, boxes]).encode())
        seen = set()
        for data, _ in photos:
            checksum = hashlib.sha256(data).digest()
            if checksum in seen:
                raise CatalogError("duplicate_photo")
            seen.add(checksum)
            digest.update(checksum)
        fingerprint = digest.hexdigest()
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise CatalogError("job_conflict")
                return self._public(row)
            if db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running','validating')").fetchone()[0] >= 8:
                raise CatalogError("queue_full")
            db.execute("""INSERT INTO jobs (id, fingerprint, op, iid, state, phase, completed, total, percent)
                          VALUES (?, ?, ?, ?, 'queued', 'queued', 0, ?, 0)""", (key, fingerprint, op, iid, len(photos)))
            db.executemany("INSERT INTO photos VALUES (?, ?, ?, ?)",
                           ((key, i, box, data) for i, (box, (data, _)) in enumerate(zip(boxes, photos))))
            return self._public(self._row(db, key))

    def status(self, key):
        with self.db() as db:
            return self._public(self._row(db, key))

    def recover(self):
        # Вызывать только после получения эксклюзивного lock worker; ready не сбрасывается.
        with self.db(write=True) as db:
            db.execute("""UPDATE jobs SET state='queued', phase='queued', completed=0,
                          total=(SELECT count(*) FROM photos WHERE job=jobs.id), percent=0
                          WHERE state='running' OR (state='validating' AND phase!='ready')""")

    def claim(self, device_ready):
        with self.db(write=True) as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('running','validating') LIMIT 1").fetchone():
                return None
            row = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            if not device_ready:
                db.execute("UPDATE jobs SET phase='waiting_device' WHERE id=?", (row["id"],))
                return None
            rev = db.execute("SELECT revision FROM active WHERE id=1").fetchone()[0]
            db.execute("UPDATE jobs SET state='running', phase='embedding', parent=? WHERE id=?", (rev, row["id"]))
            return {**self._public(row), "op": row["op"], "iid": row["iid"], "parent": rev}

    def photo(self, key, step):
        with self.db() as db:
            row = db.execute("SELECT data, box FROM photos WHERE job=? AND step=?", (key, step)).fetchone()
        return row["data"], json.loads(row["box"])

    def progress(self, key, state, phase, completed, total, percent):
        with self.db(write=True) as db:
            db.execute("UPDATE jobs SET state=?, phase=?, completed=?, total=?, percent=? WHERE id=?",
                       (state, phase, completed, total, percent, key))

    def ready(self, key, snapshot, digest, count):
        with self.db(write=True) as db:
            db.execute("""UPDATE jobs SET state='validating', phase='ready', completed=?, total=?, percent=99,
                          sha=?, version=? WHERE id=?""", (count, count, digest, snapshot.version, key))

    def fail(self, key, code):
        with self.db(write=True) as db:
            db.execute("UPDATE jobs SET state='failed', phase='failed', error=? WHERE id=? AND state!='completed'",
                       (code, key))
            db.execute("DELETE FROM photos WHERE job=?", (key,))

    def candidate(self, key):
        with self.db() as db:
            row = self._row(db, key)
            if row["phase"] != "ready":
                raise CatalogError("job_not_ready")
            active = db.execute("SELECT base, revision FROM active WHERE id=1").fetchone()
        if row["parent"] != active["revision"]:
            raise CatalogError("stale_artifact")
        try:
            snap = Snapshot.load(self.artifact(key), row["sha"])
        except (OSError, KeyError, ValueError) as e:
            raise CatalogError("incompatible_artifact") from e
        if snap.base != active["base"] or snap.revision != row["parent"] + 1 or snap.version != row["version"]:
            raise CatalogError("incompatible_artifact")
        return snap, row["parent"]

    def activate(self, key, parent):
        with self.db(write=True) as db:
            row = self._row(db, key)
            if row["state"] == "completed":
                return self._public(row)
            if row["phase"] != "ready" or row["parent"] != parent:
                raise CatalogError("job_not_ready")
            count = db.execute("UPDATE active SET job=?, sha=?, revision=? WHERE id=1 AND revision=?",
                               (key, row["sha"], parent + 1, parent)).rowcount
            if not count:
                raise CatalogError("stale_artifact")
            db.execute("UPDATE jobs SET state='completed', phase='completed', percent=100 WHERE id=?", (key,))
            db.execute("DELETE FROM photos WHERE job=?", (key,))
            return self._public(self._row(db, key))
