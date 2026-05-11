from __future__ import annotations

from datetime import UTC, datetime

from github_reviewer.analyzers.comment_classifier import CommentClassification
from github_reviewer.github.activity import Activity
from github_reviewer.state.repository import ItemRecord
from github_reviewer.workers.comment_gate import (
    CommentGateResult,
    is_maintainer_feedback_handoff,
)


def _prior(input_fingerprint: str = "fp") -> ItemRecord:
    return ItemRecord(
        project="p1",
        item_type="pr",
        item_number=7,
        state="awaiting_author",
        last_sha="a" * 40,
        last_input_fingerprint=input_fingerprint,
        last_activity_cursor_json=None,
        last_processed_at=None,
        waiting_since="2026-05-11T00:00:00+00:00",
        last_verdict="needs-info",
        last_action="needs-info",
        last_outbound_key=None,
        started_at=None,
    )


def _activity(body: str, association: str = "MEMBER") -> Activity:
    now = datetime.now(UTC)
    return Activity(
        surface="issue_comment",
        github_id=10,
        author_login="maintainer",
        body=body,
        created_at=now,
        marker=None,
        updated_at=now,
        author_association=association,
    )


def test_maintainer_feedback_handoff_requires_unchanged_input() -> None:
    result = CommentGateResult(
        actionable_parts=[],
        candidates=[_activity("Please split this into two commits.")],
        classification=CommentClassification(
            action="maintainer_feedback",
            confidence=0.92,
            reason="maintainer already gave actionable feedback",
        ),
    )

    assert is_maintainer_feedback_handoff(_prior("fp"), "fp", result) is True
    assert is_maintainer_feedback_handoff(_prior("old"), "new", result) is False


def test_maintainer_feedback_handoff_does_not_swallow_review_requests() -> None:
    result = CommentGateResult(
        actionable_parts=[],
        candidates=[_activity("/review please")],
        classification=CommentClassification(
            action="maintainer_feedback",
            confidence=0.92,
            reason="maintainer feedback",
        ),
    )

    assert is_maintainer_feedback_handoff(_prior("fp"), "fp", result) is False


def test_maintainer_feedback_handoff_requires_maintainer_like_comment() -> None:
    result = CommentGateResult(
        actionable_parts=[],
        candidates=[_activity("Please rename this variable.", association="NONE")],
        classification=CommentClassification(
            action="maintainer_feedback",
            confidence=0.92,
            reason="feedback",
        ),
    )

    assert is_maintainer_feedback_handoff(_prior("fp"), "fp", result) is False
