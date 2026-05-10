"""GitHub activity normalization and hidden bot markers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .models import IssueComment, PullRequestReview, PullRequestReviewComment

Surface = Literal["issue_comment", "pr_review", "pr_review_comment"]

MARKER_PREFIX = "github-reviewer:v1"
_MARKER_RE = re.compile(r"<!--\s*github-reviewer:v1\s+([^>]*)-->")
_KV_RE = re.compile(r"([a-z_]+)=([^\s>]+)")


@dataclass(frozen=True)
class Marker:
    project: str
    item_type: str
    item_number: int
    action: str
    input_fingerprint: str
    idempotency_key: str
    body_hash: str


@dataclass(frozen=True)
class Activity:
    surface: Surface
    github_id: int
    author_login: str
    body: str
    created_at: datetime
    marker: Marker | None

    @property
    def is_bot(self) -> bool:
        return self.marker is not None

    @property
    def is_human(self) -> bool:
        return self.marker is None

    @property
    def fingerprint_part(self) -> str:
        return f"{self.surface}:{self.github_id}"


def body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]


def stable_fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def idempotency_key(
    *,
    project: str,
    item_type: str,
    item_number: int,
    action: str,
    input_fingerprint: str,
    body: str,
) -> str:
    _ = body
    raw = {
        "project": project,
        "item_type": item_type,
        "item_number": item_number,
        "action": action,
        "input": input_fingerprint,
    }
    return stable_fingerprint(raw)[:32]


def render_marker(marker: Marker) -> str:
    return (
        "<!-- "
        f"{MARKER_PREFIX} "
        f"project={marker.project} "
        f"item_type={marker.item_type} "
        f"item_number={marker.item_number} "
        f"action={marker.action} "
        f"input={marker.input_fingerprint} "
        f"key={marker.idempotency_key} "
        f"body={marker.body_hash}"
        " -->"
    )


def append_marker(body: str, marker: Marker) -> str:
    return body.rstrip() + "\n\n" + render_marker(marker)


def parse_marker(body: str | None) -> Marker | None:
    if not body:
        return None
    match = _MARKER_RE.search(body)
    if match is None:
        return None
    parts = {k: v for k, v in _KV_RE.findall(match.group(1))}
    try:
        return Marker(
            project=parts["project"],
            item_type=parts["item_type"],
            item_number=int(parts["item_number"]),
            action=parts["action"],
            input_fingerprint=parts["input"],
            idempotency_key=parts["key"],
            body_hash=parts["body"],
        )
    except (KeyError, ValueError):
        return None


def strip_markers(body: str | None) -> str:
    if not body:
        return ""
    return _MARKER_RE.sub("", body).strip()


def normalize_issue_activities(comments: list[IssueComment]) -> list[Activity]:
    return sorted(
        [
            Activity(
                surface="issue_comment",
                github_id=c.id,
                author_login=c.user.login,
                body=strip_markers(c.body),
                created_at=c.created_at,
                marker=parse_marker(c.body),
            )
            for c in comments
        ],
        key=lambda a: (a.created_at, a.github_id),
    )


def normalize_pr_activities(
    issue_comments: list[IssueComment],
    reviews: list[PullRequestReview],
    review_comments: list[PullRequestReviewComment],
) -> list[Activity]:
    activities: list[Activity] = normalize_issue_activities(issue_comments)
    for review in reviews:
        if not review.body:
            continue
        activities.append(
            Activity(
                surface="pr_review",
                github_id=review.id,
                author_login=review.user.login,
                body=strip_markers(review.body),
                created_at=review.submitted_at or datetime.min,
                marker=parse_marker(review.body),
            )
        )
    for comment in review_comments:
        activities.append(
            Activity(
                surface="pr_review_comment",
                github_id=comment.id,
                author_login=comment.user.login,
                body=strip_markers(comment.body),
                created_at=comment.created_at,
                marker=parse_marker(comment.body),
            )
        )
    return sorted(activities, key=lambda a: (a.created_at, a.github_id))


def activity_cursor_json(activities: list[Activity]) -> str:
    cursor = {
        "issue_comment": 0,
        "pr_review": 0,
        "pr_review_comment": 0,
    }
    for activity in activities:
        cursor[activity.surface] = max(cursor[activity.surface], activity.github_id)
    return json.dumps(cursor, sort_keys=True, separators=(",", ":"))


def find_marker_by_key(activities: list[Activity], idempotency_key: str) -> Activity | None:
    return next(
        (
            a
            for a in activities
            if a.marker is not None and a.marker.idempotency_key == idempotency_key
        ),
        None,
    )


def human_fingerprint_parts(activities: list[Activity]) -> list[str]:
    return [a.fingerprint_part for a in activities if a.is_human]
