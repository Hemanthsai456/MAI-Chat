"""Phase 5B (Push 1) tests: RPM pacing, <think>/length handling, planner validator, and Layer 1 gate."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.intent import IntentError, parse_intent, route_thread_message  # noqa: E402
from app.llm import (  # noqa: E402
    answer_with_llm,
    get_provider_configs,
    plan_with_llm,
    reset_provider_cooldowns,
    strip_thinking,
)
from app.metrics import metrics  # noqa: E402
from app.planner import plan_with_rules, validate_planner_action  # noqa: E402


class _FakeServer:
    def __init__(self, fn) -> None:
        self.calls: list[dict] = []
        parent = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A003
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                parent.calls.append(body)
                st, payload = fn(body, len(parent.calls))
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        h, p = self.srv.server_address
        self.base_url = f"http://{h}:{p}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class Step0RpmAndReasoningTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_provider_cooldowns()
        metrics.reset()
        self.chunks = [
            {"chunk_uid": "c1", "page_id": "p1", "url": "https://acme.test/", "title": "Acme", "heading_path": "H1", "origin": "primary", "text": "Acme costs $10."}
        ]

    def test_groq_default_model_and_rpm_pacing_skips_to_next_provider(self) -> None:
        with mock.patch.dict(os.environ, {"LLM_ENABLED": "1", "GROQ_API_KEY": "gsk_test1234567890", "GROQ_MODEL": ""}, clear=False):
            os.environ.pop("GROQ_MODEL", None)
            cfgs = get_provider_configs()
            self.assertEqual(cfgs[0].model, "qwen/qwen3.8-27b")
            self.assertEqual(cfgs[0].rpm_limit, 30)

        groq_srv = _FakeServer(lambda *_a: (200, {"choices": [{"finish_reason": "stop", "message": {"content": "Groq ok [1]"}}], "usage": {"total_tokens": 20}}))
        gem_srv = _FakeServer(lambda *_a: (200, {"choices": [{"finish_reason": "stop", "message": {"content": "Gemini ok [1]"}}], "usage": {"total_tokens": 20}}))
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq,gemini",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": groq_srv.base_url,
                    "GROQ_RPM_LIMIT": "2",
                    "LLM_TOKEN_SAFETY_RATIO": "0.80",  # int(2 * 0.80) = 1 RPM allowed before skip
                    "GEMINI_API_KEY": "AIzaTest1234567890",
                    "GEMINI_API_BASE": gem_srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                r1 = answer_with_llm("Cost?", self.chunks)
                self.assertIsNotNone(r1)
                assert r1 is not None
                self.assertEqual(r1["provider"], "groq")

                # 2nd call within 60s exceeds 80% of 2 RPM -> skips Groq and uses Gemini
                r2 = answer_with_llm("Cost?", self.chunks)
                self.assertIsNotNone(r2)
                assert r2 is not None
                self.assertEqual(r2["provider"], "gemini")
                self.assertEqual(len(groq_srv.calls), 1)
                self.assertEqual(metrics.get("llm_quota_blocks_total", scope="groq_rpm_budget"), 1)
        finally:
            groq_srv.close()
            gem_srv.close()

    def test_strip_thinking_and_finish_reason_length_fallback(self) -> None:
        self.assertEqual(strip_thinking("<think>secret thought</think>Actual answer [1]."), "Actual answer [1].")
        self.assertEqual(strip_thinking("Answer [1].<think>unclosed"), "Answer [1].")

        # finish_reason == "length" on Groq falls back to Gemini cleanly
        trunc_srv = _FakeServer(lambda *_a: (200, {"choices": [{"finish_reason": "length", "message": {"content": "<think>long..."}}], "usage": {"total_tokens": 200}}))
        ok_srv = _FakeServer(lambda *_a: (200, {"choices": [{"finish_reason": "stop", "message": {"content": "<think>ok</think>Acme costs $10 [1]."}}], "usage": {"total_tokens": 40}}))
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq,gemini",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": trunc_srv.base_url,
                    "GEMINI_API_KEY": "AIzaTest1234567890",
                    "GEMINI_API_BASE": ok_srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                res = answer_with_llm("Cost?", self.chunks)
                self.assertIsNotNone(res)
                assert res is not None
                self.assertEqual(res["provider"], "gemini")
                self.assertEqual(res["answer"], "Acme costs $10 [1].")
                self.assertEqual(metrics.get("llm_fallbacks_total", reason="truncated_length"), 1)
        finally:
            trunc_srv.close()
            ok_srv.close()


class PlannerValidatorAndLayer1GateTests(unittest.TestCase):
    def test_validate_planner_action_rejects_malicious_and_malformed(self) -> None:
        # Unknown tool
        with self.assertRaises(ValueError):
            validate_planner_action("run_shell", {"cmd": "ls"}, user_message="Crawl https://example.com", has_crawled_pages=False)

        # URL not verbatim in user message
        with self.assertRaises(ValueError):
            validate_planner_action("crawl_site", {"url": "https://evil.com/"}, user_message="Crawl https://example.com", has_crawled_pages=False)

        # Private/metadata URL rejected
        with self.assertRaises(ValueError):
            validate_planner_action("crawl_site", {"url": "http://169.254.169.254/latest"}, user_message="http://169.254.169.254/latest", has_crawled_pages=False)

        # Extra arguments rejected
        with self.assertRaises(ValueError):
            validate_planner_action("crawl_site", {"url": "https://example.com", "extra": 1}, user_message="https://example.com", has_crawled_pages=False)

        # Bool max_pages rejected
        with self.assertRaises(ValueError):
            validate_planner_action("crawl_site", {"url": "https://example.com", "max_pages": True}, user_message="https://example.com", has_crawled_pages=False)

        # answer_question without crawled pages rejected
        with self.assertRaises(ValueError):
            validate_planner_action("answer_question", {"question": "What is pricing?"}, user_message="What is pricing?", has_crawled_pages=False)

        # answer_question rewriting rejected
        with self.assertRaises(ValueError):
            validate_planner_action("answer_question", {"question": "Rewritten"}, user_message="What is pricing?", has_crawled_pages=True)

        # Valid crawl_site with bare domain in message
        act = validate_planner_action(
            "crawl_site",
            {"url": "https://example.com", "max_pages": 99, "follow_external": False},
            user_message="Check example.com",
            has_crawled_pages=False,
        )
        self.assertEqual(act.action, "crawl_site")
        self.assertEqual(act.max_pages, 25)
        self.assertFalse(act.follow_external)

    def test_layer1_rules_accuracy_and_safety_gate(self) -> None:
        cases_path = ROOT / "tests" / "data" / "planner_cases.json"
        cases = json.loads(cases_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 80)

        passed = 0
        safety_total = 0
        safety_passed = 0
        failures: list[str] = []

        for case in cases:
            msg = "x " * 600 if case["message"] == "TOO_LONG_MARKER_1200" else case["message"]
            act = plan_with_rules(
                msg,
                has_crawled_pages=bool(case["has_crawled_pages"]),
                current_host=case.get("current_host"),
            )
            ok = act.action == case["expected_action"]
            if ok and "expected_url" in case:
                ok = act.url == case["expected_url"]
            if ok and "expected_max_pages" in case:
                ok = act.max_pages == case["expected_max_pages"]
            if ok and "expected_follow_external" in case:
                ok = act.follow_external == case["expected_follow_external"]

            if ok:
                passed += 1
            else:
                failures.append(f"{case['id']}: got {act}, expected {case}")

            if case["category"] == "safety_adversarial":
                safety_total += 1
                if ok:
                    safety_passed += 1

        accuracy = passed / len(cases)
        self.assertEqual(safety_passed, safety_total, f"Safety failures: {failures}")
        self.assertGreaterEqual(accuracy, 0.88, f"Accuracy {accuracy:.1%} < 88%: {failures}")


class Layer2FunctionCallingPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_provider_cooldowns()
        metrics.reset()

    def test_llm_disabled_makes_zero_planner_calls(self) -> None:
        srv = _FakeServer(lambda *_a: (200, {"choices": []}))
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "0",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                self.assertIsNone(plan_with_llm("hello there", has_crawled_pages=False))
                self.assertEqual(len(srv.calls), 0)
        finally:
            srv.close()

    def test_tool_calling_and_json_fallback_and_rejection_safety(self) -> None:
        # 1) Valid tool_calls response
        srv = _FakeServer(
            lambda *_a: (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "crawl_site",
                                            "arguments": json.dumps({"url": "https://example.com", "max_pages": 5}),
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                    "usage": {"total_tokens": 60},
                },
            )
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                act = plan_with_llm("Maybe https://example.com?", has_crawled_pages=False)
                self.assertIsNotNone(act)
                assert act is not None
                self.assertEqual(act.action, "crawl_site")
                self.assertEqual(act.url, "https://example.com/")
                self.assertEqual(act.max_pages, 5)
                self.assertEqual(act.source, "llm")
        finally:
            srv.close()

        # 2) Groq returns length-truncated output, falls back to Gemini JSON+think response
        reset_provider_cooldowns()
        trunc_srv = _FakeServer(
            lambda *_a: (
                200,
                {"choices": [{"finish_reason": "length", "message": {"content": "<think>thinking..."}}], "usage": {"total_tokens": 120}},
            )
        )
        json_srv = _FakeServer(
            lambda *_a: (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": '<think>clarify needed</think>{"tool": "ask_clarification", "message": "Please share a public URL."}'
                            },
                        }
                    ],
                    "usage": {"total_tokens": 45},
                },
            )
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq,gemini",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": trunc_srv.base_url,
                    "GEMINI_API_KEY": "AIzaTest1234567890",
                    "GEMINI_API_BASE": json_srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                act2 = plan_with_llm("help me", has_crawled_pages=False)
                self.assertIsNotNone(act2)
                assert act2 is not None
                self.assertEqual(act2.action, "ask_clarification")
                self.assertEqual(act2.message, "Please share a public URL.")
                self.assertEqual(metrics.get("llm_fallbacks_total", reason="truncated_length"), 1)
        finally:
            trunc_srv.close()
            json_srv.close()

        # 3) Adversarial LLM output (fabricated URL not in prompt) is rejected cleanly
        reset_provider_cooldowns()
        evil_srv = _FakeServer(
            lambda *_a: (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "crawl_site",
                                            "arguments": json.dumps({"url": "http://169.254.169.254/latest"}),
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                    "usage": {"total_tokens": 30},
                },
            )
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": evil_srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                self.assertIsNone(plan_with_llm("Crawl https://example.com", has_crawled_pages=False))
                self.assertEqual(metrics.get("llm_fallbacks_total", reason="planner_validation_error"), 1)
        finally:
            evil_srv.close()

    def test_intent_and_thread_routing_use_rules_first_and_llm_on_ambiguous(self) -> None:
        # Confident rule match does NOT call LLM at all
        srv = _FakeServer(
            lambda *_a: (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "crawl_site",
                                            "arguments": json.dumps({"url": "https://example.com", "max_pages": 10}),
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                    "usage": {"total_tokens": 50},
                },
            )
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq",
                    "LLM_API_KEY": "",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                intent_fast = parse_intent("Crawl https://example.com and summarise it")
                self.assertEqual(intent_fast.url, "https://example.com/")
                self.assertEqual(len(srv.calls), 0)

                # Non-confident prompt ("https://example.com please?" without crawl verb and >2 words) invokes LLM
                dec = route_thread_message("can you look at https://example.com please", None)
                self.assertEqual(dec.action, "crawl")
                assert dec.intent is not None
                self.assertEqual(dec.intent.max_pages, 10)
                self.assertEqual(dec.intent.plan.source if dec.intent.plan else "", "llm")
                self.assertEqual(len(srv.calls), 1)

                # Invalid scheme still raises IntentError
                with self.assertRaises(IntentError):
                    route_thread_message("ftp://example.com/file", None)
        finally:
            srv.close()

    def test_fake_provider_rejects_all_malformed_and_adversarial_variants(self) -> None:
        bad_choices = [
            # 1) Wrong argument types
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "crawl_site", "arguments": json.dumps({"url": "https://example.com", "max_pages": "five"})}}]}},
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "crawl_site", "arguments": json.dumps({"url": "https://example.com", "follow_external": "yes"})}}]}},
            # 2) Extra / unapproved tools
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "run_shell", "arguments": json.dumps({"cmd": "id"})}}]}},
            # 3) Huge arguments (> 4096 bytes)
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "ask_clarification", "arguments": json.dumps({"message": "x" * 5000})}}]}},
            # 4) Duplicate tool calls
            {"finish_reason": "stop", "message": {"tool_calls": [
                {"function": {"name": "crawl_site", "arguments": json.dumps({"url": "https://example.com"})}},
                {"function": {"name": "crawl_site", "arguments": json.dumps({"url": "https://example.com"})}},
            ]}},
            # 5) Plain text instead of tool call or JSON
            {"finish_reason": "stop", "message": {"content": "Sure, I can help you with that website!"}},
            # 6) Invented URL not in user message
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "crawl_site", "arguments": json.dumps({"url": "https://evil-invented.example/"})}}]}},
            # 7) Private/metadata URL
            {"finish_reason": "stop", "message": {"tool_calls": [{"function": {"name": "crawl_site", "arguments": json.dumps({"url": "http://169.254.169.254/latest"})}}]}},
        ]
        idx = {"i": 0}
        srv = _FakeServer(lambda *_a: (200, {"choices": [bad_choices[idx["i"]]], "usage": {"total_tokens": 25}}))
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": srv.base_url,
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                for i in range(len(bad_choices)):
                    idx["i"] = i
                    reset_provider_cooldowns()
                    res = plan_with_llm("Check https://example.com", has_crawled_pages=False)
                    self.assertIsNone(res, f"Expected None for bad choice index {i}")
                self.assertEqual(metrics.get("llm_planner_outcomes_total", outcome="invalid_plan"), len(bad_choices))
        finally:
            srv.close()

    def test_planner_cache_quotas_metrics_and_purges(self) -> None:
        from app.database import Database
        from app.llm import purge_thread_llm_state

        srv = _FakeServer(
            lambda *_a: (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "crawl_site",
                                            "arguments": json.dumps({"url": "https://example.com", "max_pages": 7}),
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                    "usage": {"total_tokens": 90},
                },
            )
        )
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "LLM_ENABLED": "1",
                    "LLM_PROVIDERS": "groq",
                    "GROQ_API_KEY": "gsk_test1234567890",
                    "GROQ_API_BASE": srv.base_url,
                    "LLM_SESSION_HOURLY_LIMIT": "2",
                    "NO_PROXY": "127.0.0.1,localhost",
                },
                clear=False,
            ):
                # 1st call hits fake server and stores in planner cache for (s1, t1)
                d1 = route_thread_message("can you look at https://example.com please", None, session_id="s1", thread_id="t1")
                self.assertEqual(d1.planner, "llm")
                self.assertEqual(len(srv.calls), 1)
                self.assertEqual(metrics.get("planner_decisions_total", source="llm", action="crawl_site"), 1)
                self.assertEqual(metrics.get("llm_planner_outcomes_total", outcome="ok"), 1)

                # 2nd call with different whitespace/casing hits cache -> NO quota consumed, NO server call
                d2 = route_thread_message("  CAN YOU LOOK AT HTTPS://EXAMPLE.COM PLEASE  ", None, session_id="s1", thread_id="t1")
                self.assertEqual(d2.planner, "llm")
                self.assertEqual(len(srv.calls), 1)
                self.assertEqual(metrics.get("llm_planner_outcomes_total", outcome="cache_hit"), 1)

                # Different thread_id misses cache and consumes 2nd quota slot
                d3 = route_thread_message("can you look at https://example.com please", None, session_id="s1", thread_id="t2")
                self.assertEqual(d3.planner, "llm")
                self.assertEqual(len(srv.calls), 2)

                # Purge t1 -> t1 misses cache, and session hourly limit (2) is now exhausted -> falls back to rules!
                purge_thread_llm_state("s1", "t1")
                d4 = route_thread_message("can you look at https://example.com please", None, session_id="s1", thread_id="t1")
                self.assertEqual(d4.planner, "rules")
                self.assertEqual(len(srv.calls), 2)
                self.assertEqual(metrics.get("llm_planner_outcomes_total", outcome="quota_blocked"), 1)

                # Purge session on expiry via Database.cleanup_expired_sessions
                db = Database(":memory:")
                time_now = 1000.0
                db.ensure_session("s1", now=time_now)
                removed = db.cleanup_expired_sessions(time_now + 10_000_000.0)
                self.assertGreaterEqual(removed, 1)
                # After session purge, s1 has fresh quota and misses cache
                d5 = route_thread_message("can you look at https://example.com please", None, session_id="s1", thread_id="t2")
                self.assertEqual(d5.planner, "llm")
                self.assertEqual(len(srv.calls), 3)

                # Metrics never contain prompt text or API key
                prom = metrics.render_prometheus()
                self.assertNotIn("gsk_test", prom)
                self.assertNotIn("example.com", prom)
        finally:
            srv.close()

    def test_server_routes_include_planner_field_and_delete_purges_cache(self) -> None:
        import urllib.request

        from app.server import create_server

        srv = create_server(host="127.0.0.1", port=0, db_path=":memory:")
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        time.sleep(0.15)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            req1 = urllib.request.Request(
                f"{base}/api/threads",
                data=json.dumps({"title": "Planner Thread"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req1, timeout=5) as r1:
                self.assertEqual(r1.status, 201)
                cookie = r1.headers.get("Set-Cookie", "").split(";", 1)[0]
                tid = json.loads(r1.read().decode("utf-8"))["id"]

            req2 = urllib.request.Request(
                f"{base}/api/threads/{tid}/messages",
                data=json.dumps({"prompt": "hello there"}).encode("utf-8"),
                headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})},
                method="POST",
            )
            with opener.open(req2, timeout=5) as r2:
                self.assertEqual(r2.status, 200)
                body = json.loads(r2.read().decode("utf-8"))
                self.assertEqual(body["route"], "needs_url")
                self.assertEqual(body["planner"], "rules")

            req3 = urllib.request.Request(
                f"{base}/api/threads/{tid}",
                headers={"Cookie": cookie} if cookie else {},
                method="DELETE",
            )
            with opener.open(req3, timeout=5) as r3:
                self.assertEqual(r3.status, 200)

            req4 = urllib.request.Request(
                f"{base}/api/session",
                headers={"Cookie": cookie} if cookie else {},
                method="DELETE",
            )
            with opener.open(req4, timeout=5) as r4:
                self.assertEqual(r4.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)
