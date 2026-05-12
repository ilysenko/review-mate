from __future__ import annotations

from rich.console import Console

from github_reviewer.ui.control import RunControl
from github_reviewer.ui.events import (
    AnalyzerFinished,
    AnalyzerStarted,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    LogLine,
    ProjectStarted,
    RunStarted,
    RunState,
)
from github_reviewer.ui.tui import ActivityPane, LogPane, ReviewMateApp
from github_reviewer.ui.widgets import compact_action_text, render_maintainer_activity


def test_maintainer_activity_groups_items_by_project_and_type() -> None:
    state = _state_with_items()

    text = _render_text(render_maintainer_activity(state))

    assert "codex-app" in text
    assert text.index("Pull requests") < text.index("Issues")
    assert "PR#7" in text
    assert "Fix storage lifetime" in text
    assert "@alice" in text
    assert "analyzing" in text
    assert "labels:[risk-low]" in text
    assert "agents codex" in text
    assert "I#13" in text
    assert "needs-human" in text
    assert "unchanged · no human signal" in text
    assert "input unchanged; no actionable human activity" not in text


def test_compact_action_text_shortens_common_reasons() -> None:
    assert (
        compact_action_text("input unchanged; no actionable human activity")
        == "unchanged · no human signal"
    )
    assert compact_action_text("CI in progress") == "ci running"
    assert compact_action_text("mergeable_state=dirty") == "merge conflict"
    assert compact_action_text("risk=medium") == "risk medium"
    assert compact_action_text("dry-run; would have auto-merged (low)") == "dry-run merge"


async def test_textual_app_mounts_scrollable_panes_and_focus_keys() -> None:
    state = _state_with_items()
    state.apply(LogLine(level="INFO", message="hello from log"))
    run_control = RunControl()
    app = ReviewMateApp(state, run_control)

    async with app.run_test(size=(100, 28)) as pilot:
        await pilot.pause()
        activity = app.query_one(ActivityPane)
        log = app.query_one(LogPane)

        assert activity is not None
        assert log is not None
        assert app.query_one("#run-now") is not None
        assert app.focused is activity

        await pilot.press("l")
        assert app.focused is log

        await pilot.press("a")
        assert app.focused is activity

        await pilot.press("r")
        assert run_control.pending is True

        assert run_control.consume_run_now() is True
        await pilot.click("#run-now")
        assert run_control.pending is True


def _state_with_items() -> RunState:
    state = RunState()
    state.apply(RunStarted(mode="watch", started_at=1000))
    state.apply(ProjectStarted(name="codex-app", prs_total=1, issues_total=1))
    state.apply(
        ItemStarted(
            project="codex-app",
            item_type="pr",
            number=7,
            title="Fix storage lifetime",
            author="alice",
            labels=["autoreview/risk-low"],
        )
    )
    state.apply(ItemStageChanged(project="codex-app", item_type="pr", number=7, stage="analyzing"))
    state.apply(AnalyzerStarted(project="codex-app", item_type="pr", number=7, analyzer="codex"))
    state.apply(
        AnalyzerFinished(
            project="codex-app",
            item_type="pr",
            number=7,
            analyzer="codex",
            duration_ms=120,
            error=None,
        )
    )
    state.apply(
        ItemStarted(
            project="codex-app",
            item_type="issue",
            number=13,
            title="How to deploy?",
            author="bob",
            labels=["autoreview/needs-human"],
        )
    )
    state.apply(
        ItemFinished(
            project="codex-app",
            item_type="issue",
            number=13,
            verdict="needs-human",
            action="input unchanged; no actionable human activity",
            final_state="needs_human",
            labels=["autoreview/needs-human"],
        )
    )
    return state


def _render_text(renderable: object) -> str:
    console = Console(width=140, record=True, color_system=None)
    console.print(renderable)
    return console.export_text(styles=False)
