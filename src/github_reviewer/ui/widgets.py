"""Builders for individual Rich panels rendered from RunState."""

from __future__ import annotations

import time

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .events import AnalyzerState, ProjectUIState, RunState

_VERDICT_STYLE = {
    "trivial": "green",
    "low": "bright_green",
    "medium": "yellow",
    "high": "red",
    "needs-info": "cyan",
}


def _fmt_duration(seconds: float) -> str:
    if seconds < 1:
        return "0s"
    if seconds < 60:
        return f"{int(seconds)}s"
    m, s = divmod(int(seconds), 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _project_status_icon(p: ProjectUIState) -> Text:
    if p.status == "queued":
        return Text("⏸", style="dim")
    if p.status == "running":
        return Text("⠋", style="cyan")
    if p.status == "done":
        return Text("✓", style="green")
    return Text("?")


def _analyzer_pill(a: AnalyzerState) -> Text:
    if a.status == "running":
        return Text(f"{a.name}⠋", style="cyan")
    if a.status == "done":
        return Text(f"{a.name}✓", style="green")
    if a.status == "error":
        return Text(f"{a.name}✗", style="red")
    return Text(f"{a.name}…", style="dim")


def render_header(state: RunState) -> Panel:
    elapsed = (state.finished_at or time.time()) - state.started_at if state.started_at else 0
    line = Text()
    line.append("GitHub Auto-Reviewer", style="bold")
    line.append(f"  •  mode={state.mode}", style="dim")
    line.append(f"  •  elapsed {_fmt_duration(elapsed)}", style="dim")
    line.append(f"  •  items {state.items_processed}", style="white")
    if state.errors:
        line.append(f"  •  errors {state.errors}", style="red")
    if state.budget.tokens_max:
        pct = state.budget.tokens_used / state.budget.tokens_max * 100
        line.append(f"  •  tokens {pct:5.1f}%", style="dim")
    if state.budget.api_max:
        pct = state.budget.api_used / state.budget.api_max * 100
        line.append(f"  •  api {pct:5.1f}%", style="dim")
    return Panel(line, border_style="cyan", padding=(0, 1))


def render_projects_table(state: RunState) -> Panel:
    table = Table(
        box=box.SIMPLE,
        expand=True,
        show_header=True,
        header_style="bold",
        pad_edge=False,
    )
    table.add_column("", width=2)
    table.add_column("Project", overflow="fold")
    table.add_column("Items", justify="right", width=8)
    table.add_column("Elapsed", justify="right", width=8)
    table.add_column("Active", overflow="fold")

    for p in state.projects.values():
        items_total = p.prs_total + p.issues_total
        items_str = (
            f"{p.items_done}/{items_total}" if items_total else f"{p.items_done}"
        )
        elapsed = (p.finished_at or time.time()) - p.started_at if p.started_at else 0

        active_pieces: list[Text] = []
        running_items = [
            i for i in p.items.values()
            if i.finished_at is None and i.stage not in ("queued",)
        ]
        for item in running_items[:3]:
            piece = Text()
            sym = "PR" if item.item_type == "pr" else "I "
            piece.append(f"{sym}#{item.number} ", style="bold")
            piece.append(f"{item.stage} ", style="dim")
            for a in item.analyzers.values():
                piece.append(_analyzer_pill(a))
                piece.append(" ")
            active_pieces.append(piece)
        if len(running_items) > 3:
            active_pieces.append(Text(f"… +{len(running_items) - 3} more", style="dim"))

        active = Group(*active_pieces) if active_pieces else Text("—", style="dim")

        style = "dim" if p.status == "queued" else None
        table.add_row(
            _project_status_icon(p),
            Text(p.name, style=style or "white"),
            items_str,
            _fmt_duration(elapsed),
            active,
        )

    return Panel(table, title="Projects", border_style="blue", padding=(0, 0))


def render_actions_table(state: RunState) -> Panel:
    """Vertical action feed — one entry per pair of lines.

    Avoids the table-with-tiny-columns problem on narrow terminals: each
    action takes two lines (header + detail) and never tries to wrap a
    word like "needs-human" into a 4-char column.
    """

    if not state.actions:
        body: Group | Text = Text("(no actions yet)", style="dim")
        return Panel(body, title="Recent actions", border_style="magenta")

    blocks: list[Text] = []
    for rec in list(state.actions)[:15]:
        ts = time.strftime("%H:%M:%S", time.localtime(rec.ts))
        verdict_style = _VERDICT_STYLE.get(rec.verdict or "", "white")
        action_style = "red" if rec.action == "error" else "white"
        item = ("PR" if rec.item_type == "pr" else "I") + f"#{rec.number}"

        head = Text(no_wrap=True, overflow="ellipsis")
        head.append(f"{ts} ", style="dim")
        head.append(f"{item:<7} ", style="bold")
        head.append(rec.verdict or "—", style=verdict_style)
        blocks.append(head)

        detail = Text(no_wrap=True, overflow="ellipsis")
        detail.append("        ", style="dim")  # indent under timestamp
        detail.append(f"{rec.project} · ", style="cyan")
        detail.append(rec.action, style=action_style)
        blocks.append(detail)

    return Panel(Group(*blocks), title="Recent actions", border_style="magenta")


def render_log_tail(state: RunState) -> Panel:
    lines: list[Text] = []
    for ts, level, msg in list(state.log_tail):
        t = time.strftime("%H:%M:%S", time.localtime(ts))
        style = {"WARNING": "yellow", "ERROR": "red", "DEBUG": "dim"}.get(level, "white")
        line = Text()
        line.append(f"{t} ", style="dim")
        line.append(f"{level:<7} ", style=style)
        line.append(msg, style=style if level in ("WARNING", "ERROR") else "white")
        lines.append(line)
    body = Group(*lines) if lines else Text("(no log lines yet)", style="dim")
    return Panel(body, title="Log", border_style="grey50")


def render_finished_summary(state: RunState) -> Panel:
    duration = (state.finished_at or time.time()) - state.started_at
    lines = [
        Text(f"Run finished — mode={state.mode}", style="bold"),
        Text(f"Duration: {_fmt_duration(duration)}"),
        Text(f"Items processed: {state.items_processed}"),
    ]
    if state.errors:
        lines.append(Text(f"Errors: {state.errors}", style="red"))
    return Panel(Group(*lines), border_style="green")
