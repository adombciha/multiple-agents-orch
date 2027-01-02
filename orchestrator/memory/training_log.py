"""Local training data for each model call, see docs/designs/role-memory.md."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from orchestrator.memory import brain, role_memory

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

TRAINING_DB_NAME = "brain-training.db"
TRAINING_KEEP_RUNS = 20

_TABLES_SQL = (
    """CREATE TABLE IF NOT EXISTS calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ai_dir TEXT, run_id TEXT NOT NULL,
        attempt INTEGER, role TEXT, family TEXT, backend TEXT, model TEXT,
        system_sha TEXT, prompt_sha TEXT, output_sha TEXT, ok INTEGER, created_at REAL)""",
    "CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, text TEXT NOT NULL)",
)
_PRUNE_RUNS_SQL = (
    "DELETE FROM calls WHERE run_id NOT IN "
    "(SELECT run_id FROM calls GROUP BY run_id ORDER BY MAX(id) DESC LIMIT ?)"
)
# A NULL inside NOT IN would make the delete match nothing, hence the filters.
_PRUNE_BLOBS_SQL = (
    "DELETE FROM blobs WHERE sha256 NOT IN ("
    "SELECT system_sha FROM calls WHERE system_sha IS NOT NULL "
    "UNION SELECT prompt_sha FROM calls WHERE prompt_sha IS NOT NULL "
    "UNION SELECT output_sha FROM calls WHERE output_sha IS NOT NULL)"
)


def training_db_path(orchestrator: AgentOrchestrator) -> Path:
    return brain._db_path(orchestrator).with_name(TRAINING_DB_NAME)


def _store(conn: sqlite3.Connection, text: str | None) -> str | None:
    if text is None:
        return None
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    conn.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (sha, text))
    return sha


def record_call(
    orchestrator: AgentOrchestrator,
    *,
    role: str,
    backend: str,
    model: str | None,
    system_prompt: str | None,
    prompt: str,
    output: str | None,
    ok: bool,
) -> None:
    """Store one call and drop all but the newest runs; a failed write only warns."""
    run_id = orchestrator.state.get("run_id")
    if not run_id:
        return
    try:
        path = training_db_path(orchestrator)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(f"PRAGMA busy_timeout = {brain.BUSY_TIMEOUT_MS}")
            for statement in _TABLES_SQL:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO calls (ai_dir, run_id, attempt, role, family, backend,"
                " model, system_sha, prompt_sha, output_sha, ok, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(orchestrator.ai_dir),
                    run_id,
                    int(orchestrator.state.get("run_attempt", 1)),
                    role,
                    role_memory.family_of(role),
                    backend,
                    model,
                    _store(conn, system_prompt),
                    _store(conn, prompt),
                    _store(conn, output),
                    int(ok),
                    time.time(),
                ),
            )
            conn.execute(_PRUNE_RUNS_SQL, (TRAINING_KEEP_RUNS,))
            conn.execute(_PRUNE_BLOBS_SQL)
    except (sqlite3.Error, ValueError) as error:  # ValueError: lone surrogates
        brain._warn("training log write", error)
