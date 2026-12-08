from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("monitoring", "0004_alter_complianceauditevent_event_type"),
    ]

    operations = [
        migrations.AlterField(
            model_name="complianceauditevent",
            name="event_type",
            field=models.CharField(
                choices=[
                    ("ticket.created", "Ticket created"),
                    ("ticket.escalated", "Ticket escalated"),
                    ("ticket.resolved", "Ticket resolved"),
                    ("workflow.step.completed", "Workflow step completed"),
                    ("workflow.autostarted_by_agent", "Workflow auto-started (no rule matched)"),
                    ("rule.executed", "Rule executed"),
                    ("rule.created", "Rule created"),
                    ("rule.updated", "Rule updated"),
                    ("rule.deleted", "Rule deleted"),
                    ("msp.enabled", "MSP mode enabled"),
                    ("msp.client_created", "MSP client created"),
                    ("workspace.admin.granted", "Workspace admin granted"),
                    ("workspace.admin.revoked", "Workspace admin revoked"),
                    ("workspace.permissions.updated", "Workspace permissions updated"),
                    ("audit.exported", "Audit log exported"),
                    ("security.channel_action_denied", "Channel action denied"),
                ],
                max_length=64,
            ),
        ),
    ]
