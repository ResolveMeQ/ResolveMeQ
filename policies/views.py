"""API for ActionPolicy management, identity verification, and autonomy metrics."""

from __future__ import annotations

import logging

from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from base.team_permissions import user_can_manage_integrations, user_is_team_owner
from policies.capabilities import capability_matrix, capability_notes
from policies.earned_autonomy import compute_action_performance, team_performance_report
from policies.gate import (
    ensure_default_policies,
    get_or_create_team_settings,
    global_kill_switch_on,
)
from policies.identity import consume_challenge, start_channel_challenge
from policies.models import ActionPolicy, ActionType, PolicyMode
from tickets.scoping import active_team_id_for_user, explicit_team_id_from_request, user_belongs_to_team

logger = logging.getLogger(__name__)


def _active_team(user, request=None):
    """Workspace for this call.

    An explicit team_id is used only when the user owns or belongs to that team.
    Returns the string "forbidden" when the id is present and the user is not a member.
    """
    from base.models import Team

    if request is not None:
        requested = explicit_team_id_from_request(request)
        if requested:
            if not user_belongs_to_team(user, requested):
                return "forbidden"
            return Team.objects.filter(pk=requested).first()
    tid = active_team_id_for_user(user)
    if not tid:
        return None
    return Team.objects.filter(pk=tid).first()


def _team_or_response(user, request):
    team = _active_team(user, request)
    if team == "forbidden":
        return None, Response({"error": "You are not a member of this workspace."}, status=403)
    if not team:
        return None, Response({"error": "No active team."}, status=400)
    return team, None


