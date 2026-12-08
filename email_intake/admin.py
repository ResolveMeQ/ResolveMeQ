from django.contrib import admin

from email_intake.models import InboundEmailMessage, TeamEmailInbox


@admin.register(TeamEmailInbox)
class TeamEmailInboxAdmin(admin.ModelAdmin):
    list_display = (
        "team",
        "inbound_local",
        "enabled",
        "sender_address",
        "require_spf_pass",
        "require_dkim_pass",
        "max_spam_score",
        "updated_at",
    )
    list_filter = ("enabled", "require_spf_pass", "require_dkim_pass")
    search_fields = ("inbound_local", "sender_address", "team__name")
    raw_id_fields = ("team",)
    readonly_fields = ("webhook_token", "created_at", "updated_at")


@admin.register(InboundEmailMessage)
class InboundEmailMessageAdmin(admin.ModelAdmin):
    list_display = (
        "provider",
        "provider_message_id",
        "from_address",
        "subject",
        "disposition",
        "ticket",
        "created_at",
    )
    list_filter = ("provider", "disposition")
    search_fields = ("provider_message_id", "from_address", "subject")
    raw_id_fields = ("team", "ticket")
    readonly_fields = ("created_at",)
