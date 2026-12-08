"""Permissions for compliance audit log access."""

from base.team_permissions import user_can_view_audit_log
from tickets.scoping import active_team_id_for_user

from monitoring.models import ComplianceAuditEvent


def user_can_view_audit(user) -> bool:
    return user_can_view_audit_log(user)


def audit_queryset_for_user(user, team_id=None):
    if not user or not user.is_authenticated:
        return ComplianceAuditEvent.objects.none()
    if team_id:
        from base.models import Team
        from tickets.scoping import user_belongs_to_team

        team = Team.objects.filter(pk=team_id).first()
        if not team or not user_belongs_to_team(user, team_id):
            return ComplianceAuditEvent.objects.none()
        if not user_can_view_audit_log(user, team):
            return ComplianceAuditEvent.objects.none()
        return ComplianceAuditEvent.objects.filter(team_id=team_id)
    if getattr(user, "is_staff", False):
        return ComplianceAuditEvent.objects.all()
    tid = active_team_id_for_user(user)
    if not tid:
        return ComplianceAuditEvent.objects.none()
    if not user_can_view_audit_log(user):
        return ComplianceAuditEvent.objects.none()
    return ComplianceAuditEvent.objects.filter(team_id=tid)
