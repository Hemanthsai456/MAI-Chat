"""Thread-safe in-process Prometheus-format counter registry for MAI-Chat."""
from __future__ import annotations

import threading


class MetricsRegistry:
    """Thread-safe counter registry without external dependencies."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = {}
        self._meta: dict[str, tuple[str, str]] = {
            "http_requests_total": ("counter", "Total HTTP requests by method and status class."),
            "tasks_total": ("counter", "Total tasks finished by outcome."),
            "queue_rejections_total": ("counter", "Total task submissions rejected due to bounded queue capacity."),
            "thread_busy_rejections_total": ("counter", "Total requests rejected because the target thread was busy."),
            "llm_calls_total": ("counter", "Total LLM provider calls by provider and outcome."),
            "llm_fallbacks_total": ("counter", "Total LLM fallbacks to offline extractive answers by reason."),
            "llm_cache_hits_total": ("counter", "Total answer cache hits."),
            "llm_quota_blocks_total": ("counter", "Total LLM calls blocked by session or global quota by scope."),
            "llm_tokens_total": ("counter", "Total LLM tokens consumed by provider."),
            "planner_decisions_total": ("counter", "Total planner decisions by source and action."),
            "llm_planner_outcomes_total": ("counter", "Total LLM planner call outcomes."),
        }

    def inc(self, name: str, amount: int = 1, **labels: str) -> None:
        label_key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        key = (name, label_key)
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + amount

    def get(self, name: str, **labels: str) -> int:
        label_key = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            return self._counters.get((name, label_key), 0)

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()

    def render_prometheus(self) -> str:
        """Render all registered metrics in Prometheus plain-text exposition format."""
        with self._lock:
            snapshot = dict(self._counters)

        lines: list[str] = []
        for metric_name, (metric_type, help_text) in self._meta.items():
            lines.append(f"# HELP {metric_name} {help_text}")
            lines.append(f"# TYPE {metric_name} {metric_type}")
            matching = [
                (labels, val)
                for (name, labels), val in snapshot.items()
                if name == metric_name
            ]
            if not matching:
                if metric_name in ("queue_rejections_total", "thread_busy_rejections_total"):
                    lines.append(f"{metric_name} 0")
                continue
            for labels, val in sorted(matching):
                if labels:
                    label_str = ",".join(f'{k}="{v}"' for k, v in labels)
                    lines.append(f"{metric_name}{{{label_str}}} {val}")
                else:
                    lines.append(f"{metric_name} {val}")
        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
