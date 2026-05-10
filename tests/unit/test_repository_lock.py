"""Idempotency + atomic-lock guarantees for processed_items."""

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
        new_state="done",
        last_sha="abc",
        last_reviewed_comment_id=None,
        last_verdict="trivial",
        last_action="auto-merge",
    )
    # After decision recorded, a new run can re-acquire on next tick.
    assert await repo.acquire_lock("p1", "pr", 1, stale_after_s=600)


async def test_stale_lock_is_reclaimed(repo: Repository, tmp_path: Path) -> None:
    # Acquire then forge an old started_at directly via SQL to simulate stale.
    assert await repo.acquire_lock("p1", "pr", 7, stale_after_s=600)
    import aiosqlite

    async with aiosqlite.connect(repo.db_path) as db:
        await db.execute(
            "UPDATE processed_items SET started_at = '2000-01-01T00:00:00+00:00' "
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
