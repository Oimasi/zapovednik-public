import csv
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from catalog_holdout import fit_rows, stage, validate_guard, validate_unknown  # noqa: E402


def row(path, iid, split, digest, date):
    return dict(path=path, identity=iid, split=split, sha256=digest, date_group=date,
                session=f"{iid}-{date}", date_trusted="1", label_suspect="0")


class HoldoutPreparation(unittest.TestCase):
    def setUp(self):
        self.rows = [row("train-a", "A", "train", "a" * 64, "A1"),
                     row("train-b", "B", "train", "b" * 64, "B1"),
                     row("held-train", "X", "train", "c" * 64, "C1"),
                     row("val-a", "A", "val", "d" * 64, "A2"),
                     row("val-b", "B", "val", "e" * 64, "B2"),
                     row("test-a", "A", "test", "f" * 64, "A3")]
        self.fit = self.rows[:2]
        self.audited = [dict(path=r["path"], sha256=r["sha256"], target_confirmed="1", duplicates_cleared="1",
                             box='{"x":0,"y":0,"w":0.5,"h":0.5}') for r in self.rows[3:5]]

    def test_stage_uses_only_train_and_rejects_encoder_with_holdout(self):
        crops = [dict(r, identity=r["identity"] + " (42 фото)") for r in self.fit]
        self.assertEqual(fit_rows(self.rows, crops, "X"), self.fit)
        with self.assertRaisesRegex(ValueError, "holdout identity"):
            fit_rows(self.rows, crops + [dict(self.rows[2], identity="X (3 фото)")], "X")

    def test_guard_requires_full_coverage_and_never_accepts_test(self):
        self.assertEqual([p[0] for p in validate_guard(self.rows, self.fit, self.audited)], self.rows[3:5])
        with self.assertRaisesRegex(ValueError, "coverage"):
            validate_guard(self.rows, self.fit, self.audited[:1])
        wrong = self.audited[:1] + [dict(self.audited[1], path="test-a", sha256="f" * 64)]
        with self.assertRaisesRegex(ValueError, "val"):
            validate_guard(self.rows, self.fit, wrong)

    def test_guard_rejects_revived_fit_date_and_unaudited_roi(self):
        with self.assertRaisesRegex(ValueError, "audit"):
            validate_guard(self.rows, self.fit, [dict(self.audited[0], target_confirmed="0")] + self.audited[1:])
        self.rows[3]["date_group"] = self.fit[0]["date_group"]
        with self.assertRaisesRegex(ValueError, "overlap"):
            validate_guard(self.rows, self.fit, self.audited)

    def test_unknown_controls_have_audited_identity_provenance_and_no_overlap(self):
        external = [dict(self.audited[0], path="outside/1.jpg", sha256="1" * 64, identity="Other A",
                         session="external-2025-01", license="CC BY 4.0", source="https://example.org/1.jpg"),
                    dict(self.audited[1], path="outside/2.jpg", sha256="2" * 64, identity="Other B",
                         session="external-2025-02", license="CC BY 4.0", source="https://example.org/2.jpg")]
        self.assertEqual([row for row, _ in validate_unknown(self.rows, external)], external)
        for name, change in (
            ("known identity", {"identity": "x"}),
            ("known bytes", {"sha256": self.rows[-1]["sha256"]}),
            ("same session", {"session": external[1]["session"]}),
            ("missing license", {"license": ""}),
            ("unverified", {"duplicates_cleared": "0"}),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_unknown(self.rows, [dict(external[0], **change), external[1]])

    def test_stage_copies_fit_rows_only_and_preserves_cache_alignment(self):
        with tempfile.TemporaryDirectory() as root:
            inp = Path(root) / "cache"
            out = Path(root) / "staged"
            (inp / "emb").mkdir(parents=True)
            order = [dict(r, identity=r["identity"] + " (42 фото)")
                     for r in (self.rows[5], self.fit[1], self.rows[3], self.fit[0])]
            with (inp / "crops.csv").open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(order[0]))
                writer.writeheader()
                writer.writerows(order)
            input_features = np.zeros((4, 2048), dtype=np.float32)
            input_features[0] = np.nan  # sealed fixture row must never enter output or validation
            input_features[1, 5], input_features[2, 7], input_features[3, 9] = 1, 1, 1
            for variant in ("raw", "masked"):
                np.save(inp / "emb" / f"dinov2_ft_{variant}.npy", input_features)
            stage(self.fit, inp, out)
            vectors = np.load(out / "emb" / "dinov2_ft_raw.npy", allow_pickle=False)
            self.assertEqual(list(vectors.argmax(axis=1)), [9, 5])
            text = (out / "train.csv").read_text(encoding="utf-8")
            self.assertNotIn("test-a", text)
            self.assertNotIn("val-a", text)


if __name__ == "__main__":
    unittest.main()
