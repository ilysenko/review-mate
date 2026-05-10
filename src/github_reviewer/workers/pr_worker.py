"""Process a single open PR end-to-end."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from ..analyzers.base import (
    AnalyzerRawResult,
    PRAnalyzerResult,
    parse_pr_result,
)
from ..analyzers.merger import MergedPRReport, merge_pr_reports
from ..analyzers.prompts import render_pr_prompt
from ..decisions.pr import (
    PRAction,
    PRPostAnalysisCtx,
    PRPreAnalysisCtx,
    codeowners_match,
    decide_after_analysis,
    is_fork,
    pre_analysis_gate,
)
from ..github.client import GitHubError
from ..github.models import IssueComment, PullRequest
from ..state.repository import ItemRecord
from ..ui.events import (
    AnalyzerFinished,
    AnalyzerStarted,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    LogLine,
)
from ..workspace.secrets import redact, scan_directory
from .context import WorkerContext

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

FIRST_TIME_ASSOCIATIONS = {"NONE", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR"}
DIFF_EXCERPT_BYTES = 8000


async def process_pr(ctx: WorkerContext, summary_pr: PullRequest) -> bool:
    """Returns True if any GitHub-mutating action was taken."""

    project_name = ctx.project.config.name

    # Snapshot the prior decision state BEFORE acquiring the lock — otherwise
    # `prior.state` reflects the temporary 'running' our own lock will set,
    # and pre-gate's same-SHA short-circuit can't trust it.
    prior = await ctx.repo.get_item(project_name, "pr", summary_pr.number)

    locked = await ctx.repo.acquire_lock(
        project_name,
        "pr",
        summary_pr.number,
        ctx.settings.load_global_config().concurrency.item_lock_stale_after_s,
    )
    if not locked:
        await ctx.bus.emit(
            LogLine(
                level="DEBUG",
                message=f"[{project_name}] PR #{summary_pr.number} locked by another runner; skipping",
            )
        )
        return False

    await ctx.bus.emit(
        ItemStarted(
            project=project_name, item_type="pr", number=summary_pr.number,
            title=summary_pr.title, author=summary_pr.user.login,
        )
    )

    try:
        return await _process_pr_inner(ctx, summary_pr, prior)
    except BaseException as exc:
        # See issue_worker for rationale: catch CancelledError too, shield
        # the cleanup write so cancellation can't kill it mid-flight.
        is_cancel = isinstance(exc, asyncio.CancelledError)
        if not is_cancel:
            logger.exception("PR worker error: %s", exc)
        try:
            await asyncio.shield(
                ctx.repo.update_after_decision(
                    project_name, "pr", summary_pr.number,
                    new_state="error",
                    last_sha=summary_pr.head.sha,
                    last_reviewed_comment_id=None,
                    last_verdict=None,
                    last_action="cancelled" if is_cancel else "error",
                )
            )
        except BaseException:
            pass
        await ctx.bus.emit(
            ItemFinished(
                project=project_name, item_type="pr", number=summary_pr.number,
                verdict=None, action="cancelled" if is_cancel else "error",
            )
        )
        if is_cancel:
            raise
        return False


async def _process_pr_inner(
    ctx: WorkerContext, summary_pr: PullRequest, prior
) -> bool:
    project = ctx.project
    project_name = project.config.name
    owner, repo = project.config.owner, project.config.repo_name

    # Fetch full PR detail (mergeable_state is only populated here).
    await ctx.bus.emit(ItemStageChanged(project_name, "pr", summary_pr.number, "fetching"))
    pr = await ctx.gh.get_pr(owner, repo, summary_pr.number)

    # Fetch comments (for "new since last review" check + bot self-filter).
    comments = await ctx.gh.list_issue_comments(owner, repo, pr.number)
    new_comments_since_last = _comments_since(comments, prior)

    # Fetch check runs + workflow runs for head SHA.
    check_runs = await ctx.gh.list_check_runs(owner, repo, pr.head.sha)
    workflow_runs = await ctx.gh.list_workflow_runs_for_sha(owner, repo, pr.head.sha)

    # Pre-clone gates (skip / draft / unchanged) need no clone or scan.
    quick_gate = _quick_pre_gate(pr, prior, new_comments_since_last, ctx)
    if quick_gate is not None:
        return await _execute(ctx, pr, quick_gate, comments)

    # Clone for analyzers + secrets scan.
    await ctx.bus.emit(ItemStageChanged(project_name, "pr", pr.number, "cloning"))
    head_clone_url = (
        pr.head.repo.full_name
        if pr.head.repo
        else f"{owner}/{repo}"
    )
    head_clone_url = f"https://github.com/{head_clone_url}.git"

    try:
        clone = await ctx.cloner.clone_pr(
            reference_repo=project.config.local_path,
            repo_full=project.config.repo,
            pr_number=pr.number,
            head_sha=pr.head.sha,
            head_ref=pr.head.ref,
            head_repo_clone_url=head_clone_url,
        )
    except Exception as exc:
        logger.warning("clone failed for PR #%s: %s", pr.number, exc)
        await ctx.bus.emit(
            LogLine(level="WARNING", message=f"clone failed PR #{pr.number}: {exc}")
        )
        return await _execute(
            ctx, pr,
            PRAction(
                final_state="error",
                final_verdict=None,
                labels_to_add=[f"{project.config.labels_prefix}/error"],
                reason=f"clone failed: {exc}",
            ),
        )

    try:
        # Secrets scan.
        await ctx.bus.emit(ItemStageChanged(project_name, "pr", pr.number, "secrets-scan"))
        findings = await scan_directory(clone.path)

        # CODEOWNERS + changed files.
        files = await ctx.gh.get_pr_files(owner, repo, pr.number)
        changed_files = [f["filename"] for f in files]
        codeowners_text = await _maybe_codeowners(ctx, owner, repo)

        is_first_time = pr.author_association in FIRST_TIME_ASSOCIATIONS

        pre_ctx = PRPreAnalysisCtx(
            project=project.config,
            pr=pr,
            prior=prior,
            new_comments_since_last=new_comments_since_last,
            check_runs=check_runs,
            workflow_runs=workflow_runs,
            codeowners_text=codeowners_text,
            changed_files=changed_files,
            secrets_findings=findings,
            is_first_time_contributor=is_first_time,
        )

        action_pre = pre_analysis_gate(pre_ctx, bot_login=ctx.bot_login, dry_run=ctx.dry_run)
        if action_pre is not None:
            return await _execute(ctx, pr, action_pre, comments)

        # Run analyzers in parallel.
        await ctx.bus.emit(ItemStageChanged(project_name, "pr", pr.number, "analyzing"))
        diff = await ctx.gh.get_pr_diff(owner, repo, pr.number)
        diff_excerpt = diff[:DIFF_EXCERPT_BYTES]
        if len(diff) > DIFF_EXCERPT_BYTES:
            diff_excerpt += f"\n\n[... truncated; full diff via `git diff {pr.base.sha}..{pr.head.sha}` in the working dir ...]"

        prompt = render_pr_prompt(
            template=project.prompts.pr_review,
            risk_assessment=project.prompts.risk_assessment,
            pr=pr,
            repo_full=project.config.repo,
            diff_excerpt=diff_excerpt,
            comments=comments,
            bot_login=ctx.bot_login,
        )

        analyzer_outputs = await _run_analyzers(ctx, prompt, clone.path, pr.number)
        codex_raw = next((r for r in analyzer_outputs if r.name == "codex"), None)
        claude_raw = next((r for r in analyzer_outputs if r.name == "claude"), None)

        codex_parsed: PRAnalyzerResult | None = (
            parse_pr_result(codex_raw.raw_text) if codex_raw and not codex_raw.error else None
        )
        claude_parsed: PRAnalyzerResult | None = (
            parse_pr_result(claude_raw.raw_text) if claude_raw and not claude_raw.error else None
        )

        merged: MergedPRReport = merge_pr_reports(codex_parsed, claude_parsed)

        post_ctx = PRPostAnalysisCtx(
            project=project.config,
            pr=pr,
            merged=merged,
            is_fork=is_fork(pr),
            has_codeowners_match=codeowners_match(codeowners_text, changed_files),
            dry_run=ctx.dry_run,
        )
        action = decide_after_analysis(post_ctx)
        return await _execute(ctx, pr, action, comments)
    finally:
        await ctx.cloner.cleanup(clone)


# ---------- helpers ----------

def _quick_pre_gate(
    pr: PullRequest,
    prior: ItemRecord | None,
    new_comments_since_last: list[IssueComment],
    ctx: WorkerContext,
) -> PRAction | None:
    """The cheap gates that don't require a clone."""

    cheap_pre = PRPreAnalysisCtx(
        project=ctx.project.config,
        pr=pr,
        prior=prior,
        new_comments_since_last=new_comments_since_last,
        check_runs=[],  # fed in later if needed
        workflow_runs=[],
        codeowners_text=None,
        changed_files=[],
        secrets_findings=[],
        is_first_time_contributor=False,
    )
    # Only check skip/draft/unchanged gates here. The full gate runs after we
    # have CI + secrets + codeowners data.
    p = ctx.project.config.labels_prefix
    if any(lbl.name == f"{p}/skip" for lbl in pr.labels):
        return PRAction(final_state="done", final_verdict=None, reason="skip label")
    if pr.draft:
        return PRAction(
            final_state="done",
            final_verdict=None,
            labels_to_add=[f"{p}/draft"],
            reason="PR is draft",
        )
    # Same-SHA short-circuit, but only if the prior tick actually finished
    # successfully (state != 'error'/'running'). 'error' means the previous
    # tick exploded — we want a retry, not silently inheriting the failure.
    # 'running' means we just acquired the lock ourselves; mirroring it back
    # would re-persist the temporary lock state into the DB.
    if (
        prior
        and prior.last_sha == pr.head.sha
        and prior.state not in ("error", "running")
    ):
        new_human = [
            c for c in new_comments_since_last
            if c.user.login.lower() != ctx.bot_login.lower()
        ]
        if not new_human:
            return PRAction(
                final_state=prior.state,
                final_verdict=prior.last_verdict,
                reason="head SHA unchanged and no new human comments",
            )
    _ = cheap_pre  # silence unused warning; kept for symmetry
    return None


