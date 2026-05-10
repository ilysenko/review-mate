from __future__ import annotations

from rich.console import Console

from github_reviewer.ui.events import (
    CommentGateFinished,
    CommentGateStarted,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    ProjectStarted,
    RunStarted,
    RunState,
    WatchSleepFinished,
    WatchSleepStarted,
    WatchSleepTick,
)
from github_reviewer.ui.widgets import render_activity_panel, render_header, render_projects_table


def test_comment_gate_state_is_visible_without_debug_log() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(ProjectStarted(name="test-repo", prs_total=1, issues_total=0))
    state.apply(
        ItemStarted(
            project="test-repo",
            item_type="pr",
            number=7,
            title="Fix storage lifetime",
            author="alice",
        )
    )

    state.apply(
        CommentGateStarted(
            project="test-repo",
            item_type="pr",
            number=7,
            candidates_count=1,
        )
    )
    item = state.projects["test-repo"].items[("pr", 7)]

    assert item.stage == "comment-gate"
    assert item.comment_gate.status == "running"
    assert item.comment_gate.candidates_count == 1

    state.apply(
        CommentGateFinished(
            project="test-repo",
            item_type="pr",
            number=7,
            candidates_count=1,
            action="ignore",
            confidence=0.93,
            reason="thanks only",
            analyzer="codex",
        )
    )

    text = _render_text(render_activity_panel(state))
    assert "PR#7" in text
    assert "Fix storage lifetime" in text
    assert "comments ignore 0.93 via codex" in text
    assert "thanks only" in text

    state.apply(
        ItemFinished(
            project="test-repo",
            item_type="pr",
            number=7,
            verdict="low",
            action="input unchanged; no action",
        )
    )
    text = _render_text(render_activity_panel(state))
    assert "Recent PR decisions" in text
    assert "comments ignore 0.93 via codex" in text


def test_run_started_resets_project_counters_but_keeps_recent_actions() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(ProjectStarted(name="test-repo", prs_total=1, issues_total=0))
    state.apply(
        ItemStarted(
            project="test-repo",
            item_type="pr",
            number=7,
            title="Fix storage lifetime",
            author="alice",
        )
    )
    state.apply(
        ItemFinished(
            project="test-repo",
            item_type="pr",
            number=7,
            verdict="low",
            action="input unchanged; no action",
        )
    )

    assert state.projects["test-repo"].items_done == 1
    assert state.actions[0].title == "Fix storage lifetime"

    state.apply(RunStarted(mode="watch", started_at=2000))
    state.apply(ProjectStarted(name="test-repo", prs_total=2, issues_total=2))

    project = state.projects["test-repo"]
    assert project.items_done == 0
    assert project.items == {}
    assert state.items_processed == 0
    assert state.actions[0].title == "Fix storage lifetime"


def test_compact_projects_panel_shows_active_item_summary() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(ProjectStarted(name="codex-app", prs_total=0, issues_total=2))
    state.apply(
        ItemStarted(
            project="codex-app",
            item_type="issue",
            number=132,
            title="type_text produces wrong characters",
            author="myhacsint",
        )
    )
    state.apply(ItemStageChanged(project="codex-app", item_type="issue", number=132, stage="analyzing"))

    text = _render_text(render_projects_table(state))
    assert "codex-app" in text
    assert "0/2 items" in text
    assert "PRs 0" in text
    assert "issues 2" in text
    assert "active I#132 analyzing" in text


def test_activity_panel_groups_pull_requests_before_issues() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(ProjectStarted(name="test-repo", prs_total=1, issues_total=1))
    state.apply(
        ItemStarted(
            project="test-repo",
            item_type="issue",
            number=13,
            title="How to deploy?",
            author="bob",
        )
    )
    state.apply(ItemStageChanged(project="test-repo", item_type="issue", number=13, stage="analyzing"))
    state.apply(
        ItemStarted(
            project="test-repo",
            item_type="pr",
            number=7,
            title="Fix storage lifetime",
            author="alice",
        )
    )
    state.apply(ItemStageChanged(project="test-repo", item_type="pr", number=7, stage="cloning"))

    state.apply(
        ItemFinished(
            project="test-repo",
            item_type="issue",
            number=13,
            verdict="needs-human",
            action="input unchanged; no action",
        )
    )
    state.apply(
        ItemFinished(
            project="test-repo",
            item_type="pr",
            number=7,
            verdict="low",
            action="input unchanged; no action",
        )
    )

    text = _render_text(render_activity_panel(state))

    assert text.index("Active pull requests") < text.index("Active issues")
    assert text.index("Recent PR decisions") < text.index("Recent issue decisions")
    assert text.index("PR#7") < text.index("I#13")


def test_header_shows_watch_countdown_during_sleep() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(WatchSleepStarted(next_run_at=1065, interval_s=65))
    state.apply(WatchSleepTick(now=1002))

    text = _render_text(render_header(state))

    assert state.next_run_at == 1065
    assert state.watch_interval_s == 65
    assert "next run in 01m03s" in text


def test_run_started_and_sleep_finished_clear_watch_countdown() -> None:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(WatchSleepStarted(next_run_at=1065, interval_s=65))
    state.apply(WatchSleepFinished())

    assert state.next_run_at is None
    assert state.watch_interval_s is None
    assert "next run in" not in _render_text(render_header(state))

    state.apply(WatchSleepStarted(next_run_at=2065, interval_s=65))
    state.apply(RunStarted(mode="watch", started_at=2000))

    assert state.next_run_at is None
    assert state.watch_interval_s is None


def _render_text(renderable: object) -> str:
    console = Console(width=120, record=True, color_system=None)
    console.print(renderable)
    return console.export_text(styles=False)
