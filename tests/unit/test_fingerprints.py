from __future__ import annotations

from datetime import UTC, datetime

from github_reviewer.github.models import GitRef, Issue, Label, PullRequest, Repo, User
from github_reviewer.workers.issue_worker import _issue_input_fingerprint
from github_reviewer.workers.pr_worker import _pr_input_fingerprint


def _issue(labels: list[str]) -> Issue:
    now = datetime.now(UTC)
    return Issue(
        number=1,
        state="open",
        title="Bug",
        body="Body",
        user=User(login="alice", id=1),
        labels=[Label(name=name) for name in labels],
        html_url="https://example.test/1",
        created_at=now,
        updated_at=now,
    )


def _ref(ref: str = "feature", sha: str = "a" * 40) -> GitRef:
    return GitRef(
        ref=ref,
        sha=sha,
        user=User(login="alice", id=1),
        repo=Repo(name="repo", full_name="owner/repo"),
    )


def _pr(head_sha: str) -> PullRequest:
    now = datetime.now(UTC)
    return PullRequest(
        number=1,
        state="open",
        draft=False,
        title="PR",
        body="Body",
        user=User(login="alice", id=1),
        labels=[],
        head=_ref(sha=head_sha),
        base=_ref(ref="main", sha="b" * 40),
        mergeable=True,
        mergeable_state="clean",
        merged=False,
        html_url="https://example.test/1",
        created_at=now,
        updated_at=now,
    )


def test_bot_owned_labels_do_not_change_issue_fingerprint() -> None:
    before = _issue_input_fingerprint(
        _issue(["autoreview/needs-info", "bug"]),
        [],
        labels_prefix="autoreview",
    )
    after = _issue_input_fingerprint(
        _issue(["autoreview/needs-human", "autoreview/severity-high", "bug"]),
        [],
        labels_prefix="autoreview",
    )

    assert before == after


def test_human_labels_do_change_issue_fingerprint() -> None:
    before = _issue_input_fingerprint(
        _issue(["bug"]),
        [],
        labels_prefix="autoreview",
    )
    after = _issue_input_fingerprint(
        _issue(["bug", "help wanted"]),
        [],
        labels_prefix="autoreview",
    )

    assert before != after


def test_ignored_comment_does_not_change_issue_actionable_fingerprint() -> None:
    before = _issue_input_fingerprint(
        _issue(["bug"]),
        [],
        labels_prefix="autoreview",
        actionable_parts=[],
    )
    after = _issue_input_fingerprint(
        _issue(["bug"]),
        [],
        labels_prefix="autoreview",
        actionable_parts=[],
    )

    assert before == after


def test_actionable_comment_changes_issue_fingerprint() -> None:
    before = _issue_input_fingerprint(
        _issue(["bug"]),
        [],
        labels_prefix="autoreview",
        actionable_parts=[],
    )
    after = _issue_input_fingerprint(
        _issue(["bug"]),
        [],
        labels_prefix="autoreview",
        actionable_parts=["issue_comment:10"],
    )

    assert before != after


def test_pr_head_change_triggers_even_without_actionable_comments() -> None:
    before = _pr_input_fingerprint(
        _pr("a" * 40),
        [],
        [],
        [],
        labels_prefix="autoreview",
        actionable_parts=[],
    )
    after = _pr_input_fingerprint(
        _pr("c" * 40),
        [],
        [],
        [],
        labels_prefix="autoreview",
        actionable_parts=[],
    )

    assert before != after
