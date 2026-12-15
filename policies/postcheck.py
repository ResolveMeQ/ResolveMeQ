"""Post-execution read-only checks. Failed post-check ≠ successful resolution."""

from __future__ import annotations

import logging
from typing import Any, Dict, Tuple

logger = logging.getLogger(__name__)


def run_postcheck(
    *,
    connector: str,
    action: str,
    email: str,
    team_id,
    detail: Dict[str, Any] | None = None,
) -> Tuple[bool, str, dict]:
    """
    Best-effort read-back after a write action.
    Returns (passed, message, meta). When provider check isn't available,
    returns passed=False with reason — callers must not count as success.
    """
    detail = detail or {}
    connector = (connector or "").strip().lower()
    action = (action or "").strip()

    try:
        if connector == "okta":
            return _postcheck_okta(action, email, team_id, detail)
        if connector == "microsoft365":
            return _postcheck_microsoft(action, email, team_id, detail)
        if connector == "google_workspace":
            return _postcheck_google(action, email, team_id, detail)
    except Exception as exc:
        logger.warning("Postcheck failed connector=%s action=%s: %s", connector, action, exc)
        return False, f"postcheck_error:{exc}", {"email": email}

    return False, "postcheck_unsupported_connector", {"connector": connector}


def _postcheck_okta(action: str, email: str, team_id, detail: dict) -> Tuple[bool, str, dict]:
    from integrations.connectors.okta import (
        find_user_by_email,
        get_active_installation,
        okta_api_get,
        user_in_group,
    )

    installation = get_active_installation(team_id)
    if not installation:
        return False, "postcheck_no_installation", {"connector": "okta"}
    user = find_user_by_email(installation, email)
    if not user:
        if action == "deactivate_user":
            return True, "user_not_found_after_deactivate", {"email": email}
        return False, "user_missing_after_action", {"email": email}
    status = (user.get("status") or "").upper()
    user_id = user.get("id")
    if action == "deactivate_user":
        ok = status in ("DEPROVISIONED", "SUSPENDED")
        return ok, f"okta_status={status}", {"email": email, "status": status}
    if action == "account_unlock":
        ok = status == "ACTIVE"
        return ok, f"okta_status={status}", {"email": email, "status": status}
    if action == "create_user":
        ok = status in ("ACTIVE", "PROVISIONED", "STAGED", "PASSWORD_EXPIRED")
        return ok, f"okta_status={status}", {"email": email, "status": status}
    if action == "add_to_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return ok, msg, {"email": email, "group_id": group_id}
    if action == "remove_from_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return (not ok), (
            "user_removed_from_group" if not ok else msg
        ), {"email": email, "group_id": group_id}
    if action == "mfa_reset":
        factors = okta_api_get(installation, f"/api/v1/users/{user_id}/factors")
        if not isinstance(factors, list):
            return False, "postcheck_unexpected_factors_response", {"email": email}
        active = [
            f
            for f in factors
            if str((f or {}).get("status") or "").upper() in ("ACTIVE", "PENDING_ACTIVATION")
        ]
        ok = len(active) == 0
        return ok, f"okta_active_factors={len(active)}", {
            "email": email,
            "active_factor_count": len(active),
        }
    if action == "reset_password":
        # Password value cannot be read back; presence + non-deprovisioned is weak ACK.
        ok = status not in ("DEPROVISIONED",)
        return ok, "user_present_password_unverified", {"email": email, "status": status}
    return False, "postcheck_unavailable_for_action", {"email": email, "action": action}


