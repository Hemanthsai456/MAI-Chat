#!/usr/bin/env python3
"""Standalone LLM provider probe script for MAI-Chat (not part of CI).

Checks configured Groq and Gemini OpenAI-compatible endpoints, latency,
token usage, and tool/function-calling support (for Phase 5B). Never prints API keys.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_local_env_if_gitignored() -> None:
    """Read key=value pairs from gitignored .env or app/.env without overwriting os.environ."""
    for candidate in (ROOT / ".env", ROOT / "app" / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v


def _probe_provider(name: str, base: str, key: str, model: str) -> None:
    if not key:
        print(f"[{name}] not configured")
        return

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "MAI-Chat/2.0",
        "Authorization": f"Bearer {key}",
    }

    # 0. List a few available models
    try:
        m_req = urllib.request.Request(f"{base.rstrip('/')}/models", headers=headers, method="GET")
        with urllib.request.urlopen(m_req, timeout=10.0) as m_resp:
            m_data = json.loads(m_resp.read(65536).decode("utf-8"))
        ids = [m.get("id", "") for m in m_data.get("data", []) if isinstance(m, dict)]
        print(f"[{name}] models_count={len(ids)} sample={ids[:15]}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read(500).decode("utf-8", errors="replace").replace(key, "***")
        print(f"[{name}] /models HTTP {exc.code}: {err_body}")
    except Exception as exc:
        print(f"[{name}] /models error: {type(exc).__name__}")

    # 1. Tiny chat request
    t0 = time.monotonic()
    try:
        chat_req = urllib.request.Request(
            f"{base.rstrip('/')}/chat/completions",
            data=json.dumps({
                "model": model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 16,
                "temperature": 0.0,
            }).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(chat_req, timeout=15.0) as resp:
            data = json.loads(resp.read(65536).decode("utf-8"))
        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        usage = data.get("usage", {})
        print(f"[{name}] chat OK model={model} latency_ms={latency_ms} usage={usage}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read(500).decode("utf-8", errors="replace").replace(key, "***")
        print(f"[{name}] chat HTTP {exc.code} model={model}: {err_body}")
        return
    except Exception as exc:
        print(f"[{name}] chat error model={model}: {type(exc).__name__}")
        return

    # 2. Tool/function calling probe for Phase 5B
    try:
        tool_req = urllib.request.Request(
            f"{base.rstrip('/')}/chat/completions",
            data=json.dumps({
                "model": model,
                "messages": [{"role": "user", "content": "Call ping with value hello."}],
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "description": "Echo a string",
                        "parameters": {
                            "type": "object",
                            "properties": {"value": {"type": "string"}},
                            "required": ["value"],
                        },
                    },
                }],
                "tool_choice": "auto",
                "max_tokens": 64,
                "temperature": 0.0,
            }).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(tool_req, timeout=15.0) as resp:
            tdata = json.loads(resp.read(65536).decode("utf-8"))
        msg = tdata["choices"][0]["message"]
        has_tc = bool(msg.get("tool_calls"))
        print(f"[{name}] tool_calling_supported={has_tc}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read(300).decode("utf-8", errors="replace").replace(key, "***")
        print(f"[{name}] tool_calling_supported=False (HTTP {exc.code}: {err_body})")
    except Exception as exc:
        print(f"[{name}] tool_calling_supported=False ({type(exc).__name__})")


def main() -> int:
    _load_local_env_if_gitignored()
    groq_key = (os.environ.get("GROQ_API_KEY") or os.environ.get("GROQ_API") or "").strip()
    groq_base = os.environ.get("GROQ_API_BASE", "https://api.groq.com/openai/v1")
    groq_model = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b")

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API") or "").strip()
    gemini_base = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta/openai")
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

    _probe_provider("groq", groq_base, groq_key, groq_model)
    _probe_provider("gemini", gemini_base, gemini_key, gemini_model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
