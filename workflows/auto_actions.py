"""
Run workflow template auto_action steps against external connectors.

Write actions against Okta / Google Workspace / Microsoft 365 are gated by
policies.gate.evaluate_execution (Phase 3):

- supervised: requires explicit human confirm=true AND passed identity verification
- autonomous: requires passed identity verification, limits, kill switches off;
  privileged targets still require human confirm
- off / unsupported / kill switch: blocked

The FastAPI agent may recommend an action; it must never bypass this gate.
"""

from __future__ import annotations

import logging
from typing import Optional, Tuple

from .auto_checks import resolve_check_email

logger = logging.getLogger(__name__)


def get_auto_action_config(workflow, step) -> Optional[dict]:
    template = workflow.template
    if not template:
        return None
    steps = template.steps or []
    idx = step.order_index
    if idx < 0 or idx >= len(steps):
        return None
    cfg = steps[idx].get("auto_action")
    return cfg if isinstance(cfg, dict) else None


def _log_action(
    *,
    team_id,
    workflow,
    step,
    connector: str,
    action_type: str,
    status: str,
    message: str,
    detail: Optional[dict] = None,
    executed_by=None,
):
    from integrations.models import ConnectorActionLog

    return ConnectorActionLog.objects.create(
        team_id=team_id,
        workflow=workflow,
        workflow_step=step,
        connector=connector,
        action_type=action_type,
        status=status,
        message=message[:2000],
        detail=detail or {},
        executed_by=executed_by,
    )


def latest_action_result(step) -> Optional[dict]:
    from integrations.models import ConnectorActionLog

    log = (
        ConnectorActionLog.objects.filter(workflow_step=step)
        .order_by("-ran_at")
        .first()
    )
    if not log:
        return None
    return {
        "status": log.status,
        "message": log.message,
        "connector": log.connector,
        "action_type": log.action_type,
        "ran_at": log.ran_at,
        "executed_by": log.executed_by_id and (
            log.executed_by.get_full_name() or log.executed_by.email or log.executed_by.username
        ),
    }


def _execute_connector(connector, action_type, email, cfg, team_id, workflow, step, user):
    if connector == "okta":
        from integrations.connectors.okta import get_active_installation, run_okta_action

        installation = get_active_installation(team_id)
        if not installation:
            return False, "Connect Okta in Settings → Integrations to run this action.", None, {}
        passed, msg, detail = run_okta_action(
            installation,
            action_type,
            email=email,
            group_id=(cfg.get("group_id") or ""),
            given_name=(cfg.get("given_name") or ""),
            family_name=(cfg.get("family_name") or ""),
            display_name=(cfg.get("display_name") or ""),
        )
        secret = (detail or {}).pop("temp_password", None)
        return passed, msg, secret, detail or {}

    if connector == "google_workspace":
        from integrations.connectors.google_workspace import get_active_installation, run_google_action

        installation = get_active_installation(team_id)
        if not installation:
            return False, "Connect Google Workspace in Settings → Integrations to run this action.", None, {}
        passed, msg, detail = run_google_action(
            installation,
            action_type,
            email=email,
            group_id=(cfg.get("group_id") or ""),
            sku_id=(cfg.get("sku_id") or ""),
            given_name=(cfg.get("given_name") or ""),
            family_name=(cfg.get("family_name") or ""),
            display_name=(cfg.get("display_name") or ""),
        )
        secret = (detail or {}).pop("temp_password", None)
        return passed, msg, secret, detail or {}

    if connector == "microsoft365":
        from integrations.connectors.microsoft365 import get_active_installation, run_microsoft_action

        installation = get_active_installation(team_id)
        if not installation:
            return False, "Connect Microsoft 365 in Settings → Integrations to run this action.", None, {}
        passed, msg, detail = run_microsoft_action(
            installation,
            action_type,
            email=email,
            group_id=(cfg.get("group_id") or ""),
            sku_id=(cfg.get("sku_id") or ""),
            given_name=(cfg.get("given_name") or ""),
            family_name=(cfg.get("family_name") or ""),
            display_name=(cfg.get("display_name") or ""),
        )
        secret = (detail or {}).pop("temp_password", None)
        return passed, msg, secret, detail or {}

    return False, f"Unsupported connector: {connector}", None, {}


