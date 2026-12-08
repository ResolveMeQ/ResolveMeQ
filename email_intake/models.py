"""Per-team email inbox settings and inbound message dedupe log."""

from __future__ import annotations

import secrets
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


def _default_webhook_token() -> str:
    return secrets.token_urlsafe(32)


class TeamEmailInbox(models.Model):
    """Inbound mailbox + outbound identity for one team."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.OneToOneField(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="email_inbox",
    )
    # Local part of inbound address: {inbound_local}[+hash]@{inbound_domain}
    inbound_local = models.SlugField(
        max_length=64,
        unique=True,
        help_text="Unique local-part for this team's inbound address.",
    )
    inbound_domain = models.CharField(
        max_length=253,
        blank=True,
        default="",
        help_text="Override inbound domain; blank uses EMAIL_INBOUND_DOMAIN setting.",
    )
    enabled = models.BooleanField(default=True)

    # Outbound From identity (falls back to DEFAULT_FROM_EMAIL)
    sender_address = models.EmailField(blank=True, default="")
    sender_display_name = models.CharField(max_length=128, blank=True, default="")

    # Empty allowlists = accept any sender (still subject to SPF/DKIM/spam policy)
    allowlist_emails = models.JSONField(
        default=list,
        blank=True,
        help_text="Exact sender emails allowed (lowercased). Empty = no email allowlist.",
    )
    allowlist_domains = models.JSONField(
        default=list,
        blank=True,
        help_text="Sender domains allowed (lowercased, no @). Empty = no domain allowlist.",
    )

    require_spf_pass = models.BooleanField(default=False)
    require_dkim_pass = models.BooleanField(default=False)
    max_spam_score = models.FloatField(
        default=5.0,
        validators=[MinValueValidator(-20.0), MaxValueValidator(50.0)],
        help_text="Reject when provider X-Spam-Score exceeds this value.",
    )
    max_attachment_bytes = models.PositiveIntegerField(
        default=10 * 1024 * 1024,
        help_text="Per-attachment size limit.",
    )
    allowed_attachment_types = models.JSONField(
        default=list,
        blank=True,
        help_text="MIME prefixes/types allowed; empty uses EMAIL_ALLOWED_ATTACHMENT_TYPES.",
    )

    webhook_token = models.CharField(
        max_length=64,
        default=_default_webhook_token,
        help_text="Shared secret for inbound webhook auth (query ?token= or Basic).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Team email inbox"
        verbose_name_plural = "Team email inboxes"

    def __str__(self) -> str:
        return f"EmailInbox team={self.team_id} {self.inbound_address}"

    @property
    def resolved_inbound_domain(self) -> str:
        if self.inbound_domain.strip():
            return self.inbound_domain.strip().lower()
        return (getattr(settings, "EMAIL_INBOUND_DOMAIN", "") or "inbound.resolvemeq.net").strip().lower()

    @property
    def inbound_address(self) -> str:
        return f"{self.inbound_local}@{self.resolved_inbound_domain}"

    def reply_address_for_ticket(self, ticket_id: int, token: str) -> str:
        return f"{self.inbound_local}+t{ticket_id}.{token}@{self.resolved_inbound_domain}"


class InboundEmailMessage(models.Model):
    """Dedupe + audit row for each provider message we accepted or rejected."""

    class Disposition(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        DUPLICATE = "duplicate", "Duplicate"
        REJECTED = "rejected", "Rejected"
        LOOP = "loop", "Loop suppressed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=32, db_index=True)
    provider_message_id = models.CharField(max_length=255, db_index=True)
    team = models.ForeignKey(
        "base.Team",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbound_emails",
    )
    ticket = models.ForeignKey(
        "tickets.Ticket",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbound_emails",
    )
    from_address = models.EmailField(blank=True, default="")
    subject = models.CharField(max_length=998, blank=True, default="")
    disposition = models.CharField(
        max_length=16,
        choices=Disposition.choices,
        default=Disposition.ACCEPTED,
        db_index=True,
    )
    reject_reason = models.CharField(max_length=255, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "provider_message_id"],
                name="email_intake_inbound_provider_msgid_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.provider_message_id} ({self.disposition})"
