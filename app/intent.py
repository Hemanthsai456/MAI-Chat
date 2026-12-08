"""Intent understanding and execution planning for MAI-Chat.

Turns free-text requests into validated, structured task execution plans.
Supports:
1. Deterministic rule-based parsing (default, testable, zero-dependency, works offline).
2. Optional structured LLM planner via standard OpenAI-compatible or generic REST APIs
   configured via environment variables (LLM_API_KEY, LLM_API_BASE, LLM_MODEL).
3. Strict plan validation: rejects unapproved task types, arbitrary commands, or malformed plans.
4. Structured extraction field discovery (e.g. company name, services, contacts).
"""
from __future__ import annotations

import logging
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .llm import plan_with_llm
from .metrics import metrics
from .planner import PlannerAction, plan_with_rules
from .validation import ValidationError, normalise_url

log = logging.getLogger("buildsprint.intent")

TASK_CRAWL = "website_crawl"
TASK_FOLLOWUP = "thread_followup"
DEFAULT_PAGES = 25
MAX_PAGES = 25
MAX_DEPTH = 3
CRAWL_KEYWORDS = ("crawl", "summar", "extract", "scrape", "browse", "json", "website", "site", "page")
_NO_EXTERNAL_PHRASES = (
    "only this site",
    "stay on this site",
    "this site only",
    "no external",
    "don't follow external",
    "do not follow external",
    "without external",
)

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_DOMAIN_RE = re.compile(
    r"(?<![\w@/.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}(?:/[^\s<>\"']*)?)",
    re.IGNORECASE,
)
_PAGES_RE = re.compile(r"\b(\d{1,3})\s+pages?\b", re.IGNORECASE)
_DEPTH_RE = re.compile(r"\b(?:depth|levels?)\s+(\d)\b", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?)]}'\""

# Extraction keywords pattern
_EXTRACT_RE = re.compile(r"(?:extract|find|get)\s+(?:its\s+)?([^.]+?)(?:(?:and\s+return)|(?:in\s+json)|$)", re.IGNORECASE)


@dataclass(frozen=True)
class TaskPlan:
    """Strictly validated execution plan."""
    task_type: str
    target_url: str
    requested_operation: str
    expected_output_format: str
    max_pages: int
    max_depth: int
    extraction_fields: tuple[str, ...] = ()
    confirmation_needed: bool = False
    execution_steps: tuple[str, ...] = ()
    source: str = "rules"  # 'rules' or 'llm'
    follow_external: bool = True
    explicit_max_pages: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_type": self.task_type,
            "target_url": self.target_url,
            "requested_operation": self.requested_operation,
            "expected_output_format": self.expected_output_format,
            "max_pages": self.max_pages,
            "max_depth": self.max_depth,
            "extraction_fields": list(self.extraction_fields),
            "confirmation_needed": self.confirmation_needed,
            "execution_steps": list(self.execution_steps),
            "source": self.source,
            "planner": self.source,
            "follow_external": self.follow_external,
            "explicit_max_pages": self.explicit_max_pages,
        }


@dataclass(frozen=True)
class Intent:
    """High-level user intent with backward-compatible interface and attached plan."""
    task_type: str
    url: str
    max_pages: int
    notes: tuple[str, ...] = ()
    plan: TaskPlan | None = None

    def describe(self) -> str:
        if self.task_type == TASK_FOLLOWUP:
            q = self.notes[0] if self.notes else "Follow-up question"
            return f"Answer follow-up question from stored crawl of {self.url}: '{q}'"
        fields_desc = ""
        if self.plan and self.plan.extraction_fields:
            fields_desc = f", extract specific fields ({', '.join(self.plan.extraction_fields)})"
        return (
            f"Crawl {self.url} (up to {self.max_pages} pages){fields_desc}, summarise the content, "
            "and return the extracted data as JSON."
        )


class IntentError(ValueError):
    """User-facing: the request could not be turned into a supported task."""


def extract_url(text: str) -> str | None:
    match = _URL_RE.search(text)
    if match:
        return match.group(0).rstrip(_TRAILING_PUNCTUATION)
    match = _DOMAIN_RE.search(text)
    if match:
        return "https://" + match.group(1).rstrip(_TRAILING_PUNCTUATION)
    return None


