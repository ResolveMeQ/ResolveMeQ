"""Two-way PSA sync with idempotency and loop prevention."""

from __future__ import annotations

import logging
from typing import Optional

from django.db import IntegrityError, transaction

from psa.adapters import get_adapter
from psa.adapters.base import PSANotImplementedError, PSAWebhookEvent
from psa.models import (
    PSACompanyMapping,
    PSAConnection,
    PSAStatusMapping,
    PSASyncLog,
)

logger = logging.getLogger(__name__)

EXTERNAL_SYSTEM = "psa"
ALERT_EXTERNAL_SYSTEM = "ninjaone_alert"


def _active_connection_for_team(team) -> Optional[PSAConnection]:
    if team is None:
        return None
    # Prefer connection on this team; else MSP parent hub.
    conn = (
        PSAConnection.objects.filter(resolvemeq_team=team, is_active=True)
        .order_by("-updated_at")
        .first()
    )
    if conn:
        return conn
    parent_id = getattr(team, "msp_parent_id", None)
    if parent_id:
        return (
            PSAConnection.objects.filter(resolvemeq_team_id=parent_id, is_active=True)
            .order_by("-updated_at")
            .first()
        )
    return None


def _company_id_for_ticket(connection: PSAConnection, ticket) -> Optional[str]:
    team = ticket.team
    if team is None:
        return None
    mapping = PSACompanyMapping.objects.filter(
        connection=connection, client_team=team
    ).first()
    if mapping:
        return mapping.psa_company_id
    # Allow hub tickets to sync when a mapping exists for the hub itself
    mapping = PSACompanyMapping.objects.filter(
        connection=connection, client_team_id=connection.resolvemeq_team_id
    ).first()
    return mapping.psa_company_id if mapping else None


def _psa_status_id(connection: PSAConnection, resolvemeq_status: str) -> Optional[str]:
    row = PSAStatusMapping.objects.filter(
        connection=connection, resolvemeq_status=resolvemeq_status
    ).first()
    return row.psa_status_id if row else None


def _rmq_status(connection: PSAConnection, psa_status_id: str) -> Optional[str]:
    if not psa_status_id:
        return None
    row = PSAStatusMapping.objects.filter(
        connection=connection, psa_status_id=str(psa_status_id)
    ).first()
    return row.resolvemeq_status if row else None


def _already_synced(connection: PSAConnection, idempotency_key: str) -> bool:
    return PSASyncLog.objects.filter(
        connection=connection, idempotency_key=idempotency_key[:255]
    ).exists()


def _record(
    *,
    connection: PSAConnection,
    ticket=None,
    direction: str,
    action: str,
    idempotency_key: str,
    status: str,
    detail: str = "",
    metadata: Optional[dict] = None,
) -> Optional[PSASyncLog]:
    try:
        return PSASyncLog.objects.create(
            connection=connection,
            ticket=ticket,
            direction=direction,
            action=action,
            idempotency_key=idempotency_key[:255],
            status=status,
            detail=(detail or "")[:2000],
            metadata=metadata or {},
        )
    except IntegrityError:
        return None


def _external_ref(ticket):
    from tickets.models import ExternalReference

    return ExternalReference.objects.filter(ticket=ticket, system=EXTERNAL_SYSTEM).first()


def _set_external_ref(ticket, *, external_id: str, external_url: str, provider: str):
    from tickets.models import ExternalReference

    ExternalReference.objects.update_or_create(
        ticket=ticket,
        system=EXTERNAL_SYSTEM,
        defaults={
            "external_id": str(external_id)[:128],
            "external_url": (external_url or "")[:512],
            "metadata": {"provider": provider, "origin": "resolvemeq"},
        },
    )


