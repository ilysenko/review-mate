"""Decision ladder for PRs — gate ordering + edge cases."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from github_reviewer.analyzers.base import PRAnalyzerResult
from github_reviewer.analyzers.merger import merge_pr_reports
from github_reviewer.decisions.pr import (
    PRPostAnalysisCtx,
    PRPreAnalysisCtx,
    codeowners_match,
    decide_after_analysis,
    is_fork,
    pre_analysis_gate,
)
from github_reviewer.github.models import (
    GitRef,
    Label,
    PullRequest,
    Repo,
    User,
)
from github_reviewer.projects import AnalyzersConfig, ProjectConfig


def _user(login="alice"):
    return User(login=login, id=1)


def _ref(ref="feature", sha="a" * 40, repo_full="owner/repo"):
    return GitRef(
        ref=ref,
        sha=sha,
        user=_user(),
        repo=Repo(name=repo_full.split("/")[1], full_name=repo_full),
    )


def _pr(*, number=1, draft=False, labels=None, head_repo="owner/repo",
        base_repo="owner/repo", head_sha="a" * 40, mergeable_state="clean"):
    now = datetime.now(UTC)
    return PullRequest(
        number=number,
        state="open",
        draft=draft,
        title="t",
        body="b",
        user=_user(),
        labels=[Label(name=name) for name in (labels or [])],
        head=_ref(repo_full=head_repo, sha=head_sha),
        base=_ref(repo_full=base_repo),
        mergeable=True,
        mergeable_state=mergeable_state,
        merged=False,
        html_url="x",
        created_at=now,
        updated_at=now,
    )


def _project(**overrides) -> ProjectConfig:
    return ProjectConfig(
        name="proj",
        repo="owner/repo",
        local_path=Path("/tmp/repo"),
        default_branch="main",
        auto_merge=overrides.pop("auto_merge", True),
        allow_fork_automerge=overrides.pop("allow_fork_automerge", False),
        analyzer=AnalyzersConfig(),
        **overrides,
    )


def _ctx(pr, **kw) -> PRPreAnalysisCtx:
    base = dict(
        project=_project(),
        pr=pr,
        prior=None,
        new_comments_since_last=[],
        check_runs=[],
        workflow_runs=[],
        codeowners_text=None,
        changed_files=[],
        secrets_findings=[],
        is_first_time_contributor=False,
    )
    base.update(kw)
    return PRPreAnalysisCtx(**base)


def test_skip_label_short_circuits():
    pr = _pr(labels=["autoreview/skip"])
    a = pre_analysis_gate(_ctx(pr), bot_login="bot", dry_run=False)
    assert a is not None
    assert a.reason == "manual skip label present"
    assert a.is_noop


def test_draft_labels_and_exits():
    pr = _pr(draft=True)
    a = pre_analysis_gate(_ctx(pr), bot_login="bot", dry_run=False)
    assert a is not None
    assert "autoreview/draft" in a.labels_to_add


def test_fork_detected():
    pr = _pr(head_repo="someone-else/fork", base_repo="owner/repo")
    assert is_fork(pr) is True


def test_codeowners_match_glob():
    text = "/src/migrations/ @dba\n/.github/ @ops\n"
    assert codeowners_match(text, ["src/migrations/0042.sql"]) is True
    assert codeowners_match(text, ["docs/readme.md"]) is False


def test_post_analysis_medium_forces_needs_human():
    pr = _pr()
    codex = PRAnalyzerResult(verdict="medium", summary="touches business logic")
    claude = PRAnalyzerResult(verdict="medium", summary="confirms")
    merged = merge_pr_reports(codex, claude)
    ctx = PRPostAnalysisCtx(
        project=_project(),
        pr=pr,
        merged=merged,
        is_fork=False,
        has_codeowners_match=False,
        dry_run=False,
    )
    a = decide_after_analysis(ctx)
    assert "autoreview/needs-human" in a.labels_to_add
    assert a.merge is False
    assert a.review is not None
    assert "## Bot review: maintainer review required" in a.review.body
    assert "**Recommendation**: `maintainer review required`" in a.review.body
    assert "**Risk level**: `medium`" in a.review.body
    assert "**Verdict**" not in a.review.body


def test_post_analysis_trivial_auto_merges_when_allowed():
    pr = _pr()
    codex = PRAnalyzerResult(verdict="trivial", summary="docs")
    merged = merge_pr_reports(codex, None)
    ctx = PRPostAnalysisCtx(
        project=_project(auto_merge=True),
        pr=pr,
        merged=merged,
        is_fork=False,
        has_codeowners_match=False,
        dry_run=False,
    )
    a = decide_after_analysis(ctx)
    assert a.merge is True
    assert "autoreview/auto-merged" in a.labels_to_add
    assert a.review is not None
    assert "## Bot review: merge recommended" in a.review.body
    assert "**Recommendation**: `merge recommended`" in a.review.body
    assert "**Risk level**: `trivial`" in a.review.body
    assert "**Verdict**" not in a.review.body


def test_post_analysis_dryrun_does_not_merge():
    pr = _pr()
    merged = merge_pr_reports(
        PRAnalyzerResult(verdict="trivial", summary="docs"), None
    )
    ctx = PRPostAnalysisCtx(
        project=_project(auto_merge=True),
        pr=pr,
        merged=merged,
        is_fork=False,
        has_codeowners_match=False,
        dry_run=True,
    )
    a = decide_after_analysis(ctx)
    assert a.merge is False
    assert "autoreview/dryrun-would-merge" in a.labels_to_add
    assert a.review is not None
    assert "**Recommendation**: `merge recommended`" in a.review.body
    assert "Dry-run mode is enabled" in a.review.body


def test_post_analysis_codeowners_forces_human():
    pr = _pr()
    merged = merge_pr_reports(
        PRAnalyzerResult(verdict="trivial", summary="touches /src/migrations"), None
    )
    ctx = PRPostAnalysisCtx(
        project=_project(auto_merge=True),
        pr=pr,
        merged=merged,
        is_fork=False,
        has_codeowners_match=True,
        dry_run=False,
    )
    a = decide_after_analysis(ctx)
    assert a.merge is False
    assert "autoreview/needs-human" in a.labels_to_add
    assert a.review is not None
    assert "**Recommendation**: `maintainer review required`" in a.review.body
    assert "CODEOWNERS matched" in a.review.body


def test_post_analysis_fork_blocks_automerge():
    pr = _pr(head_repo="someone/fork")
    merged = merge_pr_reports(
        PRAnalyzerResult(verdict="trivial", summary="docs in fork"), None
    )
    ctx = PRPostAnalysisCtx(
        project=_project(auto_merge=True, allow_fork_automerge=False),
        pr=pr,
        merged=merged,
        is_fork=True,
        has_codeowners_match=False,
        dry_run=False,
    )
    a = decide_after_analysis(ctx)
    assert a.merge is False
    assert a.review is not None
    assert "**Recommendation**: `merge recommended`" in a.review.body
    assert "comes from a fork" in a.review.body


def test_failed_ci_labels_tests_failed():
    from github_reviewer.github.models import CheckRun

    pr = _pr()
    failing = CheckRun(
        id=1, name="ci", status="completed", conclusion="failure",
    )
    a = pre_analysis_gate(
        _ctx(pr, check_runs=[failing]), bot_login="bot", dry_run=False
    )
    assert a is not None
    assert "autoreview/tests-failed" in a.labels_to_add


def test_pending_ci_yields_awaiting_tests():
    from github_reviewer.github.models import CheckRun

    pr = _pr()
    pending = CheckRun(id=1, name="ci", status="in_progress")
    a = pre_analysis_gate(
        _ctx(pr, check_runs=[pending]), bot_login="bot", dry_run=False
    )
    assert a is not None
    assert "autoreview/awaiting-tests" in a.labels_to_add
    assert a.final_state == "awaiting_tests"


def test_needs_info_enters_awaiting_author():
    pr = _pr()
    merged = merge_pr_reports(
        PRAnalyzerResult(
            verdict="needs-info",
            summary="cannot judge",
            questions=["What behavior should empty titles have?"],
        ),
        None,
    )
    ctx = PRPostAnalysisCtx(
        project=_project(auto_merge=True),
        pr=pr,
        merged=merged,
        is_fork=False,
        has_codeowners_match=False,
        dry_run=False,
    )
    a = decide_after_analysis(ctx)
    assert a.final_state == "awaiting_author"
    assert "autoreview/needs-info" in a.labels_to_add
    assert a.review is not None
    assert "## Bot review: author input required" in a.review.body
    assert "**Recommendation**: `author input required`" in a.review.body
    assert "**Risk level**: `needs-info`" in a.review.body
