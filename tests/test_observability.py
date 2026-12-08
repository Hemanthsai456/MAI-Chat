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


class Phase8ServerPolishTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "p8.db")
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None):
        hdrs = dict(headers or {})
        if body is not None and "Content-Type" not in hdrs:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base}{path}", data=body, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8", errors="replace")

    def test_metrics_access_control_proxy_aware_and_token(self) -> None:
        # 1) METRICS_TOKEN unset: loopback OK, proxied public IP -> 404
        with mock.patch.dict(os.environ, {"METRICS_TOKEN": "", "TRUSTED_PROXY_COUNT": "1"}, clear=False):
            st_ok, hdrs, _ = self._req("/metrics")
            self.assertEqual(st_ok, 200)
            self.assertTrue(hdrs.get("x-request-id") or hdrs.get("X-Request-ID"))

            st_pub, _, _ = self._req("/metrics", headers={"X-Forwarded-For": "203.0.113.5"})
            self.assertEqual(st_pub, 404)

            # /health remains public
            st_h, _, _ = self._req("/health", headers={"X-Forwarded-For": "203.0.113.5"})
            self.assertEqual(st_h, 200)

        # 2) METRICS_TOKEN set: missing -> 401, wrong -> 403, valid -> 200
        with mock.patch.dict(os.environ, {"METRICS_TOKEN": "tok_metrics_123", "TRUSTED_PROXY_COUNT": "1"}, clear=False):
            st_401, _, _ = self._req("/metrics")
            self.assertEqual(st_401, 401)
            st_403, _, _ = self._req("/metrics", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(st_403, 403)
            st_200, _, body = self._req("/metrics", headers={"Authorization": "Bearer tok_metrics_123"})
            self.assertEqual(st_200, 200)
            self.assertIn("http_requests_total", body)

    def test_request_id_log_and_session_ref_hashing(self) -> None:
        from app.logging_config import JsonFormatter, request_id_var, session_ref

        ref = session_ref("raw_session_secret_abc")
        self.assertEqual(len(ref), 12)
        self.assertNotIn("raw_session", ref)

        tok = request_id_var.set("req1234567890ab")
        try:
            rec = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
            parsed = json.loads(JsonFormatter().format(rec))
            self.assertEqual(parsed["request_id"], "req1234567890ab")
        finally:
            request_id_var.reset(tok)

    def test_rate_limit_retry_after_header(self) -> None:
        from app.server import (
            _RATE_LIMIT_LOCK,
            _RATE_LIMITS,
            _check_rate_limit_with_retry,
        )

        with _RATE_LIMIT_LOCK:
            _RATE_LIMITS.clear()
        with mock.patch("app.server.RATE_LIMIT_MAX_REQUESTS", 1):
            st1, _, _ = self._req("/api/tools")
            self.assertEqual(st1, 200)
            st2, hdrs2, _ = self._req("/api/tools")
            self.assertEqual(st2, 429)
            ra = hdrs2.get("Retry-After") or hdrs2.get("retry-after")
            self.assertIsNotNone(ra)
            self.assertGreaterEqual(int(str(ra)), 1)
        allowed, ra_s = _check_rate_limit_with_retry("unit-key-ra", max_requests=1)
        self.assertTrue(allowed)
        self.assertEqual(ra_s, 0)

    def test_early_return_and_bodyless_drain_200x_repro(self) -> None:
        from app.server import _RATE_LIMIT_LOCK, _RATE_LIMITS

        with _RATE_LIMIT_LOCK:
            _RATE_LIMITS.clear()
        with mock.patch("app.server.RATE_LIMIT_MAX_REQUESTS", 500):
            for _ in range(200):
                st, _, _ = self._req(
                    "/api/nonexistent-route",
                    method="POST",
                    body=b'{"small":"payload"}',
                )
                self.assertEqual(st, 404)
            st_del, _, _ = self._req("/api/session", method="DELETE", body=b'{"extra":1}')
            self.assertEqual(st_del, 200)


if __name__ == "__main__":
    unittest.main()
