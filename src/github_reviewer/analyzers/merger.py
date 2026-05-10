"""Combine Claude + Codex reports. Codex decides; divergence escalates."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .base import IssueAnalyzerResult, PRAnalyzerResult, PRVerdict

logger = logging.getLogger(__name__)

# Risk band ordering for the divergence rule.
_BAND_INDEX: dict[PRVerdict, int] = {
    "trivial": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "needs-info": -1,  # special, neither greater nor lesser; never auto-merges
}


@dataclass
class MergedPRReport:
    final_verdict: PRVerdict
    primary: PRAnalyzerResult | None         # codex
    secondary: PRAnalyzerResult | None       # claude
    divergence_escalated: bool
    notes: list[str]


def _band_distance(a: PRVerdict, b: PRVerdict) -> int:
    if a == "needs-info" or b == "needs-info":
        return 0  # don't escalate on needs-info; it's an orthogonal axis
    return abs(_BAND_INDEX[a] - _BAND_INDEX[b])


def merge_pr_reports(
    codex: PRAnalyzerResult | None,
    claude: PRAnalyzerResult | None,
) -> MergedPRReport:
    """Codex's verdict wins. If Claude diverges by 2+ bands, force needs-human.

    The "needs-human" decision is encoded by the worker, not in the verdict — we
    just flip `divergence_escalated` so the decision layer maps any verdict to
    a needs-human outcome regardless of risk band.
    """

    notes: list[str] = []

    if codex is None and claude is None:
        return MergedPRReport(
            final_verdict="needs-info",
            primary=None,
            secondary=None,
            divergence_escalated=True,
            notes=["Both analyzers failed to produce a parseable report."],
        )

    if codex is None:
        notes.append("Codex unavailable; falling back to Claude as primary.")
        assert claude is not None
        return MergedPRReport(
            final_verdict=claude.verdict,
            primary=claude,
            secondary=None,
            divergence_escalated=False,
            notes=notes,
        )

    if claude is None:
        notes.append("Claude unavailable; using Codex alone (no second opinion).")
        return MergedPRReport(
            final_verdict=codex.verdict,
            primary=codex,
            secondary=None,
            divergence_escalated=False,
            notes=notes,
        )

    if codex.verdict == "needs-info" or claude.verdict == "needs-info":
        # Either side asking for info → needs-info wins.
        return MergedPRReport(
            final_verdict="needs-info",
            primary=codex,
            secondary=claude,
            divergence_escalated=False,
            notes=notes,
        )

    distance = _band_distance(codex.verdict, claude.verdict)
    if distance >= 2:
        notes.append(
            f"Risk band divergence: codex={codex.verdict}, claude={claude.verdict}; "
            f"escalating to needs-human."
        )
        return MergedPRReport(
            final_verdict=codex.verdict,
            primary=codex,
            secondary=claude,
            divergence_escalated=True,
            notes=notes,
        )

    return MergedPRReport(
        final_verdict=codex.verdict,
        primary=codex,
        secondary=claude,
        divergence_escalated=False,
        notes=notes,
    )


@dataclass
class MergedIssueReport:
    primary: IssueAnalyzerResult | None
    secondary: IssueAnalyzerResult | None
    divergence_escalated: bool
    notes: list[str]


def merge_issue_reports(
    codex: IssueAnalyzerResult | None,
    claude: IssueAnalyzerResult | None,
) -> MergedIssueReport:
    notes: list[str] = []
    if codex is None and claude is None:
        return MergedIssueReport(None, None, True, ["Both analyzers failed."])
    if codex is None:
        notes.append("Codex unavailable; using Claude.")
        return MergedIssueReport(claude, None, False, notes)
    if claude is None:
        notes.append("Claude unavailable; using Codex alone.")
        return MergedIssueReport(codex, None, False, notes)
    # Escalate only if one wants needs-human and the other says answered.
    if {codex.action, claude.action} == {"needs-human", "answered"}:
        notes.append(
            f"Issue action divergence: codex={codex.action}, claude={claude.action}; "
            f"escalating to needs-human."
        )
        return MergedIssueReport(codex, claude, True, notes)
    return MergedIssueReport(codex, claude, False, notes)
