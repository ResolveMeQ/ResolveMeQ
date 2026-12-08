"""Identity verification engine (authentication ≠ person verification ≠ authorization)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings
from django.utils import timezone

from policies.models import (
    ActionType,
    IdentityVerificationEvidence,
    VerificationChallenge,
    VerificationMethod,
)

logger = logging.getLogger(__name__)

CHALLENGE_TTL_MINUTES = 15


def _hash_code(code: str) -> str:
    pepper = (getattr(settings, "SECRET_KEY", "") or "dev").encode()
    return hmac.new(pepper, code.encode(), hashlib.sha256).hexdigest()


def _generate_code(*, digits: int = 6) -> str:
    # Cryptographically strong numeric OTP; never log plaintext after return.
    upper = 10**digits
    return f"{secrets.randbelow(upper):0{digits}d}"


def create_evidence(
    *,
    team,
    action_type: str,
    target_account: str,
    method: str,
    requester=None,
    verified_user=None,
    ticket=None,
    metadata: Optional[Dict[str, Any]] = None,
) -> IdentityVerificationEvidence:
    return IdentityVerificationEvidence.objects.create(
        team=team,
        ticket=ticket,
        requester=requester,
        verified_user=verified_user,
        target_account=(target_account or "").strip().lower(),
        action_type=action_type,
        method=method,
        result="pending",
        metadata=metadata or {},
    )


def issue_challenge(
    evidence: IdentityVerificationEvidence,
    *,
    method: Optional[str] = None,
) -> Tuple[VerificationChallenge, str]:
    """
    Create a one-time challenge. Returns (challenge, plaintext_code).
    Caller must deliver plaintext out-of-band and must not persist it.
    """
    method = method or evidence.method
    code = _generate_code(digits=8 if method == VerificationMethod.CHANNEL_CHALLENGE else 6)
    challenge = VerificationChallenge.objects.create(
        evidence=evidence,
        method=method,
        code_hash=_hash_code(code),
        expires_at=timezone.now() + timedelta(minutes=CHALLENGE_TTL_MINUTES),
    )
    return challenge, code


def consume_challenge(challenge_id, code: str) -> Tuple[bool, str, Optional[IdentityVerificationEvidence]]:
    """Validate and consume a challenge. Replay-safe."""
    try:
        challenge = VerificationChallenge.objects.select_related("evidence").get(pk=challenge_id)
    except VerificationChallenge.DoesNotExist:
        return False, "challenge_not_found", None

    if challenge.consumed_at is not None:
        return False, "challenge_replay", challenge.evidence
    if timezone.now() >= challenge.expires_at:
        challenge.evidence.result = "expired"
        challenge.evidence.completed_at = timezone.now()
        challenge.evidence.save(update_fields=["result", "completed_at"])
        return False, "challenge_expired", challenge.evidence

    if not hmac.compare_digest(challenge.code_hash, _hash_code((code or "").strip())):
        return False, "invalid_code", challenge.evidence

    challenge.consumed_at = timezone.now()
    challenge.save(update_fields=["consumed_at"])
    evidence = challenge.evidence
    evidence.result = "passed"
    evidence.completed_at = timezone.now()
    evidence.save(update_fields=["result", "completed_at"])
    return True, "passed", evidence


def start_channel_challenge(
    *,
    team,
    action_type: str,
    target_account: str,
    requester,
    ticket=None,
) -> Tuple[IdentityVerificationEvidence, VerificationChallenge, str]:
    evidence = create_evidence(
        team=team,
        action_type=action_type,
        target_account=target_account,
        method=VerificationMethod.CHANNEL_CHALLENGE,
        requester=requester,
        verified_user=requester,
        ticket=ticket,
        metadata={"channel": "slack_or_teams_or_web"},
    )
    challenge, code = issue_challenge(evidence)
    return evidence, challenge, code


def record_manager_approval(
    *,
    team,
    action_type: str,
    target_account: str,
    requester,
    approver,
    ticket=None,
    approved: bool,
) -> IdentityVerificationEvidence:
    evidence = create_evidence(
        team=team,
        action_type=action_type,
        target_account=target_account,
        method=VerificationMethod.MANAGER_APPROVAL,
        requester=requester,
        ticket=ticket,
        metadata={"manager_resolved": approver is not None},
    )
    evidence.approver = approver
    evidence.result = "passed" if approved and approver else "failed"
    evidence.completed_at = timezone.now()
    evidence.save(update_fields=["approver", "result", "completed_at"])
    return evidence


def link_evidence_to_resolution_event(evidence: IdentityVerificationEvidence, resolution_event) -> None:
    if evidence.resolution_event_id == getattr(resolution_event, "pk", None):
        return
    evidence.resolution_event = resolution_event
    evidence.save(update_fields=["resolution_event"])


def recent_passed_evidence(
    *,
    team_id,
    action_type: str,
    target_account: str,
    max_age_minutes: int = 30,
) -> Optional[IdentityVerificationEvidence]:
    cutoff = timezone.now() - timedelta(minutes=max_age_minutes)
    return (
        IdentityVerificationEvidence.objects.filter(
            team_id=team_id,
            action_type=action_type,
            target_account=(target_account or "").strip().lower(),
            result="passed",
            completed_at__gte=cutoff,
        )
        .order_by("-completed_at")
        .first()
    )


def privileged_target(email: str, policy) -> bool:
    email_l = (email or "").strip().lower()
    excluded = {e.strip().lower() for e in (policy.excluded_accounts or []) if e}
    if email_l in excluded:
        return True
    # Heuristic privileged patterns when directory group lookup isn't available.
    local = email_l.split("@")[0]
    privileged_tokens = ("admin", "root", "exec", "ceo", "cfo", "cto", "owner")
    if any(tok in local for tok in privileged_tokens):
        return True
    return False