def run_auto_action(
    step,
    workflow,
    *,
    user,
    confirm: bool = True,
    autonomous_intent: bool = False,
) -> Tuple[bool, str, Optional[str]]:
    """
    Execute the connector write action for an active auto_action step.
    Returns (passed, message, generated_secret). generated_secret is never persisted.
    """
    from policies.earned_autonomy import maybe_demote_policy
    from policies.gate import evaluate_execution, policy_action_from_connector_action, record_execution
    from policies.postcheck import run_postcheck

    if step.step_type != "auto_action":
        return False, "Step is not an auto_action step.", None

    cfg = get_auto_action_config(workflow, step)
    if not cfg:
        _log_action(
            team_id=workflow.team_id,
            workflow=workflow,
            step=step,
            connector="unknown",
            action_type="unknown",
            status="error",
            message="Missing auto_action config on template step.",
            executed_by=user,
        )
        return False, "Missing auto_action configuration.", None

    connector = (cfg.get("connector") or "").strip().lower()
    action_type = (cfg.get("action") or "").strip()
    email_from = (cfg.get("email_from") or "ticket_reporter").strip()
    team_id = workflow.team_id
    team = workflow.team

    email = resolve_check_email(workflow, email_from)
    if not email:
        _log_action(
            team_id=team_id,
            workflow=workflow,
            step=step,
            connector=connector,
            action_type=action_type,
            status="error",
            message="Could not resolve email for auto_action.",
            detail={"email_from": email_from},
            executed_by=user,
        )
        return False, "Could not resolve user email for action.", None

    decision = evaluate_execution(
        team=team,
        connector=connector,
        connector_action=action_type,
        target_account=email,
        user=user,
        ticket=getattr(workflow, "ticket", None),
        confirm=confirm,
        autonomous_intent=autonomous_intent,
    )
    policy_action = policy_action_from_connector_action(action_type) or action_type

    if not decision.allowed:
        _log_action(
            team_id=team_id,
            workflow=workflow,
            step=step,
            connector=connector or "unknown",
            action_type=action_type,
            status="skipped",
            message=f"Blocked by policy gate: {decision.reason}",
            detail=decision.details,
            executed_by=user,
        )
        record_execution(
            team=team,
            policy=decision.policy,
            action_type=policy_action,
            mode=decision.mode,
            connector=connector,
            target_account=email,
            status="blocked",
            message=decision.reason,
            detail=decision.details,
            evidence=decision.evidence,
            ticket=getattr(workflow, "ticket", None),
            workflow_step_id=step.pk,
            executed_by=user,
            supervised=decision.requires_human_confirm,
        )
        return False, f"Blocked by policy: {decision.reason}", None

    try:
        passed, msg, secret, detail = _execute_connector(
            connector, action_type, email, cfg, team_id, workflow, step, user
        )
    except Exception as exc:
        logger.warning("%s auto_action failed: %s", connector, exc)
        _log_action(
            team_id=team_id, workflow=workflow, step=step, connector=connector, action_type=action_type,
            status="error", message=str(exc), detail={"email": email}, executed_by=user,
        )
        record_execution(
            team=team,
            policy=decision.policy,
            action_type=policy_action,
            mode=decision.mode,
            connector=connector,
            target_account=email,
            status="failed",
            message=str(exc),
            evidence=decision.evidence,
            ticket=getattr(workflow, "ticket", None),
            workflow_step_id=step.pk,
            executed_by=user,
            supervised=decision.requires_human_confirm,
        )
        if decision.policy:
            maybe_demote_policy(decision.policy)
        return False, str(exc), None

    if not passed:
        _log_action(
            team_id=team_id, workflow=workflow, step=step, connector=connector, action_type=action_type,
            status="failed", message=msg, detail=detail, executed_by=user,
        )
        record_execution(
            team=team,
            policy=decision.policy,
            action_type=policy_action,
            mode=decision.mode,
            connector=connector,
            target_account=email,
            status="failed",
            message=msg,
            detail=detail,
            evidence=decision.evidence,
            ticket=getattr(workflow, "ticket", None),
            workflow_step_id=step.pk,
            executed_by=user,
            supervised=decision.requires_human_confirm,
        )
        if decision.policy:
            maybe_demote_policy(decision.policy)
        return False, msg, secret

    post_ok, post_msg, post_meta = run_postcheck(
        connector=connector, action=action_type, email=email, team_id=team_id, detail=detail,
    )
    if not post_ok:
        _log_action(
            team_id=team_id, workflow=workflow, step=step, connector=connector, action_type=action_type,
            status="failed", message=f"Post-check failed: {post_msg}", detail={**detail, "postcheck": post_meta},
            executed_by=user,
        )
        record_execution(
            team=team,
            policy=decision.policy,
            action_type=policy_action,
            mode=decision.mode,
            connector=connector,
            target_account=email,
            status="postcheck_failed",
            message=post_msg,
            detail={**detail, "postcheck": post_meta},
            evidence=decision.evidence,
            ticket=getattr(workflow, "ticket", None),
            workflow_step_id=step.pk,
            executed_by=user,
            supervised=decision.requires_human_confirm,
        )
        if decision.policy:
            maybe_demote_policy(decision.policy)
        try:
            from tickets.notifications import notify_support_escalation
            if getattr(workflow, "ticket", None):
                notify_support_escalation(
                    workflow.ticket,
                    {"escalation_reason": f"Post-check failed after {action_type}: {post_msg}"},
                )
        except Exception as exc:
            logger.warning("Post-check escalation notify failed: %s", exc)
        return False, f"Action ran but post-check failed: {post_msg}", secret

    _log_action(
        team_id=team_id, workflow=workflow, step=step, connector=connector, action_type=action_type,
        status="success", message=msg, detail={**detail, "postcheck": post_meta}, executed_by=user,
    )
    record_execution(
        team=team,
        policy=decision.policy,
        action_type=policy_action,
        mode=decision.mode,
        connector=connector,
        target_account=email,
        status="success",
        message=msg,
        detail={**detail, "postcheck": post_meta},
        evidence=decision.evidence,
        ticket=getattr(workflow, "ticket", None),
        workflow_step_id=step.pk,
        executed_by=user,
        supervised=decision.requires_human_confirm,
    )
    return True, msg, secret
