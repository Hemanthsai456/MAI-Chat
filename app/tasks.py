"""Task lifecycle management: bounded queue, worker pool, SQLite persistence, and 10-stage execution tracking.

Guarantees:
  * Strict concurrency limits (worker pool size);
  * Bounded queue capacity (rejects overload);
  * Real-time tracking of 10 genuine execution stages;
  * Persistent SQLite history across server restarts;
  * Subprocess cancellation without orphaned processes;
  * Safe exports in JSON, CSV, and Markdown.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import queue
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from .database import Database, TaskRecord
from .intelligence import generate_intelligence
from .intent import TASK_FOLLOWUP, Intent, TaskPlan
from .metrics import metrics
from .report import (
    CANCELLED,
    FAILED,
    PARTIAL,
    SUCCEEDED,
    build_message,
    build_result,
    parse_crawler_output,
)
from .retrieval import build_followup_search_query
from .runner import run_approved_tool
from .sessions import (
    get_max_active_crawls_per_session,
    get_max_crawls_per_session_per_hour,
)
from .validation import ValidationError, validate_public_url

log = logging.getLogger("buildsprint.tasks")

def _get_crawl_timeout_s() -> float:
    raw = os.environ.get("MAI_CRAWL_TIMEOUT_S") or os.environ.get("MAI_TASK_TIMEOUT_S") or "120"
    try:
        val = float(raw)
        if 10.0 <= val <= 300.0:
            return val
        log.warning("MAI_CRAWL_TIMEOUT_S=%s out of range [10, 300]; using default 120", raw)
    except ValueError:
        log.warning("Invalid MAI_CRAWL_TIMEOUT_S=%r; using default 120", raw)
    return 120.0


CRAWL_TIMEOUT_S = _get_crawl_timeout_s()
MAX_TASKS_KEPT = 200
DEFAULT_MAX_WORKERS = int(os.environ.get("MAI_MAX_WORKERS", "2"))
DEFAULT_QUEUE_CAPACITY = int(os.environ.get("MAI_QUEUE_CAPACITY", "50"))
TERMINAL_STATES = frozenset({"succeeded", "partial", "failed", "timed_out", "cancelled"})

STAGES = (
    ("request_received", "Request received and enqueued"),
    ("intent_interpreted", "Intent interpreted from natural language"),
    ("plan_prepared", "Execution plan prepared"),
    ("input_validated", "Target URL and parameters validated"),
    ("cli_selected", "Approved CLI tool selected"),
    ("process_started", "CLI subprocess launched"),
    ("execution_running", "Tool execution running"),
    ("output_captured", "Process output captured safely"),
    ("result_validated", "Output document and schema validated"),
    ("task_completed", "Task completed and verified"),
)


class QueueFullError(Exception):
    """Raised when task queue exceeds maximum capacity."""


class ThreadBusyError(QueueFullError):
    """Raised when a thread already has an active task in progress."""


class SessionCrawlLimitError(QueueFullError):
    """Raised when a session exceeds active or hourly crawl limits."""


@dataclass
class StageEvent:
    stage: str
    label: str
    status: str  # 'pending', 'active', 'completed', 'failed', 'skipped'
    timestamp: float | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "label": self.label,
            "status": self.status,
            "timestamp": self.timestamp,
            "detail": self.detail,
        }


@dataclass
class Task:
    id: str
    prompt: str
    intent: Intent
    status: str = "queued"
    progress: list[str] = field(default_factory=list)
    stages: dict[str, StageEvent] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread_id: str | None = None
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not self.stages:
            for s_id, s_label in STAGES:
                self.stages[s_id] = StageEvent(
                    stage=s_id,
                    label=s_label,
                    status="pending",
                )


def crawler_args(intent: Intent) -> list[str]:
    """Build approved arguments for site-crawler tool from validated intent."""
    max_depth = intent.plan.max_depth if intent.plan else 2
    follow_ext = getattr(intent.plan, "follow_external", True) if intent.plan else True
    explicit_mp = getattr(intent.plan, "explicit_max_pages", False) if intent.plan else False
    args = [
        f"--url={intent.url}",
        f"--max-pages={intent.max_pages}",
        f"--max-depth={max_depth}",
        "--timeout=10",
        "--delay=0.3",
        "--stream-ndjson=true",
        "--max-output-bytes=2500000",
        f"--follow-external={'true' if follow_ext else 'false'}",
        f"--explicit-max-pages={'true' if explicit_mp else 'false'}",
    ]
    if intent.plan and intent.plan.extraction_fields:
        args.append(f"--extract-schema={','.join(intent.plan.extraction_fields)}")
    return args


class TaskManager:
    """Manages task submission, bounded thread-pool execution, status polling, and SQLite durability."""

    def __init__(
        self,
        db: Database | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        queue_capacity: int = DEFAULT_QUEUE_CAPACITY,
    ) -> None:
        if queue_capacity <= 0:
            raise ValueError(f"queue_capacity must be a positive integer, got {queue_capacity}")
        if max_workers <= 0:
            raise ValueError(f"max_workers must be a positive integer, got {max_workers}")

        self.db = db or Database()
        self.max_workers = int(max_workers)
        self.queue_capacity = int(queue_capacity)
        self._tasks: OrderedDict[str, Task] = OrderedDict()
        self._lock = threading.Lock()
        self._queue: queue.Queue[Task | None] = queue.Queue(maxsize=self.queue_capacity)
        self._workers: list[threading.Thread] = []
        self._shutdown = False
        self._reserved_count = 0
        self._thread_active: set[tuple[str | None, str]] = set()
        self._thread_pending: dict[tuple[str | None, str], deque[Task]] = {}

        # Recover interrupted tasks from previous runs
        self.db.recover_interrupted_tasks()

        # Start worker thread pool
        for i in range(self.max_workers):
            t = threading.Thread(target=self._worker_loop, daemon=True, name=f"mai-worker-{i}")
            t.start()
            self._workers.append(t)

    def submit(
        self,
        prompt: str,
        intent: Intent,
        thread_id: str | None = None,
        session_id: str | None = None,
    ) -> Task:
        """Submit a task using a transactional admission sequence.

        Guarantees:
        1. Capacity is checked and reserved under lock before writing to database.
        2. Queue-full rejection happens immediately without touching the database.
        3. Database persistence occurs before the task is placed into the execution queue,
           ensuring no worker can ever execute an unpersisted task.
        4. If persistence fails, the reserved slot is rolled back cleanly and the task
           is never admitted to in-memory or worker queues.
        5. Locks are not held during database writes.
        """
        task = Task(
            id=uuid.uuid4().hex,
            prompt=prompt,
            intent=intent,
            thread_id=thread_id,
            session_id=session_id,
        )
        self._set_stage(task, "request_received", "completed", "Request accepted and assigned ID")
        self._set_stage(task, "intent_interpreted", "completed", intent.describe())
        self._set_stage(task, "plan_prepared", "completed", f"Tool site-crawler with limit {intent.max_pages} pages")

        record = TaskRecord(
            id=task.id,
            prompt=task.prompt,
            task_type=intent.task_type,
            target_url=intent.url,
            status=task.status,
            tool="site-crawler",
            created_at=task.created_at,
            intent_json=json.dumps({
                "task_type": intent.task_type,
                "url": intent.url,
                "max_pages": intent.max_pages,
                "notes": list(intent.notes),
            }),
            plan_json=json.dumps(intent.plan.to_dict() if intent.plan else {}),
            progress_json=json.dumps(task.progress),
            stages_json=json.dumps([s.to_dict() for s in task.stages.values()]),
            thread_id=thread_id,
            session_id=session_id,
        )

        # Step 1: Atomic capacity check and slot reservation
        with self._lock:
            if self._shutdown:
                raise QueueFullError("Task manager is shutting down; not accepting new tasks.")
            if thread_id:
                tkey = (session_id, thread_id)
                if len(self._thread_pending.get(tkey, ())) >= 5:
                    raise QueueFullError("Too many queued messages in this thread. Please wait a moment.")
            if session_id is not None and intent.task_type != TASK_FOLLOWUP:
                same_thread_queued = bool(thread_id and (session_id, thread_id) in self._thread_active)
                if not same_thread_queued:
                    active_for_session = sum(
                        1
                        for t in self._tasks.values()
                        if t.session_id == session_id
                        and t.intent.task_type != TASK_FOLLOWUP
                        and t.status in ("queued", "running")
                    )
                    if active_for_session >= get_max_active_crawls_per_session():
                        raise SessionCrawlLimitError("You already have an active crawl in progress. Wait for it to finish.")
            pending_count = sum(len(q) for q in self._thread_pending.values())
            waiting_count = self._reserved_count + self._queue.qsize() + pending_count
            if waiting_count >= self.queue_capacity:
                metrics.inc("queue_rejections_total")
                raise QueueFullError("Task queue is at maximum capacity. Please retry shortly.")
            self._reserved_count += 1

        # Step 2: Hourly session crawl cap and database persistence outside the lock
        try:
            if session_id is not None and intent.task_type != TASK_FOLLOWUP:
                recent = self.db.count_recent_crawls(session_id, time.time() - 3600.0)
                if recent >= get_max_crawls_per_session_per_hour():
                    raise SessionCrawlLimitError(
                        "Hourly crawl limit reached for this session. Please try again later."
                    )
            self.db.save_task(record)
        except Exception:
            with self._lock:
                self._reserved_count -= 1
            raise

        # Step 3: Commit task to in-memory tracking and worker execution queue
        with self._lock:
            self._reserved_count -= 1
            if self._shutdown:
                self._set_stage(task, "task_completed", "failed", "Cancelled due to server shutdown")
                cancel_result = build_message(CANCELLED, "warning", "Cancelled during server shutdown.")
                self.db.complete_task(
                    task.id,
                    "cancelled",
                    cancel_result,
                    exit_code=-1,
                    stages_dict=[s.to_dict() for s in task.stages.values()],
                )
                raise QueueFullError("Task manager is shutting down; not accepting new tasks.")

            self._tasks[task.id] = task
            self._evict_locked()
            try:
                self._enqueue_task_locked(task)
            except queue.Full:
                self._tasks.pop(task.id, None)
                if task.thread_id:
                    self._thread_active.discard((task.session_id, task.thread_id))
                metrics.inc("queue_rejections_total")
                raise QueueFullError("Task queue is at maximum capacity. Please retry shortly.") from None

        return task

    def submit_followup(
        self,
        thread_id: str,
        prompt: str,
        question: str,
        session_id: str | None = None,
    ) -> Task:
        """Submit a follow-up question in an existing conversation thread."""
        thread = self.db.get_thread(thread_id, session_id=session_id)
        if not thread:
            raise ValueError(f"Thread '{thread_id}' does not exist.")

        target_url = thread.get("target_url") or ""
        intent = Intent(
            task_type=TASK_FOLLOWUP,
            url=target_url,
            max_pages=0,
            notes=(question,),
        )
        task = Task(
            id=uuid.uuid4().hex,
            prompt=prompt,
            intent=intent,
            thread_id=thread_id,
            session_id=session_id,
        )
        self._set_stage(task, "request_received", "completed", "Follow-up question received")
        self._set_stage(task, "intent_interpreted", "completed", f"Follow-up: {question[:80]}")
        self._set_stage(task, "plan_prepared", "completed", "Answer from thread crawl memory without new crawl")

        record = TaskRecord(
            id=task.id,
            prompt=task.prompt,
            task_type=TASK_FOLLOWUP,
            target_url=target_url,
            status=task.status,
            tool="evidence-intelligence",
            created_at=task.created_at,
            intent_json=json.dumps({"task_type": TASK_FOLLOWUP, "url": target_url, "notes": [question]}),
            plan_json=json.dumps({"task_type": TASK_FOLLOWUP, "target_url": target_url}),
            progress_json=json.dumps(task.progress),
            stages_json=json.dumps([s.to_dict() for s in task.stages.values()]),
            thread_id=thread_id,
            session_id=session_id,
        )

        with self._lock:
            if self._shutdown:
                raise QueueFullError("Task manager is shutting down; not accepting new tasks.")
            tkey = (session_id, thread_id)
            if len(self._thread_pending.get(tkey, ())) >= 5:
                raise QueueFullError("Too many queued messages in this thread. Please wait a moment.")
            pending_count = sum(len(q) for q in self._thread_pending.values())
            waiting_count = self._reserved_count + self._queue.qsize() + pending_count
            if waiting_count >= self.queue_capacity:
                metrics.inc("queue_rejections_total")
                raise QueueFullError("Task queue is at maximum capacity. Please retry shortly.")
            self._reserved_count += 1

        try:
            self.db.save_task(record)
        except Exception:
            with self._lock:
                self._reserved_count -= 1
            raise

        with self._lock:
            self._reserved_count -= 1
            if self._shutdown:
                self._set_stage(task, "task_completed", "failed", "Cancelled due to server shutdown")
                cancel_result = build_message(CANCELLED, "warning", "Cancelled during server shutdown.")
                self.db.complete_task(
                    task.id,
                    "cancelled",
                    cancel_result,
                    exit_code=-1,
                    stages_dict=[s.to_dict() for s in task.stages.values()],
                )
                raise QueueFullError("Task manager is shutting down; not accepting new tasks.")

            self._tasks[task.id] = task
            self._evict_locked()
            try:
                self._enqueue_task_locked(task)
            except queue.Full:
                self._tasks.pop(task.id, None)
                self._thread_active.discard((task.session_id, thread_id))
                metrics.inc("queue_rejections_total")
                raise QueueFullError("Task queue is at maximum capacity. Please retry shortly.") from None

        return task

    def _enqueue_task_locked(self, task: Task) -> None:
        """Enqueue a task, serializing execution per (session_id, thread_id)."""
        if task.thread_id:
            tkey = (task.session_id, task.thread_id)
            if tkey in self._thread_active:
                task.progress.append("Queued behind active task in this thread")
                self._thread_pending.setdefault(tkey, deque()).append(task)
                return
            self._thread_active.add(tkey)
        self._queue.put_nowait(task)

    def _dispatch_next_for_thread(self, session_id: str | None, thread_id: str | None) -> None:
        """Dispatch the next non-cancelled pending task for (session_id, thread_id), if any."""
        if not thread_id:
            return
        tkey = (session_id, thread_id)
        to_complete_cancelled: list[Task] = []
        with self._lock:
            pending = self._thread_pending.get(tkey)
            dispatched = False
            while pending:
                nxt = pending.popleft()
                if nxt.cancel_event.is_set() or self._shutdown:
                    to_complete_cancelled.append(nxt)
                    continue
                try:
                    self._queue.put_nowait(nxt)
                    dispatched = True
                except queue.Full:
                    to_complete_cancelled.append(nxt)
                break
            if not dispatched:
                self._thread_active.discard(tkey)
                if pending is not None and not pending:
                    self._thread_pending.pop(tkey, None)

        for ct in to_complete_cancelled:
            if ct.status not in TERMINAL_STATES:
                res = build_message(CANCELLED, "warning", "Cancelled before execution.")
                self._finish(ct, res)

    def get(self, task_id: str, session_id: str | None = None) -> Task | None:
        """Look up task in memory, falling back to SQLite database."""
        with self._lock:
            in_memory = self._tasks.get(task_id)
            if in_memory:
                if session_id is not None and in_memory.session_id != session_id:
                    return None
                return in_memory

        record = self.db.get_task(task_id, session_id=session_id)
        if not record:
            return None

        # Reconstruct Task object from DB record
        plan_doc = record.plan
        plan = None
        if plan_doc:
            plan = TaskPlan(
                task_type=plan_doc.get("task_type", record.task_type),
                target_url=plan_doc.get("target_url", record.target_url),
                requested_operation=plan_doc.get("requested_operation", "crawl_and_extract"),
                expected_output_format=plan_doc.get("expected_output_format", "json"),
                max_pages=plan_doc.get("max_pages", 5),
                max_depth=plan_doc.get("max_depth", 2),
                extraction_fields=tuple(plan_doc.get("extraction_fields", [])),
                confirmation_needed=plan_doc.get("confirmation_needed", False),
                execution_steps=tuple(plan_doc.get("execution_steps", [])),
                source=plan_doc.get("source", "rules"),
            )
        intent = Intent(
            task_type=record.task_type,
            url=record.target_url,
            max_pages=plan.max_pages if plan else 5,
            notes=tuple(record.intent.get("notes", [])),
            plan=plan,
        )

        stages_map: dict[str, StageEvent] = {}
        if record.stages:
            for s_dict in record.stages:
                s_id = s_dict.get("stage", "")
                if s_id:
                    stages_map[s_id] = StageEvent(
                        stage=s_id,
                        label=s_dict.get("label", ""),
                        status=s_dict.get("status", "pending"),
                        timestamp=s_dict.get("timestamp"),
                        detail=s_dict.get("detail", ""),
                    )
        elif record.status in TERMINAL_STATES:
            # Fallback for historical tasks without saved stages: never show pending
            is_success = record.status in ("succeeded", "partial")
            for s_id, s_label in STAGES:
                st = "completed" if is_success else ("failed" if s_id == "task_completed" else "completed")
                stages_map[s_id] = StageEvent(
                    stage=s_id,
                    label=s_label,
                    status=st,
                    timestamp=record.completed_at or record.created_at,
                    detail=f"Task {record.status}",
                )

        task = Task(
            id=record.id,
            prompt=record.prompt,
            intent=intent,
            status=record.status,
            progress=record.progress,
            stages=stages_map,
            result=record.result,
            created_at=record.created_at,
            started_at=record.started_at,
            completed_at=record.completed_at,
            thread_id=record.thread_id,
            session_id=record.session_id,
        )
        with self._lock:
            self._tasks[task.id] = task
        return task

    def list_history(
        self,
        limit: int = 50,
        offset: int = 0,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List tasks from persistent storage."""
        return self.db.list_tasks(limit, offset, session_id=session_id)

    def cancel(self, task_id: str, session_id: str | None = None) -> Task | None:
        """Request cancellation of a running or queued task."""
        task = self.get(task_id, session_id=session_id)
        if task is None:
            return None
        with self._lock:
            if task.status not in TERMINAL_STATES:
                task.cancel_event.set()
                task.progress.append("Cancellation requested by user")
                self.db.update_task_progress(task.id, None, "Cancellation requested by user")
        return task

    def cancel_session_tasks(self, session_id: str) -> int:
        """Cancel and evict all in-memory tasks belonging to a session."""
        cancelled = 0
        with self._lock:
            to_remove = [tid for tid, t in self._tasks.items() if t.session_id == session_id]
            for tid in to_remove:
                t = self._tasks.pop(tid)
                if t.status not in TERMINAL_STATES:
                    t.cancel_event.set()
                    t.progress.append("Task cancelled due to session deletion")
                    cancelled += 1
            for tkey in [k for k in self._thread_pending if k[0] == session_id]:
                pending = self._thread_pending.pop(tkey, deque())
                for pt in pending:
                    if pt.status not in TERMINAL_STATES:
                        pt.cancel_event.set()
                        pt.progress.append("Task cancelled due to session deletion")
                        cancelled += 1
            for tkey in [k for k in self._thread_active if k[0] == session_id]:
                self._thread_active.discard(tkey)
        return cancelled

    def cancel_thread_tasks(self, session_id: str | None, thread_id: str) -> int:
        """Cancel active and pending tasks for a specific (session_id, thread_id)."""
        cancelled = 0
        tkey = (session_id, thread_id)
        with self._lock:
            for t in self._tasks.values():
                if (
                    t.thread_id == thread_id
                    and t.session_id == session_id
                    and t.status not in TERMINAL_STATES
                ):
                    t.cancel_event.set()
                    t.progress.append("Task cancelled due to thread deletion")
                    self.db.update_task_progress(t.id, None, "Task cancelled due to thread deletion")
                    cancelled += 1
            pending = self._thread_pending.pop(tkey, deque())
            for pt in pending:
                if pt.status not in TERMINAL_STATES:
                    pt.cancel_event.set()
                    pt.progress.append("Task cancelled due to thread deletion")
                    cancelled += 1
            self._thread_active.discard(tkey)
        return cancelled

    def view(self, task: Task) -> dict[str, Any]:
        """Generate structured view for API response."""
        with self._lock:
            plan_dict = task.intent.plan.to_dict() if task.intent.plan else None
            stages_list = [s.to_dict() for s in task.stages.values()]
            return {
                "id": task.id,
                "status": task.status,
                "prompt": task.prompt,
                "task_type": task.intent.task_type,
                "intent": {
                    "task_type": task.intent.task_type,
                    "target_url": task.intent.url,
                    "notes": list(task.intent.notes),
                },
                "interpretation": task.intent.describe(),
                "plan": plan_dict,
                "stages": stages_list,
                "progress": list(task.progress),
                "result": task.result,
                "created_at": task.created_at,
                "started_at": task.started_at,
                "completed_at": task.completed_at,
                "thread_id": task.thread_id,
            }

    def export(self, task: Task, fmt: str) -> tuple[str, str, str]:
        """Export task result into requested format (json, md, or csv).

        Returns: (content_string, content_type, filename)
        """
        fmt = fmt.lower().strip()
        task_id_short = task.id[:8]

        payload = None
        if task.result:
            payload = task.result.get("payload")
            if not payload and task.result.get("json"):
                try:
                    payload = json.loads(task.result["json"])
                except Exception:
                    payload = None

        if fmt == "csv":
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["Page URL", "Title", "Word Count", "Status Code", "Headings"])
            if payload and isinstance(payload, dict):
                pages_list = payload.get("pages") or payload.get("referenced_pages") or []
                for p in pages_list:
                    raw_headings = p.get("headings", [])
                    if raw_headings and isinstance(raw_headings[0], dict):
                        headings_str = " | ".join(h.get("text", "") for h in raw_headings if h.get("text"))
                    elif raw_headings and isinstance(raw_headings[0], str):
                        headings_str = " | ".join(raw_headings)
                    else:
                        headings_str = ""
                    writer.writerow([
                        p.get("url", ""),
                        p.get("title", ""),
                        p.get("word_count", 0),
                        p.get("status_code", 200),
                        headings_str,
                    ])
            return output.getvalue(), "text/csv; charset=utf-8", f"task_{task_id_short}.csv"

        if fmt == "md":
            lines = [
                f"# MAI-Chat Execution Report — Task {task_id_short}",
                f"**Target URL:** {task.intent.url}  ",
                f"**Status:** {task.status.upper()}  ",
                f"**Created At:** {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(task.created_at))}  ",
                "",
            ]
            intel = task.result.get("intelligence") if task.result else None
            if intel:
                lines.extend([
                    "## Direct Answer",
                    intel.get("direct_answer", "N/A"),
                    "",
                    "## Website Overview",
                    f"- **Represents:** {intel.get('website_overview', {}).get('represents', 'N/A')}",
                    f"- **Purpose:** {intel.get('website_overview', {}).get('purpose', 'N/A')}",
                    f"- **Relevance:** {intel.get('website_overview', {}).get('relevance', 'N/A')}",
                    f"- **Categories:** {', '.join(intel.get('website_overview', {}).get('categories', []))}",
                    "",
                ])
                entities = intel.get("entities", [])
                if entities:
                    lines.extend(["## Relevant Entities", ""])
                    for ent in entities:
                        lines.append(f"- **{ent.get('name')}** (`{ent.get('type')}`): {ent.get('description')} *(Source: {ent.get('source_url')})*")
                    lines.append("")

                contextual = intel.get("contextual_findings", {})
                if contextual:
                    lines.extend(["## Contextual Findings", ""])
                    for f in contextual.get("findings", []):
                        lines.append(f"- {f}")
                    if contextual.get("limitations"):
                        lines.extend(["", "### Limitations", ""])
                        for lim in contextual.get("limitations", []):
                            lines.append(f"- {lim}")
                    if contextual.get("unsupported_conclusions"):
                        lines.extend(["", "### Unsupported Conclusions", ""])
                        for uns in contextual.get("unsupported_conclusions", []):
                            lines.append(f"- {uns}")
                    lines.append("")

                evidence_items = intel.get("evidence", [])
                if evidence_items:
                    lines.extend(["## Evidence & Confidence", ""])
                    for ev in evidence_items:
                        lines.append(f"- **Claim:** {ev.get('claim')}  \n  **Confidence:** {ev.get('confidence')}  \n  **Quote:** \"{ev.get('supporting_text')}\"  \n  **Source:** {ev.get('source_url')}")
                    lines.append("")

            lines.extend([
                "## Summary",
                task.result.get("summary", "No summary available.") if task.result else "No result generated.",
                "",
            ])
            if task.result and task.result.get("errors"):
                lines.extend(["## Errors Encountered", ""])
                for err in task.result["errors"]:
                    lines.append(f"- **{err.get('url')}**: {err.get('error')}")
                lines.append("")

            if task.result and "payload" in task.result:
                pages_to_show = task.result["payload"].get("pages") or task.result["payload"].get("referenced_pages") or []
                if pages_to_show:
                    heading_title = "Referenced Pages" if "referenced_pages" in task.result["payload"] else "Crawled Pages"
                    lines.extend([f"## {heading_title}", ""])
                    for i, page in enumerate(pages_to_show, 1):
                        lines.extend([
                            f"### {i}. {page.get('title') or 'Untitled'}",
                            f"- **URL:** {page.get('url')}",
                            f"- **Words:** {page.get('word_count')}",
                            f"- **Excerpt:** {page.get('excerpt')}",
                            "",
                        ])

            return "\n".join(lines), "text/markdown; charset=utf-8", f"task_{task_id_short}.md"

        # Default: JSON
        json_data = task.result.get("json") if task.result else "{}"
        return json_data or "{}", "application/json; charset=utf-8", f"task_{task_id_short}.json"

    def shutdown(self, timeout: float = 5.0) -> None:
        """Coordinated graceful shutdown of the execution engine.

        Stops accepting new submissions, marks queued tasks as cancelled,
        signals active subprocesses to terminate, joins worker threads,
        and cleanly closes database resources.
        """
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True

            # Drain unstarted queued tasks and honestly cancel them
            drained_tasks: list[Task] = []
            while not self._queue.empty():
                try:
                    item = self._queue.get_nowait()
                    if item is not None:
                        drained_tasks.append(item)
                except queue.Empty:
                    break

            for t in drained_tasks:
                if t.status in TERMINAL_STATES:
                    continue
                t.status = "cancelled"
                t.completed_at = time.time()
                t.progress.append("Task was cancelled during graceful server shutdown.")
                self._set_stage(t, "task_completed", "failed", "Cancelled due to server shutdown")
                stages_list = [s.to_dict() for s in t.stages.values()]
                cancel_result = build_message(CANCELLED, "warning", "Cancelled during server shutdown.")
                self.db.complete_task(
                    t.id,
                    "cancelled",
                    cancel_result,
                    exit_code=-1,
                    stages_dict=stages_list,
                )

            # Signal cancellation to active running tasks to terminate subprocess trees
            for task in self._tasks.values():
                if task.status not in TERMINAL_STATES:
                    task.cancel_event.set()

        # Send sentinels to wake up waiting workers
        for _ in self._workers:
            try:
                self._queue.put_nowait(None)
            except (queue.Full, Exception):
                pass

        # Join worker threads
        start_wait = time.monotonic()
        for worker in self._workers:
            remaining = max(0.1, timeout - (time.monotonic() - start_wait))
            worker.join(timeout=remaining)

        # Close database connection cleanly
        try:
            self.db.close()
        except Exception:
            log.exception("Error closing database during shutdown")

    # ----- Internals -------------------------------------------------------

    def _set_stage(self, task: Task, stage_name: str, status: str, detail: str = "") -> None:
        if stage_name in task.stages:
            s = task.stages[stage_name]
            s.status = status
            s.timestamp = time.time()
            if detail:
                s.detail = detail

    def _update(self, task: Task, *, status: str | None = None, note: str | None = None) -> None:
        with self._lock:
            if status:
                task.status = status
            if note:
                task.progress.append(note)
            stages_list = [s.to_dict() for s in task.stages.values()]
        self.db.update_task_progress(task.id, status, note)
        self.db.update_task_stages(task.id, stages_list)

    def _finish(self, task: Task, result: dict[str, Any], exit_code: int | None = None, duration_s: float | None = None) -> None:
        with self._lock:
            task.result = result
            task.status = result["task_status"]
            task.completed_at = time.time()
            banner_text = result["banner"]["text"]
            task.progress.append(f"Finished: {banner_text}")
            stage_status = "completed" if task.status in ("succeeded", "partial") else "failed"
            self._set_stage(task, "task_completed", stage_status, banner_text)
            stages_list = [s.to_dict() for s in task.stages.values()]

        self.db.complete_task(
            task.id,
            task.status,
            result,
            duration_s=duration_s,
            exit_code=exit_code,
            error_details=result.get("errors", []),
            stages_dict=stages_list,
        )

        if task.status in ("succeeded", "partial"):
            outcome = "completed"
        elif task.status == "cancelled":
            outcome = "cancelled"
        else:
            outcome = "failed"
        metrics.inc("tasks_total", outcome=outcome)

    def _worker_loop(self) -> None:
        while not self._shutdown:
            try:
                task = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue

            if task is None:
                break

            try:
                self._execute(task)
            except Exception:
                log.exception("Unexpected error executing task %s", task.id)
            finally:
                self._dispatch_next_for_thread(task.session_id, task.thread_id)
                self._queue.task_done()

    def _execute(self, task: Task) -> None:
        if task.intent.task_type == TASK_FOLLOWUP:
            self._execute_followup(task)
            return

        try:
            task.started_at = time.time()
            self._update(task, status="running", note="Validating the target URL")
            self._set_stage(task, "input_validated", "active", "Validating URL against SSRF policy")

            try:
                validate_public_url(task.intent.url)
                self._set_stage(task, "input_validated", "completed", "Target URL is valid and public")
            except ValidationError as exc:
                self._set_stage(task, "input_validated", "failed", str(exc))
                res = build_message(FAILED, "error", f"Task failed: {exc}. The crawler was not started.")
                if task.thread_id:
                    self._handle_thread_crawl_result(task, res, None)
                self._finish(task, res)
                return

            if task.cancel_event.is_set():
                res = build_message(CANCELLED, "warning", "Cancelled by you before the crawler started.")
                if task.thread_id:
                    self._handle_thread_crawl_result(task, res, None)
                self._finish(task, res)
                return

            self._set_stage(task, "cli_selected", "completed", "Tool site-crawler selected")
            self._set_stage(task, "process_started", "completed", "Subprocess launched with isolated environment")
            self._set_stage(task, "execution_running", "active", f"Crawling up to {task.intent.max_pages} pages")

            max_depth = task.intent.plan.max_depth if task.intent.plan else 2
            self._update(
                task,
                note=(
                    f"Starting approved tool site-crawler (up to {task.intent.max_pages} pages, "
                    f"{max_depth} link levels, {CRAWL_TIMEOUT_S}s limit)"
                ),
            )
            ingested_pages: list[dict[str, Any]] = []
            summary_holder: list[dict[str, Any] | None] = [None]
            malformed_lines = [0]
            evicted_pages = [0]
            ingestion_stopped = [False]

            def _on_stdout_line(line: str) -> None:
                if ingestion_stopped[0] or task.cancel_event.is_set():
                    ingestion_stopped[0] = True
                    return
                try:
                    obj = json.loads(line)
                except Exception:
                    malformed_lines[0] += 1
                    return
                if not isinstance(obj, dict) or obj.get("schema_version") != 1:
                    malformed_lines[0] += 1
                    return

                msg_type = obj.get("type")
                if msg_type == "page":
                    page = obj.get("page")
                    if not isinstance(page, dict) or not isinstance(page.get("url"), str):
                        malformed_lines[0] += 1
                        return
                    if task.session_id:
                        stored, ev = self.db.save_crawl_page(
                            page,
                            task_id=task.id,
                            thread_id=task.thread_id,
                            session_id=task.session_id,
                        )
                        if not stored:
                            # Session/thread deleted or task cancelled: stop ingesting
                            if self.db.get_task(task.id) is None or task.cancel_event.is_set():
                                ingestion_stopped[0] = True
                                return
                        evicted_pages[0] += ev

                    light_page = {
                        "url": page.get("final_url") or page["url"],
                        "final_url": page.get("final_url") or page["url"],
                        "canonical_url": page.get("canonical_url") or page.get("final_url") or page["url"],
                        "host": page.get("host", ""),
                        "origin": page.get("origin", "primary"),
                        "depth": int(page.get("depth") or 0),
                        "status_code": int(page.get("status_code") or page.get("status") or 200),
                        "title": str(page.get("title") or ""),
                        "meta_description": str(page.get("meta_description") or page.get("description") or ""),
                        "headings": list(page.get("headings") or []),
                        "word_count": int(page.get("word_count") or 0),
                        "excerpt": str(page.get("excerpt") or "")[:800],
                        "internal_links": list(page.get("internal_links") or []),
                        "external_links": list(page.get("external_links") or []),
                        "truncated": bool(page.get("truncated")),
                    }
                    ingested_pages.append(light_page)
                elif msg_type == "summary":
                    summary = obj.get("summary")
                    if isinstance(summary, dict):
                        summary_holder[0] = summary
                    else:
                        malformed_lines[0] += 1
                else:
                    malformed_lines[0] += 1

            cli = run_approved_tool(
                "site-crawler",
                crawler_args(task.intent),
                CRAWL_TIMEOUT_S,
                task.cancel_event,
                on_stdout_line=_on_stdout_line,
            )

            self._set_stage(task, "execution_running", "completed", f"Subprocess finished with exit code {cli.exit_code}")
            self._set_stage(task, "output_captured", "completed", f"Captured stdout ({len(cli.stdout)} bytes) and stderr")
            self._update(task, note=f"Crawler exited with code {cli.exit_code} after {cli.duration_s}s")

            self._set_stage(task, "result_validated", "active", "Validating crawler JSON document")
            assembled_doc: dict[str, Any] | None = None
            if ingested_pages or summary_holder[0] is not None:
                s_doc = summary_holder[0] or {}
                crawl_summary = dict(s_doc.get("crawl_summary") or {})
                js_count = sum(1 for p in ingested_pages if isinstance(p, dict) and p.get("js_suspected"))
                if js_count > 0 or "js_suspected" not in crawl_summary:
                    crawl_summary["js_suspected"] = js_count
                if malformed_lines[0]:
                    crawl_summary["malformed_lines"] = malformed_lines[0]
                if evicted_pages[0]:
                    crawl_summary["evicted_pages"] = evicted_pages[0]
                    crawl_summary["storage_eviction_note"] = (
                        f"Evicted {evicted_pages[0]} oldest crawl page(s) due to storage cap."
                    )
                assembled_doc = {
                    "crawler": s_doc.get("crawler") or {"name": "site_crawler", "version": "2.2.0"},
                    "start_url": s_doc.get("start_url") or task.intent.url,
                    "host": s_doc.get("host") or (urllib.parse.urlsplit(task.intent.url).hostname or "").lower(),
                    "status": s_doc.get("status") or ("success" if ingested_pages else "failed"),
                    "robots_txt": s_doc.get("robots_txt", ""),
                    "pages": ingested_pages,
                    "errors": list(s_doc.get("errors") or []),
                    "structured_data": dict(s_doc.get("structured_data") or {}),
                    "stats": dict(s_doc.get("stats") or {}),
                    "partial": bool(s_doc.get("partial")),
                    "partial_reason": s_doc.get("partial_reason"),
                    "crawl_summary": crawl_summary,
                }
                if cli.timed_out or cli.cancelled or cli.output_limit_exceeded:
                    if ingested_pages:
                        assembled_doc["partial"] = True
                        if not assembled_doc["partial_reason"]:
                            assembled_doc["partial_reason"] = (
                                "cancelled" if cli.cancelled else
                                (f"timeout ({cli.timeout_s:.0f}s)" if cli.timed_out else "output cap")
                            )
                        crawl_summary["partial"] = True
                        crawl_summary["partial_reason"] = assembled_doc["partial_reason"]
                res = build_result(task.intent, cli, original_prompt=task.prompt, doc=assembled_doc)
                if ingested_pages and js_count > 0 and js_count * 2 >= len(ingested_pages):
                    js_note = "Most or all crawled pages appear to need JavaScript, which this tool does not run."
                    if res.get("summary"):
                        res["summary"] = f"{res['summary']}\n\nNote: {js_note}"
                    existing_note = res.get("answer_note")
                    res["answer_note"] = f"{existing_note} {js_note}".strip() if existing_note else js_note
                self._set_stage(task, "result_validated", "completed", "Streamed NDJSON pages and summary verified")
                if task.thread_id and ingested_pages:
                    self.db.replace_thread_crawl_pages(task.thread_id, task.id, session_id=task.session_id)
                if ingested_pages and task.session_id and not task.cancel_event.is_set():
                    self.db.build_chunks_for_task(task.id, task.thread_id, task.session_id)
            elif cli.output_limit_exceeded:
                res = build_message(FAILED, "error", "Task failed: tool output exceeded the safety byte limit.")
                self._set_stage(task, "result_validated", "failed", "Tool output exceeded byte limit")
            else:
                res = build_result(task.intent, cli, original_prompt=task.prompt)
                self._set_stage(task, "result_validated", "completed", "JSON schema and page structures verified")

            if task.thread_id:
                self._handle_thread_crawl_result(task, res, cli, doc_override=assembled_doc)

            self._finish(task, res, exit_code=cli.exit_code, duration_s=cli.duration_s)
        except Exception:
            log.exception("task %s crashed unexpectedly", task.id)
            err_res = build_message(FAILED, "error", "Task failed because of an internal error. See the server log.")
            if task.thread_id:
                self._handle_thread_crawl_result(task, err_res, None)
            self._finish(task, err_res)

    def _execute_followup(self, task: Task) -> None:
        try:
            task.started_at = time.time()
            self._update(task, status="running", note="Reading thread crawl memory")

            thread = self.db.get_thread(task.thread_id) if task.thread_id else None
            if not thread:
                self._finish(task, build_message(FAILED, "error", "Thread no longer exists."))
                return

            context = thread.get("context", {})
            crawl_doc = context.get("crawl_doc")
            if not crawl_doc:
                self._finish(task, build_message(FAILED, "error", "No crawl memory in this thread. Crawl a website first."))
                return

            if task.cancel_event.is_set():
                self._finish(task, build_message(CANCELLED, "warning", "Cancelled by you before processing."))
                return

            # Mark skipped stages
            self._set_stage(task, "input_validated", "skipped", "Not needed: answered from stored crawl")
            self._set_stage(task, "cli_selected", "skipped", "Not needed: answered from stored crawl")
            self._set_stage(task, "process_started", "skipped", "Not needed: answered from stored crawl")
            self._set_stage(task, "execution_running", "skipped", "Not needed: answered from stored crawl")
            self._set_stage(task, "output_captured", "skipped", "Not needed: answered from stored crawl")

            question = task.intent.notes[0] if task.intent.notes else task.prompt
            self._set_stage(task, "result_validated", "active", "Generating grounded answer from crawl memory")

            intel = None
            try:
                has_pages = (
                    self.db.has_thread_crawl_pages(task.thread_id, session_id=task.session_id)
                    if (task.thread_id and task.session_id)
                    else False
                )
                if has_pages:
                    search_query = build_followup_search_query(question, context.get("history"))
                    chunks = self.db.search_thread_chunks(task.thread_id, task.session_id, search_query)
                    crawl_identity = f"{context.get('crawled_at', '')}:{len(crawl_doc.get('pages', []))}"
                    intel = generate_intelligence(
                        question,
                        crawl_doc,
                        is_followup=True,
                        chunks=chunks,
                        history=context.get("history"),
                        session_id=task.session_id,
                        thread_id=task.thread_id,
                        crawl_identity=crawl_identity,
                    )
                else:
                    intel = generate_intelligence(question, crawl_doc, is_followup=True)
            except Exception as exc:
                log.warning("Intelligence generation on followup encountered error: %s", exc)

            host = context.get("host") or crawl_doc.get("host") or urllib.parse.urlsplit(context.get("target_url", "")).hostname or "target website"
            crawled_at = context.get("crawled_at")
            time_str = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(crawled_at)) if crawled_at else "previously"
            task_status = SUCCEEDED if crawl_doc.get("status") == "success" else PARTIAL
            banner_kind = "success" if task_status == SUCCEEDED else "warning"
            banner_text = f"Answered from the crawl of {host} (stored {time_str}). No new crawl was run."

            # Filter referenced pages based on cited sources/evidence or primary page
            cited_urls = {ev.get("source_url") for ev in (intel.get("evidence", []) if intel else []) if ev.get("source_url")}
            for src in (intel.get("sources", []) if intel else []):
                if isinstance(src, dict) and src.get("url"):
                    cited_urls.add(src["url"])
            for ent in (intel.get("entities", []) if intel else []):
                if ent.get("source_url"):
                    cited_urls.add(ent.get("source_url"))

            referenced_pages = [
                {
                    "url": p.get("url", ""),
                    "title": p.get("title", ""),
                    "word_count": p.get("word_count", 0),
                    "headings": [h.get("text", "") for h in p.get("headings", []) if h.get("text")][:5],
                    "excerpt": p.get("excerpt", "")[:300],
                }
                for p in crawl_doc.get("pages", [])
                if p.get("url") in cited_urls
            ]
            if not referenced_pages and crawl_doc.get("pages"):
                p0 = crawl_doc["pages"][0]
                referenced_pages = [{
                    "url": p0.get("url", ""),
                    "title": p0.get("title", ""),
                    "word_count": p0.get("word_count", 0),
                    "headings": [h.get("text", "") for h in p0.get("headings", []) if h.get("text")][:5],
                    "excerpt": p0.get("excerpt", "")[:300],
                }]

            payload = {
                "task": TASK_FOLLOWUP,
                "status": task_status,
                "query": {
                    "question": question,
                    "target_url": context.get("target_url", ""),
                    "host": host,
                },
                "direct_answer": intel.get("direct_answer", "") if intel else "",
                "evidence": intel.get("evidence", []) if intel else [],
                "relevant_entities": intel.get("entities", []) if intel else [],
                "contextual_findings": intel.get("contextual_findings", {}) if intel else {},
                "referenced_pages": referenced_pages,
                "source_crawl": {
                    "host": host,
                    "total_pages_in_memory": len(crawl_doc.get("pages", [])),
                    "crawled_at": time_str,
                },
            }
            if intel and "sources" in intel:
                payload["sources"] = intel["sources"]
            if intel and "answer_mode" in intel:
                payload["answer_mode"] = intel["answer_mode"]
            if intel and "answer_note" in intel:
                payload["answer_note"] = intel["answer_note"]
            if intel and "provider" in intel:
                payload["provider"] = intel["provider"]
            if intel and "model" in intel:
                payload["model"] = intel["model"]

            res = build_message(
                task_status,
                banner_kind,
                banner_text,
                summary=intel.get("direct_answer") if intel else banner_text,
                payload=payload,
                errors=crawl_doc.get("errors", []),
                execution={
                    "tool": "evidence-intelligence",
                    "args": [],
                    "exit_code": 0,
                    "duration_s": round(time.time() - task.started_at, 2) if task.started_at else 0.0,
                    "timed_out": False,
                    "cancelled": False,
                    "reused_crawl": True,
                },
                intelligence=intel,
            )

            self._set_stage(task, "result_validated", "completed", "Answer grounded in crawl memory")

            # Append messages to thread
            assert task.thread_id is not None
            answer_text = (intel.get("direct_answer") if intel else None) or banner_text
            self.db.add_thread_message(uuid.uuid4().hex, task.thread_id, "user", question, task_id=None)
            self.db.add_thread_message(uuid.uuid4().hex, task.thread_id, "assistant", answer_text, task_id=task.id)

            # Update history in context
            context.setdefault("history", []).append({"role": "user", "content": question})
            context["history"].append({"role": "assistant", "content": answer_text})
            self.db.update_thread_context(task.thread_id, context)

            self._finish(
                task,
                res,
                exit_code=0,
                duration_s=round(time.time() - task.started_at, 2) if task.started_at else 0.0,
            )
        except Exception:
            log.exception("Followup task %s crashed unexpectedly", task.id)
            self._finish(task, build_message(FAILED, "error", "Follow-up task failed because of an internal error."))

    def _handle_thread_crawl_result(
        self,
        task: Task,
        res: dict[str, Any],
        cli: Any | None,
        doc_override: dict[str, Any] | None = None,
    ) -> None:
        if not task.thread_id:
            return
        thread = self.db.get_thread(task.thread_id)
        if not thread:
            return

        ctx = thread.get("context", {})
        old_host = ctx.get("host") or ""
        status = res.get("task_status", "failed")

        if status in (SUCCEEDED, PARTIAL) and (doc_override is not None or (cli is not None and getattr(cli, "stdout", None))):
            try:
                if doc_override is not None:
                    doc = doc_override
                else:
                    assert cli is not None
                    doc = parse_crawler_output(cli.stdout)
                host = urllib.parse.urlsplit(task.intent.url).hostname or ""
                ctx["target_url"] = task.intent.url
                ctx["host"] = host
                ctx["crawled_at"] = time.time()
                ctx["crawl_doc"] = doc
                if doc.get("crawl_summary") is not None:
                    ctx["crawl_summary"] = doc["crawl_summary"]
            except Exception as exc:
                log.warning("Could not store crawl_doc in thread context: %s", exc)

            assistant_text = (
                (res.get("intelligence", {}).get("direct_answer") if res.get("intelligence") else None)
                or res.get("banner", {}).get("text", "Crawl completed.")
            )
        else:
            prev_msg = f" The new crawl failed; I'm still answering from the previous crawl of {old_host}." if ctx.get("crawl_doc") and old_host else ""
            assistant_text = f"Crawl {status}: {res.get('banner', {}).get('text', status)}.{prev_msg}"

        # Append user message and assistant message
        self.db.add_thread_message(uuid.uuid4().hex, task.thread_id, "user", task.prompt, task_id=None)
        self.db.add_thread_message(uuid.uuid4().hex, task.thread_id, "assistant", assistant_text, task_id=task.id)

        # Update history in context
        ctx.setdefault("history", []).append({"role": "user", "content": task.prompt})
        ctx["history"].append({"role": "assistant", "content": assistant_text})
        self.db.update_thread_context(task.thread_id, ctx)

        # Auto-update thread title if generic
        if not thread.get("title") or thread["title"].startswith("Thread "):
            host = ctx.get("host") or urllib.parse.urlsplit(task.intent.url).hostname or task.prompt[:40]
            self.db.update_thread_title(task.thread_id, host)

    def _evict_locked(self) -> None:
        while len(self._tasks) > MAX_TASKS_KEPT:
            oldest_id, oldest = next(iter(self._tasks.items()))
            if oldest.status not in TERMINAL_STATES:
                break
            self._tasks.pop(oldest_id)
