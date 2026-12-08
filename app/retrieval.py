"""Chunking, FTS5 query sanitization, and retrieval diversification for MAI-Chat."""
from __future__ import annotations

import re
from typing import Any

DEFAULT_MIN_CHUNK_CHARS = 800
DEFAULT_TARGET_CHUNK_CHARS = 1000
DEFAULT_MAX_CHUNK_CHARS = 1200
DEFAULT_CHUNK_OVERLAP_CHARS = 120

STOPWORDS = frozenset({
    "the", "and", "for", "with", "what", "how", "why", "when", "where", "who",
    "which", "is", "are", "was", "were", "do", "does", "did", "can", "could",
    "would", "should", "about", "this", "that", "these", "those", "from",
    "into", "your", "their", "they", "have", "has", "had", "tell", "me",
    "please", "site", "website", "page", "pages", "any", "some", "there",
})

_UNICODE_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def tokenize_query(text: str, max_terms: int = 12) -> list[str]:
    """Extract sanitized, unicode-aware search terms without stopwords or FTS operators."""
    seen: set[str] = set()
    terms: list[str] = []
    for raw in _UNICODE_TOKEN_RE.findall((text or "").lower()):
        if len(raw) < 2 or raw in STOPWORDS:
            continue
        if raw in ("and", "or", "not", "near"):
            continue
        if raw not in seen:
            seen.add(raw)
            terms.append(raw)
            if len(terms) >= max_terms:
                break
    return terms


def build_fts_match_query(terms: list[str]) -> str:
    """Build a safe FTS5 MATCH query by quoting each sanitized term."""
    if not terms:
        return ""
    quoted = [f'"{t.replace(chr(34), "")}"' for t in terms if t]
    return " OR ".join(quoted)


def build_followup_search_query(question: str, history: list[dict[str, Any]] | None = None) -> str:
    """Expand short follow-up questions with keywords from the previous user turn."""
    q_terms = tokenize_query(question)
    if len(q_terms) > 2 or not history:
        return question
    prev_user = ""
    for item in reversed(history):
        if isinstance(item, dict) and item.get("role") == "user":
            cand = str(item.get("content") or "").strip()
            if cand and cand.lower() != question.strip().lower():
                prev_user = cand
                break
    if not prev_user:
        return question
    extra = [t for t in tokenize_query(prev_user, max_terms=6) if t not in q_terms][:4]
    if not extra:
        return question
    return f"{question} {' '.join(extra)}"


def _heading_path_for_pos(headings: list[dict[str, Any]], pos: int) -> str:
    """Build a 'H1 > H2 > H3' heading path active at character offset pos."""
    active: dict[int, str] = {}
    for h in headings:
        if not isinstance(h, dict):
            continue
        h_pos = int(h.get("pos") or 0)
        if h_pos > pos:
            break
        lvl = int(h.get("level") or 1)
        txt = str(h.get("text") or "").strip()
        if not txt or lvl < 1 or lvl > 4:
            continue
        active[lvl] = txt
        for deeper in [k for k in active if k > lvl]:
            del active[deeper]
    return " > ".join(active[k] for k in sorted(active))


def chunk_page_text(
    text: str,
    headings: list[dict[str, Any]] | None = None,
    *,
    target_chars: int = DEFAULT_TARGET_CHUNK_CHARS,
    max_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP_CHARS,
) -> list[dict[str, Any]]:
    """Split page text into 800-1,200 char chunks preserving heading paths and overlap."""
    clean = (text or "").strip()
    if not clean:
        return []

    h_list = headings or []
    paragraphs = [p.strip() for p in clean.split("\n\n") if p.strip()]
    if not paragraphs:
        paragraphs = [clean]

    chunks: list[dict[str, Any]] = []
    buf: list[str] = []
    buf_len = 0
    cursor = 0
    buf_start_pos = 0

    def _flush() -> None:
        nonlocal buf, buf_len, buf_start_pos
        if not buf:
            return
        chunk_text = "\n\n".join(buf).strip()
        if chunk_text:
            chunks.append({
                "chunk_index": len(chunks),
                "heading_path": _heading_path_for_pos(h_list, buf_start_pos),
                "text": chunk_text,
            })
        if overlap_chars > 0 and len(chunk_text) > overlap_chars:
            tail = chunk_text[-overlap_chars:].lstrip()
            buf = [tail] if tail else []
            buf_len = len(tail)
        else:
            buf = []
            buf_len = 0

    for para in paragraphs:
        pos = clean.find(para, cursor)
        if pos == -1:
            pos = cursor
        cursor = pos + len(para)

        if len(para) > max_chars:
            _flush()
            start = 0
            while start < len(para):
                end = min(start + target_chars, len(para))
                piece = para[start:end].strip()
                if piece:
                    chunks.append({
                        "chunk_index": len(chunks),
                        "heading_path": _heading_path_for_pos(h_list, pos + start),
                        "text": piece,
                    })
                if end >= len(para):
                    break
                start = max(end - overlap_chars, start + 1)
            buf_start_pos = cursor
            continue

        if not buf:
            buf_start_pos = pos

        if buf_len + len(para) + (2 if buf else 0) > max_chars:
            if buf_len > overlap_chars:
                _flush()
            else:
                buf = []
                buf_len = 0
            buf_start_pos = pos

        buf.append(para)
        buf_len += len(para) + (2 if len(buf) > 1 else 0)
        if buf_len >= target_chars:
            _flush()
            buf_start_pos = cursor

    _flush()
    return chunks


def diversify_chunks(
    candidates: list[dict[str, Any]],
    *,
    k: int = 8,
    max_per_page: int = 2,
    char_budget: int = 12_000,
) -> list[dict[str, Any]]:
    """Select up to k chunks within char_budget, capped at max_per_page per page_id."""
    selected: list[dict[str, Any]] = []
    per_page: dict[str, int] = {}
    used_chars = 0

    for ch in candidates:
        pid = str(ch.get("page_id") or "")
        if per_page.get(pid, 0) >= max_per_page:
            continue
        txt = str(ch.get("text") or "")
        if selected and used_chars + len(txt) > char_budget:
            continue
        selected.append(ch)
        per_page[pid] = per_page.get(pid, 0) + 1
        used_chars += len(txt)
        if len(selected) >= k:
            break
    return selected


def score_chunks_fallback(
    chunks: list[dict[str, Any]],
    terms: list[str],
) -> list[dict[str, Any]]:
    """Simple token-overlap scoring when SQLite FTS5 is unavailable."""
    if not terms:
        return []
    scored: list[tuple[float, dict[str, Any]]] = []
    for ch in chunks:
        hay = f"{ch.get('title', '')} {ch.get('heading_path', '')} {ch.get('text', '')}".lower()
        hits = sum(1 for t in terms if t in hay)
        if hits > 0:
            tf = sum(hay.count(t) for t in terms)
            score = hits * 10.0 + min(tf, 20) * 0.5
            item = dict(ch)
            item["score"] = score
            scored.append((score, item))
    scored.sort(key=lambda x: (-x[0], x[1].get("chunk_index", 0)))
    return [item for _, item in scored]
