"""Best-effort read-only post-resolution checks. Never invent verified=true."""

from __future__ import annotations

from typing import Any, Dict

# Categories where a directory/provider check *could* apply once connectors exist.
DIRECTORY_CATEGORIES = frozenset({"account", "access", "security", "provisioning", "onboarding", "offboarding"})


def run_readonly_verification(ticket) -> Dict[str, Any]:
    """
    Attempt a read-only state check for the resolved issue.

    Phase 2: no live IdP/directory connector is wired for autonomous verify.
    Return an explicit unverified result so callers do not claim success.
    """
    category = (getattr(ticket, "category", None) or "").lower()
    if category not in DIRECTORY_CATEGORIES:
        return {
            "attempted": False,
            "verified": None,
            "reason": "not_applicable",
            "provider": None,
            "category": category or None,
        }

    return {
        "attempted": True,
        "verified": None,
        "reason": "no_provider_configured",
        "provider": None,
        "category": category,
        "note": "Directory read-back is not configured; do not treat resolution as provider-verified.",
    }
