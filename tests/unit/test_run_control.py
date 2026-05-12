from __future__ import annotations

import asyncio
import time

from github_reviewer.orchestrator import _sleep_until_next_tick
from github_reviewer.ui.control import RunControl
from github_reviewer.ui.events import EventBus, LogLine, WatchSleepFinished


class Collector:
    def __init__(self) -> None:
        self.events = []

    def apply(self, event: object) -> None:
        self.events.append(event)


async def test_run_control_wakes_watch_sleep_early() -> None:
    bus = EventBus()
    collector = Collector()
    bus.subscribe(collector)
    control = RunControl()

    task = asyncio.create_task(
        _sleep_until_next_tick(bus, 30, run_control=control)
    )
    await asyncio.sleep(0.01)
    started = time.monotonic()
    control.request_run_now()
    await task

    assert time.monotonic() - started < 1
    assert any(
        isinstance(event, LogLine) and event.message == "run requested now"
        for event in collector.events
    )
    assert any(isinstance(event, WatchSleepFinished) for event in collector.events)
    assert control.pending is False


async def test_run_control_consumes_pending_request_immediately() -> None:
    bus = EventBus()
    collector = Collector()
    bus.subscribe(collector)
    control = RunControl()
    control.request_run_now()

    await _sleep_until_next_tick(bus, 30, run_control=control)

    assert any(
        isinstance(event, LogLine) and event.message == "run requested now"
        for event in collector.events
    )
    assert control.pending is False
