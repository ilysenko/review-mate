"""Data access for runs, processed_items, analyzer_outputs, actions_log."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from . import db as db_module

ItemType = Literal["pr", "issue"]
ItemState = Literal["idle", "running", "awaiting-tests", "tests-failed", "done", "error"]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class ItemRecord:
    project: str
    item_type: ItemType
    item_number: int
    state: ItemState
    last_sha: str | None
    last_reviewed_at: str | None
    last_reviewed_comment_id: int | None
    last_verdict: str | None
    last_action: str | None
    started_at: str | None


class Repository:
    """Thin DAO over aiosqlite. Each method opens a short-lived connection."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    # ---------- runs ----------

    async def start_run(self, mode: str, project: str | None = None) -> int:
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                "INSERT INTO runs(started_at, mode, project) VALUES (?, ?, ?)",
                (_now(), mode, project),
            )
            await db.commit()
            return int(cursor.lastrowid or 0)

    async def finish_run(
        self,
        run_id: int,
        items_processed: int,
        errors: int,
        budget_tokens: int,
        budget_api_calls: int,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE runs SET
                  finished_at = ?,
                  items_processed = ?,
                  errors = ?,
                  budget_tokens_used = ?,
                  budget_api_calls = ?
                WHERE id = ?
                """,
                (_now(), items_processed, errors, budget_tokens, budget_api_calls, run_id),
            )
            await db.commit()

    # ---------- processed_items ----------

    async def get_item(
        self, project: str, item_type: ItemType, item_number: int
    ) -> ItemRecord | None:
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT * FROM processed_items
                WHERE project = ? AND item_type = ? AND item_number = ?
                """,
                (project, item_type, item_number),
            )
            row = await cursor.fetchone()
            return _row_to_item(row) if row else None

    async def upsert_idle(
        self, project: str, item_type: ItemType, item_number: int
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO processed_items(project, item_type, item_number, state)
                VALUES (?, ?, ?, 'idle')
                ON CONFLICT(project, item_type, item_number) DO NOTHING
                """,
                (project, item_type, item_number),
            )
            await db.commit()

    async def reclaim_orphan_locks(self) -> int:
        """Reclaim rows stuck in `state='running'` from a prior killed process.

        Ticks are sequential, so any row still 'running' at tick start is
        stale. We pick the new state based on whether the row was ever
        successfully processed:

        * `last_verdict` is set → restore to `'done'`. The prior tick had
          already produced a verdict; the lock just leaked. Treating this
          as 'error' would force re-analysis and double-comment the issue.
        * `last_verdict` is NULL → flip to `'error'`. The prior tick never
          finished a decision; we want it retried on this tick.

        Returns the number of rows reclaimed.
        """

        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                UPDATE processed_items
                SET state = CASE
                        WHEN last_verdict IS NOT NULL THEN 'done'
                        ELSE 'error'
                    END,
                    last_action = COALESCE(last_action, 'orphan-lock-reclaimed')
                WHERE state = 'running'
                """,
            )
            await db.commit()
            return cursor.rowcount or 0

    async def acquire_lock(
        self,
        project: str,
        item_type: ItemType,
        item_number: int,
        stale_after_s: int,
    ) -> bool:
        """Atomic lock acquisition. Returns True iff the caller now owns the row.

        Acquired when state='idle' OR (state='running' AND started_at older than
        `stale_after_s`). UPDATE...RETURNING guarantees only one waiter wins.
        """

        await self.upsert_idle(project, item_type, item_number)
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                UPDATE processed_items
                SET state = 'running', started_at = ?
                WHERE project = ?
                  AND item_type = ?
                  AND item_number = ?
                  AND (
                       state = 'idle'
                       OR state IN ('done', 'error', 'awaiting-tests', 'tests-failed')
                       OR (state = 'running' AND
                           (julianday(?) - julianday(COALESCE(started_at, ?))) * 86400 >= ?)
                  )
                RETURNING project
                """,
                (_now(), project, item_type, item_number, _now(), _now(), stale_after_s),
            )
            row = await cursor.fetchone()
            await db.commit()
            return row is not None

    async def update_after_decision(
        self,
        project: str,
        item_type: ItemType,
        item_number: int,
        *,
        new_state: ItemState,
        last_sha: str | None,
        last_reviewed_comment_id: int | None,
        last_verdict: str | None,
        last_action: str | None,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE processed_items SET
                  state = ?,
                  last_sha = ?,
                  last_reviewed_at = ?,
                  last_reviewed_comment_id = COALESCE(?, last_reviewed_comment_id),
                  last_verdict = ?,
                  last_action = ?,
                  started_at = NULL
                WHERE project = ? AND item_type = ? AND item_number = ?
                """,
                (
                    new_state,
                    last_sha,
                    _now(),
                    last_reviewed_comment_id,
                    last_verdict,
                    last_action,
                    project,
                    item_type,
                    item_number,
                ),
            )
            await db.commit()

    async def items_in_states(
        self, project: str, item_type: ItemType, states: list[ItemState]
    ) -> list[ItemRecord]:
        if not states:
            return []
        placeholders = ",".join("?" * len(states))
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                f"""
                SELECT * FROM processed_items
                WHERE project = ? AND item_type = ? AND state IN ({placeholders})
                """,
                (project, item_type, *states),
            )
            rows = await cursor.fetchall()
            return [_row_to_item(r) for r in rows]

    # ---------- analyzer outputs ----------

    async def record_analyzer_output(
        self,
        run_id: int,
        project: str,
        item_type: ItemType,
        item_number: int,
        analyzer: str,
        raw_output: str | None,
        parsed_json: dict | None,
        duration_ms: int | None,
        error: str | None,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO analyzer_outputs(
                    run_id, project, item_type, item_number,
                    analyzer, raw_output, parsed_json, duration_ms, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    project,
                    item_type,
                    item_number,
                    analyzer,
                    raw_output,
                    json.dumps(parsed_json) if parsed_json is not None else None,
                    duration_ms,
                    error,
                    _now(),
                ),
            )
            await db.commit()

    # ---------- actions log ----------

    async def record_action(
        self,
        run_id: int | None,
        project: str,
        item_type: ItemType,
        item_number: int,
        action: str,
        payload: dict | None = None,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO actions_log(
                    run_id, project, item_type, item_number,
                    action, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    project,
                    item_type,
                    item_number,
                    action,
                    json.dumps(payload) if payload is not None else None,
                    _now(),
                ),
            )
            await db.commit()

    # ---------- budget ----------

    async def add_budget_event(
        self, run_id: int | None, kind: str, amount: int
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO budget_ledger(run_id, ts, kind, amount) VALUES (?, ?, ?, ?)",
                (run_id, _now(), kind, amount),
            )
            await db.commit()

    async def tokens_used_today(self) -> int:
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COALESCE(SUM(amount), 0) FROM budget_ledger
                WHERE kind = 'tokens'
                  AND ts >= datetime('now', '-1 day')
                """
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else 0


def _row_to_item(row) -> ItemRecord:
    return ItemRecord(
        project=row["project"],
        item_type=row["item_type"],
        item_number=row["item_number"],
        state=row["state"],
        last_sha=row["last_sha"],
        last_reviewed_at=row["last_reviewed_at"],
        last_reviewed_comment_id=row["last_reviewed_comment_id"],
        last_verdict=row["last_verdict"],
        last_action=row["last_action"],
        started_at=row["started_at"],
    )
