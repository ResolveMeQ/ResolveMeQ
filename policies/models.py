"""Customer-controlled autonomy policies for directory / identity actions."""

from __future__ import annotations

import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class ActionType(models.TextChoices):
    PASSWORD_RESET = "password_reset", "Password reset"
    MFA_RESET = "mfa_reset", "MFA reset"
    ACCOUNT_UNLOCK = "account_unlock", "Account unlock"
    USER_ONBOARD = "user_onboard", "User onboard"
    USER_OFFBOARD = "user_offboard", "User offboard"
    GROUP_ADD = "group_add", "Group add"
    GROUP_REMOVE = "group_remove", "Group remove"
    LICENSE_ASSIGN = "license_assign", "License assign"
    LICENSE_REVOKE = "license_revoke", "License revoke"


class PolicyMode(models.TextChoices):
    OFF = "off", "Off"
    SUPERVISED = "supervised", "Supervised"
    AUTONOMOUS = "autonomous", "Autonomous"


class VerificationMethod(models.TextChoices):
    CHANNEL_CHALLENGE = "channel_challenge", "In-channel challenge"
    MANAGER_APPROVAL = "manager_approval", "Manager approval"
    SECONDARY_OTP = "secondary_otp", "Secondary contact OTP"


# Map policy action types → connector action names used by integrations.connectors.*
CONNECTOR_ACTION_MAP = {
    ActionType.PASSWORD_RESET: "reset_password",
    ActionType.MFA_RESET: "mfa_reset",
    ActionType.ACCOUNT_UNLOCK: "account_unlock",
    ActionType.USER_ONBOARD: "create_user",
    ActionType.USER_OFFBOARD: "deactivate_user",
    ActionType.GROUP_ADD: "add_to_group",
    ActionType.GROUP_REMOVE: "remove_from_group",
    ActionType.LICENSE_ASSIGN: "assign_license",
    ActionType.LICENSE_REVOKE: "revoke_license",
}

CONNECTOR_TO_POLICY_ACTION = {v: k for k, v in CONNECTOR_ACTION_MAP.items()}


class TeamAutonomySettings(models.Model):
    """Per-team kill switch and earned-autonomy thresholds."""

    team = models.OneToOneField(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="autonomy_settings",
    )
    kill_switch = models.BooleanField(
        default=False,
        help_text="When true, all autonomous directory executions for this team are blocked.",
    )
    min_sample_size = models.PositiveIntegerField(default=20)
    observation_window_days = models.PositiveIntegerField(default=30)
    eligibility_success_rate = models.FloatField(
        default=0.98,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
    )
    failure_demote_rate = models.FloatField(
        default=0.05,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Rolling failure rate that triggers auto-demotion to supervised.",
    )
    failure_demote_window = models.PositiveIntegerField(
        default=20,
        help_text="Minimum recent executions in the rolling window for demotion checks.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"AutonomySettings team={self.team_id} kill={self.kill_switch}"


class ActionPolicy(models.Model):
    """Per-team, per-action autonomy policy."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="action_policies",
    )
    action_type = models.CharField(max_length=32, choices=ActionType.choices, db_index=True)
    mode = models.CharField(
        max_length=16,
        choices=PolicyMode.choices,
        default=PolicyMode.SUPERVISED,
        db_index=True,
    )

    max_per_hour = models.PositiveIntegerField(default=10)
    max_per_day = models.PositiveIntegerField(default=50)
    allowed_providers = models.JSONField(
        default=list,
        blank=True,
        help_text="Empty = all configured providers. Else subset of okta|microsoft365|google_workspace.",
    )
    allowed_groups = models.JSONField(default=list, blank=True)
    excluded_accounts = models.JSONField(
        default=list,
        blank=True,
        help_text="Emails that must never be targeted autonomously.",
    )
    excluded_groups = models.JSONField(
        default=list,
        blank=True,
        help_text="Group names/ids treated as privileged (admins, executives).",
    )
    business_hours_only = models.BooleanField(default=False)
    required_verification_methods = models.JSONField(
        default=list,
        blank=True,
        help_text="List of VerificationMethod values; empty defaults to channel_challenge.",
    )
    privileged_requires_human = models.BooleanField(default=True)

    demoted_at = models.DateTimeField(null=True, blank=True)
    demotion_reason = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_action_policies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "action_type"],
                name="uniq_team_action_policy",
            )
        ]
        indexes = [
            models.Index(fields=["team", "mode"]),
        ]

    def __str__(self):
        return f"{self.action_type}@{self.team_id}={self.mode}"

    def effective_verification_methods(self):
        methods = self.required_verification_methods or []
        if not methods:
            return [VerificationMethod.CHANNEL_CHALLENGE]
        return methods


class IdentityVerificationEvidence(models.Model):
    """Immutable evidence that a person was verified before a directory action."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="identity_verifications",
    )
    ticket = models.ForeignKey(
        "tickets.Ticket",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_verifications",
    )
    resolution_event = models.ForeignKey(
        "tickets.ResolutionEvent",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_verifications",
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_verifications_requested",
    )
    verified_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_verifications_as_subject",
    )
    target_account = models.CharField(max_length=320, db_index=True)
    action_type = models.CharField(max_length=32, choices=ActionType.choices)
    method = models.CharField(max_length=32, choices=VerificationMethod.choices)
    result = models.CharField(
        max_length=16,
        choices=[
            ("passed", "Passed"),
            ("failed", "Failed"),
            ("expired", "Expired"),
            ("pending", "Pending"),
        ],
        default="pending",
        db_index=True,
    )
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_verifications_approved",
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["team", "action_type", "created_at"]),
            models.Index(fields=["target_account", "created_at"]),
        ]

    def __str__(self):
        return f"{self.method} {self.result} {self.target_account}"


class VerificationChallenge(models.Model):
    """One-time challenge (channel button token or secondary OTP). Codes are hashed."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    evidence = models.ForeignKey(
        IdentityVerificationEvidence,
        on_delete=models.CASCADE,
        related_name="challenges",
    )
    method = models.CharField(max_length=32, choices=VerificationMethod.choices)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["expires_at", "consumed_at"])]

    @property
    def is_usable(self) -> bool:
        if self.consumed_at is not None:
            return False
        return timezone.now() < self.expires_at


class PolicyExecution(models.Model):
    """Append-friendly log of gated directory executions for earned autonomy + demotion."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        "base.Team",
        on_delete=models.CASCADE,
        related_name="policy_executions",
    )
    policy = models.ForeignKey(
        ActionPolicy,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="executions",
    )
    action_type = models.CharField(max_length=32, choices=ActionType.choices, db_index=True)
    mode_at_execution = models.CharField(max_length=16, choices=PolicyMode.choices)
    connector = models.CharField(max_length=32, blank=True, default="")
    target_account = models.CharField(max_length=320)
    status = models.CharField(
        max_length=24,
        choices=[
            ("success", "Success"),
            ("failed", "Failed"),
            ("blocked", "Blocked"),
            ("postcheck_failed", "Post-check failed"),
            ("rolled_back", "Rolled back"),
        ],
        db_index=True,
    )
    supervised = models.BooleanField(default=True)
    evidence = models.ForeignKey(
        IdentityVerificationEvidence,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="executions",
    )
    ticket = models.ForeignKey(
        "tickets.Ticket",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="policy_executions",
    )
    workflow_step_id = models.IntegerField(null=True, blank=True)
    message = models.TextField(blank=True, default="")
    detail = models.JSONField(default=dict, blank=True)
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="policy_executions",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["team", "action_type", "created_at"]),
            models.Index(fields=["status", "created_at"]),
        ]
