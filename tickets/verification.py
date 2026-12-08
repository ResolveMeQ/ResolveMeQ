"""AI resolution verification: pending_verification → confirm / reject / silence."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, Optional, Tuple

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from tickets.models import ResolutionEvent, Ticket, TicketInteraction, TicketResolution
from tickets.outcome_helpers import apply_escalated_timestamp
from tickets.readonly_verify import run_readonly_verification
from tickets.resolution_ledger import record_resolution_event

logger = logging.getLogger(__name__)

PENDING_VERIFICATION = "pending_verification"
DEFAULT_VERIFICATION_HOURS = 48


def default_verification_window_hours() -> int:
    return int(getattr(settings, "VERIFICATION_WINDOW_HOURS", DEFAULT_VERIFICATION_HOURS) or DEFAULT_VERIFICATION_HOURS)


def verification_window_hours_for_team(team) -> int:
    if team is None:
        return default_verification_window_hours()
    hours = getattr(team, "verification_window_hours", None)
    if hours is None:
        return default_verification_window_hours()
    try:
        hours = int(hours)
    except (TypeError, ValueError):
        return default_verification_window_hours()
    return max(1, min(hours, 24 * 14))  # clamp 1h–14d


def _resolution_tracking(ticket: Ticket) -> TicketResolution:
    resolution, _ = TicketResolution.objects.get_or_create(
        ticket=ticket,
        defaults={"autonomous_action": "AUTO_RESOLVE"},
    )
    return resolution


def already_terminal_confirmation(ticket: Ticket) -> bool:
    """True if a confirmation/silence event already exists after the latest ai_closed."""
    events = list(
        ResolutionEvent.objects.filter(ticket=ticket)
        .order_by("created_at")
        .values_list("event_type", flat=True)
    )
    if "ai_closed" not in events:
        return False
    idx = len(events) - 1 - events[::-1].index("ai_closed")
    later = events[idx + 1 :]
    return any(e in ("user_confirmed", "auto_confirmed_by_silence") for e in later) and "reopened" not in later


def enter_pending_verification(
    ticket: Ticket,
    *,
    params: Optional[Dict[str, Any]] = None,
    confidence: Optional[float] = None,
    reasoning: str = "",
    action_params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Move ticket to pending_verification, record ai_closed, schedule silence deadline.
    Caller supplies ActionHistory / interaction as needed (handle_auto_resolve).
    """
    params = params or {}
    readonly = run_readonly_verification(ticket)
    hours = verification_window_hours_for_team(ticket.team)
    due_at = timezone.now() + timedelta(hours=hours)

    ticket.status = PENDING_VERIFICATION
    ticket.verification_due_at = due_at
    ticket.save(update_fields=["status", "verification_due_at", "updated_at"])

    resolution = _resolution_tracking(ticket)
    resolution.autonomous_action = "AUTO_RESOLVE"
    resolution.followup_sent_at = timezone.now()
    resolution.save(update_fields=["autonomous_action", "followup_sent_at", "updated_at"])

    record_resolution_event(
        ticket=ticket,
        event_type="ai_closed",
        actor_type="ai",
        confidence=confidence if isinstance(confidence, (int, float)) else None,
        action_type="AUTO_RESOLVE",
        metadata={
            "handler": "enter_pending_verification",
            "verification_due_at": due_at.isoformat(),
            "verification_window_hours": hours,
            "readonly_verification": readonly,
            "params": {k: params.get(k) for k in ("assigned_team",) if k in params},
        },
    )
    return {
        "verification_due_at": due_at,
        "verification_window_hours": hours,
        "readonly_verification": readonly,
    }


def confirm_resolution(
    ticket: Ticket,
    *,
    actor_type: str = "user",
    channel: str = "web",
    feedback_text: str = "",
    satisfaction_score: Optional[int] = None,
) -> Tuple[bool, str]:
    """
    Explicit user confirmation. Sets resolved + user_confirmed.
    Idempotent if already confirmed without reopen.
    """
    if already_terminal_confirmation(ticket) and (ticket.status or "").lower() == "resolved":
        return True, "already_confirmed"

    status_l = (ticket.status or "").lower()
    if status_l not in (PENDING_VERIFICATION, "resolved"):
        return False, f"ticket_not_awaiting_verification:{status_l}"

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if already_terminal_confirmation(ticket) and (ticket.status or "").lower() == "resolved":
            return True, "already_confirmed"

        ticket.status = "resolved"
        ticket.verification_due_at = None
        ticket.save(update_fields=["status", "verification_due_at", "updated_at"])

        resolution = _resolution_tracking(ticket)
        resolution.resolution_confirmed = True
        resolution.user_feedback_text = feedback_text or resolution.user_feedback_text
        if satisfaction_score is not None:
            resolution.satisfaction_score = satisfaction_score
        resolution.response_received_at = timezone.now()
        resolution.save()

        record_resolution_event(
            ticket=ticket,
            event_type="user_confirmed",
            actor_type=actor_type if actor_type in ("user", "human", "system") else "user",
            action_type="VERIFICATION_CONFIRM",
            metadata={"channel": channel},
        )

        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="feedback",
            content=f"User confirmed resolution via {channel}.",
        )

    try:
        ticket.sync_to_knowledge_base()
    except Exception as exc:
        logger.warning("KB sync after confirm failed ticket=%s: %s", ticket.ticket_id, exc)

    return True, "confirmed"


