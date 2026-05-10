from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from github_reviewer.github.activity import (
    Marker,
    append_marker,
    body_hash,
    idempotency_key,
    normalize_issue_activities,
)
from github_reviewer.github.models import IssueComment, User
from github_reviewer.projects import ProjectConfig
from github_reviewer.state.db import init_db
from github_reviewer.state.repository import Repository
from github_reviewer.workers.outbound import post_issue_comment_once


class _NoPostGitHub:
    async def add_issue_comment(self, *args, **kwargs):
        raise AssertionError("hidden marker adoption should not post a new comment")


def _comment(id_: int, body: str) -> IssueComment:
    now = datetime.now(UTC)
    return IssueComment(
        id=id_,
        user=User(login="ilysenko", id=1),
        body=body,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_issue_comment_outbox_adopts_hidden_marker_comment(tmp_path: Path) -> None:
    db = tmp_path / "reviewer.db"
    await init_db(db)
    repo = Repository(db)
    cfg = ProjectConfig(name="proj", repo="https://github.com/owner/repo.git")
    ctx = SimpleNamespace(
        project=SimpleNamespace(config=cfg),
        repo=repo,
        gh=_NoPostGitHub(),
        run_id=None,
    )
    key = idempotency_key(
        project="proj",
        item_type="issue",
        item_number=5,
        action="issue_comment",
        input_fingerprint="fp",
        body="New answer body",
    )
    marker = Marker(
        project="proj",
        item_type="issue",
        item_number=5,
        action="issue_comment",
        input_fingerprint="fp",
        idempotency_key=key,
        body_hash=body_hash("New answer body"),
    )
    activities = normalize_issue_activities(
        [_comment(12, append_marker("Already posted", marker))]
    )

    github_id, posted, outbox_key = await post_issue_comment_once(
        ctx,
        item_type="issue",
        item_number=5,
        body="New answer body",
        action="issue_comment",
        input_fingerprint="fp",
        activities=activities,
    )

    record = await repo.get_outbox_action(outbox_key)
    assert github_id == 12
    assert posted is False
    assert outbox_key == key
    assert record is not None
    assert record.status == "applied"
    assert record.github_id == "12"
