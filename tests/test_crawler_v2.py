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


class RobotsSitemapsAndScopeTests(unittest.TestCase):
    def test_robots_rfc9309_longest_match_wildcards_and_crawl_delay(self) -> None:
        rules = site_crawler.RobotsRules(max_crawl_delay_s=5.0)
        rules.parse([
            "User-agent: *",
            "Disallow: /private",
            "Crawl-delay: 2",
            "User-agent: MAI-Chat-Crawler",
            "Disallow: /admin/",
            "Allow: /admin/public$",
            "Disallow: /*.json$",
            "Crawl-delay: 10",
            "Sitemap: https://example.com/sitemap.xml",
        ])
        self.assertEqual(rules.crawl_delay, 5.0)  # capped at max_crawl_delay_s
        self.assertEqual(rules.sitemaps, ["https://example.com/sitemap.xml"])
        self.assertTrue(rules.can_fetch(site_crawler.USER_AGENT, "https://example.com/private"))  # specific group wins
        self.assertFalse(rules.can_fetch(site_crawler.USER_AGENT, "https://example.com/admin/secret"))
        self.assertTrue(rules.can_fetch(site_crawler.USER_AGENT, "https://example.com/admin/public"))
        self.assertFalse(rules.can_fetch(site_crawler.USER_AGENT, "https://example.com/admin/public/more"))
        self.assertFalse(rules.can_fetch(site_crawler.USER_AGENT, "https://example.com/data.json"))

    def test_sitemap_xml_security_billion_laughs_xxe_and_gzip_bomb(self) -> None:
        billion_laughs = b"""<?xml version="1.0"?>
        <!DOCTYPE lolz [
          <!ENTITY lol "lol">
          <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
        ]>
        <urlset><url><loc>https://example.com/&lol2;</loc></url></urlset>"""
        with self.assertRaises(site_crawler.SecurityError):
            site_crawler.parse_sitemap_xml(billion_laughs, 100)

        xxe = b"""<?xml version="1.0"?>
        <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
        <urlset><url><loc>https://example.com/&xxe;</loc></url></urlset>"""
        with self.assertRaises(site_crawler.SecurityError):
            site_crawler.parse_sitemap_xml(xxe, 100)

        # Gzip bomb (> max_decomp)
        bomb = gzip.compress(b"<urlset>" + (b" " * 200_000) + b"</urlset>")
        with self.assertRaises(ValueError):
            site_crawler._decompress_sitemap_if_gzip(bomb, "https://example.com/sm.xml.gz", "", "", max_decomp=10_000)

    def test_sitemap_index_and_gzip_discovery(self) -> None:
        child_xml = gzip.compress(b"<urlset><url><loc>/from-sitemap</loc></url></urlset>")
        routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        srv, base = _start_fixture_server(routes)
        try:
            routes["/robots.txt"] = (200, {"Content-Type": "text/plain"}, f"User-agent: *\nAllow: /\nSitemap: {base}/index.xml\n".encode())
            routes["/index.xml"] = (200, {"Content-Type": "application/xml"}, f"<sitemapindex><sitemap><loc>{base}/child.xml.gz</loc></sitemap></sitemapindex>".encode())
            routes["/child.xml.gz"] = (200, {"Content-Type": "application/gzip"}, child_xml)
            routes["/"] = (200, {"Content-Type": "text/html"}, b"<html><body><h1>Home</h1></body></html>")
            routes["/from-sitemap"] = (200, {"Content-Type": "text/html"}, b"<html><body><h1>From Sitemap</h1></body></html>")

            with mock.patch.dict(os.environ, {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1", "MAI_CRAWL_MIN_HOST_DELAY_S": "0.0"}):
                outcome = site_crawler.crawl(base + "/", max_pages=5, max_depth=2, timeout=5.0, delay=0.0)
            urls = [p["final_url"] for p in outcome["pages"]]
            self.assertIn(base + "/from-sitemap", urls)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_site_identity_intent_limits_and_skip_lists(self) -> None:
        from app.intent import parse_intent

        self.assertTrue(site_crawler.is_same_site("example.com", 443, "www.example.com", 443))
        self.assertFalse(site_crawler.is_same_site("example.com", 443, "docs.example.com", 443))
        self.assertFalse(site_crawler.is_same_site("127.0.0.1", 8001, "127.0.0.1", 8002))

        i_default = parse_intent("Crawl https://example.com")
        self.assertEqual(i_default.max_pages, 25)
        self.assertIsNotNone(i_default.plan)
        assert i_default.plan is not None
        self.assertTrue(i_default.plan.follow_external)
        self.assertFalse(i_default.plan.explicit_max_pages)

        i_two = parse_intent("Crawl https://example.com up to 2 pages")
        self.assertEqual(i_two.max_pages, 2)
        assert i_two.plan is not None
        self.assertTrue(i_two.plan.explicit_max_pages)

        i_five = parse_intent("Crawl https://example.com up to 5 pages only this site")
        self.assertEqual(i_five.max_pages, 5)
        assert i_five.plan is not None
        self.assertFalse(i_five.plan.follow_external)

        # Skip lists and tracking param normalization
        norm, reason = site_crawler.normalize_url_for_crawl("https://example.com/", "https://example.com/page?utm_source=x&b=2&a=1&fbclid=9#frag")
        self.assertIsNone(reason)
        self.assertEqual(norm, "https://example.com/page?a=1&b=2")
        self.assertEqual(site_crawler.normalize_url_for_crawl("https://example.com/", "https://facebook.com/foo"), (None, "scope"))
        self.assertEqual(site_crawler.normalize_url_for_crawl("https://example.com/", "https://example.com/login"), (None, "scope"))
        self.assertEqual(site_crawler.normalize_url_for_crawl("https://example.com/", "mailto:x@y.com"), (None, "scope"))

    def test_multi_host_external_crawling_caps_and_off_switch(self) -> None:
        ext1_routes = {
            "/robots.txt": (404, {"Content-Type": "text/plain"}, b""),
            "/": (200, {"Content-Type": "text/html"}, b"<html><body><h1>Ext1</h1><a href='/e1a'>e1a</a><a href='/e1b'>e1b</a><a href='/e1c'>e1c</a></body></html>"),
            "/e1a": (200, {"Content-Type": "text/html"}, b"<html><body><p>e1a</p></body></html>"),
            "/e1b": (200, {"Content-Type": "text/html"}, b"<html><body><p>e1b</p></body></html>"),
            "/e1c": (200, {"Content-Type": "text/html"}, b"<html><body><p>e1c</p></body></html>"),
        }
        ext2_routes = {
            "/robots.txt": (404, {"Content-Type": "text/plain"}, b""),
            "/": (200, {"Content-Type": "text/html"}, b"<html><body><h1>Ext2</h1></body></html>"),
        }
        ext3_routes = {
            "/robots.txt": (404, {"Content-Type": "text/plain"}, b""),
            "/": (200, {"Content-Type": "text/html"}, b"<html><body><h1>Ext3</h1></body></html>"),
        }
        srv1, base1 = _start_fixture_server(ext1_routes)
        srv2, base2 = _start_fixture_server(ext2_routes)
        srv3, base3 = _start_fixture_server(ext3_routes)
        # Ext1 links to Ext2 (should NOT be followed from an external page!)
        ext1_routes["/"] = (
            200,
            {"Content-Type": "text/html"},
            f"<html><body><h1>Ext1</h1><a href='/e1a'>e1a</a><a href='/e1b'>e1b</a><a href='/e1c'>e1c</a><a href='{base2}/from-ext'>ext2</a></body></html>".encode(),
        )
        primary_routes = {
            "/robots.txt": (404, {"Content-Type": "text/plain"}, b""),
            "/": (
                200,
                {"Content-Type": "text/html"},
                f"<html><body><h1>Primary</h1><a href='/p2'>p2</a><a href='{base1}/'>ext1</a><a href='{base2}/'>ext2</a><a href='{base3}/'>ext3</a></body></html>".encode(),
            ),
            "/p2": (200, {"Content-Type": "text/html"}, b"<html><body><p>Primary 2</p></body></html>"),
        }
        srv_p, base_p = _start_fixture_server(primary_routes)
        try:
            with mock.patch.dict(os.environ, {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1", "MAI_CRAWL_MIN_HOST_DELAY_S": "0.0"}):
                outcome = site_crawler.crawl(base_p + "/", max_pages=25, max_depth=2, timeout=5.0, delay=0.0)
            origins = [(p["final_url"], p["origin"]) for p in outcome["pages"]]
            primary_urls = [u for u, o in origins if o == "primary"]
            ext_urls = [u for u, o in origins if o == "external"]
            self.assertEqual(len(primary_urls), 2)
            # ext1 has 4 pages on same host, capped at 3; ext2 has 1; ext3 has 1 -> 5 external pages
            self.assertEqual(len([u for u in ext_urls if u.startswith(base1)]), 3)
            self.assertIn(base2 + "/", ext_urls)
            self.assertIn(base3 + "/", ext_urls)
            self.assertNotIn(base2 + "/from-ext", ext_urls)

            # Server-side off switch: MAI_CRAWL_MAX_EXTERNAL_HOSTS=0
            with mock.patch.dict(
                os.environ,
                {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1", "MAI_CRAWL_MIN_HOST_DELAY_S": "0.0", "MAI_CRAWL_MAX_EXTERNAL_HOSTS": "0"},
            ):
                outcome_off = site_crawler.crawl(base_p + "/", max_pages=25, max_depth=2, timeout=5.0, delay=0.0)
            self.assertTrue(all(p["origin"] == "primary" for p in outcome_off["pages"]))
            self.assertGreaterEqual(outcome_off["skipped_counts"]["scope"], 3)
        finally:
            srv_p.shutdown()
            srv_p.server_close()
            srv1.shutdown()
            srv1.server_close()
            srv2.shutdown()
            srv2.server_close()
            srv3.shutdown()
            srv3.server_close()

    def test_env_allowlist_for_child_and_invalid_env_fallback(self) -> None:
        script_path = Path(tempfile.gettempdir()) / f"env_probe_{uuid.uuid4().hex}.py"
        script_path.write_text("import json, os, sys; print(json.dumps(dict(os.environ)))", encoding="utf-8")
        from app.registry import _REGISTRY, ApprovedTool, ArgumentSpec

        _REGISTRY["site-crawler-probe"] = ApprovedTool(
            "site-crawler-probe",
            script_path,
            "probe",
            10.0,
            argument_specs={"--url": ArgumentSpec(flag="--url", required=True)},
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "MAI_CRAWL_MAX_PRIMARY_PAGES": "12",
                    "MAI_CRAWL_SECRET": "must-not-leak",
                    "MAI_OTHER_SECRET": "must-not-leak",
                    "SESSION_SECRET": "must-not-leak",
                },
            ):
                # Only site-crawler gets ALLOWED_CRAWL_ENV_VARS; test with site-crawler validation via mock
                with mock.patch("app.runner.get_tool", return_value=_REGISTRY["site-crawler-probe"]):
                    res = run_approved_tool("site-crawler", ["--url=https://example.com"], timeout_s=5.0)
                child_env = json.loads(res.stdout)
                self.assertEqual(child_env.get("MAI_CRAWL_MAX_PRIMARY_PAGES"), "12")
                self.assertNotIn("MAI_CRAWL_SECRET", child_env)
                self.assertNotIn("MAI_OTHER_SECRET", child_env)
                self.assertNotIn("SESSION_SECRET", child_env)
        finally:
            _REGISTRY.pop("site-crawler-probe", None)
            script_path.unlink(missing_ok=True)

        # Invalid env var falls back to default and logs warning
        with mock.patch.dict(os.environ, {"MAI_CRAWL_MAX_TOTAL_PAGES": "not-a-number"}):
            site_crawler._WARNED_ENV.discard("MAI_CRAWL_MAX_TOTAL_PAGES")
            val = site_crawler._env_int("MAI_CRAWL_MAX_TOTAL_PAGES", 25, 1, 100)
            self.assertEqual(val, 25)

    def test_ssrf_external_links_and_mixed_dns_rebinding_rejected(self) -> None:
        # Without BUILDSPRINT_ALLOW_PRIVATE_TARGETS, external links to loopback, metadata, private IP,
        # and mixed public+private DNS answers must be rejected and counted in skipped_counts["scope"].
        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "public.example":
                return [(2, 1, 6, "", ("93.184.216.34", port))]
            if host == "rebind.example":
                return [(2, 1, 6, "", ("93.184.216.34", port)), (2, 1, 6, "", ("10.0.0.5", port))]
            raise OSError("nxdomain")

        html = (
            "<html><body><h1>Primary</h1>"
            "<a href='http://127.0.0.1/'>loopback</a>"
            "<a href='http://localhost/'>localhost</a>"
            "<a href='http://169.254.169.254/latest/meta-data/'>meta</a>"
            "<a href='http://10.0.0.1/'>priv</a>"
            "<a href='http://rebind.example/'>rebind</a>"
            "</body></html>"
        ).encode("utf-8")

        def fake_fetch(url, host, timeout, same_host_only=True, max_bytes=1500000, allowed_port=None):
            if url.endswith("/robots.txt"):
                return {"final_url": url, "status_code": 200, "content_type": "text/plain", "charset": "utf-8", "x_robots_tag": "", "body": b"User-agent: *\nAllow: /\n", "raw_bytes": 24, "truncated": False}
            if host == "public.example":
                return {"final_url": url, "status_code": 200, "content_type": "text/html", "charset": "utf-8", "x_robots_tag": "", "body": html, "raw_bytes": len(html), "truncated": False}
            raise AssertionError(f"Should never fetch disallowed/SSRF host: {url}")

        with mock.patch.dict(os.environ, {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "0", "MAI_CRAWL_MIN_HOST_DELAY_S": "0.0", "MAI_CRAWL_SITEMAP_MAX_FETCHES": "0"}):
            with mock.patch("tools.site_crawler.socket.getaddrinfo", side_effect=fake_getaddrinfo):
                with mock.patch("tools.site_crawler.fetch", side_effect=fake_fetch):
                    outcome = site_crawler.crawl("https://public.example/", max_pages=10, max_depth=2, timeout=5.0, delay=0.0)
        self.assertEqual(outcome["pages_fetched"], 1)
        self.assertGreaterEqual(outcome["skipped_counts"]["scope"], 5)

