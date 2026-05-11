"""Builders for individual Rich panels rendered from RunState."""

from __future__ import annotations

import time
from datetime import datetime

from rich.console import Group
from rich.panel import Panel
from rich.text import Text

from .events import ActionRecord, AnalyzerState, ItemUIState, ProjectUIState, RunState

_VERDICT_STYLE = {
    "trivial": "green",
    "low": "bright_green",
    "medium": "yellow",
    "high": "red",
    "needs-info": "cyan",
    "needs-human": "magenta",
}

_ACTION_STYLE = {
    "ignore": "dim",
    "substantive": "yellow",
    "answered_question": "green",
    "requested_review": "green",
    "reported_fix": "green",
    "maintainer_feedback": "dim",
    "question_to_bot": "cyan",
    "needs_human": "magenta",
}


def fmt_clock(ts: float | None = None, *, include_tz: bool = False) -> str:
    """Format timestamps in the container's configured local timezone."""

    dt = datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone()
    suffix = " %Z" if include_tz else ""
    return dt.strftime(f"%H:%M:%S{suffix}")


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


def _fmt_countdown(seconds: float) -> str:
    if seconds <= 0:
        return "now"
    whole = int(seconds + 0.999)
    m, s = divmod(whole, 60)
    if m < 60:
        return f"{m:02d}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{s:02d}s"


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


def _item_label(item_type: str, number: int) -> str:
    return ("PR" if item_type == "pr" else "I") + f"#{number}"


def render_header(state: RunState) -> Panel:
    elapsed = (state.finished_at or time.time()) - state.started_at if state.started_at else 0
    line = Text(no_wrap=True, overflow="ellipsis")
    line.append("GitHub Review Mate", style="bold")
    line.append(f"  •  mode={state.mode}", style="dim")
    line.append(f"  •  elapsed {_fmt_duration(elapsed)}", style="dim")
    line.append(f"  •  time {fmt_clock(include_tz=True)}", style="dim")
    if state.next_run_at is not None:
        remaining = state.next_run_at - (state.countdown_now or time.time())
        line.append(f"  •  next run in {_fmt_countdown(remaining)}", style="cyan")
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
    """Compact project summary for the narrow right column."""

    if not state.projects:
        return Panel(Text("(no projects yet)", style="dim"), title="Projects", border_style="blue")

    blocks: list[Text] = []
    for idx, p in enumerate(state.projects.values()):
        if idx:
            blocks.append(Text(""))
        blocks.extend(_render_project_block(p))

    return Panel(Group(*blocks), title="Projects", border_style="blue", padding=(0, 1))


def render_activity_panel(state: RunState) -> Panel:
    blocks: list[Text] = []
    active_prs = _active_items(state, item_type="pr")
    active_issues = _active_items(state, item_type="issue")

    blocks.extend(
        _render_active_group(
            "Active pull requests",
            active_prs,
            empty_text="no active pull requests",
        )
    )
    blocks.append(Text(""))
    blocks.extend(
        _render_active_group(
            "Active issues",
            active_issues,
            empty_text="no active issues",
        )
    )

    blocks.append(Text(""))
    blocks.extend(
        _render_action_group(
            "Recent PR decisions",
            [rec for rec in state.actions if rec.item_type == "pr"],
            empty_text="no recent PR decisions",
        )
    )
    blocks.append(Text(""))
    blocks.extend(
        _render_action_group(
            "Recent issue decisions",
            [rec for rec in state.actions if rec.item_type == "issue"],
            empty_text="no recent issue decisions",
        )
    )

    return Panel(Group(*blocks), title="Activity", border_style="magenta", padding=(0, 1))


def _render_project_block(p: ProjectUIState) -> list[Text]:
    items_total = p.prs_total + p.issues_total
    items_str = f"{p.items_done}/{items_total}" if items_total else str(p.items_done)
    elapsed = (p.finished_at or time.time()) - p.started_at if p.started_at else 0
    running_items = [
        i for i in p.items.values()
        if i.finished_at is None and i.stage not in ("queued",)
    ]

    title = Text(no_wrap=True, overflow="ellipsis")
    title.append(_project_status_icon(p))
    title.append(" ")
    title.append(p.name, style="bold cyan" if p.status == "running" else "bold")
    title.append(f"  {p.status}", style="dim")

    counts = Text(no_wrap=True, overflow="ellipsis")
    counts.append("  ")
    counts.append(f"{items_str} items", style="white")
    counts.append(f" · PRs {p.prs_total} · issues {p.issues_total}", style="dim")
    counts.append(f" · {_fmt_duration(elapsed)}", style="dim")

    active = Text(no_wrap=True, overflow="ellipsis")
    active.append("  active ", style="dim")
    if running_items:
        pieces = []
        for item in running_items[:3]:
            pieces.append(f"{_item_label(item.item_type, item.number)} {item.stage}")
        if len(running_items) > 3:
            pieces.append(f"+{len(running_items) - 3}")
        active.append(", ".join(pieces), style="white")
    else:
        active.append("—", style="dim")

    return [title, counts, active]


