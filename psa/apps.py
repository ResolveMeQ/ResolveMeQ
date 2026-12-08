from django.apps import AppConfig


class PsaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "psa"
    verbose_name = "PSA integrations"

    def ready(self):
        from psa import signals  # noqa: F401
