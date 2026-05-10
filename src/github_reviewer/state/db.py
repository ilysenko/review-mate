"""aiosqlite database connection + schema migrations."""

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
    CREATE TABLE IF NOT EXISTS processed_items (
        project TEXT NOT NULL,
        item_type TEXT NOT NULL,
        item_number INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'idle',
        last_sha TEXT,
        last_reviewed_at TEXT,
        last_reviewed_comment_id INTEGER,
        last_verdict TEXT,
        last_action TEXT,
        started_at TEXT,
        PRIMARY KEY (project, item_type, item_number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_state
        ON processed_items(state, last_reviewed_at)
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

CURRENT_VERSION = 1


async def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA foreign_keys = ON")
        for stmt in SCHEMA:
            await db.execute(stmt)
        cursor = await db.execute("SELECT version FROM schema_version")
        row = await cursor.fetchone()
        if row is None:
            await db.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (CURRENT_VERSION,)
            )
        await db.commit()


@asynccontextmanager
async def connect(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Open a per-task aiosqlite connection. WAL is set process-wide on init."""

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        yield db
