from django.contrib import admin

from policies.models import (
    ActionPolicy,
    IdentityVerificationEvidence,
    PolicyExecution,
    TeamAutonomySettings,
    VerificationChallenge,
)


@admin.register(ActionPolicy)
class ActionPolicyAdmin(admin.ModelAdmin):
    list_display = ("team", "action_type", "mode", "updated_at", "demoted_at")
    list_filter = ("mode", "action_type")
    search_fields = ("team__name",)


@admin.register(TeamAutonomySettings)
class TeamAutonomySettingsAdmin(admin.ModelAdmin):
    list_display = ("team", "kill_switch", "min_sample_size", "updated_at")


@admin.register(IdentityVerificationEvidence)
class IdentityVerificationEvidenceAdmin(admin.ModelAdmin):
    list_display = ("target_account", "action_type", "method", "result", "created_at")
    list_filter = ("result", "method", "action_type")
    readonly_fields = ("id", "created_at", "completed_at")


@admin.register(VerificationChallenge)
class VerificationChallengeAdmin(admin.ModelAdmin):
    list_display = ("id", "method", "expires_at", "consumed_at")
    readonly_fields = ("code_hash", "created_at", "consumed_at")


@admin.register(PolicyExecution)
class PolicyExecutionAdmin(admin.ModelAdmin):
    list_display = ("team", "action_type", "status", "connector", "created_at")
    list_filter = ("status", "action_type", "connector")