def push_ticket_created(ticket) -> None:
    """Outbound: create PSA ticket when a ResolveMeQ ticket is created/escalated."""
    connection = _active_connection_for_team(ticket.team)
    if not connection or not connection.sync_tickets:
        return
    if not connection.sync_on_create and ticket.status != "escalated":
        return
    if ticket.status == "escalated" and not connection.sync_on_escalate:
        # still allow create-path when sync_on_create
        if not connection.sync_on_create:
            return

    if _external_ref(ticket):
        return

    company_id = _company_id_for_ticket(connection, ticket)
    if not company_id:
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="create_ticket",
            idempotency_key=f"out:create:{ticket.ticket_id}:nomap",
            status=PSASyncLog.Status.SKIPPED,
            detail="No PSA company mapping for ticket team",
        )
        return

    key = f"out:create:{ticket.ticket_id}"
    if _already_synced(connection, key):
        return

    try:
        adapter = get_adapter(connection.provider, connection)
        status_id = _psa_status_id(connection, ticket.status)
        ref = adapter.create_ticket(
            company_external_id=company_id,
            summary=f"#{ticket.ticket_id}: {ticket.issue_type or 'Support'}",
            description=ticket.description or "",
            status_external_id=status_id,
            board_external_id=connection.default_board_id or None,
        )
        _set_external_ref(
            ticket,
            external_id=ref.external_id,
            external_url=ref.external_url,
            provider=connection.provider,
        )
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="create_ticket",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={"psa_ticket_id": ref.external_id},
        )
    except PSANotImplementedError as exc:
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="create_ticket",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail=str(exc),
        )
    except Exception as exc:
        logger.exception("PSA create_ticket failed ticket=%s", ticket.ticket_id)
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="create_ticket",
            idempotency_key=f"{key}:err",
            status=PSASyncLog.Status.FAILED,
            detail=str(exc)[:2000],
        )


def push_status_change(ticket, *, previous_status: str = "") -> None:
    connection = _active_connection_for_team(ticket.team)
    if not connection or not connection.sync_status:
        return
    ref = _external_ref(ticket)
    if not ref:
        # Escalate may be the first push point
        if ticket.status == "escalated" and connection.sync_on_escalate:
            push_ticket_created(ticket)
        return

    psa_status = _psa_status_id(connection, ticket.status)
    if not psa_status:
        return

    key = f"out:status:{ticket.ticket_id}:{ticket.status}:{psa_status}"
    if _already_synced(connection, key):
        return

    # Loop prevention: skip if last inbound already set this status
    recent_in = (
        PSASyncLog.objects.filter(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.INBOUND,
            action="status",
            status=PSASyncLog.Status.SUCCESS,
        )
        .order_by("-created_at")
        .first()
    )
    if recent_in and (recent_in.metadata or {}).get("resolvemeq_status") == ticket.status:
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="status",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail="Skipped outbound status echo of inbound change",
        )
        return

    try:
        adapter = get_adapter(connection.provider, connection)
        adapter.update_status(ref.external_id, psa_status)
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="status",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={
                "psa_status_id": psa_status,
                "previous_status": previous_status,
            },
        )
    except PSANotImplementedError as exc:
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="status",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail=str(exc),
        )
    except Exception as exc:
        logger.exception("PSA update_status failed ticket=%s", ticket.ticket_id)
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="status",
            idempotency_key=f"{key}:err",
            status=PSASyncLog.Status.FAILED,
            detail=str(exc)[:2000],
        )


def push_note(ticket, text: str, *, internal: bool = False, interaction_id: Optional[int] = None) -> None:
    connection = _active_connection_for_team(ticket.team)
    if not connection or not connection.sync_notes:
        return
    ref = _external_ref(ticket)
    if not ref:
        return
    key = f"out:note:{ticket.ticket_id}:{interaction_id or hashlib_text(text)}"
    if _already_synced(connection, key):
        return
    try:
        adapter = get_adapter(connection.provider, connection)
        note = adapter.add_note(ref.external_id, text, internal=internal)
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="note",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={"psa_note_id": note.external_id},
        )
    except PSANotImplementedError as exc:
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="note",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail=str(exc),
        )
    except Exception as exc:
        logger.exception("PSA add_note failed ticket=%s", ticket.ticket_id)
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.OUTBOUND,
            action="note",
            idempotency_key=f"{key}:err",
            status=PSASyncLog.Status.FAILED,
            detail=str(exc)[:2000],
        )


def hashlib_text(text: str) -> str:
    import hashlib

    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _client_team_for_psa_company(connection: PSAConnection, psa_company_id: str):
    if not psa_company_id:
        return None
    mapping = PSACompanyMapping.objects.filter(
        connection=connection, psa_company_id=str(psa_company_id)
    ).select_related("client_team").first()
    return mapping.client_team if mapping else None


