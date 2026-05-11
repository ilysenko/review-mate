"""Data access for runs, items, outbox, analyzer outputs, and actions log."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from . import db as db_module

ItemType = Literal["pr", "issue"]
ItemState = Literal[
    "new",
    "running",
    "awaiting_tests",
    "tests_failed",
    "awaiting_author",
    "awaiting_reporter",
    "human_handoff",
    "needs_human",
    "reviewed",
    "answered",
    "merged",
    "skipped",
    "closed",
    "error",
]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class ItemRecord:
    project: str
    item_type: ItemType
    item_number: int
    state: ItemState
    last_sha: str | None
    last_input_fingerprint: str | None
    last_activity_cursor_json: str | None
    last_processed_at: str | None
    waiting_since: str | None
    last_verdict: str | None
    last_action: str | None
    last_outbound_key: str | None
    started_at: str | None


@dataclass
class OutboxRecord:
    idempotency_key: str
    run_id: int | None
    project: str
    item_type: ItemType
    item_number: int
    action: str
    input_fingerprint: str
    body_hash: str | None
    payload_json: str | None
    status: str
    github_id: str | None
    error: str | None
    created_at: str
    updated_at: str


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

    # ---------- items ----------

    async def get_item(
        self, project: str, item_type: ItemType, item_number: int
    ) -> ItemRecord | None:
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT * FROM items
                WHERE project = ? AND item_type = ? AND item_number = ?
                """,
                (project, item_type, item_number),
            )
            row = await cursor.fetchone()
            return _row_to_item(row) if row else None

    async def upsert_new(
        self, project: str, item_type: ItemType, item_number: int
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO items(project, item_type, item_number, state)
                VALUES (?, ?, ?, 'new')
                ON CONFLICT(project, item_type, item_number) DO NOTHING
                """,
                (project, item_type, item_number),
            )
            await db.commit()

    async def mark_item_closed(
        self,
        project: str,
        item_type: ItemType,
        item_number: int,
        *,
        last_action: str = "closed on GitHub",
    ) -> bool:
        """Mark one tracked item closed after GitHub reports it is no longer open."""

        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                UPDATE items
                SET state = 'closed',
                    last_action = ?,
                    last_processed_at = ?,
                    waiting_since = NULL,
                    started_at = NULL
                WHERE project = ?
                  AND item_type = ?
                  AND item_number = ?
                  AND state != 'closed'
                """,
                (last_action, _now(), project, item_type, item_number),
            )
            await db.commit()
            return bool(cursor.rowcount)

    async def mark_items_not_open(
        self,
        project: str,
        item_type: ItemType,
        open_numbers: set[int],
    ) -> int:
        """Close tracked rows absent from the current GitHub open-item listing."""

        async with db_module.connect(self.db_path) as db:
            params: list[object] = [
                "closed on GitHub; removed from open listing",
                _now(),
                project,
                item_type,
            ]
            not_open_clause = ""
            if open_numbers:
                placeholders = ",".join("?" * len(open_numbers))
                not_open_clause = f"AND item_number NOT IN ({placeholders})"
                params.extend(sorted(open_numbers))

            cursor = await db.execute(
                f"""
                UPDATE items
                SET state = 'closed',
                    last_action = ?,
                    last_processed_at = ?,
                    waiting_since = NULL,
                    started_at = NULL
                WHERE project = ?
                  AND item_type = ?
                  AND state != 'closed'
                  {not_open_clause}
                """,
                params,
            )
            await db.commit()
            return cursor.rowcount or 0

    async def reclaim_orphan_locks(self) -> int:
        """Reclaim rows stuck in `state='running'` from a prior killed process.

        Ticks are sequential, so any row still 'running' at tick start is
        stale. In the clean schema we fail closed and retry on the next tick.

        Returns the number of rows reclaimed.
        """

        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                UPDATE items
                SET state = 'error',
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
        """Atomic lock acquisition. Returns True iff the caller now owns the row."""

        await self.upsert_new(project, item_type, item_number)
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                UPDATE items
                SET state = 'running', started_at = ?
                WHERE project = ?
                  AND item_type = ?
                  AND item_number = ?
                  AND (
                       state != 'running'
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
        last_verdict: str | None,
        last_action: str | None,
        last_input_fingerprint: str | None = None,
        last_activity_cursor_json: str | None = None,
        waiting_since: str | None = None,
        last_outbound_key: str | None = None,
        touch_processed_at: bool = True,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE items SET
                  state = ?,
                  last_sha = ?,
                  last_input_fingerprint = COALESCE(?, last_input_fingerprint),
                  last_activity_cursor_json = COALESCE(?, last_activity_cursor_json),
                  last_processed_at = CASE WHEN ? THEN ? ELSE last_processed_at END,
                  waiting_since = ?,
                  last_verdict = ?,
                  last_action = ?,
                  last_outbound_key = COALESCE(?, last_outbound_key),
                  started_at = NULL
                WHERE project = ? AND item_type = ? AND item_number = ?
                """,
                (
                    new_state,
                    last_sha,
                    last_input_fingerprint,
                    last_activity_cursor_json,
                    1 if touch_processed_at else 0,
                    _now(),
                    waiting_since,
                    last_verdict,
                    last_action,
                    last_outbound_key,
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
                SELECT * FROM items
                WHERE project = ? AND item_type = ? AND state IN ({placeholders})
                """,
                (project, item_type, *states),
            )
            rows = await cursor.fetchall()
            return [_row_to_item(r) for r in rows]

    # ---------- item events ----------

    async def record_item_event(
        self,
        run_id: int | None,
        project: str,
        item_type: ItemType,
        item_number: int,
        event: str,
        payload: dict | None = None,
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO item_events(
                    run_id, project, item_type, item_number, event, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    project,
                    item_type,
                    item_number,
                    event,
                    json.dumps(payload) if payload is not None else None,
                    _now(),
                ),
            )
            await db.commit()

    # ---------- outbox ----------

    async def get_outbox_action(self, idempotency_key: str) -> OutboxRecord | None:
        async with db_module.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT * FROM outbox_actions WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            row = await cursor.fetchone()
            return _row_to_outbox(row) if row else None

    async def record_outbox_pending(
        self,
        *,
        run_id: int | None,
        project: str,
        item_type: ItemType,
        item_number: int,
        action: str,
        input_fingerprint: str,
        idempotency_key: str,
        body_hash: str | None,
        payload: dict | None = None,
    ) -> None:
        now = _now()
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO outbox_actions(
                    idempotency_key, run_id, project, item_type, item_number,
                    action, input_fingerprint, body_hash, payload_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    run_id = excluded.run_id,
                    payload_json = excluded.payload_json,
                    status = 'pending',
                    error = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    idempotency_key,
                    run_id,
                    project,
                    item_type,
                    item_number,
                    action,
                    input_fingerprint,
                    body_hash,
                    json.dumps(payload) if payload is not None else None,
                    now,
                    now,
                ),
            )
            await db.commit()

    async def mark_outbox_applied(
        self, idempotency_key: str, github_id: str | int | None
    ) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE outbox_actions
                SET status = 'applied', github_id = ?, error = NULL, updated_at = ?
                WHERE idempotency_key = ?
                """,
                (str(github_id) if github_id is not None else None, _now(), idempotency_key),
            )
            await db.commit()

    async def mark_outbox_error(self, idempotency_key: str, error: str) -> None:
        async with db_module.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE outbox_actions
                SET status = 'error', error = ?, updated_at = ?
                WHERE idempotency_key = ?
                """,
                (error[:1000], _now(), idempotency_key),
            )
            await db.commit()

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
        last_input_fingerprint=row["last_input_fingerprint"],
        last_activity_cursor_json=row["last_activity_cursor_json"],
        last_processed_at=row["last_processed_at"],
        waiting_since=row["waiting_since"],
        last_verdict=row["last_verdict"],
        last_action=row["last_action"],
        last_outbound_key=row["last_outbound_key"],
        started_at=row["started_at"],
    )


def _row_to_outbox(row) -> OutboxRecord:
    return OutboxRecord(
        idempotency_key=row["idempotency_key"],
        run_id=row["run_id"],
        project=row["project"],
        item_type=row["item_type"],
        item_number=row["item_number"],
        action=row["action"],
        input_fingerprint=row["input_fingerprint"],
        body_hash=row["body_hash"],
        payload_json=row["payload_json"],
        status=row["status"],
        github_id=row["github_id"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
