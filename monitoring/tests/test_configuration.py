"""Структурные проверки границ доступа; реальные парсеры запускаются в CI."""

import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def config(name):
    # JSON — подмножество YAML, позволяет проверять конфиги без PyYAML.
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


class MonitoringConfigurationTests(unittest.TestCase):
    def test_stack_has_only_bounded_loopback_services(self):
        self.assertTrue((ROOT / "compose.yaml").is_file(), "Нужен изолированный compose monitoring")
        services = config("compose.yaml")["services"]
        self.assertEqual(set(services), {"grafana", "prometheus", "node-exporter"})
        self.assertLessEqual(sum(float(service["cpus"]) for service in services.values()), 1)
        self.assertEqual([services[name]["mem_limit"] for name in ("grafana", "prometheus", "node-exporter")], ["384m", "256m", "64m"])
        for service in services.values():
            self.assertRegex(service["image"], r":v?\d+\.\d+\.\d+$")
            self.assertEqual(service["network_mode"], "host")
            self.assertNotIn("ports", service)
            self.assertLessEqual(float(service["cpus"]), 0.5)
            self.assertIn("mem_limit", service)
            self.assertTrue(service["read_only"])
            self.assertEqual(service["cap_drop"], ["ALL"])
            self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
            self.assertEqual(service["logging"]["options"]["max-size"], "5m")
        self.assertIn("--web.listen-address=127.0.0.1:18704", services["prometheus"]["command"])
        self.assertIn("--web.listen-address=127.0.0.1:18705", services["node-exporter"]["command"])
        self.assertEqual(services["grafana"]["environment"]["GF_SERVER_HTTP_ADDR"], "127.0.0.1")

    def test_grafana_auth_and_subpath(self):
        env = config("compose.yaml")["services"]["grafana"]["environment"]
        self.assertEqual(env["GF_SERVER_ROOT_URL"], "https://cushki.example/grafana/")
        self.assertEqual(env["GF_SERVER_SERVE_FROM_SUB_PATH"], "true")
        self.assertEqual(env["GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH"], "/var/lib/grafana/dashboards/cushki-overview.json")
        self.assertEqual(env["GF_AUTH_ANONYMOUS_ENABLED"], "true")
        self.assertEqual(env["GF_AUTH_PROXY_ENABLED"], "false")
        self.assertEqual(env["GF_USERS_ALLOW_SIGN_UP"], "false")
        self.assertRegex(env["GF_SECURITY_ADMIN_PASSWORD"], r"^\$\{.+:\?.+\}$")
        datasource = config("grafana/provisioning/datasources/prometheus.yml")["datasources"][0]
        self.assertEqual(datasource["uid"], "cushki-prometheus")
        self.assertEqual(datasource["url"], "http://127.0.0.1:18704")
        provider = config("grafana/provisioning/dashboards/cushki.yml")["providers"][0]
        self.assertEqual(provider["folder"], "CUshki")
        self.assertFalse(provider["allowUiUpdates"])

    def test_public_anonymous_access_is_viewer_only(self):
        env = config("compose.yaml")["services"]["grafana"]["environment"]
        self.assertEqual(env.get("GF_AUTH_ANONYMOUS_ENABLED"), "true")
        self.assertEqual(env.get("GF_AUTH_ANONYMOUS_ORG_ROLE"), "Viewer")
        self.assertEqual(env.get("GF_AUTH_ANONYMOUS_ORG_NAME"), "Main Org.")
        self.assertEqual(env["GF_AUTH_PROXY_ENABLED"], "false")
        self.assertEqual(env["GF_USERS_ALLOW_SIGN_UP"], "false")
        self.assertRegex(env["GF_SECURITY_ADMIN_PASSWORD"], r"^\$\{.+:\?.+\}$")

    def test_prometheus_auth_and_retention(self):
        cfg = config("prometheus/prometheus.yml")
        self.assertEqual(cfg["global"]["scrape_interval"], "15s")
        jobs = {job["job_name"]: job for job in cfg["scrape_configs"]}
        backend = jobs["cushki-backend"]
        self.assertEqual(backend["bearer_token_file"], "/etc/cushki/backend-metrics.token")
        self.assertEqual(backend["static_configs"][0]["targets"], ["127.0.0.1:18701"])
        self.assertIn("cushki-node", jobs)
        for job in jobs.values():
            self.assertGreater(job["sample_limit"], 0)
            self.assertGreater(job["label_limit"], 0)
        command = config("compose.yaml")["services"]["prometheus"]["command"]
        self.assertIn("--storage.tsdb.retention.time=7d", command)
        self.assertIn("--storage.tsdb.retention.size=2GB", command)
        self.assertIn("--storage.tsdb.wal-compression", command)
        self.assertNotIn("--web.enable-admin-api", command)
        self.assertNotIn("--web.enable-lifecycle", command)

    def test_host_metrics_are_host_not_container(self):
        node = config("compose.yaml")["services"]["node-exporter"]
        self.assertEqual(node["pid"], "host")
        mounts = {v["target"]: v for v in node["volumes"]}
        for target, source in [("/host/proc", "/proc"), ("/host/sys", "/sys"), ("/host/root", "/")]:
            self.assertEqual(mounts[target]["source"], source)
            self.assertTrue(mounts[target]["read_only"])
        self.assertIn("--collector.disable-defaults", node["command"])
        self.assertIn("--collector.filesystem.mount-points-include=^/$$", node["command"])
        self.assertNotIn("--collector.textfile", node["command"])

    def test_remote_write_has_only_authenticated_exact_route(self):
        routes = (ROOT / "nginx/monitoring.routes.conf").read_text(encoding="utf-8")
        self.assertIn("location = /monitoring/api/v1/write {", routes)
        self.assertIn("auth_basic_user_file /etc/nginx/cushki-metrics.htpasswd;", routes)
        self.assertIn('auth_basic "GPU metrics";', routes)
        self.assertIn("limit_except POST { deny all; }", routes)
        self.assertIn("client_max_body_size 1m;", routes)
        self.assertIn("limit_req zone=cushki_metrics_write", routes)
        self.assertIn("limit_conn cushki_metrics_connections 2;", routes)
        self.assertIn("proxy_pass http://127.0.0.1:18704/api/v1/write;", routes)
        self.assertIn("location ^~ /monitoring/ { return 404; }", routes)
        self.assertNotIn("proxy_pass http://127.0.0.1:18704;", routes)
        self.assertNotIn("proxy_pass http://127.0.0.1:18705", routes)
        self.assertNotIn("auth_basic off", routes)
        self.assertIn("proxy_pass http://127.0.0.1:18703;", routes)
        self.assertNotIn("proxy_pass http://127.0.0.1:18703/;", routes)

    def test_nginx_credentials_are_outside_private_secret_directory(self):
        routes = (ROOT / "nginx/monitoring.routes.conf").read_text(encoding="utf-8")
        auth_path = Path(routes.split("auth_basic_user_file ", 1)[1].split(";", 1)[0])
        self.assertEqual(auth_path.as_posix(), "/etc/nginx/cushki-metrics.htpasswd")
        self.assertNotIn("/etc/cushki/", auth_path.as_posix())

    def test_gpu_example_is_bounded_and_has_no_inline_secrets(self):
        remote = config("remote-gpu/prometheus.yml")
        self.assertEqual(remote["global"]["external_labels"], {"node": "gpu-1"})
        write = remote["remote_write"][0]
        self.assertEqual(write["url"], "https://cushki.example/monitoring/api/v1/write")
        self.assertIn("password_file", write["basic_auth"])
        self.assertNotIn("password", write["basic_auth"])
        self.assertLessEqual(write["queue_config"]["max_shards"], 1)
        self.assertLessEqual(write["queue_config"]["max_samples_per_send"], 1000)
        self.assertTrue(any(rule["action"] == "labelkeep" for rule in write["write_relabel_configs"]))
        self.assertNotIn("insecure_skip_verify", json.dumps(remote))

    def test_dashboard_when_present_does_not_fabricate_missing_metrics(self):
        # JSON поставляет дизайнер отдельно, отсутствие блокирует deployment, но не эту ветку CI.
        dashboard_path = ROOT / "grafana/dashboards/cushki-overview.json"
        if not dashboard_path.exists():
            self.skipTest("Dashboard находится в отдельном scope дизайнера")
        dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
        self.assertTrue(dashboard.get("panels"))
        self.assertNotRegex(json.dumps(dashboard), r"or\s+vector\(0\)")
        self.assertIn("cushki-prometheus", json.dumps(dashboard))

    def test_metric_contract_and_scrape_labels_are_bounded(self):
        contract = (ROOT / "METRICS.md").read_text(encoding="utf-8")
        for metric in (
            "cushki_requests_total", "cushki_request_duration_seconds",
            "cushki_requests_in_flight", "cushki_feedback_total", "cushki_backend_info",
            "cushki_validation_macro_top1_ratio", "cushki_validation_macro_top3_ratio",
            "cushki_validation_examples", "cushki_validation_identities",
            "cushki_validation_timestamp_seconds", "cushki_train_loss",
        ):
            self.assertIn(f"`{metric}`", contract)
        self.assertIn("`channel, operation, outcome`", contract)
        self.assertIn("`channel, type`", contract)
        self.assertIn("`mode, revision`", contract)
        for job in config("prometheus/prometheus.yml")["scrape_configs"]:
            for target in job["static_configs"]:
                self.assertEqual(target["labels"], {"node": "web-1"})


if __name__ == "__main__":
    unittest.main()
