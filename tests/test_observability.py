"""Tests for structured JSON logging, /health endpoint, and /metrics endpoint."""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.database import Database
from app.intent import Intent
from app.logging_config import JsonFormatter, configure_logging
from app.metrics import metrics
from app.server import create_server
from app.tasks import QueueFullError, TaskManager


class JsonLoggingTests(unittest.TestCase):
    def test_json_formatter_outputs_valid_json_and_redacts_url_password(self) -> None:
        formatter = JsonFormatter()
        record = logging.LogRecord(
            name="buildsprint.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=10,
            msg="Fetching https://alice:supersecret123@example.com/path",
            args=(),
            exc_info=None,
        )
        record.method = "GET"
        record.path = "/api/tasks"
        record.status = 200
        record.duration = 0.012
        record.authorization = "Bearer top-secret-token"

        rendered = formatter.format(record)
        parsed = json.loads(rendered)

        self.assertTrue(parsed["ts"].endswith("Z"))
        self.assertEqual(parsed["level"], "INFO")
        self.assertEqual(parsed["logger"], "buildsprint.test")
        self.assertNotIn("supersecret123", parsed["msg"])
        self.assertIn("https://alice:***@example.com/path", parsed["msg"])
        self.assertEqual(parsed["method"], "GET")
        self.assertEqual(parsed["path"], "/api/tasks")
        self.assertEqual(parsed["status"], 200)
        self.assertEqual(parsed["duration"], 0.012)
        self.assertEqual(parsed["authorization"], "***")

    def test_configure_logging_sets_single_stderr_handler(self) -> None:
        prev_level = os.environ.get("LOG_LEVEL")
        os.environ["LOG_LEVEL"] = "WARNING"
        try:
            root = configure_logging()
            self.assertEqual(root.level, logging.WARNING)
            self.assertEqual(len(root.handlers), 1)
            self.assertIsInstance(root.handlers[0].formatter, JsonFormatter)
        finally:
            if prev_level is None:
                os.environ.pop("LOG_LEVEL", None)
            else:
                os.environ["LOG_LEVEL"] = prev_level
            configure_logging()


class HealthAndMetricsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        metrics.reset()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "obs_test.db"
        self.server = create_server("127.0.0.1", 0, db_path=str(self.db_path))
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.temp_dir.cleanup()

    def _get(self, path: str) -> tuple[int, str]:
        req = urllib.request.Request(self.base_url + path, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_health_endpoint_healthy(self) -> None:
        status, body = self._get("/health")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["db"], "ok")
        self.assertIn("version", data)
        self.assertIsInstance(data["workers"], int)
        self.assertIsInstance(data["queue_depth"], int)

    def test_health_endpoint_degraded_when_db_fails(self) -> None:
        with mock.patch.object(self.server.manager.db, "ping", side_effect=RuntimeError("db down")):
            status, body = self._get("/health")
        self.assertEqual(status, 503)
        data = json.loads(body)
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(data["db"], "error")

    def test_metrics_counts_requests_and_rejections(self) -> None:
        # One healthy GET request
        status, _ = self._get("/health")
        self.assertEqual(status, 200)

        # One queue rejection using a bounded TaskManager(queue_capacity=1)
        mgr = TaskManager(db=Database(":memory:"), max_workers=1, queue_capacity=1)
        release = threading.Event()
        entered = threading.Event()

        def hold(task):
            entered.set()
            release.wait(timeout=5.0)
            with mgr._lock:
                task.status = "succeeded"

        mgr._execute = hold
        try:
            intent = Intent(task_type="crawl_and_extract", url="https://example.com", max_pages=1)
            mgr.submit("first", intent)
            self.assertTrue(entered.wait(timeout=2.0))
            mgr.submit("second", intent)
            with self.assertRaises(QueueFullError):
                mgr.submit("third-rejected", intent)
        finally:
            release.set()
            mgr.shutdown(timeout=2.0)

        status_m, metrics_text = self._get("/metrics")
        self.assertEqual(status_m, 200)
        self.assertIn('http_requests_total{method="GET",status_class="2xx"} 1', metrics_text)
        self.assertIn("queue_rejections_total 1", metrics_text)
        self.assertIn("# TYPE tasks_total counter", metrics_text)


if __name__ == "__main__":
    unittest.main()
