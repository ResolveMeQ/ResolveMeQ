"""Prospect pilot dry-run replay — agent analyze only, no side effects."""

from __future__ import annotations

import csv
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from uuid import UUID

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from base.agent_client import try_call_agent_analyze
from tickets.autonomous_agent import AgentAction, AutonomousAgent
from tickets.models import ReplayRun, Ticket

logger = logging.getLogger(__name__)

SIMULATION_BANNER = (
    "SIMULATION ≠ PRODUCTION — dry-run only. No tickets, quota, notifications, "
    "or ResolutionEvent rows were mutated."
)


@dataclass
class ReplayCase:
    subject: str
    description: str
    category: str = "other"
    created_at: Optional[datetime] = None
    ticket_id: Optional[int] = None
    source_label: str = "synthetic"


@dataclass
class ReplayResult:
    case: ReplayCase
    recommended_action: str = ""
    decided_action: str = ""
    confidence: float = 0.0
    would_auto_resolve: bool = False
    error: Optional[str] = None
    agent_fallback: bool = False


@dataclass
class ReplaySummary:
    banner: str = SIMULATION_BANNER
    total: int = 0
    would_auto_resolve: int = 0
    would_auto_resolve_pct: Optional[float] = None
    by_category: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    results: List[ReplayResult] = field(default_factory=list)
    replay_run_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "banner": self.banner,
            "simulation": True,
            "total": self.total,
            "would_auto_resolve": self.would_auto_resolve,
            "would_auto_resolve_pct": self.would_auto_resolve_pct,
            "by_category": self.by_category,
            "replay_run_id": self.replay_run_id,
            "results": [
                {
                    "ticket_id": r.case.ticket_id,
                    "subject": r.case.subject,
                    "category": r.case.category,
                    "recommended_action": r.recommended_action,
                    "decided_action": r.decided_action,
                    "confidence": r.confidence,
                    "would_auto_resolve": r.would_auto_resolve,
                    "error": r.error,
                    "agent_fallback": r.agent_fallback,
                }
                for r in self.results
            ],
        }


class _SimTicket:
    """Minimal ticket stand-in for AutonomousAgent during dry-run."""

    def __init__(self, *, ticket_id: int, category: str, agent_response: Dict[str, Any]):
        self.ticket_id = ticket_id
        self.category = category
        self.agent_response = agent_response


def _parse_created_at(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    raw = raw.strip()
    dt = parse_datetime(raw)
    if dt is None:
        d = parse_date(raw)
        if d is None:
            return None
        dt = datetime(d.year, d.month, d.day)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def cases_from_ticket_qs(qs) -> List[ReplayCase]:
    cases: List[ReplayCase] = []
    for t in qs.order_by("created_at").iterator():
        cases.append(
            ReplayCase(
                subject=t.issue_type or "",
                description=t.description or "",
                category=t.category or "other",
                created_at=t.created_at,
                ticket_id=t.ticket_id,
                source_label="ticket",
            )
        )
    return cases


def cases_from_csv(path: str) -> List[ReplayCase]:
    cases: List[ReplayCase] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        required = {"subject", "description"}
        if not reader.fieldnames or not required.issubset({(f or "").strip().lower() for f in reader.fieldnames}):
            raise ValueError("CSV must include subject and description columns")
        field_map = {(f or "").strip().lower(): f for f in reader.fieldnames}

        def get(row, key, default=""):
            src = field_map.get(key)
            return (row.get(src) if src else None) or default

        for i, row in enumerate(reader, start=1):
            cases.append(
                ReplayCase(
                    subject=str(get(row, "subject")).strip() or f"Row {i}",
                    description=str(get(row, "description")).strip(),
                    category=(str(get(row, "category", "other")).strip() or "other"),
                    created_at=_parse_created_at(str(get(row, "created_at")) or None),
                    ticket_id=None,
                    source_label="csv",
                )
            )
    return cases


def _build_payload(case: ReplayCase, team_id: UUID) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "ticket_id": case.ticket_id or 0,
        "issue_type": case.subject,
        "description": case.description,
        "category": case.category,
        "tags": [],
        "team_id": str(team_id),
        "dry_run": True,
        "simulation": True,
        "user": {"id": "replay", "name": "replay", "department": ""},
    }
    return payload


def simulate_case(case: ReplayCase, *, team_id: UUID) -> ReplayResult:
    """
    Call agent analyze and decide action. Hard guards:
    never execute_autonomous_action, notify, charge quota, or write ResolutionEvent.
    """
    payload = _build_payload(case, team_id)
    # Intentionally do NOT call try_consume_agent_operation.
    agent_response, agent_error = try_call_agent_analyze(
        payload,
        ticket=None,
        timeout=30,
    )
    if agent_response is None:
        return ReplayResult(case=case, error=agent_error or "agent unavailable")

    sim = _SimTicket(
        ticket_id=case.ticket_id or 0,
        category=case.category,
        agent_response=agent_response,
    )
    action, _params = AutonomousAgent(sim).decide_autonomous_action()
    would = action == AgentAction.AUTO_RESOLVE
    return ReplayResult(
        case=case,
        recommended_action=str(agent_response.get("recommended_action") or ""),
        decided_action=action.value,
        confidence=float(agent_response.get("confidence") or 0.0),
        would_auto_resolve=would,
        error=agent_error,
        agent_fallback=bool(agent_response.get("agent_fallback")),
    )


def run_replay(
    *,
    team_id: UUID,
    cases: Iterable[ReplayCase],
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    source: str = "range",
    persist: bool = True,
) -> ReplaySummary:
    results: List[ReplayResult] = []
    by_cat: Dict[str, Dict[str, int]] = defaultdict(lambda: {"total": 0, "would_auto_resolve": 0})

    for case in cases:
        result = simulate_case(case, team_id=team_id)
        results.append(result)
        cat = case.category or "other"
        by_cat[cat]["total"] += 1
        if result.would_auto_resolve:
            by_cat[cat]["would_auto_resolve"] += 1

    total = len(results)
    would = sum(1 for r in results if r.would_auto_resolve)
    by_category = {
        cat: {
            "total": v["total"],
            "would_auto_resolve": v["would_auto_resolve"],
            "would_auto_resolve_pct": (
                round(100.0 * v["would_auto_resolve"] / v["total"], 2) if v["total"] else None
            ),
        }
        for cat, v in sorted(by_cat.items())
    }

    summary = ReplaySummary(
        total=total,
        would_auto_resolve=would,
        would_auto_resolve_pct=round(100.0 * would / total, 2) if total else None,
        by_category=by_category,
        results=results,
    )

    if persist:
        run = ReplayRun.objects.create(
            team_id=team_id,
            simulation=True,
            source=source,
            date_from=date_from,
            date_to=date_to,
            summary={
                **summary.to_dict(),
                # Keep row payload small in DB; full rows still in returned summary.
                "results": summary.to_dict()["results"][:500],
            },
        )
        summary.replay_run_id = str(run.id)

    return summary


def tickets_for_replay(team_id: UUID, date_from: date, date_to: date):
    start = timezone.make_aware(datetime.combine(date_from, datetime.min.time()))
    end = timezone.make_aware(
        datetime.combine(date_to, datetime.max.time().replace(microsecond=999999))
    )
    return Ticket.objects.filter(team_id=team_id, created_at__gte=start, created_at__lte=end)
