"""Event bus, event types, and the RunState aggregate."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Literal, Protocol

# ---------- events ----------

@dataclass(frozen=True)
class RunStarted:
    mode: str
    started_at: float


@dataclass(frozen=True)
class RunFinished:
    items_processed: int
    errors: int
    duration_s: float


@dataclass(frozen=True)
class ProjectStarted:
    name: str
    prs_total: int
    issues_total: int


@dataclass(frozen=True)
class ProjectFinished:
    name: str


@dataclass(frozen=True)
class ItemStarted:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    title: str
    author: str
    labels: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ItemStageChanged:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    stage: str


@dataclass(frozen=True)
class CommentGateStarted:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    candidates_count: int


@dataclass(frozen=True)
class CommentGateFinished:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    candidates_count: int
    action: str | None
    confidence: float | None
    reason: str
    analyzer: str | None
    error: str | None = None


@dataclass(frozen=True)
class AnalyzerStarted:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    analyzer: str


@dataclass(frozen=True)
class AnalyzerFinished:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    analyzer: str
    duration_ms: int
    error: str | None


@dataclass(frozen=True)
class ItemFinished:
    project: str
    item_type: Literal["pr", "issue"]
    number: int
    verdict: str | None
    action: str
    final_state: str | None = None
    labels: list[str] | None = None


@dataclass(frozen=True)
class LogLine:
    level: str
    message: str


@dataclass(frozen=True)
class BudgetUpdated:
    api_used: int
    api_max: int
    tokens_used: int
    tokens_max: int


@dataclass(frozen=True)
class WatchSleepStarted:
    next_run_at: float
    interval_s: int


@dataclass(frozen=True)
class WatchSleepTick:
    now: float


@dataclass(frozen=True)
class WatchSleepFinished:
    pass


Event = (
    RunStarted
    | RunFinished
    | ProjectStarted
    | ProjectFinished
    | ItemStarted
    | ItemStageChanged
    | CommentGateStarted
    | CommentGateFinished
    | AnalyzerStarted
    | AnalyzerFinished
    | ItemFinished
    | LogLine
    | BudgetUpdated
    | WatchSleepStarted
    | WatchSleepTick
    | WatchSleepFinished
)


# ---------- state aggregate ----------

@dataclass
class AnalyzerState:
    name: str
    status: str = "pending"  # pending | running | done | error
    duration_ms: int | None = None
    error: str | None = None


@dataclass
class CommentGateState:
    status: str = "idle"  # idle | running | done | error
    candidates_count: int = 0
    action: str | None = None
    confidence: float | None = None
    reason: str = ""
    analyzer: str | None = None
    error: str | None = None


@dataclass
class ItemUIState:
    item_type: Literal["pr", "issue"]
    number: int
    title: str
    author: str
    labels: list[str] = field(default_factory=list)
    stage: str = "queued"
    started_at: float = 0.0
    finished_at: float | None = None
    final_state: str | None = None
    verdict: str | None = None
    action: str | None = None
    stage_history: list[str] = field(default_factory=list)
    comment_gate: CommentGateState = field(default_factory=CommentGateState)
    analyzers: dict[str, AnalyzerState] = field(default_factory=dict)


@dataclass
class ProjectUIState:
    name: str
    status: str = "queued"  # queued | running | done
    prs_total: int = 0
    issues_total: int = 0
    items_done: int = 0
    started_at: float = 0.0
    finished_at: float | None = None
    items: dict[tuple[str, int], ItemUIState] = field(default_factory=dict)


@dataclass
class ActionRecord:
    ts: float
    project: str
    item_type: str
    number: int
    title: str
    author: str
    verdict: str | None
    action: str
    comment_action: str | None = None
    comment_confidence: float | None = None
    comment_reason: str = ""
    comment_analyzer: str | None = None


class RunState:
    """Thread-safe aggregate updated from Subscriber.apply()."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.mode: str = ""
        self.started_at: float = 0.0
        self.finished_at: float | None = None
        self.projects: dict[str, ProjectUIState] = {}
        self.actions: deque[ActionRecord] = deque(maxlen=50)
        self.log_tail: deque[tuple[float, str, str]] = deque(maxlen=40)
        self.budget = BudgetUpdated(0, 0, 0, 0)
        self.errors: int = 0
        self.items_processed: int = 0
        self.next_run_at: float | None = None
        self.watch_interval_s: int | None = None
        self.countdown_now: float = 0.0

    def apply(self, ev: Event) -> None:
        with self._lock:
            if isinstance(ev, RunStarted):
                self.mode = ev.mode
                self.started_at = ev.started_at
                self._log("INFO", f"▶ run started · mode={ev.mode}")
                self.finished_at = None
                self.next_run_at = None
                self.watch_interval_s = None
                self.countdown_now = ev.started_at
                self.projects.clear()
                self.actions.clear()
                self.errors = 0
                self.items_processed = 0
            elif isinstance(ev, RunFinished):
                self.finished_at = time.time()
                self.items_processed = ev.items_processed
                self.errors = ev.errors
                self._log(
                    "INFO",
                    f"■ run finished · items={ev.items_processed} "
                    f"errors={ev.errors} duration={ev.duration_s:.0f}s",
                )
            elif isinstance(ev, ProjectStarted):
                ps = self.projects.setdefault(ev.name, ProjectUIState(name=ev.name))
                ps.status = "running"
                ps.started_at = time.time()
                ps.prs_total = ev.prs_total
                ps.issues_total = ev.issues_total
                self._log(
                    "INFO",
                    f"── project {ev.name} · PRs={ev.prs_total} "
                    f"issues={ev.issues_total}",
                )
            elif isinstance(ev, ProjectFinished):
                ps = self.projects.get(ev.name)
                if ps:
                    ps.status = "done"
                    ps.finished_at = time.time()
                self._log("INFO", f"── project {ev.name} done")
            elif isinstance(ev, ItemStarted):
                ps = self.projects.setdefault(ev.project, ProjectUIState(name=ev.project))
                key = (ev.item_type, ev.number)
                ps.items[key] = ItemUIState(
                    item_type=ev.item_type, number=ev.number,
                    title=ev.title, author=ev.author,
                    labels=list(ev.labels),
                    stage="started", started_at=time.time(),
                    stage_history=["started"],
                )
                sym = "PR" if ev.item_type == "pr" else "I"
                self._log("INFO", f"  {sym}#{ev.number} ({ev.author}) {ev.title[:80]}")
            elif isinstance(ev, ItemStageChanged):
                # Stage transitions are visible in the Projects panel; don't
                # spam the log tail with per-stage lines.
                ps = self.projects.get(ev.project)
                if ps:
                    item = ps.items.get((ev.item_type, ev.number))
                    if item:
                        item.stage = ev.stage
                        _append_stage(item, ev.stage)
            elif isinstance(ev, CommentGateStarted):
                item = self._get_item(ev.project, ev.item_type, ev.number)
                if item:
                    item.stage = "comment-gate"
                    _append_stage(item, "comment-gate")
                    item.comment_gate = CommentGateState(
                        status="running",
                        candidates_count=ev.candidates_count,
                    )
            elif isinstance(ev, CommentGateFinished):
                item = self._get_item(ev.project, ev.item_type, ev.number)
                if item:
                    item.comment_gate = CommentGateState(
                        status="error" if ev.error else "done",
                        candidates_count=ev.candidates_count,
                        action=ev.action,
                        confidence=ev.confidence,
                        reason=ev.reason,
                        analyzer=ev.analyzer,
                        error=ev.error,
                    )
            elif isinstance(ev, AnalyzerStarted):
                ps = self.projects.get(ev.project)
                if ps:
                    item = ps.items.get((ev.item_type, ev.number))
                    if item:
                        item.analyzers[ev.analyzer] = AnalyzerState(
                            name=ev.analyzer, status="running"
                        )
                sym = "PR" if ev.item_type == "pr" else "I"
                self._log("INFO", f"  → {sym}#{ev.number} {ev.analyzer} starting…")
            elif isinstance(ev, AnalyzerFinished):
                ps = self.projects.get(ev.project)
                if ps:
                    item = ps.items.get((ev.item_type, ev.number))
                    if item:
                        st = item.analyzers.setdefault(
                            ev.analyzer, AnalyzerState(name=ev.analyzer)
                        )
                        st.status = "error" if ev.error else "done"
                        st.duration_ms = ev.duration_ms
                        st.error = ev.error
                sym = "PR" if ev.item_type == "pr" else "I"
                if ev.error:
                    self._log(
                        "ERROR",
                        f"  ✗ {sym}#{ev.number} {ev.analyzer} errored "
                        f"({ev.duration_ms}ms): {ev.error[:120]}",
                    )
                else:
                    self._log(
                        "INFO",
                        f"  ✓ {sym}#{ev.number} {ev.analyzer} finished "
                        f"({ev.duration_ms}ms)",
                    )
            elif isinstance(ev, ItemFinished):
                ps = self.projects.setdefault(ev.project, ProjectUIState(name=ev.project))
                item = ps.items.get((ev.item_type, ev.number))
                if item:
                    item.stage = "finished"
                    _append_stage(item, "finished")
                    item.finished_at = time.time()
                    item.final_state = ev.final_state
                    item.verdict = ev.verdict
                    item.action = ev.action
                    if ev.labels is not None:
                        item.labels = list(ev.labels)
                ps.items_done += 1
                self.items_processed += 1
                self.actions.appendleft(
                    ActionRecord(
                        ts=time.time(),
                        project=ev.project,
                        item_type=ev.item_type,
                        number=ev.number,
                        title=item.title if item else "",
                        author=item.author if item else "",
                        verdict=ev.verdict,
                        action=ev.action,
                        comment_action=item.comment_gate.action if item else None,
                        comment_confidence=item.comment_gate.confidence if item else None,
                        comment_reason=item.comment_gate.reason if item else "",
                        comment_analyzer=item.comment_gate.analyzer if item else None,
                    )
                )
                if ev.action == "error" or " failed:" in ev.action:
                    self.errors += 1
                sym = "PR" if ev.item_type == "pr" else "I"
                self._log(
                    "INFO",
                    f"  ● {sym}#{ev.number} verdict={ev.verdict or '—'} "
                    f"action={ev.action}",
                )
            elif isinstance(ev, LogLine):
                self._log(ev.level, ev.message)
            elif isinstance(ev, BudgetUpdated):
                self.budget = ev
            elif isinstance(ev, WatchSleepStarted):
                self.next_run_at = ev.next_run_at
                self.watch_interval_s = ev.interval_s
                self.countdown_now = time.time()
            elif isinstance(ev, WatchSleepTick):
                self.countdown_now = ev.now
            elif isinstance(ev, WatchSleepFinished):
                self.next_run_at = None
                self.watch_interval_s = None
                self.countdown_now = time.time()

    def _log(self, level: str, message: str) -> None:
        # Caller already holds _lock when this is invoked from apply().
        self.log_tail.append((time.time(), level, message))

    def _get_item(
        self, project: str, item_type: Literal["pr", "issue"], number: int
    ) -> ItemUIState | None:
        ps = self.projects.get(project)
        if not ps:
            return None
        return ps.items.get((item_type, number))


def _append_stage(item: ItemUIState, stage: str) -> None:
    if not item.stage_history or item.stage_history[-1] != stage:
        item.stage_history.append(stage)


# ---------- bus ----------

class Subscriber(Protocol):
    def apply(self, event: Event) -> None: ...


class EventBus:
    def __init__(self) -> None:
        self._subs: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, sub: Subscriber) -> None:
        with self._lock:
            self._subs.append(sub)

    async def emit(self, event: Event) -> None:
        # Handlers are sync; emit is async for future flexibility.
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                sub.apply(event)
            except Exception:
                pass
