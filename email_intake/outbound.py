"""Outbound From identity for agent/human email replies."""

from __future__ import annotations

from email.utils import formataddr
from typing import Optional

from django.conf import settings

from email_intake.models import TeamEmailInbox
from email_intake.threading import make_reply_token


def default_from_email() -> str:
    return (
        getattr(settings, "DEFAULT_FROM_EMAIL", None)
        or getattr(settings, "EMAIL_HOST_USER", None)
        or "webmaster@localhost"
    )


def resolve_sender_for_team(team) -> tuple[str, str]:
    """
    Return (email_address, display_name) for outbound mail for this team.
    Falls back to application DEFAULT_FROM_EMAIL.
    """
    inbox: Optional[TeamEmailInbox] = None
    if team is not None:
        inbox = getattr(team, "email_inbox", None)
        if inbox is None:
            try:
                inbox = TeamEmailInbox.objects.filter(team=team).first()
            except Exception:
                inbox = None
    if inbox and (inbox.sender_address or "").strip():
        return inbox.sender_address.strip(), (inbox.sender_display_name or "").strip()
    return default_from_email(), ""


def format_from_header(team=None) -> str:
    address, name = resolve_sender_for_team(team)
    if name:
        return formataddr((name, address))
    return address


def reply_to_for_ticket(ticket) -> Optional[str]:
    """
    Plus-address Reply-To so customer replies thread back to the ticket.
    Returns None when the team has no email inbox configured.
    """
    team = getattr(ticket, "team", None)
    if team is None:
        return None
    try:
        inbox = TeamEmailInbox.objects.filter(team=team, enabled=True).first()
    except Exception:
        return None
    if not inbox:
        return None
    token = make_reply_token(ticket.ticket_id)
    return inbox.reply_address_for_ticket(ticket.ticket_id, token)
