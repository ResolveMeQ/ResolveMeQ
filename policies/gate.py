"""Autonomous execution gate — Django policy decides; the agent never bypasses this."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count
from django.utils import timezone

from policies.capabilities import provider_supports, unsupported_reason
from policies.identity import privileged_target, recent_passed_evidence
from policies.models import (
    CONNECTOR_TO_POLICY_ACTION,
    ActionPolicy,
    ActionType,
    PolicyExecution,
    PolicyMode,
    TeamAutonomySettings,
)

logger = logging.getLogger(__name__)


@dataclass
class GateDecision:
    allowed: bool
    reason: str
    mode: str = PolicyMode.SUPERVISED
    policy: Optional[ActionPolicy] = None
    requires_human_confirm: bool = True
    evidence_required: bool = True
    evidence: Any = None
    details: Dict[str, Any] = field(default_factory=dict)


def global_kill_switch_on() -> bool:
    return bool(getattr(settings, "AUTONOMY_GLOBAL_KILL_SWITCH", False))


def get_or_create_team_settings(team) -> TeamAutonomySettings:
    settings_obj, _ = TeamAutonomySettings.objects.get_or_create(team=team)
    return settings_obj


def ensure_default_policies(team) -> List[ActionPolicy]:
    created = []
    for action in ActionType:
        obj, was_created = ActionPolicy.objects.get_or_create(
            team=team,
            action_type=action.value,
            defaults={"mode": PolicyMode.SUPERVISED},
        )
        if was_created:
            created.append(obj)
    return created


def get_policy(team, action_type: str) -> ActionPolicy:
    ensure_default_policies(team)
    return ActionPolicy.objects.get(team=team, action_type=action_type)


def policy_action_from_connector_action(connector_action: str) -> Optional[str]:
    return CONNECTOR_TO_POLICY_ACTION.get((connector_action or "").strip())


def _within_business_hours(now=None) -> bool:
    now = now or timezone.now()
    # Default: Mon–Fri 09:00–17:00 in settings timezone
    tz_name = getattr(settings, "AUTONOMY_BUSINESS_TZ", None) or str(timezone.get_current_timezone())
    try:
        local = now.astimezone(ZoneInfo(tz_name))
    except Exception:
        local = timezone.localtime(now)
    if local.weekday() >= 5:
        return False
    start = time(9, 0)
    end = time(17, 0)
    return start <= local.time() <= end


def _rate_exceeded(policy: ActionPolicy, team_id) -> Optional[str]:
    now = timezone.now()
    hour_ago = now - timedelta(hours=1)
    day_ago = now - timedelta(days=1)
    base = PolicyExecution.objects.filter(
        team_id=team_id,
        action_type=policy.action_type,
        status__in=("success", "postcheck_failed", "rolled_back", "failed"),
    )
    if base.filter(created_at__gte=hour_ago).count() >= policy.max_per_hour:
        return "max_per_hour_exceeded"
    if base.filter(created_at__gte=day_ago).count() >= policy.max_per_day:
        return "max_per_day_exceeded"
    return None


def evaluate_execution(
    *,
    team,
    connector: str,
    connector_action: str,
    target_account: str,
    user=None,
    ticket=None,
    confirm: bool = False,
    autonomous_intent: bool = False,
) -> GateDecision:
    """
    Decide whether a directory write may proceed.

    - Agent recommendations never set autonomous_intent by themselves.
    - Supervised mode always requires confirm=True from a human caller.
    - Autonomous mode still requires identity verification evidence.
    """
    if team is None:
        return GateDecision(False, "team_required")

    if global_kill_switch_on():
        return GateDecision(False, "global_kill_switch")

    team_settings = get_or_create_team_settings(team)
    if team_settings.kill_switch:
        return GateDecision(False, "team_kill_switch")

    action_type = policy_action_from_connector_action(connector_action)
    if not action_type:
        return GateDecision(
            False,
            "unknown_action_mapping",
            details={"connector_action": connector_action},
        )

    if not provider_supports(connector, action_type):
        return GateDecision(
            False,
            "unsupported_provider_action",
            details={"message": unsupported_reason(connector, action_type)},
        )

    policy = get_policy(team, action_type)
    if policy.mode == PolicyMode.OFF:
        return GateDecision(False, "policy_off", mode=policy.mode, policy=policy)

    allowed_providers = policy.allowed_providers or []
    if allowed_providers and connector not in allowed_providers:
        return GateDecision(
            False,
            "provider_not_allowed",
            mode=policy.mode,
            policy=policy,
            details={"allowed_providers": allowed_providers},
        )

    if policy.business_hours_only and not _within_business_hours():
        return GateDecision(False, "outside_business_hours", mode=policy.mode, policy=policy)

    rate = _rate_exceeded(policy, team.id)
    if rate:
        return GateDecision(False, rate, mode=policy.mode, policy=policy)

    is_privileged = privileged_target(target_account, policy)
    if is_privileged and policy.privileged_requires_human and autonomous_intent:
        return GateDecision(
            False,
            "privileged_target_requires_human",
            mode=policy.mode,
            policy=policy,
            requires_human_confirm=True,
        )

    evidence = recent_passed_evidence(
        team_id=team.id,
        action_type=action_type,
        target_account=target_account,
    )

    if policy.mode == PolicyMode.SUPERVISED:
        if not confirm:
            return GateDecision(
                False,
                "supervised_confirm_required",
                mode=policy.mode,
                policy=policy,
                requires_human_confirm=True,
                evidence=evidence,
            )
        if not evidence:
            return GateDecision(
                False,
                "identity_verification_required",
                mode=policy.mode,
                policy=policy,
                requires_human_confirm=True,
                evidence_required=True,
            )
        return GateDecision(
            True,
            "supervised_ok",
            mode=policy.mode,
            policy=policy,
            requires_human_confirm=True,
            evidence=evidence,
            evidence_required=True,
        )

    # AUTONOMOUS
    if not evidence:
        return GateDecision(
            False,
            "identity_verification_required",
            mode=policy.mode,
            policy=policy,
            evidence_required=True,
        )
    if is_privileged and policy.privileged_requires_human and not confirm:
        return GateDecision(
            False,
            "privileged_target_requires_human",
            mode=policy.mode,
            policy=policy,
            requires_human_confirm=True,
            evidence=evidence,
        )
    return GateDecision(
        True,
        "autonomous_ok",
        mode=policy.mode,
        policy=policy,
        requires_human_confirm=False,
        evidence=evidence,
        evidence_required=True,
    )


def record_execution(
    *,
    team,
    policy: Optional[ActionPolicy],
    action_type: str,
    mode: str,
    connector: str,
    target_account: str,
    status: str,
    message: str = "",
    detail: Optional[dict] = None,
    evidence=None,
    ticket=None,
    workflow_step_id=None,
    executed_by=None,
    supervised: bool = True,
) -> PolicyExecution:
    return PolicyExecution.objects.create(
        team=team,
        policy=policy,
        action_type=action_type,
        mode_at_execution=mode,
        connector=connector or "",
        target_account=(target_account or "").strip().lower(),
        status=status,
        supervised=supervised,
        evidence=evidence,
        ticket=ticket,
        workflow_step_id=workflow_step_id,
        message=(message or "")[:2000],
        detail=detail or {},
        executed_by=executed_by,
    )
