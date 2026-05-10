"""Shared helpers for the "awaiting reporter / author" grace period."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

# How long to wait for the reporter / PR author to respond to a bot
# `needs-info` comment before silently escalating to needs-human. Tuned to
# weekend-friendly: nobody is going to chase a bot question every hour.
NEEDS_INFO_GRACE_HOURS = 48


def grace_period_elapsed(last_reviewed_at: str | None) -> bool:
    """Return True iff the bot last spoke ≥ NEEDS_INFO_GRACE_HOURS ago."""

    if not last_reviewed_at:
        return False
    try:
        last = datetime.fromisoformat(last_reviewed_at)
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return datetime.now(UTC) - last >= timedelta(hours=NEEDS_INFO_GRACE_HOURS)
