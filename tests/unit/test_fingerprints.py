from __future__ import annotations

from datetime import UTC, datetime

from github_reviewer.github.models import Issue, Label, User
from github_reviewer.workers.issue_worker import _issue_input_fingerprint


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
