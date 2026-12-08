"""Postmark inbound webhook adapter.

Docs: https://postmarkapp.com/developer/webhooks/inbound-webhook
Auth: HTTP Basic (POSTMARK_INBOUND_BASIC_USER/PASSWORD) and/or shared webhook token.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

from django.conf import settings
from django.utils.crypto import constant_time_compare

from email_intake.adapters.base import (
    InboundAttachment,
    InboundEmailAdapter,
    ParsedInboundEmail,
)

logger = logging.getLogger(__name__)


def _headers_map(headers: list[dict[str, Any]] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in headers or []:
        name = (item.get("Name") or "").strip()
        if not name:
            continue
        out[name.lower()] = str(item.get("Value") or "")
    return out


def _spf_from_headers(headers: dict[str, str]) -> str:
    received = (headers.get("received-spf") or "").strip().lower()
    if received.startswith("pass"):
        return "pass"
    if received.startswith("fail"):
        return "fail"
    if received.startswith("softfail"):
        return "softfail"
    if received.startswith("neutral"):
        return "neutral"
    tests = (headers.get("x-spam-tests") or "").upper()
    if "SPF_PASS" in tests:
        return "pass"
    if "SPF_FAIL" in tests:
        return "fail"
    return "unknown" if not received else "none"


def _dkim_from_headers(headers: dict[str, str]) -> str:
    tests = (headers.get("x-spam-tests") or "").upper()
    if "DKIM_VALID" in tests or "DKIM_VALID_AU" in tests:
        return "pass"
    if "DKIM_SIGNED" in tests and "DKIM_VALID" not in tests:
        return "fail"
    auth = (headers.get("authentication-results") or "").lower()
    if "dkim=pass" in auth:
        return "pass"
    if "dkim=fail" in auth:
        return "fail"
    return "unknown"


def _parse_spam_score(headers: dict[str, str]) -> float | None:
    raw = (headers.get("x-spam-score") or "").strip()
    if not raw:
        return None
    try:
        return float(raw.split()[0])
    except (TypeError, ValueError):
        return None


class PostmarkInboundAdapter(InboundEmailAdapter):
    name = "postmark"

    def authenticate(self, request) -> bool:
        user = (getattr(settings, "POSTMARK_INBOUND_BASIC_USER", "") or "").strip()
        password = (getattr(settings, "POSTMARK_INBOUND_BASIC_PASSWORD", "") or "").strip()
        if user or password:
            auth = request.META.get("HTTP_AUTHORIZATION") or ""
            if not auth.lower().startswith("basic "):
                return False
            try:
                decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
            except Exception:
                return False
            if ":" not in decoded:
                return False
            got_user, got_pass = decoded.split(":", 1)
            if not (
                constant_time_compare(got_user, user)
                and constant_time_compare(got_pass, password)
            ):
                return False

        # Optional per-request token (also checked against TeamEmailInbox in processing)
        global_token = (getattr(settings, "POSTMARK_INBOUND_WEBHOOK_TOKEN", "") or "").strip()
        if global_token:
            provided = (request.GET.get("token") or request.headers.get("X-ResolveMeQ-Token") or "").strip()
            if not constant_time_compare(provided, global_token):
                return False
        return True

    def parse(self, request) -> ParsedInboundEmail:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid Postmark JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("Postmark payload must be a JSON object")

        headers = _headers_map(payload.get("Headers"))
        from_full = payload.get("FromFull") or {}
        from_email = (
            (from_full.get("Email") if isinstance(from_full, dict) else None)
            or payload.get("From")
            or ""
        ).strip().lower()
        from_name = (
            (from_full.get("Name") if isinstance(from_full, dict) else None)
            or payload.get("FromName")
            or ""
        ).strip()

        to_emails: list[str] = []
        for entry in payload.get("ToFull") or []:
            if isinstance(entry, dict) and entry.get("Email"):
                to_emails.append(str(entry["Email"]).strip().lower())
        if not to_emails and payload.get("To"):
            to_emails.append(str(payload["To"]).strip().lower())

        mailbox_hash = (payload.get("MailboxHash") or "").strip()
        if not mailbox_hash:
            for entry in payload.get("ToFull") or []:
                if isinstance(entry, dict) and entry.get("MailboxHash"):
                    mailbox_hash = str(entry["MailboxHash"]).strip()
                    break

        attachments: list[InboundAttachment] = []
        for att in payload.get("Attachments") or []:
            if not isinstance(att, dict):
                continue
            attachments.append(
                InboundAttachment(
                    filename=str(att.get("Name") or "attachment"),
                    content_type=str(att.get("ContentType") or "application/octet-stream"),
                    content_length=int(att.get("ContentLength") or 0),
                    content_base64=str(att.get("Content") or ""),
                    content_id=str(att.get("ContentID") or ""),
                )
            )

        message_id = (payload.get("MessageID") or "").strip()
        if not message_id:
            raise ValueError("Postmark payload missing MessageID")

        return ParsedInboundEmail(
            provider=self.name,
            provider_message_id=message_id,
            from_email=from_email,
            from_name=from_name,
            to_emails=to_emails,
            original_recipient=(payload.get("OriginalRecipient") or "").strip().lower(),
            mailbox_hash=mailbox_hash,
            subject=str(payload.get("Subject") or "")[:998],
            text_body=str(payload.get("TextBody") or ""),
            html_body=str(payload.get("HtmlBody") or ""),
            stripped_text_reply=str(payload.get("StrippedTextReply") or ""),
            message_id_header=(headers.get("message-id") or "").strip(),
            in_reply_to=(headers.get("in-reply-to") or "").strip(),
            references=(headers.get("references") or "").strip(),
            spam_score=_parse_spam_score(headers),
            spam_status=(headers.get("x-spam-status") or "").strip(),
            spf_result=_spf_from_headers(headers),
            dkim_result=_dkim_from_headers(headers),
            auto_submitted=(headers.get("auto-submitted") or "").strip().lower(),
            precedence=(headers.get("precedence") or "").strip().lower(),
            attachments=attachments,
            raw_headers=headers,
            raw=payload,
        )