def _policy_to_dict(p: ActionPolicy) -> dict:
    return {
        "id": str(p.id),
        "action_type": p.action_type,
        "mode": p.mode,
        "max_per_hour": p.max_per_hour,
        "max_per_day": p.max_per_day,
        "allowed_providers": p.allowed_providers or [],
        "allowed_groups": p.allowed_groups or [],
        "excluded_accounts": p.excluded_accounts or [],
        "excluded_groups": p.excluded_groups or [],
        "business_hours_only": p.business_hours_only,
        "required_verification_methods": p.effective_verification_methods(),
        "privileged_requires_human": p.privileged_requires_human,
        "demoted_at": p.demoted_at.isoformat() if p.demoted_at else None,
        "demotion_reason": p.demotion_reason or "",
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def capabilities(request):
    return Response({
        "providers": capability_matrix(),
        "notes": capability_notes(),
        "action_types": [{"value": a.value, "label": a.label} for a in ActionType],
        "modes": [{"value": m.value, "label": m.label} for m in PolicyMode],
        "global_kill_switch": global_kill_switch_on(),
    })


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def team_autonomy_settings(request):
    team, err = _team_or_response(request.user, request)
    if err:
        return err
    settings_obj = get_or_create_team_settings(team)
    if request.method == "GET":
        return Response({
            "team_id": str(team.id),
            "kill_switch": settings_obj.kill_switch,
            "global_kill_switch": global_kill_switch_on(),
            "min_sample_size": settings_obj.min_sample_size,
            "observation_window_days": settings_obj.observation_window_days,
            "eligibility_success_rate": settings_obj.eligibility_success_rate,
            "failure_demote_rate": settings_obj.failure_demote_rate,
            "failure_demote_window": settings_obj.failure_demote_window,
        })
    if not (user_is_team_owner(request.user, team) or user_can_manage_integrations(request.user, team)):
        return Response({"error": "Only owners or integration admins can change autonomy settings."}, status=403)
    if "kill_switch" in request.data:
        settings_obj.kill_switch = bool(request.data.get("kill_switch"))
    for field in (
        "min_sample_size",
        "observation_window_days",
        "failure_demote_window",
    ):
        if field in request.data:
            setattr(settings_obj, field, int(request.data[field]))
    for field in ("eligibility_success_rate", "failure_demote_rate"):
        if field in request.data:
            setattr(settings_obj, field, float(request.data[field]))
    settings_obj.save()
    return Response({"ok": True, "kill_switch": settings_obj.kill_switch})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_policies(request):
    team, err = _team_or_response(request.user, request)
    if err:
        return err
    ensure_default_policies(team)
    policies = ActionPolicy.objects.filter(team=team).order_by("action_type")
    return Response({
        "team_id": str(team.id),
        "policies": [_policy_to_dict(p) for p in policies],
        "performance": team_performance_report(team),
    })


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_policy(request, policy_id):
    team, err = _team_or_response(request.user, request)
    if err:
        return err
    if not (user_is_team_owner(request.user, team) or user_can_manage_integrations(request.user, team)):
        return Response({"error": "Only owners or integration admins can update policies."}, status=403)
    policy = get_object_or_404(ActionPolicy, pk=policy_id, team=team)
    data = request.data or {}

    if "mode" in data:
        mode = (data.get("mode") or "").strip().lower()
        if mode not in {m.value for m in PolicyMode}:
            return Response({"error": f"Invalid mode: {mode}"}, status=400)
        if mode == PolicyMode.AUTONOMOUS and policy.mode != PolicyMode.AUTONOMOUS:
            performance = compute_action_performance(team, policy.action_type)
            if not performance["eligible_for_autonomous"]:
                return Response(
                    {
                        "error": (
                            "This action is not eligible for autonomous mode yet. "
                            "It needs enough successful runs in the observation window."
                        ),
                    },
                    status=400,
                )
        # Never auto-promote; explicit owner/admin change only (this endpoint).
        policy.mode = mode
        if mode == PolicyMode.AUTONOMOUS:
            policy.demoted_at = None
            policy.demotion_reason = ""
    for field in ("max_per_hour", "max_per_day"):
        if field in data:
            setattr(policy, field, int(data[field]))
    for field in (
        "allowed_providers",
        "allowed_groups",
        "excluded_accounts",
        "excluded_groups",
        "required_verification_methods",
    ):
        if field in data and isinstance(data[field], list):
            setattr(policy, field, data[field])
    if "business_hours_only" in data:
        policy.business_hours_only = bool(data["business_hours_only"])
    if "privileged_requires_human" in data:
        policy.privileged_requires_human = bool(data["privileged_requires_human"])
    policy.updated_by = request.user
    policy.save()
    return Response(_policy_to_dict(policy))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def demote_policy(request, policy_id):
    """One-click demotion back to supervised."""
    team, err = _team_or_response(request.user, request)
    if err:
        return err
    if not (user_is_team_owner(request.user, team) or user_can_manage_integrations(request.user, team)):
        return Response({"error": "Forbidden"}, status=403)
    policy = get_object_or_404(ActionPolicy, pk=policy_id, team=team)
    policy.mode = PolicyMode.SUPERVISED
    from django.utils import timezone

    policy.demoted_at = timezone.now()
    policy.demotion_reason = "Manual demotion by administrator."
    policy.updated_by = request.user
    policy.save()
    return Response(_policy_to_dict(policy))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def start_verification(request):
    """
    Start an in-channel / web identity challenge before a directory action.
    Returns challenge_id; one-time code is returned once for the authenticated session.
    """
    team, err = _team_or_response(request.user, request)
    if err:
        return err
    action_type = (request.data.get("action_type") or "").strip()
    target_account = (request.data.get("target_account") or "").strip().lower()
    if action_type not in {a.value for a in ActionType}:
        return Response({"error": "Invalid action_type"}, status=400)
    if not target_account or "@" not in target_account:
        return Response({"error": "target_account email required"}, status=400)

    ticket = None
    ticket_id = request.data.get("ticket_id")
    if ticket_id:
        from tickets.models import Ticket
        from tickets.scoping import user_can_access_ticket

        ticket = Ticket.objects.filter(pk=ticket_id).first()
        if ticket and not user_can_access_ticket(request.user, ticket):
            return Response({"error": "Cannot access ticket"}, status=403)

    evidence, challenge, code = start_channel_challenge(
        team=team,
        action_type=action_type,
        target_account=target_account,
        requester=request.user,
        ticket=ticket,
    )
    # Deliver code once to the authenticated verifier (session possession).
    # Do not log the plaintext code.
    return Response({
        "evidence_id": str(evidence.id),
        "challenge_id": str(challenge.id),
        "expires_at": challenge.expires_at.isoformat(),
        "one_time_code": code,
        "delivery": "returned_once_to_authenticated_session",
        "note": "Distinguish session auth from person verification; complete with POST /verify/complete/.",
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def complete_verification(request):
    challenge_id = request.data.get("challenge_id")
    code = request.data.get("code") or ""
    if not challenge_id:
        return Response({"error": "challenge_id required"}, status=400)
    ok, reason, evidence = consume_challenge(challenge_id, code)
    if not ok:
        return Response({"ok": False, "reason": reason}, status=400)
    return Response({
        "ok": True,
        "reason": reason,
        "evidence_id": str(evidence.id),
        "target_account": evidence.target_account,
        "action_type": evidence.action_type,
        "completed_at": evidence.completed_at.isoformat() if evidence.completed_at else None,
    })
