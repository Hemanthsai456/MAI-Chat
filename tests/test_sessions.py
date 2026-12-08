"""Tests for Phase 2: anonymous signed sessions, isolation, limits, proxy IP, and CSRF."""
from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import server, sessions  # noqa: E402
from app.database import Database, TaskRecord  # noqa: E402
from app.intent import Intent  # noqa: E402
from app.tasks import Task  # noqa: E402


class CookieClient:
    """Cookie-aware HTTP test client simulating one browser session."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.jar),
        )

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict | str]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = dict(headers or {})
        if payload is not None and "Content-Type" not in req_headers:
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=req_headers)
        try:
            with self.opener.open(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                try:
                    return resp.status, hdrs, json.loads(raw)
                except json.JSONDecodeError:
                    return resp.status, hdrs, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            try:
                return exc.code, hdrs, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, hdrs, raw

    def get_cookie_value(self, name: str = sessions.SESSION_COOKIE_NAME) -> str | None:
        for c in self.jar:
            if c.name == name:
                return c.value
        return None


class SessionTokenUnitTests(unittest.TestCase):
    def test_sign_and_verify_roundtrip(self) -> None:
        secret = b"unit-test-secret-bytes"
        sid = sessions.generate_session_id()
        token = sessions.sign_session_id(sid, secret)
        self.assertEqual(sessions.verify_session_token(token, secret), sid)

    def test_tampered_or_malformed_tokens_rejected(self) -> None:
        secret = b"unit-test-secret-bytes"
        sid = sessions.generate_session_id()
        token = sessions.sign_session_id(sid, secret)
        bad_sig = token[:-1] + ("0" if token[-1] != "0" else "1")
        self.assertIsNone(sessions.verify_session_token(bad_sig, secret))
        self.assertIsNone(sessions.verify_session_token("not-a-token", secret))
        self.assertIsNone(sessions.verify_session_token(None, secret))
        self.assertIsNone(sessions.verify_session_token(token, b"wrong-secret"))

    def test_missing_session_secret_warns_and_generates_ephemeral(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SESSION_SECRET", None)
            with self.assertLogs("buildsprint.sessions", level="WARNING") as cm:
                key = sessions.resolve_session_secret()
            self.assertEqual(len(key), 32)
            self.assertTrue(any("ephemeral secret" in m for m in cm.output))


class ProxyAndCsrfUnitTests(unittest.TestCase):
    def _fake_request(
        self,
        method: str = "GET",
        path: str = "/api/tasks",
        headers: dict[str, str] | None = None,
        client_host: str = "10.0.0.5",
        scheme: str = "http",
    ):
        class _Client:
            host = client_host

        class _URL:
            def __init__(self, p: str, s: str) -> None:
                self.path = p
                self.scheme = s

        class _Req:
            def __init__(self) -> None:
                self.method = method
                self.url = _URL(path, scheme)
                self.headers = {k.lower(): v for k, v in (headers or {}).items()}
                self.client = _Client()

        return _Req()

    def test_trusted_proxy_count_1_and_2_and_malformed(self) -> None:
        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            req = self._fake_request(headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"})
            self.assertEqual(server._resolve_client_ip(req), "5.6.7.8")

            bad_req = self._fake_request(headers={"X-Forwarded-For": "1.2.3.4, not-an-ip"}, client_host="10.0.0.9")
            self.assertEqual(server._resolve_client_ip(bad_req), "10.0.0.9")

        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "2"}):
            req2 = self._fake_request(headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9, 5.6.7.8"})
            self.assertEqual(server._resolve_client_ip(req2), "9.9.9.9")

            short_req = self._fake_request(headers={"X-Forwarded-For": "5.6.7.8"}, client_host="10.0.0.9")
            self.assertEqual(server._resolve_client_ip(short_req), "10.0.0.9")

        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "0"}):
            req0 = self._fake_request(headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}, client_host="10.0.0.9")
            self.assertEqual(server._resolve_client_ip(req0), "10.0.0.9")

    def test_origin_check_uses_host_not_x_forwarded_host(self) -> None:
        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}, clear=False):
            os.environ.pop("ALLOWED_ORIGINS", None)
            req_spoof = self._fake_request(
                method="POST",
                path="/api/threads",
                headers={
                    "Host": "real.example.com",
                    "X-Forwarded-Host": "evil.example.com",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://evil.example.com",
                },
            )
            self.assertFalse(server._check_csrf_origin(req_spoof))

            req_ok = self._fake_request(
                method="POST",
                path="/api/threads",
                headers={
                    "Host": "real.example.com",
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://real.example.com",
                },
            )
            self.assertTrue(server._check_csrf_origin(req_ok))


class MigrationAndCascadeTests(unittest.TestCase):
    def test_migration_v4_on_existing_v3_db_marks_legacy_rows_null_and_cleanup_purges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE schema_versions (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, description TEXT NOT NULL DEFAULT '')")
            conn.execute(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, prompt TEXT NOT NULL, task_type TEXT NOT NULL,
                    target_url TEXT NOT NULL, status TEXT NOT NULL, tool TEXT NOT NULL,
                    created_at REAL NOT NULL, started_at REAL, completed_at REAL,
                    duration_s REAL, exit_code INTEGER, intent_json TEXT NOT NULL DEFAULT '{}',
                    plan_json TEXT NOT NULL DEFAULT '{}', result_json TEXT, error_json TEXT,
                    progress_json TEXT NOT NULL DEFAULT '[]', stages_json TEXT NOT NULL DEFAULT '[]',
                    thread_id TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, context_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE thread_messages (
                    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, content TEXT NOT NULL, task_id TEXT, created_at REAL NOT NULL
                )
                """
            )
            now = time.time()
            conn.execute("INSERT INTO schema_versions VALUES (1, ?, 'v1'), (2, ?, 'v2'), (3, ?, 'v3')", (now, now, now))
            conn.execute("INSERT INTO threads (id, title, created_at, updated_at) VALUES ('t_legacy', 'Old', ?, ?)", (now, now))
            conn.execute("INSERT INTO thread_messages (id, thread_id, role, content, created_at) VALUES ('m_legacy', 't_legacy', 'user', 'hi', ?)", (now,))
            conn.execute(
                "INSERT INTO tasks (id, prompt, task_type, target_url, status, tool, created_at) VALUES ('k_legacy', 'p', 'website_crawl', 'https://example.com', 'succeeded', 'site-crawler', ?)",
                (now,),
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            # Legacy rows have session_id = NULL and are invisible to any session
            self.assertEqual(db.list_threads(session_id="a" * 32), [])
            self.assertEqual(db.list_tasks(session_id="a" * 32), [])
            self.assertIsNone(db.get_thread("t_legacy", session_id="a" * 32))
            self.assertIsNone(db.get_task("k_legacy", session_id="a" * 32))

            # Cleanup purges legacy NULL rows and orphan messages
            db.cleanup_expired_sessions()
            with db._connection() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 0)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_messages").fetchone()[0], 0)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            db.close()

    def test_no_orphan_messages_on_delete_and_cleanup(self) -> None:
        db = Database(":memory:")
        now = time.time()
        sid_a = "a" * 32
        sid_b = "b" * 32
        db.ensure_session(sid_a, now=now, ttl_s=100)
        db.ensure_session(sid_b, now=now, ttl_s=100)

        db.create_thread("t1", "T1", now=now, session_id=sid_a)
        db.add_thread_message("m1", "t1", "user", "hello", now=now)
        db.create_thread("t2", "T2", now=now, session_id=sid_a)
        db.add_thread_message("m2", "t2", "user", "world", now=now)
        db.create_thread("t3", "T3", now=now, session_id=sid_b)
        db.add_thread_message("m3", "t3", "user", "keep", now=now)

        self.assertTrue(db.delete_thread("t1", session_id=sid_a))
        with db._connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_messages WHERE thread_id = 't1'").fetchone()[0], 0)

        db.delete_session(sid_a)
        with db._connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_messages WHERE thread_id = 't2'").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_messages WHERE thread_id = 't3'").fetchone()[0], 1)

        removed = db.cleanup_expired_sessions(now=now + 200)
        self.assertEqual(removed, 1)
        with db._connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_messages").fetchone()[0], 0)
        db.close()


class SessionIsolationApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "sessions_test.db"
        cls._env = mock.patch.dict(
            os.environ,
            {
                "SESSION_SECRET": "test-only-fixed-session-secret-0123456789",
                "SESSION_TTL_DAYS": "7",
            },
        )
        cls._env.start()
        cls.server = server.create_server("127.0.0.1", 0, db_path=str(cls.db_path))
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls._thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls._env.stop()
        cls.temp_dir.cleanup()

    def setUp(self) -> None:
        with server._RATE_LIMIT_LOCK:
            server._RATE_LIMITS.clear()
            server._STATUS_RATE_LIMITS.clear()
            server._RATE_LIMIT_CALLS = 0
        with server._SESSION_CREATE_LOCK:
            server._SESSION_CREATE_LIMITS.clear()

    def test_stateless_cookie_issuance_rules(self) -> None:
        c = CookieClient(self.base_url)
        # Non-API routes never set mai_session
        for p in ("/", "/static/app.js", "/health", "/metrics", "/docs", "/openapi.json"):
            st, hdrs, _ = c.request("GET", p)
            self.assertEqual(st, 200)
            self.assertNotIn("set-cookie", hdrs, f"{p} should not set cookie")

        # First /api/* GET sets mai_session cookie WITHOUT inserting a DB row
        st, hdrs, _ = c.request("GET", "/api/tools")
        self.assertEqual(st, 200)
        self.assertIn("set-cookie", hdrs)
        sc = hdrs["set-cookie"]
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Lax", sc)
        self.assertIn("Path=/", sc)
        self.assertIn("Max-Age=604800", sc)

        sid = c.get_cookie_value().split(".")[0]
        self.assertFalse(self.server.manager.db.session_exists(sid))

        # Second /api/* GET reuses cookie without re-issuing Set-Cookie
        st2, hdrs2, _ = c.request("GET", "/api/threads")
        self.assertEqual(st2, 200)
        self.assertNotIn("set-cookie", hdrs2)

    def test_cross_session_isolation_returns_identical_404(self) -> None:
        alice = CookieClient(self.base_url)
        bob = CookieClient(self.base_url)

        st_t, _, t_data = alice.request("POST", "/api/threads", {"title": "Alice Secret"})
        self.assertEqual(st_t, 201)
        thread_id = t_data["id"]

        st_k, _, k_data = alice.request("POST", "/api/tasks", {"prompt": "Crawl https://example.com and summarize"})
        self.assertEqual(st_k, 202)
        task_id = k_data["id"]

        # Bob's lists are empty
        _, _, bob_threads = bob.request("GET", "/api/threads")
        self.assertEqual(bob_threads["threads"], [])
        _, _, bob_tasks = bob.request("GET", "/api/tasks")
        self.assertEqual(bob_tasks["tasks"], [])

        unknown_id = "0" * 32
        _, _, unk_task_body = bob.request("GET", f"/api/tasks/{unknown_id}")
        _, _, unk_thread_body = bob.request("GET", f"/api/threads/{unknown_id}")

        # Bob gets 404 with identical body on all of Alice's task & thread endpoints
        for method, path, payload in [
            ("GET", f"/api/tasks/{task_id}", None),
            ("GET", f"/api/tasks/{task_id}/details", None),
            ("GET", f"/api/tasks/{task_id}/export?format=json", None),
            ("POST", f"/api/tasks/{task_id}/cancel", None),
        ]:
            st, _, body = bob.request(method, path, payload)
            self.assertEqual(st, 404, f"{method} {path}")
            self.assertEqual(body, unk_task_body)

        for method, path, payload in [
            ("GET", f"/api/threads/{thread_id}", None),
            ("POST", f"/api/threads/{thread_id}/messages", {"prompt": "hijack"}),
            ("DELETE", f"/api/threads/{thread_id}", None),
        ]:
            st, _, body = bob.request(method, path, payload)
            self.assertEqual(st, 404, f"{method} {path}")
            self.assertEqual(body, unk_thread_body)

    def test_tampered_cookie_gets_fresh_session(self) -> None:
        alice = CookieClient(self.base_url)
        st, _, t_data = alice.request("POST", "/api/threads", {"title": "Mine"})
        self.assertEqual(st, 201)
        tid = t_data["id"]

        orig_cookie = alice.get_cookie_value()
        tampered = orig_cookie[:-1] + ("a" if orig_cookie[-1] != "a" else "b")
        st_bad, hdrs_bad, body_bad = alice.request(
            "GET",
            f"/api/threads/{tid}",
            headers={"Cookie": f"{sessions.SESSION_COOKIE_NAME}={tampered}"},
        )
        self.assertEqual(st_bad, 404)
        self.assertEqual(body_bad, {"error": "thread not found"})
        self.assertIn("set-cookie", hdrs_bad)
        self.assertNotIn(orig_cookie, hdrs_bad["set-cookie"])

    def test_per_session_limits_threads_active_crawl_and_hourly_crawl(self) -> None:
        user = CookieClient(self.base_url)
        with mock.patch.dict(
            os.environ,
            {
                "MAX_THREADS_PER_SESSION": "2",
                "MAX_ACTIVE_CRAWLS_PER_SESSION": "1",
                "MAX_CRAWLS_PER_SESSION_PER_HOUR": "2",
            },
        ):
            self.assertEqual(user.request("POST", "/api/threads", {"title": "1"})[0], 201)
            self.assertEqual(user.request("POST", "/api/threads", {"title": "2"})[0], 201)
            st3, _, b3 = user.request("POST", "/api/threads", {"title": "3"})
            self.assertEqual(st3, 429)
            self.assertIn("Thread limit reached", b3["error"])

            # Active crawl cap: seed a running crawl in memory for this session (no worker race)
            sid = user.get_cookie_value().split(".")[0]
            active_task = Task(
                id="a" * 32,
                prompt="Crawl https://example.com",
                intent=Intent(task_type="website_crawl", url="https://example.com", max_pages=1),
                status="running",
                session_id=sid,
            )
            with self.server.manager._lock:
                self.server.manager._tasks[active_task.id] = active_task
            try:
                st_active, _, b_active = user.request("POST", "/api/tasks", {"prompt": "Crawl https://example.org"})
                self.assertEqual(st_active, 429)
                self.assertIn("active crawl in progress", b_active["error"])
            finally:
                with self.server.manager._lock:
                    self.server.manager._tasks.pop(active_task.id, None)

            # Hourly crawl cap: seed 2 completed crawls in DB for this session; 3rd hits hourly cap (2/hour)
            now = time.time()
            for idx in range(2):
                self.server.manager.db.save_task(
                    TaskRecord(
                        id=f"{idx}" * 32,
                        prompt="Crawl https://example.org",
                        task_type="website_crawl",
                        target_url="https://example.org/",
                        status="succeeded",
                        tool="site-crawler",
                        created_at=now,
                        session_id=sid,
                    )
                )
            st_hr, _, b_hr = user.request("POST", "/api/tasks", {"prompt": "Crawl https://example.net"})
            self.assertEqual(st_hr, 429)
            self.assertIn("Hourly crawl limit", b_hr["error"])

    def test_rate_limit_buckets_isolated_per_session_behind_same_ip(self) -> None:
        alice = CookieClient(self.base_url)
        bob = CookieClient(self.base_url)
        # Prime both sessions
        self.assertEqual(alice.request("GET", "/api/tools")[0], 200)
        self.assertEqual(bob.request("GET", "/api/tools")[0], 200)

        for _ in range(60):
            self.assertEqual(alice.request("GET", "/api/tools")[0], 200)
        self.assertEqual(alice.request("GET", "/api/tools")[0], 429)
        # Bob behind the same IP still has his own session bucket
        self.assertEqual(bob.request("GET", "/api/tools")[0], 200)

    def test_proxy_headers_secure_cookie_and_csrf_origin(self) -> None:
        c = CookieClient(self.base_url)
        with mock.patch.dict(os.environ, {"TRUSTED_PROXY_COUNT": "1"}):
            st, hdrs, _ = c.request(
                "GET",
                "/api/tools",
                headers={
                    "X-Forwarded-For": "1.2.3.4, 5.6.7.8",
                    "X-Forwarded-Proto": "https",
                },
            )
            self.assertEqual(st, 200)
            self.assertIn("Secure", hdrs["set-cookie"])

            # Origin mismatch -> 403
            st_403, _, b_403 = c.request(
                "POST",
                "/api/threads",
                {"title": "CSRF"},
                headers={"Origin": "https://attacker.example", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st_403, 403)
            self.assertEqual(b_403["error"], "Origin not allowed")

    def test_csrf_403_with_8kb_body(self) -> None:
        c = CookieClient(self.base_url)
        self.assertEqual(c.request("GET", "/api/tools")[0], 200)
        st, _, body = c.request(
            "POST",
            "/api/threads",
            {"title": "A" * 8000},
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["error"], "Origin not allowed")

    def test_rate_limit_429_post_with_body(self) -> None:
        c = CookieClient(self.base_url)
        # Prime session cookie first so the 60 requests below fill the session bucket
        self.assertEqual(c.request("GET", "/api/tools")[0], 200)
        for _ in range(60):
            self.assertEqual(c.request("GET", "/api/tools")[0], 200)
        st, _, body = c.request("POST", "/api/threads", {"title": "Rate Limited"})
        self.assertEqual(st, 429)
        self.assertIn("Rate limit exceeded", body["error"])

    def test_csrf_403_declared_body_never_sent_does_not_hang(self) -> None:
        host, port = self.server.server_address
        req = (
            f"POST /api/threads HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Origin: https://attacker.example\r\n"
            f"Content-Length: 100\r\n"
            f"Content-Type: application/json\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        start = time.monotonic()
        with socket.create_connection((host, port), timeout=5.0) as sock:
            sock.sendall(req)
            chunks: list[bytes] = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        elapsed = time.monotonic() - start
        raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
        self.assertLess(elapsed, 2.0)
        self.assertIn("403 Forbidden", raw_resp)
        self.assertIn("Origin not allowed", raw_resp)

    def test_delete_session_clears_data_cookie_and_kills_subprocess(self) -> None:
        alice = CookieClient(self.base_url)
        bob = CookieClient(self.base_url)
        self.assertEqual(bob.request("POST", "/api/threads", {"title": "Bob Thread"})[0], 201)

        # Spawn a real sleeping subprocess attached to an in-memory running task for Alice
        self.assertEqual(alice.request("POST", "/api/threads", {"title": "Alice Thread"})[0], 201)
        sid_a = alice.get_cookie_value().split(".")[0]
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            task = Task(
                id=uuid.uuid4().hex,
                prompt="Crawl https://example.com",
                intent=Intent(task_type="website_crawl", url="https://example.com", max_pages=1),
                status="running",
                session_id=sid_a,
            )
            with self.server.manager._lock:
                self.server.manager._tasks[task.id] = task

            # Monitor cancel_event in a background thread to terminate proc immediately (mirrors runner.py)
            def _watch_cancel() -> None:
                if task.cancel_event.wait(timeout=5.0):
                    proc.terminate()

            watcher = threading.Thread(target=_watch_cancel, daemon=True)
            watcher.start()

            st_del, hdrs_del, body_del = alice.request("DELETE", "/api/session")
            self.assertEqual(st_del, 200)
            self.assertTrue(body_del["deleted"])
            self.assertIn("Max-Age=0", hdrs_del["set-cookie"])

            proc.wait(timeout=5.0)
            self.assertIsNotNone(proc.returncode)
            self.assertFalse(self.server.manager.db.session_exists(sid_a))

            # Bob is unaffected
            _, _, bob_list = bob.request("GET", "/api/threads")
            self.assertEqual(bob_list["count"], 1)
        finally:
            with self.server.manager._lock:
                self.server.manager._tasks.pop(task.id, None)
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_fail_closed_when_session_id_missing(self) -> None:
        # Exercise every /api/* route with _require_session_id failing closed when session_id is missing
        with mock.patch("app.server.verify_session_token", return_value=None):
            with mock.patch("app.server.generate_session_id", return_value=""):
                c = CookieClient(self.base_url)
                for method, path, payload in [
                    ("GET", "/api/health", None),
                    ("GET", "/api/tools", None),
                    ("GET", "/api/tasks", None),
                    ("GET", "/api/threads", None),
                    ("GET", f"/api/threads/{'0'*32}", None),
                    ("GET", f"/api/tasks/{'0'*32}", None),
                    ("GET", f"/api/tasks/{'0'*32}/details", None),
                    ("GET", f"/api/tasks/{'0'*32}/export", None),
                    ("POST", "/api/tasks", {"prompt": "Crawl https://example.com"}),
                    ("POST", "/api/threads", {}),
                    ("POST", f"/api/threads/{'0'*32}/messages", {"prompt": "hi"}),
                    ("POST", f"/api/tasks/{'0'*32}/cancel", None),
                    ("DELETE", f"/api/threads/{'0'*32}", None),
                    ("DELETE", "/api/session", None),
                ]:
                    st, _, body = c.request(method, path, payload)
                    self.assertEqual(st, 500, f"Expected fail-closed 500 on {method} {path}, got {st}: {body}")
                    self.assertEqual(body, {"error": "Internal server error"})


if __name__ == "__main__":
    unittest.main()
