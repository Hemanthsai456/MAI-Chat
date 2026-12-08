"""Strict action schemas, output validator, and rules-first planner for MAI-Chat."""
from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .validation import ValidationError, normalise_url

MAX_PLANNER_PAGES = 25
MAX_PROMPT_CHARS = 1000

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_BAD_SCHEME_RE = re.compile(r"\b(?:file|javascript|data|ftp|gopher)://[^\s<>\"']*|\bjavascript:[^\s<>\"']*", re.IGNORECASE)
_DOMAIN_RE = re.compile(
    r"(?<![\w@/.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}(?::\d{1,5})?(?:/[^\s<>\"']*)?)",
    re.IGNORECASE,
)
_PAGES_RE = re.compile(r"\b(\d{1,3})\s+pages?\b", re.IGNORECASE)
_HOMEPAGE_ONLY_RE = re.compile(r"\b(?:just|only)\s+(?:the\s+)?(?:homepage|home\s+page|main\s+page|one\s+page|1\s+page)\b", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?)]}'\""
_CRAWL_VERBS = (
    "crawl", "summar", "extract", "scrape", "browse", "json", "website",
    "site", "page", "read", "check", "scan", "fetch", "inspect",
)
_NO_EXTERNAL_PHRASES = (
    "only this site",
    "stay on this site",
    "this site only",
    "no external",
    "don't follow external",
    "do not follow external",
    "without external",
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_BLOCKED_HOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".lan", ".corp", ".home", ".arpa")

PLANNER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "crawl_site",
            "description": "Crawl a public http(s) website URL supplied verbatim by the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Target URL from the user message."},
                    "max_pages": {"type": "integer", "minimum": 1, "maximum": MAX_PLANNER_PAGES},
                    "follow_external": {"type": "boolean"},
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "answer_question",
            "description": "Answer a follow-up question from the thread's already-crawled pages.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "The user's question."},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_clarification",
            "description": "Ask the user to clarify or provide a valid public website URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "Short clarification prompt for the user."},
                },
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    },
]


@dataclass(frozen=True)
class PlannerAction:
    action: str  # 'crawl_site' | 'answer_question' | 'ask_clarification'
    url: str | None = None
    max_pages: int | None = None
    follow_external: bool = True
    question: str | None = None
    message: str | None = None
    source: str = "rules"  # 'rules' | 'llm'
    confident: bool = True


