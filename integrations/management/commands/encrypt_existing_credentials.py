"""
Backfill: encrypt credential fields that were written before
ENABLE_FIELD_ENCRYPTION was turned on (or before this feature existed).

Never runs automatically (not a data migration) -- deliberately a manual,
one-off command. Safe to run more than once: already-encrypted Fernet tokens
are skipped (never double-encrypted).

Usage:
    python manage.py encrypt_existing_credentials --dry-run
    python manage.py encrypt_existing_credentials

Back up the database before running against staging/production. Back up
FIELD_ENCRYPTION_KEY separately — losing it makes encrypted credentials
unrecoverable.
"""

import logging

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection

from integrations.models import (
    GoogleWorkspaceInstallation,
    JiraInstallation,
    Microsoft365Installation,
    OktaInstallation,
    SlackToken,
    WebhookDelivery,
    WebhookEndpoint,
)

logger = logging.getLogger(__name__)

# (model, [encrypted field names])
TARGETS = [
    (SlackToken, ["access_token"]),
    (WebhookEndpoint, ["secret"]),
    (WebhookDelivery, ["secret"]),
    (OktaInstallation, ["access_token", "refresh_token"]),
    (GoogleWorkspaceInstallation, ["access_token", "refresh_token"]),
    (Microsoft365Installation, ["access_token", "refresh_token"]),
    (JiraInstallation, ["api_token"]),
]


def looks_like_fernet_token(value: str) -> bool:
    """Fernet tokens are url-safe base64 and typically start with gAAAAA."""
    if not value or not isinstance(value, str):
        return False
    if not value.startswith("gAAAAA"):
        return False
    if len(value) < 80:
        return False
    # Prefer decrypt-with-current-key when available.
    try:
        from base.encrypted_fields import _get_fernet

        fernet = _get_fernet()
        if fernet is not None:
            fernet.decrypt(value.encode())
            return True
    except Exception:
        # Looks like Fernet but wrong/missing key — still skip to avoid double-encrypt.
        return True
    return True


def _raw_column_value(model, pk, field_name: str):
    """Read the on-disk column value, bypassing EncryptedTextField.from_db_value."""
    table = connection.ops.quote_name(model._meta.db_table)
    col = connection.ops.quote_name(model._meta.get_field(field_name).column)
    pk_col = connection.ops.quote_name(model._meta.pk.column)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {col} FROM {table} WHERE {pk_col} = %s",
            [pk],
        )
        row = cursor.fetchone()
    return row[0] if row else None


class Command(BaseCommand):
    help = "Encrypt integration credential fields with the current FIELD_ENCRYPTION_KEY."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report how many rows would be touched per model/field without writing anything.",
        )

    def handle(self, *args, **options):
        if not getattr(settings, "ENABLE_FIELD_ENCRYPTION", False) or not getattr(settings, "FIELD_ENCRYPTION_KEY", ""):
            self.stdout.write(self.style.WARNING(
                "ENABLE_FIELD_ENCRYPTION and/or FIELD_ENCRYPTION_KEY are not set -- "
                "nothing would actually be encrypted. Set both, then re-run."
            ))
            return

        dry_run = options["dry_run"]
        total_processed = 0
        total_skipped = 0
        total_errors = 0

        for model, fields in TARGETS:
            for field in fields:
                qs = model.objects.exclude(**{field: ""}).exclude(**{f"{field}__isnull": True})
                count = qs.count()
                if count == 0:
                    continue
                label = f"{model.__name__}.{field}"
                processed = 0
                skipped = 0
                errors = 0

                for obj in qs.iterator():
                    try:
                        # Attribute access decrypts when already encrypted with this key,
                        # or returns plaintext / undecryptable raw value.
                        current = getattr(obj, field) or ""
                        # values()/values_list() still run from_db_value — use raw SQL.
                        raw = _raw_column_value(model, obj.pk, field)
                        if raw and looks_like_fernet_token(raw):
                            skipped += 1
                            continue
                        if dry_run:
                            processed += 1
                            continue
                        setattr(obj, field, current)
                        obj.save(update_fields=[field])
                        stored = _raw_column_value(model, obj.pk, field)
                        if stored and looks_like_fernet_token(stored):
                            processed += 1
                        else:
                            errors += 1
                            logger.warning(
                                "Encrypt did not produce Fernet token for %s pk=%s",
                                label,
                                obj.pk,
                            )
                    except Exception as exc:
                        errors += 1
                        logger.warning("Could not encrypt %s pk=%s: %s", label, obj.pk, exc)

                if dry_run:
                    self.stdout.write(
                        f"[dry-run] {label}: {processed} to encrypt, {skipped} already encrypted "
                        f"(of {count} non-empty)."
                    )
                else:
                    self.stdout.write(self.style.SUCCESS(
                        f"{label}: processed={processed} skipped={skipped} failed={errors} "
                        f"(of {count} non-empty)."
                    ))
                total_processed += processed
                total_skipped += skipped
                total_errors += errors

        if dry_run:
            self.stdout.write(self.style.SUCCESS(
                f"Dry run complete. would_encrypt={total_processed} skipped={total_skipped}."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"Done. processed={total_processed} skipped={total_skipped} failed={total_errors}."
            ))
