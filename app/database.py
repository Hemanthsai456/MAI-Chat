"""SQLite persistence layer with versioned migrations for MAI-Chat task lifecycle.

Guarantees durable task tracking and stage restoration across server restarts.
Interrupted executions are honestly marked as interrupted/failed, never successful.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generator

from .retrieval import (
    build_fts_match_query,
    chunk_page_text,
    diversify_chunks,
    score_chunks_fallback,
    strip_cross_page_boilerplate,
    tokenize_query,
)

log = logging.getLogger("buildsprint.database")

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "mai_chat.db"

_WARNED_ENV_VARS: set[str] = set()


def _env_int_bounded(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        if name not in _WARNED_ENV_VARS:
            _WARNED_ENV_VARS.add(name)
            log.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
        return default
    if val < min_val or val > max_val:
        if name not in _WARNED_ENV_VARS:
            _WARNED_ENV_VARS.add(name)
            log.warning("%s=%d out of range [%d, %d]; using default %d", name, val, min_val, max_val, default)
        return default
    return val


def get_session_max_page_text_bytes() -> int:
    return _env_int_bounded("MAI_SESSION_MAX_PAGE_TEXT_BYTES", 5_000_000, 100_000, 50_000_000)


def get_thread_max_page_text_bytes() -> int:
    return _env_int_bounded("MAI_THREAD_MAX_PAGE_TEXT_BYTES", 2_000_000, 100_000, 20_000_000)


@dataclass
class TaskRecord:
    id: str
    prompt: str
    task_type: str
    target_url: str
    status: str
    tool: str
    created_at: float
    started_at: float | None = None
    completed_at: float | None = None
    duration_s: float | None = None
    exit_code: int | None = None
    intent_json: str = "{}"
    plan_json: str = "{}"
    result_json: str | None = None
    error_json: str | None = None
    progress_json: str = "[]"
    stages_json: str = "[]"
    thread_id: str | None = None
    session_id: str | None = None

    @property
    def intent(self) -> dict[str, Any]:
        try:
            return json.loads(self.intent_json)
        except Exception:
            return {}

    @property
    def plan(self) -> dict[str, Any]:
        try:
            return json.loads(self.plan_json)
        except Exception:
            return {}

    @property
    def result(self) -> dict[str, Any] | None:
        if not self.result_json:
            return None
        try:
            return json.loads(self.result_json)
        except Exception:
            return None

    @property
    def progress(self) -> list[str]:
        try:
            return json.loads(self.progress_json)
        except Exception:
            return []

    @property
    def stages(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self.stages_json)
        except Exception:
            return []


# ---------------------------------------------------------------------------
# Versioned Database Migrations
# ---------------------------------------------------------------------------

def _migration_v1(conn: sqlite3.Connection) -> None:
    """Version 1: Create base tasks table and indexes."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            prompt TEXT NOT NULL,
            task_type TEXT NOT NULL,
            target_url TEXT NOT NULL,
            status TEXT NOT NULL,
            tool TEXT NOT NULL,
            created_at REAL NOT NULL,
            started_at REAL,
            completed_at REAL,
            duration_s REAL,
            exit_code INTEGER,
            intent_json TEXT NOT NULL DEFAULT '{}',
            plan_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT,
            error_json TEXT,
            progress_json TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")


def _migration_v2(conn: sqlite3.Connection) -> None:
    """Version 2: Add stages_json column to tasks table for timeline persistence."""
    cursor = conn.execute("PRAGMA table_info(tasks)")
    columns = [row[1] for row in cursor.fetchall()]
    if "stages_json" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN stages_json TEXT NOT NULL DEFAULT '[]'")


def _migration_v3(conn: sqlite3.Connection) -> None:
    """Version 3: Add conversation threads, thread messages, and thread_id on tasks."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id          TEXT PRIMARY KEY,
            title       TEXT NOT NULL DEFAULT '',
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL,
            context_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_threads_updated ON threads(updated_at DESC)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS thread_messages (
            id          TEXT PRIMARY KEY,
            thread_id   TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content     TEXT NOT NULL,
            task_id     TEXT,
            created_at  REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_messages_thread ON thread_messages(thread_id, created_at)")

    cursor = conn.execute("PRAGMA table_info(tasks)")
    columns = [row[1] for row in cursor.fetchall()]
    if "thread_id" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN thread_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_thread_id ON tasks(thread_id)")


def _migration_v4(conn: sqlite3.Connection) -> None:
    """Version 4: Add sessions table and session_id ownership columns on threads and tasks."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id           TEXT PRIMARY KEY,
            created_at   REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            expires_at   REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at)")

    t_cols = [row[1] for row in conn.execute("PRAGMA table_info(threads)").fetchall()]
    if "session_id" not in t_cols:
        conn.execute("ALTER TABLE threads ADD COLUMN session_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_threads_session_id ON threads(session_id)")

    task_cols = [row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()]
    if "session_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN session_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id)")


