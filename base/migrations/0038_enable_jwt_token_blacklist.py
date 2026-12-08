"""Ensure simplejwt token_blacklist migrations are applied with this deploy.

Reversible: empty operations; reversing only drops the dependency edge.
Tables live in rest_framework_simplejwt.token_blacklist migrations.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("base", "0037_rename_base_teamwo_team_id_6f0a8a_idx_base_teamwo_team_id_4989a6_idx"),
        ("token_blacklist", "0012_alter_outstandingtoken_user"),
    ]

    operations = []