def _detect_extraction_fields(text: str) -> list[str]:
    """Detect if the user requested specific schema fields to extract."""
    fields: list[str] = []
    match = _EXTRACT_RE.search(text)
    if match:
        raw_items = match.group(1)
        parts = re.split(r",|\band\b", raw_items)
        for part in parts:
            cleaned = part.strip().strip(_TRAILING_PUNCTUATION).lower()
            if cleaned.startswith("the "):
                cleaned = cleaned[4:].strip()
            elif cleaned.startswith("a "):
                cleaned = cleaned[2:].strip()
            elif cleaned.startswith("its "):
                cleaned = cleaned[4:].strip()
            if cleaned and cleaned not in (
                "important information", "information", "data", "summary",
                "give me a summary", "content", "details", "everything",
            ):
                fields.append(cleaned)
    return fields[:8]


def _parse_with_rules(prompt: str) -> Intent:
    """Deterministic, rule-based intent parser."""
    text = prompt.strip()
    lowered = text.lower()
    notes: list[str] = []

    raw_url = extract_url(text)
    if raw_url is None:
        raise IntentError(
            "I couldn't find a website address in that request. Include a full address such as https://example.com."
        )
    if len(_URL_RE.findall(text)) > 1:
        notes.append("More than one URL was given; only the first one will be crawled.")
    try:
        url = normalise_url(raw_url)
    except ValidationError as exc:
        raise IntentError(f"That address isn't usable: {exc}.") from None

    if not any(keyword in lowered for keyword in CRAWL_KEYWORDS):
        notes.append("No explicit task words found, so I'm assuming you want the site crawled and summarised.")

    max_pages = DEFAULT_PAGES
    explicit_max_pages = False
    match = _PAGES_RE.search(lowered)
    if match:
        explicit_max_pages = True
        requested = int(match.group(1))
        max_pages = min(max(requested, 1), MAX_PAGES)
        if requested != max_pages:
            notes.append(f"Page limit set to {max_pages} (allowed range is 1 to {MAX_PAGES}).")

    follow_external = not any(phrase in lowered for phrase in _NO_EXTERNAL_PHRASES)
    if not follow_external:
        notes.append("External links will not be followed (primary site only).")

    max_depth = 2
    depth_match = _DEPTH_RE.search(lowered)
    if depth_match:
        max_depth = min(max(int(depth_match.group(1)), 0), MAX_DEPTH)

    extraction_fields = _detect_extraction_fields(text)
    if extraction_fields:
        notes.append(f"Target extraction schema: {', '.join(extraction_fields)}.")

    plan = TaskPlan(
        task_type=TASK_CRAWL,
        target_url=url,
        requested_operation="crawl_and_extract",
        expected_output_format="json",
        max_pages=max_pages,
        max_depth=max_depth,
        extraction_fields=tuple(extraction_fields),
        confirmation_needed=False,
        execution_steps=(
            "Validate target URL against SSRF policy",
            f"Select approved tool 'site-crawler' (limit: {max_pages} pages, depth: {max_depth})",
            "Launch isolated CLI subprocess and stream captured output",
            "Validate JSON document structure and extract requested schema fields",
            "Synthesize verified summary and format execution report",
        ),
        source="rules",
        follow_external=follow_external,
        explicit_max_pages=explicit_max_pages,
    )

    return Intent(task_type=TASK_CRAWL, url=url, max_pages=max_pages, notes=tuple(notes), plan=plan)


def _intent_from_planner_action(prompt: str, action: PlannerAction) -> Intent:
    """Convert a validated PlannerAction(action='crawl_site') into Intent + TaskPlan."""
    assert action.url is not None
    lowered = prompt.lower()
    notes: list[str] = []
    if action.source == "llm":
        notes.append("Structured plan generated via function-calling planner and verified by backend.")
    elif not any(keyword in lowered for keyword in CRAWL_KEYWORDS):
        notes.append("No explicit task words found, so I'm assuming you want the site crawled and summarised.")

    max_pages = action.max_pages if action.max_pages is not None else DEFAULT_PAGES
    explicit_max_pages = action.max_pages is not None
    if explicit_max_pages:
        m = _PAGES_RE.search(lowered)
        if m and int(m.group(1)) != max_pages:
            notes.append(f"Page limit set to {max_pages} (allowed range is 1 to {MAX_PAGES}).")
    if not action.follow_external:
        notes.append("External links will not be followed (primary site only).")

    max_depth = 2
    depth_match = _DEPTH_RE.search(lowered)
    if depth_match:
        max_depth = min(max(int(depth_match.group(1)), 0), MAX_DEPTH)

    extraction_fields = _detect_extraction_fields(prompt)
    if extraction_fields:
        notes.append(f"Target extraction schema: {', '.join(extraction_fields)}.")

    plan = TaskPlan(
        task_type=TASK_CRAWL,
        target_url=action.url,
        requested_operation="crawl_and_extract",
        expected_output_format="json",
        max_pages=max_pages,
        max_depth=max_depth,
        extraction_fields=tuple(extraction_fields),
        confirmation_needed=False,
        execution_steps=(
            "Validate target URL against SSRF policy",
            f"Select approved tool 'site-crawler' (limit: {max_pages} pages, depth: {max_depth})",
            "Launch isolated CLI subprocess and stream captured output",
            "Validate JSON document structure and extract requested schema fields",
            "Synthesize verified summary and format execution report",
        ),
        source=action.source,
        follow_external=action.follow_external,
        explicit_max_pages=explicit_max_pages,
    )
    return Intent(task_type=TASK_CRAWL, url=action.url, max_pages=max_pages, notes=tuple(notes), plan=plan)


