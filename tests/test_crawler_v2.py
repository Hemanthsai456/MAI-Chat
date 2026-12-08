"""Phase 4 (Stages 1-3) tests: migration v5, cascade deletes, NDJSON transport, and full-text extraction."""
from __future__ import annotations

import gzip
import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.database import Database  # noqa: E402
from app.intent import Intent, TaskPlan  # noqa: E402
from app.runner import CliResult, run_approved_tool  # noqa: E402
from app.tasks import TaskManager  # noqa: E402
from tools import site_crawler  # noqa: E402


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    slow_delay_s: float = 0.0

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.slow_delay_s > 0 and self.path == "/slow":
            time.sleep(self.slow_delay_s)
        entry = self.routes.get(self.path)
        if entry is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"not found")
            return
        status, headers, body = entry
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_fixture_server(routes: dict[str, tuple[int, dict[str, str], bytes]], slow_delay_s: float = 0.0):
    class Handler(_FixtureHandler):
        pass

    Handler.routes = routes
    Handler.slow_delay_s = slow_delay_s
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}"


class MigrationV5AndStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "v5_test.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_migration_v5_on_v4_schema_and_fail_closed_scoping(self) -> None:
        # Build a v4 DB first without crawl_pages
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("CREATE TABLE schema_versions (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, description TEXT NOT NULL)")
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, task_type TEXT NOT NULL, target_url TEXT NOT NULL, status TEXT NOT NULL, tool TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL, completed_at REAL, duration_s REAL, exit_code INTEGER, intent_json TEXT NOT NULL DEFAULT '{}', plan_json TEXT NOT NULL DEFAULT '{}', result_json TEXT, error_json TEXT, progress_json TEXT NOT NULL DEFAULT '[]', stages_json TEXT NOT NULL DEFAULT '[]', thread_id TEXT, session_id TEXT)")
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL, context_json TEXT NOT NULL DEFAULT '{}', session_id TEXT)")
        conn.execute("CREATE TABLE thread_messages (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, task_id TEXT, created_at REAL NOT NULL)")
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at REAL NOT NULL, last_seen_at REAL NOT NULL, expires_at REAL NOT NULL)")
        for v in (1, 2, 3, 4):
            conn.execute("INSERT INTO schema_versions VALUES (?, ?, ?)", (v, time.time(), f"v{v}"))
        conn.commit()
        conn.close()

        db = Database(self.db_path)
        try:
            db.ensure_session("sess-a")
            db.ensure_session("sess-b")
            db.create_thread("thr-a", "T", session_id="sess-a")
            page = {
                "url": "https://example.com/",
                "final_url": "https://example.com/",
                "host": "example.com",
                "origin": "primary",
                "depth": 0,
                "title": "Example",
                "text": "Hello world",
                "fetched_at": time.time(),
            }
            stored, _ = db.save_crawl_page(page, task_id="task-1", thread_id="thr-a", session_id="sess-a")
            self.assertTrue(stored)
            # Duplicate (task_id, final_url) is ignored
            stored2, _ = db.save_crawl_page(page, task_id="task-1", thread_id="thr-a", session_id="sess-a")
            self.assertFalse(stored2)

            self.assertEqual(len(db.list_thread_crawl_pages("thr-a", session_id="sess-a")), 1)
            self.assertEqual(db.list_thread_crawl_pages("thr-a", session_id="sess-b"), [])
            self.assertEqual(db.list_thread_crawl_pages("thr-a", session_id=None), [])
        finally:
            db.close()

    def test_cascade_deletes_and_orphan_cleanup(self) -> None:
        db = Database(self.db_path)
        try:
            db.ensure_session("sess-1")
            db.ensure_session("sess-2")
            db.create_thread("thr-1", "T1", session_id="sess-1")
            db.create_thread("thr-2", "T2", session_id="sess-2")
            page = {"url": "https://example.com/", "final_url": "https://example.com/", "host": "example.com", "origin": "primary", "depth": 0, "text": "body"}
            db.save_crawl_page(page, task_id="t1", thread_id="thr-1", session_id="sess-1")
            db.save_crawl_page(page, task_id="t2", thread_id="thr-2", session_id="sess-2")

            # Thread delete removes crawl_pages
            self.assertTrue(db.delete_thread("thr-1", session_id="sess-1"))
            self.assertEqual(db.list_task_crawl_pages("t1", session_id="sess-1"), [])

            # Session delete removes crawl_pages
            db.delete_session("sess-2")
            self.assertEqual(db.list_task_crawl_pages("t2", session_id="sess-2"), [])

            # Orphan row cleanup (session_id not in sessions table)
            with db._connection() as conn:
                conn.execute(
                    "INSERT INTO crawl_pages (id, task_id, thread_id, session_id, url, final_url, host, origin, depth, text, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uuid.uuid4().hex, "t-orphan", None, "deleted-sess", "https://x.com", "https://x.com", "x.com", "primary", 0, "orphan", time.time()),
                )
            db.cleanup_expired_sessions()
            with db._connection() as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM crawl_pages").fetchone()[0]
                self.assertEqual(cnt, 0)
        finally:
            db.close()

    def test_utf8_byte_storage_cap_evicts_oldest_and_replace_on_second_crawl(self) -> None:
        db = Database(self.db_path)
        try:
            db.ensure_session("sess-cap")
            db.create_thread("thr-cap", "Cap", session_id="sess-cap")
            # 4-byte UTF-8 chars ("😀")
            emoji_text = "😀" * 30_000  # 120,000 UTF-8 bytes
            with mock.patch.dict(os.environ, {"MAI_THREAD_MAX_PAGE_TEXT_BYTES": "150000", "MAI_SESSION_MAX_PAGE_TEXT_BYTES": "150000"}):
                s1, ev1 = db.save_crawl_page(
                    {"url": "https://a.com/1", "final_url": "https://a.com/1", "host": "a.com", "origin": "primary", "depth": 0, "text": emoji_text, "fetched_at": 100.0},
                    task_id="t1", thread_id="thr-cap", session_id="sess-cap",
                )
                self.assertTrue(s1)
                self.assertEqual(ev1, 0)
                s2, ev2 = db.save_crawl_page(
                    {"url": "https://a.com/2", "final_url": "https://a.com/2", "host": "a.com", "origin": "primary", "depth": 0, "text": emoji_text, "fetched_at": 200.0},
                    task_id="t1", thread_id="thr-cap", session_id="sess-cap",
                )
                self.assertTrue(s2)
                self.assertEqual(ev2, 1)
                rows = db.list_thread_crawl_pages("thr-cap", session_id="sess-cap")
                self.assertEqual([r["final_url"] for r in rows], ["https://a.com/2"])

            # Second crawl replaces first crawl's pages
            db.save_crawl_page(
                {"url": "https://b.com/1", "final_url": "https://b.com/1", "host": "b.com", "origin": "primary", "depth": 0, "text": "new", "fetched_at": 300.0},
                task_id="t2", thread_id="thr-cap", session_id="sess-cap",
            )
            db.replace_thread_crawl_pages("thr-cap", "t2", session_id="sess-cap")
            rows2 = db.list_thread_crawl_pages("thr-cap", session_id="sess-cap")
            self.assertEqual([r["final_url"] for r in rows2], ["https://b.com/1"])
        finally:
            db.close()


