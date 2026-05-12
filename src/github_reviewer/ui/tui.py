"""Textual TUI for interactive runs."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Container, VerticalScroll
from textual.widgets import Button, RichLog, Static

from .control import RunControl
from .events import RunState
from .widgets import render_log_line, render_maintainer_activity, render_status_line


class StatusBar(Static):
    """Top status line kept visually close to the old Rich header."""


class ActivityPane(VerticalScroll):
    """Scrollable grouped PR/issue activity."""

    can_focus = True

    def compose(self) -> ComposeResult:
        yield Static(id="activity-content")

    def update_from_state(self, state: RunState) -> None:
        self.query_one("#activity-content", Static).update(render_maintainer_activity(state))


class LogPane(RichLog):
    """Scrollable bottom log."""

    can_focus = True


class ReviewMateApp(App[None]):
    """Interactive maintainer-focused TUI."""

    CSS = """
    Screen {
        layout: vertical;
        background: #001b20;
        color: #d8e2ff;
    }

    #status {
        height: 3;
        border: round #808080;
        padding: 0 1;
        content-align: left middle;
    }

    #main {
        height: 1fr;
        layout: vertical;
    }

    #activity-frame {
        height: 1fr;
        border: round white;
        layout: vertical;
    }

    #activity-pane {
        height: 1fr;
        border: none;
        padding: 0 1 0 1;
        scrollbar-size: 1 1;
    }

    #activity-pane:focus {
        border: none;
    }

    #activity-content {
        height: auto;
        width: 100%;
    }

    #run-now {
        dock: bottom;
        width: 14;
        align-horizontal: right;
        margin: 0 1 0 0;
    }

    #log-pane {
        height: 10;
        border: round #808080;
        padding: 0 1;
        scrollbar-size: 1 1;
    }

    #log-pane:focus {
        border: heavy #b8b8b8;
    }
    """

    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("q", "quit", "Quit"),
        ("a", "focus_activity", "Activity"),
        ("l", "focus_log", "Log"),
        ("r", "run_now", "Run now"),
        ("tab", "focus_next_pane", "Switch pane"),
        ("h", "toggle_help", "Help"),
    ]

    def __init__(self, state: RunState, run_control: RunControl | None = None) -> None:
        super().__init__()
        self.state = state
        self.run_control = run_control
        self.ready_event: asyncio.Event | None = None
        self._seen_logs: set[tuple[float, str, str]] = set()
        self._show_help = False

    def compose(self) -> ComposeResult:
        yield StatusBar(id="status")
        with Container(id="main"):
            with Container(id="activity-frame"):
                yield ActivityPane(id="activity-pane")
                yield Button("Run now", id="run-now")
            yield LogPane(
                id="log-pane",
                markup=False,
                highlight=False,
                wrap=False,
                auto_scroll=True,
                max_lines=500,
            )

    def on_mount(self) -> None:
        self.query_one(ActivityPane).focus()
        self.refresh_from_state()
        self.set_interval(0.2, self.refresh_from_state)
        if self.ready_event is not None:
            self.ready_event.set()

    def refresh_from_state(self) -> None:
        status = render_status_line(self.state)
        if self._show_help:
            status = Text.assemble(
                status,
                "\n",
                (
                    "Keys: a activity, l log, r run now, tab switch, "
                    "arrows/page keys scroll, q quit",
                    "dim",
                ),
            )
        elif self.run_control is not None and self.run_control.pending:
            status.append("  •  run queued", style="pink1")
        self.query_one("#status", StatusBar).update(status)
        self.query_one(ActivityPane).update_from_state(self.state)
        self._append_new_logs()

    def action_focus_activity(self) -> None:
        self.query_one(ActivityPane).focus()

    def action_focus_log(self) -> None:
        self.query_one(LogPane).focus()

    def action_focus_next_pane(self) -> None:
        activity = self.query_one(ActivityPane)
        log = self.query_one(LogPane)
        if self.focused is activity:
            log.focus()
        else:
            activity.focus()

    def action_toggle_help(self) -> None:
        self._show_help = not self._show_help
        self.refresh_from_state()

    def action_run_now(self) -> None:
        if self.run_control is not None:
            self.run_control.request_run_now()
        self.refresh_from_state()

    def action_quit(self) -> None:
        self.exit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "run-now":
            self.action_run_now()

    def _append_new_logs(self) -> None:
        log = self.query_one(LogPane)
        current = list(self.state.log_tail)
        for entry in current:
            if entry in self._seen_logs:
                continue
            ts, level, msg = entry
            log.write(render_log_line(ts, level, msg), scroll_end=None, animate=False)
            self._seen_logs.add(entry)


class TextualDisplay:
    """Display adapter used by the orchestrator in TTY mode."""

    def __init__(
        self,
        state: RunState,
        *,
        run_control: RunControl | None = None,
    ) -> None:
        self.state = state
        self.run_control = run_control
        self._app: ReviewMateApp | None = None
        self._task: asyncio.Task[None] | None = None
        self._owner_task: asyncio.Task[object] | None = None
        self._closing = False

    async def __aenter__(self) -> TextualDisplay:
        app = ReviewMateApp(self.state, self.run_control)
        app.ready_event = asyncio.Event()
        self._app = app
        self._owner_task = asyncio.current_task()
        # Use Textual's default application / alternate-screen mode. Inline mode
        # renders under the prompt, which is especially awkward in block-based
        # terminals such as Warp.
        self._task = asyncio.create_task(app.run_async(mouse=True))
        self._task.add_done_callback(self._cancel_owner_on_user_exit)
        with suppress(TimeoutError):
            await asyncio.wait_for(app.ready_event.wait(), timeout=2)
        return self

    async def __aexit__(self, *exc) -> None:
        self._closing = True
        if self._app is not None:
            self._app.exit()
        if self._task is not None:
            with suppress(asyncio.CancelledError):
                await self._task

    def apply(self, event: object) -> None:
        # The app refreshes from RunState on a short timer. Keeping this method
        # no-op preserves the EventBus subscriber contract without coupling
        # worker event emission to Textual internals.
        _ = event

    def _cancel_owner_on_user_exit(self, task: asyncio.Task[None]) -> None:
        _ = task
        if self._closing:
            return
        if self._owner_task is not None and not self._owner_task.done():
            self._owner_task.cancel()
