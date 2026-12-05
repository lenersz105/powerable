"""In-process wakeup bus for authenticated dashboard SSE streams.

The dashboard stream is event-driven: a command completion, dispatch result,
or other dashboard-relevant write advances a process-wide generation counter
and wakes every open ``/api/dashboard/events`` generator immediately. Each
stream still uses a bounded fallback poll so a multi-process deployment (or a
missed notification) converges without waiting for a page reload.

This module deliberately has no Flask or database imports so services and
routes can signal it after their own transaction commits.
"""

from __future__ import annotations

import threading

_CONDITION = threading.Condition()
_GENERATION = 0


def notify():
    """Advance the dashboard generation and wake all waiting streams."""

    global _GENERATION
    with _CONDITION:
        _GENERATION += 1
        _CONDITION.notify_all()


def current_generation():
    """Return the latest dashboard generation without blocking."""

    with _CONDITION:
        return _GENERATION


def wait_for_change(last_seen, timeout):
    """Wait for a newer generation, or return after ``timeout`` seconds.

    Returns the generation observed after the wait. Callers compare it with the
    value captured before they built their snapshot so an event that fired
    during snapshot construction cannot be lost.
    """

    with _CONDITION:
        if _GENERATION == last_seen:
            _CONDITION.wait(timeout=max(0.0, float(timeout)))
        return _GENERATION


__all__ = ["current_generation", "notify", "wait_for_change"]
