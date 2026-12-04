"""HTTP server and REST API for MAI-Chat.

Endpoints:
    GET  /                              Chat web application
    GET  /api/health                    Health check and engine status
    GET  /api/tools                     List of approved CLI tools and specifications
    GET  /api/tasks                     List persistent task history
    POST /api/tasks                     Submit a new natural language task
    GET  /api/tasks/<id>                Task status, progress, 10-stage events, and result
    GET  /api/tasks/<id>/details        In-depth execution metadata, stderr tail, and plan
    POST /api/tasks/<id>/cancel         Cancel an active task
    GET  /api/tasks/<id>/export         Export result as JSON, CSV, or Markdown
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .database import Database
from .intent import IntentError, parse_intent, route_thread_message
from .logging_config import configure_logging, redact_secrets
from .metrics import metrics
from .registry import list_tools
from .tasks import QueueFullError, TaskManager, ThreadBusyError
from .validation import enforce_startup_safety

log = logging.getLogger("buildsprint.server")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
MAX_BODY_BYTES = 8192
MAX_PROMPT_CHARS = 1000
MAX_THREADS = 200
APP_VERSION = "2.0.0"
TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
THREAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
    ),
}

# Simple sliding window rate limiter per client IP
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMITS: dict[str, list[float]] = {}
_STATUS_RATE_LIMITS: dict[str, list[float]] = {}
_RATE_LIMIT_CALLS = 0
_RATE_LIMIT_SWEEP_EVERY = 500
RATE_LIMIT_WINDOW_S = 60.0
RATE_LIMIT_MAX_REQUESTS = 60
STATUS_RATE_LIMIT_MAX_REQUESTS = 240


def _prune_bucket(bucket: dict[str, list[float]], now: float) -> None:
    for ip in list(bucket.keys()):
        fresh = [t for t in bucket[ip] if now - t < RATE_LIMIT_WINDOW_S]
        if fresh:
            bucket[ip] = fresh
        else:
            del bucket[ip]


def _check_rate_limit(client_ip: str, status_poll: bool = False) -> bool:
    global _RATE_LIMIT_CALLS
    now = time.time()
    bucket = _STATUS_RATE_LIMITS if status_poll else _RATE_LIMITS
    limit = STATUS_RATE_LIMIT_MAX_REQUESTS if status_poll else RATE_LIMIT_MAX_REQUESTS

    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_CALLS += 1
        if _RATE_LIMIT_CALLS >= _RATE_LIMIT_SWEEP_EVERY:
            _RATE_LIMIT_CALLS = 0
            _prune_bucket(_RATE_LIMITS, now)
            _prune_bucket(_STATUS_RATE_LIMITS, now)

        history = bucket.get(client_ip)
        if history is not None:
            fresh = [t for t in history if now - t < RATE_LIMIT_WINDOW_S]
            if fresh:
                bucket[client_ip] = fresh
            else:
                del bucket[client_ip]
                fresh = []
        else:
            fresh = []

        if len(fresh) >= limit:
            return False
        fresh.append(now)
        bucket[client_ip] = fresh
        return True


class ChatHandler(BaseHTTPRequestHandler):
    server_version = "MAIChatServer/2.0"
    sys_version = ""

    @property
    def manager(self) -> TaskManager:
        return self.server.manager  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        self._req_start = time.monotonic()
        split = urlsplit(self.path)
        path = split.path
        query = parse_qs(split.query)

        # Public health endpoint (exempt from API rate limit)
        if path == "/health":
            try:
                db_ok = bool(self.manager.db.ping())
            except Exception:
                db_ok = False
            with self.manager._lock:
                queue_depth = self.manager._queue.qsize()
                workers = self.manager.max_workers
            status_code = 200 if db_ok else 503
            self._send_json(status_code, {
                "status": "ok" if db_ok else "degraded",
                "version": APP_VERSION,
                "workers": workers,
                "queue_depth": queue_depth,
                "db": "ok" if db_ok else "error",
            })
            return

        # Public Prometheus metrics endpoint (exempt from API rate limit)
        if path == "/metrics":
            body = metrics.render_prometheus().encode("utf-8")
            self._send_bytes(200, body, "text/plain; version=0.0.4; charset=utf-8")
            return

        parts = [p for p in path.split("/") if p]
        is_status_poll = len(parts) == 3 and parts[0] == "api" and parts[1] in ("tasks", "threads")
        client_ip = self.client_address[0]
        if not _check_rate_limit(client_ip, status_poll=is_status_poll):
            self._send_json(429, {"error": "Rate limit exceeded. Please wait a moment."})
            return

        # Static assets
        if path in STATIC_ROUTES:
            filename, content_type = STATIC_ROUTES[path]
            file_path = STATIC_DIR / filename
            if file_path.exists():
                self._send_bytes(200, file_path.read_bytes(), content_type)
            else:
                self._send_json(404, {"error": "static file not found"})
            return

        # Health endpoint (legacy /api/health)
        if path == "/api/health":
            tools = list_tools()
            self._send_json(200, {
                "ok": True,
                "engine": "MAI-Chat CLI Execution Engine",
                "version": APP_VERSION,
                "tools": tools,
            })
            return

        # Approved tools listing
        if path == "/api/tools":
            self._send_json(200, {"tools": list_tools()})
            return

        # Task history listing
        if path == "/api/tasks":
            try:
                limit = int(query.get("limit", ["50"])[0])
                offset = int(query.get("offset", ["0"])[0])
            except ValueError:
                limit, offset = 50, 0
            tasks = self.manager.list_history(limit, offset)
            self._send_json(200, {"tasks": tasks, "count": len(tasks)})
            return

        # Thread listing: GET /api/threads
        if path == "/api/threads":
            try:
                limit = int(query.get("limit", ["50"])[0])
                offset = int(query.get("offset", ["0"])[0])
            except ValueError:
                limit, offset = 50, 0
            threads = self.manager.db.list_threads(limit, offset)
            self._send_json(200, {"threads": threads, "count": len(threads)})
            return

        # Individual thread endpoints: GET /api/threads/<id>
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "threads":
            thread_id = parts[2]
            if not THREAD_ID_RE.match(thread_id):
                self._send_json(400, {"error": "invalid thread id format"})
                return

            thread = self.manager.db.get_thread(thread_id)
            if thread is None:
                self._send_json(404, {"error": "thread not found"})
                return

            messages = self.manager.db.list_thread_messages(thread_id, limit=200)
            active_task_id = None
            with self.manager._lock:
                for t in self.manager._tasks.values():
                    if t.thread_id == thread_id and t.status in ("queued", "running"):
                        active_task_id = t.id
                        break

            self._send_json(200, {
                "id": thread["id"],
                "title": thread["title"],
                "target_url": thread["target_url"],
                "has_crawl_memory": thread["has_crawl_memory"],
                "messages": messages,
                "active_task_id": active_task_id,
            })
            return

        # Individual task endpoints: /api/tasks/<id>
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "tasks":
            task_id = parts[2]
            if not TASK_ID_RE.match(task_id):
                self._send_json(400, {"error": "invalid task id format"})
                return

            task = self.manager.get(task_id)
            if task is None:
                self._send_json(404, {"error": "task not found"})
                return

            # GET /api/tasks/<id>
            if len(parts) == 3:
                self._send_json(200, self.manager.view(task))
                return

            # GET /api/tasks/<id>/details
            if len(parts) == 4 and parts[3] == "details":
                view_data = self.manager.view(task)
                # Include full execution data if available
                exec_details = {}
                if task.result and "execution" in task.result:
                    exec_details = task.result["execution"]
                view_data["execution_details"] = exec_details
                self._send_json(200, view_data)
                return

            # GET /api/tasks/<id>/export?format=json|csv|md
            if len(parts) == 4 and parts[3] == "export":
                fmt = query.get("format", ["json"])[0]
                content, c_type, filename = self.manager.export(task, fmt)
                self.send_response(200)
                self.send_header("Content-Type", c_type)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                body_bytes = content.encode("utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.send_header("Cache-Control", "no-store")
                for name, value in SECURITY_HEADERS.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body_bytes)
                self._log_request(200)
                return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        self._req_start = time.monotonic()
        client_ip = self.client_address[0]
        if not _check_rate_limit(client_ip):
            self._send_json(429, {"error": "Rate limit exceeded. Please wait a moment."})
            return

        path = urlsplit(self.path).path

        # POST /api/tasks
        if path == "/api/tasks":
            body = self._read_json()
            if body is None:
                return
            prompt = body.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                self._send_json(400, {"error": "a non-empty 'prompt' is required"})
                return
            if len(prompt) > MAX_PROMPT_CHARS:
                self._send_json(400, {"error": f"prompt must be {MAX_PROMPT_CHARS} characters or fewer"})
                return
            try:
                intent = parse_intent(prompt)
            except IntentError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception:
                log.exception("Unexpected error parsing intent")
                self._send_json(500, {"error": "An internal error occurred while parsing request."})
                return

            try:
                task = self.manager.submit(prompt.strip(), intent)
            except QueueFullError as exc:
                self._send_json(429, {"error": str(exc)})
                return

            plan_dict = intent.plan.to_dict() if intent.plan else None
            self._send_json(202, {
                "id": task.id,
                "status": task.status,
                "interpretation": intent.describe(),
                "plan": plan_dict,
                "notes": list(intent.notes),
            })
            return

        # POST /api/threads
        if path == "/api/threads":
            body = self._read_json(optional=True)
            if body is None:
                return
            if self.manager.db.count_threads() >= MAX_THREADS:
                self._send_json(429, {"error": "Thread limit reached. Delete an old thread."})
                return
            title = body.get("title", "") if isinstance(body, dict) else ""
            if not isinstance(title, str):
                title = ""
            thread_id = uuid.uuid4().hex
            now = time.time()
            self.manager.db.create_thread(thread_id, title[:80], now=now)
            self._send_json(201, {
                "id": thread_id,
                "title": title[:80],
                "created_at": now,
            })
            return

        parts = [p for p in path.split("/") if p]

        # POST /api/threads/<id>/messages
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "threads" and parts[3] == "messages":
            thread_id = parts[2]
            if not THREAD_ID_RE.match(thread_id):
                self._send_json(400, {"error": "invalid thread id format"})
                return

            thread = self.manager.db.get_thread(thread_id)
            if thread is None:
                self._send_json(404, {"error": "thread not found"})
                return

            body = self._read_json()
            if body is None:
                return
            prompt = body.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                self._send_json(400, {"error": "a non-empty 'prompt' is required"})
                return
            if len(prompt) > MAX_PROMPT_CHARS:
                self._send_json(400, {"error": f"prompt must be {MAX_PROMPT_CHARS} characters or fewer"})
                return

            # Check if thread is currently busy
            with self.manager._lock:
                for t in self.manager._tasks.values():
                    if t.thread_id == thread_id and t.status in ("queued", "running"):
                        metrics.inc("thread_busy_rejections_total")
                        self._send_json(409, {"error": "Wait for the current answer to finish."})
                        return

            try:
                decision = route_thread_message(prompt.strip(), thread["context"])
            except IntentError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception:
                log.exception("Unexpected error routing thread message")
                self._send_json(500, {"error": "An internal error occurred while routing message."})
                return

            if decision.action == "needs_url":
                msg_id = uuid.uuid4().hex
                now = time.time()
                msg_text = decision.message or ""
                self.manager.db.add_thread_message(msg_id, thread_id, "assistant", msg_text, task_id=None, now=now)
                self._send_json(200, {
                    "thread_id": thread_id,
                    "route": "needs_url",
                    "decision": "needs_url",
                    "message": msg_text,
                    "reply": msg_text,
                    "assistant_message": {
                        "id": msg_id,
                        "thread_id": thread_id,
                        "role": "assistant",
                        "content": msg_text,
                        "task_id": None,
                        "created_at": now,
                    },
                })
                return

            if decision.action == "followup":
                question = decision.question or prompt.strip()
                try:
                    task = self.manager.submit_followup(thread_id, prompt.strip(), question)
                except ThreadBusyError:
                    self._send_json(409, {"error": "Wait for the current answer to finish."})
                    return
                except QueueFullError as exc:
                    self._send_json(429, {"error": str(exc)})
                    return

                self._send_json(202, {
                    "id": task.id,
                    "task_id": task.id,
                    "thread_id": thread_id,
                    "route": "followup",
                    "decision": "followup",
                    "task_type": "thread_followup",
                    "status": task.status,
                    "interpretation": task.intent.describe(),
                    "plan": None,
                    "notes": list(task.intent.notes),
                })
                return

            if decision.action == "crawl":
                assert decision.intent is not None
                try:
                    task = self.manager.submit(prompt.strip(), decision.intent, thread_id=thread_id)
                except ThreadBusyError:
                    self._send_json(409, {"error": "Wait for the current answer to finish."})
                    return
                except QueueFullError as exc:
                    self._send_json(429, {"error": str(exc)})
                    return

                plan_dict = decision.intent.plan.to_dict() if decision.intent.plan else None
                self._send_json(202, {
                    "id": task.id,
                    "task_id": task.id,
                    "thread_id": thread_id,
                    "route": "crawl",
                    "decision": "crawl",
                    "task_type": "website_crawl",
                    "status": task.status,
                    "interpretation": decision.intent.describe(),
                    "plan": plan_dict,
                    "notes": list(decision.intent.notes),
                })
                return

        # POST /api/tasks/<id>/cancel
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "cancel":
            task_id = parts[2]
            if not TASK_ID_RE.match(task_id):
                self._send_json(400, {"error": "invalid task id format"})
                return
            cancelled_task = self.manager.cancel(task_id)
            if cancelled_task is None:
                self._send_json(404, {"error": "task not found"})
            else:
                self._send_json(200, self.manager.view(cancelled_task))
            return

        self._send_json(404, {"error": "not found"})

    def do_DELETE(self) -> None:
        self._req_start = time.monotonic()
        client_ip = self.client_address[0]
        if not _check_rate_limit(client_ip):
            self._send_json(429, {"error": "Rate limit exceeded. Please wait a moment."})
            return

        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "threads":
            thread_id = parts[2]
            if not THREAD_ID_RE.match(thread_id):
                self._send_json(400, {"error": "invalid thread id format"})
                return
            thread = self.manager.db.get_thread(thread_id)
            if thread is None:
                self._send_json(404, {"error": "thread not found"})
                return

            # Cancel any running task in that thread first
            with self.manager._lock:
                for t in self.manager._tasks.values():
                    if t.thread_id == thread_id and t.status not in ("succeeded", "partial", "failed", "cancelled", "timed_out"):
                        t.cancel_event.set()
                        t.progress.append("Task cancelled due to thread deletion")
                        self.manager.db.update_task_progress(t.id, None, "Task cancelled due to thread deletion")

            deleted = self.manager.db.delete_thread(thread_id)
            if deleted:
                self._send_json(200, {"deleted": True})
            else:
                self._send_json(404, {"error": "thread not found"})
            return

        self._send_json(404, {"error": "not found"})

    # ----- Helpers ---------------------------------------------------------

    def _read_json(self, optional: bool = False) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": f"request body must be at most {MAX_BODY_BYTES} bytes"})
            return None
        if length <= 0:
            if optional:
                return {}
            self._send_json(400, {"error": "a JSON request body is required"})
            return None
        try:
            raw_body = self.rfile.read(length)
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "the request body is not valid JSON"})
            return None
        if not isinstance(body, dict):
            self._send_json(400, {"error": "the request body must be a JSON object"})
            return None
        return body

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _log_request(self, status: int) -> None:
        duration = round(time.monotonic() - getattr(self, "_req_start", time.monotonic()), 4)
        safe_path = redact_secrets(urlsplit(self.path).path)
        status_class = f"{status // 100}xx"
        metrics.inc("http_requests_total", method=self.command, status_class=status_class)
        log.info(
            "http_request",
            extra={
                "method": self.command,
                "path": safe_path,
                "status": status,
                "duration": duration,
            },
        )

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        self._log_request(status)

    def log_message(self, fmt: str, *args) -> None:
        return


class MAIChatServer(ThreadingHTTPServer):
    """Threading HTTP server with coordinated TaskManager lifecycle management."""

    manager: TaskManager

    def server_close(self) -> None:
        if hasattr(self, "manager") and self.manager:
            try:
                self.manager.shutdown()
            except Exception:
                log.exception("Error shutting down TaskManager during server_close")
        super().server_close()


def create_server(host: str = "127.0.0.1", port: int = 8000, db_path: str | None = None) -> MAIChatServer:
    enforce_startup_safety(host)
    httpd = MAIChatServer((host, port), ChatHandler)
    db = Database(db_path) if db_path else None
    httpd.manager = TaskManager(db=db)
    return httpd


def main() -> None:
    configure_logging()
    host = os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    httpd = create_server(host, port)
    log.info("MAI-Chat CLI Execution Engine running at http://%s:%s", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Server shutting down.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
