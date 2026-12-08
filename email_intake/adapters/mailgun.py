"""Mailgun Routes inbound webhook adapter (HMAC signature).

Kept as a second provider behind the same interface. Prefer Postmark for
production inbound unless Mailgun credentials are configured.
"""

from __future__ import annotations

import hashlib
import hmac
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


def _extract_plus_hash(recipient: str) -> str:
    local = (recipient or "").split("@", 1)[0]
    if "+" not in local:
        return ""
    return local.split("+", 1)[1].strip()


class MailgunInboundAdapter(InboundEmailAdapter):
    name = "mailgun"

    def authenticate(self, request) -> bool:
        signing_key = (getattr(settings, "MAILGUN_WEBHOOK_SIGNING_KEY", "") or "").strip()
        if not signing_key:
            # Fail closed when Mailgun is not configured.
            return False
        timestamp = (request.POST.get("timestamp") or "").strip()
        token = (request.POST.get("token") or "").strip()
        signature = (request.POST.get("signature") or "").strip()
        if not (timestamp and token and signature):
            return False
        digest = hmac.new(
            signing_key.encode("utf-8"),
            f"{timestamp}{token}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return constant_time_compare(digest, signature)

    def parse(self, request) -> ParsedInboundEmail:
        post = request.POST
        message_id = (post.get("Message-Id") or post.get("message-id") or "").strip()
        if not message_id:
            # Mailgun always includes Message-Id for MIME; fall back to token+timestamp
            message_id = f"mailgun:{post.get('token') or ''}:{post.get('timestamp') or ''}"
        if not message_id or message_id == "mailgun::":
            raise ValueError("Mailgun payload missing Message-Id")

        recipient = (post.get("recipient") or post.get("To") or "").strip().lower()
        from_email = (post.get("sender") or post.get("from") or "").strip().lower()
        # "Name <email>" → email
        if "<" in from_email and ">" in from_email:
            from_email = from_email.split("<", 1)[1].split(">", 1)[0].strip().lower()

        attachments: list[InboundAttachment] = []
        # Mailgun multipart file fields: attachment-1, attachment-2, ...
        for key in sorted(request.FILES.keys()):
            if not key.startswith("attachment"):
                continue
            f = request.FILES[key]
            content = f.read()
            import base64

            attachments.append(
                InboundAttachment(
                    filename=getattr(f, "name", None) or key,
                    content_type=getattr(f, "content_type", None) or "application/octet-stream",
                    content_length=len(content),
                    content_base64=base64.b64encode(content).decode("ascii"),
                )
            )

        spam_score = None
        raw_score = (post.get("X-Mailgun-Sscore") or post.get("spam_score") or "").strip()
        if raw_score:
            try:
                spam_score = float(raw_score)
            except ValueError:
                spam_score = None

        spf = (post.get("X-Mailgun-Spf") or "").strip().lower() or "unknown"
        dkim = (post.get("X-Mailgun-Dkim-Check-Result") or "").strip().lower() or "unknown"

        return ParsedInboundEmail(
            provider=self.name,
            provider_message_id=message_id[:255],
            from_email=from_email,
            from_name="",
            to_emails=[recipient] if recipient else [],
            original_recipient=recipient,
            mailbox_hash=_extract_plus_hash(recipient),
            subject=str(post.get("subject") or "")[:998],
            text_body=str(post.get("body-plain") or ""),
            html_body=str(post.get("body-html") or ""),
            stripped_text_reply=str(post.get("stripped-text") or ""),
            message_id_header=message_id,
            in_reply_to=str(post.get("In-Reply-To") or "").strip(),
            references=str(post.get("References") or "").strip(),
            spam_score=spam_score,
            spam_status="",
            spf_result=spf if spf in {"pass", "fail", "softfail", "neutral", "none"} else "unknown",
            dkim_result=dkim if dkim in {"pass", "fail", "none"} else "unknown",
            auto_submitted="",
            precedence="",
            attachments=attachments,
            raw_headers={},
            raw={k: post.get(k) for k in post.keys() if k != "body-html"},
        )
