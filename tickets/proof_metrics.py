"""Strict proof metrics backed by the ResolutionEvent ledger."""

from __future__ import annotations

import csv
import io
import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from django.db.models import Min, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from tickets.models import ResolutionEvent, Ticket

CLOSE_EVENT_TYPES = ("ai_closed", "human_closed")
# Explicit confirmation only — silence is reported separately and is not confirmation.
CONFIRMATION_EVENT_TYPES = ("user_confirmed",)
SILENCE_EVENT_TYPES = ("auto_confirmed_by_silence",)


def _median(xs: List[float]) -> Optional[float]:
    if not xs:
        return None
    return float(statistics.median(xs))


def parse_report_range(
    from_raw: Optional[str],
    to_raw: Optional[str],
) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Parse inclusive date / datetime query params into aware datetimes."""

    def _one(raw: Optional[str], *, end_of_day: bool) -> Optional[datetime]:
        if not raw:
            return None
        raw = raw.strip()
        dt = parse_datetime(raw)
        if dt is None:
            d = parse_date(raw)
            if d is None:
                return None
            dt = datetime(d.year, d.month, d.day)
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt

    return _one(from_raw, end_of_day=False), _one(to_raw, end_of_day=True)


def ledger_start_at(*, team_id: Optional[UUID] = None) -> Optional[datetime]:
    """Earliest ResolutionEvent timestamp (optionally team-scoped)."""
    qs = ResolutionEvent.objects.all()
    if team_id is not None:
        qs = qs.filter(team_id=team_id)
    return qs.aggregate(first=Min("created_at"))["first"]


def filter_ticket_cohort(
    queryset: QuerySet,
    *,
    from_dt: Optional[datetime] = None,
    to_dt: Optional[datetime] = None,
    source: Optional[str] = None,
    category: Optional[str] = None,
) -> QuerySet:
    qs = queryset
    if from_dt is not None:
        qs = qs.filter(created_at__gte=from_dt)
    if to_dt is not None:
        qs = qs.filter(created_at__lte=to_dt)
    if source:
        qs = qs.filter(source=source)
    if category:
        qs = qs.filter(category=category)
    return qs


def compute_proof_metrics(ticket_qs: QuerySet) -> Dict[str, Any]:
    """
    Compute ledger-backed proof metrics for a ticket cohort.

    Denominator for rates: tickets in the cohort (received). Tickets with no
    ResolutionEvent rows are counted in received and called out as no_ledger_data.
    Confirmation metrics stay at zero until Phase 2 writers exist.
    """
    tickets = list(
        ticket_qs.values(
            "ticket_id",
            "created_at",
            "first_ai_at",
            "source",
            "category",
            "status",
            "team_id",
        )
    )
    received = len(tickets)
    ticket_ids = [t["ticket_id"] for t in tickets]
    created_by_id = {t["ticket_id"]: t["created_at"] for t in tickets}
    first_ai_by_id = {t["ticket_id"]: t["first_ai_at"] for t in tickets}

    events_by_ticket: Dict[int, List[Dict[str, Any]]] = {tid: [] for tid in ticket_ids}
    if ticket_ids:
        for row in (
            ResolutionEvent.objects.filter(ticket_id__in=ticket_ids)
            .order_by("created_at")
            .values("ticket_id", "event_type", "created_at", "actor_type")
        ):
            events_by_ticket[row["ticket_id"]].append(row)

    ai_closed = 0
    ai_closed_and_confirmed = 0
    ai_closed_auto_confirmed_by_silence = 0
    ai_closed_then_reopened = 0
    ai_closed_stayed_closed = 0
    escalated = 0
    human_closed = 0
    tickets_with_ledger = 0
    no_ledger_data = 0

    seconds_to_first_ai: List[float] = []
    seconds_to_resolution: List[float] = []

    for t in tickets:
        tid = t["ticket_id"]
        events = events_by_ticket.get(tid) or []
        if not events:
            no_ledger_data += 1
        else:
            tickets_with_ledger += 1

        created_at = created_by_id.get(tid)
        first_ai = first_ai_by_id.get(tid)
        if created_at and first_ai:
            seconds_to_first_ai.append((first_ai - created_at).total_seconds())

        types = [e["event_type"] for e in events]
        if "escalated" in types:
            escalated += 1
        if "human_closed" in types:
            human_closed += 1

        first_ai_close_idx = next(
            (i for i, e in enumerate(events) if e["event_type"] == "ai_closed"),
            None,
        )
        if first_ai_close_idx is None:
            continue

        ai_closed += 1
        later = events[first_ai_close_idx + 1 :]
        later_types = [e["event_type"] for e in later]

        if "reopened" in later_types:
            ai_closed_then_reopened += 1
        else:
            ai_closed_stayed_closed += 1

        # Explicit user_confirmed with no intervening reopen after ai_closed
        confirmed = False
        silence_confirmed = False
        for e in later:
            if e["event_type"] == "reopened":
                break
            if e["event_type"] in CONFIRMATION_EVENT_TYPES:
                confirmed = True
                break
            if e["event_type"] in SILENCE_EVENT_TYPES:
                silence_confirmed = True
                break
        if confirmed:
            ai_closed_and_confirmed += 1
        if silence_confirmed:
            ai_closed_auto_confirmed_by_silence += 1

        first_close = next(
            (e for e in events if e["event_type"] in CLOSE_EVENT_TYPES),
            None,
        )
        if first_close and created_at:
            seconds_to_resolution.append(
                (first_close["created_at"] - created_at).total_seconds()
            )

    denom = received or None
    strict_rate = (
        (100.0 * ai_closed_stayed_closed / received) if received else None
    )

    team_ids = {t["team_id"] for t in tickets if t["team_id"]}
    ledger_start = ledger_start_at(team_id=next(iter(team_ids), None)) if team_ids else ledger_start_at()

    return {
        "received": received,
        "tickets_with_ledger": tickets_with_ledger,
        "no_ledger_data": no_ledger_data,
        "ai_closed": ai_closed,
        "ai_closed_and_confirmed": ai_closed_and_confirmed,
        "ai_closed_auto_confirmed_by_silence": ai_closed_auto_confirmed_by_silence,
        "ai_closed_then_reopened": ai_closed_then_reopened,
        "ai_closed_stayed_closed": ai_closed_stayed_closed,
        "strict_ai_closed_and_stayed_closed_rate_percent": strict_rate,
        "strict_rate_denominator": "received",
        "strict_rate_denominator_count": denom,
        "escalated": escalated,
        "human_closed": human_closed,
        "median_seconds_to_first_ai": _median(seconds_to_first_ai),
        "median_seconds_to_resolution": _median(seconds_to_resolution),
        "ledger_start_at": ledger_start.isoformat() if ledger_start else None,
        "notes": {
            "confirmation_writers": "Phase 2 — user_confirmed and auto_confirmed_by_silence are written by the verification workflow",
            "silence_is_not_confirmation": True,
            "ai_closed_and_confirmed_excludes_silence": True,
            "no_historical_backfill": True,
            "legacy_deflection": "Use outcome-metrics deflection_rate_percent (legacy); not a proof metric",
        },
    }


def proof_report_csv_rows(ticket_qs: QuerySet) -> Tuple[List[str], List[List[Any]]]:
    """Per-ticket CSV rows for proof-report export."""
    tickets = list(
        ticket_qs.values(
            "ticket_id",
            "created_at",
            "first_ai_at",
            "source",
            "category",
            "status",
            "team_id",
        )
    )
    ticket_ids = [t["ticket_id"] for t in tickets]
    events_by_ticket: Dict[int, List[str]] = {tid: [] for tid in ticket_ids}
    if ticket_ids:
        for row in (
            ResolutionEvent.objects.filter(ticket_id__in=ticket_ids)
            .order_by("created_at")
            .values("ticket_id", "event_type")
        ):
            events_by_ticket[row["ticket_id"]].append(row["event_type"])

    headers = [
        "ticket_id",
        "created_at",
        "source",
        "category",
        "status",
        "team_id",
        "first_ai_at",
        "event_types",
        "ai_closed",
        "ai_closed_stayed_closed",
        "ai_closed_then_reopened",
        "escalated",
        "human_closed",
        "has_ledger",
    ]
    rows: List[List[Any]] = []
    for t in tickets:
        types = events_by_ticket.get(t["ticket_id"]) or []
        has_ai = "ai_closed" in types
        reopened_after_ai = False
        if has_ai:
            idx = types.index("ai_closed")
            reopened_after_ai = "reopened" in types[idx + 1 :]
        rows.append(
            [
                t["ticket_id"],
                t["created_at"].isoformat() if t["created_at"] else "",
                t["source"],
                t["category"],
                t["status"],
                t["team_id"] or "",
                t["first_ai_at"].isoformat() if t["first_ai_at"] else "",
                "|".join(types),
                has_ai,
                has_ai and not reopened_after_ai,
                has_ai and reopened_after_ai,
                "escalated" in types,
                "human_closed" in types,
                bool(types),
            ]
        )
    return headers, rows


def render_proof_report_csv(ticket_qs: QuerySet) -> str:
    headers, rows = proof_report_csv_rows(ticket_qs)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue()