def _postcheck_microsoft(action: str, email: str, team_id, detail: dict) -> Tuple[bool, str, dict]:
    from integrations.connectors.microsoft365 import (
        find_user_by_email,
        get_active_installation,
        user_has_license,
        user_in_group,
    )

    installation = get_active_installation(team_id)
    if not installation:
        return False, "postcheck_no_installation", {"connector": "microsoft365"}
    user = find_user_by_email(installation, email)
    if not user:
        return False, "user_missing_after_action", {"email": email}
    enabled = user.get("accountEnabled")
    if action == "deactivate_user":
        ok = enabled is False
        return ok, f"accountEnabled={enabled}", {"email": email, "accountEnabled": enabled}
    if action == "account_unlock":
        ok = enabled is True
        return ok, f"accountEnabled={enabled}", {"email": email, "accountEnabled": enabled}
    if action == "create_user":
        ok = enabled is True
        return ok, f"accountEnabled={enabled}", {"email": email, "accountEnabled": enabled}
    if action == "assign_license":
        sku_id = (detail.get("sku_id") or "").strip()
        if not sku_id:
            return False, "postcheck_missing_sku_id", {"email": email}
        ok, msg = user_has_license(installation, email, sku_id)
        return ok, msg, {"email": email, "sku_id": sku_id}
    if action == "revoke_license":
        sku_id = (detail.get("sku_id") or "").strip()
        if not sku_id:
            return False, "postcheck_missing_sku_id", {"email": email}
        ok, msg = user_has_license(installation, email, sku_id)
        return (not ok), (
            "license_revoked" if not ok else msg
        ), {"email": email, "sku_id": sku_id}
    if action == "add_to_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return ok, msg, {"email": email, "group_id": group_id}
    if action == "remove_from_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return (not ok), (
            "user_removed_from_group" if not ok else msg
        ), {"email": email, "group_id": group_id}
    if action == "mfa_reset":
        # Action is session revoke only — acknowledge user still present; do not
        # claim MFA methods were removed (no UserAuthenticationMethod scopes).
        ok = enabled is True
        return ok, "session_revoke_ack_mfa_methods_unverified", {
            "email": email,
            "accountEnabled": enabled,
            "note": (
                "Microsoft mfa_reset calls revokeSignInSessions only; "
                "auth methods are not removed without UserAuthenticationMethod scopes."
            ),
        }
    if action == "reset_password":
        ok = enabled is True
        return ok, "user_present_password_unverified", {
            "email": email,
            "accountEnabled": enabled,
        }
    return False, "postcheck_unavailable_for_action", {"email": email, "action": action}


def _postcheck_google(action: str, email: str, team_id, detail: dict) -> Tuple[bool, str, dict]:
    from integrations.connectors.google_workspace import (
        find_user_by_email,
        get_active_installation,
        user_has_license,
        user_in_group,
    )

    installation = get_active_installation(team_id)
    if not installation:
        return False, "postcheck_no_installation", {"connector": "google_workspace"}
    user = find_user_by_email(installation, email)
    if not user:
        return False, "user_missing_after_action", {"email": email}
    suspended = bool(user.get("suspended"))
    if action == "deactivate_user":
        return suspended, f"suspended={suspended}", {"email": email, "suspended": suspended}
    if action == "account_unlock":
        ok = not suspended
        return ok, f"suspended={suspended}", {"email": email, "suspended": suspended}
    if action == "create_user":
        ok = not suspended
        return ok, f"suspended={suspended}", {"email": email, "suspended": suspended}
    if action == "assign_license":
        sku_id = (detail.get("sku_id") or "").strip()
        if not sku_id:
            return False, "postcheck_missing_sku_id", {"email": email}
        ok, msg = user_has_license(installation, email, sku_id)
        return ok, msg, {"email": email, "sku_id": sku_id}
    if action == "revoke_license":
        sku_id = (detail.get("sku_id") or "").strip()
        if not sku_id:
            return False, "postcheck_missing_sku_id", {"email": email}
        ok, msg = user_has_license(installation, email, sku_id)
        return (not ok), (
            "license_revoked" if not ok else msg
        ), {"email": email, "sku_id": sku_id}
    if action == "add_to_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return ok, msg, {"email": email, "group_id": group_id}
    if action == "remove_from_group":
        group_id = (detail.get("group_id") or "").strip()
        if not group_id:
            return False, "postcheck_missing_group_id", {"email": email}
        ok, msg = user_in_group(installation, email, group_id)
        return (not ok), (
            "user_removed_from_group" if not ok else msg
        ), {"email": email, "group_id": group_id}
    if action == "mfa_reset":
        enrolled = bool(user.get("isEnrolledIn2Sv"))
        enforced = bool(user.get("isEnforcedIn2Sv"))
        ok = (not enrolled) and (not enforced)
        return ok, f"isEnrolledIn2Sv={enrolled},isEnforcedIn2Sv={enforced}", {
            "email": email,
            "isEnrolledIn2Sv": enrolled,
            "isEnforcedIn2Sv": enforced,
        }
    if action == "reset_password":
        ok = not suspended
        return ok, "user_present_password_unverified", {
            "email": email,
            "suspended": suspended,
        }
    return False, "postcheck_unavailable_for_action", {"email": email, "action": action}
