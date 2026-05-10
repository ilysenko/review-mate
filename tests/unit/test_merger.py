"""Divergence escalation + tie-breaking in analyzer report merger."""

from __future__ import annotations

from github_reviewer.analyzers.base import (
    IssueAnalyzerResult,
    PRAnalyzerResult,
)
from github_reviewer.analyzers.merger import merge_issue_reports, merge_pr_reports


def _pr(verdict, summary="ok"):
    return PRAnalyzerResult(verdict=verdict, summary=summary)


def test_codex_alone_decides_when_claude_missing():
    out = merge_pr_reports(_pr("trivial"), None)
    assert out.final_verdict == "trivial"
    assert out.divergence_escalated is False


def test_claude_alone_when_codex_missing():
    out = merge_pr_reports(None, _pr("medium"))
    assert out.final_verdict == "medium"
    assert out.divergence_escalated is False


def test_both_missing_yields_needs_info():
    out = merge_pr_reports(None, None)
    assert out.final_verdict == "needs-info"
    assert out.divergence_escalated is True


def test_agreement_passes_through():
    out = merge_pr_reports(_pr("low"), _pr("low"))
    assert out.final_verdict == "low"
    assert out.divergence_escalated is False


def test_one_band_difference_does_not_escalate():
    out = merge_pr_reports(_pr("low"), _pr("medium"))
    assert out.final_verdict == "low"          # codex wins
    assert out.divergence_escalated is False


def test_two_band_difference_escalates():
    out = merge_pr_reports(_pr("trivial"), _pr("high"))
    assert out.final_verdict == "trivial"      # codex still drives the verdict
    assert out.divergence_escalated is True    # …but worker forces needs-human


def test_three_band_difference_escalates():
    out = merge_pr_reports(_pr("trivial"), _pr("high"))
    assert out.divergence_escalated is True


def test_needs_info_wins_either_side():
    a = merge_pr_reports(_pr("needs-info"), _pr("low"))
    b = merge_pr_reports(_pr("low"), _pr("needs-info"))
    assert a.final_verdict == "needs-info"
    assert b.final_verdict == "needs-info"


# ----- issue merger -----

def _issue(action, category="bug", severity="low", summary="ok"):
    return IssueAnalyzerResult(
        category=category, severity=severity, action=action, summary=summary
    )


def test_issue_disagree_answered_vs_human_escalates():
    out = merge_issue_reports(_issue("answered"), _issue("needs-human"))
    assert out.divergence_escalated is True


def test_issue_agree_does_not_escalate():
    out = merge_issue_reports(_issue("answered"), _issue("answered"))
    assert out.divergence_escalated is False
