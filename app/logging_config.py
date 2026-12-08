"""Structured JSON logging configuration for MAI-Chat."""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")


def session_ref(session_id: str | None) -> str:
    """Return a short non-reversible hash prefix of session_id for safe log correlation."""
    if not session_id:
        return ""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]

_USERINFO_RE = re.compile(r"(https?://)([^:/@\s]+):([^@/\s]+)@")

_STANDARD_RECORD_ATTRS = frozenset({
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "message",
    "module",
    "msecs",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "taskName",
    "thread",
    "threadName",
})

_SECRET_ENV_KEYS = (
    "LLM_API_KEY",
    "GROQ_API_KEY",
    "GROQ_API",
    "GEMINI_API_KEY",
    "GEMINI_API",
    "INTERNAL_SIGNING_KEY",
    "SESSION_SECRET",
)
_GROQ_KEY_RE = re.compile(r"\bgsk_[A-Za-z0-9_-]{8,}\b")
_GEMINI_KEY_RE = re.compile(r"\bAIza[A-Za-z0-9_-]{8,}\b")
_GEMINI_AQ_KEY_RE = re.compile(r"\bAQ\.[A-Za-z0-9_.-]{8,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    """Redact credentials in URLs, known secret env values, and provider key shapes."""
    cleaned = _USERINFO_RE.sub(r"\1\2:***@", text)
    cleaned = _GROQ_KEY_RE.sub("gsk_***", cleaned)
    cleaned = _GEMINI_KEY_RE.sub("AIza***", cleaned)
    cleaned = _GEMINI_AQ_KEY_RE.sub("AQ.***", cleaned)
    cleaned = _BEARER_RE.sub(r"\1***", cleaned)
    for key in _SECRET_ENV_KEYS:
        val = os.environ.get(key)
        if val and len(val) >= 4 and val in cleaned:
            cleaned = cleaned.replace(val, "***")
    return cleaned


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON objects on stderr."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        payload: dict[str, Any] = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_secrets(record.getMessage()),
        }
        rid = request_id_var.get()
        if rid and "request_id" not in record.__dict__:
            payload["request_id"] = rid
        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            if key.lower() in ("authorization", "cookie", "set-cookie", "llm_api_key", "api_key"):
                payload[key] = "***"
            elif isinstance(value, str):
                payload[key] = redact_secrets(value)
            else:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> logging.Logger:
    """Configure root logger with a single JSON stderr stream handler."""
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO

    root = logging.getLogger()
    root.setLevel(level)

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(JsonFormatter())

    root.handlers.clear()
    root.addHandler(handler)
    return root
