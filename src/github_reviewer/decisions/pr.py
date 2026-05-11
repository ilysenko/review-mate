"""PR decision ladder. Pure: in → typed action, out. Worker executes."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field

from ..analyzers.merger import MergedPRReport
from ..github.models import CheckRun, IssueComment, PullRequest, WorkflowRun
from ..projects import ProjectConfig
from ..state.repository import ItemRecord, ItemState
from ..workspace.secrets import SecretFinding

# ---------- typed action ----------

@dataclass
class TriggerDispatchSpec:
    workflow_file: str
    ref: str
    inputs: dict[str, str] = field(default_factory=dict)


@dataclass
class ReviewSpec:
    body: str
    event: str = "COMMENT"
    comments: list[dict] = field(default_factory=list)


@dataclass
class PRAction:
    final_state: ItemState
    final_verdict: str | None
    labels_to_add: list[str] = field(default_factory=list)
    labels_to_remove: list[str] = field(default_factory=list)
    labels_to_keep: list[str] = field(default_factory=list)
    comment_body: str | None = None
    review: ReviewSpec | None = None
    merge: bool = False
    merge_method: str | None = None
    approve_workflow_runs: list[int] = field(default_factory=list)
    trigger_dispatch: TriggerDispatchSpec | None = None
    reason: str = ""

    @property
    def is_noop(self) -> bool:
        return (
            not self.merge
            and not self.labels_to_add
            and not self.labels_to_remove
            and not self.labels_to_keep
            and self.comment_body is None
            and self.review is None
            and not self.approve_workflow_runs
            and self.trigger_dispatch is None
        )


# ---------- inputs ----------

@dataclass
class PRPreAnalysisCtx:
    project: ProjectConfig
    pr: PullRequest
    prior: ItemRecord | None
    new_comments_since_last: list[IssueComment]
    check_runs: list[CheckRun]
    workflow_runs: list[WorkflowRun]
    codeowners_text: str | None
    changed_files: list[str]
    secrets_findings: list[SecretFinding]
    is_first_time_contributor: bool


@dataclass
class PRPostAnalysisCtx:
    project: ProjectConfig
    pr: PullRequest
    merged: MergedPRReport
    is_fork: bool
    has_codeowners_match: bool
    dry_run: bool


# ---------- helpers ----------

def is_fork(pr: PullRequest) -> bool:
    head_repo = pr.head.repo
    base_repo = pr.base.repo
    if head_repo is None or base_repo is None:
        return False
    return head_repo.full_name != base_repo.full_name


def has_label(pr: PullRequest, name: str) -> bool:
    return any(lbl.name == name for lbl in pr.labels)


def label(prefix: str, suffix: str) -> str:
    return f"{prefix}/{suffix}"


def codeowners_match(text: str | None, changed_files: list[str]) -> bool:
    if not text or not changed_files:
        return False
    patterns: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # First whitespace-token is the pattern; rest is owners.
        pattern = line.split()[0]
        patterns.append(pattern)
    if not patterns:
        return False
    for changed in changed_files:
        for pattern in patterns:
            if _codeowners_match_one(pattern, changed):
                return True
    return False


def _codeowners_match_one(pattern: str, path: str) -> bool:
    # Very simplified CODEOWNERS matching: leading '/' anchors at root,
    # trailing '/' means directory prefix, else fnmatch against the path.
    if pattern.startswith("/"):
        pattern = pattern.lstrip("/")
        if pattern.endswith("/"):
            return path.startswith(pattern)
        if "*" in pattern or "?" in pattern or "[" in pattern:
            return fnmatch.fnmatch(path, pattern)
        return path == pattern or path.startswith(pattern + "/")
    if pattern.endswith("/"):
        return f"/{pattern}" in f"/{path}/"
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, f"*/{pattern}")


def _ci_state(check_runs: list[CheckRun]) -> str:
    """Returns one of: 'none', 'pending', 'failed', 'success'."""

    if not check_runs:
        return "none"
    failed = False
    pending = False
    for cr in check_runs:
        if cr.status != "completed":
            pending = True
            continue
        conclusion = (cr.conclusion or "").lower()
        if conclusion in ("failure", "timed_out", "action_required", "cancelled"):
            failed = True
        elif conclusion in ("neutral", "skipped", "success", "stale"):
            continue
        else:
            failed = True
    if failed:
        return "failed"
    if pending:
        return "pending"
    return "success"


def _summarize_failed_checks(check_runs: list[CheckRun]) -> str:
    failed = [
        c
        for c in check_runs
        if c.status == "completed"
        and (c.conclusion or "").lower() in ("failure", "timed_out", "cancelled")
    ]
    if not failed:
        return ""
    lines = ["The following CI checks are failing:", ""]
    for c in failed[:5]:
        link = f" — {c.html_url}" if c.html_url else ""
        lines.append(f"- **{c.name}**: {c.conclusion}{link}")
    if len(failed) > 5:
        lines.append(f"- … and {len(failed) - 5} more")
    return "\n".join(lines)


# ---------- pre-analysis gate ----------

def pre_analysis_gate(
    ctx: PRPreAnalysisCtx, *, bot_login: str, dry_run: bool
) -> PRAction | None:
    """Run gates 1-8 from the plan. Return an Action if we bail; else None."""

    p = ctx.project.labels_prefix
    fork_labels: list[str] = [label(p, "fork")] if is_fork(ctx.pr) else []

    # 1. manual skip
    if has_label(ctx.pr, label(p, "skip")):
        return PRAction(
            final_state="skipped",
            final_verdict=None,
            reason="manual skip label present",
        )

    # 2. draft
    if ctx.pr.draft:
        return PRAction(
            final_state="skipped",
            final_verdict=None,
            labels_to_add=[label(p, "draft")],
            reason="PR is draft",
        )

    # 3. unchanged-input short-circuit and awaiting-author grace handling live
    # in the worker fingerprint state machine. This function only decides what
    # to do for a genuinely new input.

    # 4. fork visibility (analysis still runs; only auto-merge is gated;
    #    `fork_labels` is computed at top of function so earlier branches
    #    can reference it).

    # 5. secrets short-circuit
    if ctx.secrets_findings:
        from ..workspace.secrets import summarize_findings

        body = summarize_findings(ctx.secrets_findings)
        return PRAction(
            final_state="needs_human",
            final_verdict=None,
            labels_to_add=[
                label(p, "secrets-detected"),
                label(p, "needs-human"),
                *fork_labels,
            ],
            labels_to_remove=[label(p, "auto-merged")],
            comment_body=body,
            reason="secret(s) detected in diff; raw diff was not sent to analyzers",
        )

    # 6. CI state
    state = _ci_state(ctx.check_runs)
    if state == "none":
        # First-time contributor: approve any pending workflow runs.
        approves = [r.id for r in ctx.workflow_runs if r.status == "waiting"]
        if approves and ctx.is_first_time_contributor:
            return PRAction(
                final_state="awaiting_tests",
                final_verdict=None,
                labels_to_add=[label(p, "awaiting-tests"), *fork_labels],
                approve_workflow_runs=approves,
                reason="first-time contributor; approved pending workflow runs",
            )
        # No checks at all and we have a configured workflow_dispatch trigger.
        if ctx.project.triggers_workflow_dispatch:
            return PRAction(
                final_state="awaiting_tests",
                final_verdict=None,
                labels_to_add=[label(p, "awaiting-tests"), *fork_labels],
                trigger_dispatch=TriggerDispatchSpec(
                    workflow_file=ctx.project.triggers_workflow_dispatch,
                    ref=ctx.pr.head.ref,
                    inputs={"pr_number": str(ctx.pr.number)},
                ),
                reason="no checks for head SHA; triggering configured workflow",
            )
        # No way to trigger: just wait.
        return PRAction(
            final_state="awaiting_tests",
            final_verdict=None,
            labels_to_add=[label(p, "awaiting-tests"), *fork_labels],
            reason="no checks for head SHA; waiting",
        )

    if state == "pending":
        return PRAction(
            final_state="awaiting_tests",
            final_verdict=None,
            labels_to_add=[label(p, "awaiting-tests"), *fork_labels],
            labels_to_remove=[label(p, "tests-failed")],
            reason="CI in progress",
        )

    if state == "failed":
        return PRAction(
            final_state="tests_failed",
            final_verdict=None,
            labels_to_add=[label(p, "tests-failed"), *fork_labels],
            labels_to_remove=[label(p, "awaiting-tests")],
            comment_body=_summarize_failed_checks(ctx.check_runs),
            reason="CI failed",
        )

    # 7. mergeable_state
    ms = (ctx.pr.mergeable_state or "").lower()
    if ms in ("dirty", "behind"):
        return PRAction(
            final_state="needs_human",
            final_verdict=None,
            labels_to_add=[label(p, "conflict"), *fork_labels],
            labels_to_remove=[label(p, "auto-merged"), label(p, "awaiting-tests")],
            comment_body=(
                "This PR has merge conflicts or is behind the base branch. "
                "Please rebase / merge `"
                f"{ctx.pr.base.ref}` and push again."
            ),
            reason=f"mergeable_state={ms}",
        )
    if ms == "blocked":
        return PRAction(
            final_state="needs_human",
            final_verdict=None,
            labels_to_add=[label(p, "needs-human"), *fork_labels],
            reason="branch protection blocking; bot will not bypass",
        )

    # 8. CODEOWNERS — if matched, we'll force needs-human in post-analysis.
    # Don't gate here: we still want the analyzer report for the human reviewer.
    return None  # → run analyzers


# ---------- post-analysis decision ----------

def decide_after_analysis(ctx: PRPostAnalysisCtx) -> PRAction:
    p = ctx.project.labels_prefix
    merged = ctx.merged
    fork_labels = [label(p, "fork")] if ctx.is_fork else []

    # Both analyzers failed.
    if merged.primary is None and merged.secondary is None:
        return PRAction(
            final_state="error",
            final_verdict=None,
            labels_to_add=[label(p, "error"), *fork_labels],
            comment_body=(
                "Both Claude Code and Codex failed to produce a parseable report. "
                "Will retry next tick."
            ),
            reason="both analyzers failed",
        )

    verdict = merged.final_verdict

    # needs-info
    if verdict == "needs-info":
        primary = merged.primary or merged.secondary
        questions = (primary.questions if primary else [])
        if not questions:
            # Anti-spam: analyzer signalled needs-info with empty questions[],
            # which means the bot had already asked and the author hasn't
            # answered. Hand off to a human instead of looping with another
            # generic "could you clarify" comment.
            summary = (primary.summary if primary else "") or (
                "PR is awaiting the author's response to a previous bot question."
            )
            return PRAction(
                final_state="needs_human",
                final_verdict="needs-info",
                labels_to_add=[label(p, "needs-human"), *fork_labels],
                labels_to_remove=[label(p, "needs-info"), label(p, "auto-merged")],
                review=ReviewSpec(
                    body=(
                        "## Review Mate: maintainer review required\n\n"
                        "🔵 **Recommendation**: `maintainer review required`\n"
                        "**Risk level**: `needs-info`\n\n"
                        "The bot already asked for author input and no new answer "
                        "was detected.\n\n"
                        + summary.strip()
                    )
                ),
                reason="needs-info but bot already asked; escalating to human",
            )
        body = (
            "## Review Mate: author input required\n\n"
            "🔵 **Recommendation**: `author input required`\n"
            "**Risk level**: `needs-info`\n\n"
            "Ask the author for clarification before deciding whether to merge.\n\n"
            "### Questions for the author\n\n"
            + "\n".join(f"- {q}" for q in questions)
        )
        return PRAction(
            final_state="awaiting_author",
            final_verdict=verdict,
            labels_to_add=[label(p, "needs-info"), *fork_labels],
            labels_to_remove=[label(p, "auto-merged")],
            review=ReviewSpec(body=body),
            reason="analyzer asked for more info",
        )

    risk_label = label(p, f"risk-{verdict}")

    # Forced needs-human conditions: divergence escalation OR codeowners hit.
    if merged.divergence_escalated or ctx.has_codeowners_match:
        return PRAction(
            final_state="needs_human",
            final_verdict=verdict,
            labels_to_add=[risk_label, label(p, "needs-human"), *fork_labels],
            labels_to_remove=[label(p, "auto-merged")],
            review=ReviewSpec(body=_render_full_review(merged, ctx), event="COMMENT"),
            reason=(
                "codeowners match" if ctx.has_codeowners_match
                else "analyzers diverged on risk band"
            ),
        )

    # medium/high → human review
    if verdict in ("medium", "high"):
        return PRAction(
            final_state="needs_human",
            final_verdict=verdict,
            labels_to_add=[risk_label, label(p, "needs-human"), *fork_labels],
            labels_to_remove=[label(p, "auto-merged")],
            review=ReviewSpec(body=_render_full_review(merged, ctx), event="COMMENT"),
            reason=f"risk={verdict}",
        )

    # trivial/low → maybe auto-merge
    auto_merge_allowed = (
        ctx.project.auto_merge
        and verdict in ctx.project.risk_levels_for_automerge
        and (not ctx.is_fork or ctx.project.allow_fork_automerge)
    )

    if auto_merge_allowed and not ctx.dry_run:
        return PRAction(
            final_state="merged",
            final_verdict=verdict,
            labels_to_add=[risk_label, label(p, "auto-merged")],
            labels_to_remove=[
                label(p, "needs-human"),
                label(p, "needs-info"),
                label(p, "awaiting-tests"),
            ],
            review=ReviewSpec(body=_render_summary_comment(merged), event="COMMENT"),
            merge=True,
            merge_method=ctx.project.merge_method,
            reason=f"auto-merge: {verdict}",
        )

    # auto-merge would have happened, but dry-run is enabled.
    if auto_merge_allowed and ctx.dry_run:
        return PRAction(
            final_state="reviewed",
            final_verdict=verdict,
            labels_to_add=[risk_label, label(p, "dryrun-would-merge")],
            review=ReviewSpec(body=_render_dryrun_comment(merged), event="COMMENT"),
            reason=f"dry-run; would have auto-merged ({verdict})",
        )

    # Low-risk result, but project/fork policy leaves the final merge to a maintainer.
    return PRAction(
        final_state="reviewed",
        final_verdict=verdict,
        labels_to_add=[risk_label, *fork_labels],
        labels_to_remove=[label(p, "needs-human")],
        review=ReviewSpec(
            body=_render_manual_merge_comment(merged, ctx), event="COMMENT"
        ),
        reason=(
            f"risk={verdict}; auto-merge not allowed by config"
            + (" (fork)" if ctx.is_fork and not ctx.project.allow_fork_automerge else "")
        ),
    )


# ---------- comment renderers ----------

_VERDICT_EMOJI = {
    "trivial": "🟢",
    "low": "🟢",
    "medium": "🟡",
    "high": "🔴",
    "needs-info": "🔵",
}

_RECOMMENDATION_BY_VERDICT = {
    "trivial": (
        "merge recommended",
        "This looks safe to merge after the usual maintainer checks.",
    ),
    "low": (
        "merge recommended",
        "This looks safe to merge after the usual maintainer checks.",
    ),
    "medium": (
        "maintainer review required",
        "Review this before merging; the risk is non-trivial.",
    ),
    "high": (
        "merge not recommended yet",
        "Do not merge until the flagged risks are addressed.",
    ),
    "needs-info": (
        "author input required",
        "Ask the author for clarification before deciding whether to merge.",
    ),
}


def _recommendation_for(
    merged: MergedPRReport,
    *,
    recommendation: str | None = None,
    recommendation_detail: str | None = None,
) -> tuple[str, str]:
    primary = merged.primary
    if primary is None:
        return (
            recommendation or "maintainer review required",
            recommendation_detail or "No analyzer produced a parseable report.",
        )
    default, default_detail = _RECOMMENDATION_BY_VERDICT[primary.verdict]
    return recommendation or default, recommendation_detail or default_detail


def _recommendation_block(
    merged: MergedPRReport,
    *,
    recommendation: str | None = None,
    recommendation_detail: str | None = None,
    automation_note: str | None = None,
) -> list[str]:
    primary = merged.primary
    rec, detail = _recommendation_for(
        merged,
        recommendation=recommendation,
        recommendation_detail=recommendation_detail,
    )
    if primary is None:
        lines = [f"⚪ **Recommendation**: `{rec}`", "", detail]
    else:
        emoji = _VERDICT_EMOJI.get(primary.verdict, "•")
        lines = [
            f"{emoji} **Recommendation**: `{rec}`",
            f"**Risk level**: `{primary.verdict}`",
        ]
        if (
            merged.secondary is not None
            and merged.secondary.verdict != primary.verdict
        ):
            lines.append(f"**Second opinion risk**: `{merged.secondary.verdict}`")
        lines += ["", detail]
    if automation_note:
        lines += ["", f"**Automation**: {automation_note}"]
    return lines


def _render_summary_comment(
    merged: MergedPRReport,
    *,
    recommendation: str | None = None,
    recommendation_detail: str | None = None,
    automation_note: str | None = None,
) -> str:
    rec, _ = _recommendation_for(
        merged,
        recommendation=recommendation,
        recommendation_detail=recommendation_detail,
    )
    primary = merged.primary
    body: list[str] = [
        f"## Review Mate: {rec}",
        "",
        *_recommendation_block(
            merged,
            recommendation=recommendation,
            recommendation_detail=recommendation_detail,
            automation_note=automation_note,
        ),
    ]
    if primary is None:
        body += ["", "_No analyzer report._"]
        return "\n".join(body)

    body += ["", primary.summary.strip()]
    if primary.risks:
        body += ["", "### Risks", ""] + [f"- {r}" for r in primary.risks]
    if primary.questions:
        body += ["", "### Questions for the author", ""] + [
            f"- {q}" for q in primary.questions
        ]
    if primary.references:
        body += ["", "### References", ""] + [f"- `{r}`" for r in primary.references]
    if merged.notes:
        body += ["", "> " + " ".join(merged.notes)]
    return "\n".join(body)


def _forced_review_recommendation(ctx: PRPostAnalysisCtx) -> tuple[str, str]:
    if ctx.has_codeowners_match:
        return (
            "maintainer review required",
            "CODEOWNERS matched, so the bot will not auto-merge this PR.",
        )
    return (
        "maintainer review required",
        "The analyzers disagreed enough that a human should make the merge call.",
    )


def _automation_note_for_manual_review(ctx: PRPostAnalysisCtx) -> str | None:
    if ctx.is_fork and not ctx.project.allow_fork_automerge:
        return "The bot did not merge because this PR comes from a fork."
    if not ctx.project.auto_merge:
        return "The bot did not merge because auto-merge is disabled for this project."
    return None


def _render_full_review(merged: MergedPRReport, ctx: PRPostAnalysisCtx) -> str:
    recommendation = None
    recommendation_detail = None
    if merged.divergence_escalated or ctx.has_codeowners_match:
        recommendation, recommendation_detail = _forced_review_recommendation(ctx)

    body = [
        _render_summary_comment(
            merged,
            recommendation=recommendation,
            recommendation_detail=recommendation_detail,
        )
    ]
    if merged.secondary is not None:
        body += [
            "",
            "<details><summary>Second opinion (Claude)</summary>",
            "",
            f"**Risk level**: `{merged.secondary.verdict}`",
            "",
            merged.secondary.summary.strip(),
        ]
        if merged.secondary.risks:
            body += ["", "**Risks**", ""] + [f"- {r}" for r in merged.secondary.risks]
        body += ["", "</details>"]
    if ctx.has_codeowners_match:
        body += [
            "",
            "> ⚠️ This PR touches files covered by `CODEOWNERS`. The bot will not "
            "auto-merge regardless of risk level.",
        ]
    body += [
        "",
        "---",
        "",
        "<sub>🤖 Reviewed by codex + claude.</sub>",
    ]
    return "\n".join(body)


def _render_dryrun_comment(merged: MergedPRReport) -> str:
    return _render_summary_comment(
        merged,
        recommendation="merge recommended",
        recommendation_detail=(
            "This looks safe to merge after the usual maintainer checks."
        ),
        automation_note="Dry-run mode is enabled, so the bot did not merge.",
    )


def _render_manual_merge_comment(
    merged: MergedPRReport,
    ctx: PRPostAnalysisCtx,
) -> str:
    return _render_summary_comment(
        merged,
        automation_note=_automation_note_for_manual_review(ctx),
    )
