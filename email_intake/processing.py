"""Inbound email → ticket create / reply pipeline."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils.crypto import constant_time_compare

from email_intake.adapters.base import InboundAttachment, ParsedInboundEmail
from email_intake.identity import get_or_create_email_reporter, normalize_email
from email_intake.models import InboundEmailMessage, TeamEmailInbox
from email_intake.strip import extract_message_text
from email_intake.threading import parse_inbound_local, resolve_ticket_from_hash

logger = logging.getLogger(__name__)

_DEFAULT_ALLOWED_TYPES = (
    "image/",
    "application/pdf",
    "text/plain",
    "text/csv",
    "application/msword",
    "application/vnd.openxmlformats-officedocument",
)


@dataclass
class ProcessResult:
    disposition: str
    reason: str = ""
    ticket_id: Optional[int] = None
    message_log_id: Optional[str] = None


def _log_message(
    *,
    parsed: ParsedInboundEmail,
    disposition: str,
    reason: str = "",
    team=None,
    ticket=None,
    extra: Optional[dict[str, Any]] = None,
) -> InboundEmailMessage:
    meta = {
        "spf": parsed.spf_result,
        "dkim": parsed.dkim_result,
        "spam_score": parsed.spam_score,
        "mailbox_hash": parsed.mailbox_hash,
        "attachment_count": len(parsed.attachments),
        **(extra or {}),
    }
    try:
        return InboundEmailMessage.objects.create(
            provider=parsed.provider,
            provider_message_id=parsed.provider_message_id[:255],
            team=team,
            ticket=ticket,
            from_address=parsed.from_email[:254],
            subject=parsed.subject[:998],
            disposition=disposition,
            reject_reason=(reason or "")[:255],
            metadata=meta,
        )
    except IntegrityError:
        # Concurrent duplicate insert
        existing = InboundEmailMessage.objects.filter(
            provider=parsed.provider,
            provider_message_id=parsed.provider_message_id[:255],
        ).first()
        if existing:
            return existing
        raise


def find_inbox_for_parsed(parsed: ParsedInboundEmail) -> Optional[TeamEmailInbox]:
    candidates = []
    if parsed.original_recipient:
        candidates.append(parsed.original_recipient)
    candidates.extend(parsed.to_emails or [])

    for addr in candidates:
        local, domain = parse_inbound_local(addr)
        if not local:
            continue
        qs = TeamEmailInbox.objects.select_related("team").filter(
            enabled=True,
            inbound_local__iexact=local,
        )
        for inbox in qs:
            if inbox.resolved_inbound_domain == domain or not domain:
                return inbox
            # Allow Postmark shared inbound.*.postmarkapp.com → match by local only
            if "postmarkapp.com" in domain:
                return inbox
    # Fallback: unique local when only one enabled inbox matches any To local
    for addr in candidates:
        local, _ = parse_inbound_local(addr)
        if not local:
            continue
        inbox = (
            TeamEmailInbox.objects.select_related("team")
            .filter(enabled=True, inbound_local__iexact=local)
            .first()
        )
        if inbox:
            return inbox
    return None


def _sender_allowed(inbox: TeamEmailInbox, from_email: str) -> bool:
    emails = [normalize_email(e) for e in (inbox.allowlist_emails or []) if e]
    domains = [str(d).strip().lower().lstrip("@") for d in (inbox.allowlist_domains or []) if d]
    if not emails and not domains:
        return True
    if from_email in emails:
        return True
    domain = from_email.split("@", 1)[1] if "@" in from_email else ""
    return bool(domain and domain in domains)


def _auth_ok(inbox: TeamEmailInbox, parsed: ParsedInboundEmail) -> Optional[str]:
    if inbox.require_spf_pass and parsed.spf_result not in {"pass", "unknown"}:
        # unknown: missing header (provider skip) — allow; hard fail blocks
        if parsed.spf_result in {"fail", "softfail"}:
            return f"spf_{parsed.spf_result}"
    if inbox.require_dkim_pass and parsed.dkim_result not in {"pass", "unknown"}:
        if parsed.dkim_result == "fail":
            return "dkim_fail"
    return None


def _spam_blocked(inbox: TeamEmailInbox, parsed: ParsedInboundEmail) -> bool:
    if parsed.spam_score is None:
        return False
    return float(parsed.spam_score) > float(inbox.max_spam_score)


def _is_loop(parsed: ParsedInboundEmail, inbox: TeamEmailInbox) -> bool:
    if parsed.auto_submitted and parsed.auto_submitted not in {"no"}:
        return True
    if parsed.precedence in {"bulk", "junk", "list", "auto_reply"}:
        return True
    # Our own outbound addresses
    our_addrs = {normalize_email(inbox.inbound_address)}
    if inbox.sender_address:
        our_addrs.add(normalize_email(inbox.sender_address))
    default_from = normalize_email(
        getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
    )
    if default_from:
        # Strip display name if present
        if "<" in default_from:
            default_from = default_from.split("<", 1)[1].split(">", 1)[0]
        our_addrs.add(default_from)
    if parsed.from_email in our_addrs:
        return True
    return False


def _filter_attachments(
    inbox: TeamEmailInbox, attachments: list[InboundAttachment]
) -> tuple[list[dict[str, Any]], list[str]]:
    allowed = inbox.allowed_attachment_types or list(
        getattr(settings, "EMAIL_ALLOWED_ATTACHMENT_TYPES", None) or _DEFAULT_ALLOWED_TYPES
    )
    allowed = [str(a).lower() for a in allowed]
    max_bytes = int(inbox.max_attachment_bytes or 0) or (10 * 1024 * 1024)
    kept: list[dict[str, Any]] = []
    rejected: list[str] = []
    for att in attachments:
        ctype = (att.content_type or "application/octet-stream").lower()
        ok_type = any(ctype.startswith(prefix) or ctype == prefix for prefix in allowed)
        if not ok_type:
            rejected.append(f"{att.filename}:type")
            continue
        if att.content_length and att.content_length > max_bytes:
            rejected.append(f"{att.filename}:size")
            continue
        # Do not persist raw base64 in DB by default — metadata only
        kept.append(
            {
                "filename": att.filename[:255],
                "content_type": ctype[:128],
                "content_length": int(att.content_length or 0),
            }
        )
    return kept, rejected


def _subject_for_ticket(subject: str) -> str:
    cleaned = re.sub(r"^(re|fw|fwd)\s*:\s*", "", (subject or "").strip(), flags=re.I)
    cleaned = re.sub(r"^(re|fw|fwd)\s*:\s*", "", cleaned, flags=re.I)
    return (cleaned or "Email support request")[:100]


def verify_inbox_webhook_token(inbox: TeamEmailInbox, provided: str) -> bool:
    token = (inbox.webhook_token or "").strip()
    if not token:
        return True
    return constant_time_compare((provided or "").strip(), token)


def process_inbound_email(
    parsed: ParsedInboundEmail,
    *,
    webhook_token: str = "",
) -> ProcessResult:
    """
    Authenticated webhook body → create ticket or append reply.
    Always returns 200-class ProcessResult so providers do not retry forever
    on business rejects; duplicates are idempotent.
    """
    # Global dedupe first
    existing = InboundEmailMessage.objects.filter(
        provider=parsed.provider,
        provider_message_id=parsed.provider_message_id[:255],
    ).first()
    if existing:
        return ProcessResult(
            disposition=InboundEmailMessage.Disposition.DUPLICATE,
            reason="duplicate_message_id",
            ticket_id=existing.ticket_id,
            message_log_id=str(existing.id),
        )

    inbox = find_inbox_for_parsed(parsed)
    if inbox is None:
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason="unknown_inbox",
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    if not verify_inbox_webhook_token(inbox, webhook_token):
        # Token mismatch: do not reveal inbox exists with 401 at view layer preferably
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason="bad_webhook_token",
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    if _is_loop(parsed, inbox):
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.LOOP,
            reason="auto_or_self",
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    if not _sender_allowed(inbox, parsed.from_email):
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason="sender_not_allowlisted",
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    auth_fail = _auth_ok(inbox, parsed)
    if auth_fail:
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason=auth_fail,
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    if _spam_blocked(inbox, parsed):
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason="spam_score",
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    body = extract_message_text(
        stripped_text_reply=parsed.stripped_text_reply,
        text_body=parsed.text_body,
        html_body=parsed.html_body,
    )
    if not body and not parsed.subject:
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason="empty_body",
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    kept_atts, rejected_atts = _filter_attachments(inbox, parsed.attachments)

    # Thread to existing ticket via plus-address token
    ticket = None
    if parsed.mailbox_hash:
        candidate = resolve_ticket_from_hash(parsed.mailbox_hash)
        if candidate is not None and candidate.team_id == inbox.team_id:
            ticket = candidate
        elif candidate is not None:
            log = _log_message(
                parsed=parsed,
                disposition=InboundEmailMessage.Disposition.REJECTED,
                reason="thread_team_mismatch",
                team=inbox.team,
            )
            return ProcessResult(
                disposition=log.disposition,
                reason=log.reject_reason,
                message_log_id=str(log.id),
            )

    # Secondary: Message-ID / In-Reply-To via ExternalReference
    if ticket is None and (parsed.in_reply_to or parsed.references):
        ticket = _ticket_from_headers(inbox, parsed)

    try:
        user = get_or_create_email_reporter(parsed.from_email, display_name=parsed.from_name)
    except ValueError as exc:
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.REJECTED,
            reason=str(exc)[:255],
            team=inbox.team,
        )
        return ProcessResult(
            disposition=log.disposition,
            reason=log.reject_reason,
            message_log_id=str(log.id),
        )

    with transaction.atomic():
        if ticket is None:
            from tickets.services import compose_issue_type, create_ticket_with_reporter

            ticket = create_ticket_with_reporter(
                user,
                inbox.team,
                issue_type=compose_issue_type(_subject_for_ticket(parsed.subject)),
                description=body or parsed.subject,
                category="email",
                source="email",
                status="new",
                tags=["email"],
            )
            action = "created"
        else:
            from tickets.models import TicketInteraction

            TicketInteraction.objects.create(
                ticket=ticket,
                user=user,
                interaction_type="user_message",
                content=body or parsed.subject,
            )
            # Re-open resolved/pending threads lightly
            if ticket.status in {"resolved", "pending_verification"}:
                ticket.status = "open"
                ticket.save(update_fields=["status", "updated_at"])
            action = "replied"

        _store_message_refs(ticket, parsed)
        log = _log_message(
            parsed=parsed,
            disposition=InboundEmailMessage.Disposition.ACCEPTED,
            team=inbox.team,
            ticket=ticket,
            extra={
                "action": action,
                "attachments": kept_atts,
                "rejected_attachments": rejected_atts,
            },
        )

    return ProcessResult(
        disposition=InboundEmailMessage.Disposition.ACCEPTED,
        reason=action,
        ticket_id=ticket.ticket_id,
        message_log_id=str(log.id),
    )


def _ticket_from_headers(inbox: TeamEmailInbox, parsed: ParsedInboundEmail):
    from tickets.models import ExternalReference

    candidates: list[str] = []
    if parsed.in_reply_to:
        candidates.append(parsed.in_reply_to.strip())
    if parsed.references:
        candidates.extend(parsed.references.split())
    for cid in candidates:
        cid = cid.strip()
        if not cid:
            continue
        ref = (
            ExternalReference.objects.filter(
                system="email_message_id",
                external_id=cid[:128],
                ticket__team_id=inbox.team_id,
            )
            .select_related("ticket")
            .first()
        )
        if ref:
            return ref.ticket
    return None


def _store_message_refs(ticket, parsed: ParsedInboundEmail) -> None:
    """Persist Message-ID for future In-Reply-To threading (best-effort)."""
    from tickets.models import ExternalReference

    mid = (parsed.message_id_header or "").strip() or f"<{parsed.provider_message_id}@postmark>"
    mid = mid[:128]
    try:
        ExternalReference.objects.update_or_create(
            ticket=ticket,
            system="email_message_id",
            defaults={
                "external_id": mid,
                "external_url": "",
                "metadata": {
                    "provider": parsed.provider,
                    "provider_message_id": parsed.provider_message_id,
                    "from": parsed.from_email,
                },
            },
        )
    except Exception:
        logger.exception(
            "Failed to store email Message-ID ref for ticket=%s", ticket.ticket_id
        )
