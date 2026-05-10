"""Process a single open issue end-to-end."""

from __future__ import annotations

import asyncio
import logging

from ..analyzers.base import (
    AnalyzerRawResult,
    IssueAnalyzerResult,
    parse_issue_result,
)
from ..analyzers.merger import merge_issue_reports
from ..analyzers.prompts import render_issue_prompt
from ..decisions.issue import (
    IssueAction,
    IssueDecisionCtx,
    decide_after_analysis,
    pre_analysis_gate,
)
from ..github.client import GitHubError
from ..github.models import Issue
from ..ui.events import (
    AnalyzerFinished,
    AnalyzerStarted,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    LogLine,
)
from ..workspace.secrets import redact
from .context import WorkerContext

logger = logging.getLogger(__name__)


async def process_issue(ctx: WorkerContext, summary: Issue) -> bool:
    project_name = ctx.project.config.name
    # Snapshot the prior decision state BEFORE acquiring the lock — otherwise
    # `prior.state` would reflect the temporary 'running' value our own lock
    # is about to set, and the pre-gate's `state == 'done'` short-circuit
    # would never fire, causing analyzers to run on every tick.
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
                    last_reviewed_comment_id=None,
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
    comments = await ctx.gh.list_issue_comments(owner, repo, issue.number)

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
        return await _execute(ctx, issue, pre, comments)

    # Run analyzers (no clone needed for issues; they triage from text).
    await ctx.bus.emit(
        ItemStageChanged(project_name, "issue", issue.number, "analyzing")
    )
    prompt = render_issue_prompt(
        template=project.prompts.issue_triage,
        issue=issue,
        repo_full=project.config.repo,
        comments=comments,
        bot_login=ctx.bot_login,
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
    return await _execute(ctx, issue, action, comments)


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
        # Issues run analyzers in the reference repo dir (read-only context).
        result = await analyzer.run(
            prompt, ctx.project.config.local_path, timeout_s=timeout_s,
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
    ctx: WorkerContext, issue: Issue, action: IssueAction, comments
) -> bool:
    project_name = ctx.project.config.name
    owner, repo = ctx.project.config.owner, ctx.project.config.repo_name

    mutated = False

    for name in action.labels_to_remove:
        try:
            await ctx.gh.remove_label(owner, repo, issue.number, name)
        except GitHubError:
            pass
    if action.labels_to_add:
        try:
            await ctx.gh.add_labels(owner, repo, issue.number, action.labels_to_add)
            mutated = True
        except GitHubError as e:
            logger.warning("add_labels failed on issue #%s: %s", issue.number, e)

    posted_comment_id: int | None = None
    if action.comment_body:
        try:
            posted = await ctx.gh.add_issue_comment(
                owner, repo, issue.number, action.comment_body
            )
            posted_comment_id = posted.get("id") if isinstance(posted, dict) else None
            mutated = True
            await ctx.repo.record_action(
                ctx.run_id, project_name, "issue", issue.number,
                "comment", {"len": len(action.comment_body)},
            )
        except GitHubError as e:
            logger.warning("add_issue_comment failed: %s", e)

    # Use the bot's own just-posted comment as the cutoff so the next tick's
    # pre-gate doesn't see it as "new human activity" and doesn't re-post.
    last_comment_id = (
        posted_comment_id
        if posted_comment_id is not None
        else (comments[-1].id if comments else None)
    )
    await ctx.repo.update_after_decision(
        project_name, "issue", issue.number,
        new_state=action.final_state,
        last_sha=None,
        last_reviewed_comment_id=last_comment_id,
        last_verdict=action.final_verdict,
        last_action=action.reason or "noop",
    )
    await ctx.bus.emit(
        ItemFinished(
            project=project_name, item_type="issue", number=issue.number,
            verdict=action.final_verdict, action=action.reason or "noop",
        )
    )
    return mutated
