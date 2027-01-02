from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

MAX_CONTENT_CHARS = 4000
TOP_K = 3
BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION = 2

# Role memory tables, see docs/designs/role-memory.md.
_ROLE_MEMORY_TABLES_SQL = (
    """CREATE TABLE IF NOT EXISTS role_memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT, family TEXT NOT NULL, kind TEXT NOT NULL,
        content TEXT NOT NULL, status TEXT NOT NULL, trigger_kind TEXT, trigger_key TEXT,
        trigger_files TEXT NOT NULL DEFAULT '[]',
        injected_attempts INTEGER NOT NULL DEFAULT 0, helped INTEGER NOT NULL DEFAULT 0,
        not_helped INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL,
        source_events TEXT NOT NULL DEFAULT '[]', retired_reason TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS memory_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, ai_dir TEXT, run_id TEXT, attempt INTEGER,
        family TEXT, event_type TEXT, key TEXT, files TEXT, detail TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS memory_injections (
        ai_dir TEXT, run_id TEXT, attempt INTEGER, memory_id INTEGER, first_seq INTEGER,
        UNIQUE(ai_dir, run_id, attempt, memory_id))""",
    """CREATE TABLE IF NOT EXISTS attempts (
        ai_dir TEXT, run_id TEXT, attempt INTEGER, outcome TEXT, recorded_at REAL,
        decision_ids TEXT DEFAULT '[]', learned_enabled INTEGER DEFAULT 0,
        first_pass_tasks INTEGER, counted_tasks INTEGER,
        UNIQUE(ai_dir, run_id, attempt))""",
    """CREATE TABLE IF NOT EXISTS pending_retrospectives (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ai_dir TEXT, run_id TEXT, attempt INTEGER,
        family TEXT, trigger_key TEXT, event_seqs TEXT DEFAULT '[]',
        failed_tries INTEGER DEFAULT 0, created_family_attempt INTEGER)""",
)
_ROLE_MEMORIES_FTS_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS role_memories_fts USING fts5("
    "content, content='role_memories', content_rowid='id', tokenize='trigram')"
)
# Staff promotions, see docs/designs/staff-promotion.md. Not tied to user_version.
_STAFF_PROMOTIONS_SQL = """CREATE TABLE IF NOT EXISTS staff_promotions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ai_dir TEXT NOT NULL, role TEXT NOT NULL,
    model TEXT NOT NULL, from_role TEXT NOT NULL, config_before TEXT NOT NULL,
    config_after TEXT NOT NULL, applied_at REAL NOT NULL, reverted_at REAL)"""


def _db_path(orchestrator: AgentOrchestrator) -> Path:
    return orchestrator.workspace / orchestrator.config.get("brain_db", "brain.db")


def _migrate(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    for statement in _ROLE_MEMORY_TABLES_SQL:
        conn.execute(statement)
    try:
        conn.execute(_ROLE_MEMORIES_FTS_SQL)
    except sqlite3.OperationalError:
        pass  # SQLite < 3.34 has no trigram; the other tables must still work
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _connect(orchestrator: AgentOrchestrator) -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(orchestrator))
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS memories USING fts5(kind UNINDEXED, content, created_at UNINDEXED)"
    )
    conn.execute(_STAFF_PROMOTIONS_SQL)
    _migrate(conn)
    return conn


def _warn(action: str, error: Exception) -> None:
    from orchestrator.core.log import describe_error, log_warning

    log_warning(f"Company memory (brain) {action} failed: {describe_error(error)}")


def write(
    orchestrator: AgentOrchestrator, sql: str, params: tuple[Any, ...] = ()
) -> int | None:
    """Run one statement in its own short transaction; returns lastrowid, None on failure."""
    try:
        with closing(_connect(orchestrator)) as conn, conn:
            return conn.execute(sql, params).lastrowid
    except sqlite3.Error as error:
        _warn("write", error)
        return None


def read(
    orchestrator: AgentOrchestrator,
    sql: str,
    params: tuple[Any, ...] = (),
    *,
    strict: bool = False,
) -> list[tuple[Any, ...]]:
    """Rows of one query. On failure `[]` plus a warning; RuntimeError if `strict`."""
    try:
        with closing(_connect(orchestrator)) as conn:
            return conn.execute(sql, params).fetchall()
    except sqlite3.Error as error:
        if strict:
            raise RuntimeError(
                f"Company memory (brain) read failed: {error}"
            ) from error
        _warn("read", error)
        return []


def trigram_available(orchestrator: AgentOrchestrator) -> bool:
    sql = "SELECT 1 FROM sqlite_master WHERE name = 'role_memories_fts'"
    return bool(read(orchestrator, sql))


def remember(orchestrator: AgentOrchestrator, kind: str, content: str) -> None:
    """Write a row to the legacy company memory (`memories` table, sandboxed to this
    workspace). The orchestrator no longer calls this; role memory events go through
    `role_memory.record_event`. `brain search` / `prune` still read existing rows."""
    content = content.strip()[:MAX_CONTENT_CHARS]
    if not content:
        return
    try:
        with closing(_connect(orchestrator)) as conn, conn:
            conn.execute(
                "INSERT INTO memories (kind, content, created_at) VALUES (?, ?, ?)",
                (kind, content, time.time()),
            )
    except sqlite3.Error as error:
        _warn("write", error)  # best-effort: logged, never blocks the workflow


def recall(
    orchestrator: AgentOrchestrator, query: str, limit: int = TOP_K
) -> list[str]:
    # FTS5 escapes a double quote inside a string by doubling it.
    terms = " OR ".join(
        '"' + term.replace('"', '""') + '"' for term in query.strip().split()[:12]
    )
    if not terms:
        return []
    try:
        with closing(_connect(orchestrator)) as conn:
            rows = conn.execute(
                "SELECT content FROM memories WHERE memories MATCH ? ORDER BY created_at DESC LIMIT ?",
                (terms, limit),
            ).fetchall()
        return [row[0] for row in rows]
    except sqlite3.Error as error:
        _warn("recall", error)
        return []


def prune(orchestrator: AgentOrchestrator, keep_last: int = 200) -> int:
    """Delete memories beyond the most recent `keep_last`; returns rows removed."""
    try:
        with closing(_connect(orchestrator)) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM memories WHERE rowid NOT IN "
                "(SELECT rowid FROM memories ORDER BY created_at DESC LIMIT ?)",
                (keep_last,),
            )
            deleted = cursor.rowcount
        return max(deleted, 0)
    except sqlite3.Error as error:
        _warn("prune", error)
        return 0
