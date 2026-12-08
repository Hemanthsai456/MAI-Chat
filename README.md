# MAI-Chat — CLI-Driven AI Execution Platform

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License: Custom](https://img.shields.io/badge/license-Custom%20(All%20Rights%20Reserved)-lightgrey.svg)](LICENSE)
[![Security: Defense-in-Depth](https://img.shields.io/badge/security-Anti--SSRF%20%7C%20IP--Pinned%20%7C%20RFC%209309-red.svg)](docs/SECURITY.md)

**MAI-Chat** is a security-focused and extensible CLI-driven AI execution platform developed for **BuildSprint Round 2**. 

It converts free-form natural language instructions into strictly validated execution plans, invokes approved CLI tools in isolated subprocesses (`shell=False`), captures streaming outputs under strict memory bounds, validates structured data, and delivers verifiable results through an interactive chat interface.

---

## 1. Project Overview

In traditional AI chat implementations, conversational assistants generate simulated text answers without performing verifiable work. When asked to crawl a website or execute an operation, they hallucinate content or resort to dangerous shell commands that risk remote code execution (RCE).

**MAI-Chat provides an internally reviewed, end-to-end engineering solution:**
- Natural language instructions are translated into deterministic execution plans.
- Only approved CLI tools registered in a central catalog can run.
- Subprocesses execute with explicit argument lists, `shell=False`, and stripped environments.
- Stdout and stderr are captured incrementally with bounded in-flight memory.
- Results are verified against expected JSON schemas before delivery.
- Persistent SQLite storage guarantees durability across server restarts.

---

## 2. Key Features

- **Approved CLI Tool Registry:** Modular tool registry (`app/registry.py`) with parameter specifications, type checking, boundary limits, and strict schema validation.
- **Evidence-Grounded Website Intelligence:** Post-crawl intelligence engine (`app/intelligence.py`) delivering structured natural-language answers, website overviews, heuristic entity candidates, contextual findings, and evidence references checked against crawled page text (`supported`, `partially supported`, `not found in the crawled content`) without numeric hallucinated probabilities.
- **Dual-Layer Intent Engine:** Deterministic rule-based engine (100% offline, zero-dependency) with an optional structured LLM planner interface.
- **Real-Time 10-Stage Pipeline Visualizer:** Interactive frontend timeline tracking real backend execution states without simulated progress.
- **Persistent Task History:** Durable SQLite storage (with WAL mode) supporting task browsing, inspection, versioned migrations, and restart recovery.
- **Atomic Bounded Queue & Worker Pool:** Fixed worker pool (`MAI_MAX_WORKERS`) and atomic bounded queue admission (`MAI_QUEUE_CAPACITY`, via `put_nowait`) preventing thread exhaustion, race conditions, and queue overflows.
- **Coordinated Graceful Shutdown:** `TaskManager.shutdown()` cancels running subprocess trees, drains unstarted tasks, joins workers, and closes database connections cleanly.
- **Streaming Bounded Output Capture:** Daemon stream readers cap stdout/stderr in-flight, preventing pipe deadlocks and memory flooding.
- **DNS Rebinding Prevention & Anti-SSRF:** IP-pinned socket connection layer (`PinnedHTTPConnection` / `PinnedHTTPSConnection`) resolving host once, verifying all IP addresses, and connecting directly to pinned IP. Rejects mixed DNS answers and disables ambient proxy bypass.
- **RFC 9309 Robots.txt Policy:** Full RFC 9309 compliance: 2xx parses rules, 404/410 allows crawling, 401/403 disallows crawling, and 5xx / network failures strictly disallow crawling (never fails open).
- **Cross-Platform Lifecycle Termination:** Clean process tree termination on both Windows (`taskkill /F /T`) and POSIX (`killpg`).
- **Export Formats:** One-click downloads for JSON payloads, formatted Markdown reports, and tabular CSV data.
- **Modern Responsive UI:** Clean vanilla web workspace with Dark and Light themes, accessibility controls, and keyboard navigation.

---

## 3. Architecture Diagram

```
┌────────────────────────────────────────────────────────────────────────┐
│                          User Web Workspace                            │
│    Responsive Chat UI · 10-Stage Pipeline Visualizer · History Drawer  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ HTTP / REST JSON API
┌───────────────────────────────────▼────────────────────────────────────┐
│                  Enhanced HTTP Server (app/server.py)                  │
│    Rate Limiting · Strict CSP Security Headers · JSON Export Endpoints │
└─────────────────┬──────────────────────────────────┬───────────────────┘
                  │                                  │
┌─────────────────▼────────────────┐   ┌─────────────▼───────────────────┐
│     Intent Engine (app/intent.py)│   │  Persistence (app/database.py)  │
│  - Deterministic Rule Fallback   │   │  - SQLite Database (WAL mode)   │
│  - Optional Structured LLM Plan  │   │  - Automatic Schema Migration   │
│  - Schema Field Discovery        │   │  - Honest Crash Recovery Engine │
└─────────────────┬────────────────┘   └─────────────▲───────────────────┘
                  │                                  │
┌─────────────────▼──────────────────────────────────┴───────────────────┐
│               Task Manager & Worker Pool (app/tasks.py)                │
│    - Bounded Task Queue (rejects queue flooding)                       │
│    - Thread Pool Concurrency Limits                                    │
│    - Real-time 10-Stage Event Tracking                                 │
└─────────────────┬──────────────────────────────────────────────────────┘
                  │
┌─────────────────▼──────────────────────────────────────────────────────┐
│            Approved CLI Registry & Runner (app/runner.py)              │
│    - Approved Tool Registry & Strict Flag Validation (app/registry.py) │
│    - Subprocess with shell=False & Minimal Environment Allowlist       │
│    - Streaming Incremental Output Capture (In-flight Byte Limits)      │
│    - Cross-Platform Process-Tree Kill (Windows & POSIX)                │
└─────────────────┬──────────────────────────────────────────────────────┘
                  │ sys.executable -I tools/site_crawler.py [args]
┌─────────────────▼──────────────────────────────────────────────────────┐
│       Security-Focused Crawler Subprocess (tools/site_crawler.py)      │
│    - Strict Same-Host Crawl Boundary & Robots.txt Enforcement          │
│    - Anti-SSRF Redirect Interceptor with Pre-Connection IP Checking    │
│    - Extraction: H1-H6, Canonical, Meta, Text, Links, Word Counts      │
│    - Structured Schema Extraction with Honest Null Values              │
└─────────────────┬──────────────────────────────────────────────────────┘
                  │ stdout: Valid JSON Document  |  stderr: Logs & Progress
┌─────────────────▼──────────────────────────────────────────────────────┐
│                Report & Verification (app/report.py)                   │
│    - Exit Code Verification & Strict JSON Schema Parsing               │
│    - Synthesizes Verifiable Extractive Summary                         │
│    - Guarantees Syntactically Valid JSON Delivery                      │
└─────────────────┬──────────────────────────────────────────────────────┘
                  │ Validated Crawler Output + Original User Query
┌─────────────────▼──────────────────────────────────────────────────────┐
│      Evidence-Grounded Intelligence Engine (app/intelligence.py)       │
│    - Operates Strictly AFTER Crawler Output & Schema Verification      │
│    - Zero Shell/Execution Capabilities (Pure Interpretation)           │
│    - Untrusted Evidence Delimiters & Output Grounding Checks          │
│    - Grounded Direct Answer, Website Overview, & Entity Analysis       │
│    - Contextual Findings, Limitations, & Transparent Evidence Labels   │
│    - Reuses Optional LLM API with Bounded 10s Timeout & Deterministic  │
│      Offline Fallback (Zero Crawl Data Loss Guarantee)                 │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 4. Technology Stack

- **Runtime & Language:** Python 3.11+ with FastAPI and Uvicorn (HTTP layer), plus Python Standard Library (`urllib`, `sqlite3`, `subprocess`, `html.parser`, `threading`, `queue`).
- **Database:** SQLite 3 with Write-Ahead Logging (`WAL`).
- **Frontend:** Vanilla JavaScript (ES6+), CSS3 Variables design system, HTML5 (zero frameworks, zero build steps, strict CSP).
- **Tooling & Tests:** Python `unittest` framework with deterministic local fixture servers.

---

## 5. Execution Workflow: The 10 Discrete Stages

Every task advances through 10 auditable backend stages:
1. `request_received`: Validated request enqueued with unique UUID.
2. `intent_interpreted`: Request parsed into task parameters and constraints.
3. `plan_prepared`: Multi-step execution plan synthesized.
4. `input_validated`: Target URL evaluated against Anti-SSRF and port policies.
5. `cli_selected`: Tool checked against approved registry.
6. `process_started`: Subprocess launched in isolated environment (`shell=False`).
7. `execution_running`: Tool executes real work; progress streamed to stderr.
8. `output_captured`: Streaming reader drains pipes up to in-flight limits.
9. `result_validated`: Output JSON document parsed and validated field-by-field.
10. `task_completed`: Extractive summary generated and verified payload delivered.

---

## 6. Approved CLI Integration & Extension

The system uses `app/registry.py` to register authorized CLI tools. Adding a new tool is straightforward:

```python
from app.registry import ApprovedTool, ArgumentSpec, register_tool

register_tool(
    ApprovedTool(
        name="pdf-extractor",
        script=TOOLS_DIR / "pdf_extractor.py",
        description="Extracts metadata and text from local documents.",
        max_timeout_s=60.0,
        max_output_bytes=1_000_000,
        argument_specs={
            "--file": ArgumentSpec(flag="--file", required=True),
            "--max-pages": ArgumentSpec(flag="--max-pages", arg_type=int, min_value=1, max_value=50),
        },
    )
)
```

Unapproved tools or arbitrary shell commands submitted by users or language models are rejected prior to execution.

---

## 7. Evidence-Grounded Website Intelligence

After crawler output is parsed, MAI-Chat runs an intelligence layer (`app/intelligence.py`) over any retrieved pages, including partial results. The crawler itself has no dependency on LLM reasoning.

### Architectural Guarantees:
- **Strict Separation of Concerns:** LLM or NLP reasoning is never placed inside the crawler subprocess. The crawler remains a fast, deterministic CLI tool.
- **Untrusted Data Handling:** Crawled content is placed in an explicitly untrusted evidence section in the LLM prompt. The intelligence component has no shell or CLI execution interface. Prompt delimiters are a mitigation, not a guarantee that every model will resist prompt injection.
- **Pure Offline Deterministic Mode:** If no LLM credentials (`LLM_API_KEY`) are configured, the engine performs deterministic evidence extraction, deriving entities, categories, contextual relevance, and citations with zero external calls.
- **Optional LLM Synthesis with Bounded Fallback:** When configured, calls an OpenAI-compatible completion API with a 10.0-second timeout, 32KB response limit, schema validation, and conservative checks for known page URLs, exact supporting quotes, answer-term overlap, and entity names. Responses that fail these checks fall back to deterministic analysis. These lexical checks do not prove semantic entailment.
- **Transparent Evidence Labels:** Evidence entries use the following labels (these are not calibrated probabilities):
  - `"supported"`: Explicitly verified in crawled excerpts.
  - `"partially supported"`: Related terms found, but incomplete coverage.
  - `"not found in the crawled content"`: Honest disclosure of missing evidence.
  *(Calibrated percentages or numeric probabilities are strictly avoided to eliminate false precision).*

### Structured Intelligence Response Sections:
1. **Direct Answer:** Directly addresses the user's specific prompt rather than simply repeating an extractive summary.
2. **Website Overview:** Explains what the site represents, its primary purpose, content categories, and relevance status (`relevant`, `partially_relevant`, `not_relevant`).
3. **Entity Candidates:** Reports names and categories derived from crawler metadata, structured fields, and a small technology keyword list. This is heuristic extraction, not comprehensive named-entity recognition.
4. **Contextual Findings:** Reports crawl-derived observations, relevance, crawl limitations, and unsupported conclusions. Relationships are left empty unless explicitly supported; co-occurrence alone is not a relationship.
5. **Evidence & Limitations:** Verifiable citations with supporting quotes and transparent confidence tags.

---

## 8. Conversation Threads & Follow-up Questions

MAI-Chat features a stateful, persistent **Threaded Chat System** that allows users to ask multi-turn follow-up questions about crawled websites without re-crawling or generating redundant network traffic.

### How It Works:
1. **Thread Persistence:**
   - Every conversation thread has an isolated ID, title, and message history stored durably in SQLite.
   - Threads, messages, and crawl memory survive server restarts.
   - Sidebar UI enables creating new chats, switching between threads, and deleting threads with confirmation.
2. **Crawl Memory & Intelligent Routing:**
   - When a user submits a prompt containing a URL (e.g. `Crawl https://example.com and summarize it`), the engine launches an approved CLI crawler subprocess and stores the validated result document in the thread's crawl memory.
   - When a user asks a follow-up question without a URL (e.g. `What is this domain used for?`), the engine detects the existing crawl memory and routes the query as a `followup`.
   - If a prompt has no URL and the thread has no prior crawl memory, the engine returns an immediate advisory message requesting a URL without launching any background task.
3. **Subprocess & Network Isolation:**
   - Follow-up questions execute **entirely in-process** via `app/intelligence.py` against the stored crawl memory.
   - The crawler subprocess is **not invoked** and the network is **never touched**.
   - The stage pipeline displays bypassed crawler stages as `"skipped"` ("Not needed: answered from stored crawl").
   - Results are labeled honestly in the UI and API: `"Answered from stored crawl of example.com. No new crawl."`
4. **Concurrency & Thread Busy Protection:**
   - A thread can execute at most one task at a time. Concurrent submissions to an active thread return `HTTP 409 Conflict` ("Wait for the current answer to finish before sending another message").
   - Maximum capacity is bounded at 200 threads (`HTTP 429` when full) and crawl memory is capped at 2MB per thread.

---

## 9. Security Controls & System Boundaries

Detailed threat models and defense-in-depth controls are documented in [docs/SECURITY.md](docs/SECURITY.md).

### Implemented Controls:
- **Approved CLI Catalog & Schema Enforcement:** Only tools registered in `app/registry.py` can be executed. Flags, types, ranges, allowed values, and required parameters are strictly validated; positional arguments, duplicate flags, and unapproved parameters are rejected.
- **`shell=False` Execution:** All subprocesses are launched with structured argument lists (`argv`) and `shell=False`. Raw user inputs or model-generated commands are never passed to a system shell, eliminating shell injection vectors.
- **Restricted Environment Allowlist:** The child process receives an explicit minimal environment allowlist (`CHILD_ENV_ALLOWLIST`), stripping system secrets, API keys, and internal developer test flags.
- **Bounded Streaming Output Capture:** Daemon stream readers cap stdout/stderr incrementally while reading chunks, preventing pipe deadlocks and memory flooding.
- **Process-Tree Termination:** Subprocesses are terminated cleanly on timeout or cancellation without leaving orphaned processes (Windows: `taskkill /F /T /PID`; POSIX: `os.killpg`).
- **Network-Layer SSRF & DNS Rebinding Controls:** IP-pinned socket connections (`PinnedHTTPConnection` / `PinnedHTTPSConnection`) resolve hostnames once per attempt, validate all returned IPv4/IPv6 addresses, reject mixed public/private answers, verify connected peer addresses via `getpeername()`, preserve TLS SNI/host verification, and disable ambient proxies. RFC 9309 compliant `robots.txt` enforcement disallows crawling on 5xx or connection failures.
- **Strict Destination Restrictions:** Initial URLs, discovered links, and redirects enforce HTTP/HTTPS schemes only, standard ports 80/443 only, no embedded credentials, and same-host boundaries.

### Real System Boundaries & Limitations:
- **Subprocess Isolation vs. OS Sandboxing:** Execution takes place inside standard OS child processes with a minimal environment and working directory isolation. The application does **not** provide kernel-level containerization (e.g., Docker/cgroups), hypervisor virtualization (e.g., gVisor/Firecracker), or OS-level restricted security tokens (e.g., Windows AppContainer, Linux seccomp-bpf). Child tools execute with the permissions of the host user running the Python server.
- **Deployment Assumptions & Localhost Default:** The application defaults to binding strictly to `127.0.0.1`. It is designed for single-user local deployment or deployment behind an authenticated, TLS-terminating reverse proxy. It does not provide multi-tenant isolation.
- **Offline Testing Bypass:** `BUILDSPRINT_ALLOW_PRIVATE_TARGETS=1` is restricted to local offline testing on loopback; startup safety checks prevent the server from binding to non-loopback interfaces if enabled.

---

## 10. Configuration & Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `HOST` | `127.0.0.1` | Server bind host. Keep on localhost unless behind authenticated reverse-proxy. |
| `PORT` | `8000` | HTTP port. |
| `MAI_DB_PATH` | `data/mai_chat.db` | Location of persistent SQLite database. |
| `MAI_MAX_WORKERS` | `2` | Worker pool concurrency limit (sized for 512 MB RAM budget). |
| `MAI_QUEUE_CAPACITY` | `50` | Maximum queued tasks before returning HTTP 429. |
| `LLM_API_KEY` | *unset* | Optional legacy API key; routed through the shared `app/llm.py` client (quotas, pacing, cooldowns, cache). |
| `LLM_API_BASE` | `https://api.openai.com/v1` | Optional legacy API base URL. |
| `LLM_MODEL` | `gpt-3.5-turbo` | Optional legacy model name. |
| `LLM_ENABLED` | `1` | Set to `0` to disable **all** external LLM calls (planner, legacy, and Phase 5A). |
| `LLM_PROVIDERS` | `groq,gemini` | Ordered provider chain for grounded follow-up answers and planner fallback. |
| `GROQ_API_KEY` / `GROQ_API` | *unset* | Groq API key (`gsk_*`). `qwen/qwen3.8-27b` limits: 30 RPM, 1,000 RPD, 8,000 TPM, 200,000 TPD. |
| `GROQ_MODEL` | `qwen/qwen3.8-27b` | Groq model identifier. |
| `GROQ_RPM_LIMIT` | `30` | Groq requests-per-minute pacing limit (80% threshold). |
| `GROQ_TPM_LIMIT` / `GROQ_TPD_LIMIT` | `8000` / `200000` | Estimated Groq token-per-minute / token-per-day limits (80% pacing threshold). |
| `GEMINI_API_KEY` / `GEMINI_API` | *unset* | Google Gemini API key (`AIza*`). `gemini-2.5-flash` limits: 10 RPM, 250,000 TPM, 250–500 RPD; `gemini-3.5-flash-lite` limits: 15 RPM, 250,000 TPM, 1,000 RPD. |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini OpenAI-compatible model identifier. |
| `GEMINI_RPM_LIMIT` | `10` | Gemini requests-per-minute pacing limit (set `15` in Render for `gemini-3.5-flash-lite`). |
| `GEMINI_TPM_LIMIT` / `GEMINI_TPD_LIMIT` | `250000` / `1000000` | Estimated Gemini token-per-minute / token-per-day limits (for `gemini-3.5-flash-lite` in Render, set `GEMINI_MODEL=gemini-3.5-flash-lite`, `GEMINI_RPM_LIMIT=15`, `GEMINI_TPM_LIMIT=250000`, `GEMINI_TPD_LIMIT=1000000`). |
| `LLM_PROMPT_CHAR_BUDGET` | `8000` | Max retrieved chunk characters per LLM prompt (~2,000 tokens). |
| `LLM_MAX_TOKENS` | `700` | Max completion tokens per grounded answer LLM call. |
| `LLM_PLANNER_MAX_TOKENS` | `300` | Max completion tokens per function-calling planner LLM call. |
| `LLM_PLANNER_TIMEOUT_S` / `LLM_PLANNER_TOTAL_BUDGET_S` | `8.0` / `12.0` | Per-provider and total timeout budgets (seconds) for planner LLM calls. |
| `LLM_PLANNER_CACHE_MAX_ENTRIES` / `LLM_PLANNER_CACHE_TTL_S` | `200` / `300` | In-memory per-session planner cache size and TTL (seconds). |
| `LLM_GLOBAL_DAILY_BUDGET` | `200` | Best-effort global daily LLM call budget; degrades to `extractive` / `rules` when hit. |
| `LLM_SESSION_HOURLY_LIMIT` | `10` | Per-session hourly LLM call limit; degrades to `extractive` / `rules` when hit. |
| `LLM_SESSION_DAILY_LIMIT` | `25` | Per-session daily LLM call limit; degrades to `extractive` / `rules` when hit. |
| `LLM_CACHE_MAX_ENTRIES` / `LLM_CACHE_TTL_S` | `200` / `3600` | In-memory per-session/thread answer cache size and TTL (seconds). |
| `BUILDSPRINT_ALLOW_PRIVATE_TARGETS` | *unset* | **Offline testing only.** Allows crawling `127.0.0.1` fixture servers. |
| `SESSION_SECRET` | *ephemeral* | HMAC-SHA256 secret for signing `mai_session` cookies. |
| `SESSION_TTL_DAYS` | `7` | Sliding anonymous session expiration in days. |
| `TRUSTED_PROXY_COUNT` | `0` | Trusted reverse-proxy hop count (`1` on Render) for `X-Forwarded-For` and `X-Forwarded-Proto`. |
| `MAX_THREADS_PER_SESSION` | `20` | Maximum threads per session. |
| `MAX_ACTIVE_CRAWLS_PER_SESSION` | `1` | Maximum concurrent active crawls per session. |
| `MAX_CRAWLS_PER_SESSION_PER_HOUR` | `10` | Maximum crawls per session per hour. |
| `MAX_NEW_SESSIONS_PER_IP_PER_HOUR` | `30` | Maximum new persisted sessions created per IP per hour. |
| `ALLOWED_ORIGINS` | *unset* | Optional comma-separated allowed `Origin` values for CSRF checks. |
| `METRICS_TOKEN` | *unset* | Optional Bearer token for `GET /metrics` (`401`/`403` on auth failure). When unset, `/metrics` returns `404` for non-loopback proxy-aware client IPs. |
| `MAI_TASK_TIMEOUT_S` | `90` | Fallback wall-clock timeout per tool subprocess in seconds. |
| `MAI_CRAWL_TIMEOUT_S` | `120` | Wall-clock timeout for `site-crawler` subprocess in seconds (`10..300`). |
| `MAI_CRAWL_WALL_DEADLINE_S` | `100` | Internal crawler wall-clock deadline in seconds (`10..280`). |
| `MAI_CRAWL_MAX_TOTAL_PAGES` | `25` | Default total page cap across primary and external hosts (`1..100`). |
| `MAI_CRAWL_MAX_PRIMARY_PAGES` | `15` | Primary-site page cap (`1..50`). |
| `MAI_CRAWL_MAX_EXTERNAL_HOSTS` | `5` | Max external hosts discovered from primary pages (`0..20`; `0` disables external crawling). |
| `MAI_CRAWL_MAX_PAGES_PER_EXTERNAL` | `3` | Max pages crawled per external host (`1..10`). |
| `MAI_CRAWL_MIN_HOST_DELAY_S` | `1.0` | Minimum per-host politeness delay in seconds (`0..5`). |
| `MAI_CRAWL_MAX_CRAWL_DELAY_S` | `5.0` | Maximum `Crawl-delay` honoured from `robots.txt` (`0..15`). |
| `MAI_CRAWL_MAX_PAGE_TEXT_CHARS` | `60000` | Max extracted characters per page (`1000..200000`). |
| `MAI_CRAWL_MAX_PAGE_TEXT_BYTES` | `120000` | Max extracted UTF-8 bytes per page (`2000..500000`). |
| `MAI_CRAWL_MAX_EMITTED_BYTES` | `2500000` | Cumulative NDJSON stdout byte budget before clean partial stop (`100000..5000000`). |
| `MAI_CRAWL_MAX_URLS_PER_PATH` | `5` | Max distinct query-string URLs crawled per path (`1..50`). |
| `MAI_CRAWL_SITEMAP_MAX_BYTES` | `2000000` | Max compressed sitemap file size in bytes (`10000..10000000`). |
| `MAI_CRAWL_SITEMAP_MAX_DECOMPRESSED_BYTES` | `5000000` | Max decompressed `.xml.gz` sitemap size in bytes (`10000..20000000`). |
| `MAI_CRAWL_SITEMAP_MAX_URLS` | `500` | Max URLs read per sitemap (`10..5000`). |
| `MAI_CRAWL_SITEMAP_MAX_FETCHES` | `5` | Max sitemap fetches per crawl (`0..20`). |
| `MAI_SESSION_MAX_PAGE_TEXT_BYTES` | `5000000` | Per-session `crawl_pages` UTF-8 text storage cap (`100000..50000000`). |
| `MAI_THREAD_MAX_PAGE_TEXT_BYTES` | `2000000` | Per-thread `crawl_pages` UTF-8 text storage cap (`100000..20000000`). |
| `MAI_MAX_OUTPUT_BYTES` | `2000000` | Combined stdout+stderr byte cap before terminating the tool subprocess. |
| `MAI_RLIMIT_CPU_S` | `60` | Linux `RLIMIT_CPU` seconds per tool subprocess. |
| `MAI_RLIMIT_AS_MB` | `160` | Linux `RLIMIT_AS` virtual address space cap (MB) per tool subprocess. |
| `MAI_RLIMIT_NOFILE` | `64` | Linux `RLIMIT_NOFILE` open file descriptor cap per tool subprocess. |
| `MAI_RLIMIT_NPROC` | `64` | Linux `RLIMIT_NPROC` process/thread cap for UID `10001`. |
| `MAI_RLIMIT_FSIZE_MB` | `10` | Linux `RLIMIT_FSIZE` max file write size (MB) per tool subprocess. |

---

## 11. Installation & Running

### Requirements
- **Python 3.11+** with `fastapi`, `uvicorn`, and `certifi` (pinned in [requirements.txt](requirements.txt)).

### Quick Start
```bash
# 1. Clone repository
git clone https://github.com/Hemanthsai456/MAI-Chat.git && cd MAI-Chat

# 2. Run the application
python -m app.server

# 3. Open browser
http://127.0.0.1:8000
```

---

## 12. Automated Testing

The automated test suite runs offline without requiring open internet access:

```bash
# Run all tests (the exact count depends on the current test suite)
python -m unittest discover -s tests -p "test_*.py"
```

To run the optional public internet verification against `example.com`:

```bash
python -c "import os, subprocess, sys; proc = subprocess.run([sys.executable, '-m', 'unittest', 'tests.test_app.LiveExampleDotComTest'], env=dict(os.environ, RUN_LIVE_TESTS='1'), check=True)"
```

---

## 13. Mandatory Demonstration Instructions

1. Start the server: `python -m app.server`.
2. Open `http://127.0.0.1:8000`.
3. Submit the prompt:
   ```text
   Crawl https://example.com, extract the important information, give me a summary, and return the extracted data in JSON format.
   ```
4. Observe:
   - The generated execution plan.
   - The 10-stage real-time progress visualizer.
   - The verified extractive summary.
   - The formatted structured JSON payload.
   - The execution metadata (exit code 0, tool duration, stderr output).
5. Click **Download JSON**, **Download Markdown**, or **Export CSV** to verify result export.

---

## 14. Additional Documentation

- [System Architecture](docs/ARCHITECTURE.md)
- [Security Architecture & Threat Model](docs/SECURITY.md)
- [REST API Reference](docs/API.md)
- [Demonstration Guide & Video Script](docs/DEMO_GUIDE.md)

---

## 15. AI Tools & External Services Disclosure

- **Development Assistant:** Antigravity / Gemini (Google DeepMind), utilized for codebase review, refactoring, cross-platform stabilization, and test expansion.
- **Runtime Dependencies:** Zero external AI services required at runtime. Uses a deterministic rule-based intent parser and extractive summarization by default. An optional LLM planner is available when configured by the user via environment variables.
- **Target Network:** Public websites explicitly requested by the user. No telemetry, third-party analytics, or external CDNs.
