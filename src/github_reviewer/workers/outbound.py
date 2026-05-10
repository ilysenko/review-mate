"""Idempotent GitHub outbound helpers backed by hidden markers + outbox."""

from __future__ import annotations

from typing import Literal

from ..github.activity import (
    Activity,
    Marker,
    append_marker,
    body_hash,
    find_marker_by_key,
    idempotency_key,
)
from ..github.client import GitHubError
from .context import WorkerContext

ItemType = Literal["pr", "issue"]


async def post_issue_comment_once(
    ctx: WorkerContext,
    *,
    item_type: ItemType,
    item_number: int,
    body: str,
    action: str,
    input_fingerprint: str,
    activities: list[Activity],
) -> tuple[int | None, bool, str]:
    project = ctx.project.config.name
    owner, repo = ctx.project.config.owner, ctx.project.config.repo_name
    key = idempotency_key(
        project=project,
        item_type=item_type,
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        body=body,
    )
    existing = await ctx.repo.get_outbox_action(key)
    if existing and existing.status == "applied":
        return _parse_github_id(existing.github_id), False, key

    marked = find_marker_by_key(activities, key)
    if marked is not None:
        await ctx.repo.record_outbox_pending(
            run_id=ctx.run_id,
            project=project,
            item_type=item_type,
            item_number=item_number,
            action=action,
            input_fingerprint=input_fingerprint,
            idempotency_key=key,
            body_hash=body_hash(body),
            payload={
                "deduped_from_github": True,
                "surface": marked.surface,
            },
        )
        await ctx.repo.mark_outbox_applied(key, marked.github_id)
        return marked.github_id, False, key

    await ctx.repo.record_outbox_pending(
        run_id=ctx.run_id,
        project=project,
        item_type=item_type,
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        body_hash=body_hash(body),
        payload={"surface": "issue_comment", "len": len(body)},
    )
    marker = Marker(
        project=project,
        item_type=item_type,
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        body_hash=body_hash(body),
    )
    try:
        posted = await ctx.gh.add_issue_comment(
            owner, repo, item_number, append_marker(body, marker)
        )
    except GitHubError as exc:
        await ctx.repo.mark_outbox_error(key, str(exc))
        raise
    github_id = posted.get("id") if isinstance(posted, dict) else None
    await ctx.repo.mark_outbox_applied(key, github_id)
    await ctx.repo.record_action(
        ctx.run_id,
        project,
        item_type,
        item_number,
        "comment",
        {"len": len(body), "key": key},
    )
    return _parse_github_id(github_id), True, key


async def post_pr_review_once(
    ctx: WorkerContext,
    *,
    item_number: int,
    body: str,
    event: str,
    comments: list[dict],
    action: str,
    input_fingerprint: str,
    activities: list[Activity],
) -> tuple[int | None, bool, str]:
    project = ctx.project.config.name
    owner, repo = ctx.project.config.owner, ctx.project.config.repo_name
    key = idempotency_key(
        project=project,
        item_type="pr",
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        body=body,
    )
    existing = await ctx.repo.get_outbox_action(key)
    if existing and existing.status == "applied":
        return _parse_github_id(existing.github_id), False, key

    marked = find_marker_by_key(activities, key)
    if marked is not None:
        await ctx.repo.record_outbox_pending(
            run_id=ctx.run_id,
            project=project,
            item_type="pr",
            item_number=item_number,
            action=action,
            input_fingerprint=input_fingerprint,
            idempotency_key=key,
            body_hash=body_hash(body),
            payload={
                "deduped_from_github": True,
                "surface": marked.surface,
            },
        )
        await ctx.repo.mark_outbox_applied(key, marked.github_id)
        return marked.github_id, False, key

    await ctx.repo.record_outbox_pending(
        run_id=ctx.run_id,
        project=project,
        item_type="pr",
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        body_hash=body_hash(body),
        payload={"surface": "pr_review", "event": event, "len": len(body)},
    )
    marker = Marker(
        project=project,
        item_type="pr",
        item_number=item_number,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        body_hash=body_hash(body),
    )
    try:
        posted = await ctx.gh.create_pr_review(
            owner,
            repo,
            item_number,
            body=append_marker(body, marker),
            event=event,
            comments=comments,
        )
    except GitHubError as exc:
        await ctx.repo.mark_outbox_error(key, str(exc))
        raise
    github_id = posted.get("id") if isinstance(posted, dict) else None
    await ctx.repo.mark_outbox_applied(key, github_id)
    await ctx.repo.record_action(
        ctx.run_id,
        project,
        "pr",
        item_number,
        "review",
        {"event": event, "key": key},
    )
    return _parse_github_id(github_id), True, key


def _parse_github_id(value: str | int | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
