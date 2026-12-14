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
            from integrations.connectors.okta import find_user_by_email, get_active_installation

            installation = get_active_installation(team_id)
            if not installation:
                return False, "postcheck_no_installation", {"connector": connector}
            user = find_user_by_email(installation, email)
            if not user:
                if action == "deactivate_user":
                    return True, "user_not_found_after_deactivate", {"email": email}
                return False, "user_missing_after_action", {"email": email}
            status = (user.get("status") or "").upper()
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
                from integrations.connectors.okta import user_in_group

                group_id = (detail.get("group_id") or "").strip()
                if not group_id:
                    return False, "postcheck_missing_group_id", {"email": email}
                ok, msg = user_in_group(installation, email, group_id)
                return ok, msg, {"email": email, "group_id": group_id}
            # Default: user still resolvable
            return True, "user_present", {"email": email, "status": status}

        if connector == "microsoft365":
            from integrations.connectors.microsoft365 import find_user_by_email, get_active_installation

            installation = get_active_installation(team_id)
            if not installation:
                return False, "postcheck_no_installation", {"connector": connector}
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
                from integrations.connectors.microsoft365 import user_has_license

                sku_id = (detail.get("sku_id") or "").strip()
                if not sku_id:
                    return False, "postcheck_missing_sku_id", {"email": email}
                ok, msg = user_has_license(installation, email, sku_id)
                return ok, msg, {"email": email, "sku_id": sku_id}
            return True, "user_present", {"email": email, "accountEnabled": enabled}

        if connector == "google_workspace":
            from integrations.connectors.google_workspace import find_user_by_email, get_active_installation

            installation = get_active_installation(team_id)
            if not installation:
                return False, "postcheck_no_installation", {"connector": connector}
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
                from integrations.connectors.google_workspace import user_has_license

                sku_id = (detail.get("sku_id") or "").strip()
                if not sku_id:
                    return False, "postcheck_missing_sku_id", {"email": email}
                ok, msg = user_has_license(installation, email, sku_id)
                return ok, msg, {"email": email, "sku_id": sku_id}
            return True, "user_present", {"email": email, "suspended": suspended}
    except Exception as exc:
        logger.warning("Postcheck failed connector=%s action=%s: %s", connector, action, exc)
        return False, f"postcheck_error:{exc}", {"email": email}

    return False, "postcheck_unsupported_connector", {"connector": connector}
