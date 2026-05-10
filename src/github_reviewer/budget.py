"""Per-tick + per-day budget guard with circuit breaker."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class BudgetSnapshot:
    api_calls_used: int
    api_calls_max: int
    tokens_used: int
    tokens_max: int
    daily_tokens_used: int
    daily_tokens_max: int
    breaker_tripped: bool

    @property
    def tokens_pct(self) -> float:
        return (self.tokens_used / self.tokens_max) if self.tokens_max else 0.0

    @property
    def api_calls_pct(self) -> float:
        return (self.api_calls_used / self.api_calls_max) if self.api_calls_max else 0.0


class Budget:
    """Thread-safe in-memory budget tracker for a single run.

    Daily-token usage is sourced from the SQLite ledger via Repository at run
    start; we keep this object pure-in-memory.
    """

    def __init__(
        self,
        per_tick_api_calls: int,
        per_tick_tokens: int,
        daily_tokens_used_at_start: int,
        daily_tokens_max: int,
    ) -> None:
        self._lock = threading.Lock()
        self._api_used = 0
        self._tokens_used = 0
        self._daily_used = daily_tokens_used_at_start
        self.api_max = per_tick_api_calls
        self.tokens_max = per_tick_tokens
        self.daily_max = daily_tokens_max
        self._tripped = False
        self._tripped_reason: str | None = None

    def add_api_call(self, n: int = 1) -> None:
        with self._lock:
            self._api_used += n
            self._maybe_trip()

    def add_tokens(self, n: int) -> None:
        with self._lock:
            self._tokens_used += n
            self._daily_used += n
            self._maybe_trip()

    def _maybe_trip(self) -> None:
        if self._tripped:
            return
        if self.api_max and self._api_used >= self.api_max:
            self._tripped = True
            self._tripped_reason = (
                f"api-calls budget exhausted: {self._api_used}/{self.api_max}"
            )
        elif self.tokens_max and self._tokens_used >= self.tokens_max:
            self._tripped = True
            self._tripped_reason = (
                f"per-tick token budget exhausted: {self._tokens_used}/{self.tokens_max}"
            )
        elif self.daily_max and self._daily_used >= self.daily_max:
            self._tripped = True
            self._tripped_reason = (
                f"daily token budget exhausted: {self._daily_used}/{self.daily_max}"
            )
        if self._tripped:
            logger.warning("Budget circuit breaker tripped: %s", self._tripped_reason)

    @property
    def is_tripped(self) -> bool:
        with self._lock:
            return self._tripped

    @property
    def trip_reason(self) -> str | None:
        with self._lock:
            return self._tripped_reason

    def snapshot(self) -> BudgetSnapshot:
        with self._lock:
            return BudgetSnapshot(
                api_calls_used=self._api_used,
                api_calls_max=self.api_max,
                tokens_used=self._tokens_used,
                tokens_max=self.tokens_max,
                daily_tokens_used=self._daily_used,
                daily_tokens_max=self.daily_max,
                breaker_tripped=self._tripped,
            )
