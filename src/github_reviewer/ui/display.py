"""Two Display backends: full Live UI for TTY, compact log for non-TTY."""

from __future__ import annotations

import sys
import time
from typing import Protocol

from rich.console import Console
from rich.layout import Layout
from rich.live import Live

from .events import (
    AnalyzerFinished,
    AnalyzerStarted,
    BudgetUpdated,
    CommentGateFinished,
    CommentGateStarted,
    Event,
    ItemFinished,
    ItemStageChanged,
    ItemStarted,
    LogLine,
    ProjectFinished,
    ProjectStarted,
    RunFinished,
    RunStarted,
    RunState,
)
from .widgets import (
    fmt_clock,
    render_activity_panel,
    render_finished_summary,
    render_header,
    render_log_tail,
    render_projects_table,
)


class Display(Protocol):
    """A subscriber that also knows when the run starts/ends."""

    def apply(self, event: Event) -> None: ...
    def __enter__(self) -> Display: ...
    def __exit__(self, *exc) -> None: ...


def select_display(state: RunState, *, force_tty: bool | None = None) -> Display:
    """Pick Live (TTY) vs Log (non-TTY) renderer."""

    is_tty = sys.stdout.isatty() if force_tty is None else force_tty
    if is_tty:
        return RichLiveDisplay(state)
    return RichLogDisplay(state)


class RichLiveDisplay:
    """Full-screen Live UI for interactive runs."""

    def __init__(self, state: RunState) -> None:
        self.state = state
        self.console = Console()
        self._live: Live | None = None
        self._layout = self._build_layout()

    def _build_layout(self) -> Layout:
        layout = Layout(name="root")
        layout.split_column(
            Layout(name="header", size=3),
            Layout(name="body"),
            Layout(name="log", size=10),
        )
        layout["body"].split_row(
            Layout(name="activity", ratio=5),
            Layout(name="projects", ratio=2),
        )
        return layout

    def __enter__(self) -> RichLiveDisplay:
        self._render_into_layout()
        self._live = Live(
            self._layout,
            console=self.console,
            refresh_per_second=8,
            screen=False,
            transient=False,
        )
        self._live.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        # Final render so the last state is visible after exit.
        self._render_into_layout()
        if self._live is not None:
            self._live.__exit__(*exc)

    def _render_into_layout(self) -> None:
        self._layout["header"].update(render_header(self.state))
        self._layout["activity"].update(render_activity_panel(self.state))
        self._layout["projects"].update(render_projects_table(self.state))
        self._layout["log"].update(render_log_tail(self.state))

    def apply(self, event: Event) -> None:
        # State already updated by the bus's other subscriber (RunState).
        # We just trigger a re-render.
        self._render_into_layout()
        if isinstance(event, RunFinished):
            # Show summary panel briefly in the primary activity slot.
            self._layout["activity"].update(render_finished_summary(self.state))


class RichLogDisplay:
    """Compact, line-oriented Rich output for cron / docker logs."""

    def __init__(self, state: RunState) -> None:
        self.state = state
        # `force_terminal=True` keeps colors when piped to docker logs.
        self.console = Console(force_terminal=True, no_color=False, soft_wrap=True)
        self._project_started_at: dict[str, float] = {}

    def __enter__(self) -> RichLogDisplay:
        return self

    def __exit__(self, *exc) -> None:
        if self.state.started_at and self.state.finished_at is None:
            self._line(f"[bold]run interrupted after {time.time() - self.state.started_at:.0f}s[/]")

    def apply(self, event: Event) -> None:
        if isinstance(event, RunStarted):
            self._line(
                f"[bold cyan]▶ run started[/] mode={event.mode} "
                f"at {fmt_clock(include_tz=True)}"
            )
        elif isinstance(event, ProjectStarted):
            self._project_started_at[event.name] = time.time()
            self._line(
                f"[bold]── project[/] [cyan]{event.name}[/] — "
                f"PRs={event.prs_total} issues={event.issues_total}"
            )
        elif isinstance(event, ProjectFinished):
            elapsed = time.time() - self._project_started_at.get(event.name, time.time())
            self._line(
                f"[dim]── project[/] [cyan]{event.name}[/] [green]done[/] "
                f"in {elapsed:.0f}s"
            )
        elif isinstance(event, ItemStarted):
            sym = "PR" if event.item_type == "pr" else "I"
            self._line(
                f"  [white]{sym}#{event.number}[/] [dim]({event.author})[/] "
                f"{event.title[:80]}"
            )
        elif isinstance(event, ItemStageChanged):
            sym = "PR" if event.item_type == "pr" else "I"
            self._line(f"  [dim]  → {sym}#{event.number} stage={event.stage}[/]")
        elif isinstance(event, CommentGateStarted):
            sym = "PR" if event.item_type == "pr" else "I"
            self._line(
                f"  [cyan]  →[/] {sym}#{event.number} comment gate checking "
                f"{event.candidates_count} new human activity"
            )
        elif isinstance(event, CommentGateFinished):
            sym = "PR" if event.item_type == "pr" else "I"
            if event.error:
                self._line(
                    f"  [red]  ✗[/] {sym}#{event.number} comment gate failed"
                    f"{f' via {event.analyzer}' if event.analyzer else ''}: {event.error[:120]}"
                )
            else:
                confidence = (
                    f" ({event.confidence:.2f})"
                    if event.confidence is not None
                    else ""
                )
                self._line(
                    f"  [green]  ✓[/] {sym}#{event.number} comment gate "
                    f"{event.action or '—'}{confidence}"
                    f"{f' via {event.analyzer}' if event.analyzer else ''}"
                )
        elif isinstance(event, AnalyzerStarted):
            sym = "PR" if event.item_type == "pr" else "I"
            self._line(
                f"  [dim]  → {sym}#{event.number} {event.analyzer} starting…[/]"
            )
        elif isinstance(event, AnalyzerFinished):
            sym = "PR" if event.item_type == "pr" else "I"
            ms = event.duration_ms
            if event.error:
                self._line(
                    f"  [red]  ✗ {sym}#{event.number} {event.analyzer} "
                    f"errored ({ms}ms): {event.error[:120]}[/]"
                )
            else:
                self._line(
                    f"  [green]  ✓[/] {sym}#{event.number} {event.analyzer} "
                    f"finished ({ms}ms)"
                )
        elif isinstance(event, ItemFinished):
            sym = "PR" if event.item_type == "pr" else "I"
            verdict_color = {
                "trivial": "green", "low": "bright_green",
                "medium": "yellow", "high": "red",
                "needs-info": "cyan",
            }.get(event.verdict or "", "white")
            color = "red" if event.action == "error" else verdict_color
            self._line(
                f"  [{color}]●[/] {sym}#{event.number} verdict={event.verdict or '—'} "
                f"action={event.action}"
            )
        elif isinstance(event, RunFinished):
            self._line(
                f"[bold green]■ run finished[/] items={event.items_processed} "
                f"errors={event.errors} duration={event.duration_s:.0f}s"
            )
        elif isinstance(event, LogLine):
            level_color = {"WARNING": "yellow", "ERROR": "red", "DEBUG": "dim"}.get(
                event.level, "white"
            )
            self._line(
                f"  [{level_color}]{event.level:<7}[/] [dim]{event.message}[/]"
            )
        elif isinstance(event, BudgetUpdated):
            # Suppress per-event budget noise; orchestrator can log roll-ups.
            pass

    def _line(self, msg: str) -> None:
        ts = fmt_clock()
        self.console.print(f"[dim]{ts}[/] {msg}", highlight=False)
