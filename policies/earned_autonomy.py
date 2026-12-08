"""Earned autonomy metrics and automatic demotion. Never auto-promote."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from django.db.models import Count, Q
from django.utils import timezone

from policies.gate import get_or_create_team_settings
from policies.models import ActionPolicy, PolicyExecution, PolicyMode

logger = logging.getLogger(__name__)

SUCCESS_STATUSES = ("success",)
FAILURE_STATUSES = ("failed", "postcheck_failed", "rolled_back")


def compute_action_performance(team, action_type: str) -> Dict[str, Any]:
    settings = get_or_create_team_settings(team)
    since = timezone.now() - timedelta(days=settings.observation_window_days)
    qs = PolicyExecution.objects.filter(
        team=team,
        action_type=action_type,
        created_at__gte=since,
        status__in=SUCCESS_STATUSES + FAILURE_STATUSES,
    )
    total = qs.count()
    success = qs.filter(status__in=SUCCESS_STATUSES).count()
    rate = (success / total) if total else None
    eligible = (
        total >= settings.min_sample_size
        and rate is not None
        and rate >= settings.eligibility_success_rate
    )
    policy = ActionPolicy.objects.filter(team=team, action_type=action_type).first()
    return {
        "action_type": action_type,
        "sample_size": total,
        "success_count": success,
        "success_rate": round(rate, 4) if rate is not None else None,
        "min_sample_size": settings.min_sample_size,
        "eligibility_success_rate": settings.eligibility_success_rate,
        "observation_window_days": settings.observation_window_days,
        "eligible_for_autonomous": eligible,
        "current_mode": policy.mode if policy else None,
        "note": "Never auto-promoted; owner must explicitly set mode=autonomous.",
    }


def team_performance_report(team) -> Dict[str, Any]:
    from policies.models import ActionType
    from policies.gate import ensure_default_policies

    ensure_default_policies(team)
    settings = get_or_create_team_settings(team)
    return {
        "team_id": str(team.id),
        "kill_switch": settings.kill_switch,
        "actions": [compute_action_performance(team, a.value) for a in ActionType],
    }


def maybe_demote_policy(policy: ActionPolicy) -> Optional[str]:
    """
    If recent failure rate exceeds threshold, demote autonomous → supervised.
    Returns demotion reason or None.
    """
    if policy.mode != PolicyMode.AUTONOMOUS:
        return None
    settings = get_or_create_team_settings(policy.team)
    window = settings.failure_demote_window
    recent = list(
        PolicyExecution.objects.filter(
            team=policy.team,
            action_type=policy.action_type,
            status__in=SUCCESS_STATUSES + FAILURE_STATUSES,
        )
        .order_by("-created_at")[:window]
        .values_list("status", flat=True)
    )
    if len(recent) < window:
        return None
    failures = sum(1 for s in recent if s in FAILURE_STATUSES)
    rate = failures / len(recent)
    if rate < settings.failure_demote_rate:
        return None

    reason = (
        f"Auto-demoted: failure rate {rate:.1%} over last {len(recent)} executions "
        f"exceeded threshold {settings.failure_demote_rate:.1%}."
    )
    policy.mode = PolicyMode.SUPERVISED
    policy.demoted_at = timezone.now()
    policy.demotion_reason = reason
    policy.save(update_fields=["mode", "demoted_at", "demotion_reason", "updated_at"])
    logger.warning("Policy demoted team=%s action=%s: %s", policy.team_id, policy.action_type, reason)

    try:
        from base.models import InAppNotification

        owner = policy.team.owner
        if owner:
            InAppNotification.objects.create(
                user=owner,
                type=InAppNotification.Type.WARNING,
                title=f"Autonomy demoted: {policy.action_type}",
                message=reason,
            )
    except Exception as exc:
        logger.warning("Failed to notify owner of demotion: %s", exc)

    return reason


def sweep_demotions(*, limit: int = 200) -> int:
    demoted = 0
    qs = ActionPolicy.objects.filter(mode=PolicyMode.AUTONOMOUS).select_related("team")[:limit]
    for policy in qs:
        if maybe_demote_policy(policy):
            demoted += 1
    return demoted
