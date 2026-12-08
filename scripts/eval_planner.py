#!/usr/bin/env python3
"""Offline/live planner evaluation harness for MAI-Chat (not part of CI).

Evaluates the full rules-first + function-calling LLM planner over
tests/data/planner_cases.json and measures per-category accuracy,
LLM fallback count, token usage, and p50/p95 latency per configured
provider (at least 5 calls each). Never prints or writes API keys.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.llm import get_provider_configs, plan_with_llm, reset_provider_cooldowns  # noqa: E402
from app.metrics import metrics  # noqa: E402
from app.planner import PlannerAction, plan_with_rules  # noqa: E402
from scripts.probe_llm import _load_local_env_if_gitignored  # noqa: E402


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 1)


def _matches_case(act: PlannerAction, case: dict) -> bool:
    if act.action != case["expected_action"]:
        return False
    if "expected_url" in case and act.url != case["expected_url"]:
        return False
    if "expected_max_pages" in case and act.max_pages != case["expected_max_pages"]:
        return False
    if "expected_follow_external" in case and act.follow_external != case["expected_follow_external"]:
        return False
    return True


def main() -> int:
    _load_local_env_if_gitignored()
    os.environ.setdefault("LLM_ENABLED", "1")
    reset_provider_cooldowns()
    metrics.reset()

    cases_path = ROOT / "tests" / "data" / "planner_cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))

    by_cat: dict[str, list[bool]] = defaultdict(list)
    llm_needed = 0
    llm_used = 0
    total_ok = 0

    for case in cases:
        msg = "x " * 600 if case["message"] == "TOO_LONG_MARKER_1200" else case["message"]
        has_crawled = bool(case["has_crawled_pages"])
        host = case.get("current_host")

        rule_act = plan_with_rules(msg, has_crawled_pages=has_crawled, current_host=host)
        act = rule_act
        if not rule_act.confident:
            llm_needed += 1
            llm_act = plan_with_llm(msg, has_crawled_pages=has_crawled, current_host=host)
            if llm_act is not None:
                act = llm_act
                llm_used += 1

        ok = _matches_case(act, case)
        total_ok += int(ok)
        by_cat[case["category"]].append(ok)

    print(f"=== Full Planner Evaluation ({len(cases)} cases) ===")
    print(f"Overall accuracy: {total_ok}/{len(cases)} ({total_ok / len(cases) * 100:.1f}%)")
    print(f"Cases needing LLM (non-confident rules): {llm_needed} (LLM returned valid plan: {llm_used})")
    for cat in sorted(by_cat):
        vals = by_cat[cat]
        c_ok = sum(int(v) for v in vals)
        print(f"  - {cat}: {c_ok}/{len(vals)} ({c_ok / len(vals) * 100:.1f}%)")

    providers = get_provider_configs()
    if not providers:
        print("\nNo live LLM API keys configured; skipping per-provider latency benchmark.")
        return 0

    # Run at least 5 live planner calls per configured provider
    sample_cases = [c for c in cases if c["category"] in ("url_variants", "ambiguous_empty", "followups", "safety_adversarial")][:6]
    if len(sample_cases) < 5:
        sample_cases = cases[:5]

    print("\n=== Per-Provider Live Planner Benchmark (>=5 calls each) ===")
    orig_providers = os.environ.get("LLM_PROVIDERS")
    try:
        for cfg in providers:
            reset_provider_cooldowns()
            metrics.reset()
            os.environ["LLM_PROVIDERS"] = cfg.name
            latencies: list[float] = []
            ok_cnt = 0
            for case in sample_cases:
                t0 = time.monotonic()
                act_p = plan_with_llm(
                    case["message"],
                    has_crawled_pages=bool(case["has_crawled_pages"]),
                    current_host=case.get("current_host"),
                )
                latencies.append((time.monotonic() - t0) * 1000.0)
                if act_p is not None and _matches_case(act_p, case):
                    ok_cnt += 1
            toks = metrics.get("llm_tokens_total", provider=cfg.name)
            print(
                f"  [{cfg.name} / {cfg.model}] calls={len(sample_cases)} matched={ok_cnt}/{len(sample_cases)} "
                f"tokens={toks} p50_ms={_percentile(latencies, 50)} p95_ms={_percentile(latencies, 95)}"
            )
    finally:
        if orig_providers is None:
            os.environ.pop("LLM_PROVIDERS", None)
        else:
            os.environ["LLM_PROVIDERS"] = orig_providers

    return 0


if __name__ == "__main__":
    sys.exit(main())
