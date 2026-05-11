"""GitHub activity normalization and hidden bot markers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from .models import IssueComment, PullRequestReview, PullRequestReviewComment

Surface = Literal["issue_comment", "pr_review", "pr_review_comment"]
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}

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
    updated_at: datetime | None = None
    author_association: str = "NONE"
    review_state: str | None = None

    @property
    def is_bot(self) -> bool:
        return self.marker is not None

    @property
    def is_human(self) -> bool:
        return not self.is_bot

    @property
    def fingerprint_part(self) -> str:
        return f"{self.surface}:{self.github_id}"

    @property
    def is_maintainer_like(self) -> bool:
        return self.author_association.upper() in MAINTAINER_ASSOCIATIONS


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


def extract_comment_excerpt(body: str, limit: int = 2000) -> str:
    text = body.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n[... truncated ...]"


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
                updated_at=c.updated_at,
                author_association=c.author_association,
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
                updated_at=review.submitted_at,
                author_association=review.author_association,
                review_state=review.state,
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
                updated_at=comment.updated_at,
                author_association=comment.author_association,
            )
        )
    return sorted(activities, key=lambda a: (a.created_at, a.github_id))


def activity_cursor_json(
    activities: list[Activity],
    *,
    actionable_parts: list[str] | None = None,
) -> str:
    cursor: dict[str, object] = {
        "issue_comment": 0,
        "pr_review": 0,
        "pr_review_comment": 0,
    }
    for activity in activities:
        cursor[activity.surface] = max(int(cursor[activity.surface]), activity.github_id)
    if actionable_parts is not None:
        cursor["actionable_parts"] = sorted(set(actionable_parts))
    return json.dumps(cursor, sort_keys=True, separators=(",", ":"))


def parse_activity_cursor(cursor_json: str | None) -> dict[str, int]:
    if not cursor_json:
        return {
            "issue_comment": 0,
            "pr_review": 0,
            "pr_review_comment": 0,
        }
    try:
        raw = json.loads(cursor_json)
    except json.JSONDecodeError:
        raw = {}
    return {
        "issue_comment": int(raw.get("issue_comment") or 0),
        "pr_review": int(raw.get("pr_review") or 0),
        "pr_review_comment": int(raw.get("pr_review_comment") or 0),
    }


def cursor_actionable_parts(cursor_json: str | None) -> list[str] | None:
    if not cursor_json:
        return None
    try:
        raw = json.loads(cursor_json)
    except json.JSONDecodeError:
        return None
    parts = raw.get("actionable_parts")
    if not isinstance(parts, list):
        return None
    return sorted(str(part) for part in parts if isinstance(part, str))


def new_or_updated_human_activities(
    activities: list[Activity],
    *,
    cursor_json: str | None,
    last_processed_at: str | None,
) -> list[Activity]:
    cursor = parse_activity_cursor(cursor_json)
    processed_at = _parse_datetime(last_processed_at)
    out: list[Activity] = []
    for activity in activities:
        if not activity.is_human:
            continue
        if activity.github_id > cursor.get(activity.surface, 0):
            out.append(activity)
            continue
        if processed_at is None:
            continue
        updated_at = _aware(activity.updated_at or activity.created_at)
        if updated_at > processed_at:
            out.append(activity)
    return out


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


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value
