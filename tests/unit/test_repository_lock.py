"""Idempotency + atomic-lock guarantees for items."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from github_reviewer.state.db import init_db
from github_reviewer.state.repository import Repository


@pytest.fixture
async def repo(tmp_path: Path) -> Repository:
    db = tmp_path / "test.db"
    await init_db(db)
    return Repository(db)


async def test_acquire_lock_is_exclusive(repo: Repository) -> None:
    # Two concurrent acquires on the same item: exactly one wins.
    results = await asyncio.gather(
        repo.acquire_lock("p1", "pr", 42, stale_after_s=600),
        repo.acquire_lock("p1", "pr", 42, stale_after_s=600),
        repo.acquire_lock("p1", "pr", 42, stale_after_s=600),
    )
    assert results.count(True) == 1
    assert results.count(False) == 2


async def test_lock_releases_after_decision(repo: Repository) -> None:
    assert await repo.acquire_lock("p1", "pr", 1, stale_after_s=600)
    await repo.update_after_decision(
        "p1", "pr", 1,
        new_state="reviewed",
        last_sha="abc",
        last_verdict="trivial",
        last_action="auto-merge",
        last_input_fingerprint="fp1",
    )
    # After decision recorded, a new run can re-acquire on next tick.
    assert await repo.acquire_lock("p1", "pr", 1, stale_after_s=600)


async def test_stale_lock_is_reclaimed(repo: Repository, tmp_path: Path) -> None:
    # Acquire then forge an old started_at directly via SQL to simulate stale.
    assert await repo.acquire_lock("p1", "pr", 7, stale_after_s=600)
    import aiosqlite

    async with aiosqlite.connect(repo.db_path) as db:
        await db.execute(
            "UPDATE items SET started_at = '2000-01-01T00:00:00+00:00' "
            "WHERE project='p1' AND item_type='pr' AND item_number=7"
        )
        await db.commit()

    # Now a sibling worker should be able to take it (stale > 600s).
    assert await repo.acquire_lock("p1", "pr", 7, stale_after_s=600)


async def test_disjoint_items_dont_block(repo: Repository) -> None:
    a, b = await asyncio.gather(
        repo.acquire_lock("p1", "pr", 1, stale_after_s=600),
        repo.acquire_lock("p1", "pr", 2, stale_after_s=600),
    )
    assert a is True
    assert b is True


async def test_mark_items_not_open_closes_missing_items(repo: Repository) -> None:
    await repo.upsert_new("p1", "pr", 1)
    await repo.upsert_new("p1", "pr", 2)
    await repo.upsert_new("p1", "issue", 9)

    closed = await repo.mark_items_not_open("p1", "pr", {2})

    assert closed == 1
    pr1 = await repo.get_item("p1", "pr", 1)
    pr2 = await repo.get_item("p1", "pr", 2)
    issue = await repo.get_item("p1", "issue", 9)
    assert pr1 is not None
    assert pr1.state == "closed"
    assert pr2 is not None
    assert pr2.state == "new"
    assert issue is not None
    assert issue.state == "new"


async def test_mark_item_closed_clears_waiting_state(repo: Repository) -> None:
    await repo.upsert_new("p1", "issue", 3)
    await repo.update_after_decision(
        "p1",
        "issue",
        3,
        new_state="awaiting_reporter",
        last_sha=None,
        last_verdict="needs-info",
        last_action="needs-info",
        waiting_since="2026-05-11T00:00:00+00:00",
    )

    changed = await repo.mark_item_closed("p1", "issue", 3)

    item = await repo.get_item("p1", "issue", 3)
    assert changed is True
    assert item is not None
    assert item.state == "closed"
    assert item.waiting_since is None


async def test_outbox_pending_retry_clears_previous_error(repo: Repository) -> None:
    await repo.record_outbox_pending(
        run_id=None,
        project="p1",
        item_type="issue",
        item_number=1,
        action="issue_comment",
        input_fingerprint="fp",
        idempotency_key="key",
        body_hash="body",
        payload={"try": 1},
    )
    await repo.mark_outbox_error("key", "network")
    await repo.record_outbox_pending(
        run_id=None,
        project="p1",
        item_type="issue",
        item_number=1,
        action="issue_comment",
        input_fingerprint="fp",
        idempotency_key="key",
        body_hash="body",
        payload={"try": 2},
    )

    record = await repo.get_outbox_action("key")
    assert record is not None
    assert record.status == "pending"
    assert record.error is None