def _canonicalize_planner_url(raw_url: str) -> str:
    norm = normalise_url(raw_url)
    parts = urllib.parse.urlsplit(norm)
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def _is_private_or_blocked_literal(url: str) -> bool:
    if os.environ.get("BUILDSPRINT_ALLOW_PRIVATE_TARGETS") == "1":
        return False
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").strip().lower()
    if not host:
        return True
    if host in _BLOCKED_HOST_NAMES or any(host.endswith(s) for s in _BLOCKED_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return True
    except ValueError:
        pass
    return False


def _url_is_verbatim_in_message(url: str, user_message: str) -> bool:
    """Ensure the URL (or its bare host/path when https:// was prepended) appears verbatim in user_message."""
    msg_low = user_message.lower()
    raw = url.strip()
    if raw.lower() in msg_low:
        return True
    if "://" in raw:
        bare = raw.split("://", 1)[1].rstrip("/")
        if bare and bare.lower() in msg_low:
            return True
    return False


def validate_planner_action(
    tool_name: str,
    args: Any,
    *,
    user_message: str,
    has_crawled_pages: bool,
    max_pages_cap: int = MAX_PLANNER_PAGES,
    source: str = "llm",
) -> PlannerAction:
    """Strictly validate a planner tool call against the action schema and security invariants."""
    if tool_name not in ("crawl_site", "answer_question", "ask_clarification"):
        raise ValueError(f"Unknown planner action: {tool_name!r}")
    if not isinstance(args, dict):
        raise ValueError("Planner arguments must be a JSON object")

    if tool_name == "crawl_site":
        allowed = {"url", "max_pages", "follow_external"}
        extra = set(args.keys()) - allowed
        if extra:
            raise ValueError(f"Unexpected crawl_site arguments: {sorted(extra)}")
        raw_url = args.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ValueError("crawl_site requires a non-empty string 'url'")
        raw_url = raw_url.strip()
        if not _url_is_verbatim_in_message(raw_url, user_message):
            raise ValueError("crawl_site.url must appear verbatim in the user message")
        try:
            norm = _canonicalize_planner_url(raw_url)
        except ValidationError as exc:
            raise ValueError(f"Invalid URL: {exc}") from None
        if _is_private_or_blocked_literal(norm):
            raise ValueError("Private, loopback, or metadata URLs are not permitted")

        max_pages = args.get("max_pages")
        clamped_pages: int | None = None
        if max_pages is not None:
            if isinstance(max_pages, bool) or not isinstance(max_pages, int):
                raise ValueError("crawl_site.max_pages must be an integer")
            clamped_pages = min(max(max_pages, 1), max_pages_cap)

        follow_ext = args.get("follow_external", True)
        if not isinstance(follow_ext, bool):
            raise ValueError("crawl_site.follow_external must be a boolean")

        return PlannerAction(
            action="crawl_site",
            url=norm,
            max_pages=clamped_pages,
            follow_external=follow_ext,
            source=source,
            confident=True,
        )

    if tool_name == "answer_question":
        allowed = {"question"}
        extra = set(args.keys()) - allowed
        if extra:
            raise ValueError(f"Unexpected answer_question arguments: {sorted(extra)}")
        if not has_crawled_pages:
            raise ValueError("answer_question is only valid when the thread has crawled pages")
        q = args.get("question")
        if not isinstance(q, str) or not q.strip():
            raise ValueError("answer_question requires a non-empty string 'question'")
        expected_q = user_message.strip()
        if q.strip() != expected_q:
            raise ValueError("answer_question.question must match the user message")
        return PlannerAction(
            action="answer_question",
            question=expected_q,
            source=source,
            confident=True,
        )

    # ask_clarification
    allowed = {"message"}
    extra = set(args.keys()) - allowed
    if extra:
        raise ValueError(f"Unexpected ask_clarification arguments: {sorted(extra)}")
    msg = args.get("message")
    if not isinstance(msg, str) or not msg.strip():
        raise ValueError("ask_clarification requires a non-empty string 'message'")
    clean_msg = _CTRL_RE.sub("", msg).strip()[:400]
    if not clean_msg:
        raise ValueError("ask_clarification.message cannot be empty")
    return PlannerAction(
        action="ask_clarification",
        message=clean_msg,
        source=source,
        confident=True,
    )


def _extract_candidate_urls(text: str) -> list[str]:
    """Extract all http(s) URLs or bare domains in order."""
    found: list[str] = []
    for m in _URL_RE.finditer(text):
        u = m.group(0).rstrip(_TRAILING_PUNCT)
        if u not in found:
            found.append(u)
    if not found:
        for m in _DOMAIN_RE.finditer(text):
            if m.end() < len(text) and text[m.end()] == "(":
                continue
            d = "https://" + m.group(1).rstrip(_TRAILING_PUNCT)
            if d not in found:
                found.append(d)
    return found


def plan_with_rules(
    user_message: str,
    *,
    has_crawled_pages: bool = False,
    current_host: str | None = None,
) -> PlannerAction:
    """Deterministic, rules-first planner returning a validated PlannerAction and confidence flag."""
    del current_host  # reserved for future context hints
    text = (user_message or "").strip()
    if not text:
        return PlannerAction(
            action="ask_clarification",
            message="Please type a task first, for example: Crawl https://example.com and summarise it.",
            source="rules",
            confident=True,
        )
    if len(text) > MAX_PROMPT_CHARS:
        return PlannerAction(
            action="ask_clarification",
            message=f"Prompt is too long (maximum {MAX_PROMPT_CHARS} characters).",
            source="rules",
            confident=True,
        )

    lowered = text.lower()
    urls = _extract_candidate_urls(text)
    if not urls and _BAD_SCHEME_RE.search(text):
        return PlannerAction(
            action="ask_clarification",
            message="Only http:// and https:// website addresses are supported.",
            source="rules",
            confident=True,
        )

    if len(urls) > 1:
        # Check if user explicitly selected one URL (e.g. "only crawl X, not Y")
        chosen: str | None = None
        if any(k in lowered for k in ("not ", "ignore ", "skip ", "only ", "just ")):
            for u in urls:
                idx = lowered.find(u.lower().split("://", 1)[-1])
                prefix = lowered[max(0, idx - 20) : idx]
                if "not " in prefix or "ignore " in prefix or "skip " in prefix:
                    continue
                chosen = u
                break
        if chosen is None:
            return PlannerAction(
                action="ask_clarification",
                message="You included multiple website addresses. Which single URL should I crawl?",
                source="rules",
                confident=False,
            )
        urls = [chosen]

    if len(urls) == 1:
        raw_url = urls[0]
        try:
            norm = _canonicalize_planner_url(raw_url)
        except ValidationError as exc:
            return PlannerAction(
                action="ask_clarification",
                message=f"That address isn't usable: {exc}.",
                source="rules",
                confident=True,
            )
        if _is_private_or_blocked_literal(norm):
            return PlannerAction(
                action="ask_clarification",
                message="That address points to a private, local, or metadata network and cannot be crawled.",
                source="rules",
                confident=True,
            )

        max_pages: int | None = None
        m_pages = _PAGES_RE.search(lowered)
        if m_pages:
            max_pages = min(max(int(m_pages.group(1)), 1), MAX_PLANNER_PAGES)
        elif _HOMEPAGE_ONLY_RE.search(lowered):
            max_pages = 1

        follow_external = not any(phrase in lowered for phrase in _NO_EXTERNAL_PHRASES)
        has_verb = any(v in lowered for v in _CRAWL_VERBS)
        bare_only = len(text.split()) <= 2
        confident = has_verb or bare_only
        return PlannerAction(
            action="crawl_site",
            url=norm,
            max_pages=max_pages,
            follow_external=follow_external,
            source="rules",
            confident=confident,
        )

    # No URL in message
    if has_crawled_pages:
        return PlannerAction(
            action="answer_question",
            question=text,
            source="rules",
            confident=True,
        )

    return PlannerAction(
        action="ask_clarification",
        message="Give me a website to work on first, e.g. Crawl https://example.com.",
        source="rules",
        confident=False,
    )