class FullTextExtractionAndStreamingTests(unittest.TestCase):
    def test_full_text_extraction_boilerplate_headings_charset_dedupe_js_and_robots_meta(self) -> None:
        html_home = (
            "<html lang='en'><head><title>Home</title>"
            "<meta charset='utf-8'>"
            "<meta name='robots' content='noindex'>"
            "</head><body>"
            "<nav>Skip Nav</nav><aside>Skip Aside</aside>"
            "<div hidden>Hidden Text</div><div aria-hidden='true'>Aria Hidden</div>"
            "<h1>Main Heading</h1><p>First paragraph.\x00</p>"
            "<a href='/page2'>Page 2</a>"
            "<a href='/dup'>Dup</a>"
            "<a href='/report.pdf'>Report PDF</a>"
            "<a href='/nofollow-page'>NF</a>"
            "</body></html>"
        ).encode("utf-8")
        gz_home = gzip.compress(html_home)
        html_p2 = (
            "<html><head><meta name='robots' content='nofollow'></head><body>"
            "<h2>Sub Heading</h2><p>Second page content.</p>"
            "<a href='/should-not-follow'>Secret</a>"
            "</body></html>"
        ).encode("utf-8")
        html_js = (
            "<html><body><div id='root'></div>"
            "<script>1</script><script>2</script><script>3</script>"
            "</body></html>"
        ).encode("utf-8")

        routes = {
            "/robots.txt": (200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /\n"),
            "/": (200, {"Content-Type": "text/html; charset=utf-8", "Content-Encoding": "gzip"}, gz_home),
            "/page2": (200, {"Content-Type": "text/html"}, html_p2),
            "/dup": (200, {"Content-Type": "text/html"}, html_p2),  # same content hash as /page2
            "/nofollow-page": (200, {"Content-Type": "text/html"}, html_js),
        }
        srv, base = _start_fixture_server(routes)
        try:
            with mock.patch.dict(os.environ, {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1"}):
                outcome = site_crawler.crawl(base + "/", max_pages=5, max_depth=2, timeout=5.0, delay=0.0)
            urls = [p["final_url"] for p in outcome["pages"]]
            self.assertIn(base + "/", urls)
            self.assertIn(base + "/page2", urls)
            self.assertIn(base + "/nofollow-page", urls)
            self.assertNotIn(base + "/should-not-follow", urls)
            self.assertGreaterEqual(outcome["skipped_counts"]["duplicate"], 1)

            home = next(p for p in outcome["pages"] if p["final_url"] == base + "/")
            self.assertTrue(home["noindex"])
            self.assertEqual(home["lang"], "en")
            self.assertIn("Main Heading", home["text"])
            self.assertIn("First paragraph.", home["text"])
            self.assertNotIn("Skip Nav", home["text"])
            self.assertNotIn("Hidden Text", home["text"])
            self.assertNotIn("Aria Hidden", home["text"])
            self.assertNotIn("\x00", home["text"])
            self.assertEqual(home["document_links"], [{"url": base + "/report.pdf", "type": "pdf"}])
            self.assertEqual(home["headings"][0]["level"], 1)
            self.assertIn("pos", home["headings"][0])

            js_page = next(p for p in outcome["pages"] if p["final_url"] == base + "/nofollow-page")
            self.assertTrue(js_page["js_suspected"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cjk_utf8_byte_cap_and_ndjson_output_budget(self) -> None:
        big_cjk = ("漢" * 10000)  # 30,000 UTF-8 bytes
        html = f"<html><body><p>{big_cjk}</p><a href='/p2'>p2</a></body></html>".encode("utf-8")
        html2 = f"<html><body><p>{'字' * 10000}</p></body></html>".encode("utf-8")
        routes = {
            "/robots.txt": (404, {"Content-Type": "text/plain"}, b""),
            "/": (200, {"Content-Type": "text/html; charset=utf-8"}, html),
            "/p2": (200, {"Content-Type": "text/html; charset=utf-8"}, html2),
        }
        srv, base = _start_fixture_server(routes)
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1",
                    "MAI_CRAWL_MAX_PAGE_TEXT_BYTES": "12000",
                    "MAI_CRAWL_MAX_EMITTED_BYTES": "100000",
                },
            ):
                res = run_approved_tool(
                    "site-crawler",
                    [f"--url={base}/", "--max-pages=2", "--delay=0.0", "--stream-ndjson=true", "--max-output-bytes=100000"],
                    timeout_s=20.0,
                )
            self.assertEqual(res.exit_code, 0)
            lines = [json.loads(ln) for ln in res.stdout.strip().splitlines()]
            self.assertEqual(lines[0]["schema_version"], 1)
            self.assertEqual(lines[0]["type"], "page")
            self.assertTrue(lines[0]["page"]["truncated"])
            self.assertLessEqual(len(lines[0]["page"]["text"].encode("utf-8")), 12000)
            self.assertEqual(lines[-1]["type"], "summary")
        finally:
            srv.shutdown()
            srv.server_close()


class IncrementalIngestionAndDeleteTests(unittest.TestCase):
    def test_partial_on_timeout_and_malformed_lines_and_delete_during_crawl(self) -> None:
        db = Database(":memory:")
        mgr = TaskManager(db=db, max_workers=1, queue_capacity=10)
        try:
            db.ensure_session("sess-live")
            db.create_thread("thr-live", "Live", session_id="sess-live")
            intent = Intent(
                task_type="website_crawl",
                url="https://example.com/",
                max_pages=3,
                plan=TaskPlan("website_crawl", "https://example.com/", "crawl", "json", 3, 2),
            )

            def fake_run(name, args, timeout_s, cancel_event=None, max_output_bytes=None, on_stdout_line=None):
                assert on_stdout_line is not None
                on_stdout_line("not json")
                on_stdout_line(json.dumps({"schema_version": 99, "type": "page", "page": {"url": "https://example.com/"}}))
                on_stdout_line(json.dumps({
                    "schema_version": 1,
                    "type": "page",
                    "page": {
                        "url": "https://example.com/",
                        "final_url": "https://example.com/",
                        "host": "example.com",
                        "origin": "primary",
                        "depth": 0,
                        "title": "Example",
                        "text": "Full text stored",
                        "excerpt": "Full text stored",
                        "headings": [],
                        "word_count": 3,
                    },
                }))
                return CliResult(name, args, -1, "", "timed out", 10.0, 10.0, True, False)

            with mock.patch("app.tasks.validate_public_url"), mock.patch("app.tasks.run_approved_tool", side_effect=fake_run):
                t = mgr.submit("Crawl https://example.com", intent, thread_id="thr-live", session_id="sess-live")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and t.status not in ("succeeded", "failed", "cancelled", "timed_out"):
                    time.sleep(0.05)

            self.assertEqual(t.status, "succeeded")
            self.assertIsNotNone(t.result)
            assert t.result is not None
            self.assertTrue(t.result.get("partial"))
            self.assertEqual(t.result["payload"]["crawl_summary"]["malformed_lines"], 2)
            pages = db.list_thread_crawl_pages("thr-live", session_id="sess-live")
            self.assertEqual(len(pages), 1)
            self.assertEqual(pages[0]["text"], "Full text stored")

            # Delete during live crawl leaves zero crawl_pages rows
            db.ensure_session("sess-del")
            db.create_thread("thr-del", "Del", session_id="sess-del")

            def fake_run_with_delete(name, args, timeout_s, cancel_event=None, max_output_bytes=None, on_stdout_line=None):
                assert on_stdout_line is not None
                on_stdout_line(json.dumps({
                    "schema_version": 1,
                    "type": "page",
                    "page": {"url": "https://example.com/1", "final_url": "https://example.com/1", "host": "example.com", "origin": "primary", "depth": 0, "text": "p1", "excerpt": "p1", "headings": [], "word_count": 1},
                }))
                db.delete_session("sess-del")
                on_stdout_line(json.dumps({
                    "schema_version": 1,
                    "type": "page",
                    "page": {"url": "https://example.com/2", "final_url": "https://example.com/2", "host": "example.com", "origin": "primary", "depth": 0, "text": "p2", "excerpt": "p2", "headings": [], "word_count": 1},
                }))
                return CliResult(name, args, 0, "", "", 1.0, 10.0, False, False)

            with mock.patch("app.tasks.validate_public_url"), mock.patch("app.tasks.run_approved_tool", side_effect=fake_run_with_delete):
                t2 = mgr.submit("Crawl https://example.com", intent, thread_id="thr-del", session_id="sess-del")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and t2.status not in ("succeeded", "failed", "cancelled", "timed_out"):
                    time.sleep(0.05)

            with db._connection() as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM crawl_pages WHERE session_id = 'sess-del'").fetchone()[0]
                self.assertEqual(cnt, 0)
        finally:
            mgr.shutdown()
