from django.contrib import admin

from psa.models import PSACompanyMapping, PSAConnection, PSAStatusMapping, PSASyncLog


def _masked(value) -> str:
    return "•" * 12 if value else "—"


@admin.register(PSAConnection)
class PSAConnectionAdmin(admin.ModelAdmin):
    list_display = (
        "provider",
        "resolvemeq_team",
        "api_host",
        "company_id",
        "is_active",
        "failure_count",
        "updated_at",
    )
    list_filter = ("provider", "is_active")
    search_fields = ("company_id", "api_host", "resolvemeq_team__name")
    raw_id_fields = ("resolvemeq_team", "installed_by")
    readonly_fields = (
        "created_at",
        "updated_at",
        "webhook_secret",
        "public_key_display",
        "private_key_display",
        "client_id_display",
    )
    exclude = ("public_key", "private_key", "client_id")

    @admin.display(description="Public key")
    def public_key_display(self, obj):
        return _masked(obj.public_key)

    @admin.display(description="Private key")
    def private_key_display(self, obj):
        return _masked(obj.private_key)

    @admin.display(description="Client ID")
    def client_id_display(self, obj):
        return _masked(obj.client_id)


@admin.register(PSACompanyMapping)
class PSACompanyMappingAdmin(admin.ModelAdmin):
    list_display = ("connection", "client_team", "psa_company_id", "psa_company_name")
    raw_id_fields = ("connection", "client_team")


@admin.register(PSAStatusMapping)
class PSAStatusMappingAdmin(admin.ModelAdmin):
    list_display = ("connection", "resolvemeq_status", "psa_status_id", "psa_status_name")
    raw_id_fields = ("connection",)


@admin.register(PSASyncLog)
class PSASyncLogAdmin(admin.ModelAdmin):
    list_display = (
        "direction",
        "action",
        "status",
        "ticket",
        "idempotency_key",
        "created_at",
    )
    list_filter = ("direction", "status", "action")
    search_fields = ("idempotency_key", "detail")
    raw_id_fields = ("connection", "ticket")
    readonly_fields = ("created_at",)
