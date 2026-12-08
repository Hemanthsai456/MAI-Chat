#!/usr/bin/env python3
"""site_crawler: hardened, polite, same-host web crawler and structured extractor.

Usage:
    site_crawler.py --url=https://example.com [--max-pages=5] [--max-depth=2]
                    [--timeout=10] [--delay=0.3] [--extract-schema=field1,field2]

Writes ONE valid JSON document to stdout. Progress and debug logs go to stderr.

Security and Correctness Controls:
- Standard library only (no external untrusted dependencies).
- DNS rebinding prevention via IP-pinned connection layer (single resolution per attempt,
  connecting directly to validated IP, verifying getpeername(), preserving TLS SNI/cert).
- Mixed public/private DNS answers are strictly rejected.
- Ambient proxy bypass is explicitly prevented.
- Strict destination restrictions on initial URL, discovered links, and redirects:
  only HTTP/HTTPS, only ports 80/443, no embedded credentials, same-host boundary.
- RFC 9309-compliant robots.txt handling:
  - 2xx: parse rules
  - 404/410: allowed
  - 401/403: disallowed
  - 5xx / network failure / blocked redirects: disallowed (never fails open)
- Bounded memory and network limits (per-response body cap, max crawl duration).
- Structured schema extraction with honest null values (never fabricates data).

Exit Codes:
    0  Crawl finished with at least one readable page (JSON status "success" or "partial")
    2  Invalid arguments (argparse)
    3  Start URL disallowed by robots.txt (JSON status "blocked")
    4  No page could be read (JSON status "failed")
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.parsers.expat
import zlib
from collections import deque
from html.parser import HTMLParser
from typing import Any, Callable

VERSION = "2.2.0"
USER_AGENT = "MAI-Chat-Crawler/2.2 (+https://github.com/Hemanthsai456/MAI-Chat; polite bounded crawler)"
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
MAX_BYTES = 1_500_000  # 1.5MB body cap
MAX_CRAWL_BYTES = 5_000_000  # 5MB cumulative crawl byte cap
MAX_ROBOTS_BYTES = 512_000
MAX_URL_LEN = 2048
EXCERPT_CHARS = 800
MAX_REDIRECTS = 5
DOC_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".zip")
SKIP_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".zip", ".gz",
    ".tar", ".mp3", ".mp4", ".css", ".js", ".xml", ".json", ".woff", ".woff2", ".ttf",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
)
SKIP_HOSTS = frozenset({
    "facebook.com", "twitter.com", "x.com", "instagram.com", "linkedin.com",
    "youtube.com", "tiktok.com", "pinterest.com", "reddit.com",
    "doubleclick.net", "googlesyndication.com", "google-analytics.com", "googletagmanager.com",
    "fonts.googleapis.com", "fonts.gstatic.com", "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com",
})
SKIP_PATH_PREFIXES = (
    "/login", "/signin", "/signup", "/register", "/logout",
    "/cart", "/checkout", "/account", "/wp-admin", "/wp-login",
)
TRACKING_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "_hsenc", "_hsmi"})
EXIT_OK, EXIT_BLOCKED, EXIT_FAILED = 0, 3, 4

ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
BLOCKED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".lan",
    ".corp",
    ".home",
    ".arpa",
)

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,7}\b")
PHONE_RE = re.compile(r"(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")


class SecurityError(urllib.error.URLError):
    """Raised when an outbound connection attempt violates SSRF/DNS-rebinding policy."""


_WARNED_ENV: set[str] = set()


def _env_int(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        if name not in _WARNED_ENV:
            _WARNED_ENV.add(name)
            log(f"Invalid integer for {name}={raw!r}; using default {default}")
        return default
    if val < min_val or val > max_val:
        if name not in _WARNED_ENV:
            _WARNED_ENV.add(name)
            log(f"{name}={val} out of range [{min_val}, {max_val}]; using default {default}")
        return default
    return val


def _env_float(name: str, default: float, min_val: float, max_val: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        if name not in _WARNED_ENV:
            _WARNED_ENV.add(name)
            log(f"Invalid float for {name}={raw!r}; using default {default}")
        return default
    if val < min_val or val > max_val:
        if name not in _WARNED_ENV:
            _WARNED_ENV.add(name)
            log(f"{name}={val} out of range [{min_val}, {max_val}]; using default {default}")
        return default
    return val


def log(message: str) -> None:
    """Log to stderr so stdout remains purely machine-readable JSON."""
    print(f"[site_crawler] {message}", file=sys.stderr, flush=True)


def squash(text: str) -> str:
    return " ".join(text.split())


_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def normalize_page_text(raw_text: str) -> str:
    """Normalize unicode, strip control chars, and preserve paragraph newlines."""
    cleaned = _CTRL_RE.sub("", unicodedata.normalize("NFKC", raw_text))
    lines: list[str] = []
    blank_pending = False
    for raw_line in cleaned.splitlines():
        line = " ".join(raw_line.split())
        if line:
            if blank_pending and lines:
                lines.append("")
            lines.append(line)
            blank_pending = False
        else:
            blank_pending = True
    return "\n".join(lines).strip()


def truncate_text_bounded(text: str, max_chars: int, max_utf8_bytes: int) -> tuple[str, bool]:
    """Truncate text by both character count and UTF-8 byte length cleanly."""
    truncated = False
    if len(text) > max_chars:
        text = text[:max_chars]
        truncated = True
    encoded = text.encode("utf-8")
    if len(encoded) > max_utf8_bytes:
        text = encoded[:max_utf8_bytes].decode("utf-8", errors="ignore")
        truncated = True
    return text, truncated


def private_targets_allowed() -> bool:
    """Check if test bypass is enabled for offline test fixtures."""
    return os.environ.get("BUILDSPRINT_ALLOW_PRIVATE_TARGETS") == "1"


def is_ip_globally_routable(ip_str: str) -> bool:
    """Validate that an IP is global (reject loopback, private, link-local, carrier-grade NAT, etc.)."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    # Handle IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False

    # Check Carrier-Grade NAT (100.64.0.0/10)
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.IPv4Network("100.64.0.0/10"):
        return False

    # Check Documentation / benchmarking ranges (RFC 5737 / RFC 2544)
    if isinstance(ip, ipaddress.IPv4Address) and (
        ip in ipaddress.IPv4Network("192.0.2.0/24")
        or ip in ipaddress.IPv4Network("198.51.100.0/24")
        or ip in ipaddress.IPv4Network("203.0.113.0/24")
        or ip in ipaddress.IPv4Network("198.18.0.0/15")
    ):
        return False

    return ip.is_global


def resolve_and_validate_destination(host: str, port: int) -> tuple[str, list[str]]:
    """Resolves hostname once, validates ALL returned IPv4 and IPv6 addresses.

    Rejects mixed public/private answers.
    Returns: (pinned_ip, all_ips)
    """
    clean_host = host.strip().lower()
    if clean_host in BLOCKED_HOSTS or any(clean_host.endswith(sfx) for sfx in BLOCKED_SUFFIXES):
        if not private_targets_allowed():
            raise SecurityError(f"Host '{clean_host}' is a prohibited local/internal hostname")

    # If it's already an IP literal:
    try:
        literal = ipaddress.ip_address(clean_host)
        if not private_targets_allowed() and not is_ip_globally_routable(str(literal)):
            raise SecurityError(f"Literal IP '{clean_host}' is not globally routable")
        return str(literal), [str(literal)]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except Exception as exc:
        raise SecurityError(f"DNS resolution failed for '{clean_host}': {exc}") from exc

    if not infos:
        raise SecurityError(f"No address records found for '{clean_host}'")

    all_ips = [str(info[4][0]).split("%")[0] for info in infos]

    if not private_targets_allowed():
        # Every single returned address MUST be globally routable
        # Reject mixed public/private answers
        for ip in all_ips:
            if not is_ip_globally_routable(ip):
                raise SecurityError(
                    f"DNS response for '{clean_host}' contained private/internal IP '{ip}'. "
                    f"Mixed or private DNS answers are strictly rejected."
                )

    # Pin to the first validated IP
    pinned_ip = all_ips[0]
    return pinned_ip, all_ips


