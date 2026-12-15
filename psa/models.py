"""PSA connection, company/status mappings, and sync audit log."""

from __future__ import annotations

import secrets
import uuid

from django.conf import settings
from django.db import models

from base.encrypted_fields import EncryptedTextField


def _default_webhook_secret() -> str:
    return secrets.token_urlsafe(32)


class PSAProvider(models.TextChoices):
    CONNECTWISE = "connectwise", "ConnectWise Manage"
    AUTOTASK = "autotask", "Autotask"
    HALOPSA = "halopsa", "HaloPSA (unimplemented)"
    NINJAONE = "ninjaone", "NinjaOne"


class PSAConnection(models.Model):
    """Credentials + defaults for one PSA provider linked to an MSP hub team."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    resolvemeq_team = models.ForeignKey(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="psa_connections",
        help_text="Usually the MSP hub workspace that owns the PSA tenant.",
    )
    provider = models.CharField(
        max_length=32,
        choices=PSAProvider.choices,
        default=PSAProvider.CONNECTWISE,
        db_index=True,
    )
    # Provider credential fields (CW / Autotask / NinjaOne reuse columns):
    # CW: api_host, company_id, public_key, private_key, client_id, default_board_id=board
    # AT: api_host=zone (optional), public_key=Username, private_key=Secret,
    #     client_id=ApiIntegrationCode, default_board_id=queueID
    # NinjaOne: api_host=region (app.ninjaone.com), client_id=OAuth client_id,
    #     private_key=client_secret, public_key=optional scopes,
    #     default_board_id=ticketFormId
    api_host = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "CW: api-na.myconnectwise.net — AT: webservicesN.autotask.net (optional) — "
            "NinjaOne: app.ninjaone.com / eu.ninjarmm.com."
        ),
    )
    codebase = models.CharField(max_length=64, blank=True, default="v4_6_release")
    company_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "ConnectWise company identifier used in Basic auth "
            "(unused for Autotask / NinjaOne)."
        ),
    )
    public_key = EncryptedTextField(blank=True, default="")
    private_key = EncryptedTextField(blank=True, default="")
    client_id = EncryptedTextField(
        blank=True,
        default="",
        help_text=(
            "CW: Developer Network clientId — AT: ApiIntegrationCode — "
            "NinjaOne: OAuth client_id."
        ),
    )
    default_board_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="CW: board ID — AT: queue ID — NinjaOne: ticketFormId.",
    )
    webhook_secret = models.CharField(max_length=64, default=_default_webhook_secret)

    sync_tickets = models.BooleanField(default=True)
    sync_notes = models.BooleanField(default=True)
    sync_status = models.BooleanField(default=True)
    sync_on_create = models.BooleanField(default=True)
    sync_on_escalate = models.BooleanField(default=True)

    installed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="psa_connections_installed",
    )
    is_active = models.BooleanField(default=True)
    failure_count = models.PositiveIntegerField(default=0)
    circuit_open_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["resolvemeq_team", "provider"],
                condition=models.Q(is_active=True),
                name="psa_one_active_provider_per_team",
            ),
        ]
        indexes = [
            models.Index(fields=["resolvemeq_team", "is_active"]),
        ]

    def __str__(self) -> str:
        return f"PSA {self.provider} → team={self.resolvemeq_team_id}"


class PSACompanyMapping(models.Model):
    """Map an MSP client workspace to a PSA company."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(
        PSAConnection,
        on_delete=models.CASCADE,
        related_name="company_mappings",
    )
    client_team = models.ForeignKey(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="psa_company_mappings",
        help_text="MSP client workspace (team_kind=msp_client) or any linked team.",
    )
    psa_company_id = models.CharField(max_length=64)
    psa_company_name = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "client_team"],
                name="psa_company_map_unique_client",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.client_team_id} → PSA company {self.psa_company_id}"


class PSAStatusMapping(models.Model):
    """Bidirectional status name/id map between ResolveMeQ and the PSA."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(
        PSAConnection,
        on_delete=models.CASCADE,
        related_name="status_mappings",
    )
    resolvemeq_status = models.CharField(max_length=50, db_index=True)
    psa_status_id = models.CharField(max_length=64)
    psa_status_name = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "resolvemeq_status"],
                name="psa_status_map_unique_rmq",
            ),
            models.UniqueConstraint(
                fields=["connection", "psa_status_id"],
                name="psa_status_map_unique_psa",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.resolvemeq_status} ↔ {self.psa_status_id}"


class PSASyncLog(models.Model):
    """Idempotency + visibility for outbound/inbound PSA sync events."""

    class Direction(models.TextChoices):
        OUTBOUND = "outbound", "Outbound"
        INBOUND = "inbound", "Inbound"

    class Status(models.TextChoices):
        SUCCESS = "success", "Success"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(
        PSAConnection,
        on_delete=models.CASCADE,
        related_name="sync_logs",
    )
    ticket = models.ForeignKey(
        "tickets.Ticket",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="psa_sync_logs",
    )
    direction = models.CharField(max_length=16, choices=Direction.choices)
    action = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=255, db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUCCESS)
    detail = models.TextField(blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "idempotency_key"],
                name="psa_sync_log_idempotent",
            ),
        ]
        indexes = [
            models.Index(fields=["created_at"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.direction} {self.action} ({self.status})"
