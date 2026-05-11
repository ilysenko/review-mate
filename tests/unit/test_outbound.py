from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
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
from github_reviewer.workers.outbound import (
    OutboundBlockedError,
    post_issue_comment_once,
    post_pr_review_once,
)
from github_reviewer.workers.outbound_guard import OutboundGuardResult


class _NoPostGitHub:
    async def add_issue_comment(self, *args, **kwargs):
        raise AssertionError("hidden marker adoption should not post a new comment")


class _PostGitHub:
    def __init__(self) -> None:
        self.issue_comment_body: str | None = None
        self.pr_review_body: str | None = None
        self.pr_review_comments: list[dict] | None = None

    async def add_issue_comment(self, owner, repo, number, body):
        self.issue_comment_body = body
        return {"id": 101}

    async def create_pr_review(self, owner, repo, number, *, body, event, comments):
        self.pr_review_body = body
        self.pr_review_comments = comments
        return {"id": 202}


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


@pytest.mark.asyncio
async def test_issue_comment_outbound_guard_blocks_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "reviewer.db"
    await init_db(db)
    repo = Repository(db)
    cfg = ProjectConfig(name="proj", repo="https://github.com/owner/repo.git")
    gh = _PostGitHub()
    ctx = SimpleNamespace(
        project=SimpleNamespace(config=cfg),
        repo=repo,
        gh=gh,
        run_id=None,
        reference_repo_path=tmp_path,
    )

    async def fake_guard(config, text, *, workdir):
        return OutboundGuardResult(
            action="block",
            risk="high",
            reason="credential dump",
            safe_to_publish=False,
            text="[REDACTED]",
        )

    monkeypatch.setattr("github_reviewer.workers.outbound.guard_outbound_text", fake_guard)

    with pytest.raises(OutboundBlockedError):
        await post_issue_comment_once(
            ctx,
            item_type="issue",
            item_number=5,
            body="unsafe",
            action="issue_comment",
            input_fingerprint="fp",
            activities=[],
        )

    key = idempotency_key(
        project="proj",
        item_type="issue",
        item_number=5,
        action="issue_comment",
        input_fingerprint="fp",
        body="unsafe",
    )
    record = await repo.get_outbox_action(key)
    assert gh.issue_comment_body is None
    assert record is not None
    assert record.status == "error"
    assert "outbound guard blocked unsafe content" in (record.error or "")

    async with aiosqlite.connect(db) as conn:
        cursor = await conn.execute("SELECT action FROM actions_log")
        rows = await cursor.fetchall()
    assert rows == [("outbound_guard_blocked",)]


@pytest.mark.asyncio
async def test_pr_review_outbound_guard_sanitizes_inline_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "reviewer.db"
    await init_db(db)
    repo = Repository(db)
    cfg = ProjectConfig(name="proj", repo="https://github.com/owner/repo.git")
    gh = _PostGitHub()
    ctx = SimpleNamespace(
        project=SimpleNamespace(config=cfg),
        repo=repo,
        gh=gh,
        run_id=None,
        reference_repo_path=tmp_path,
    )

    async def fake_guard(config, text, *, workdir):
        return OutboundGuardResult(
            action="redact" if "secret" in text else "allow",
            risk="low" if "secret" in text else "none",
            reason="ok",
            safe_to_publish=True,
            text=text.replace("secret", "[REDACTED:TEST]"),
        )

    monkeypatch.setattr("github_reviewer.workers.outbound.guard_outbound_text", fake_guard)

    _, posted, _ = await post_pr_review_once(
        ctx,
        item_number=7,
        body="review body",
        event="COMMENT",
        comments=[{"path": "app.py", "line": 1, "body": "inline secret"}],
        action="pr_review",
        input_fingerprint="fp",
        activities=[],
    )

    assert posted is True
    assert gh.pr_review_body is not None
    assert "review body" in gh.pr_review_body
    assert gh.pr_review_comments == [
        {"path": "app.py", "line": 1, "body": "inline [REDACTED:TEST]"}
    ]