def parse_intent(prompt: object, *, session_id: str | None = None) -> Intent:
    """Parse user prompt into an Intent and structured TaskPlan.

    Uses the rules-first planner, falling back to the shared function-calling
    LLM planner in app/llm.py only when rules are not confident.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise IntentError("Please type a task first, for example: Crawl https://example.com and summarise it.")

    text = prompt.strip()

    rule_action = plan_with_rules(text, has_crawled_pages=False)
    if rule_action.confident:
        action = rule_action
    else:
        llm_action = plan_with_llm(text, has_crawled_pages=False, session_id=session_id)
        action = llm_action if llm_action is not None else rule_action

    metrics.inc("planner_decisions_total", source=action.source, action=action.action)
    if action.action == "crawl_site":
        return _intent_from_planner_action(text, action)
    if action.action == "ask_clarification":
        if action.source == "rules" and extract_url(text) is None:
            raise IntentError(
                "I couldn't find a website address in that request. Include a full address such as https://example.com."
            )
        raise IntentError(action.message or "Please provide a valid public website URL.")

    return _parse_with_rules(text)


@dataclass(frozen=True)
class FollowupIntent:
    """Follow-up question intent for threads with stored crawl memory."""
    question: str
    task_type: str = TASK_FOLLOWUP
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    """Routing decision for thread messages."""
    action: str  # 'crawl' | 'followup' | 'needs_url'
    intent: Intent | None = None
    question: str | None = None
    message: str | None = None
    planner: str = "rules"  # 'rules' | 'llm'


def parse_followup(prompt: str) -> FollowupIntent:
    """Parse a follow-up question within a thread having crawl memory."""
    text = (prompt or "").strip()
    if not text:
        raise IntentError("Prompt cannot be empty.")
    if len(text) > 1000:
        raise IntentError("Prompt is too long (maximum 1000 characters).")
    return FollowupIntent(question=text)


def route_thread_message(
    prompt: str,
    thread_context: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
) -> RouteDecision:
    """Route a thread message to crawl, followup, or needs_url.

    Rules:
    - Empty or >1000 chars: raises IntentError (400 rejection).
    - Prompt contains a valid URL: route to crawl.
    - No URL and thread has crawl_doc: route to followup.
    - No URL and thread has no crawl_doc: route to needs_url.
    """
    text = (prompt or "").strip()
    if not text:
        raise IntentError("Prompt cannot be empty.")
    if len(text) > 1000:
        raise IntentError("Prompt is too long (maximum 1000 characters).")

    ctx = thread_context or {}
    has_crawl_doc = bool(ctx.get("crawl_doc"))
    current_host: str | None = None
    raw_target = ctx.get("target_url")
    if isinstance(raw_target, str) and raw_target:
        current_host = urllib.parse.urlsplit(raw_target).hostname

    rule_action = plan_with_rules(text, has_crawled_pages=has_crawl_doc, current_host=current_host)
    if rule_action.confident:
        action = rule_action
    else:
        llm_action = plan_with_llm(
            text,
            has_crawled_pages=has_crawl_doc,
            current_host=current_host,
            session_id=session_id,
            thread_id=thread_id,
        )
        action = llm_action if llm_action is not None else rule_action

    metrics.inc("planner_decisions_total", source=action.source, action=action.action)

    if action.action == "crawl_site":
        return RouteDecision(
            action="crawl",
            intent=_intent_from_planner_action(text, action),
            planner=action.source,
        )

    if action.action == "answer_question":
        return RouteDecision(
            action="followup",
            question=action.question or text,
            planner=action.source,
        )

    # If the user attempted to provide a URL or non-http scheme that failed validation, raise IntentError (400)
    if extract_url(text) is not None or re.search(r"\b(?:file|javascript|data|ftp|gopher)://|\bjavascript:", text, re.IGNORECASE):
        raise IntentError(action.message or "That address isn't usable.")

    return RouteDecision(
        action="needs_url",
        message=action.message or "Give me a website to work on first, e.g. Crawl https://example.com.",
        planner=action.source,
    )
