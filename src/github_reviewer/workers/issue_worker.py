"""Process a single open issue end-to-end."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from ..analyzers.base import (
    AnalyzerRawResult,
    IssueAnalyzerResult,
    parse_issue_result,
)
from ..analyzers.merger import merge_issue_reports
from ..analyzers.prompts import render_issue_prompt
from ..decisions._grace import NEEDS_INFO_GRACE_HOURS, grace_period_elapsed
from ..decisions.issue import (
    IssueAction,
    IssueDecisionCtx,
    decide_after_analysis,
    pre_analysis_gate,
)
from ..github.activity import (
    Activity,
    activity_cursor_json,
    normalize_issue_activities,
    stable_fingerprint,
)
from ..github.client import GitHubError
from ..github.models import Issue
from ..labels import issue_mutable_labels, reconcile_label_updates
from ..state.repository import ItemRecord
from ..ui.events import (
    AnalyzerFinished,
    AnalyzerStarted,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    LogLine,
)
from ..workspace.secrets import redact
from .comment_gate import evaluate_comment_gate, is_maintainer_feedback_handoff
from .context import WorkerContext
from .outbound import OutboundBlockedError, post_issue_comment_once

logger = logging.getLogger(__name__)


async def process_issue(ctx: WorkerContext, summary: Issue) -> bool:
    project_name = ctx.project.config.name
    # Snapshot the prior decision state before acquiring the lock so the
    # fingerprint state machine can compare against the last completed input,
    # not our temporary 'running' lock row.
    prior = await ctx.repo.get_item(project_name, "issue", summary.number)

    locked = await ctx.repo.acquire_lock(
        project_name,
        "issue",
        summary.number,
        ctx.settings.load_global_config().concurrency.item_lock_stale_after_s,
    )
    if not locked:
        await ctx.bus.emit(
            LogLine(
                level="DEBUG",
                message=f"[{project_name}] Issue #{summary.number} locked elsewhere",
            )
        )
        return False

    await ctx.bus.emit(
        ItemStarted(
            project=project_name, item_type="issue", number=summary.number,
            title=summary.title, author=summary.user.login,
            labels=[label.name for label in summary.labels],
        )
    )

    try:
        return await _process_issue_inner(ctx, summary, prior)
    except BaseException as exc:
        # NB: catch BaseException so asyncio.CancelledError (Ctrl+C, task
        # cancellation) also releases the DB lock. The cleanup write is
        # shielded so the cancellation can't kill it mid-flight.
        is_cancel = isinstance(exc, asyncio.CancelledError)
        if not is_cancel:
            logger.exception("issue worker error: %s", exc)
        try:
            await asyncio.shield(
                ctx.repo.update_after_decision(
                    project_name, "issue", summary.number,
                    new_state="error",
                    last_sha=None,
                    last_verdict=None,
                    last_action="cancelled" if is_cancel else "error",
                )
            )
        except BaseException:
            pass
        await ctx.bus.emit(
            ItemFinished(
                project=project_name, item_type="issue", number=summary.number,
                verdict=None, action="cancelled" if is_cancel else "error",
                final_state="error",
            )
        )
        if is_cancel:
            raise
        return False


async def _process_issue_inner(
    ctx: WorkerContext, summary: Issue, prior
) -> bool:
    project = ctx.project
    project_name = project.config.name
    owner, repo = project.config.owner, project.config.repo_name

    issue = summary
    if issue.state != "open":
        await ctx.repo.mark_item_closed(
            project_name,
            "issue",
            issue.number,
            last_action="closed on GitHub before processing",
        )
        await ctx.bus.emit(
            ItemFinished(
                project=project_name,
                item_type="issue",
                number=issue.number,
                verdict=prior.last_verdict if prior else None,
                action="closed on GitHub before processing",
                final_state="closed",
                labels=[label.name for label in issue.labels],
            )
        )
        return False

    comments = await ctx.gh.list_issue_comments(owner, repo, issue.number)
    activities = normalize_issue_activities(comments)
    comment_gate = await evaluate_comment_gate(
        ctx,
        item_type="issue",
        item_number=issue.number,
        prior=prior,
        activities=activities,
        workdir=ctx.reference_repo_path,
    )
    input_fingerprint = _issue_input_fingerprint(
        issue,
        activities,
        labels_prefix=project.config.labels_prefix,
        actionable_parts=comment_gate.actionable_parts,
    )

    if is_maintainer_feedback_handoff(prior, input_fingerprint, comment_gate):
        return await _execute(
            ctx,
            issue,
            _maintainer_feedback_handoff_action(issue, project.config.labels_prefix, prior),
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
            waiting_since=None,
        )

    same = _same_input_action(ctx, issue, prior, input_fingerprint)
    if same is not None:
        is_escalation = same.reason.startswith("needs-info grace period elapsed")
        return await _execute(
            ctx,
            issue,
            same,
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
            touch_processed_at=is_escalation,
            touch_activity_at=comment_gate.consumed_human_activity,
            waiting_since=None if is_escalation else (prior.waiting_since if prior else None),
        )

    decision_ctx = IssueDecisionCtx(
        project=project.config,
        issue=issue,
        prior=prior,
        comments=comments,
        bot_login=ctx.bot_login,
        merged=None,
    )

    pre = pre_analysis_gate(decision_ctx)
    if pre is not None:
        return await _execute(
            ctx,
            issue,
            pre,
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
        )

    # Run analyzers (no clone needed for issues; they triage from text).
    await ctx.bus.emit(
        ItemStageChanged(project_name, "issue", issue.number, "analyzing")
    )
    prompt = render_issue_prompt(
        template=project.prompts.issue_triage,
        issue=issue,
        repo_full=project.config.repo_full_name,
        comments=comments,
        bot_login=ctx.bot_login,
        activities=activities,
    )

    raw_outputs = await _run_analyzers(ctx, prompt, issue.number)
    codex = next((r for r in raw_outputs if r.name == "codex"), None)
    claude = next((r for r in raw_outputs if r.name == "claude"), None)

    codex_parsed: IssueAnalyzerResult | None = (
        parse_issue_result(codex.raw_text) if codex and not codex.error else None
    )
    claude_parsed: IssueAnalyzerResult | None = (
        parse_issue_result(claude.raw_text) if claude and not claude.error else None
    )
    merged = merge_issue_reports(codex_parsed, claude_parsed)

    decision_ctx.merged = merged
    action = decide_after_analysis(decision_ctx)
    return await _execute(
        ctx,
        issue,
        action,
        activities,
        input_fingerprint=input_fingerprint,
        actionable_parts=comment_gate.actionable_parts,
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _issue_input_fingerprint(
    issue: Issue,
    activities: list[Activity],
    *,
    labels_prefix: str,
    actionable_parts: list[str] | None = None,
) -> str:
    bot_label_prefix = f"{labels_prefix}/"
    human_activity = (
        sorted(set(actionable_parts))
        if actionable_parts is not None
        else [a.fingerprint_part for a in activities if a.is_human]
    )
    return stable_fingerprint(
        {
            "title": issue.title,
            "body": issue.body or "",
            "labels": sorted(
                label.name
                for label in issue.labels
                if not label.name.startswith(bot_label_prefix)
            ),
            "human_activity": human_activity,
        }
    )


def _same_input_action(
    ctx: WorkerContext,
    issue: Issue,
    prior: ItemRecord | None,
    input_fingerprint: str,
) -> IssueAction | None:
    if (
        prior is None
        or prior.state in ("error", "running")
        or prior.last_input_fingerprint != input_fingerprint
    ):
        return None

    p = ctx.project.config.labels_prefix
    if prior.state == "awaiting_reporter" and grace_period_elapsed(prior.waiting_since):
        return IssueAction(
            final_state="needs_human",
            final_verdict=prior.last_verdict or "needs-info",
            labels_to_add=[f"{p}/needs-human", f"{p}/triaged"],
            labels_to_remove=[f"{p}/needs-info"],
            comment_body=(
                "## Bot - escalating to human\n\n"
                f"The reporter has not responded within {NEEDS_INFO_GRACE_HOURS} "
                "hours. Handing this off to a maintainer."
            ),
            reason="needs-info grace period elapsed; escalated to human",
        )

    return IssueAction(
        final_state=prior.state,
        final_verdict=prior.last_verdict,
        reason="input unchanged; no actionable human activity",
    )


def _maintainer_feedback_handoff_action(
    issue: Issue,
    prefix: str,
    prior: ItemRecord | None,
) -> IssueAction:
    stale = [f"{prefix}/needs-info"]
    return IssueAction(
        final_state="human_handoff",
        final_verdict=prior.last_verdict if prior else None,
        labels_to_remove=stale,
        labels_to_keep=_current_mutable_labels_except(
            {label.name for label in issue.labels},
            issue_mutable_labels(prefix),
            stale,
        ),
        reason="maintainer feedback handoff; bot suppressed outbound comment",
    )


def _current_mutable_labels_except(
    current_labels: set[str],
    mutable_labels: tuple[str, ...],
    excluded: list[str],
) -> list[str]:
    return sorted((current_labels & set(mutable_labels)) - set(excluded))


def _waiting_since(action: IssueAction, current: str | None = None) -> str | None:
    if action.final_state == "awaiting_reporter":
        return current or _now()
    return None


def _issue_comment_action_name(action: IssueAction) -> str:
    if action.reason.startswith("needs-info grace period elapsed"):
        return "issue_escalation"
    return "issue_comment"


async def _run_analyzers(
    ctx: WorkerContext, prompt: str, issue_number: int
) -> list[AnalyzerRawResult]:
    project_name = ctx.project.config.name

    async def _one(analyzer) -> AnalyzerRawResult:
        spec = getattr(ctx.project.config.analyzer, analyzer.name, None)
        timeout_s = spec.timeout_s if spec else 600
        await ctx.bus.emit(
            AnalyzerStarted(
                project=project_name, item_type="issue",
                number=issue_number, analyzer=analyzer.name,
            )
        )
        # Issues run analyzers in the reference repo dir.
        result = await analyzer.run(
            prompt, ctx.reference_repo_path, timeout_s=timeout_s,
        )
        parsed = (
            parse_issue_result(result.raw_text)
            if not result.error else None
        )
        await ctx.repo.record_analyzer_output(
            run_id=ctx.run_id,
            project=project_name,
            item_type="issue",
            item_number=issue_number,
            analyzer=analyzer.name,
            raw_output=redact(result.raw_text),
            parsed_json=parsed.model_dump(mode="json") if parsed else None,
            duration_ms=result.duration_ms,
            error=result.error,
        )
        ctx.budget.add_tokens(len(prompt) // 4 + len(result.raw_text) // 4)
        await ctx.bus.emit(
            AnalyzerFinished(
                project=project_name, item_type="issue",
                number=issue_number, analyzer=analyzer.name,
                duration_ms=result.duration_ms, error=result.error,
            )
        )
        return result

    return await asyncio.gather(*(_one(a) for a in ctx.analyzers))


async def _execute(
    ctx: WorkerContext,
    issue: Issue,
    action: IssueAction,
    activities: list[Activity],
    *,
    input_fingerprint: str,
    actionable_parts: list[str],
    touch_processed_at: bool = True,
    touch_activity_at: bool = False,
    waiting_since: str | None = None,
) -> bool:
    project_name = ctx.project.config.name
    owner, repo = ctx.project.config.owner, ctx.project.config.repo_name

    mutated = False
    last_outbound_key: str | None = None
    outbound_error: str | None = None
    if action.labels_to_add or action.labels_to_remove or action.labels_to_keep:
        labels_to_add, labels_to_remove = reconcile_label_updates(
            current_labels={label.name for label in issue.labels},
            labels_to_add=action.labels_to_add,
            labels_to_remove=action.labels_to_remove,
            labels_to_keep=action.labels_to_keep,
            mutable_labels=issue_mutable_labels(ctx.project.config.labels_prefix),
        )
    else:
        labels_to_add = []
        labels_to_remove = []

    for name in labels_to_remove:
        try:
            await ctx.gh.remove_label(owner, repo, issue.number, name)
            mutated = True
        except GitHubError:
            pass
    if labels_to_add:
        try:
            await ctx.gh.add_labels(owner, repo, issue.number, labels_to_add)
            mutated = True
        except GitHubError as e:
            logger.warning("add_labels failed on issue #%s: %s", issue.number, e)

    if action.comment_body:
        try:
            _, posted, last_outbound_key = await post_issue_comment_once(
                ctx,
                item_type="issue",
                item_number=issue.number,
                body=action.comment_body,
                action=_issue_comment_action_name(action),
                input_fingerprint=input_fingerprint,
                activities=activities,
            )
            mutated = mutated or posted
        except (GitHubError, OutboundBlockedError) as e:
            logger.warning("add_issue_comment failed: %s", e)
            outbound_error = f"add_issue_comment failed: {e}"

    next_waiting_since = (
        waiting_since
        if waiting_since is not None
        else _waiting_since(action)
    )
    if outbound_error:
        next_waiting_since = None
    await ctx.repo.update_after_decision(
        project_name, "issue", issue.number,
        new_state="error" if outbound_error else action.final_state,
        last_sha=None,
        last_verdict=action.final_verdict,
        last_action=outbound_error or action.reason or "noop",
        last_input_fingerprint=input_fingerprint,
        last_activity_cursor_json=activity_cursor_json(
            activities,
            actionable_parts=actionable_parts,
        ),
        waiting_since=next_waiting_since,
        last_outbound_key=last_outbound_key,
        touch_processed_at=touch_processed_at or touch_activity_at,
    )
    await ctx.bus.emit(
        ItemFinished(
            project=project_name, item_type="issue", number=issue.number,
            verdict=action.final_verdict,
            action=outbound_error or action.reason or "noop",
            final_state="error" if outbound_error else action.final_state,
            labels=_updated_labels(
                {label.name for label in issue.labels},
                labels_to_add,
                labels_to_remove,
                extra_add=[] if not outbound_error else [f"{ctx.project.config.labels_prefix}/error"],
            ),
        )
    )
    return mutated


def _updated_labels(
    current: set[str],
    labels_to_add: list[str],
    labels_to_remove: list[str],
    *,
    extra_add: list[str] | None = None,
) -> list[str]:
    return sorted((current | set(labels_to_add) | set(extra_add or [])) - set(labels_to_remove))
