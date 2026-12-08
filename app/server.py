"""HTTP server and REST API for MAI-Chat.

Endpoints:
    GET  /                              Chat web application
    GET  /health                        Public health check (exempt from rate limit)
    GET  /metrics                       Prometheus metrics (exempt from rate limit)
    GET  /api/health                    Health check and engine status
    GET  /api/tools                     List of approved CLI tools and specifications
    GET  /api/tasks                     List persistent task history (scoped to session)
    POST /api/tasks                     Submit a new natural language task
    GET  /api/tasks/<id>                Task status, progress, 10-stage events, and result
    GET  /api/tasks/<id>/details        In-depth execution metadata, stderr tail, and plan
    POST /api/tasks/<id>/cancel         Cancel an active task
    GET  /api/tasks/<id>/export         Export result as JSON, CSV, or Markdown
    GET  /api/threads                   List conversation threads (scoped to session)
    POST /api/threads                   Create a conversation thread
    GET  /api/threads/<id>              Get thread details and messages
    POST /api/threads/<id>/messages     Send a message to a thread
    DELETE /api/threads/<id>            Delete a thread
    DELETE /api/session                 Delete current session data and clear cookie
    GET  /docs                          Interactive OpenAPI (Swagger UI) documentation
    GET  /openapi.json                  OpenAPI 3.x schema
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from .database import Database
from .intent import IntentError, parse_intent, route_thread_message
from .llm import purge_session_llm_state, purge_thread_llm_state
from .logging_config import (
    configure_logging,
    redact_secrets,
    request_id_var,
    session_ref,
)
from .metrics import metrics
from .registry import list_tools
from .runner import log_sandbox_platform_status
from .sessions import (
    SESSION_ID_RE,
    build_clear_session_cookie,
    build_session_cookie,
    extract_session_cookie,
    generate_session_id,
    get_max_new_sessions_per_ip_per_hour,
    get_max_threads_per_session,
    get_session_ttl_seconds,
    get_trusted_proxy_count,
    resolve_session_secret,
    sign_session_id,
    verify_session_token,
)
from .tasks import QueueFullError, SessionCrawlLimitError, TaskManager, ThreadBusyError
from .validation import enforce_startup_safety

log = logging.getLogger("buildsprint.server")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/logic.js": ("logic.js", "application/javascript; charset=utf-8"),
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

# Simple sliding window rate limiter per client key
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMITS: dict[str, list[float]] = {}
_STATUS_RATE_LIMITS: dict[str, list[float]] = {}
_RATE_LIMIT_CALLS = 0
_RATE_LIMIT_SWEEP_EVERY = 500
RATE_LIMIT_WINDOW_S = 60.0
RATE_LIMIT_MAX_REQUESTS = 60
STATUS_RATE_LIMIT_MAX_REQUESTS = 240
IP_BACKSTOP_MAX_REQUESTS = 300
IP_BACKSTOP_STATUS_MAX_REQUESTS = 1200

_SESSION_CREATE_LOCK = threading.Lock()
_SESSION_CREATE_LIMITS: dict[str, list[float]] = {}
_SESSION_CREATE_WINDOW_S = 3600.0
_CLEANUP_INTERVAL_S = 600.0


def _prune_bucket(bucket: dict[str, list[float]], now: float, window_s: float = RATE_LIMIT_WINDOW_S) -> None:
    for key in list(bucket.keys()):
        fresh = [t for t in bucket[key] if now - t < window_s]
        if fresh:
            bucket[key] = fresh
        else:
            del bucket[key]


def _check_rate_limit_with_retry(
    key: str,
    status_poll: bool = False,
    max_requests: int | None = None,
) -> tuple[bool, int]:
    global _RATE_LIMIT_CALLS
    now = time.time()
    bucket = _STATUS_RATE_LIMITS if status_poll else _RATE_LIMITS
    default_limit = STATUS_RATE_LIMIT_MAX_REQUESTS if status_poll else RATE_LIMIT_MAX_REQUESTS
    limit = default_limit if max_requests is None else max_requests

    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_CALLS += 1
        if _RATE_LIMIT_CALLS >= _RATE_LIMIT_SWEEP_EVERY:
            _RATE_LIMIT_CALLS = 0
            _prune_bucket(_RATE_LIMITS, now)
            _prune_bucket(_STATUS_RATE_LIMITS, now)

        history = bucket.get(key)
        if history is not None:
            fresh = [t for t in history if now - t < RATE_LIMIT_WINDOW_S]
            if fresh:
                bucket[key] = fresh
            else:
                del bucket[key]
                fresh = []
        else:
            fresh = []

        if len(fresh) >= limit:
            retry_after = max(1, int(math.ceil(RATE_LIMIT_WINDOW_S - (now - fresh[0]))))
            return False, retry_after
        fresh.append(now)
        bucket[key] = fresh
        return True, 0


def _check_rate_limit_keyed(
    key: str,
    status_poll: bool = False,
    max_requests: int | None = None,
) -> bool:
    allowed, _ = _check_rate_limit_with_retry(key, status_poll=status_poll, max_requests=max_requests)
    return allowed


def _check_rate_limit(client_ip: str, status_poll: bool = False) -> bool:
    return _check_rate_limit_keyed(client_ip, status_poll=status_poll)


def _check_session_create_limit(client_ip: str) -> bool:
    now = time.time()
    limit = get_max_new_sessions_per_ip_per_hour()
    with _SESSION_CREATE_LOCK:
        if len(_SESSION_CREATE_LIMITS) > 1000:
            _prune_bucket(_SESSION_CREATE_LIMITS, now, _SESSION_CREATE_WINDOW_S)
        history = _SESSION_CREATE_LIMITS.get(client_ip, [])
        fresh = [t for t in history if now - t < _SESSION_CREATE_WINDOW_S]
        if len(fresh) >= limit:
            _SESSION_CREATE_LIMITS[client_ip] = fresh
            return False
        fresh.append(now)
        _SESSION_CREATE_LIMITS[client_ip] = fresh
        return True


def _resolve_client_ip(request: Request) -> str:
    fallback = request.client.host if request.client else "127.0.0.1"
    trusted_count = get_trusted_proxy_count()
    if trusted_count <= 0:
        return fallback
    xff = request.headers.get("x-forwarded-for")
    if not xff:
        return fallback
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if len(parts) < trusted_count:
        return fallback
    candidate = parts[-trusted_count]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return fallback


def _resolve_scheme(request: Request) -> str:
    trusted_count = get_trusted_proxy_count()
    if trusted_count > 0:
        xfp = request.headers.get("x-forwarded-proto")
        if xfp:
            proto = xfp.split(",")[-1].strip().lower()
            if proto in ("http", "https"):
                return proto
    return request.url.scheme.lower()


def _check_csrf_origin(request: Request) -> bool:
    """Validate Origin header on state-changing /api/ requests against Host and ALLOWED_ORIGINS."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return True
    if not request.url.path.startswith("/api/"):
        return True
    origin = request.headers.get("origin")
    if not origin:
        return True

    parsed = urlsplit(origin.strip())
    origin_scheme = parsed.scheme.lower()
    origin_host = parsed.netloc.lower()
    if not origin_scheme or not origin_host:
        return False

    allowed_raw = os.environ.get("ALLOWED_ORIGINS", "")
    if allowed_raw:
        allowed = {item.strip().rstrip("/").lower() for item in allowed_raw.split(",") if item.strip()}
        if f"{origin_scheme}://{origin_host}" in allowed:
            return True

    host_header = (request.headers.get("host") or "").strip().lower()
    if not host_header or origin_host != host_header:
        return False

    # Check scheme when directly connected or when proxy explicitly supplied X-Forwarded-Proto
    trusted_count = get_trusted_proxy_count()
    if trusted_count <= 0 or request.headers.get("x-forwarded-proto"):
        if origin_scheme != _resolve_scheme(request):
            return False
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


