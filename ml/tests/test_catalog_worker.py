"""Независимые проверки очереди/артефактов на синтетических признаках, не GPU E2E."""
import sys
import io
import json
import tempfile
import threading
import unittest
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from serve.catalog_jobs import CatalogJobs, CatalogError  # noqa: E402
from serve.catalog_train import Guard, process_one  # noqa: E402
from serve.catalog_snapshot import Snapshot  # noqa: E402
from serve.model_server import Model, make_handler, Detection  # noqa: E402


BOX = {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5}
CREATE = "a" * 32
APPEND = "b" * 32
EXCLUDE = "c" * 32
RESTORE = "d" * 32
RETRAIN = "e" * 32


class CatalogWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.X = np.eye(5, dtype=np.float32)
        self.base = Snapshot("base", 0, "v6", self.X[:3], np.array(["a", "b", "c"]),
                             self.X[:3], np.zeros(3), ["a", "b", "c"], [], {}, [])
        self.guard = Guard(self.X[[0, 1, 2, 4]], np.array(["a", "b", "c", ""]), set())
        self.jobs = CatalogJobs(self.path)
        self.jobs.initialize(self.base, "GPU-fixture")

    def fit(self, X, y, previous, progress):
        classes = sorted(set(y))
        coef = np.stack([X[y == c].mean(0) for c in classes])
        progress(1, 1)
        return coef, np.zeros(len(classes)), classes

    def process(self, embed=None, fit=None):
        return process_one(self.jobs, self.base, self.guard,
                           embed or (lambda raw, box: self.X[3 if raw.startswith(b"new") else 0]),
                           fit or self.fit, True)

    def put(self, key, op, iid, raws=()):
        return self.jobs.put(key, op, iid, "Отметка", [(raw, BOX) for raw in raws])

    def activate(self, key):
        head, parent = self.jobs.candidate(key)
        self.jobs.activate(key, parent)
        return head

    def test_add_append_exclude_restore_across_restarts(self):
        self.put(CREATE, "create", "new", [b"new1", b"new2", b"new3"])
        self.put(APPEND, "append", "a", [b"append4"])
        self.process()
        self.assertEqual(self.jobs.status(CREATE)["phase"], "ready")
        self.assertEqual(self.jobs.active().version, "v6")
        self.assertFalse(self.process())  # append cannot replace a not-yet-activated create
        new = self.activate(CREATE)
        self.assertEqual(new.classes[np.argmax(new.W @ self.X[3])], "new")
        self.process()
        appended = self.activate(APPEND)
        self.assertEqual(list(appended.y).count("a"), 2)
        self.put(EXCLUDE, "exclude", "a")
        self.process()
        hidden = self.activate(EXCLUDE)
        self.assertNotIn("a", hidden.classes)
        self.assertEqual(list(hidden.y).count("a"), 2)  # immutable sources retained for restore
        self.jobs = CatalogJobs(self.path)
        self.jobs.initialize(self.base, "GPU-fixture")
        snapshot = self.jobs.active()
        self.assertEqual(snapshot.version, hidden.version)
        self.assertIn("a", snapshot.excluded)
        self.assertFalse(snapshot.accepts_feedback("a", appended.revision))
        self.put(RESTORE, "restore", "a")
        self.process()
        restored = self.activate(RESTORE)
        self.assertIn("a", restored.classes)
        self.assertFalse(restored.accepts_feedback("a", appended.revision))
        self.assertTrue(restored.accepts_feedback("a", restored.revision))

    def test_duplicate_request_and_restart_do_not_apply_twice(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.put(APPEND, "append", "a", [b"one"]), range(4)))
        self.assertTrue(all(row["state"] == "queued" for row in results))
        job = self.jobs.claim(True)
        self.assertEqual(job["jobId"], APPEND)
        self.jobs = CatalogJobs(self.path)
        self.jobs.recover()
        self.process()
        self.activate(APPEND)
        self.assertEqual(self.put(APPEND, "append", "a", [b"one"])["percent"], 100)
        with self.assertRaisesRegex(CatalogError, "job_conflict"):
            self.put(APPEND, "append", "b", [b"other"])
        self.assertEqual(list(self.jobs.active().y).count("a"), 2)
        self.put(CREATE, "append", "a", [b"one"])
        self.process()
        self.assertEqual(self.jobs.status(CREATE)["errorCode"], "duplicate_photo")

    def test_create_cannot_promote_unrelated_horses_or_skip_their_control(self):
        self.put(CREATE, "create", "new", [b"new1", b"new2", b"new3"])

        def overconfident_fit(X, y, previous, progress):
            W, b, classes = self.fit(X, y, previous, progress)
            W[classes.index("new"), 4] = 2
            return W, b, classes

        self.process(fit=overconfident_fit)
        self.assertEqual(self.jobs.status(CREATE)["state"], "failed")
        self.assertEqual(self.jobs.status(CREATE)["errorCode"], "quality_gate_failed")
        self.assertEqual(self.jobs.active().version, "v6")

        self.guard = Guard(self.X[:3], self.base.y, set())
        self.put(RETRAIN, "create", "new", [b"new1", b"new2", b"new3"])
        self.process()
        self.assertEqual(self.jobs.status(RETRAIN)["errorCode"], "quality_gate_failed")
        self.assertEqual(self.jobs.active().version, "v6")

    def test_restore_after_rejected_exclusion_keeps_recognition_and_expires_feedback(self):
        self.put(EXCLUDE, "exclude", "a")
        self.process(fit=lambda X, y, previous, progress: (-self.base.W[1:], self.base.b[1:], ["b", "c"]))
        self.assertEqual(self.jobs.status(EXCLUDE)["errorCode"], "quality_gate_failed")
        self.assertEqual(self.jobs.active().version, "v6")

        def unexpected_fit(*_):
            self.fail("restore without a model exclusion does not train a second head")

        self.put(RESTORE, "restore", "a")
        self.process(fit=unexpected_fit)
        restored = self.activate(RESTORE)
        np.testing.assert_array_equal(restored.W, self.base.W)
        np.testing.assert_array_equal(restored.b, self.base.b)
        self.assertEqual(restored.classes, self.base.classes)
        self.assertFalse(restored.accepts_feedback("a", self.base.revision))
        self.assertTrue(restored.accepts_feedback("a", restored.revision))
        self.assertEqual(self.jobs.status(RESTORE)["percent"], 100)

    def test_gpu_wait_and_quality_failure_leave_active_snapshot_unchanged(self):
        with self.assertRaisesRegex(CatalogError, "incompatible_device"):
            self.jobs.require_separate_device("base", worker_device="GPU-fixture")
        self.put(RETRAIN, "retrain", "")
        self.assertIsNone(self.jobs.claim(False))
        status = self.jobs.status(RETRAIN)
        self.assertEqual((status["state"], status["phase"], status["percent"]), ("queued", "waiting_device", 0))
        self.process(fit=lambda X, y, previous, progress: (-self.base.W, self.base.b, self.base.classes))
        self.assertEqual(self.jobs.status(RETRAIN)["errorCode"], "quality_gate_failed")
        self.assertEqual(self.jobs.active().version, "v6")

    def test_improvements_do_not_cancel_regressions_on_known_probes(self):
        self.guard = Guard(np.stack([self.X[0], self.X[1], self.X[1] + .75 * self.X[2], self.X[2]]),
                           np.array(["a", "a", "b", "c"]), set())

        def exchange_hits(X, y, previous, progress):
            W = previous.W.copy()
            W[0, 1], W[1, 0], W[1, 2] = 1.1, 2, .2
            return W, previous.b, previous.classes

        self.put(RETRAIN, "retrain", "")
        self.process(fit=exchange_hits)
        self.assertEqual(self.jobs.status(RETRAIN)["state"], "failed")
        self.assertEqual(self.jobs.status(RETRAIN)["errorCode"], "quality_gate_failed")
        self.assertEqual(self.jobs.active().revision, 0)

    def test_corrupt_candidate_does_not_publish(self):
        self.put(APPEND, "append", "a", [b"append"])
        self.process()
        self.jobs.artifact(APPEND).write_bytes(b"not npz")
        with self.assertRaisesRegex(CatalogError, "incompatible_artifact"):
            self.jobs.candidate(APPEND)
        self.assertEqual(self.jobs.active().version, "v6")

    def test_loopback_identify_keeps_old_snapshot_until_activation_and_expires_feedback(self):
        # Настоящие HTTP, SQLite и ранжирование; эмбеддер заменён синтетическим признаком.
        model = Model.__new__(Model)
        model.jobs, model.snapshot = self.jobs, self.jobs.active()
        model.activation_lock, model.catalog_lock = threading.Lock(), threading.Lock()
        model.fingerprint, model.recent, model.fb = "base", OrderedDict(), {}
        model.managed_feedback = self.path
        model.axis = self.X[0]
        model.cfg = {"side_threshold": 0.1, "side_map": {}, "new_threshold": 0.3}
        model.features = lambda *_: (self.X[0], {"raw": self.X[0]}, self.X[0], Detection((0, 0, 1, 1), 1, -1, None))
        token = "token-for-synthetic-loopback-test"
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(model, token)) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()

            def request(method, path, fields=None, authorized=True):
                headers = {"Authorization": f"Bearer {token}"} if authorized else {}
                body = None
                if fields is not None:
                    headers["Content-Type"] = "multipart/form-data; boundary=fixture"
                    body = b"".join(f'--fixture\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
                                    + value + b"\r\n" for key, value in fields.items()) + b"--fixture--\r\n"
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            try:
                image = io.BytesIO()
                Image.new("RGB", (8, 8)).save(image, "JPEG")
                fields = {"image": image.getvalue(), "box": json.dumps(BOX).encode()}
                path = f"/catalog-jobs/{EXCLUDE}"
                self.assertEqual(request("GET", path, authorized=False)[0], 401)
                model.jobs = None
                try:
                    status, error = request("GET", path)
                    self.assertEqual((status, error["error"]["code"]), (501, "catalog_not_configured"))
                finally:
                    model.jobs = self.jobs
                status, first = request("POST", "/identify", fields)
                self.assertEqual((status, first["candidates"][0]["individualId"]), (200, "a"))
                fb = {"featureId": first["featureId"].encode(), "individualId": b"a"}
                self.assertEqual(request("POST", "/feedback", fb)[0], 200)
                status, job = request("PUT", path, {"individualId": b"a", "operation": b"exclude"})
                self.assertEqual((status, job["state"]), (202, "queued"))
                self.assertEqual(request("POST", path + "/activate")[0], 409)
                self.process()
                self.assertEqual(request("GET", path)[1]["percent"], 99)
                self.assertEqual(request("POST", "/identify", fields)[1]["model_version"], "v6")
                stable = request("POST", path + "/activate")[1]
                self.assertEqual(stable, request("POST", path + "/activate")[1])
                self.assertEqual((stable["state"], stable["percent"]), ("completed", 100))
                after = request("POST", "/identify", fields)[1]
                self.assertEqual(after["model_version"], stable["modelVersion"])
                self.assertNotIn("a", [row["individualId"] for row in after["candidates"]])
                self.assertEqual(request("POST", "/feedback", fb)[0], 400)
                self.put(RESTORE, "restore", "a")
                self.process()
                self.assertEqual(request("POST", f"/catalog-jobs/{RESTORE}/activate")[0], 200)
                self.assertEqual(request("POST", "/feedback", fb)[0], 404)
            finally:
                server.shutdown()
                serving.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
