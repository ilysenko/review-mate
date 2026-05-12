"""Small control channel for interactive TUI commands."""

from __future__ import annotations

import asyncio


class RunControl:
    """Lets the TUI request the next watch tick ahead of schedule."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._pending = False

    @property
    def pending(self) -> bool:
        return self._pending

    @property
    def event(self) -> asyncio.Event:
        return self._event

    def request_run_now(self) -> None:
        self._pending = True
        self._event.set()

    def consume_run_now(self) -> bool:
        if not self._pending:
            self._event.clear()
            return False
        self._pending = False
        self._event.clear()
        return True
