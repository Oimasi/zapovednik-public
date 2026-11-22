"""Контракт provisioned dashboard; без Grafana и сторонних зависимостей."""

import json
from pathlib import Path
import re
import unittest


DASHBOARD = Path(__file__).resolve().parents[1] / "grafana/dashboards/cushki-overview.json"


def walk(panels):
    for panel in panels:
        yield panel
        yield from walk(panel.get("panels", []))


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
        cls.panels = list(walk(cls.dashboard["panels"]))
        cls.targets = [target for panel in cls.panels for target in panel.get("targets", [])]

    def test_import_identity_and_native_panels(self):
        self.assertEqual(self.dashboard["uid"], "cushki-overview")
        self.assertIn(self.dashboard["schemaVersion"], (39, 41))
        self.assertEqual(self.dashboard["refresh"], "15s")
        self.assertEqual(self.dashboard["time"], {"from": "now-15m", "to": "now"})
        ids = [panel["id"] for panel in self.panels]
        self.assertEqual(len(ids), len(set(ids)))
        for panel in self.panels:
            self.assertIn(panel["type"], {"row", "text", "stat", "timeseries", "bargauge", "table"})
            pos = panel["gridPos"]
            self.assertTrue(0 <= pos["x"] < 24)
            self.assertTrue(0 < pos["w"] <= 24 - pos["x"])
            if panel.get("targets"):
                self.assertEqual(panel["datasource"]["uid"], "cushki-prometheus")
                self.assertTrue(panel["fieldConfig"]["defaults"].get("noValue"))

    def test_queries_use_real_metrics_and_no_fake_fallbacks(self):
        self.assertGreater(len(self.targets), 20)
        for target in self.targets:
            self.assertEqual(target["datasource"]["uid"], "cushki-prometheus")
            expression = target["expr"]
            self.assertRegex(expression, r"(?:cushki_|node_|DCGM_|\bup\{)")
            self.assertNotRegex(expression, r"\bvector\s*\(|\bor\s+0\b|\bbool\b")
            self.assertNotRegex(expression.lower(), r"request_?id|user_?id|chat_?id|photo|queue")
        self.assertNotIn("unsafeHTML", json.dumps(self.dashboard))
        variables = self.dashboard["templating"]["list"]
        self.assertEqual([variable["name"] for variable in variables], ["node"])
        self.assertIn('job="cushki-node"', variables[0]["query"]["query"])

    def test_latency_has_sample_guards(self):
        p95 = [target["expr"] for target in self.targets if "histogram_quantile" in target["expr"]]
        self.assertEqual(len(p95), 2)
        for expression in p95:
            self.assertIn("0.95", expression)
            self.assertRegex(expression, r"and on\s*\(\s*\)")
            self.assertIn("cushki_request_duration_seconds_count", expression)
            self.assertIn(">= 20", expression)
            self.assertIn("[5m]", expression)
        mean = [target["expr"] for target in self.targets if "_seconds_sum" in target["expr"]]
        self.assertEqual(len(mean), 2)
        for expression in mean:
            self.assertIn("> 0", expression)
            self.assertIn("and on()", expression)

    def test_missing_values_are_gray_including_collapsed_stats(self):
        for panel in self.panels:
            if panel["type"] not in {"stat", "bargauge"}:
                continue
            with self.subTest(panel=panel["id"]):
                defaults = panel["fieldConfig"]["defaults"]
                mappings = {
                    mapping["options"]["match"]: mapping["options"]["result"]
                    for mapping in defaults.get("mappings", [])
                    if mapping["type"] == "special"
                }
                for value in ("null", "nan"):
                    self.assertIn(value, mappings)
                    self.assertEqual(mappings[value]["color"], "gray")
                    self.assertEqual(mappings[value]["text"], defaults["noValue"])
                if panel["type"] == "stat":
                    self.assertEqual(panel["options"]["colorMode"], "value")

    def test_brand_is_visible_in_kiosk_content(self):
        first = self.dashboard["panels"][0]
        self.assertEqual(first["title"], "")
        self.assertTrue(first["options"]["content"].startswith("### Особь · команда CUshki\n"))
        self.assertIn("Демо без ML", first["options"]["content"])

    def test_truthful_sections_and_units(self):
        text = " ".join(panel.get("options", {}).get("content", "") for panel in self.panels)
        self.assertIn("Решения пользователей — не accuracy", text)
        self.assertIn("Демо не является моделью", text)
        self.assertIn("GPU ещё не подключён", text)
        self.assertIn("≥20 запросах/5 мин", text)
        rows = [panel for panel in self.panels if panel["type"] == "row"]
        self.assertTrue(all(row["collapsed"] for row in rows))
        for panel in self.panels:
            for target in panel.get("targets", []):
                if re.search(r"DCGM_FI_DEV_FB_(USED|FREE)", target["expr"]):
                    self.assertIn("1024 * 1024", target["expr"])
                    self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "bytes")
                if "cushki_validation_" in target["expr"]:
                    self.assertNotIn("cushki_feedback_", target["expr"])


if __name__ == "__main__":
    unittest.main()