def reject_resolution(
    ticket: Ticket,
    *,
    actor_type: str = "user",
    channel: str = "web",
    reason: str = "",
    escalate: bool = True,
) -> Tuple[bool, str]:
    """
    User says fix failed: reopen ledger event, then escalate to human.
    """
    status_l = (ticket.status or "").lower()
    if status_l not in (PENDING_VERIFICATION, "resolved", "open"):
        # Still allow reject from pending/resolved primarily
        if status_l == "escalated":
            return True, "already_escalated"

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        resolution = _resolution_tracking(ticket)
        resolution.resolution_confirmed = False
        resolution.reopened = True
        resolution.reopened_at = timezone.now()
        resolution.reopened_reason = reason or "User reported issue not resolved"
        resolution.response_received_at = timezone.now()
        resolution.user_feedback_text = reason or resolution.user_feedback_text
        resolution.save()

        ticket.status = "open"
        ticket.verification_due_at = None
        ticket.save(update_fields=["status", "verification_due_at", "updated_at"])

        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="user_message",
            content=f"User reported issue persists via {channel}. {reason}".strip(),
        )

        # Ledger reopen is recorded by handle_escalate when escalate=True with ledger params;
        # record here if not escalating so proof metrics still see the reopen.
        if not escalate:
            record_resolution_event(
                ticket=ticket,
                event_type="reopened",
                actor_type=actor_type if actor_type in ("user", "human", "system") else "user",
                action_type="VERIFICATION_REJECT",
                metadata={"channel": channel},
            )

    if escalate:
        from tickets.tasks import handle_escalate

        handle_escalate(
            ticket,
            {
                "escalation_reason": reason
                or "User reported issue persists after AI resolution.",
                "reason": "Verification failed",
                "priority": "high",
                "ledger_event_type": "reopened",
                "ledger_actor_type": actor_type if actor_type in ("user", "human", "system") else "user",
            },
        )
    return True, "rejected"


def auto_confirm_by_silence(ticket: Ticket) -> Tuple[bool, str]:
    """
    Close pending_verification tickets past verification_due_at.
    Idempotent against duplicate beat/countdown runs.
    """
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        status_l = (ticket.status or "").lower()
        if status_l != PENDING_VERIFICATION:
            return False, f"not_pending:{status_l}"
        if already_terminal_confirmation(ticket):
            ticket.status = "resolved"
            ticket.verification_due_at = None
            ticket.save(update_fields=["status", "verification_due_at", "updated_at"])
            return True, "already_confirmed"

        due = ticket.verification_due_at
        if due and due > timezone.now():
            return False, "not_due_yet"

        ticket.status = "resolved"
        ticket.verification_due_at = None
        ticket.save(update_fields=["status", "verification_due_at", "updated_at"])

        resolution = _resolution_tracking(ticket)
        # Silence ≠ explicit confirmation: leave resolution_confirmed null
        resolution.response_received_at = timezone.now()
        resolution.save(update_fields=["response_received_at", "updated_at"])

        record_resolution_event(
            ticket=ticket,
            event_type="auto_confirmed_by_silence",
            actor_type="system",
            action_type="VERIFICATION_SILENCE",
            metadata={"silence": True, "explicit_confirmation": False},
        )

        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="agent_response",
            content="Auto-confirmed by silence after verification window (not an explicit user confirmation).",
        )

    try:
        ticket.sync_to_knowledge_base()
    except Exception as exc:
        logger.warning("KB sync after silence confirm failed ticket=%s: %s", ticket.ticket_id, exc)

    return True, "silence_confirmed"


def process_due_verifications(*, limit: int = 200) -> int:
    """Beat sweep: auto-confirm overdue pending_verification tickets."""
    now = timezone.now()
    qs = (
        Ticket.objects.filter(status=PENDING_VERIFICATION, verification_due_at__lte=now)
        .order_by("verification_due_at")[:limit]
    )
    closed = 0
    for ticket in qs:
        ok, reason = auto_confirm_by_silence(ticket)
        if ok:
            closed += 1
            logger.info("Silence-confirmed ticket %s (%s)", ticket.ticket_id, reason)
        else:
            logger.debug("Skip silence ticket %s: %s", ticket.ticket_id, reason)
    return closed
