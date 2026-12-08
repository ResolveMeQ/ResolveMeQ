"""Situational follow-up prompts for feedback (ticket + resolution state)."""

from __future__ import annotations

from typing import Any, Dict, List

from django.utils import timezone


def build_feedback_prompts(ticket, user) -> List[Dict[str, Any]]:
    """
    Return ordered prompts for in-app banners (higher priority first).
    Client may dismiss per session via localStorage; server state still drives resolution survey.
    """
    from .models import TicketResolution

    prompts: List[Dict[str, Any]] = []

    if ticket.status in ("pending_verification", "resolved"):
        try:
            tr = TicketResolution.objects.get(ticket=ticket)
            needs_prompt = tr.response_received_at is None or ticket.status == "pending_verification"
            if needs_prompt and tr.response_received_at is None:
                prompts.append(
                    {
                        "id": "resolution_outcome",
                        "kind": "survey",
                        "priority": 100,
                        "title": "Did this fix it?",
                        "message": (
                            "Confirm so we can close the ticket. If you don’t reply, "
                            "it may auto-close after the verification window — silence is not confirmation."
                            if ticket.status == "pending_verification"
                            else "Quick feedback helps train the AI and improve support."
                        ),
                        "cta_label": "Confirm outcome",
                        "cta_action": "resolution_feedback",
                    }
                )
        except TicketResolution.DoesNotExist:
            prompts.append(
                {
                    "id": "resolution_outcome",
                    "kind": "survey",
                    "priority": 100,
                    "title": "Did this fix it?",
                    "message": "Let us know if this ticket was solved to your satisfaction.",
                    "cta_label": "Confirm outcome",
                    "cta_action": "resolution_feedback",
                }
            )

    if ticket.status == "escalated":
        prompts.append(
            {
                "id": "escalation_context",
                "kind": "info",
                "priority": 60,
                "title": "Escalated to a human",
                "message": "Add any missing context in comments so support can move faster.",
                "cta_label": "Add context",
                "cta_action": "focus_comments",
            }
        )

    if ticket.status in ("in_progress", "open", "new", "pending_clarification"):
        age = timezone.now() - ticket.created_at
        if age.total_seconds() >= 3600 * 24 and ticket.agent_processed:
            prompts.append(
                {
                    "id": "long_running_check",
                    "kind": "check_in",
                    "priority": 40,
                    "title": "Still stuck?",
                    "message": "If this has been open a while, tell the AI what you’ve tried or escalate to a human.",
                    "cta_label": "Got it",
                    "cta_action": "dismiss_only",
                }
            )

    prompts.sort(key=lambda p: -p.get("priority", 0))
    return prompts
