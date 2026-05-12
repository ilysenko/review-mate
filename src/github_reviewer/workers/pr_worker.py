"""Process a single open PR end-to-end."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..analyzers.base import (
    AnalyzerRawResult,
    PRAnalyzerResult,
    parse_pr_result,
)
from ..analyzers.merger import MergedPRReport, merge_pr_reports
from ..analyzers.prompts import render_pr_prompt
from ..decisions._grace import NEEDS_INFO_GRACE_HOURS, grace_period_elapsed
from ..decisions.pr import (
    PRAction,
    PRPostAnalysisCtx,
    PRPreAnalysisCtx,
    codeowners_match,
    decide_after_analysis,
    is_fork,
    pre_analysis_gate,
)
from ..github.activity import (
    Activity,
    activity_cursor_json,
    normalize_pr_activities,
    stable_fingerprint,
)
from ..github.client import GitHubError
from ..github.models import CheckRun, IssueComment, PullRequest, WorkflowRun
from ..labels import pr_mutable_labels, reconcile_label_updates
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
from .comment_gate import evaluate_comment_gate, is_maintainer_feedback_handoff
from .context import WorkerContext
from .outbound import OutboundBlockedError, post_issue_comment_once, post_pr_review_once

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
            labels=[label.name for label in summary_pr.labels],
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
                final_state="error",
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
    if pr.state != "open":
        await ctx.repo.mark_item_closed(
            project_name,
            "pr",
            pr.number,
            last_action="closed on GitHub before processing",
        )
        await ctx.bus.emit(
            ItemFinished(
                project=project_name,
                item_type="pr",
                number=pr.number,
                verdict=prior.last_verdict if prior else None,
                action="closed on GitHub before processing",
                final_state="closed",
                labels=[label.name for label in pr.labels],
            )
        )
        return False

    # Fetch all user-visible activity. Bot output is identified by our hidden
    # marker, not by login, so same-account human comments still count.
    comments = await ctx.gh.list_issue_comments(owner, repo, pr.number)
    reviews = await ctx.gh.list_pr_reviews(owner, repo, pr.number)
    review_comments = await ctx.gh.list_pr_review_comments(owner, repo, pr.number)
    activities = normalize_pr_activities(comments, reviews, review_comments)

    # Fetch check runs + workflow runs for head SHA.
    check_runs = await ctx.gh.list_check_runs(owner, repo, pr.head.sha)
    workflow_runs = await ctx.gh.list_workflow_runs_for_sha(owner, repo, pr.head.sha)
    comment_gate = await evaluate_comment_gate(
        ctx,
        item_type="pr",
        item_number=pr.number,
        prior=prior,
        activities=activities,
        workdir=ctx.reference_repo_path,
    )
    input_fingerprint = _pr_input_fingerprint(
        pr,
        activities,
        check_runs,
        workflow_runs,
        labels_prefix=project.config.labels_prefix,
        actionable_parts=comment_gate.actionable_parts,
    )

    if is_maintainer_feedback_handoff(prior, input_fingerprint, comment_gate):
        return await _execute(
            ctx,
            pr,
            _maintainer_feedback_handoff_action(pr, project.config.labels_prefix, prior),
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
            waiting_since=None,
        )

    same = _same_input_action(ctx, pr, prior, input_fingerprint)
    if same is not None:
        is_escalation = same.reason.startswith("needs-info grace period elapsed")
        return await _execute(
            ctx,
            pr,
            same,
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
            touch_processed_at=is_escalation,
            touch_activity_at=comment_gate.consumed_human_activity,
            waiting_since=None if is_escalation else (prior.waiting_since if prior else None),
        )

    # Pre-clone gates (skip / draft) need no clone or scan.
    quick_gate = _quick_pre_gate(pr, prior, [], ctx)
    if quick_gate is not None:
        return await _execute(
            ctx,
            pr,
            quick_gate,
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
        )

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
            reference_repo=ctx.reference_repo_path,
            repo_full=project.config.repo_full_name,
            pr_number=pr.number,
            head_sha=pr.head.sha,
            head_ref=pr.head.ref,
            head_repo_clone_url=head_clone_url,
            github_token=ctx.settings.github_token,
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
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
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
            new_comments_since_last=[],
            check_runs=check_runs,
            workflow_runs=workflow_runs,
            codeowners_text=codeowners_text,
            changed_files=changed_files,
            secrets_findings=findings,
            is_first_time_contributor=is_first_time,
        )

        action_pre = pre_analysis_gate(pre_ctx, bot_login=ctx.bot_login, dry_run=ctx.dry_run)
        if action_pre is not None:
            return await _execute(
                ctx,
                pr,
                action_pre,
                activities,
                input_fingerprint=input_fingerprint,
                actionable_parts=comment_gate.actionable_parts,
            )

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
            repo_full=project.config.repo_full_name,
            diff_excerpt=diff_excerpt,
            comments=comments,
            bot_login=ctx.bot_login,
            activities=activities,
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
        return await _execute(
            ctx,
            pr,
            action,
            activities,
            input_fingerprint=input_fingerprint,
            actionable_parts=comment_gate.actionable_parts,
        )
    finally:
        await ctx.cloner.cleanup(clone)


# ---------- helpers ----------

def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _pr_input_fingerprint(
    pr: PullRequest,
    activities: list[Activity],
    check_runs: list[CheckRun],
    workflow_runs: list[WorkflowRun],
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
            "head_sha": pr.head.sha,
            "draft": pr.draft,
            "mergeable_state": pr.mergeable_state,
            "labels": sorted(
                label.name
                for label in pr.labels
                if not label.name.startswith(bot_label_prefix)
            ),
            "human_activity": human_activity,
            "checks": sorted(
                (
                    {
                        "id": c.id,
                        "name": c.name,
                        "status": c.status,
                        "conclusion": c.conclusion,
                    }
                    for c in check_runs
                ),
                key=lambda c: (c["name"], c["id"]),
            ),
            "workflow_runs": sorted(
                (
                    {
                        "id": r.id,
                        "status": r.status,
                        "conclusion": r.conclusion,
                        "head_sha": r.head_sha,
                    }
                    for r in workflow_runs
                ),
                key=lambda r: r["id"],
            ),
        }
    )


def _same_input_action(
    ctx: WorkerContext,
    pr: PullRequest,
    prior: ItemRecord | None,
    input_fingerprint: str,
) -> PRAction | None:
    if (
        prior is None
        or prior.state in ("error", "running")
        or prior.last_input_fingerprint != input_fingerprint
    ):
        return None

    p = ctx.project.config.labels_prefix
    fork_labels = [f"{p}/fork"] if is_fork(pr) else []
    if prior.state == "awaiting_author" and grace_period_elapsed(prior.waiting_since):
        return PRAction(
            final_state="needs_human",
            final_verdict=prior.last_verdict or "needs-info",
            labels_to_add=[f"{p}/needs-human", *fork_labels],
            labels_to_remove=[f"{p}/needs-info", f"{p}/auto-merged"],
            comment_body=(
                "## Bot - escalating to human\n\n"
                f"No response from the author and no new commits in "
                f"{NEEDS_INFO_GRACE_HOURS} hours since the bot asked for "
                "clarification. Handing this off to a maintainer for review."
            ),
            reason="needs-info grace period elapsed; escalated to human",
        )

    return PRAction(
        final_state=prior.state,
        final_verdict=prior.last_verdict,
        labels_to_keep=_pr_labels_to_keep_for_prior_state(p, pr, prior),
        reason="input unchanged; no actionable human activity",
    )


def _pr_labels_to_keep_for_prior_state(
    prefix: str, pr: PullRequest, prior: ItemRecord
) -> list[str]:
    if prior.state == "human_handoff":
        return _current_mutable_labels_except(
            {label.name for label in pr.labels},
            pr_mutable_labels(prefix),
            [f"{prefix}/needs-info"],
        )

    labels: list[str] = []
    if prior.last_verdict in {"trivial", "low", "medium", "high"}:
        labels.append(f"{prefix}/risk-{prior.last_verdict}")

    if prior.state == "awaiting_tests":
        labels.append(f"{prefix}/awaiting-tests")
    elif prior.state == "tests_failed":
        labels.append(f"{prefix}/tests-failed")
    elif prior.state == "awaiting_author":
        labels.append(f"{prefix}/needs-info")
    elif prior.state == "needs_human":
        labels.append(f"{prefix}/needs-human")
    elif prior.state == "merged":
        labels.append(f"{prefix}/auto-merged")
    elif prior.state == "reviewed" and (prior.last_action or "").startswith("dry-run;"):
        labels.append(f"{prefix}/dryrun-would-merge")

    if is_fork(pr):
        labels.append(f"{prefix}/fork")
    return labels


def _maintainer_feedback_handoff_action(
    pr: PullRequest,
    prefix: str,
    prior: ItemRecord | None,
) -> PRAction:
    stale = [f"{prefix}/needs-info"]
    return PRAction(
        final_state="human_handoff",
        final_verdict=prior.last_verdict if prior else None,
        labels_to_remove=stale,
        labels_to_keep=_current_mutable_labels_except(
            {label.name for label in pr.labels},
            pr_mutable_labels(prefix),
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


def _waiting_since(action: PRAction, current: str | None = None) -> str | None:
    if action.final_state == "awaiting_author":
        return current or _now()
    return None


def _action_slug(prefix: str, reason: str) -> str:
    slug = "".join(ch if ch.isalnum() else "_" for ch in reason.lower()).strip("_")
    return f"{prefix}_{slug[:48]}" if slug else prefix


def _pr_comment_action_name(action: PRAction) -> str:
    if action.reason.startswith("needs-info grace period elapsed"):
        return "pr_escalation"
    return _action_slug("pr_comment", action.reason)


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
    # Only check skip/draft here. Same-input handling already ran, and the full
    # gate runs after we have CI + secrets + codeowners data.
    p = ctx.project.config.labels_prefix
    if any(lbl.name == f"{p}/skip" for lbl in pr.labels):
        return PRAction(final_state="skipped", final_verdict=None, reason="skip label")
    if pr.draft:
        return PRAction(
            final_state="skipped",
            final_verdict=None,
            labels_to_add=[f"{p}/draft"],
            reason="PR is draft",
        )
    _ = cheap_pre  # silence unused warning; kept for symmetry
    _ = prior, new_comments_since_last
    return None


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
            current_labels={label.name for label in pr.labels},
            labels_to_add=action.labels_to_add,
            labels_to_remove=action.labels_to_remove,
            labels_to_keep=action.labels_to_keep,
            mutable_labels=pr_mutable_labels(ctx.project.config.labels_prefix),
        )
    else:
        labels_to_add = []
        labels_to_remove = []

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
    for name in labels_to_remove:
        try:
            await ctx.gh.remove_label(owner, repo, pr.number, name)
            mutated = True
        except GitHubError:
            pass
    if labels_to_add:
        try:
            await ctx.gh.add_labels(owner, repo, pr.number, labels_to_add)
            mutated = True
        except GitHubError as e:
            logger.warning("add_labels failed on PR #%s: %s", pr.number, e)

    # 4. Comment / review.
    if action.review is not None:
        try:
            _, posted, last_outbound_key = await post_pr_review_once(
                ctx,
                item_number=pr.number,
                body=action.review.body,
                event=action.review.event,
                comments=action.review.comments,
                action="pr_review",
                input_fingerprint=input_fingerprint,
                activities=activities,
            )
            mutated = mutated or posted
        except (GitHubError, OutboundBlockedError) as e:
            logger.warning("create_pr_review failed: %s", e)
            outbound_error = f"create_pr_review failed: {e}"
    elif action.comment_body:
        try:
            _, posted, last_outbound_key = await post_issue_comment_once(
                ctx,
                item_type="pr",
                item_number=pr.number,
                body=action.comment_body,
                action=_pr_comment_action_name(action),
                input_fingerprint=input_fingerprint,
                activities=activities,
            )
            mutated = mutated or posted
        except (GitHubError, OutboundBlockedError) as e:
            logger.warning("add_issue_comment failed: %s", e)
            outbound_error = f"add_issue_comment failed: {e}"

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
            outbound_error = f"merge_pr failed: {e}"
            await ctx.gh.add_labels(
                owner, repo, pr.number,
                [f"{ctx.project.config.labels_prefix}/error"],
            )

    next_waiting_since = (
        waiting_since
        if waiting_since is not None
        else _waiting_since(action)
    )
    if outbound_error:
        next_waiting_since = None
    await ctx.repo.update_after_decision(
        project_name, "pr", pr.number,
        new_state="error" if outbound_error else action.final_state,
        last_sha=pr.head.sha,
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
            project=project_name, item_type="pr", number=pr.number,
            verdict=action.final_verdict,
            action=outbound_error or action.reason or "noop",
            final_state="error" if outbound_error else action.final_state,
            labels=_updated_labels(
                {label.name for label in pr.labels},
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
