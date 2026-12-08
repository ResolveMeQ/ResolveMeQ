"""Hook ResolveMeQ ticket lifecycle into outbound PSA sync."""

from __future__ import annotations

import logging

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(pre_save, sender="tickets.Ticket")
def _psa_cache_previous_status(sender, instance, **kwargs):
    if not instance.pk:
        instance._psa_previous_status = ""
        return
    try:
        previous = sender.objects.filter(pk=instance.pk).values_list("status", flat=True).first()
        instance._psa_previous_status = previous or ""
    except Exception:
        instance._psa_previous_status = ""


@receiver(post_save, sender="tickets.Ticket")
def _psa_ticket_saved(sender, instance, created, **kwargs):
    try:
        from psa import sync as psa_sync

        if created:
            psa_sync.push_ticket_created(instance)
            return
        prev = getattr(instance, "_psa_previous_status", "")
        if prev and prev != instance.status:
            psa_sync.push_status_change(instance, previous_status=prev)
            if instance.status == "escalated":
                psa_sync.push_ticket_created(instance)
    except Exception:
        logger.exception("PSA ticket sync hook failed ticket=%s", getattr(instance, "ticket_id", None))


@receiver(post_save, sender="tickets.TicketInteraction")
def _psa_interaction_saved(sender, instance, created, **kwargs):
    if not created:
        return
    if instance.interaction_type not in {"user_message", "agent_response", "clarification"}:
        return
    # Skip notes we imported from PSA
    content = instance.content or ""
    if content.startswith("[PSA]"):
        return
    try:
        from psa import sync as psa_sync

        internal = instance.interaction_type == "agent_response"
        psa_sync.push_note(
            instance.ticket,
            content,
            internal=internal,
            interaction_id=instance.id,
        )
    except Exception:
        logger.exception(
            "PSA note sync hook failed interaction=%s", getattr(instance, "id", None)
        )