async def _drain_request_body(
    request: Request,
    max_bytes: int = MAX_BODY_BYTES,
    timeout_s: float = 1.0,
) -> None:
    """Safely drain a small declared request body before an early rejection.

    Only drains when Content-Length is present, parses as an integer, and is
    <= max_bytes. Bounds the read by timeout_s and max_bytes and swallows any
    timeout or disconnect error so a stalled client cannot hold the connection.
    """
    raw_len = request.headers.get("Content-Length")
    if raw_len is None:
        return
    try:
        declared_len = int(raw_len)
    except ValueError:
        return
    if declared_len <= 0 or declared_len > max_bytes:
        return

    async def _consume() -> None:
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total >= max_bytes:
                break

    try:
        await asyncio.wait_for(_consume(), timeout=timeout_s)
    except Exception:
        pass


async def read_json_required(request: Request) -> dict[str, Any]:
    return await _read_json_body(request, optional=False)


async def read_json_optional(request: Request) -> dict[str, Any]:
    return await _read_json_body(request, optional=True)


def _require_session_id(request: Request) -> str:
    """Fail-closed helper: every /api/* handler must receive a valid non-empty session_id."""
    sid = getattr(request.state, "session_id", None)
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        raise RuntimeError("Missing or invalid session_id on API request")
    return sid


