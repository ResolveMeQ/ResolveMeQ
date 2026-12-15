# Generated manually for NinjaOne PSA adapter ship.

from django.db import migrations, models

import base.encrypted_fields


class Migration(migrations.Migration):

    dependencies = [
        ("psa", "0002_autotask_provider_label"),
    ]

    operations = [
        migrations.AlterField(
            model_name="psaconnection",
            name="api_host",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "CW: api-na.myconnectwise.net — AT: webservicesN.autotask.net (optional) — "
                    "NinjaOne: app.ninjaone.com / eu.ninjarmm.com."
                ),
                max_length=255,
            ),
        ),
        migrations.AlterField(
            model_name="psaconnection",
            name="client_id",
            field=base.encrypted_fields.EncryptedTextField(
                blank=True,
                default="",
                help_text=(
                    "CW: Developer Network clientId — AT: ApiIntegrationCode — "
                    "NinjaOne: OAuth client_id."
                ),
            ),
        ),
        migrations.AlterField(
            model_name="psaconnection",
            name="company_id",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "ConnectWise company identifier used in Basic auth "
                    "(unused for Autotask / NinjaOne)."
                ),
                max_length=64,
            ),
        ),
        migrations.AlterField(
            model_name="psaconnection",
            name="default_board_id",
            field=models.CharField(
                blank=True,
                default="",
                help_text="CW: board ID — AT: queue ID — NinjaOne: ticketFormId.",
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="psaconnection",
            name="provider",
            field=models.CharField(
                choices=[
                    ("connectwise", "ConnectWise Manage"),
                    ("autotask", "Autotask"),
                    ("halopsa", "HaloPSA (unimplemented)"),
                    ("ninjaone", "NinjaOne"),
                ],
                db_index=True,
                default="connectwise",
                max_length=32,
            ),
        ),
    ]