def _comments_since(
    comments: list[IssueComment], prior: ItemRecord | None
) -> list[IssueComment]:
    if prior is None or prior.last_reviewed_comment_id is None:
        return comments
    cutoff = prior.last_reviewed_comment_id
    return [c for c in comments if c.id > cutoff]


async def _maybe_codeowners(
    ctx: WorkerContext, owner: str, repo: str
) -> str | None:
    try:
        return await ctx.gh.get_codeowners(owner, repo)
    except GitHubError:
        return None


async def _run_analyzers(
    ctx: WorkerContext,
    prompt: str,
    workdir,  # Path
    pr_number: int,
) -> list[AnalyzerRawResult]:
    project_name = ctx.project.config.name

    async def _one(analyzer) -> AnalyzerRawResult:
        spec = getattr(ctx.project.config.analyzer, analyzer.name, None)
        timeout_s = spec.timeout_s if spec else 600
        await ctx.bus.emit(
            AnalyzerStarted(
                project=project_name, item_type="pr",
                number=pr_number, analyzer=analyzer.name,
            )
        )
        result = await analyzer.run(prompt, workdir, timeout_s=timeout_s)
        parsed = (
            parse_pr_result(result.raw_text)
            if not result.error else None
        )
        # Persist redacted raw output + parsed JSON for later inspection.
        await ctx.repo.record_analyzer_output(
            run_id=ctx.run_id,
            project=project_name,
            item_type="pr",
            item_number=pr_number,
            analyzer=analyzer.name,
            raw_output=redact(result.raw_text),
            parsed_json=parsed.model_dump(mode="json") if parsed else None,
            duration_ms=result.duration_ms,
            error=result.error,
        )
        # Rough token accounting: 1 token ≈ 4 chars.
        ctx.budget.add_tokens(len(prompt) // 4 + len(result.raw_text) // 4)
        await ctx.bus.emit(
            AnalyzerFinished(
                project=project_name, item_type="pr",
                number=pr_number, analyzer=analyzer.name,
                duration_ms=result.duration_ms, error=result.error,
            )
        )
        return result

    return await asyncio.gather(*(_one(a) for a in ctx.analyzers))


async def _execute(
    ctx: WorkerContext,
    pr: PullRequest,
    action: PRAction,
    comments: list[IssueComment],
) -> bool:
    project_name = ctx.project.config.name
    owner, repo = ctx.project.config.owner, ctx.project.config.repo_name

    mutated = False
    posted_comment_id: int | None = None

    # 1. Approve workflow runs first (test-running unblock).
    for run_id in action.approve_workflow_runs:
        await ctx.gh.approve_workflow_run(owner, repo, run_id)
        await ctx.repo.record_action(
            ctx.run_id, project_name, "pr", pr.number,
            "approve_workflow_run", {"run_id": run_id},
        )
        mutated = True

    # 2. Trigger workflow_dispatch.
    if action.trigger_dispatch is not None:
        try:
            await ctx.gh.trigger_workflow_dispatch(
                owner, repo,
                action.trigger_dispatch.workflow_file,
                action.trigger_dispatch.ref,
                action.trigger_dispatch.inputs,
            )
            await ctx.repo.record_action(
                ctx.run_id, project_name, "pr", pr.number,
                "workflow_dispatch", {"workflow": action.trigger_dispatch.workflow_file},
            )
            mutated = True
        except GitHubError as e:
            logger.warning("workflow_dispatch failed: %s", e)

    # 3. Apply labels.
    for name in action.labels_to_remove:
        try:
            await ctx.gh.remove_label(owner, repo, pr.number, name)
        except GitHubError:
            pass
    if action.labels_to_add:
        try:
            await ctx.gh.add_labels(owner, repo, pr.number, action.labels_to_add)
            mutated = True
        except GitHubError as e:
            logger.warning("add_labels failed on PR #%s: %s", pr.number, e)

    # 4. Comment / review.
    if action.review is not None:
        try:
            await ctx.gh.create_pr_review(
                owner, repo, pr.number,
                body=action.review.body,
                event=action.review.event,
                comments=action.review.comments,
            )
            mutated = True
            await ctx.repo.record_action(
                ctx.run_id, project_name, "pr", pr.number,
                "review", {"event": action.review.event},
            )
        except GitHubError as e:
            logger.warning("create_pr_review failed: %s", e)
    elif action.comment_body:
        try:
            posted = await ctx.gh.add_issue_comment(
                owner, repo, pr.number, action.comment_body
            )
            posted_comment_id = posted.get("id") if isinstance(posted, dict) else None
            mutated = True
            await ctx.repo.record_action(
                ctx.run_id, project_name, "pr", pr.number,
                "comment", {"len": len(action.comment_body)},
            )
        except GitHubError as e:
            logger.warning("add_issue_comment failed: %s", e)

    # 5. Merge.
    if action.merge:
        try:
            await ctx.gh.merge_pr(
                owner, repo, pr.number,
                method=action.merge_method or "squash",
                sha=pr.head.sha,
            )
            mutated = True
            await ctx.repo.record_action(
                ctx.run_id, project_name, "pr", pr.number,
                "merge", {"method": action.merge_method, "sha": pr.head.sha},
            )
        except GitHubError as e:
            logger.warning("merge_pr failed: %s", e)
            await ctx.gh.add_labels(
                owner, repo, pr.number,
                [f"{ctx.project.config.labels_prefix}/error"],
            )

    # Cutoff for "what we've already seen". Prefer the bot's just-posted
    # comment id; if the bot didn't post a comment this tick, use the latest
    # existing comment so the next tick won't replay the whole thread.
    cutoff_id = posted_comment_id or (comments[-1].id if comments else None)
    await ctx.repo.update_after_decision(
        project_name, "pr", pr.number,
        new_state=action.final_state,
        last_sha=pr.head.sha,
        last_reviewed_comment_id=cutoff_id,
        last_verdict=action.final_verdict,
        last_action=action.reason or "noop",
    )

    await ctx.bus.emit(
        ItemFinished(
            project=project_name, item_type="pr", number=pr.number,
            verdict=action.final_verdict, action=action.reason or "noop",
        )
    )

    return mutated
