"""HTTP server and REST API for MAI-Chat.

Endpoints:
    GET  /                              Chat web application
    GET  /health                        Public health check (exempt from rate limit)
    GET  /metrics                       Prometheus metrics (exempt from rate limit)
    GET  /api/health                    Health check and engine status
    GET  /api/tools                     List of approved CLI tools and specifications
    GET  /api/tasks                     List persistent task history
    POST /api/tasks                     Submit a new natural language task
    GET  /api/tasks/<id>                Task status, progress, 10-stage events, and result
    GET  /api/tasks/<id>/details        In-depth execution metadata, stderr tail, and plan
    POST /api/tasks/<id>/cancel         Cancel an active task
    GET  /api/tasks/<id>/export         Export result as JSON, CSV, or Markdown
    GET  /api/threads                   List conversation threads
    POST /api/threads                   Create a conversation thread
    GET  /api/threads/<id>              Get thread details and messages
    POST /api/threads/<id>/messages     Send a message to a thread
    DELETE /api/threads/<id>            Delete a thread
    GET  /docs                          Interactive OpenAPI (Swagger UI) documentation
    GET  /openapi.json                  OpenAPI 3.x schema
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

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
_DOCS_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
)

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


# OpenAPI-only schema models (never used to parse/validate incoming request bodies)
class _PromptSchema(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=MAX_PROMPT_CHARS)


class _ThreadCreateSchema(BaseModel):
    title: str = Field(default="", max_length=80)


class UTF8JSONResponse(JSONResponse):
    """JSON response with explicit UTF-8 charset in Content-Type."""

    media_type = "application/json; charset=utf-8"

    def render(self, content: Any) -> bytes:
        return json.dumps(content, ensure_ascii=False).encode("utf-8")


class _BodyValidationError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


async def _read_json_body(request: Request, optional: bool = False) -> dict[str, Any]:
    raw_len = request.headers.get("Content-Length")
    if raw_len is not None:
        try:
            declared_len = int(raw_len)
        except ValueError:
            declared_len = -1
        if declared_len > MAX_BODY_BYTES:
            raise _BodyValidationError(413, f"request body must be at most {MAX_BODY_BYTES} bytes")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _BodyValidationError(413, f"request body must be at most {MAX_BODY_BYTES} bytes")
        chunks.append(chunk)

    if total <= 0:
        if optional:
            return {}
        raise _BodyValidationError(400, "a JSON request body is required")

    raw_body = b"".join(chunks)
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _BodyValidationError(400, "the request body is not valid JSON") from exc
    if not isinstance(body, dict):
        raise _BodyValidationError(400, "the request body must be a JSON object")
    return body


async def read_json_required(request: Request) -> dict[str, Any]:
    return await _read_json_body(request, optional=False)


async def read_json_optional(request: Request) -> dict[str, Any]:
    return await _read_json_body(request, optional=True)


def _parse_pagination(request: Request) -> tuple[int, int]:
    try:
        limit = int(request.query_params.get("limit", "50"))
        offset = int(request.query_params.get("offset", "0"))
    except ValueError:
        limit, offset = 50, 0
    return limit, offset


def _apply_security_headers(response: Response, path: str) -> None:
    response.headers["Cache-Control"] = "no-store"
    for name, value in SECURITY_HEADERS.items():
        if name == "Content-Security-Policy" and path in ("/docs", "/docs/oauth2-redirect"):
            response.headers[name] = _DOCS_CSP
        else:
            response.headers[name] = value


def create_app(manager: TaskManager) -> FastAPI:
    """Create a FastAPI application wired to the given TaskManager instance."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        yield
        try:
            manager.shutdown()
        except Exception:
            log.exception("Error shutting down TaskManager during app lifespan exit")

    app = FastAPI(
        title="MAI-Chat API",
        version=APP_VERSION,
        default_response_class=UTF8JSONResponse,
        redirect_slashes=False,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        lifespan=lifespan,
    )
    app.state.manager = manager

    @app.exception_handler(_BodyValidationError)
    async def _handle_body_error(_request: Request, exc: _BodyValidationError) -> UTF8JSONResponse:
        return UTF8JSONResponse({"error": exc.message}, status_code=exc.status_code)

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(_request: Request, exc: StarletteHTTPException) -> UTF8JSONResponse:
        if exc.status_code == 404:
            return UTF8JSONResponse({"error": "not found"}, status_code=404)
        if exc.status_code == 405:
            return UTF8JSONResponse({"error": "method not allowed"}, status_code=405)
        detail = exc.detail if isinstance(exc.detail, str) else "request error"
        return UTF8JSONResponse({"error": detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(_request: Request, _exc: RequestValidationError) -> UTF8JSONResponse:
        return UTF8JSONResponse({"error": "invalid request"}, status_code=400)

    @app.exception_handler(Exception)
    async def _handle_unhandled_error(_request: Request, _exc: Exception) -> UTF8JSONResponse:
        log.exception("Unhandled server exception")
        return UTF8JSONResponse({"error": "Internal server error"}, status_code=500)

    @app.middleware("http")
    async def _security_ratelimit_and_logging(request: Request, call_next: Any) -> Response:
        start = time.monotonic()
        path = request.url.path

        if path not in ("/health", "/metrics"):
            parts = [p for p in path.split("/") if p]
            is_status_poll = (
                request.method == "GET"
                and len(parts) == 3
                and parts[0] == "api"
                and parts[1] in ("tasks", "threads")
            )
            client_ip = request.client.host if request.client else "127.0.0.1"
            if not _check_rate_limit(client_ip, status_poll=is_status_poll):
                resp: Response = UTF8JSONResponse(
                    {"error": "Rate limit exceeded. Please wait a moment."},
                    status_code=429,
                )
                _apply_security_headers(resp, path)
                duration = round(time.monotonic() - start, 4)
                metrics.inc("http_requests_total", method=request.method, status_class="4xx")
                log.info(
                    "http_request",
                    extra={
                        "method": request.method,
                        "path": redact_secrets(path),
                        "status": 429,
                        "duration": duration,
                    },
                )
                return resp

        try:
            response: Response = await call_next(request)
        except Exception:
            log.exception("Unhandled error in request pipeline")
            response = UTF8JSONResponse({"error": "Internal server error"}, status_code=500)

        _apply_security_headers(response, path)
        duration = round(time.monotonic() - start, 4)
        status_class = f"{response.status_code // 100}xx"
        metrics.inc("http_requests_total", method=request.method, status_class=status_class)
        log.info(
            "http_request",
            extra={
                "method": request.method,
                "path": redact_secrets(path),
                "status": response.status_code,
                "duration": duration,
            },
        )
        return response

    @app.get("/health")
    def health() -> UTF8JSONResponse:
        try:
            db_ok = bool(manager.db.ping())
        except Exception:
            db_ok = False
        with manager._lock:
            queue_depth = manager._queue.qsize()
            workers = manager.max_workers
        status_code = 200 if db_ok else 503
        return UTF8JSONResponse(
            {
                "status": "ok" if db_ok else "degraded",
                "version": APP_VERSION,
                "workers": workers,
                "queue_depth": queue_depth,
                "db": "ok" if db_ok else "error",
            },
            status_code=status_code,
        )

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        body = metrics.render_prometheus().encode("utf-8")
        return Response(
            content=body,
            status_code=200,
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    def _make_static_handler(filename: str, content_type: str) -> Any:
        def _serve_static() -> Response:
            file_path = STATIC_DIR / filename
            if file_path.exists():
                return Response(
                    content=file_path.read_bytes(),
                    status_code=200,
                    media_type=content_type,
                )
            return UTF8JSONResponse({"error": "static file not found"}, status_code=404)

        return _serve_static

    for static_path, (static_filename, static_ct) in STATIC_ROUTES.items():
        app.add_api_route(
            static_path,
            _make_static_handler(static_filename, static_ct),
            methods=["GET"],
            include_in_schema=False,
        )

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {
            "ok": True,
            "engine": "MAI-Chat CLI Execution Engine",
            "version": APP_VERSION,
            "tools": list_tools(),
        }

    @app.get("/api/tools")
    def api_tools() -> dict[str, Any]:
        return {"tools": list_tools()}

    @app.get("/api/tasks")
    def api_list_tasks(request: Request) -> dict[str, Any]:
        limit, offset = _parse_pagination(request)
        tasks = manager.list_history(limit, offset)
        return {"tasks": tasks, "count": len(tasks)}

    @app.get("/api/threads")
    def api_list_threads(request: Request) -> dict[str, Any]:
        limit, offset = _parse_pagination(request)
        threads = manager.db.list_threads(limit, offset)
        return {"threads": threads, "count": len(threads)}

    @app.get("/api/threads/{thread_id}")
    def api_get_thread(thread_id: str) -> UTF8JSONResponse:
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)
        thread = manager.db.get_thread(thread_id)
        if thread is None:
            return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

        messages = manager.db.list_thread_messages(thread_id, limit=200)
        active_task_id = None
        with manager._lock:
            for t in manager._tasks.values():
                if t.thread_id == thread_id and t.status in ("queued", "running"):
                    active_task_id = t.id
                    break

        return UTF8JSONResponse(
            {
                "id": thread["id"],
                "title": thread["title"],
                "target_url": thread["target_url"],
                "has_crawl_memory": thread["has_crawl_memory"],
                "messages": messages,
                "active_task_id": active_task_id,
            },
            status_code=200,
        )

    @app.get("/api/tasks/{task_id}")
    def api_get_task(task_id: str) -> UTF8JSONResponse:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id)
        if task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        return UTF8JSONResponse(manager.view(task), status_code=200)

    @app.get("/api/tasks/{task_id}/details")
    def api_get_task_details(task_id: str) -> UTF8JSONResponse:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id)
        if task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        view_data = manager.view(task)
        exec_details = {}
        if task.result and "execution" in task.result:
            exec_details = task.result["execution"]
        view_data["execution_details"] = exec_details
        return UTF8JSONResponse(view_data, status_code=200)

    @app.get("/api/tasks/{task_id}/export")
    def api_export_task(task_id: str, request: Request) -> Response:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id)
        if task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        fmt = request.query_params.get("format", "json")
        content, c_type, filename = manager.export(task, fmt)
        return Response(
            content=content.encode("utf-8"),
            status_code=200,
            media_type=c_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post(
        "/api/tasks",
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": _PromptSchema.model_json_schema(),
                    }
                },
            }
        },
    )
    def api_create_task(body: Annotated[dict[str, Any], Depends(read_json_required)]) -> UTF8JSONResponse:
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return UTF8JSONResponse({"error": "a non-empty 'prompt' is required"}, status_code=400)
        if len(prompt) > MAX_PROMPT_CHARS:
            return UTF8JSONResponse(
                {"error": f"prompt must be {MAX_PROMPT_CHARS} characters or fewer"},
                status_code=400,
            )
        try:
            intent = parse_intent(prompt)
        except IntentError as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            log.exception("Unexpected error parsing intent")
            return UTF8JSONResponse(
                {"error": "An internal error occurred while parsing request."},
                status_code=500,
            )

        try:
            task = manager.submit(prompt.strip(), intent)
        except QueueFullError as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=429)

        plan_dict = intent.plan.to_dict() if intent.plan else None
        return UTF8JSONResponse(
            {
                "id": task.id,
                "status": task.status,
                "interpretation": intent.describe(),
                "plan": plan_dict,
                "notes": list(intent.notes),
            },
            status_code=202,
        )

    @app.post(
        "/api/threads",
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": _ThreadCreateSchema.model_json_schema(),
                    }
                },
            }
        },
    )
    def api_create_thread(body: Annotated[dict[str, Any], Depends(read_json_optional)]) -> UTF8JSONResponse:
        if manager.db.count_threads() >= MAX_THREADS:
            return UTF8JSONResponse(
                {"error": "Thread limit reached. Delete an old thread."},
                status_code=429,
            )
        title = body.get("title", "") if isinstance(body, dict) else ""
        if not isinstance(title, str):
            title = ""
        thread_id = uuid.uuid4().hex
        now = time.time()
        manager.db.create_thread(thread_id, title[:80], now=now)
        return UTF8JSONResponse(
            {
                "id": thread_id,
                "title": title[:80],
                "created_at": now,
            },
            status_code=201,
        )

    @app.post(
        "/api/threads/{thread_id}/messages",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": _PromptSchema.model_json_schema(),
                    }
                },
            }
        },
    )
    def api_post_thread_message(
        thread_id: str,
        body: Annotated[dict[str, Any], Depends(read_json_required)],
    ) -> UTF8JSONResponse:
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)

        thread = manager.db.get_thread(thread_id)
        if thread is None:
            return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return UTF8JSONResponse({"error": "a non-empty 'prompt' is required"}, status_code=400)
        if len(prompt) > MAX_PROMPT_CHARS:
            return UTF8JSONResponse(
                {"error": f"prompt must be {MAX_PROMPT_CHARS} characters or fewer"},
                status_code=400,
            )

        with manager._lock:
            for t in manager._tasks.values():
                if t.thread_id == thread_id and t.status in ("queued", "running"):
                    metrics.inc("thread_busy_rejections_total")
                    return UTF8JSONResponse(
                        {"error": "Wait for the current answer to finish."},
                        status_code=409,
                    )

        try:
            decision = route_thread_message(prompt.strip(), thread["context"])
        except IntentError as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            log.exception("Unexpected error routing thread message")
            return UTF8JSONResponse(
                {"error": "An internal error occurred while routing message."},
                status_code=500,
            )

        if decision.action == "needs_url":
            msg_id = uuid.uuid4().hex
            now = time.time()
            msg_text = decision.message or ""
            manager.db.add_thread_message(
                msg_id,
                thread_id,
                "assistant",
                msg_text,
                task_id=None,
                now=now,
            )
            return UTF8JSONResponse(
                {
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
                },
                status_code=200,
            )

        if decision.action == "followup":
            question = decision.question or prompt.strip()
            try:
                task = manager.submit_followup(thread_id, prompt.strip(), question)
            except ThreadBusyError:
                return UTF8JSONResponse(
                    {"error": "Wait for the current answer to finish."},
                    status_code=409,
                )
            except QueueFullError as exc:
                return UTF8JSONResponse({"error": str(exc)}, status_code=429)

            return UTF8JSONResponse(
                {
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
                },
                status_code=202,
            )

        if decision.action == "crawl":
            assert decision.intent is not None
            try:
                task = manager.submit(prompt.strip(), decision.intent, thread_id=thread_id)
            except ThreadBusyError:
                return UTF8JSONResponse(
                    {"error": "Wait for the current answer to finish."},
                    status_code=409,
                )
            except QueueFullError as exc:
                return UTF8JSONResponse({"error": str(exc)}, status_code=429)

            plan_dict = decision.intent.plan.to_dict() if decision.intent.plan else None
            return UTF8JSONResponse(
                {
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
                },
                status_code=202,
            )

        return UTF8JSONResponse({"error": "not found"}, status_code=404)

    @app.post("/api/tasks/{task_id}/cancel")
    def api_cancel_task(task_id: str) -> UTF8JSONResponse:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        cancelled_task = manager.cancel(task_id)
        if cancelled_task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        return UTF8JSONResponse(manager.view(cancelled_task), status_code=200)

    @app.delete("/api/threads/{thread_id}")
    def api_delete_thread(thread_id: str) -> UTF8JSONResponse:
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)
        thread = manager.db.get_thread(thread_id)
        if thread is None:
            return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

        with manager._lock:
            for t in manager._tasks.values():
                if t.thread_id == thread_id and t.status not in (
                    "succeeded",
                    "partial",
                    "failed",
                    "cancelled",
                    "timed_out",
                ):
                    t.cancel_event.set()
                    t.progress.append("Task cancelled due to thread deletion")
                    manager.db.update_task_progress(
                        t.id,
                        None,
                        "Task cancelled due to thread deletion",
                    )

        deleted = manager.db.delete_thread(thread_id)
        if deleted:
            return UTF8JSONResponse({"deleted": True}, status_code=200)
        return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

    return app