def _migration_v5(conn: sqlite3.Connection) -> None:
    """Version 5: Add crawl_pages table for full-text page storage with unique (task_id, final_url)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crawl_pages (
            id            TEXT PRIMARY KEY,
            task_id       TEXT NOT NULL,
            thread_id     TEXT,
            session_id    TEXT NOT NULL,
            url           TEXT NOT NULL,
            final_url     TEXT NOT NULL,
            canonical_url TEXT,
            host          TEXT NOT NULL,
            origin        TEXT NOT NULL,
            parent_url    TEXT,
            depth         INTEGER NOT NULL,
            status        INTEGER,
            content_type  TEXT,
            title         TEXT NOT NULL DEFAULT '',
            description   TEXT NOT NULL DEFAULT '',
            lang          TEXT NOT NULL DEFAULT '',
            headings_json TEXT NOT NULL DEFAULT '[]',
            text          TEXT NOT NULL DEFAULT '',
            text_chars    INTEGER NOT NULL DEFAULT 0,
            truncated     INTEGER NOT NULL DEFAULT 0,
            content_hash  TEXT NOT NULL DEFAULT '',
            js_suspected  INTEGER NOT NULL DEFAULT 0,
            noindex       INTEGER NOT NULL DEFAULT 0,
            fetched_at    REAL NOT NULL,
            bytes         INTEGER NOT NULL DEFAULT 0,
            UNIQUE(task_id, final_url)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_pages_session ON crawl_pages(session_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_pages_thread ON crawl_pages(thread_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_pages_task ON crawl_pages(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_pages_hash ON crawl_pages(content_hash)")


def _check_fts5_supported(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x)")
        conn.execute("DROP TABLE IF EXISTS _fts5_probe")
        return True
    except sqlite3.OperationalError:
        return False


def _migration_v6(conn: sqlite3.Connection) -> None:
    """Version 6: Add crawl_chunks table and FTS5 external-content index with triggers."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crawl_chunks (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_uid    TEXT NOT NULL UNIQUE,
            page_id      TEXT NOT NULL,
            task_id      TEXT NOT NULL,
            thread_id    TEXT,
            session_id   TEXT NOT NULL,
            url          TEXT NOT NULL,
            title        TEXT NOT NULL DEFAULT '',
            heading_path TEXT NOT NULL DEFAULT '',
            origin       TEXT NOT NULL DEFAULT 'primary',
            chunk_index  INTEGER NOT NULL,
            text         TEXT NOT NULL,
            text_bytes   INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_chunks_session_thread ON crawl_chunks(session_id, thread_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_chunks_task ON crawl_chunks(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_chunks_page ON crawl_chunks(page_id)")

    if _check_fts5_supported(conn):
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS crawl_chunks_fts USING fts5(
                text, title, heading_path,
                content='crawl_chunks',
                content_rowid='id',
                tokenize='unicode61'
            )
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_crawl_chunks_ai AFTER INSERT ON crawl_chunks BEGIN
                INSERT INTO crawl_chunks_fts(rowid, text, title, heading_path)
                VALUES (new.id, new.text, new.title, new.heading_path);
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_crawl_chunks_ad AFTER DELETE ON crawl_chunks BEGIN
                INSERT INTO crawl_chunks_fts(crawl_chunks_fts, rowid, text, title, heading_path)
                VALUES ('delete', old.id, old.text, old.title, old.heading_path);
            END
            """
        )


MIGRATIONS = [
    (1, "Create base tasks table and indexes", _migration_v1),
    (2, "Add stages_json column for historical stage timeline persistence", _migration_v2),
    (3, "Add conversation threads and thread messages", _migration_v3),
    (4, "Add anonymous sessions table and session_id ownership columns", _migration_v4),
    (5, "Add crawl_pages table for full-text page storage", _migration_v5),
    (6, "Add crawl_chunks table and FTS5 index", _migration_v6),
]


class Database:
    """Manages SQLite connections, schema initialization, versioned migrations, and transactional queries."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            env_path = os.environ.get("MAI_DB_PATH")
            self.db_path = Path(env_path) if env_path else DEFAULT_DB_PATH
        else:
            self.db_path = Path(db_path)

        self._mem_conn: sqlite3.Connection | None = None
        self._mem_lock = threading.RLock()
        self.fts5_available = False
        if str(self.db_path) == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            self._mem_conn.row_factory = sqlite3.Row
            self._mem_conn.execute("PRAGMA foreign_keys = ON")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._init_db()

    def close(self) -> None:
        """Safely close database connections and release file locks."""
        if self._mem_conn:
            try:
                self._mem_conn.close()
            except Exception:
                pass
            self._mem_conn = None

    @contextlib.contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager that ensures connections and file handles are safely managed."""
        if self._mem_conn is not None:
            with self._mem_lock:
                self._mem_conn.execute("PRAGMA foreign_keys = ON")
                yield self._mem_conn
            return

        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
            isolation_level=None,  # autocommit mode
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            yield conn
        finally:
            conn.close()

    def ping(self) -> bool:
        """Return True if SQLite responds to a trivial SELECT 1 query."""
        with self._connection() as conn:
            row = conn.execute("SELECT 1").fetchone()
            return row is not None and row[0] == 1

    def _init_db(self) -> None:
        """Execute versioned database migrations in order."""
        with self._connection() as conn:
            self.fts5_available = _check_fts5_supported(conn)
            if not self.fts5_available:
                log.warning("SQLite FTS5 is unavailable; retrieval will use Python token-overlap fallback.")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_versions (
                    version INTEGER PRIMARY KEY,
                    applied_at REAL NOT NULL,
                    description TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # Ensure description column exists if table was created in an earlier session
            cursor = conn.execute("PRAGMA table_info(schema_versions)")
            cols = [row["name"] for row in cursor.fetchall()]
            if "description" not in cols:
                conn.execute("ALTER TABLE schema_versions ADD COLUMN description TEXT NOT NULL DEFAULT ''")

            cursor = conn.execute("SELECT version FROM schema_versions ORDER BY version ASC")
            applied = {row["version"] for row in cursor.fetchall()}

            for ver, desc, migration_func in MIGRATIONS:
                if ver not in applied:
                    log.info("Applying database migration v%d: %s", ver, desc)
                    migration_func(conn)
                    conn.execute(
                        "INSERT INTO schema_versions (version, applied_at, description) VALUES (?, ?, ?)",
                        (ver, time.time(), desc),
                    )

    def recover_interrupted_tasks(self) -> int:
        """On startup, any tasks left in 'running' or 'queued' state are honestly marked interrupted."""
        with self._connection() as conn:
            now = time.time()
            cursor = conn.execute(
                """
                SELECT id, progress_json, stages_json FROM tasks WHERE status IN ('queued', 'running')
                """
            )
            interrupted = cursor.fetchall()
            for row in interrupted:
                task_id = row["id"]
                try:
                    prog = json.loads(row["progress_json"])
                except Exception:
                    prog = []
                prog.append("Server restarted while task was in progress; marked as interrupted.")

                # Mark any active stage as failed
                try:
                    stages = json.loads(row["stages_json"])
                    for s in stages:
                        if s.get("status") == "active":
                            s["status"] = "failed"
                            s["detail"] = "Interrupted by server restart"
                except Exception:
                    stages = []

                error_doc = {
                    "task_status": "failed",
                    "banner": {
                        "kind": "error",
                        "text": "Task was interrupted by a server restart before completion.",
                    },
                    "summary": None,
                    "json": None,
                    "errors": [{"url": "", "error": "Server restarted during execution"}],
                    "execution": {"exit_code": -1, "interrupted": True},
                }
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'failed',
                        completed_at = ?,
                        result_json = ?,
                        error_json = ?,
                        progress_json = ?,
                        stages_json = ?
                    WHERE id = ?
                    """,
                    (
                        now,
                        json.dumps(error_doc),
                        json.dumps(error_doc["errors"]),
                        json.dumps(prog),
                        json.dumps(stages),
                        task_id,
                    ),
                )
            if interrupted:
                log.info("Recovered %d interrupted tasks upon database startup.", len(interrupted))
            return len(interrupted)

    def save_task(self, record: TaskRecord) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO tasks (
                    id, prompt, task_type, target_url, status, tool,
                    created_at, started_at, completed_at, duration_s, exit_code,
                    intent_json, plan_json, result_json, error_json, progress_json, stages_json, thread_id, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.prompt,
                    record.task_type,
                    record.target_url,
                    record.status,
                    record.tool,
                    record.created_at,
                    record.started_at,
                    record.completed_at,
                    record.duration_s,
                    record.exit_code,
                    record.intent_json,
                    record.plan_json,
                    record.result_json,
                    record.error_json,
                    record.progress_json,
                    record.stages_json,
                    record.thread_id,
                    record.session_id,
                ),
            )

    def update_task_progress(self, task_id: str, status: str | None, progress_line: str | None) -> None:
        with self._connection() as conn:
            row = conn.execute("SELECT status, progress_json, started_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            new_status = status or row["status"]
            started_at = row["started_at"]
            if new_status == "running" and not started_at:
                started_at = time.time()
            try:
                prog = json.loads(row["progress_json"])
            except Exception:
                prog = []
            if progress_line:
                prog.append(progress_line)

            conn.execute(
                """
                UPDATE tasks
                SET status = ?, started_at = ?, progress_json = ?
                WHERE id = ?
                """,
                (new_status, started_at, json.dumps(prog), task_id),
            )

    def update_task_stages(self, task_id: str, stages_dict: list[dict[str, Any]]) -> None:
        with self._connection() as conn:
            conn.execute(
                "UPDATE tasks SET stages_json = ? WHERE id = ?",
                (json.dumps(stages_dict), task_id),
            )

    def complete_task(
        self,
        task_id: str,
        status: str,
        result: dict[str, Any],
        duration_s: float | None = None,
        exit_code: int | None = None,
        error_details: list[dict] | None = None,
        stages_dict: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._connection() as conn:
            row = conn.execute("SELECT progress_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            try:
                prog = json.loads(row["progress_json"])
            except Exception:
                prog = []
            banner_text = result.get("banner", {}).get("text", status)
            prog.append(f"Finished: {banner_text}")
            now = time.time()

            if stages_dict is not None:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        completed_at = ?,
                        duration_s = ?,
                        exit_code = ?,
                        result_json = ?,
                        error_json = ?,
                        progress_json = ?,
                        stages_json = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        now,
                        duration_s,
                        exit_code,
                        json.dumps(result),
                        json.dumps(error_details or []),
                        json.dumps(prog),
                        json.dumps(stages_dict),
                        task_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        completed_at = ?,
                        duration_s = ?,
                        exit_code = ?,
                        result_json = ?,
                        error_json = ?,
                        progress_json = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        now,
                        duration_s,
                        exit_code,
                        json.dumps(result),
                        json.dumps(error_details or []),
                        json.dumps(prog),
                        task_id,
                    ),
                )

    def get_task(self, task_id: str, session_id: str | None = None) -> TaskRecord | None:
        with self._connection() as conn:
            if session_id is not None:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE id = ? AND session_id = ?",
                    (task_id, session_id),
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return None
            keys = row.keys()
            return TaskRecord(
                id=row["id"],
                prompt=row["prompt"],
                task_type=row["task_type"],
                target_url=row["target_url"],
                status=row["status"],
                tool=row["tool"],
                created_at=row["created_at"],
                started_at=row["started_at"],
                completed_at=row["completed_at"],
                duration_s=row["duration_s"],
                exit_code=row["exit_code"],
                intent_json=row["intent_json"],
                plan_json=row["plan_json"],
                result_json=row["result_json"],
                error_json=row["error_json"],
                progress_json=row["progress_json"],
                stages_json=row["stages_json"] if "stages_json" in keys else "[]",
                thread_id=row["thread_id"] if "thread_id" in keys else None,
                session_id=row["session_id"] if "session_id" in keys else None,
            )

    def list_tasks(
        self,
        limit: int = 50,
        offset: int = 0,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        bounded_limit = min(max(limit, 1), 200)
        bounded_offset = max(offset, 0)
        with self._connection() as conn:
            if session_id is not None:
                cursor = conn.execute(
                    """
                    SELECT id, prompt, task_type, target_url, status, tool,
                           created_at, started_at, completed_at, duration_s, exit_code, thread_id
                    FROM tasks
                    WHERE session_id = ?
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (session_id, bounded_limit, bounded_offset),
                )
            else:
                cursor = conn.execute(
                    """
                    SELECT id, prompt, task_type, target_url, status, tool,
                           created_at, started_at, completed_at, duration_s, exit_code, thread_id
                    FROM tasks
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (bounded_limit, bounded_offset),
                )
            results = []
            for r in cursor.fetchall():
                results.append({
                    "id": r["id"],
                    "prompt": r["prompt"],
                    "task_type": r["task_type"],
                    "target_url": r["target_url"],
                    "status": r["status"],
                    "tool": r["tool"],
                    "created_at": r["created_at"],
                    "started_at": r["started_at"],
                    "completed_at": r["completed_at"],
                    "duration_s": r["duration_s"],
                    "exit_code": r["exit_code"],
                    "thread_id": r["thread_id"] if "thread_id" in r.keys() else None,
                })
            return results

    def count_recent_crawls(self, session_id: str, since_ts: float) -> int:
        """Count non-followup crawl tasks created by a session since the given timestamp."""
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM tasks
                WHERE session_id = ? AND task_type != 'thread_followup' AND created_at >= ?
                """,
                (session_id, since_ts),
            ).fetchone()
            return row["total"] if row else 0

    # -----------------------------------------------------------------------
    # Conversation Threads & Thread Messages
    # -----------------------------------------------------------------------

    def create_thread(
        self,
        thread_id: str,
        title: str = "",
        now: float | None = None,
        session_id: str | None = None,
    ) -> None:
        """Create a new conversation thread."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO threads (id, title, created_at, updated_at, context_json, session_id)
                VALUES (?, ?, ?, ?, '{}', ?)
                """,
                (thread_id, (title or "")[:80], now, now, session_id),
            )

    def list_threads(
        self,
        limit: int = 50,
        offset: int = 0,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List threads with message count and target URL ordered by updated_at DESC."""
        bounded_limit = min(max(limit, 1), 200)
        bounded_offset = max(offset, 0)
        with self._connection() as conn:
            if session_id is not None:
                cursor = conn.execute(
                    """
                    SELECT t.id, t.title, t.created_at, t.updated_at, t.context_json,
                           (SELECT COUNT(*) FROM thread_messages m WHERE m.thread_id = t.id) AS message_count
                    FROM threads t
                    WHERE t.session_id = ?
                    ORDER BY t.updated_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (session_id, bounded_limit, bounded_offset),
                )
            else:
                cursor = conn.execute(
                    """
                    SELECT t.id, t.title, t.created_at, t.updated_at, t.context_json,
                           (SELECT COUNT(*) FROM thread_messages m WHERE m.thread_id = t.id) AS message_count
                    FROM threads t
                    ORDER BY t.updated_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (bounded_limit, bounded_offset),
                )
            results = []
            for r in cursor.fetchall():
                context = {}
                try:
                    context = json.loads(r["context_json"])
                except Exception:
                    pass
                results.append({
                    "id": r["id"],
                    "title": r["title"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "message_count": r["message_count"],
                    "target_url": context.get("target_url", ""),
                })
            return results

    def get_thread(self, thread_id: str, session_id: str | None = None) -> dict[str, Any] | None:
        """Retrieve thread metadata, parsed crawl memory context, and message count."""
        with self._connection() as conn:
            if session_id is not None:
                row = conn.execute(
                    """
                    SELECT t.id, t.title, t.created_at, t.updated_at, t.context_json,
                           (SELECT COUNT(*) FROM thread_messages m WHERE m.thread_id = t.id) AS message_count
                    FROM threads t
                    WHERE t.id = ? AND t.session_id = ?
                    """,
                    (thread_id, session_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT t.id, t.title, t.created_at, t.updated_at, t.context_json,
                           (SELECT COUNT(*) FROM thread_messages m WHERE m.thread_id = t.id) AS message_count
                    FROM threads t
                    WHERE t.id = ?
                    """,
                    (thread_id,),
                ).fetchone()
            if not row:
                return None
            context = {}
            try:
                context = json.loads(row["context_json"])
            except Exception:
                pass
            return {
                "id": row["id"],
                "title": row["title"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "message_count": row["message_count"],
                "target_url": context.get("target_url", ""),
                "context": context,
                "has_crawl_memory": bool(context.get("crawl_doc")),
            }

    def delete_thread(self, thread_id: str, session_id: str | None = None) -> bool:
        """Delete thread and explicitly remove its messages in a single transaction."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if session_id is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM threads WHERE id = ? AND session_id = ?",
                        (thread_id, session_id),
                    ).fetchone()
                    if not exists:
                        conn.execute("COMMIT")
                        return False
                    conn.execute("DELETE FROM crawl_chunks WHERE thread_id = ?", (thread_id,))
                    conn.execute("DELETE FROM crawl_pages WHERE thread_id = ?", (thread_id,))
                    conn.execute("DELETE FROM thread_messages WHERE thread_id = ?", (thread_id,))
                    cursor = conn.execute(
                        "DELETE FROM threads WHERE id = ? AND session_id = ?",
                        (thread_id, session_id),
                    )
                else:
                    conn.execute("DELETE FROM crawl_chunks WHERE thread_id = ?", (thread_id,))
                    conn.execute("DELETE FROM crawl_pages WHERE thread_id = ?", (thread_id,))
                    conn.execute("DELETE FROM thread_messages WHERE thread_id = ?", (thread_id,))
                    cursor = conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
                conn.execute("COMMIT")
                return cursor.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def update_thread_title(self, thread_id: str, title: str, now: float | None = None) -> None:
        """Update thread title."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            conn.execute(
                "UPDATE threads SET title = ?, updated_at = ? WHERE id = ?",
                ((title or "")[:80], now, thread_id),
            )

    def update_thread_context(self, thread_id: str, context: dict, now: float | None = None) -> None:
        """Update thread crawl memory context under bounded memory limits."""
        now = now if now is not None else time.time()
        cleaned_context = dict(context)

        # Enforce crawl_doc 2MB cap
        if "crawl_doc" in cleaned_context and cleaned_context["crawl_doc"]:
            try:
                raw_json = json.dumps(cleaned_context["crawl_doc"], ensure_ascii=False)
                if len(raw_json.encode("utf-8")) > 2_000_000:
                    cleaned_context["crawl_doc"] = None
                    cleaned_context["crawl_doc_oversized"] = True
            except Exception:
                pass

        # Cap history at last 20 entries, each content <= 1000 chars
        if "history" in cleaned_context and isinstance(cleaned_context["history"], list):
            capped = []
            for item in cleaned_context["history"][-20:]:
                if isinstance(item, dict):
                    capped.append({
                        "role": str(item.get("role", "user")),
                        "content": str(item.get("content", ""))[:1000],
                    })
            cleaned_context["history"] = capped

        with self._connection() as conn:
            conn.execute(
                "UPDATE threads SET context_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(cleaned_context), now, thread_id),
            )

    def add_thread_message(
        self,
        message_id: str,
        thread_id: str,
        role: str,
        content: str,
        task_id: str | None = None,
        now: float | None = None,
    ) -> None:
        """Record message in thread and bump updated_at timestamp."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO thread_messages (id, thread_id, role, content, task_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (message_id, thread_id, role, (content or "")[:1000], task_id, now),
            )
            conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))

    def list_thread_messages(self, thread_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """List messages in a thread in chronological order."""
        with self._connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, thread_id, role, content, task_id, created_at
                FROM thread_messages
                WHERE thread_id = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (thread_id, min(max(limit, 1), 500)),
            )
            results = []
            for r in cursor.fetchall():
                results.append({
                    "id": r["id"],
                    "thread_id": r["thread_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "task_id": r["task_id"],
                    "created_at": r["created_at"],
                })
            return results

    def count_threads(self, session_id: str | None = None) -> int:
        """Count total threads for capacity limits."""
        with self._connection() as conn:
            if session_id is not None:
                row = conn.execute(
                    "SELECT COUNT(*) AS total FROM threads WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS total FROM threads").fetchone()
            return row["total"] if row else 0

    # -----------------------------------------------------------------------
    # Anonymous Sessions
    # -----------------------------------------------------------------------

    def session_exists(self, session_id: str) -> bool:
        """Return True if the session row exists in the database."""
        with self._connection() as conn:
            row = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return row is not None

    def is_session_expired(self, session_id: str, now: float | None = None) -> bool:
        """Return True if a persisted session exists and has passed its expiry timestamp."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            row = conn.execute("SELECT expires_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not row:
                return False
            return float(row["expires_at"]) <= now

    def ensure_session(self, session_id: str, now: float | None = None, ttl_s: float = 7 * 86400) -> bool:
        """Insert a session row if missing (or replace if expired); return True if newly created."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT last_seen_at, expires_at FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row is not None:
                    if float(row["expires_at"]) > now:
                        if now - float(row["last_seen_at"]) >= 60.0:
                            conn.execute(
                                "UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE id = ?",
                                (now, now + ttl_s, session_id),
                            )
                        conn.execute("COMMIT")
                        return False
                    # Expired row still present before cleanup: purge its data before recreating
                    conn.execute(
                        "DELETE FROM thread_messages WHERE thread_id IN (SELECT id FROM threads WHERE session_id = ?)",
                        (session_id,),
                    )
                    conn.execute("DELETE FROM threads WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

                conn.execute(
                    """
                    INSERT INTO sessions (id, created_at, last_seen_at, expires_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session_id, now, now, now + ttl_s),
                )
                conn.execute("COMMIT")
                return True
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def touch_session(self, session_id: str, now: float | None = None, ttl_s: float = 7 * 86400) -> None:
        """Extend sliding expiry at most once per minute for an existing active session."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            row = conn.execute(
                "SELECT last_seen_at, expires_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return
            if float(row["expires_at"]) <= now:
                return
            if now - float(row["last_seen_at"]) >= 60.0:
                conn.execute(
                    "UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE id = ?",
                    (now, now + ttl_s, session_id),
                )

    def delete_session(self, session_id: str) -> None:
        """Delete a session and all of its threads, messages, and tasks in one transaction."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM crawl_chunks WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM crawl_pages WHERE session_id = ?", (session_id,))
                conn.execute(
                    "DELETE FROM thread_messages WHERE thread_id IN (SELECT id FROM threads WHERE session_id = ?)",
                    (session_id,),
                )
                conn.execute("DELETE FROM threads WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def cleanup_expired_sessions(self, now: float | None = None) -> int:
        """Delete expired sessions and legacy unowned rows in a single transaction."""
        now = now if now is not None else time.time()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                expired_rows = conn.execute(
                    "SELECT id FROM sessions WHERE expires_at <= ?",
                    (now,),
                ).fetchall()
                expired_ids = [r["id"] for r in expired_rows]

                if expired_ids:
                    placeholders = ",".join("?" for _ in expired_ids)
                    conn.execute(
                        f"DELETE FROM crawl_chunks WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM crawl_pages WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM thread_messages WHERE thread_id IN (SELECT id FROM threads WHERE session_id IN ({placeholders}))",
                        expired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM threads WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM tasks WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM sessions WHERE id IN ({placeholders})",
                        expired_ids,
                    )

                # Purge legacy pre-session rows (session_id IS NULL) and orphan crawl_pages/chunks
                conn.execute(
                    "DELETE FROM crawl_chunks WHERE session_id IS NULL OR session_id NOT IN (SELECT id FROM sessions)"
                )
                conn.execute(
                    "DELETE FROM crawl_pages WHERE session_id IS NULL OR session_id NOT IN (SELECT id FROM sessions)"
                )
                conn.execute(
                    "DELETE FROM thread_messages WHERE thread_id IN (SELECT id FROM threads WHERE session_id IS NULL)"
                )
                conn.execute("DELETE FROM threads WHERE session_id IS NULL")
                conn.execute("DELETE FROM tasks WHERE session_id IS NULL")

                conn.execute("COMMIT")
                if expired_ids:
                    from .llm import purge_session_llm_state
                    for sid in expired_ids:
                        purge_session_llm_state(sid)
                return len(expired_ids)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ----- Crawl Pages Persistence & Caps ----------------------------------

    @staticmethod
    def _evict_oldest_pages(
        conn: sqlite3.Connection,
        scope_col: str,
        scope_val: str,
        cap_bytes: int,
        prefer_exclude_task_id: str,
    ) -> int:
        evicted = 0
        row = conn.execute(
            f"SELECT COALESCE(SUM(LENGTH(CAST(text AS BLOB))), 0) AS total FROM crawl_pages WHERE {scope_col} = ?",
            (scope_val,),
        ).fetchone()
        total = int(row["total"]) if row else 0
        while total > cap_bytes:
            victim = conn.execute(
                f"""
                SELECT id, LENGTH(CAST(text AS BLOB)) AS sz
                FROM crawl_pages
                WHERE {scope_col} = ?
                ORDER BY (CASE WHEN task_id = ? THEN 1 ELSE 0 END) ASC, fetched_at ASC, id ASC
                LIMIT 1
                """,
                (scope_val, prefer_exclude_task_id),
            ).fetchone()
            if victim is None:
                break
            conn.execute("DELETE FROM crawl_chunks WHERE page_id = ?", (victim["id"],))
            conn.execute("DELETE FROM crawl_pages WHERE id = ?", (victim["id"],))
            total -= int(victim["sz"] or 0)
            evicted += 1
        return evicted

    def save_crawl_page(
        self,
        page: dict[str, Any],
        *,
        task_id: str,
        thread_id: str | None,
        session_id: str,
    ) -> tuple[bool, int]:
        """Persist a single crawled page atomically if the task/thread/session are still active.

        Returns (stored, evicted_count).
        """
        if not session_id:
            return False, 0

        text_val = str(page.get("text") or "")
        headings_raw = page.get("headings") or []
        headings_json = json.dumps(headings_raw, ensure_ascii=False)
        final_url = str(page.get("final_url") or page.get("url") or "")
        if not final_url:
            return False, 0

        thread_cap = get_thread_max_page_text_bytes()
        session_cap = get_session_max_page_text_bytes()

        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
                    conn.execute("COMMIT")
                    return False, 0
                if thread_id is not None:
                    if not conn.execute(
                        "SELECT 1 FROM threads WHERE id = ? AND session_id = ?",
                        (thread_id, session_id),
                    ).fetchone():
                        conn.execute("COMMIT")
                        return False, 0
                task_row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if task_row is not None and task_row["status"] == "cancelled":
                    conn.execute("COMMIT")
                    return False, 0

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO crawl_pages (
                        id, task_id, thread_id, session_id, url, final_url, canonical_url,
                        host, origin, parent_url, depth, status, content_type, title,
                        description, lang, headings_json, text, text_chars, truncated,
                        content_hash, js_suspected, noindex, fetched_at, bytes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex,
                        task_id,
                        thread_id,
                        session_id,
                        str(page.get("url") or final_url),
                        final_url,
                        str(page.get("canonical_url") or final_url),
                        str(page.get("host") or ""),
                        str(page.get("origin") or "primary"),
                        page.get("parent_url"),
                        int(page.get("depth") or 0),
                        int(page.get("status_code") or page.get("status") or 200),
                        str(page.get("content_type") or "text/html"),
                        str(page.get("title") or ""),
                        str(page.get("description") or page.get("meta_description") or ""),
                        str(page.get("lang") or ""),
                        headings_json,
                        text_val,
                        int(page["text_chars"]) if page.get("text_chars") is not None else len(text_val),
                        1 if page.get("truncated") else 0,
                        str(page.get("content_hash") or ""),
                        1 if page.get("js_suspected") else 0,
                        1 if page.get("noindex") else 0,
                        float(page.get("fetched_at") or time.time()),
                        int(page.get("bytes") or 0),
                    ),
                )
                stored = cur.rowcount > 0
                evicted = 0
                if stored:
                    if thread_id is not None:
                        evicted += self._evict_oldest_pages(
                            conn, "thread_id", thread_id, thread_cap, task_id
                        )
                    evicted += self._evict_oldest_pages(
                        conn, "session_id", session_id, session_cap, task_id
                    )
                conn.execute("COMMIT")
                return stored, evicted
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def replace_thread_crawl_pages(
        self,
        thread_id: str,
        keep_task_id: str,
        session_id: str | None = None,
    ) -> int:
        """Delete previous crawl pages and chunks for a thread once a newer crawl has stored >=1 page."""
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if session_id is not None:
                    conn.execute(
                        "DELETE FROM crawl_chunks WHERE thread_id = ? AND session_id = ? AND task_id != ?",
                        (thread_id, session_id, keep_task_id),
                    )
                    cur = conn.execute(
                        "DELETE FROM crawl_pages WHERE thread_id = ? AND session_id = ? AND task_id != ?",
                        (thread_id, session_id, keep_task_id),
                    )
                else:
                    conn.execute(
                        "DELETE FROM crawl_chunks WHERE thread_id = ? AND task_id != ?",
                        (thread_id, keep_task_id),
                    )
                    cur = conn.execute(
                        "DELETE FROM crawl_pages WHERE thread_id = ? AND task_id != ?",
                        (thread_id, keep_task_id),
                    )
                conn.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _row_to_crawl_page(row: sqlite3.Row) -> dict[str, Any]:
        try:
            headings = json.loads(row["headings_json"])
        except Exception:
            headings = []
        return {
            "id": row["id"],
            "task_id": row["task_id"],
            "thread_id": row["thread_id"],
            "session_id": row["session_id"],
            "url": row["url"],
            "final_url": row["final_url"],
            "canonical_url": row["canonical_url"],
            "host": row["host"],
            "origin": row["origin"],
            "parent_url": row["parent_url"],
            "depth": row["depth"],
            "status": row["status"],
            "content_type": row["content_type"],
            "title": row["title"],
            "description": row["description"],
            "lang": row["lang"],
            "headings": headings,
            "text": row["text"],
            "text_chars": row["text_chars"],
            "truncated": bool(row["truncated"]),
            "content_hash": row["content_hash"],
            "js_suspected": bool(row["js_suspected"]),
            "noindex": bool(row["noindex"]),
            "fetched_at": row["fetched_at"],
            "bytes": row["bytes"],
        }

    def list_thread_crawl_pages(
        self,
        thread_id: str,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch stored crawl pages for a thread, fail-closed on session_id."""
        if not session_id:
            return []
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM crawl_pages
                WHERE thread_id = ? AND session_id = ?
                ORDER BY fetched_at ASC, id ASC
                """,
                (thread_id, session_id),
            ).fetchall()
            return [self._row_to_crawl_page(r) for r in rows]

    def list_task_crawl_pages(
        self,
        task_id: str,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch stored crawl pages for a task, fail-closed on session_id."""
        if not session_id:
            return []
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM crawl_pages
                WHERE task_id = ? AND session_id = ?
                ORDER BY fetched_at ASC, id ASC
                """,
                (task_id, session_id),
            ).fetchall()
            return [self._row_to_crawl_page(r) for r in rows]

    def has_thread_crawl_pages(self, thread_id: str, session_id: str | None = None) -> bool:
        """Return True if the thread has stored crawl_pages scoped to session_id."""
        if not session_id or not thread_id:
            return False
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM crawl_pages WHERE thread_id = ? AND session_id = ? LIMIT 1",
                (thread_id, session_id),
            ).fetchone()
            return row is not None

    def build_chunks_for_task(
        self,
        task_id: str,
        thread_id: str | None,
        session_id: str | None,
    ) -> int:
        """Chunk all stored crawl_pages for a task inside an atomic ownership check transaction."""
        if not session_id or not task_id:
            return 0
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
                    conn.execute("COMMIT")
                    return 0
                if thread_id is not None:
                    if not conn.execute(
                        "SELECT 1 FROM threads WHERE id = ? AND session_id = ?",
                        (thread_id, session_id),
                    ).fetchone():
                        conn.execute("COMMIT")
                        return 0
                task_row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if task_row is not None and task_row["status"] == "cancelled":
                    conn.execute("COMMIT")
                    return 0

                page_rows = conn.execute(
                    """
                    SELECT id, final_url, title, headings_json, origin, text
                    FROM crawl_pages
                    WHERE task_id = ? AND session_id = ?
                    ORDER BY fetched_at ASC, id ASC
                    """,
                    (task_id, session_id),
                ).fetchall()
                if not page_rows:
                    conn.execute("COMMIT")
                    return 0

                conn.execute("DELETE FROM crawl_chunks WHERE task_id = ?", (task_id,))
                cleaned_texts = strip_cross_page_boilerplate([str(r["text"] or "") for r in page_rows])
                inserted = 0
                for p_row, clean_txt in zip(page_rows, cleaned_texts, strict=True):
                    try:
                        headings = json.loads(p_row["headings_json"])
                    except Exception:
                        headings = []
                    for ch in chunk_page_text(clean_txt, headings):
                        ch_text = ch["text"]
                        conn.execute(
                            """
                            INSERT INTO crawl_chunks (
                                chunk_uid, page_id, task_id, thread_id, session_id,
                                url, title, heading_path, origin, chunk_index, text, text_bytes
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                uuid.uuid4().hex,
                                p_row["id"],
                                task_id,
                                thread_id,
                                session_id,
                                p_row["final_url"],
                                p_row["title"] or "",
                                ch["heading_path"],
                                p_row["origin"] or "primary",
                                ch["chunk_index"],
                                ch_text,
                                len(ch_text.encode("utf-8")),
                            ),
                        )
                        inserted += 1
                conn.execute("COMMIT")
                return inserted
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def search_thread_chunks(
        self,
        thread_id: str | None,
        session_id: str | None,
        query: str,
        *,
        k: int = 8,
        max_per_page: int = 2,
        char_budget: int = 12_000,
    ) -> list[dict[str, Any]]:
        """Search thread chunks scoped to session_id via FTS5 BM25 (or fallback), diversified across pages."""
        if not thread_id or not session_id:
            return []
        terms = tokenize_query(query)
        if not terms:
            return []

        candidates: list[dict[str, Any]] = []
        with self._connection() as conn:
            if self.fts5_available:
                match_expr = build_fts_match_query(terms)
                try:
                    rows = conn.execute(
                        """
                        SELECT c.chunk_uid, c.page_id, c.task_id, c.url, c.title,
                               c.heading_path, c.origin, c.chunk_index, c.text,
                               bm25(crawl_chunks_fts) AS rank
                        FROM crawl_chunks_fts
                        JOIN crawl_chunks c ON c.id = crawl_chunks_fts.rowid
                        WHERE crawl_chunks_fts MATCH ?
                          AND c.session_id = ?
                          AND c.thread_id = ?
                        ORDER BY (CASE WHEN c.origin = 'primary' THEN 0 ELSE 1 END) ASC, rank ASC
                        LIMIT ?
                        """,
                        (match_expr, session_id, thread_id, k * 4),
                    ).fetchall()
                    for r in rows:
                        candidates.append({
                            "chunk_uid": r["chunk_uid"],
                            "page_id": r["page_id"],
                            "task_id": r["task_id"],
                            "url": r["url"],
                            "title": r["title"],
                            "heading_path": r["heading_path"],
                            "origin": r["origin"],
                            "chunk_index": r["chunk_index"],
                            "text": r["text"],
                            "score": -float(r["rank"]),
                        })
                except sqlite3.OperationalError as exc:
                    log.warning("FTS5 query failed (%s); falling back to token-overlap scoring", exc)
                    candidates = []

            if not candidates and not self.fts5_available:
                rows = conn.execute(
                    """
                    SELECT chunk_uid, page_id, task_id, url, title,
                           heading_path, origin, chunk_index, text
                    FROM crawl_chunks
                    WHERE session_id = ? AND thread_id = ?
                    """,
                    (session_id, thread_id),
                ).fetchall()
                raw_chunks = [dict(r) for r in rows]
                candidates = score_chunks_fallback(raw_chunks, terms)

        return diversify_chunks(candidates, k=k, max_per_page=max_per_page, char_budget=char_budget)
