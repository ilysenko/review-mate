"""Idempotent GitHub outbound helpers backed by hidden markers + outbox."""

from __future__ import annotations

from pathlib import Path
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
from .outbound_guard import OutboundGuardResult, guard_outbound_text

ItemType = Literal["pr", "issue"]


class OutboundBlockedError(RuntimeError):
    pass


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

    guard = await _guard_or_block(
        ctx,
        item_type=item_type,
        item_number=item_number,
        body=body,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        surface="issue_comment",
    )
    body = guard.text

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
            "surface": "issue_comment",
            "len": len(body),
            "outbound_guard": _guard_payload(guard),
        },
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
        {"len": len(body), "key": key, "outbound_guard": _guard_payload(guard)},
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

    guard = await _guard_or_block(
        ctx,
        item_type="pr",
        item_number=item_number,
        body=body,
        action=action,
        input_fingerprint=input_fingerprint,
        idempotency_key=key,
        surface="pr_review",
    )
    body = guard.text
    guarded_comments: list[dict] = []
    comment_guards: list[dict] = []
    for idx, comment in enumerate(comments):
        comment_body = str(comment.get("body") or "")
        comment_guard = await _guard_or_block(
            ctx,
            item_type="pr",
            item_number=item_number,
            body=comment_body,
            action=f"{action}_comment",
            input_fingerprint=input_fingerprint,
            idempotency_key=key,
            surface="pr_review_comment",
            comment_index=idx,
        )
        guarded = dict(comment)
        guarded["body"] = comment_guard.text
        guarded_comments.append(guarded)
        comment_guards.append(_guard_payload(comment_guard))
    comments = guarded_comments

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
            "surface": "pr_review",
            "event": event,
            "len": len(body),
            "outbound_guard": _guard_payload(guard),
            "inline_guards": comment_guards,
        },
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
        {
            "event": event,
            "key": key,
            "outbound_guard": _guard_payload(guard),
            "inline_guards": comment_guards,
        },
    )
    return _parse_github_id(github_id), True, key


def _parse_github_id(value: str | int | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _guard_or_block(
    ctx: WorkerContext,
    *,
    item_type: ItemType,
    item_number: int,
    body: str,
    action: str,
    input_fingerprint: str,
    idempotency_key: str,
    surface: str,
    comment_index: int | None = None,
) -> OutboundGuardResult:
    workdir = getattr(ctx, "reference_repo_path", Path.cwd())
    guard = await guard_outbound_text(
        ctx.project.config.outbound_guard,
        body,
        workdir=workdir,
    )
    payload = {
        **_guard_payload(guard),
        "surface": surface,
        "comment_index": comment_index,
    }
    if guard.blocked:
        await ctx.repo.record_outbox_pending(
            run_id=ctx.run_id,
            project=ctx.project.config.name,
            item_type=item_type,
            item_number=item_number,
            action=action,
            input_fingerprint=input_fingerprint,
            idempotency_key=idempotency_key,
            body_hash=body_hash(guard.text),
            payload=payload,
        )
        reason = f"outbound guard blocked unsafe content: {guard.reason}"
        await ctx.repo.mark_outbox_error(idempotency_key, reason)
        await ctx.repo.record_action(
            ctx.run_id,
            ctx.project.config.name,
            item_type,
            item_number,
            "outbound_guard_blocked",
            payload,
        )
        raise OutboundBlockedError(reason)
    if guard.action == "redact" or guard.findings:
        await ctx.repo.record_action(
            ctx.run_id,
            ctx.project.config.name,
            item_type,
            item_number,
            "outbound_guard_redacted",
            payload,
        )
    return guard


def _guard_payload(guard: OutboundGuardResult) -> dict:
    return {
        "action": guard.action,
        "risk": guard.risk,
        "safe_to_publish": guard.safe_to_publish,
        "reason": guard.reason[:300],
        "findings": [finding.tag for finding in guard.findings],
        "model_action": guard.model.action if guard.model else None,
        "model_risk": guard.model.risk if guard.model else None,
        "model_error": guard.model_error,
    }
