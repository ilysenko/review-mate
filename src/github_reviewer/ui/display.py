"""Two Display backends: Textual TUI for TTY, compact log for non-TTY."""

from __future__ import annotations

import sys
import time
from typing import Protocol

from rich.console import Console

from .control import RunControl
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
from .tui import TextualDisplay
from .widgets import fmt_clock


class Display(Protocol):
    """A subscriber that also knows when the run starts/ends."""

    def apply(self, event: Event) -> None: ...
    async def __aenter__(self) -> Display: ...
    async def __aexit__(self, *exc) -> None: ...


def select_display(
    state: RunState,
    *,
    run_control: RunControl | None = None,
    force_tty: bool | None = None,
) -> Display:
    """Pick Live (TTY) vs Log (non-TTY) renderer."""

    is_tty = sys.stdout.isatty() if force_tty is None else force_tty
    if is_tty:
        return TextualDisplay(state, run_control=run_control)
    return RichLogDisplay(state)


class RichLogDisplay:
    """Compact, line-oriented Rich output for cron / docker logs."""

    def __init__(self, state: RunState) -> None:
        self.state = state
        # `force_terminal=True` keeps colors when piped to docker logs.
        self.console = Console(force_terminal=True, no_color=False, soft_wrap=True)
        self._project_started_at: dict[str, float] = {}

    async def __aenter__(self) -> RichLogDisplay:
        return self

    async def __aexit__(self, *exc) -> None:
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
