"""
Authorize Slack/Teams interactive actions that mutate or judge tickets.

Channel provider auth (Slack HMAC / Teams Bot JWT) only proves the request came
from the platform. This module decides whether the linked ResolveMeQ user may
act on a specific ticket. Never creates users or guesses installations.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, Optional

from django.core.cache import cache

logger = logging.getLogger(__name__)

# Actions a workspace collaborator may take (same bar as web portal access).
ACCESS_ACTIONS = frozenset({
    "resolve",
    "escalate",
    "ask_again",
})

# Actions that are the reporter's own verdict / feedback (billing & autonomy later).
REPORTER_ONLY_ACTIONS = frozenset({
    "confirm_resolution",
    "reopen",
    "feedback",
    "clarify",
})

ALL_CHANNEL_TICKET_ACTIONS = ACCESS_ACTIONS | REPORTER_ONLY_ACTIONS

ChannelName = Literal["slack", "teams"]

# Rate-limit denied-action audit rows so floods cannot fill ComplianceAuditEvent.
_AUDIT_RATE_KEY = "channel_authz_denied:{channel}:{actor}:{ticket}:{action}"
_AUDIT_RATE_SECONDS = 60


@dataclass(frozen=True)
class ChannelAuthzResult:
    allowed: bool
    reason: str
    actor: Any = None
    ticket: Any = None
    team: Any = None


def normalize_channel_action(action: str) -> str:
    """Map Slack/Teams action_id variants onto the canonical policy set."""
    a = (action or "").strip().lower()
    aliases = {
        "resolve_ticket": "resolve",
        "mark_resolved": "resolve",
        "escalate_ticket": "escalate",
        "ask_again": "ask_again",
        "confirm_resolution": "confirm_resolution",
        "reopen_ticket": "reopen",
        "reopen": "reopen",
        "feedback_positive": "feedback",
        "feedback_negative": "feedback",
        "feedback_submit": "feedback",
        "feedback_text": "feedback",
        "feedback_quick": "feedback",
        "clarify_ticket": "clarify",
        "clarify_submit": "clarify",
    }
    return aliases.get(a, a)


def find_linked_slack_user(slack_user_id: str):
    """Return an existing linked user only — never create a shadow account."""
    from base.models import Profile, User

    sid = (slack_user_id or "").strip()
    if not sid:
        return None
    profile = (
        Profile.objects.select_related("user")
        .filter(slack_user_id__iexact=sid)
        .first()
    )
    if profile and profile.user_id:
        return profile.user
    # Legacy shadow users created at ticket intake used username=slack member id.
    return User.objects.filter(username__iexact=sid).first()


def find_linked_teams_user(aad_object_id: str):
    """Return an existing user linked by AAD object id — never create."""
    from base.models import Profile

    aad = (aad_object_id or "").strip()
    if not aad:
        return None
    profile = (
        Profile.objects.select_related("user")
        .filter(teams_aad_object_id=aad)
        .first()
    )
    if profile and profile.user_id:
        return profile.user
    return None


def authorize_channel_ticket_action(
    *,
    channel: ChannelName,
    action: str,
    ticket_id,
    actor,
    installation_team,
) -> ChannelAuthzResult:
    """
    Authorize a channel ticket action.

    Rules:
    - Actor must be a linked ResolveMeQ user (caller must not create one).
    - Installation must map to a ResolveMeQ team (no guessed / latest-install fallback).
    - Ticket must exist, have a non-null team, and that team must match the installation.
    - resolve/escalate/ask_again: tickets.scoping.user_can_access_ticket
    - confirm/reopen/feedback/clarify: reporter only
    """
    from tickets.models import Ticket
    from tickets.scoping import user_can_access_ticket

    canonical = normalize_channel_action(action)
    if canonical not in ALL_CHANNEL_TICKET_ACTIONS:
        return ChannelAuthzResult(
            allowed=False, reason="unknown_action", actor=actor, team=installation_team
        )

    if actor is None:
        return ChannelAuthzResult(
            allowed=False, reason="unlinked_user", team=installation_team
        )

    if installation_team is None:
        return ChannelAuthzResult(
            allowed=False, reason="installation_team_missing", actor=actor
        )

    try:
        ticket = Ticket.objects.select_related("user", "assigned_to", "team").get(
            ticket_id=ticket_id
        )
    except (Ticket.DoesNotExist, ValueError, TypeError):
        return ChannelAuthzResult(
            allowed=False,
            reason="ticket_not_found",
            actor=actor,
            team=installation_team,
        )

    if ticket.team_id is None:
        return ChannelAuthzResult(
            allowed=False,
            reason="ticket_team_null",
            actor=actor,
            ticket=ticket,
            team=installation_team,
        )

    if str(ticket.team_id) != str(installation_team.id):
        return ChannelAuthzResult(
            allowed=False,
            reason="team_mismatch",
            actor=actor,
            ticket=ticket,
            team=installation_team,
        )

    if canonical in REPORTER_ONLY_ACTIONS:
        if ticket.user_id != actor.id:
            return ChannelAuthzResult(
                allowed=False,
                reason="reporter_only",
                actor=actor,
                ticket=ticket,
                team=installation_team,
            )
        return ChannelAuthzResult(
            allowed=True, reason="ok", actor=actor, ticket=ticket, team=installation_team
        )

    if not user_can_access_ticket(actor, ticket):
        return ChannelAuthzResult(
            allowed=False,
            reason="access_denied",
            actor=actor,
            ticket=ticket,
            team=installation_team,
        )
    return ChannelAuthzResult(
        allowed=True, reason="ok", actor=actor, ticket=ticket, team=installation_team
    )


def record_channel_authz_denial(
    *,
    channel: ChannelName,
    action: str,
    ticket_id,
    reason: str,
    actor=None,
    team=None,
) -> None:
    """Structured log + rate-limited ComplianceAuditEvent. Never logs bodies/tokens/codes."""
    canonical = normalize_channel_action(action)
    actor_id = getattr(actor, "pk", None)
    logger.warning(
        "channel_authz_denied channel=%s action=%s ticket_id=%s actor_id=%s reason=%s team_id=%s",
        channel,
        canonical,
        ticket_id,
        actor_id,
        reason,
        getattr(team, "pk", None),
    )

    cache_key = _AUDIT_RATE_KEY.format(
        channel=channel,
        actor=actor_id or "anon",
        ticket=ticket_id or "none",
        action=canonical,
    )
    if cache.get(cache_key):
        return
    cache.set(cache_key, 1, timeout=_AUDIT_RATE_SECONDS)

    try:
        from monitoring.audit import record_audit_event

        record_audit_event(
            event_type="security.channel_action_denied",
            summary=(
                f"Denied {channel} action '{canonical}' on ticket {ticket_id}: {reason}"
            )[:4000],
            team=team,
            actor=actor,
            resource_type="ticket",
            resource_id=str(ticket_id or ""),
            metadata={
                "channel": channel,
                "action": canonical,
                "ticket_id": str(ticket_id) if ticket_id is not None else None,
                "reason": reason,
                "actor_id": str(actor_id) if actor_id is not None else None,
            },
        )
    except Exception:
        logger.exception("Failed to persist channel authz denial audit event")


def authorize_or_deny(
    *,
    channel: ChannelName,
    action: str,
    ticket_id,
    actor,
    installation_team,
) -> ChannelAuthzResult:
    """Authorize and record denials. Convenience for call sites."""
    result = authorize_channel_ticket_action(
        channel=channel,
        action=action,
        ticket_id=ticket_id,
        actor=actor,
        installation_team=installation_team,
    )
    if not result.allowed:
        record_channel_authz_denial(
            channel=channel,
            action=action,
            ticket_id=ticket_id,
            reason=result.reason,
            actor=actor,
            team=installation_team or result.team,
        )
    return result
