"""Issue triage decision logic."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..analyzers.merger import MergedIssueReport
from ..github.models import Issue, IssueComment
from ..projects import ProjectConfig
from ..state.repository import ItemRecord, ItemState
from ._grace import NEEDS_INFO_GRACE_HOURS, grace_period_elapsed


@dataclass
class IssueAction:
    final_state: ItemState
    final_verdict: str | None
    labels_to_add: list[str] = field(default_factory=list)
    labels_to_remove: list[str] = field(default_factory=list)
    comment_body: str | None = None
    reason: str = ""

    @property
    def is_noop(self) -> bool:
        return (
            not self.labels_to_add
            and not self.labels_to_remove
            and self.comment_body is None
        )


@dataclass
class IssueDecisionCtx:
    project: ProjectConfig
    issue: Issue
    prior: ItemRecord | None
    comments: list[IssueComment]
    bot_login: str
    merged: MergedIssueReport | None  # None if pre-gate fired


def has_label(issue: Issue, name: str) -> bool:
    return any(lbl.name == name for lbl in issue.labels)


def label(prefix: str, suffix: str) -> str:
    return f"{prefix}/{suffix}"


def pre_analysis_gate(ctx: IssueDecisionCtx) -> IssueAction | None:
    p = ctx.project.labels_prefix

    if has_label(ctx.issue, label(p, "skip")):
        return IssueAction(
            final_state="done",
            final_verdict=None,
            reason="manual skip label present",
        )

    # Awaiting reporter response: silent wait within grace period, then
    # auto-escalate to needs-human without spending tokens on re-analysis.
    if (
        ctx.prior is not None
        and ctx.prior.last_verdict == "needs-info"
        and ctx.prior.state == "done"
        and has_label(ctx.issue, label(p, "needs-info"))
    ):
        cutoff = ctx.prior.last_reviewed_comment_id or 0
        new_human = [
            c
            for c in ctx.comments
            if c.user.login.lower() != ctx.bot_login.lower() and c.id > cutoff
        ]
        if not new_human:
            if grace_period_elapsed(ctx.prior.last_reviewed_at):
                return IssueAction(
                    final_state="done",
                    final_verdict="needs-info",
                    labels_to_add=[
                        label(p, "needs-human"),
                        label(p, "triaged"),
                    ],
                    labels_to_remove=[label(p, "needs-info")],
                    comment_body=(
                        "## Bot — escalating to human\n\n"
                        f"The reporter has not responded within "
                        f"{NEEDS_INFO_GRACE_HOURS} hours. Handing this off "
                        "to a maintainer."
                    ),
                    reason="needs-info grace period elapsed; escalated to human",
                )
            return IssueAction(
                final_state="done",
                final_verdict="needs-info",
                reason="awaiting reporter response; within grace period",
            )
        # else: human replied — fall through to full analysis.

    if (
        ctx.prior is not None
        and has_label(ctx.issue, label(p, "triaged"))
        and ctx.prior.state == "done"
    ):
        # Robust short-circuit: do not require exact match of the latest
        # comment id. We only care whether there are new HUMAN comments
        # above the cutoff. This survives:
        #   * legacy DB rows where last_reviewed_comment_id = NULL,
        #   * a maintainer deleting the bot's previous comment,
        #   * any benign comment churn that doesn't include a human reply.
        cutoff = ctx.prior.last_reviewed_comment_id or 0
        new_human = [
            c
            for c in ctx.comments
            if c.user.login.lower() != ctx.bot_login.lower() and c.id > cutoff
        ]
        if not new_human:
            return IssueAction(
                final_state="done",
                final_verdict=ctx.prior.last_verdict,
                reason="already triaged; no new human comments",
            )
    return None


def _meta_line(primary, secondary) -> str:
    """One-line metadata block for the top of a maintainer comment."""

    bits = [
        f"**Category** `{primary.category}`",
        f"**Severity** `{primary.severity}`",
    ]
    if secondary is not None and (
        secondary.category != primary.category
        or secondary.severity != primary.severity
        or secondary.action != primary.action
    ):
        bits.append(
            f"_(second opinion: `{secondary.category}` / `{secondary.severity}` / `{secondary.action}`)_"
        )
    return " · ".join(bits)


def _footer(merged) -> str:
    """Compact attribution footer, rendered as muted text."""

    seen = []
    if merged.primary is not None:
        seen.append("codex")
    if merged.secondary is not None:
        seen.append("claude")
    if not seen:
        return ""
    note = " + ".join(seen)
    extra = ""
    if merged.divergence_escalated:
        extra = " · escalated due to analyzer divergence"
    return f"<sub>🤖 Reviewed by {note}.{extra}</sub>"


def _render_triage_comment(merged, *, header: str, lead: str = "") -> str:
    primary = merged.primary
    assert primary is not None
    parts: list[str] = [f"## {header}", "", _meta_line(primary, merged.secondary), ""]
    if lead:
        parts += [lead, ""]
    parts.append(primary.summary.strip())
    footer = _footer(merged)
    if footer:
        parts += ["", "---", "", footer]
    return "\n".join(parts)


def decide_after_analysis(ctx: IssueDecisionCtx) -> IssueAction:
    assert ctx.merged is not None
    p = ctx.project.labels_prefix
    primary = ctx.merged.primary
    if primary is None:
        return IssueAction(
            final_state="error",
            final_verdict=None,
            labels_to_add=[label(p, "error")],
            reason="both analyzers failed",
        )

    severity_label = label(p, f"severity-{primary.severity}")
    area_label = label(p, f"area-{primary.category}")
    base_labels = [severity_label, area_label]

    if primary.duplicate_of:
        return IssueAction(
            final_state="done",
            final_verdict=primary.action,
            labels_to_add=[
                label(p, "duplicate-suspect"),
                label(p, "triaged"),
                *base_labels,
            ],
            comment_body=_render_triage_comment(
                ctx.merged,
                header="Bot triage — possible duplicate",
                lead=(
                    f"This may be a duplicate of #{primary.duplicate_of}. "
                    "Maintainer should confirm."
                ),
            ),
            reason=f"duplicate-suspect of #{primary.duplicate_of}",
        )

    if ctx.merged.divergence_escalated:
        return IssueAction(
            final_state="done",
            final_verdict="needs-human",
            labels_to_add=[label(p, "needs-human"), *base_labels],
            comment_body=_render_triage_comment(
                ctx.merged,
                header="Bot triage — needs human review",
                lead="_The two analyzers disagreed on action; escalated for safety._",
            ),
            reason="analyzer divergence",
        )

    if primary.action == "needs-info":
        if not primary.missing_info:
            # Anti-spam: empty missing_info means the analyzer either has no
            # concrete asks (avoid generic boilerplate) or — in repeat-ask
            # cases — already saw its own prior question unanswered. Either
            # way, escalate to a human rather than posting a generic comment.
            return IssueAction(
                final_state="done",
                final_verdict="needs-info",
                labels_to_add=[
                    label(p, "needs-human"),
                    label(p, "triaged"),
                    *base_labels,
                ],
                comment_body=_render_triage_comment(
                    ctx.merged,
                    header="Bot — awaiting reporter response",
                    lead=(
                        "_Bot wanted more information but had nothing concrete "
                        "to ask, or the reporter has not answered a previous "
                        "request. Handing off to a human._"
                    ),
                ),
                reason="needs-info with no concrete asks; escalated",
            )
        asks = "\n".join(f"- {item}" for item in primary.missing_info)
        body = (
            f"Hi @{ctx.issue.user.login} — to triage this, could you provide:\n\n"
            f"{asks}\n\n"
            "---\n\n"
            "**Bot's current read of the issue**\n\n"
            f"{primary.summary.strip()}"
        )
        footer = _footer(ctx.merged)
        if footer:
            body += "\n\n" + footer
        return IssueAction(
            final_state="done",
            final_verdict=primary.action,
            labels_to_add=[label(p, "needs-info"), *base_labels],
            comment_body=body,
            reason="needs-info",
        )

    if primary.action == "needs-human":
        return IssueAction(
            final_state="done",
            final_verdict=primary.action,
            labels_to_add=[
                label(p, "needs-human"),
                label(p, "triaged"),
                *base_labels,
            ],
            comment_body=_render_triage_comment(
                ctx.merged, header="Bot triage — needs human review"
            ),
            reason="needs-human",
        )

    # answered
    reply = primary.suggested_reply or primary.summary
    body = reply.strip()
    footer = _footer(ctx.merged)
    if footer:
        body += "\n\n---\n\n" + footer
    return IssueAction(
        final_state="done",
        final_verdict=primary.action,
        labels_to_add=[label(p, "triaged"), *base_labels],
        comment_body=body,
        reason="answered",
    )