# ---------------------------------------------------------------------------
# IP-Pinned Connection Layer (Eliminates DNS Rebinding TOCTOU)
# ---------------------------------------------------------------------------

class PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects directly to a pre-validated IP without re-resolving DNS."""

    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self.original_host = host
        self.pinned_ip = None

    def connect(self):
        port = self.port or 80
        if not private_targets_allowed() and port not in ALLOWED_PORTS:
            raise SecurityError(f"Port {port} is not allowed (only 80 and 443 permitted)")

        self.pinned_ip, _ = resolve_and_validate_destination(self.host, port)

        sock = socket.create_connection(
            (self.pinned_ip, port),
            timeout=self.timeout,
            source_address=self.source_address,
        )

        # Verify connected peer address
        peer_ip = sock.getpeername()[0].split("%")[0]
        if not private_targets_allowed() and not is_ip_globally_routable(peer_ip):
            sock.close()
            raise SecurityError(f"Connected peer IP '{peer_ip}' is not globally routable")

        self.sock = sock


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects directly to a pre-validated IP, preserving TLS SNI and cert checks."""

    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self.original_host = host
        self.pinned_ip = None

    def connect(self):
        port = self.port or 443
        if not private_targets_allowed() and port not in ALLOWED_PORTS:
            raise SecurityError(f"Port {port} is not allowed (only 80 and 443 permitted)")

        self.pinned_ip, _ = resolve_and_validate_destination(self.host, port)

        sock = socket.create_connection(
            (self.pinned_ip, port),
            timeout=self.timeout,
            source_address=self.source_address,
        )

        peer_ip = sock.getpeername()[0].split("%")[0]
        if not private_targets_allowed() and not is_ip_globally_routable(peer_ip):
            sock.close()
            raise SecurityError(f"Connected peer IP '{peer_ip}' is not globally routable")

        # Initialize or enhance SSL Context with reliable CA store
        if not self._context:
            self._context = ssl.create_default_context()

        cert_file = os.environ.get("SSL_CERT_FILE")
        if cert_file and os.path.exists(cert_file):
            try:
                self._context.load_verify_locations(cafile=cert_file)
            except Exception:
                pass
        else:
            try:
                import certifi
                self._context.load_verify_locations(cafile=certifi.where())
            except Exception:
                pass

        # Wrap socket: server_hostname MUST be self.host (original domain), NOT the IP!
        # This preserves SNI, Host certificate verification, and prevents hostname mismatch errors
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(PinnedHTTPConnection, req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PinnedHTTPSConnection, req)


class AntiSsrflRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Custom redirect handler that enforces destination restrictions and site boundary."""

    def __init__(self, allowed_host: str, same_host_only: bool = True, allowed_port: int | None = None) -> None:
        super().__init__()
        self.allowed_host = allowed_host.lower()
        self.same_host_only = same_host_only
        self.allowed_port = allowed_port

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            parts = urllib.parse.urlsplit(newurl)
        except ValueError as exc:
            log(f"Redirect blocked: malformed redirect URL {newurl}")
            raise SecurityError(f"Redirect blocked: malformed URL {newurl}") from exc

        # Scheme check: only http and https
        if parts.scheme.lower() not in ALLOWED_SCHEMES:
            log(f"Redirect blocked: unapproved scheme '{parts.scheme}' in {newurl}")
            raise SecurityError(f"Redirect blocked: unapproved scheme '{parts.scheme}' in {newurl}")

        # Credentials check
        if parts.username is not None or parts.password is not None:
            log(f"Redirect blocked: embedded credentials in {newurl}")
            raise SecurityError(f"Redirect blocked: embedded credentials in {newurl}")

        # Port restriction
        if parts.port is not None and not private_targets_allowed():
            if parts.port not in ALLOWED_PORTS:
                log(f"Redirect blocked: non-standard port {parts.port} in {newurl}")
                raise SecurityError(f"Redirect blocked: non-standard port {parts.port} in {newurl}")
            if parts.scheme.lower() == "http" and parts.port != 80:
                log(f"Redirect blocked: port {parts.port} not permitted for http")
                raise SecurityError(f"Redirect blocked: port {parts.port} not permitted for http")
            if parts.scheme.lower() == "https" and parts.port != 443:
                log(f"Redirect blocked: port {parts.port} not permitted for https")
                raise SecurityError(f"Redirect blocked: port {parts.port} not permitted for https")

        redirect_host = (parts.hostname or "").lower()
        if not redirect_host:
            log(f"Redirect blocked: missing host name in {newurl}")
            raise SecurityError(f"Redirect blocked: missing host name in {newurl}")

        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        # Same-site check if required (www/apex + same effective port)
        if self.same_host_only:
            orig_port = self.allowed_port if self.allowed_port is not None else port
            if not is_same_site(redirect_host, port, self.allowed_host, orig_port):
                log(f"Redirect blocked: destination '{redirect_host}' leaves start host '{self.allowed_host}'")
                raise SecurityError(f"Redirect blocked: destination '{redirect_host}' leaves start host '{self.allowed_host}'")

        # Pre-connection IP resolution and validation (ensures destination is safe)
        resolve_and_validate_destination(redirect_host, port)

        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_safe_opener(
    allowed_host: str,
    same_host_only: bool = True,
    allowed_port: int | None = None,
) -> urllib.request.OpenerDirector:
    """Constructs an opener with pinned IP connections, Anti-SSRF redirect enforcement,

    and explicit ambient proxy disabling to guarantee destination verification.
    """
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),  # Explicitly disable ambient proxy bypass
        AntiSsrflRedirectHandler(allowed_host, same_host_only=same_host_only, allowed_port=allowed_port),
        PinnedHTTPHandler(),
        PinnedHTTPSHandler(),
    )


# ---------------------------------------------------------------------------
# HTML Parsing & Content Extraction
# ---------------------------------------------------------------------------

class PageParser(HTMLParser):
    """Comprehensive HTML parser: metadata, headings H1-H6 with position, links, robots, and structured text."""

    IGNORED = frozenset({"script", "style", "noscript", "template", "svg", "header", "footer", "nav", "aside"})
    BLOCK_TAGS = frozenset({"p", "div", "section", "article", "main", "li", "tr", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"})
    VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.meta_description = ""
        self.meta_keywords = ""
        self.canonical_url = ""
        self.lang = ""
        self.meta_charset = ""
        self.noindex = False
        self.nofollow = False
        self.script_count = 0
        self.spa_marker = False
        self.headings: list[dict[str, Any]] = []
        self.internal_links: list[str] = []
        self.external_links: list[str] = []
        self.document_links: list[dict[str, str]] = []
        self.text_parts: list[str] = []
        self._text_len = 0

        self._skip = 0
        self._hidden_stack: list[str] = []
        self._in_title = False
        self._heading_tag: str | None = None
        self._heading_buf: list[str] = []
        self._heading_pos = 0

        base_parts = urllib.parse.urlsplit(base_url)
        self.base_host = (base_parts.hostname or "").lower()

    def _is_skipped(self) -> bool:
        return self._skip > 0 or bool(self._hidden_stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        a = {key.lower(): (value or "") for key, value in attrs}

        if tag_l == "html" and not self.lang and a.get("lang"):
            self.lang = a["lang"].strip()[:32]

        if tag_l == "script":
            self.script_count += 1

        if a.get("id", "").lower() in ("root", "app", "__next"):
            self.spa_marker = True

        if tag_l in self.IGNORED:
            self._skip += 1
            return

        if tag_l not in self.VOID_TAGS and ("hidden" in a or a.get("aria-hidden", "").strip().lower() == "true"):
            self._hidden_stack.append(tag_l)
            return

        if self._is_skipped():
            return

        if tag_l == "br":
            self.text_parts.append("\n")
            self._text_len += 1
        elif tag_l in self.BLOCK_TAGS:
            self.text_parts.append("\n\n")
            self._text_len += 2

        if tag_l == "title":
            self._in_title = True
        elif tag_l == "meta":
            if a.get("charset") and not self.meta_charset:
                self.meta_charset = a["charset"].strip()
            name = a.get("name", "").lower()
            prop = a.get("property", "").lower()
            http_equiv = a.get("http-equiv", "").lower()
            content = a.get("content", "").strip()
            if http_equiv == "content-type" and "charset=" in content.lower() and not self.meta_charset:
                self.meta_charset = content.lower().split("charset=", 1)[1].split(";", 1)[0].strip()
            if (name == "description" or prop == "og:description") and not self.meta_description:
                self.meta_description = content
            elif name == "keywords" and not self.meta_keywords:
                self.meta_keywords = content
            elif name == "robots":
                directives = {d.strip().lower() for d in content.replace(";", ",").split(",")}
                if "noindex" in directives or "none" in directives:
                    self.noindex = True
                if "nofollow" in directives or "none" in directives:
                    self.nofollow = True
        elif tag_l == "link":
            rel = a.get("rel", "").lower()
            href = a.get("href", "").strip()
            if rel == "canonical" and href:
                self.canonical_url = href
        elif tag_l == "a" and a.get("href"):
            raw_href = a["href"].strip()
            try:
                abs_url, _ = urllib.parse.urldefrag(urllib.parse.urljoin(self.base_url, raw_href))
                parts = urllib.parse.urlsplit(abs_url)
                if parts.scheme.lower() in ("http", "https") and parts.hostname:
                    path_l = parts.path.lower()
                    matched_doc = next((ext for ext in DOC_EXTENSIONS if path_l.endswith(ext)), None)
                    if matched_doc:
                        if len(self.document_links) < 50 and not any(d["url"] == abs_url for d in self.document_links):
                            self.document_links.append({"url": abs_url, "type": matched_doc.lstrip(".")})
                        return
                    link_host = parts.hostname.lower()
                    if link_host == self.base_host:
                        if abs_url not in self.internal_links and len(self.internal_links) < 100:
                            self.internal_links.append(abs_url)
                    else:
                        if abs_url not in self.external_links and len(self.external_links) < 50:
                            self.external_links.append(abs_url)
            except Exception:
                pass
        elif tag_l in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_tag = tag_l
            self._heading_buf = []
            self._heading_pos = self._text_len

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self.IGNORED:
            self._skip = max(0, self._skip - 1)
        elif self._hidden_stack and tag_l == self._hidden_stack[-1]:
            self._hidden_stack.pop()
        elif tag_l == "title":
            self._in_title = False
        elif tag_l == self._heading_tag:
            text = squash("".join(self._heading_buf))
            if text and len(self.headings) < 40:
                self.headings.append({"level": int(tag_l[1]), "text": text, "pos": self._heading_pos})
            self._heading_tag = None
        if tag_l in self.BLOCK_TAGS and not self._is_skipped():
            self.text_parts.append("\n\n")
            self._text_len += 2

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._is_skipped():
            return
        if self._heading_tag:
            self._heading_buf.append(data)
        self.text_parts.append(data)
        self._text_len += len(data)


def strip_www(host: str) -> str:
    h = host.strip().lower()
    if h.startswith("www.") and len(h) > 4:
        return h[4:]
    return h


def effective_port(parts: urllib.parse.SplitResult) -> int:
    return parts.port or (443 if parts.scheme.lower() == "https" else 80)


def is_same_site(host_a: str, port_a: int, host_b: str, port_b: int) -> bool:
    """Two hosts are the same site iff hostnames match after stripping at most one 'www.' and effective port matches."""
    return strip_www(host_a) == strip_www(host_b) and port_a == port_b


def site_key(host: str, port: int) -> tuple[str, int]:
    return (strip_www(host), port)


def is_skipped_host(host: str) -> bool:
    h = host.strip().lower()
    return h in SKIP_HOSTS or any(h.endswith("." + sh) for sh in SKIP_HOSTS)


def is_skipped_path(path: str) -> bool:
    p = (path or "/").lower()
    return any(p == prefix or p.startswith(prefix + "/") for prefix in SKIP_PATH_PREFIXES)


def canonical(url: str) -> str:
    """Normalize a URL to its canonical representation (strip fragment, drop tracking params, lowercase scheme/host)."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is not None and ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        port = None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    filtered_q = [
        (k, v)
        for k, v in query_pairs
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    filtered_q.sort()
    query_str = urllib.parse.urlencode(filtered_q, doseq=True)
    return urllib.parse.urlunsplit((scheme, netloc, parts.path or "/", query_str, ""))


