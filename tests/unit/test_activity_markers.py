from __future__ import annotations

from datetime import UTC, datetime

from github_reviewer.github.activity import (
    Marker,
    activity_cursor_json,
    append_marker,
    cursor_actionable_parts,
    human_fingerprint_parts,
    idempotency_key,
    new_or_updated_human_activities,
    normalize_issue_activities,
    parse_activity_cursor,
    parse_marker,
    strip_markers,
)
from github_reviewer.github.models import IssueComment, User


def _comment(
    id_: int,
    login: str,
    body: str,
    *,
    author_association: str = "NONE",
) -> IssueComment:
    now = datetime.now(UTC)
    return IssueComment(
        id=id_,
        user=User(login=login, id=id_),
        body=body,
        created_at=now,
        updated_at=now,
        author_association=author_association,
    )


def test_marker_round_trips_and_is_stripped_from_prompt_body() -> None:
    marker = Marker(
        project="proj",
        item_type="issue",
        item_number=12,
        action="issue_comment_needs_info",
        input_fingerprint="a" * 64,
        idempotency_key="b" * 32,
        body_hash="c" * 24,
    )
    body = append_marker("Visible body", marker)

    assert parse_marker(body) == marker
    assert strip_markers(body) == "Visible body"


def test_same_login_without_marker_is_human_activity() -> None:
    marker = Marker(
        project="proj",
        item_type="issue",
        item_number=1,
        action="issue_comment",
        input_fingerprint="a" * 64,
        idempotency_key="b" * 32,
        body_hash="c" * 24,
    )
    activities = normalize_issue_activities(
        [
            _comment(1, "ilysenko", append_marker("Bot text", marker)),
            _comment(2, "ilysenko", "What? sorry"),
        ]
    )

    assert activities[0].is_bot
    assert activities[1].is_human
    assert human_fingerprint_parts(activities) == ["issue_comment:2"]


def test_markerless_bot_like_comment_is_human_activity() -> None:
    activities = normalize_issue_activities(
        [
            _comment(
                1,
                "ilysenko",
                "## Bot review\n\n**Verdict**: `trivial`\n\nOld body",
            ),
            _comment(2, "ilysenko", "Human follow-up"),
        ]
    )

    assert activities[0].is_human
    assert activities[1].is_human
    assert human_fingerprint_parts(activities) == [
        "issue_comment:1",
        "issue_comment:2",
    ]


def test_idempotency_key_is_body_agnostic_for_same_input() -> None:
    first = idempotency_key(
        project="proj",
        item_type="pr",
        item_number=4,
        action="pr_review",
        input_fingerprint="a" * 64,
        body="first analyzer wording",
    )
    second = idempotency_key(
        project="proj",
        item_type="pr",
        item_number=4,
        action="pr_review",
        input_fingerprint="a" * 64,
        body="second analyzer wording",
    )

    assert first == second


def test_activity_cursor_tracks_actionable_parts() -> None:
    activities = normalize_issue_activities(
        [
            _comment(1, "alice", "real answer"),
            _comment(2, "alice", "thanks"),
        ]
    )

    cursor = activity_cursor_json(activities, actionable_parts=["issue_comment:1"])

    assert parse_activity_cursor(cursor)["issue_comment"] == 2
    assert cursor_actionable_parts(cursor) == ["issue_comment:1"]


def test_new_or_updated_human_activities_uses_cursor() -> None:
    activities = normalize_issue_activities(
        [
            _comment(1, "alice", "old"),
            _comment(2, "alice", "new"),
        ]
    )
    cursor = activity_cursor_json([activities[0]], actionable_parts=[])

    candidates = new_or_updated_human_activities(
        activities,
        cursor_json=cursor,
        last_processed_at=None,
    )

    assert [a.fingerprint_part for a in candidates] == ["issue_comment:2"]


def test_activity_tracks_maintainer_like_author_association() -> None:
    activities = normalize_issue_activities(
        [
            _comment(
                1,
                "maintainer",
                "Please split this into two commits.",
                author_association="MEMBER",
            ),
            _comment(2, "alice", "Done"),
        ]
    )

    assert activities[0].author_association == "MEMBER"
    assert activities[0].is_maintainer_like is True
    assert activities[1].is_maintainer_like is False