def _handle_alert_event(connection: PSAConnection, event: PSAWebhookEvent, *, key: str) -> dict:
    """Create/update ResolveMeQ tickets from RMM CONDITION alerts (NinjaOne)."""
    from tickets.models import ExternalReference, Ticket, TicketInteraction

    series = (event.series_uid or "").strip()
    if not series:
        _record(
            connection=connection,
            direction=PSASyncLog.Direction.INBOUND,
            action=event.event_type or "alert",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail="Missing alert series_uid",
        )
        return {"ok": True, "disposition": "skipped"}

    ref = (
        ExternalReference.objects.filter(
            system=ALERT_EXTERNAL_SYSTEM,
            external_id=series[:128],
        )
        .select_related("ticket", "ticket__team")
        .first()
    )

    if event.event_type == "alert.reset":
        if not ref:
            _record(
                connection=connection,
                direction=PSASyncLog.Direction.INBOUND,
                action="alert.reset",
                idempotency_key=key,
                status=PSASyncLog.Status.SKIPPED,
                detail="No open alert ticket for series",
                metadata={"series_uid": series},
            )
            return {"ok": True, "disposition": "unlinked"}
        ticket = ref.ticket
        note = (event.note_text or "NinjaOne condition reset.").strip()
        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="user_message",
            content=f"[NinjaOne alert cleared] {note}",
        )
        did_resolve = False
        if ticket.status not in {"resolved", "closed"}:
            ticket.status = "resolved"
            ticket.save(update_fields=["status", "updated_at"])
            did_resolve = True
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.INBOUND,
            action="alert.reset",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={"series_uid": series, "resolved": did_resolve},
        )
        return {
            "ok": True,
            "disposition": "alert_reset",
            "ticket_id": ticket.ticket_id,
        }

    # alert.triggered
    if ref and ref.ticket and ref.ticket.status not in {"resolved", "closed"}:
        ticket = ref.ticket
        note = (event.note_text or event.summary or "NinjaOne condition re-triggered.").strip()
        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="user_message",
            content=f"[NinjaOne alert] {note}",
        )
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.INBOUND,
            action="alert.triggered",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={"series_uid": series, "disposition": "note_on_existing"},
        )
        return {
            "ok": True,
            "disposition": "alert_updated",
            "ticket_id": ticket.ticket_id,
        }

    team = _client_team_for_psa_company(connection, event.organization_external_id)
    if team is None:
        team = connection.resolvemeq_team
    owner = getattr(team, "owner", None) or getattr(connection.resolvemeq_team, "owner", None)
    if owner is None:
        _record(
            connection=connection,
            direction=PSASyncLog.Direction.INBOUND,
            action="alert.triggered",
            idempotency_key=key,
            status=PSASyncLog.Status.FAILED,
            detail="No team owner to attribute inbound alert ticket",
            metadata={"series_uid": series},
        )
        return {"ok": False, "disposition": "no_owner"}

    issue = (event.summary or "NinjaOne alert")[:100]
    description_parts = [
        event.note_text or event.summary or "NinjaOne condition triggered.",
        f"Device: {event.device_name or event.device_external_id or 'unknown'}",
        f"Severity: {event.severity or 'unknown'}",
        f"Series: {series}",
    ]
    if event.organization_external_id:
        description_parts.append(f"Organization ID: {event.organization_external_id}")
    description = "\n".join(description_parts)

    with transaction.atomic():
        ticket = Ticket.objects.create(
            user=owner,
            team=team,
            issue_type=issue,
            status="new",
            description=description[:4000],
            category="other",
            source="api",
            tags=["ninjaone", "rmm-alert"],
        )
        TicketInteraction.objects.create(
            ticket=ticket,
            user=owner,
            interaction_type="user_message",
            content=f"Ticket created from NinjaOne alert: {description[:1500]}",
        )
        ExternalReference.objects.update_or_create(
            ticket=ticket,
            system=ALERT_EXTERNAL_SYSTEM,
            defaults={
                "external_id": series[:128],
                "external_url": "",
                "metadata": {
                    "provider": connection.provider,
                    "device_id": event.device_external_id,
                    "organization_id": event.organization_external_id,
                    "severity": event.severity,
                    "origin": "ninjaone_alert",
                },
            },
        )
        _record(
            connection=connection,
            ticket=ticket,
            direction=PSASyncLog.Direction.INBOUND,
            action="alert.triggered",
            idempotency_key=key,
            status=PSASyncLog.Status.SUCCESS,
            metadata={"series_uid": series, "ticket_id": ticket.ticket_id},
        )
    return {
        "ok": True,
        "disposition": "alert_created",
        "ticket_id": ticket.ticket_id,
    }


