"""Stdlib logging routed through Rich, plus a hook to push log lines into the UI bus."""

from __future__ import annotations

import logging

from rich.console import Console
from rich.logging import RichHandler

from .ui.events import EventBus, LogLine


class BusHandler(logging.Handler):
    """Forward every log record into the EventBus so the Rich UI can render the tail."""

    def __init__(self, bus: EventBus, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self.bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        # Bus.emit is async, but logging is sync. Drop into queue via thread-safe path:
        # we just call apply on subscribers directly, mirroring EventBus.emit minus async.
        for sub in self.bus._subs:
            try:
                sub.apply(LogLine(level=record.levelname, message=msg))
            except Exception:
                pass


def setup_logging(level: str, bus: EventBus | None, *, rich_console: Console | None = None) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    rich_handler = RichHandler(
        console=rich_console or Console(force_terminal=True, no_color=False),
        show_time=True,
        show_path=False,
        markup=True,
        rich_tracebacks=True,
    )
    rich_handler.setLevel(level)
    rich_handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(rich_handler)

    if bus is not None:
        bus_handler = BusHandler(bus, level=getattr(logging, level, logging.INFO))
        bus_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        root.addHandler(bus_handler)

    # Quiet noisy libraries.
    for name in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)
