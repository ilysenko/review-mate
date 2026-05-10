"""aiosqlite database connection + clean-state schema."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER NOT NULL PRIMARY KEY
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        mode TEXT NOT NULL,
        project TEXT,
        items_processed INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0,
        budget_tokens_used INTEGER NOT NULL DEFAULT 0,
        budget_api_calls INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS items (
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'new',
        last_sha TEXT,
        last_input_fingerprint TEXT,
        last_activity_cursor_json TEXT,
        last_processed_at TEXT,
        waiting_since TEXT,
        last_verdict TEXT,
        last_action TEXT,
        last_outbound_key TEXT,
        started_at TEXT,
        PRIMARY KEY (project, item_type, item_number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_state
        ON items(state, last_processed_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS item_events (
        id INTEGER PRIMARY KEY,
        run_id INTEGER REFERENCES runs(id),
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        event TEXT NOT NULL,
        payload_json TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_item_events_item
        ON item_events(project, item_type, item_number, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS outbox_actions (
        idempotency_key TEXT PRIMARY KEY,
        run_id INTEGER REFERENCES runs(id),
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        action TEXT NOT NULL,
        input_fingerprint TEXT NOT NULL,
        body_hash TEXT,
        payload_json TEXT,
        status TEXT NOT NULL,
        github_id TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbox_item
        ON outbox_actions(project, item_type, item_number, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS analyzer_outputs (
        id INTEGER PRIMARY KEY,
        run_id INTEGER REFERENCES runs(id),
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        analyzer TEXT NOT NULL,
        raw_output TEXT,
        parsed_json TEXT,
        duration_ms INTEGER,
        error TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_analyzer_outputs_item
        ON analyzer_outputs(project, item_type, item_number)
    """,
    """
    CREATE TABLE IF NOT EXISTS actions_log (
        id INTEGER PRIMARY KEY,
        run_id INTEGER,
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        action TEXT NOT NULL,
        payload_json TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_actions_item
        ON actions_log(project, item_type, item_number, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS budget_ledger (
        id INTEGER PRIMARY KEY,
        run_id INTEGER,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        amount INTEGER NOT NULL
    )
    """,
)

CURRENT_VERSION = 2
DROP_TABLES: tuple[str, ...] = (
    "budget_ledger",
    "actions_log",
    "analyzer_outputs",
    "outbox_actions",
    "item_events",
    "processed_items",
    "items",
    "runs",
    "schema_version",
)


async def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA foreign_keys = ON")
        await _reset_if_schema_changed(db)
        for stmt in SCHEMA:
            await db.execute(stmt)
        await db.execute("DELETE FROM schema_version")
        await db.execute(
            "INSERT INTO schema_version(version) VALUES (?)", (CURRENT_VERSION,)
        )
        await db.commit()


async def _reset_if_schema_changed(db: aiosqlite.Connection) -> None:
    """Drop bot-owned tables on schema mismatch.

    This project intentionally has no legacy compatibility path while the bot is
    being hardened. Runtime state is disposable; GitHub markers/outbox keys are
    the durable guard against reposting.
    """

    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    )
    if await cursor.fetchone() is None:
        return
    cursor = await db.execute("SELECT version FROM schema_version LIMIT 1")
    row = await cursor.fetchone()
    version = int(row[0]) if row else 0
    if version == CURRENT_VERSION:
        return
    for table in DROP_TABLES:
        await db.execute(f"DROP TABLE IF EXISTS {table}")


@asynccontextmanager
async def connect(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Open a per-task aiosqlite connection. WAL is set process-wide on init."""

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        yield db
