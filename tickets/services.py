"""
Shared ticket operations used by the REST API and channel integrations (e.g. Slack).
"""

import logging

from base.models import InAppNotification, User
from tickets.models import Ticket, TicketInteraction

logger = logging.getLogger(__name__)

VALID_URGENCY = frozenset({"low", "medium", "high"})


def compose_issue_type(subject: str, urgency: str | None = None) -> str:
    """
    Single format for `Ticket.issue_type` when urgency is set: "Subject (urgency)".
    Truncates to the model's max_length. Omit or pass invalid urgency to store subject only.
    """
    max_len = Ticket._meta.get_field("issue_type").max_length
    base = (subject or "").strip()
    if not base:
        return ""
    u = (urgency or "").strip().lower()
    if u in VALID_URGENCY:
        out = f"{base} ({u})"
    else:
        out = base
    return out[:max_len] if len(out) > max_len else out


def create_ticket_with_reporter(
    user: User,
    team=None,
    *,
    issue_type: str,
    description: str | None = "",
    category: str = "other",
    source: str = "other",
    screenshot: str | None = None,
    reported_platform: str | None = None,
    status: str = "new",
    tags=None,
    assigned_to=None,
) -> Ticket:
    """
    Create a ticket plus the initial interaction and in-app notification.
    Agent processing is queued by tickets.signals.ticket_created (post_save).
    """
    tags = tags if tags is not None else []
    valid_sources = {c[0] for c in Ticket.SOURCE_CHOICES}
    if source not in valid_sources:
        source = "other"
    ticket = Ticket.objects.create(
        user=user,
        team=team,
        issue_type=issue_type,
        status=status,
        description=description or "",
        screenshot=screenshot or None,
        reported_platform=reported_platform or None,
        category=category,
        source=source,
        tags=tags,
        assigned_to=assigned_to,
    )
    TicketInteraction.objects.create(
        ticket=ticket,
        user=user,
        interaction_type="user_message",
        content=f"Ticket created: {ticket.description}",
    )
    try:
        InAppNotification.objects.create(
            user=user,
            type=InAppNotification.Type.INFO,
            title="Ticket created",
            message=f"Ticket #{ticket.ticket_id} has been created. We'll get back to you soon.",
            link=f"/tickets?highlight={ticket.ticket_id}",
        )
    except Exception as exc:
        logger.warning("Failed to create ticket-created notification: %s", exc)

    try:
        from automation.hooks import on_ticket_created

        on_ticket_created(ticket)
    except Exception as exc:
        logger.warning("Failed to run automation for ticket %s: %s", ticket.ticket_id, exc)

    if not assigned_to:
        try:
            from tickets.predictive_routing import maybe_apply_predictive_routing

            maybe_apply_predictive_routing(ticket)
        except Exception as exc:
            logger.warning("Predictive routing failed for ticket %s: %s", ticket.ticket_id, exc)

    try:
        from tickets.similarity import find_and_flag_duplicate

        find_and_flag_duplicate(ticket)
    except Exception as exc:
        logger.warning("Duplicate-ticket check failed for ticket %s: %s", ticket.ticket_id, exc)

    try:
        from tickets.incident_clustering import find_or_join_incident

        find_or_join_incident(ticket)
    except Exception as exc:
        logger.warning("Incident clustering failed for ticket %s: %s", ticket.ticket_id, exc)

    return ticket
