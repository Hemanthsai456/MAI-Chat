"""Stateless signed anonymous session tokens and cookie helpers for MAI-Chat."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
from http.cookies import SimpleCookie

log = logging.getLogger("buildsprint.sessions")

SESSION_COOKIE_NAME = "mai_session"
SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_TOKEN_RE = re.compile(r"^([0-9a-f]{32})\.([0-9a-f]{64})$")

DEFAULT_SESSION_TTL_DAYS = 7
DEFAULT_TRUSTED_PROXY_COUNT = 0
DEFAULT_MAX_THREADS_PER_SESSION = 20
DEFAULT_MAX_ACTIVE_CRAWLS_PER_SESSION = 1
DEFAULT_MAX_CRAWLS_PER_SESSION_PER_HOUR = 10
DEFAULT_MAX_NEW_SESSIONS_PER_IP_PER_HOUR = 30


def get_session_ttl_seconds() -> int:
    raw = os.environ.get("SESSION_TTL_DAYS", str(DEFAULT_SESSION_TTL_DAYS)).strip()
    try:
        days = max(1, int(raw))
    except ValueError:
        days = DEFAULT_SESSION_TTL_DAYS
    return days * 86400


def get_trusted_proxy_count() -> int:
    raw = os.environ.get("TRUSTED_PROXY_COUNT", str(DEFAULT_TRUSTED_PROXY_COUNT)).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_TRUSTED_PROXY_COUNT


def get_max_threads_per_session() -> int:
    raw = os.environ.get("MAX_THREADS_PER_SESSION", str(DEFAULT_MAX_THREADS_PER_SESSION)).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_THREADS_PER_SESSION


def get_max_active_crawls_per_session() -> int:
    raw = os.environ.get("MAX_ACTIVE_CRAWLS_PER_SESSION", str(DEFAULT_MAX_ACTIVE_CRAWLS_PER_SESSION)).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_ACTIVE_CRAWLS_PER_SESSION


def get_max_crawls_per_session_per_hour() -> int:
    raw = os.environ.get("MAX_CRAWLS_PER_SESSION_PER_HOUR", str(DEFAULT_MAX_CRAWLS_PER_SESSION_PER_HOUR)).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_CRAWLS_PER_SESSION_PER_HOUR


def get_max_new_sessions_per_ip_per_hour() -> int:
    raw = os.environ.get(
        "MAX_NEW_SESSIONS_PER_IP_PER_HOUR",
        str(DEFAULT_MAX_NEW_SESSIONS_PER_IP_PER_HOUR),
    ).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_NEW_SESSIONS_PER_IP_PER_HOUR


def resolve_session_secret() -> bytes:
    """Return the HMAC signing key from SESSION_SECRET, or an ephemeral key with a warning."""
    raw = os.environ.get("SESSION_SECRET", "").strip()
    if raw:
        return raw.encode("utf-8")
    log.warning("SESSION_SECRET is not set; generated an ephemeral secret (sessions will reset on restart).")
    return secrets.token_bytes(32)


def generate_session_id() -> str:
    """Generate a 128-bit cryptographically random session ID."""
    return secrets.token_hex(16)


def sign_session_id(session_id: str, secret: bytes) -> str:
    """Create a signed '<session_id>.<hmac_sha256_hex>' cookie value."""
    sig = hmac.new(secret, session_id.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{session_id}.{sig}"


def verify_session_token(token: str | None, secret: bytes) -> str | None:
    """Verify a signed session token using constant-time comparison; return session_id or None."""
    if not token:
        return None
    m = _TOKEN_RE.match(token.strip())
    if not m:
        return None
    session_id, provided_sig = m.group(1), m.group(2)
    expected_sig = hmac.new(secret, session_id.encode("ascii"), hashlib.sha256).hexdigest()
    if hmac.compare_digest(provided_sig, expected_sig):
        return session_id
    return None


def extract_session_cookie(cookie_header: str | None) -> str | None:
    """Extract the raw mai_session cookie value from an HTTP Cookie header."""
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except Exception:
        return None
    morsel = cookie.get(SESSION_COOKIE_NAME)
    return morsel.value if morsel is not None else None


def build_session_cookie(token: str, max_age: int, secure: bool) -> str:
    """Format the Set-Cookie header value for mai_session."""
    parts = [
        f"{SESSION_COOKIE_NAME}={token}",
        "HttpOnly",
        "SameSite=Lax",
        "Path=/",
        f"Max-Age={max_age}",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def build_clear_session_cookie(secure: bool) -> str:
    """Format a Set-Cookie header value that clears mai_session."""
    parts = [
        f"{SESSION_COOKIE_NAME}=",
        "HttpOnly",
        "SameSite=Lax",
        "Path=/",
        "Max-Age=0",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)