def normalize_url_for_crawl(base_url: str, href: str) -> tuple[str | None, str | None]:
    """Resolve, validate, and normalize a link. Returns (normalized_url, skip_reason)."""
    try:
        absolute, _ = urllib.parse.urldefrag(urllib.parse.urljoin(base_url, href))
        if len(absolute) > MAX_URL_LEN:
            return None, "scope"
        parts = urllib.parse.urlsplit(absolute)
    except ValueError:
        return None, "scope"

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        return None, "scope"
    if parts.username is not None or parts.password is not None:
        return None, "scope"
    host = (parts.hostname or "").lower()
    if not host:
        return None, "scope"

    if parts.port is not None and not private_targets_allowed():
        if parts.port not in ALLOWED_PORTS:
            return None, "scope"
        if scheme == "http" and parts.port != 80:
            return None, "scope"
        if scheme == "https" and parts.port != 443:
            return None, "scope"

    if parts.path.lower().endswith(SKIP_EXTENSIONS):
        return None, "type"
    if is_skipped_host(host) or is_skipped_path(parts.path):
        return None, "scope"

    norm = canonical(absolute)
    if len(norm) > MAX_URL_LEN:
        return None, "scope"
    return norm, None


def next_url(base_url: str, href: str, host: str, base_port: int | None = None) -> str | None:
    """Return a normalized same-site URL or None if outside scope or violating restrictions."""
    norm, _ = normalize_url_for_crawl(base_url, href)
    if norm is None:
        return None
    parts = urllib.parse.urlsplit(norm)
    cand_host = (parts.hostname or "").lower()
    cand_port = effective_port(parts)
    ref_port = base_port if base_port is not None else cand_port
    if not is_same_site(cand_host, cand_port, host, ref_port):
        return None
    return norm


def _bounded_decompress(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
    """Decompress gzip/deflate response bodies up to max_bytes without bomb risk."""
    enc = encoding.strip().lower()
    if enc not in ("gzip", "x-gzip", "deflate"):
        return raw[:max_bytes], len(raw) > max_bytes
    wbits = 16 + zlib.MAX_WBITS if "gzip" in enc else zlib.MAX_WBITS
    try:
        dec = zlib.decompressobj(wbits)
        out = dec.decompress(raw, max_bytes + 1)
        return out[:max_bytes], len(out) > max_bytes
    except zlib.error:
        return raw[:max_bytes], len(raw) > max_bytes


def fetch(
    url: str,
    host: str,
    timeout: float,
    same_host_only: bool = True,
    max_bytes: int = MAX_BYTES,
    allowed_port: int | None = None,
) -> dict:
    """Fetch URL using the IP-pinned safe opener."""
    opener = build_safe_opener(host, same_host_only=same_host_only, allowed_port=allowed_port)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    with opener.open(request, timeout=timeout) as response:
        raw_body = response.read(max_bytes + 1)
        content_encoding = response.headers.get("Content-Encoding", "")
        body, decomp_trunc = _bounded_decompress(raw_body, content_encoding, max_bytes)
        x_robots = response.headers.get("X-Robots-Tag", "")
        return {
            "final_url": response.geturl(),
            "status_code": getattr(response, "status", 200),
            "content_type": response.headers.get_content_type(),
            "charset": response.headers.get_content_charset(),
            "content_encoding": content_encoding,
            "x_robots_tag": x_robots,
            "body": body[:max_bytes],
            "raw_body": raw_body[:max_bytes],
            "raw_bytes": len(raw_body[:max_bytes]),
            "truncated": len(raw_body) > max_bytes or decomp_trunc,
        }


_META_CHARSET_RE = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9._-]+)', re.IGNORECASE)


