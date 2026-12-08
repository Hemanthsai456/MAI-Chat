"""Phase 5A (Push 1) tests: migration v6, chunking, FTS5 retrieval, cascade deletes, and extractive sources."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.database import Database  # noqa: E402
from app.intent import Intent, TaskPlan  # noqa: E402
from app.retrieval import (  # noqa: E402
    build_followup_search_query,
    build_fts_match_query,
    chunk_page_text,
    tokenize_query,
)
from app.tasks import TaskManager  # noqa: E402


class RetrievalAndChunkingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "retrieval.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _assert_fts_integrity(self, db: Database) -> None:
        with db._connection() as conn:
            conn.execute("INSERT INTO crawl_chunks_fts(crawl_chunks_fts) VALUES('integrity-check')")

    def test_chunking_heading_paths_and_unicode_sanitization(self) -> None:
        para1 = "Alpha section details about pricing and enterprise plans. " * 18
        para2 = "Beta section details about security controls and compliance. " * 18
        text = f"{para1.strip()}\n\n{para2.strip()}"
        headings = [
            {"level": 1, "text": "Product", "pos": 0},
            {"level": 2, "text": "Pricing", "pos": 10},
            {"level": 2, "text": "Security", "pos": len(para1) + 2},
        ]
        chunks = chunk_page_text(text, headings)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(ch["text"]), 1200)
        self.assertIn("Product", chunks[0]["heading_path"])

        # Stopword removal, FTS operator stripping, unicode tokens
        terms = tokenize_query('What is the "pricing" AND enterprise OR café-2026 * NEAR?')
        self.assertNotIn("what", terms)
        self.assertNotIn("the", terms)
        self.assertNotIn("and", terms)
        self.assertNotIn("or", terms)
        self.assertNotIn("near", terms)
        self.assertIn("pricing", terms)
        self.assertIn("café", terms)
        match_q = build_fts_match_query(terms)
        self.assertIn('"pricing"', match_q)

        # Short follow-up query expansion
        expanded = build_followup_search_query(
            "what about pricing?",
            [{"role": "user", "content": "Tell me about Acme Enterprise cloud"}],
        )
        self.assertIn("acme", expanded.lower())

    def test_fts5_ranking_diversification_scoping_and_fallback(self) -> None:
        db = Database(self.db_path)
        try:
            self.assertTrue(db.fts5_available)
            db.ensure_session("s1")
            db.ensure_session("s2")
            db.create_thread("t1", "T1", session_id="s1")

            p1_text = "\n\n".join([f"Paragraph {i}: Acme pricing tier costs $99 per month." * 8 for i in range(6)])
            p2_text = "Acme billing and pricing discounts are available for annual plans."
            db.save_crawl_page(
                {"url": "https://acme.test/1", "final_url": "https://acme.test/1", "host": "acme.test", "origin": "primary", "depth": 0, "title": "Pricing 1", "text": p1_text},
                task_id="task-1", thread_id="t1", session_id="s1",
            )
            db.save_crawl_page(
                {"url": "https://acme.test/2", "final_url": "https://acme.test/2", "host": "acme.test", "origin": "primary", "depth": 1, "title": "Pricing 2", "text": p2_text},
                task_id="task-1", thread_id="t1", session_id="s1",
            )
            n_chunks = db.build_chunks_for_task("task-1", "t1", "s1")
            self.assertGreaterEqual(n_chunks, 3)
            self._assert_fts_integrity(db)

            # Special chars must not raise
            res = db.search_thread_chunks("t1", "s1", 'pricing AND "tier" * -foo (bar)?')
            self.assertGreaterEqual(len(res), 2)
            # Diversified across pages (max 2 per page)
            urls = [r["url"] for r in res]
            self.assertIn("https://acme.test/1", urls)
            self.assertIn("https://acme.test/2", urls)

            # Fail-closed session scoping
            self.assertEqual(db.search_thread_chunks("t1", "s2", "pricing"), [])
            self.assertEqual(db.search_thread_chunks("t1", None, "pricing"), [])

            # FTS5-missing fallback
            db.fts5_available = False
            fb = db.search_thread_chunks("t1", "s1", "annual discounts")
            self.assertEqual(len(fb), 1)
            self.assertEqual(fb[0]["url"], "https://acme.test/2")
        finally:
            db.close()

    def test_fts_integrity_across_eviction_replacement_and_deletes(self) -> None:
        db = Database(self.db_path)
        try:
            db.ensure_session("s1")
            db.create_thread("t1", "T1", session_id="s1")

            # Eviction removes chunks + FTS rows cleanly
            with mock.patch.dict(os.environ, {"MAI_THREAD_MAX_PAGE_TEXT_BYTES": "120000", "MAI_SESSION_MAX_PAGE_TEXT_BYTES": "120000"}):
                db.save_crawl_page(
                    {"url": "https://a.test/1", "final_url": "https://a.test/1", "host": "a.test", "origin": "primary", "depth": 0, "text": "Old page " * 10000, "fetched_at": 100.0},
                    task_id="task-a", thread_id="t1", session_id="s1",
                )
                db.build_chunks_for_task("task-a", "t1", "s1")
                db.save_crawl_page(
                    {"url": "https://a.test/2", "final_url": "https://a.test/2", "host": "a.test", "origin": "primary", "depth": 0, "text": "New page " * 10000, "fetched_at": 200.0},
                    task_id="task-a", thread_id="t1", session_id="s1",
                )
            self._assert_fts_integrity(db)
            with db._connection() as conn:
                old_chunks = conn.execute("SELECT COUNT(*) FROM crawl_chunks WHERE url = 'https://a.test/1'").fetchone()[0]
                self.assertEqual(old_chunks, 0)

            # Second crawl replacement removes old task's chunks
            db.save_crawl_page(
                {"url": "https://b.test/1", "final_url": "https://b.test/1", "host": "b.test", "origin": "primary", "depth": 0, "text": "Second crawl content.", "fetched_at": 300.0},
                task_id="task-b", thread_id="t1", session_id="s1",
            )
            db.build_chunks_for_task("task-b", "t1", "s1")
            db.replace_thread_crawl_pages("t1", "task-b", session_id="s1")
            self._assert_fts_integrity(db)
            with db._connection() as conn:
                a_cnt = conn.execute("SELECT COUNT(*) FROM crawl_chunks WHERE task_id = 'task-a'").fetchone()[0]
                self.assertEqual(a_cnt, 0)

            # Thread delete removes chunks + FTS rows
            self.assertTrue(db.delete_thread("t1", session_id="s1"))
            self._assert_fts_integrity(db)
            with db._connection() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM crawl_chunks").fetchone()[0], 0)

            # No indexing of deleted/cancelled work
            db.create_thread("t2", "T2", session_id="s1")
            db.save_crawl_page(
                {"url": "https://c.test/", "final_url": "https://c.test/", "host": "c.test", "origin": "primary", "depth": 0, "text": "Should not be chunked after delete."},
                task_id="task-c", thread_id="t2", session_id="s1",
            )
            db.delete_session("s1")
            self.assertEqual(db.build_chunks_for_task("task-c", "t2", "s1"), 0)
            self._assert_fts_integrity(db)
        finally:
            db.close()

    def test_followup_extractive_sources_not_found_and_old_thread_fallback(self) -> None:
        db = Database(":memory:")
        mgr = TaskManager(db=db, max_workers=1, queue_capacity=10)
        try:
            db.ensure_session("s-fu")
            # 1) Phase 4/5 thread with crawl_pages + crawl_chunks
            db.create_thread("t-new", "New Thread", session_id="s-fu")
            db.save_crawl_page(
                {
                    "url": "https://docs.test/pricing",
                    "final_url": "https://docs.test/pricing",
                    "host": "docs.test",
                    "origin": "primary",
                    "depth": 0,
                    "title": "Docs Pricing",
                    "text": "The Pro plan costs $29 per month and includes unlimited projects.",
                },
                task_id="task-crawl-1", thread_id="t-new", session_id="s-fu",
            )
            db.build_chunks_for_task("task-crawl-1", "t-new", "s-fu")
            db.update_thread_context("t-new", {
                "target_url": "https://docs.test/pricing",
                "host": "docs.test",
                "crawled_at": time.time(),
                "crawl_doc": {
                    "status": "success",
                    "host": "docs.test",
                    "pages": [{"url": "https://docs.test/pricing", "title": "Docs Pricing", "headings": [], "word_count": 11, "excerpt": "The Pro plan costs $29 per month."}],
                    "errors": [],
                },
            })

            fu1 = mgr.submit(
                "How much does the Pro plan cost?",
                Intent(task_type="thread_followup", url="https://docs.test/pricing", max_pages=1, notes=("How much does the Pro plan cost?",)),
                thread_id="t-new",
                session_id="s-fu",
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and fu1.status not in ("succeeded", "failed", "cancelled"):
                time.sleep(0.05)
            self.assertEqual(fu1.status, "succeeded")
            assert fu1.result is not None
            self.assertEqual(fu1.result.get("answer_mode"), "extractive")
            self.assertIn("[1]", fu1.result["answer"])
            self.assertEqual(len(fu1.result.get("sources") or []), 1)
            self.assertEqual(fu1.result["sources"][0]["url"], "https://docs.test/pricing")
            self.assertTrue(fu1.result["payload"]["referenced_pages"])
            self.assertTrue(fu1.result["payload"]["evidence"])

            # Unmatched query -> not_found
            fu2 = mgr.submit(
                "What is the quantum flux capacitor price?",
                Intent(task_type="thread_followup", url="https://docs.test/pricing", max_pages=1, notes=("What is the quantum flux capacitor price?",)),
                thread_id="t-new",
                session_id="s-fu",
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and fu2.status not in ("succeeded", "failed", "cancelled"):
                time.sleep(0.05)
            assert fu2.result is not None
            self.assertEqual(fu2.result.get("answer_mode"), "not_found")
            self.assertEqual(fu2.result.get("sources"), [])

            # 2) Pre-Phase 4/5 thread with NO crawl_pages -> falls back to crawl_doc excerpts
            db.create_thread("t-old", "Old Thread", session_id="s-fu")
            db.update_thread_context("t-old", {
                "target_url": "https://legacy.test/",
                "host": "legacy.test",
                "crawled_at": time.time(),
                "crawl_doc": {
                    "status": "success",
                    "host": "legacy.test",
                    "pages": [{"url": "https://legacy.test/", "title": "Legacy", "meta_description": "Legacy site", "headings": [], "word_count": 5, "excerpt": "Legacy widget costs $10."}],
                    "errors": [],
                },
            })
            fu_old = mgr.submit(
                "What does Legacy widget cost?",
                Intent(task_type="thread_followup", url="https://legacy.test/", max_pages=1, notes=("What does Legacy widget cost?",), plan=TaskPlan("thread_followup", "https://legacy.test/", "followup", "json", 1, 0)),
                thread_id="t-old",
                session_id="s-fu",
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and fu_old.status not in ("succeeded", "failed", "cancelled"):
                time.sleep(0.05)
            self.assertEqual(fu_old.status, "succeeded")
            assert fu_old.result is not None
            self.assertIn("Legacy widget", fu_old.result["answer"])
        finally:
            mgr.shutdown()

    def test_sqlite_style_boilerplate_overview_and_specific_extractive_citations(self) -> None:
        from app.intelligence import generate_intelligence

        menu = "Small. Fast. Reliable. Choose any three. Home Menu About Documentation Download"
        pages = [
            (
                "https://sqlite.org/about.html",
                "About SQLite",
                f"{menu}\n\nWhat is SQLite?\nSQLite is an in-process library that implements a self-contained, serverless, zero-configuration, transactional SQL database engine.\n\nSee https://sqlite.org/download.html for files.",
            ),
            (
                "https://sqlite.org/download.html",
                "SQLite Download Page",
                f"{menu}\n\nhttps://sqlite.org/2026/sqlite-amalgamation.zip https://sqlite.org/2026/sqlite-tools.zip",
            ),
            (
                "https://sqlite.org/faq.html",
                "SQLite Frequently Asked Questions",
                f"{menu}\n\nHow do I use transactions?\nTransactions in SQLite are fully ACID compliant across all processes.",
            ),
            (
                "https://sqlite.org/docs.html",
                "SQLite Documentation",
                f"{menu}\n\nSQLite supports standard SQL syntax and full-text search extensions.",
            ),
        ]
        db = Database(self.db_path)
        try:
            db.ensure_session("s-sq")
            db.create_thread("t-sq", "SQLite", session_id="s-sq")
            for idx, (u, title, txt) in enumerate(pages):
                db.save_crawl_page(
                    {
                        "url": u,
                        "final_url": u,
                        "host": "sqlite.org",
                        "origin": "primary",
                        "depth": 0 if idx == 0 else 1,
                        "title": title,
                        "text": txt,
                        "fetched_at": 100.0 + idx,
                    },
                    task_id="task-sq",
                    thread_id="t-sq",
                    session_id="s-sq",
                )
            db.build_chunks_for_task("task-sq", "t-sq", "s-sq")

            # Stored page text keeps the menu unchanged; chunk index stripped it
            stored_pages = db.list_thread_crawl_pages("t-sq", session_id="s-sq")
            self.assertIn(menu, stored_pages[0]["text"])
            with db._connection() as conn:
                chunk_texts = [r[0] for r in conn.execute("SELECT text FROM crawl_chunks WHERE task_id = 'task-sq'").fetchall()]
            self.assertTrue(all(menu not in ct for ct in chunk_texts))

            doc = {
                "host": "sqlite.org",
                "pages": [
                    {
                        "url": "https://sqlite.org/about.html",
                        "title": "About SQLite",
                        "meta_description": "Self-contained SQL database engine.",
                        "headings": [{"level": 1, "text": "About SQLite"}],
                        "excerpt": "SQLite is an in-process library that implements a self-contained, serverless, zero-configuration, transactional SQL database engine.",
                    },
                    {"url": "https://sqlite.org/faq.html", "title": "SQLite Frequently Asked Questions"},
                ],
            }

            with mock.patch.dict(os.environ, {"LLM_ENABLED": "0"}):
                # 1. Vague question -> overview mode on primary page
                chunks_vague = db.search_thread_chunks("t-sq", "s-sq", "What does sqlite say about?")
                res_vague = generate_intelligence("What does sqlite say about?", doc, is_followup=True, chunks=chunks_vague)
                self.assertEqual(res_vague["answer_mode"], "extractive")
                self.assertIn("[1]", res_vague["direct_answer"])
                self.assertNotIn("https://", res_vague["direct_answer"])
                self.assertEqual([s["id"] for s in res_vague["sources"]], [1])

                # 2. Specific question -> whole sentences, supported confidence, sequential 1..n citations
                chunks_spec = db.search_thread_chunks("t-sq", "s-sq", "is SQLite serverless?")
                res_spec = generate_intelligence("is SQLite serverless?", doc, is_followup=True, chunks=chunks_spec)
                self.assertEqual(res_spec["answer_mode"], "extractive")
                self.assertIn("serverless", res_spec["direct_answer"].lower())
                self.assertNotIn("https://", res_spec["direct_answer"])
                self.assertEqual([s["id"] for s in res_spec["sources"]], list(range(1, len(res_spec["sources"]) + 1)))
                self.assertEqual(res_spec["evidence"][0]["confidence"], "supported")

                # 3. Unmatched question -> not_found with closest page titles
                chunks_none = db.search_thread_chunks("t-sq", "s-sq", "quantum blockchain price")
                res_none = generate_intelligence("quantum blockchain price", doc, is_followup=True, chunks=chunks_none)
                self.assertEqual(res_none["answer_mode"], "not_found")
                self.assertIn("About SQLite", res_none["direct_answer"])
        finally:
            db.close()