def _ensure_session_for_write(manager: TaskManager, session_id: str, client_ip: str) -> None:
    """Persist the session row on first write, enforcing the per-IP new-session cap."""
    ttl_s = get_session_ttl_seconds()
    now = time.time()
    if manager.db.session_exists(session_id) and not manager.db.is_session_expired(session_id, now=now):
        manager.db.touch_session(session_id, now=now, ttl_s=ttl_s)
        return
    if not _check_session_create_limit(client_ip):
        raise _BodyValidationError(429, "Too many new sessions from this IP. Please try again later.")
    manager.db.ensure_session(session_id, now=now, ttl_s=ttl_s)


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
    log_sandbox_platform_status()
    session_secret = resolve_session_secret()
    manager.db.cleanup_expired_sessions()
    cleanup_lock = threading.Lock()
    last_cleanup = [time.monotonic()]

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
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
        headers = {"Retry-After": "60"} if exc.status_code == 429 else None
        return UTF8JSONResponse({"error": exc.message}, status_code=exc.status_code, headers=headers)

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> UTF8JSONResponse:
        if exc.status_code in (404, 405) and request.method in ("POST", "DELETE"):
            await _drain_request_body(request)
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
        req_id = uuid.uuid4().hex[:16]
        rid_tok = request_id_var.set(req_id)
        try:
            return await _process_request(request, call_next, start, req_id)
        finally:
            request_id_var.reset(rid_tok)

    async def _process_request(request: Request, call_next: Any, start: float, req_id: str) -> Response:
        path = request.url.path
        client_ip = _resolve_client_ip(request)
        scheme = _resolve_scheme(request)
        request.state.client_ip = client_ip
        request.state.scheme = scheme
        request.state.request_id = req_id

        # Opportunistic expired-session cleanup at most every 10 minutes
        if path.startswith("/api/") and (start - last_cleanup[0]) >= _CLEANUP_INTERVAL_S:
            if cleanup_lock.acquire(blocking=False):
                try:
                    if (time.monotonic() - last_cleanup[0]) >= _CLEANUP_INTERVAL_S:
                        manager.db.cleanup_expired_sessions()
                        last_cleanup[0] = time.monotonic()
                finally:
                    cleanup_lock.release()

        is_api = path.startswith("/api/")
        had_valid_session = False
        new_cookie_token: str | None = None

        if is_api:
            raw_cookie = extract_session_cookie(request.headers.get("cookie"))
            session_id = verify_session_token(raw_cookie, session_secret)
            if session_id is not None and manager.db.is_session_expired(session_id):
                session_id = None

            if session_id is not None:
                had_valid_session = True
                manager.db.touch_session(session_id, ttl_s=get_session_ttl_seconds())
            else:
                session_id = generate_session_id()
                new_cookie_token = sign_session_id(session_id, session_secret)
            request.state.session_id = session_id

        # Rate limiting (exempt /health and /metrics)
        if path not in ("/health", "/metrics"):
            parts = [p for p in path.split("/") if p]
            is_status_poll = (
                request.method == "GET"
                and len(parts) == 3
                and parts[0] == "api"
                and parts[1] in ("tasks", "threads")
            )
            allowed = True
            retry_after_s = 0
            if is_api and had_valid_session:
                sid = request.state.session_id
                allowed, retry_after_s = _check_rate_limit_with_retry(
                    f"session:{sid}", status_poll=is_status_poll
                )
                if allowed:
                    backstop = IP_BACKSTOP_STATUS_MAX_REQUESTS if is_status_poll else IP_BACKSTOP_MAX_REQUESTS
                    allowed, retry_after_s = _check_rate_limit_with_retry(
                        f"ip:{client_ip}",
                        status_poll=is_status_poll,
                        max_requests=backstop,
                    )
            else:
                allowed, retry_after_s = _check_rate_limit_with_retry(client_ip, status_poll=is_status_poll)

            if not allowed:
                await _drain_request_body(request)
                resp: Response = UTF8JSONResponse(
                    {"error": "Rate limit exceeded. Please wait a moment."},
                    status_code=429,
                    headers={"Retry-After": str(retry_after_s)},
                )
                if new_cookie_token is not None:
                    resp.headers["Set-Cookie"] = build_session_cookie(
                        new_cookie_token,
                        max_age=get_session_ttl_seconds(),
                        secure=(scheme == "https"),
                    )
                resp.headers["X-Request-ID"] = req_id
                _apply_security_headers(resp, path)
                duration = round(time.monotonic() - start, 4)
                metrics.inc("http_requests_total", method=request.method, status_class="4xx")
                extra_429: dict[str, Any] = {
                    "method": request.method,
                    "path": redact_secrets(path),
                    "status": 429,
                    "duration": duration,
                    "client_ip": client_ip,
                }
                if is_api and getattr(request.state, "session_id", None):
                    extra_429["session_ref"] = session_ref(request.state.session_id)
                log.info("http_request", extra=extra_429)
                return resp

        # CSRF Origin check on state-changing /api/ requests
        if not _check_csrf_origin(request):
            await _drain_request_body(request)
            csrf_resp: Response = UTF8JSONResponse({"error": "Origin not allowed"}, status_code=403)
            if new_cookie_token is not None:
                csrf_resp.headers["Set-Cookie"] = build_session_cookie(
                    new_cookie_token,
                    max_age=get_session_ttl_seconds(),
                    secure=(scheme == "https"),
                )
            csrf_resp.headers["X-Request-ID"] = req_id
            _apply_security_headers(csrf_resp, path)
            duration = round(time.monotonic() - start, 4)
            metrics.inc("http_requests_total", method=request.method, status_class="4xx")
            log.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": redact_secrets(path),
                    "status": 403,
                    "duration": duration,
                    "client_ip": client_ip,
                },
            )
            return csrf_resp

        try:
            response: Response = await call_next(request)
        except Exception:
            log.exception("Unhandled error in request pipeline")
            response = UTF8JSONResponse({"error": "Internal server error"}, status_code=500)

        if is_api and new_cookie_token is not None and "set-cookie" not in response.headers:
            response.headers["Set-Cookie"] = build_session_cookie(
                new_cookie_token,
                max_age=get_session_ttl_seconds(),
                secure=(scheme == "https"),
            )

        response.headers["X-Request-ID"] = req_id
        _apply_security_headers(response, path)
        duration = round(time.monotonic() - start, 4)
        status_class = f"{response.status_code // 100}xx"
        metrics.inc("http_requests_total", method=request.method, status_class=status_class)
        req_extra: dict[str, Any] = {
            "method": request.method,
            "path": redact_secrets(path),
            "status": response.status_code,
            "duration": duration,
            "client_ip": client_ip,
        }
        if is_api and getattr(request.state, "session_id", None):
            req_extra["session_ref"] = session_ref(request.state.session_id)
        log.info("http_request", extra=req_extra)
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
    def prometheus_metrics(request: Request) -> Response:
        expected_token = os.environ.get("METRICS_TOKEN", "").strip()
        if expected_token:
            auth_hdr = request.headers.get("authorization") or ""
            if not auth_hdr.lower().startswith("bearer "):
                return UTF8JSONResponse({"error": "missing metrics token"}, status_code=401)
            supplied = auth_hdr[7:].strip()
            if not hmac.compare_digest(supplied, expected_token):
                return UTF8JSONResponse({"error": "invalid metrics token"}, status_code=403)
        else:
            client_ip = getattr(request.state, "client_ip", "")
            if client_ip not in ("127.0.0.1", "::1"):
                return UTF8JSONResponse({"error": "not found"}, status_code=404)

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
    def api_health(session_id: Annotated[str, Depends(_require_session_id)]) -> dict[str, Any]:
        _ = session_id
        return {
            "ok": True,
            "engine": "MAI-Chat CLI Execution Engine",
            "version": APP_VERSION,
            "tools": list_tools(),
        }

    @app.get("/api/tools")
    def api_tools(session_id: Annotated[str, Depends(_require_session_id)]) -> dict[str, Any]:
        _ = session_id
        return {"tools": list_tools()}

    @app.get("/api/tasks")
    def api_list_tasks(
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> dict[str, Any]:
        limit, offset = _parse_pagination(request)
        tasks = manager.list_history(limit, offset, session_id=session_id)
        return {"tasks": tasks, "count": len(tasks)}

    @app.get("/api/threads")
    def api_list_threads(
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> dict[str, Any]:
        limit, offset = _parse_pagination(request)
        threads = manager.db.list_threads(limit, offset, session_id=session_id)
        return {"threads": threads, "count": len(threads)}

    @app.get("/api/threads/{thread_id}")
    def api_get_thread(
        thread_id: str,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)
        thread = manager.db.get_thread(thread_id, session_id=session_id)
        if thread is None:
            return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

        messages = manager.db.list_thread_messages(thread_id, limit=200)
        active_task_id = None
        with manager._lock:
            for t in manager._tasks.values():
                if t.thread_id == thread_id and t.session_id == session_id and t.status in ("queued", "running"):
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
    def api_get_task(
        task_id: str,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id, session_id=session_id)
        if task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        return UTF8JSONResponse(manager.view(task), status_code=200)

    @app.get("/api/tasks/{task_id}/details")
    def api_get_task_details(
        task_id: str,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id, session_id=session_id)
        if task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        view_data = manager.view(task)
        exec_details = {}
        if task.result and "execution" in task.result:
            exec_details = task.result["execution"]
        view_data["execution_details"] = exec_details
        return UTF8JSONResponse(view_data, status_code=200)

    @app.get("/api/tasks/{task_id}/export")
    def api_export_task(
        task_id: str,
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> Response:
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        task = manager.get(task_id, session_id=session_id)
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
    def api_create_task(
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
        body: Annotated[dict[str, Any], Depends(read_json_required)],
    ) -> UTF8JSONResponse:
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return UTF8JSONResponse({"error": "a non-empty 'prompt' is required"}, status_code=400)
        if len(prompt) > MAX_PROMPT_CHARS:
            return UTF8JSONResponse(
                {"error": f"prompt must be {MAX_PROMPT_CHARS} characters or fewer"},
                status_code=400,
            )
        try:
            intent = parse_intent(prompt, session_id=session_id)
        except IntentError as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            log.exception("Unexpected error parsing intent")
            return UTF8JSONResponse(
                {"error": "An internal error occurred while parsing request."},
                status_code=500,
            )

        client_ip = getattr(request.state, "client_ip", "127.0.0.1")
        _ensure_session_for_write(manager, session_id, client_ip)

        try:
            task = manager.submit(prompt.strip(), intent, session_id=session_id)
        except (SessionCrawlLimitError, QueueFullError) as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "5"})

        plan_dict = intent.plan.to_dict() if intent.plan else None
        return UTF8JSONResponse(
            {
                "id": task.id,
                "status": task.status,
                "interpretation": intent.describe(),
                "plan": plan_dict,
                "planner": intent.plan.source if intent.plan else "rules",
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
    def api_create_thread(
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
        body: Annotated[dict[str, Any], Depends(read_json_optional)],
    ) -> UTF8JSONResponse:
        if manager.db.count_threads(session_id=session_id) >= get_max_threads_per_session():
            return UTF8JSONResponse(
                {"error": "Thread limit reached. Delete an old thread."},
                status_code=429,
                headers={"Retry-After": "5"},
            )
        client_ip = getattr(request.state, "client_ip", "127.0.0.1")
        _ensure_session_for_write(manager, session_id, client_ip)

        title = body.get("title", "") if isinstance(body, dict) else ""
        if not isinstance(title, str):
            title = ""
        thread_id = uuid.uuid4().hex
        now = time.time()
        manager.db.create_thread(thread_id, title[:80], now=now, session_id=session_id)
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
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
        body: Annotated[dict[str, Any], Depends(read_json_required)],
    ) -> UTF8JSONResponse:
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)

        thread = manager.db.get_thread(thread_id, session_id=session_id)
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
            decision = route_thread_message(
                prompt.strip(),
                thread["context"],
                session_id=session_id,
                thread_id=thread_id,
            )
        except IntentError as exc:
            return UTF8JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            log.exception("Unexpected error routing thread message")
            return UTF8JSONResponse(
                {"error": "An internal error occurred while routing message."},
                status_code=500,
            )

        client_ip = getattr(request.state, "client_ip", "127.0.0.1")
        _ensure_session_for_write(manager, session_id, client_ip)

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
                    "planner": decision.planner,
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
                task = manager.submit_followup(thread_id, prompt.strip(), question, session_id=session_id)
            except ThreadBusyError:
                return UTF8JSONResponse(
                    {"error": "Wait for the current answer to finish."},
                    status_code=409,
                )
            except (SessionCrawlLimitError, QueueFullError) as exc:
                return UTF8JSONResponse({"error": str(exc)}, status_code=429)

            return UTF8JSONResponse(
                {
                    "id": task.id,
                    "task_id": task.id,
                    "thread_id": thread_id,
                    "route": "followup",
                    "decision": "followup",
                    "planner": decision.planner,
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
                task = manager.submit(prompt.strip(), decision.intent, thread_id=thread_id, session_id=session_id)
            except ThreadBusyError:
                return UTF8JSONResponse(
                    {"error": "Wait for the current answer to finish."},
                    status_code=409,
                )
            except (SessionCrawlLimitError, QueueFullError) as exc:
                return UTF8JSONResponse({"error": str(exc)}, status_code=429)

            plan_dict = decision.intent.plan.to_dict() if decision.intent.plan else None
            return UTF8JSONResponse(
                {
                    "id": task.id,
                    "task_id": task.id,
                    "thread_id": thread_id,
                    "route": "crawl",
                    "decision": "crawl",
                    "planner": decision.planner,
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
    async def api_cancel_task(
        request: Request,
        task_id: str,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        await _drain_request_body(request)
        if not TASK_ID_RE.match(task_id):
            return UTF8JSONResponse({"error": "invalid task id format"}, status_code=400)
        cancelled_task = manager.cancel(task_id, session_id=session_id)
        if cancelled_task is None:
            return UTF8JSONResponse({"error": "task not found"}, status_code=404)
        return UTF8JSONResponse(manager.view(cancelled_task), status_code=200)

    @app.delete("/api/threads/{thread_id}")
    async def api_delete_thread(
        request: Request,
        thread_id: str,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        await _drain_request_body(request)
        if not THREAD_ID_RE.match(thread_id):
            return UTF8JSONResponse({"error": "invalid thread id format"}, status_code=400)
        thread = manager.db.get_thread(thread_id, session_id=session_id)
        if thread is None:
            return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

        with manager._lock:
            for t in manager._tasks.values():
                if (
                    t.thread_id == thread_id
                    and t.session_id == session_id
                    and t.status not in ("succeeded", "partial", "failed", "cancelled", "timed_out")
                ):
                    t.cancel_event.set()
                    t.progress.append("Task cancelled due to thread deletion")
                    manager.db.update_task_progress(
                        t.id,
                        None,
                        "Task cancelled due to thread deletion",
                    )

        deleted = manager.db.delete_thread(thread_id, session_id=session_id)
        if deleted:
            purge_thread_llm_state(session_id, thread_id)
            return UTF8JSONResponse({"deleted": True}, status_code=200)
        return UTF8JSONResponse({"error": "thread not found"}, status_code=404)

    @app.delete("/api/session")
    async def api_delete_session(
        request: Request,
        session_id: Annotated[str, Depends(_require_session_id)],
    ) -> UTF8JSONResponse:
        await _drain_request_body(request)
        manager.cancel_session_tasks(session_id)
        manager.db.delete_session(session_id)
        purge_session_llm_state(session_id)
        resp = UTF8JSONResponse({"deleted": True}, status_code=200)
        scheme = getattr(request.state, "scheme", "http")
        resp.headers["Set-Cookie"] = build_clear_session_cookie(secure=(scheme == "https"))
        return resp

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