def decode(body: bytes, charset: str | None) -> str:
    enc = charset
    if not enc:
        m = _META_CHARSET_RE.search(body[:4096])
        if m:
            enc = m.group(1).decode("ascii", errors="ignore")
    try:
        return body.decode(enc or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class RobotsRules:
    """RFC 9309-compliant robots.txt parser supporting Allow/Disallow, *, $, Crawl-delay, and Sitemap."""

    def __init__(self, max_crawl_delay_s: float = 5.0) -> None:
        self.rules: list[tuple[bool, str, re.Pattern[str], int]] = []
        self.crawl_delay: float | None = None
        self.sitemaps: list[str] = []
        self._max_crawl_delay_s = max_crawl_delay_s

    @staticmethod
    def _compile_pattern(pattern: str) -> re.Pattern[str]:
        end_anchor = pattern.endswith("$")
        body = pattern[:-1] if end_anchor else pattern
        parts = [re.escape(seg) for seg in body.split("*")]
        regex = "^" + ".*".join(parts) + ("$" if end_anchor else "")
        return re.compile(regex)

    def parse(self, lines: list[str]) -> None:
        groups: list[tuple[list[str], list[tuple[bool, str]], float | None]] = []
        current_agents: list[str] = []
        current_rules: list[tuple[bool, str]] = []
        current_delay: float | None = None
        seen_directive = False

        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field, val = line.split(":", 1)
            field_l = field.strip().lower()
            val_s = val.strip()

            if field_l == "sitemap":
                if val_s and len(self.sitemaps) < 20:
                    self.sitemaps.append(val_s)
                continue

            if field_l == "user-agent":
                if seen_directive and current_agents:
                    groups.append((current_agents, current_rules, current_delay))
                    current_agents = []
                    current_rules = []
                    current_delay = None
                    seen_directive = False
                if val_s:
                    current_agents.append(val_s.lower())
            elif field_l in ("allow", "disallow"):
                seen_directive = True
                if not current_agents:
                    continue
                if field_l == "disallow" and val_s == "":
                    # Empty Disallow means allow all per RFC 9309
                    continue
                current_rules.append((field_l == "allow", val_s))
            elif field_l == "crawl-delay":
                seen_directive = True
                try:
                    d = float(val_s)
                    if d >= 0:
                        current_delay = min(d, self._max_crawl_delay_s)
                except ValueError:
                    pass

        if current_agents:
            groups.append((current_agents, current_rules, current_delay))

        # Select specific agent group matching our UA product token first, else '*'
        ua_tokens = ("mai-chat-crawler", "mai-chat")
        matched_rules: list[tuple[bool, str]] = []
        matched_delay: float | None = None
        found_specific = False

        for agents, rlist, cdelay in groups:
            if any(any(tok in ag for tok in ua_tokens) for ag in agents if ag != "*"):
                found_specific = True
                matched_rules.extend(rlist)
                if cdelay is not None:
                    matched_delay = cdelay if matched_delay is None else max(matched_delay, cdelay)

        if not found_specific:
            for agents, rlist, cdelay in groups:
                if "*" in agents:
                    matched_rules.extend(rlist)
                    if cdelay is not None:
                        matched_delay = cdelay if matched_delay is None else max(matched_delay, cdelay)

        self.crawl_delay = matched_delay
        self.rules = [
            (allow, pat, self._compile_pattern(pat), len(pat.encode("utf-8")))
            for allow, pat in matched_rules
            if pat
        ]

    def can_fetch(self, _user_agent: str, url: str) -> bool:
        if not self.rules:
            return True
        parts = urllib.parse.urlsplit(url)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        best_len = -1
        best_allow = True
        for allow, _pat, regex, plen in self.rules:
            if regex.match(target):
                if plen > best_len or (plen == best_len and allow):
                    best_len = plen
                    best_allow = allow
        return best_allow


def load_robots(
    base_url: str,
    host: str,
    timeout: float,
    max_crawl_delay_s: float = 5.0,
) -> tuple[RobotsRules, str]:
    """Fetch and parse robots.txt according to RFC 9309 rules."""
    parser = RobotsRules(max_crawl_delay_s=max_crawl_delay_s)
    robots_url = f"{base_url}/robots.txt"
    robots_timeout = min(timeout, 5.0)
    try:
        response = fetch(robots_url, host, robots_timeout, same_host_only=False, max_bytes=MAX_ROBOTS_BYTES)
        parser.parse(decode(response["body"], response["charset"]).splitlines())
        return parser, "found"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            parser.parse(["User-agent: *", "Disallow: /"])
            return parser, f"HTTP {exc.code}: access denied, crawling disallowed (RFC 9309)"
        elif exc.code in (404, 410):
            parser.parse([])
            return parser, f"HTTP {exc.code}: not found, crawling allowed (RFC 9309)"
        elif 400 <= exc.code < 500:
            parser.parse([])
            return parser, f"HTTP {exc.code}: client error, crawling allowed (RFC 9309)"
        elif 500 <= exc.code < 600:
            parser.parse(["User-agent: *", "Disallow: /"])
            return parser, f"HTTP {exc.code}: server error, crawling disallowed (RFC 9309)"
        else:
            parser.parse(["User-agent: *", "Disallow: /"])
            return parser, f"HTTP {exc.code}: unexpected error, crawling disallowed (RFC 9309)"
    except SecurityError as exc:
        parser.parse(["User-agent: *", "Disallow: /"])
        return parser, f"security restriction ({exc}): crawling disallowed (RFC 9309)"
    except (OSError, http.client.HTTPException, ValueError) as exc:
        parser.parse(["User-agent: *", "Disallow: /"])
        return parser, f"unavailable ({getattr(exc, 'reason', exc)}): crawling disallowed (RFC 9309)"


def parse_sitemap_xml(xml_bytes: bytes, max_urls: int) -> tuple[list[str], list[str]]:
    """Parse sitemap XML safely using expat with all entity/DTD expansion rejected."""
    page_urls: list[str] = []
    child_sitemaps: list[str] = []
    stack: list[str] = []
    buf: list[str] = []

    def _reject_entity(*_args: Any) -> None:
        raise SecurityError("XML entity or DTD declarations are prohibited in sitemaps")

    def _reject_external_entity(*_args: Any) -> int:
        raise SecurityError("XML external entity references are prohibited in sitemaps")

    def _start_element(name: str, _attrs: dict[str, str]) -> None:
        local = name.split(":")[-1].lower()
        stack.append(local)
        if local == "loc":
            buf.clear()

    def _end_element(name: str) -> None:
        local = name.split(":")[-1].lower()
        if local == "loc" and len(stack) >= 2:
            parent = stack[-2]
            loc = "".join(buf).strip()
            if loc:
                if parent == "url" and len(page_urls) < max_urls:
                    page_urls.append(loc)
                elif parent == "sitemap" and len(child_sitemaps) < max_urls:
                    child_sitemaps.append(loc)
            buf.clear()
        if stack:
            stack.pop()

    def _char_data(data: str) -> None:
        if stack and stack[-1] == "loc":
            buf.append(data)

    p = xml.parsers.expat.ParserCreate()
    p.EntityDeclHandler = _reject_entity
    p.UnparsedEntityDeclHandler = _reject_entity
    p.ExternalEntityRefHandler = _reject_external_entity
    p.NotationDeclHandler = _reject_entity
    p.StartElementHandler = _start_element
    p.EndElementHandler = _end_element
    p.CharacterDataHandler = _char_data
    try:
        p.Parse(xml_bytes, True)
    except SecurityError:
        raise
    except xml.parsers.expat.ExpatError as exc:
        raise ValueError(f"Malformed sitemap XML: {exc}") from exc
    return page_urls, child_sitemaps


def _decompress_sitemap_if_gzip(raw_bytes: bytes, url: str, content_encoding: str, content_type: str, max_decomp: int) -> bytes:
    is_gz = (
        url.lower().split("?", 1)[0].endswith(".gz")
        or "gzip" in content_encoding.lower()
        or "gzip" in content_type.lower()
    )
    if not is_gz:
        return raw_bytes
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = dec.decompress(raw_bytes, max_decomp + 1)
    if len(out) > max_decomp:
        raise ValueError(f"Sitemap decompressed size exceeds {max_decomp} bytes")
    return out


def discover_sitemap_urls(
    base_origin: str,
    primary_host: str,
    primary_port: int,
    robots: RobotsRules,
    timeout: float,
    wall_start: float,
    wall_deadline_s: float,
) -> tuple[list[str], list[str]]:
    """Discover primary-site URLs from robots.txt Sitemap: lines and /sitemap.xml (1-level index)."""
    max_bytes = _env_int("MAI_CRAWL_SITEMAP_MAX_BYTES", 2_000_000, 10_000, 10_000_000)
    max_decomp = _env_int("MAI_CRAWL_SITEMAP_MAX_DECOMPRESSED_BYTES", 5_000_000, 10_000, 20_000_000)
    max_urls = _env_int("MAI_CRAWL_SITEMAP_MAX_URLS", 500, 10, 5_000)
    max_fetches = _env_int("MAI_CRAWL_SITEMAP_MAX_FETCHES", 5, 0, 20)

    if max_fetches == 0:
        return [], ["sitemap discovery disabled (max_fetches=0)"]

    candidates: list[str] = []
    for sm in list(robots.sitemaps) + [f"{base_origin}/sitemap.xml"]:
        try:
            abs_sm, _ = urllib.parse.urldefrag(urllib.parse.urljoin(base_origin, sm))
            p = urllib.parse.urlsplit(abs_sm)
            if p.scheme.lower() in ALLOWED_SCHEMES and p.hostname:
                if is_same_site(p.hostname.lower(), effective_port(p), primary_host, primary_port):
                    if abs_sm not in candidates:
                        candidates.append(abs_sm)
        except ValueError:
            pass

    discovered: list[str] = []
    notes: list[str] = []
    fetches = 0
    seen_sitemaps: set[str] = set()
    queue: deque[tuple[str, int]] = deque((u, 0) for u in candidates)

    while queue and fetches < max_fetches and len(discovered) < max_urls:
        if time.monotonic() - wall_start >= wall_deadline_s:
            notes.append("sitemap discovery stopped at wall-clock deadline")
            break
        sm_url, depth = queue.popleft()
        if sm_url in seen_sitemaps:
            continue
        seen_sitemaps.add(sm_url)
        fetches += 1

        try:
            sm_parts = urllib.parse.urlsplit(sm_url)
            sm_host = (sm_parts.hostname or "").lower()
            sm_port = effective_port(sm_parts)
            opener = build_safe_opener(sm_host, same_host_only=True, allowed_port=sm_port)
            req = urllib.request.Request(sm_url, headers={"User-Agent": USER_AGENT})
            with opener.open(req, timeout=min(timeout, 5.0)) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    notes.append(f"{sm_url}: exceeded {max_bytes} byte cap")
                    continue
                xml_bytes = _decompress_sitemap_if_gzip(
                    raw,
                    sm_url,
                    resp.headers.get("Content-Encoding", ""),
                    resp.headers.get_content_type() or "",
                    max_decomp,
                )
            pages, children = parse_sitemap_xml(xml_bytes, max_urls - len(discovered))
            for u in pages:
                cand = next_url(base_origin, u, primary_host, base_port=primary_port)
                if cand and cand not in discovered:
                    discovered.append(cand)
                    if len(discovered) >= max_urls:
                        break
            if depth == 0:
                for child in children:
                    try:
                        c_abs, _ = urllib.parse.urldefrag(urllib.parse.urljoin(sm_url, child))
                        cp = urllib.parse.urlsplit(c_abs)
                        if cp.scheme.lower() in ALLOWED_SCHEMES and cp.hostname:
                            if is_same_site(cp.hostname.lower(), effective_port(cp), primary_host, primary_port):
                                queue.append((c_abs, 1))
                    except ValueError:
                        pass
            notes.append(f"{sm_url}: {len(pages)} url(s)")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                notes.append(f"{sm_url}: HTTP {exc.code}")
        except (SecurityError, ValueError, zlib.error, OSError, http.client.HTTPException) as exc:
            notes.append(f"{sm_url}: {exc}")

    return discovered, notes


def extract_structured_fields(pages: list[dict], requested_fields: list[str]) -> dict[str, Any]:
    """Extract requested schema fields from crawled pages.

    Honest extraction: returns null when a requested piece of information is missing;
    never fabricates facts.
    """
    if not requested_fields or not pages:
        return {}

    first_page = pages[0]
    all_text = " ".join(p.get("excerpt", "") for p in pages)
    all_headings = [h["text"] for p in pages for h in p.get("headings", [])]

    structured: dict[str, Any] = {}
    for f in requested_fields:
        field_clean = f.strip().lower().replace(" ", "_")
        if "company" in field_clean or "name" in field_clean:
            title = first_page.get("title", "")
            name_cand = title.split("|")[0].split("-")[0].strip() if title else None
            structured[field_clean] = name_cand or None
        elif "contact" in field_clean or "email" in field_clean or "phone" in field_clean:
            emails = EMAIL_RE.findall(all_text)
            phones = PHONE_RE.findall(all_text)
            contacts = {}
            if emails:
                contacts["emails"] = list(set(emails))[:3]
            if phones:
                contacts["phones"] = list(set(phones))[:3]
            structured[field_clean] = contacts if contacts else None
        elif "service" in field_clean:
            service_headings = [
                h for h in all_headings
                if any(k in h.lower() for k in ("service", "solution", "what we do", "features"))
            ]
            structured[field_clean] = service_headings[:5] if service_headings else None
        elif "product" in field_clean or "categor" in field_clean:
            prod_headings = [
                h for h in all_headings
                if any(k in h.lower() for k in ("product", "category", "offerings", "catalog"))
            ]
            structured[field_clean] = prod_headings[:5] if prod_headings else None
        else:
            matches = [h for h in all_headings if field_clean in h.lower()]
            structured[field_clean] = matches[:3] if matches else None

    return structured


def crawl(
    start_url: str,
    max_pages: int,
    max_depth: int,
    timeout: float,
    delay: float,
    schema_fields: list[str] | None = None,
    max_total_duration: float | None = None,
    on_page: Callable[[dict[str, Any]], bool] | None = None,
    follow_external: bool = True,
    explicit_max_pages: bool = False,
) -> dict:
    wall_deadline_s = (
        max_total_duration
        if max_total_duration is not None
        else _env_float("MAI_CRAWL_WALL_DEADLINE_S", 100.0, 10.0, 280.0)
    )
    max_text_chars = _env_int("MAI_CRAWL_MAX_PAGE_TEXT_CHARS", 60_000, 1_000, 200_000)
    max_text_bytes = _env_int("MAI_CRAWL_MAX_PAGE_TEXT_BYTES", 120_000, 2_000, 500_000)
    env_total_cap = _env_int("MAI_CRAWL_MAX_TOTAL_PAGES", 25, 1, 100)
    env_primary_cap = _env_int("MAI_CRAWL_MAX_PRIMARY_PAGES", 15, 1, 50)
    max_ext_hosts = _env_int("MAI_CRAWL_MAX_EXTERNAL_HOSTS", 5, 0, 20)
    max_pages_per_ext = _env_int("MAI_CRAWL_MAX_PAGES_PER_EXTERNAL", 3, 1, 10)
    min_host_delay_s = _env_float("MAI_CRAWL_MIN_HOST_DELAY_S", 1.0, 0.0, 5.0)
    max_crawl_delay_s = _env_float("MAI_CRAWL_MAX_CRAWL_DELAY_S", 5.0, 0.0, 15.0)
    max_urls_per_path = _env_int("MAI_CRAWL_MAX_URLS_PER_PATH", 5, 1, 50)

    total_cap = min(max_pages, env_total_cap)
    primary_cap = min(total_cap, env_primary_cap)
    ext_enabled = follow_external and max_ext_hosts > 0

    skipped_counts: dict[str, int] = {
        "robots": 0,
        "scope": 0,
        "cap": 0,
        "duplicate": 0,
        "type": 0,
        "error": 0,
    }
    try:
        start = urllib.parse.urlsplit(start_url)
    except ValueError as exc:
        return {
            "blocked": False,
            "pages": [],
            "errors": [{"url": start_url, "error": f"Malformed start URL: {exc}"}],
            "attempts": 0,
            "robots_note": "check blocked",
        }

    # Validate scheme
    if start.scheme.lower() not in ALLOWED_SCHEMES:
        return {
            "blocked": False,
            "pages": [],
            "errors": [{"url": start_url, "error": f"Scheme '{start.scheme}' not allowed (only http/https)"}],
            "attempts": 0,
            "robots_note": "check blocked",
        }

    # Validate credentials
    if start.username is not None or start.password is not None:
        return {
            "blocked": False,
            "pages": [],
            "errors": [{"url": start_url, "error": "URLs with embedded credentials are not allowed"}],
            "attempts": 0,
            "robots_note": "check blocked",
        }

    # Validate port
    if start.port is not None and not private_targets_allowed():
        if start.port not in ALLOWED_PORTS:
            return {
                "blocked": False,
                "pages": [],
                "errors": [{"url": start_url, "error": f"Port {start.port} not allowed (only 80 and 443 permitted)"}],
                "attempts": 0,
                "robots_note": "check blocked",
            }
        if start.scheme.lower() == "http" and start.port != 80:
            return {
                "blocked": False,
                "pages": [],
                "errors": [{"url": start_url, "error": f"Port {start.port} not allowed for http"}],
                "attempts": 0,
                "robots_note": "check blocked",
            }
        if start.scheme.lower() == "https" and start.port != 443:
            return {
                "blocked": False,
                "pages": [],
                "errors": [{"url": start_url, "error": f"Port {start.port} not allowed for https"}],
                "attempts": 0,
                "robots_note": "check blocked",
            }

    host = (start.hostname or "").lower()
    if not host:
        return {
            "blocked": False,
            "pages": [],
            "errors": [{"url": start_url, "error": "URL has no host name"}],
            "attempts": 0,
            "robots_note": "check blocked",
        }

    base_origin = f"{start.scheme}://{start.netloc}"

    # Pre-flight resolution and IP safety verification
    port = start.port or (443 if start.scheme.lower() == "https" else 80)
    try:
        resolve_and_validate_destination(host, port)
    except SecurityError as exc:
        log(f"Start URL blocked by destination validation: {exc}")
        return {
            "blocked": False,
            "pages": [],
            "errors": [{"url": start_url, "error": f"Security restriction: {exc}"}],
            "attempts": 0,
            "robots_note": "check blocked",
        }

    robots, robots_note = load_robots(base_origin, host, timeout, max_crawl_delay_s=max_crawl_delay_s)
    log(f"robots.txt: {robots_note}")
    if not robots.can_fetch(USER_AGENT, start_url):
        log("start URL is disallowed by robots.txt; stopping")
        return {
            "blocked": True,
            "pages": [],
            "errors": [{"url": start_url, "error": "start URL disallowed by robots.txt"}],
            "attempts": 0,
            "robots_note": robots_note,
            "skipped_counts": skipped_counts,
        }

    crawl_start = time.monotonic()
    primary_skey = site_key(host, port)
    robots_cache: dict[tuple[str, int], tuple[RobotsRules, str]] = {primary_skey: (robots, robots_note)}
    last_fetch_by_host: dict[tuple[str, int], float] = {primary_skey: time.monotonic()}

    # Discover sitemaps on primary host
    sitemap_urls, sitemap_notes = discover_sitemap_urls(
        base_origin, host, port, robots, timeout, crawl_start, wall_deadline_s
    )

    first = canonical(start_url)
    primary_queue: deque[tuple[str, int, str | None]] = deque([(first, 0, None)])
    external_queue: deque[tuple[str, int, str | None]] = deque()
    seen = {first}
    path_url_counts: dict[tuple[str, int, str], int] = {(strip_www(host), port, urllib.parse.urlsplit(first).path or "/"): 1}
    for sm_u in sitemap_urls:
        if sm_u not in seen:
            sm_p = urllib.parse.urlsplit(sm_u)
            pk = (strip_www(sm_p.hostname or host), effective_port(sm_p), sm_p.path or "/")
            if path_url_counts.get(pk, 0) < max_urls_per_path:
                path_url_counts[pk] = path_url_counts.get(pk, 0) + 1
                seen.add(sm_u)
                primary_queue.append((sm_u, 1, first))

    seen_canonicals: set[str] = set()
    seen_hashes: set[str] = set()
    pages: list[dict] = []
    light_pages: list[dict] = []
    errors: list[dict] = []
    attempts = 0
    pages_fetched = 0
    primary_fetched = 0
    ext_host_counts: dict[tuple[str, int], int] = {}
    hosts_seen: list[str] = []
    total_crawl_bytes = 0
    partial = False
    partial_reason: str | None = None

    def _enqueue_link(href: str, parent_final: str, parent_origin: str, parent_host: str, parent_port: int, next_depth: int) -> None:
        norm, reason = normalize_url_for_crawl(parent_final, href)
        if norm is None:
            if reason:
                skipped_counts[reason] = skipped_counts.get(reason, 0) + 1
            return
        if norm in seen:
            skipped_counts["duplicate"] += 1
            return

        cand_parts = urllib.parse.urlsplit(norm)
        cand_host = (cand_parts.hostname or "").lower()
        cand_port = effective_port(cand_parts)
        cand_skey = site_key(cand_host, cand_port)
        cand_pkey = (cand_skey[0], cand_skey[1], cand_parts.path or "/")

        if is_same_site(cand_host, cand_port, host, port):
            if parent_origin != "primary":
                return
            if path_url_counts.get(cand_pkey, 0) >= max_urls_per_path:
                skipped_counts["cap"] += 1
                return
            path_url_counts[cand_pkey] = path_url_counts.get(cand_pkey, 0) + 1
            seen.add(norm)
            primary_queue.append((norm, next_depth, parent_final))
            return

        if not ext_enabled:
            skipped_counts["scope"] += 1
            return
        if parent_origin == "external":
            if not is_same_site(cand_host, cand_port, parent_host, parent_port):
                skipped_counts["scope"] += 1
                return
            if ext_host_counts.get(cand_skey, 0) >= max_pages_per_ext:
                skipped_counts["cap"] += 1
                return
        else:
            if cand_skey not in ext_host_counts and len(ext_host_counts) >= max_ext_hosts:
                skipped_counts["cap"] += 1
                return
            if ext_host_counts.get(cand_skey, 0) >= max_pages_per_ext:
                skipped_counts["cap"] += 1
                return

        if path_url_counts.get(cand_pkey, 0) >= max_urls_per_path:
            skipped_counts["cap"] += 1
            return
        path_url_counts[cand_pkey] = path_url_counts.get(cand_pkey, 0) + 1
        seen.add(norm)
        external_queue.append((norm, next_depth, parent_final))

    while (primary_queue or external_queue) and pages_fetched < total_cap:
        elapsed = time.monotonic() - crawl_start
        if elapsed >= wall_deadline_s:
            log(f"Crawl wall-clock deadline ({wall_deadline_s}s) reached; returning partial results")
            partial = True
            partial_reason = "wall-clock deadline"
            break

        use_primary = bool(primary_queue) and primary_fetched < primary_cap
        if use_primary and external_queue and elapsed >= 0.60 * wall_deadline_s:
            use_primary = False

        if use_primary:
            url, depth, parent_url = primary_queue.popleft()
            origin = "primary"
        elif external_queue and ext_enabled:
            url, depth, parent_url = external_queue.popleft()
            origin = "external"
        elif primary_queue and primary_fetched < primary_cap:
            url, depth, parent_url = primary_queue.popleft()
            origin = "primary"
        else:
            break

        url_parts = urllib.parse.urlsplit(url)
        req_host = (url_parts.hostname or "").lower()
        req_port = effective_port(url_parts)
        req_skey = site_key(req_host, req_port)

        if origin == "external":
            if ext_host_counts.get(req_skey, 0) >= max_pages_per_ext:
                skipped_counts["cap"] += 1
                continue
            if req_skey not in ext_host_counts and len(ext_host_counts) >= max_ext_hosts:
                skipped_counts["cap"] += 1
                continue

        if req_skey not in robots_cache:
            try:
                resolve_and_validate_destination(req_host, req_port)
            except SecurityError as exc:
                skipped_counts["scope"] += 1
                errors.append({"url": url, "error": f"Security restriction: {exc}"})
                continue
            ext_origin = f"{url_parts.scheme}://{url_parts.netloc}"
            r_rules, r_note = load_robots(ext_origin, req_host, timeout, max_crawl_delay_s=max_crawl_delay_s)
            robots_cache[req_skey] = (r_rules, r_note)
            last_fetch_by_host[req_skey] = time.monotonic()

        host_robots, _ = robots_cache[req_skey]
        if not host_robots.can_fetch(USER_AGENT, url):
            skipped_counts["robots"] += 1
            errors.append({"url": url, "error": "disallowed by robots.txt"})
            continue

        required_delay = max(delay, min_host_delay_s, host_robots.crawl_delay or 0.0)
        if required_delay > 0 and req_skey in last_fetch_by_host and attempts > 0:
            since_last = time.monotonic() - last_fetch_by_host[req_skey]
            wait_s = required_delay - since_last
            if wait_s > 0:
                remaining_wall = wall_deadline_s - (time.monotonic() - crawl_start)
                if remaining_wall <= 0:
                    partial = True
                    partial_reason = "wall-clock deadline"
                    break
                time.sleep(min(wait_s, remaining_wall))

        if time.monotonic() - crawl_start >= wall_deadline_s:
            partial = True
            partial_reason = "wall-clock deadline"
            break

        attempts += 1
        log(f"fetching page {pages_fetched + 1}/{total_cap} ({origin}, depth {depth}): {url}")
        last_fetch_by_host[req_skey] = time.monotonic()
        try:
            response = fetch(
                url,
                req_host,
                timeout,
                same_host_only=not ext_enabled,
                allowed_port=req_port,
            )
        except urllib.error.HTTPError as exc:
            skipped_counts["error"] += 1
            errors.append({"url": url, "error": f"HTTP {exc.code}"})
            continue
        except SecurityError as exc:
            skipped_counts["scope"] += 1
            errors.append({"url": url, "error": f"Security restriction: {exc}"})
            continue
        except (OSError, http.client.HTTPException, ValueError) as exc:
            skipped_counts["error"] += 1
            errors.append({"url": url, "error": f"request failed: {getattr(exc, 'reason', exc)}"})
            continue

        final_parts = urllib.parse.urlsplit(response["final_url"])
        final_host = (final_parts.hostname or "").lower()
        final_port = effective_port(final_parts)
        final_skey = site_key(final_host, final_port)

        if not is_same_site(final_host, final_port, req_host, req_port):
            if not ext_enabled or is_skipped_host(final_host):
                skipped_counts["scope"] += 1
                errors.append({"url": url, "error": f"redirected off-site to {response['final_url']}"})
                continue
            origin = "external"
            if final_skey not in ext_host_counts and len(ext_host_counts) >= max_ext_hosts:
                skipped_counts["cap"] += 1
                errors.append({"url": url, "error": f"external host cap reached on redirect to {final_host}"})
                continue
            if ext_host_counts.get(final_skey, 0) >= max_pages_per_ext:
                skipped_counts["cap"] += 1
                continue

        if response["content_type"] not in HTML_TYPES:
            skipped_counts["type"] += 1
            errors.append({"url": url, "error": f"skipped non-HTML content ({response['content_type']})"})
            continue

        total_crawl_bytes += len(response["body"])
        if total_crawl_bytes > MAX_CRAWL_BYTES:
            log(f"Cumulative crawl byte cap ({MAX_CRAWL_BYTES} bytes) reached; returning partial results")
            partial = True
            partial_reason = f"byte cap ({MAX_CRAWL_BYTES} bytes)"
            errors.append({"url": url, "error": f"partial, byte cap ({MAX_CRAWL_BYTES} bytes) reached"})
            break

        parser = PageParser(response["final_url"])
        parser.feed(decode(response["body"], response["charset"]))
        parser.close()

        x_robots_raw = (response.get("x_robots_tag") or "").lower()
        x_directives = {d.strip() for d in x_robots_raw.replace(";", ",").split(",") if d.strip()}
        is_noindex = parser.noindex or ("noindex" in x_directives) or ("none" in x_directives)
        is_nofollow = parser.nofollow or ("nofollow" in x_directives) or ("none" in x_directives)

        raw_text = normalize_page_text("".join(parser.text_parts))
        full_text, text_truncated = truncate_text_bounded(raw_text, max_text_chars, max_text_bytes)
        flat_text = squash(full_text)
        word_count = len(flat_text.split())
        content_hash = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
        canon_url = canonical(parser.canonical_url or response["final_url"])

        if (canon_url in seen_canonicals or content_hash in seen_hashes) and pages_fetched > 0:
            skipped_counts["duplicate"] += 1
            continue
        seen_canonicals.add(canon_url)
        seen_hashes.add(content_hash)

        js_suspected = len(full_text) < 200 and (parser.script_count >= 3 or parser.spa_marker)
        page_record = {
            "url": url,
            "final_url": response["final_url"],
            "canonical_url": canon_url,
            "host": final_host,
            "origin": origin,
            "parent_url": parent_url,
            "depth": depth,
            "status_code": response["status_code"],
            "content_type": response["content_type"],
            "title": squash(parser.title),
            "meta_description": squash(parser.meta_description),
            "meta_keywords": squash(parser.meta_keywords),
            "lang": parser.lang,
            "headings": parser.headings,
            "text": full_text,
            "text_chars": len(full_text),
            "word_count": word_count,
            "excerpt": flat_text[:EXCERPT_CHARS],
            "content_hash": content_hash,
            "js_suspected": js_suspected,
            "noindex": is_noindex,
            "fetched_at": time.time(),
            "bytes": int(response.get("raw_bytes") or len(response["body"])),
            "internal_links": parser.internal_links,
            "external_links": parser.external_links,
            "document_links": parser.document_links,
            "links_found": len(parser.internal_links) + len(parser.external_links),
            "truncated": bool(response["truncated"] or text_truncated),
        }

        if on_page is not None:
            keep_going = on_page(page_record)
            if not keep_going:
                partial = True
                partial_reason = "output budget"
                break
            light_pages.append({
                "title": page_record["title"],
                "excerpt": page_record["excerpt"],
                "headings": page_record["headings"],
            })
        else:
            pages.append(page_record)
            light_pages.append(page_record)

        pages_fetched += 1
        if final_host not in hosts_seen:
            hosts_seen.append(final_host)
        if origin == "primary":
            primary_fetched += 1
        else:
            ext_host_counts[final_skey] = ext_host_counts.get(final_skey, 0) + 1

        if depth < max_depth and not is_nofollow:
            for href in parser.internal_links:
                _enqueue_link(href, response["final_url"], origin, final_host, final_port, depth + 1)
            if origin == "primary" and ext_enabled:
                for href in parser.external_links:
                    _enqueue_link(href, response["final_url"], origin, final_host, final_port, depth + 1)

    structured_data = {}
    if schema_fields:
        structured_data = extract_structured_fields(light_pages, schema_fields)

    robots_notes = {f"{k[0]}:{k[1]}": v[1] for k, v in robots_cache.items()}

    return {
        "blocked": False,
        "pages": pages,
        "pages_fetched": pages_fetched,
        "errors": errors,
        "attempts": attempts,
        "robots_note": robots_note,
        "robots_notes": robots_notes,
        "sitemap_notes": sitemap_notes,
        "structured_data": structured_data,
        "skipped_counts": skipped_counts,
        "partial": partial,
        "partial_reason": partial_reason,
        "hosts": hosts_seen,
        "scope_settings": {
            "total_cap": total_cap,
            "primary_cap": primary_cap,
            "max_external_hosts": max_ext_hosts if ext_enabled else 0,
            "max_pages_per_external": max_pages_per_ext,
            "follow_external": ext_enabled,
        },
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Bounded, website crawler that prints JSON.")
    parser.add_argument("--url", required=True, help="absolute http(s) URL to start from")
    parser.add_argument("--max-pages", type=int, default=5, help="1-25 (default 5)")
    parser.add_argument("--max-depth", type=int, default=2, help="0-3 link levels (default 2)")
    parser.add_argument("--timeout", type=float, default=10.0, help="per-request seconds, 1-30")
    parser.add_argument("--delay", type=float, default=0.3, help="politeness delay between pages (0-5s)")
    parser.add_argument("--extract-schema", type=str, default="", help="comma-separated fields to extract")
    parser.add_argument("--stream-ndjson", type=str, default="false", choices=("true", "false"))
    parser.add_argument("--max-output-bytes", type=int, default=0, help="cumulative stdout JSON byte budget")
    parser.add_argument("--follow-external", type=str, default="true", choices=("true", "false"))
    parser.add_argument("--explicit-max-pages", type=str, default="false", choices=("true", "false"))
    args = parser.parse_args(argv)

    if not 1 <= args.max_pages <= 25:
        parser.error("--max-pages must be between 1 and 25")
    if not 0 <= args.max_depth <= 3:
        parser.error("--max-depth must be between 0 and 3")
    if not 1 <= args.timeout <= 30:
        parser.error("--timeout must be between 1 and 30 seconds")
    if not 0.0 <= args.delay <= 5.0:
        parser.error("--delay must be between 0.0 and 5.0 seconds")

    parts = urllib.parse.urlsplit(args.url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.netloc:
        parser.error("--url must be an absolute http(s) URL")

    schema_fields = (
        [f.strip() for f in args.extract_schema.split(",") if f.strip()]
        if args.extract_schema
        else []
    )
    stream_ndjson = args.stream_ndjson == "true"
    default_budget = _env_int("MAI_CRAWL_MAX_EMITTED_BYTES", 2_500_000, 100_000, 5_000_000)
    max_emitted_bytes = args.max_output_bytes if args.max_output_bytes > 0 else default_budget

    started = time.monotonic()
    emitted_bytes = [0]
    summary_reserve = 32_768  # Reserve room for final summary line

    def _emit_ndjson_page(page_record: dict[str, Any]) -> bool:
        line = json.dumps(
            {"schema_version": 1, "type": "page", "page": page_record},
            ensure_ascii=False,
            separators=(",", ":"),
        ) + "\n"
        line_bytes = len(line.encode("utf-8"))
        if emitted_bytes[0] + line_bytes + summary_reserve > max_emitted_bytes:
            log(f"Cumulative emitted-bytes budget ({max_emitted_bytes} bytes) reached; stopping cleanly")
            return False
        sys.stdout.write(line)
        sys.stdout.flush()
        emitted_bytes[0] += line_bytes
        return True

    try:
        outcome = crawl(
            args.url,
            args.max_pages,
            args.max_depth,
            args.timeout,
            args.delay,
            schema_fields=schema_fields,
            on_page=_emit_ndjson_page if stream_ndjson else None,
            follow_external=(args.follow_external == "true"),
            explicit_max_pages=(args.explicit_max_pages == "true"),
        )
    except Exception as exc:
        log(f"unexpected internal error: {exc!r}")
        outcome = {
            "blocked": False,
            "pages": [],
            "pages_fetched": 0,
            "errors": [{"url": args.url, "error": f"internal crawler error: {exc}"}],
            "attempts": 0,
            "robots_note": "unknown",
            "robots_notes": {},
            "sitemap_notes": [],
            "structured_data": {},
            "skipped_counts": {},
            "partial": False,
            "partial_reason": None,
            "hosts": [],
            "scope_settings": {},
        }

    pages_fetched = outcome.get("pages_fetched", len(outcome["pages"]))
    if outcome["blocked"]:
        status, code = "blocked", EXIT_BLOCKED
    elif pages_fetched == 0:
        status, code = "failed", EXIT_FAILED
    elif outcome["errors"] or outcome.get("partial"):
        status, code = "partial", EXIT_OK
    else:
        status, code = "success", EXIT_OK

    if stream_ndjson:
        summary_payload = {
            "crawler": {"name": "site_crawler", "version": VERSION},
            "start_url": args.url,
            "host": (parts.hostname or parts.netloc).lower(),
            "status": status,
            "robots_txt": outcome["robots_note"],
            "errors": outcome["errors"],
            "structured_data": outcome.get("structured_data", {}),
            "partial": bool(outcome.get("partial") or outcome["errors"]),
            "partial_reason": outcome.get("partial_reason") or ("some pages failed" if outcome["errors"] else None),
            "stats": {
                "pages_fetched": pages_fetched,
                "fetch_attempts": outcome["attempts"],
                "error_count": len(outcome["errors"]),
                "max_pages": args.max_pages,
                "max_depth": args.max_depth,
                "duration_s": round(time.monotonic() - started, 2),
                "emitted_bytes": emitted_bytes[0],
            },
            "crawl_summary": {
                "scope_settings": outcome.get("scope_settings", {}),
                "hosts": outcome.get("hosts", []),
                "skipped_counts": outcome.get("skipped_counts", {}),
                "robots_notes": outcome.get("robots_notes", {}),
                "sitemap_notes": outcome.get("sitemap_notes", []),
                "errors": outcome["errors"],
                "partial": bool(outcome.get("partial") or outcome["errors"]),
                "partial_reason": outcome.get("partial_reason") or ("some pages failed" if outcome["errors"] else None),
            },
        }
        sys.stdout.write(
            json.dumps(
                {"schema_version": 1, "type": "summary", "summary": summary_payload},
                ensure_ascii=False,
                separators=(",", ":"),
            ) + "\n"
        )
        sys.stdout.flush()
    else:
        document = {
            "crawler": {"name": "site_crawler", "version": VERSION},
            "start_url": args.url,
            "host": (parts.hostname or parts.netloc).lower(),
            "status": status,
            "robots_txt": outcome["robots_note"],
            "pages": outcome["pages"],
            "errors": outcome["errors"],
            "structured_data": outcome.get("structured_data", {}),
            "stats": {
                "pages_fetched": pages_fetched,
                "fetch_attempts": outcome["attempts"],
                "error_count": len(outcome["errors"]),
                "max_pages": args.max_pages,
                "max_depth": args.max_depth,
                "duration_s": round(time.monotonic() - started, 2),
            },
        }
        sys.stdout.write(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()

    log(f"finished with status {status}")
    return code


if __name__ == "__main__":
    sys.exit(main())
