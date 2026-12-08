"""Append-only ResolutionEvent writers for proof metrics."""

from __future__ import annotations

import logging
from typing import Any, Optional

from django.db import transaction

logger = logging.getLogger(__name__)

VALID_EVENT_TYPES = frozenset({
    "ai_closed",
    "human_closed",
    "user_confirmed",
    "auto_confirmed_by_silence",
    "reopened",
    "escalated",
})
VALID_ACTOR_TYPES = frozenset({"ai", "human", "user", "system"})


def record_resolution_event(
    *,
    ticket,
    event_type: str,
    actor_type: str,
    confidence: Optional[float] = None,
    action_type: str = "",
    metadata: Optional[dict[str, Any]] = None,
):
    """
    Insert one ResolutionEvent. Must be called inside the same transaction as
    the ticket status transition. Never updates existing rows.
    """
    from tickets.models import ResolutionEvent

    if event_type not in VALID_EVENT_TYPES:
        raise ValueError(f"Unknown resolution event_type: {event_type}")
    if actor_type not in VALID_ACTOR_TYPES:
        raise ValueError(f"Unknown resolution actor_type: {actor_type}")

    return ResolutionEvent.objects.create(
        ticket=ticket,
        team=getattr(ticket, "team", None),
        event_type=event_type,
        actor_type=actor_type,
        confidence=confidence,
        action_type=(action_type or "")[:64],
        metadata=metadata or {},
    )


def record_resolution_event_safe(**kwargs):
    """Best-effort wrapper that logs and does not raise (for non-critical paths)."""
    try:
        return record_resolution_event(**kwargs)
    except Exception:
        logger.exception(
            "Failed to record resolution event ticket=%s type=%s",
            getattr(kwargs.get("ticket"), "ticket_id", None),
            kwargs.get("event_type"),
        )
        return None
