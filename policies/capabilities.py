"""Provider capability matrix. Never claim support without a real connector path."""

from __future__ import annotations

from typing import Dict, Set

from policies.models import ActionType

# connector → supported policy action types (must match real API wrappers)
PROVIDER_CAPABILITIES: Dict[str, Set[str]] = {
    "okta": {
        ActionType.PASSWORD_RESET,
        ActionType.USER_ONBOARD,  # POST /users?activate=true
        ActionType.USER_OFFBOARD,
        ActionType.GROUP_ADD,  # PUT /groups/{id}/users/{id}
        ActionType.GROUP_REMOVE,
        ActionType.ACCOUNT_UNLOCK,  # lifecycle unlock
        ActionType.MFA_RESET,  # factors reset
    },
    "microsoft365": {
        ActionType.PASSWORD_RESET,
        ActionType.USER_ONBOARD,  # POST /users
        ActionType.USER_OFFBOARD,
        ActionType.GROUP_ADD,  # POST /groups/{id}/members/$ref
        ActionType.GROUP_REMOVE,
        ActionType.LICENSE_ASSIGN,  # assignLicense addLicenses
        ActionType.LICENSE_REVOKE,
        ActionType.ACCOUNT_UNLOCK,  # accountEnabled=true
        ActionType.MFA_RESET,  # auth method removal / revoke sessions
    },
    "google_workspace": {
        ActionType.PASSWORD_RESET,
        ActionType.USER_ONBOARD,  # Admin SDK users.insert
        ActionType.USER_OFFBOARD,
        ActionType.GROUP_ADD,  # members.insert
        ActionType.GROUP_REMOVE,
        ActionType.LICENSE_ASSIGN,  # Licensing API insert
        ActionType.LICENSE_REVOKE,
        ActionType.ACCOUNT_UNLOCK,  # unsuspend via Admin SDK
        ActionType.MFA_RESET,  # twoStepVerification.turnOff
    },
    # Okta has no LICENSE_ASSIGN/REVOKE: no SKU license API; app/entitlement
    # assign is tenant-specific and not a safe generic connector action yet.
}


def provider_supports(connector: str, action_type: str) -> bool:
    return action_type in PROVIDER_CAPABILITIES.get((connector or "").strip().lower(), set())


def unsupported_reason(connector: str, action_type: str) -> str:
    conn = (connector or "").strip().lower()
    if conn not in PROVIDER_CAPABILITIES:
        return f"Unknown connector: {connector}"
    if provider_supports(conn, action_type):
        return ""
    return (
        f"Action {action_type} is not supported for {conn} "
        "(missing or unverified vendor API capability)."
    )


def capability_matrix() -> Dict[str, Dict[str, bool]]:
    actions = [c.value for c in ActionType]
    out: Dict[str, Dict[str, bool]] = {}
    for connector, supported in PROVIDER_CAPABILITIES.items():
        out[connector] = {a: a in supported for a in actions}
    return out