class MAIChatServer:
    """Uvicorn-backed HTTP server adapter with coordinated TaskManager lifecycle."""

    def __init__(
        self,
        manager: TaskManager,
        app: FastAPI,
        sock: socket.socket,
        uvicorn_server: uvicorn.Server,
    ) -> None:
        self.manager = manager
        self.app = app
        self._socket = sock
        self.server_address: tuple[str, int] = sock.getsockname()[:2]
        self._uvicorn_server = uvicorn_server
        self._stopped = threading.Event()

    def serve_forever(self) -> None:
        try:
            self._uvicorn_server.run(sockets=[self._socket])
        finally:
            self._stopped.set()

    def shutdown(self) -> None:
        self._uvicorn_server.should_exit = True
        self._stopped.wait(timeout=5.0)

    def server_close(self) -> None:
        try:
            self.manager.shutdown()
        except Exception:
            log.exception("Error shutting down TaskManager during server_close")
        try:
            self._socket.close()
        except OSError:
            pass


def create_server(host: str = "127.0.0.1", port: int = 8000, db_path: str | None = None) -> MAIChatServer:
    enforce_startup_safety(host)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.setblocking(False)
    bound_port = sock.getsockname()[1]

    db = Database(db_path) if db_path else None
    manager = TaskManager(db=db)
    app = create_app(manager)
    config = uvicorn.Config(
        app,
        host=host,
        port=bound_port,
        access_log=False,
        server_header=False,
        log_config=None,
        timeout_graceful_shutdown=3,
    )
    uvicorn_server = uvicorn.Server(config)
    return MAIChatServer(manager=manager, app=app, sock=sock, uvicorn_server=uvicorn_server)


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