def _active_items(
    state: RunState, *, item_type: str | None = None
) -> list[tuple[str, ItemUIState]]:
    active: list[tuple[str, ItemUIState]] = []
    for project in state.projects.values():
        for item in project.items.values():
            if item_type is not None and item.item_type != item_type:
                continue
            if item.finished_at is None and item.stage not in ("queued",):
                active.append((project.name, item))
    return sorted(active, key=lambda pair: pair[1].started_at)


def _render_active_group(
    title: str,
    items: list[tuple[str, ItemUIState]],
    *,
    empty_text: str,
    limit: int = 5,
) -> list[Text]:
    blocks = [Text(title, style="bold cyan")]
    if not items:
        blocks.append(Text(f"  {empty_text}", style="dim"))
        return blocks
    for project, item in items[:limit]:
        blocks.extend(_render_active_item(project, item))
    if len(items) > limit:
        blocks.append(Text(f"  ... +{len(items) - limit} more", style="dim"))
    return blocks


def _render_active_item(project: str, item: ItemUIState) -> list[Text]:
    label = _item_label(item.item_type, item.number)
    lines: list[Text] = []

    head = Text(no_wrap=True, overflow="ellipsis")
    head.append(f"  {label} ", style="bold")
    head.append(f"{project}", style="cyan")
    head.append(f" · {item.author}", style="dim")
    head.append(f" · {item.stage}", style="yellow" if item.stage != "finished" else "dim")
    lines.append(head)

    title = Text(no_wrap=True, overflow="ellipsis")
    title.append("    ")
    title.append(item.title or "(untitled)", style="white")
    lines.append(title)

    gate = _comment_gate_line(item)
    if gate is not None:
        lines.append(gate)

    if item.analyzers:
        agents = Text(no_wrap=True, overflow="ellipsis")
        agents.append("    agents ", style="dim")
        for analyzer in item.analyzers.values():
            agents.append(_analyzer_pill(analyzer))
            agents.append(" ")
        lines.append(agents)

    return lines


def _render_action_group(
    title: str,
    records: list[ActionRecord],
    *,
    empty_text: str,
    limit: int = 5,
) -> list[Text]:
    blocks = [Text(title, style="bold magenta")]
    if not records:
        blocks.append(Text(f"  {empty_text}", style="dim"))
        return blocks
    for rec in records[:limit]:
        blocks.extend(_render_action_record(rec))
    if len(records) > limit:
        blocks.append(Text(f"  ... +{len(records) - limit} more", style="dim"))
    return blocks


def _comment_gate_line(item: ItemUIState) -> Text | None:
    gate = item.comment_gate
    if gate.status == "idle":
        return None

    line = Text(no_wrap=True, overflow="ellipsis")
    line.append("    comments ", style="dim")
    if gate.status == "running":
        line.append(f"checking {gate.candidates_count} new human activity", style="cyan")
        return line
    if gate.status == "error":
        line.append("classifier error", style="red")
        if gate.analyzer:
            line.append(f" via {gate.analyzer}", style="dim")
        if gate.error:
            line.append(f" · {gate.error}", style="red")
        return line

    action = gate.action or "—"
    style = _ACTION_STYLE.get(action, "white")
    line.append(action, style=style)
    if gate.confidence is not None:
        line.append(f" {gate.confidence:.2f}", style="dim")
    if gate.analyzer:
        line.append(f" via {gate.analyzer}", style="dim")
    if gate.reason:
        line.append(f" · {gate.reason}", style=style if action == "ignore" else "white")
    return line


def _render_action_record(rec: ActionRecord) -> list[Text]:
    label = _item_label(rec.item_type, rec.number)
    verdict_style = _VERDICT_STYLE.get(rec.verdict or "", "white")
    action_style = "red" if rec.action == "error" else "white"

    head = Text(no_wrap=True, overflow="ellipsis")
    head.append(f"  {fmt_clock(rec.ts)} ", style="dim")
    head.append(f"{label} ", style="bold")
    head.append(rec.verdict or "—", style=verdict_style)
    head.append(f" · {rec.project}", style="cyan")

    detail = Text(no_wrap=True, overflow="ellipsis")
    detail.append("    ")
    detail.append(rec.title or rec.action, style="white")

    lines = [head, detail]

    if rec.comment_action:
        comment = Text(no_wrap=True, overflow="ellipsis")
        comment.append("    comments ", style="dim")
        comment_style = _ACTION_STYLE.get(rec.comment_action, "white")
        comment.append(rec.comment_action, style=comment_style)
        if rec.comment_confidence is not None:
            comment.append(f" {rec.comment_confidence:.2f}", style="dim")
        if rec.comment_analyzer:
            comment.append(f" via {rec.comment_analyzer}", style="dim")
        if rec.comment_reason:
            comment.append(f" · {rec.comment_reason}", style=comment_style)
        lines.append(comment)

    action = Text(no_wrap=True, overflow="ellipsis")
    action.append("    action ", style="dim")
    action.append(rec.action, style=action_style)
    lines.append(action)

    return lines


def render_log_tail(state: RunState) -> Panel:
    lines: list[Text] = []
    for ts, level, msg in list(state.log_tail):
        style = {"WARNING": "yellow", "ERROR": "red", "DEBUG": "dim"}.get(level, "white")
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{fmt_clock(ts)} ", style="dim")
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