def apply_inbound_event(connection: PSAConnection, event: PSAWebhookEvent) -> dict:
    """
    Apply a normalized inbound PSA event to ResolveMeQ.
    Skips echoes of our own outbound changes via idempotency + origin metadata.
    """
    from tickets.models import ExternalReference, Ticket, TicketInteraction

    key = event.idempotency_key or f"in:{event.event_type}:{event.external_ticket_id}"
    if _already_synced(connection, key):
        return {"ok": True, "disposition": "duplicate"}

    if event.event_type in {"alert.triggered", "alert.reset"}:
        return _handle_alert_event(connection, event, key=key)

    if not event.external_ticket_id:
        _record(
            connection=connection,
            direction=PSASyncLog.Direction.INBOUND,
            action=event.event_type or "unknown",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail="Missing external ticket id",
        )
        return {"ok": True, "disposition": "skipped"}

    ref = ExternalReference.objects.filter(
        system=EXTERNAL_SYSTEM,
        external_id=str(event.external_ticket_id)[:128],
    ).select_related("ticket", "ticket__team").first()
    if not ref:
        _record(
            connection=connection,
            direction=PSASyncLog.Direction.INBOUND,
            action=event.event_type or "unknown",
            idempotency_key=key,
            status=PSASyncLog.Status.SKIPPED,
            detail="No linked ResolveMeQ ticket",
            metadata={"psa_ticket_id": event.external_ticket_id},
        )
        return {"ok": True, "disposition": "unlinked"}

    ticket: Ticket = ref.ticket

    # Loop prevention: ignore inbound status that matches a recent outbound we pushed
    if event.event_type == "ticket.updated" and event.status_external_id:
        recent_out = (
            PSASyncLog.objects.filter(
                connection=connection,
                ticket=ticket,
                direction=PSASyncLog.Direction.OUTBOUND,
                action="status",
                status=PSASyncLog.Status.SUCCESS,
            )
            .order_by("-created_at")
            .first()
        )
        if recent_out and (recent_out.metadata or {}).get("psa_status_id") == str(
            event.status_external_id
        ):
            _record(
                connection=connection,
                ticket=ticket,
                direction=PSASyncLog.Direction.INBOUND,
                action="status",
                idempotency_key=key,
                status=PSASyncLog.Status.SKIPPED,
                detail="Skipped inbound echo of outbound status",
            )
            return {"ok": True, "disposition": "loop_skipped", "ticket_id": ticket.ticket_id}

    with transaction.atomic():
        if event.event_type in {"ticket.updated", "ticket.created"} and event.status_external_id:
            mapped = _rmq_status(connection, event.status_external_id)
            if mapped and ticket.status != mapped:
                ticket.status = mapped
                ticket.save(update_fields=["status", "updated_at"])
                _record(
                    connection=connection,
                    ticket=ticket,
                    direction=PSASyncLog.Direction.INBOUND,
                    action="status",
                    idempotency_key=key,
                    status=PSASyncLog.Status.SUCCESS,
                    metadata={
                        "resolvemeq_status": mapped,
                        "psa_status_id": event.status_external_id,
                    },
                )
                return {
                    "ok": True,
                    "disposition": "status_updated",
                    "ticket_id": ticket.ticket_id,
                }

        if event.event_type == "ticket.note" and event.note_text.strip():
            # Avoid re-importing notes we just pushed
            note_key = f"in:note:{event.external_ticket_id}:{event.note_external_id or hashlib_text(event.note_text)}"
            if _already_synced(connection, note_key):
                return {"ok": True, "disposition": "duplicate"}
            TicketInteraction.objects.create(
                ticket=ticket,
                user=ticket.user,
                interaction_type="user_message",
                content=f"[PSA] {event.note_text.strip()}",
            )
            _record(
                connection=connection,
                ticket=ticket,
                direction=PSASyncLog.Direction.INBOUND,
                action="note",
                idempotency_key=note_key,
                status=PSASyncLog.Status.SUCCESS,
                metadata={"psa_note_id": event.note_external_id},
            )
            return {"ok": True, "disposition": "note_added", "ticket_id": ticket.ticket_id}

    _record(
        connection=connection,
        ticket=ticket,
        direction=PSASyncLog.Direction.INBOUND,
        action=event.event_type or "unknown",
        idempotency_key=key,
        status=PSASyncLog.Status.SKIPPED,
        detail="No applicable inbound mutation",
    )
    return {"ok": True, "disposition": "noop", "ticket_id": ticket.ticket_id}
