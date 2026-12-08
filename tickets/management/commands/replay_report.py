"""
Prospect pilot dry-run:

  python manage.py replay_report --team <uuid> --from YYYY-MM-DD --to YYYY-MM-DD
  python manage.py replay_report --team <uuid> --csv path/to.csv

Never mutates tickets, quota, notifications, or ResolutionEvent.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_date

from base.models import Team
from tickets.replay import (
    SIMULATION_BANNER,
    cases_from_csv,
    cases_from_ticket_qs,
    run_replay,
    tickets_for_replay,
)


class Command(BaseCommand):
    help = "Dry-run agent analyze replay for a team cohort or CSV (simulation ≠ production)."

    def add_arguments(self, parser):
        parser.add_argument("--team", required=True, help="Team UUID")
        parser.add_argument("--from", dest="date_from", help="Start date YYYY-MM-DD (range mode)")
        parser.add_argument("--to", dest="date_to", help="End date YYYY-MM-DD (range mode)")
        parser.add_argument("--csv", dest="csv_path", help="CSV with subject, description columns")
        parser.add_argument(
            "--output",
            dest="output_path",
            help="Optional path to write JSON report",
        )
        parser.add_argument(
            "--no-persist",
            action="store_true",
            help="Do not write a ReplayRun row (stdout/file only)",
        )

    def handle(self, *args, **options):
        team_id = options["team"]
        if not Team.objects.filter(pk=team_id).exists():
            raise CommandError(f"Team not found: {team_id}")

        csv_path = options.get("csv_path")
        date_from_raw = options.get("date_from")
        date_to_raw = options.get("date_to")

        if csv_path:
            if not Path(csv_path).is_file():
                raise CommandError(f"CSV not found: {csv_path}")
            cases = cases_from_csv(csv_path)
            source = "csv"
            date_from = parse_date(date_from_raw) if date_from_raw else None
            date_to = parse_date(date_to_raw) if date_to_raw else None
        else:
            if not date_from_raw or not date_to_raw:
                raise CommandError("Provide --from and --to, or --csv")
            date_from = parse_date(date_from_raw)
            date_to = parse_date(date_to_raw)
            if not date_from or not date_to:
                raise CommandError("Invalid --from / --to dates (use YYYY-MM-DD)")
            qs = tickets_for_replay(team_id, date_from, date_to)
            cases = cases_from_ticket_qs(qs)
            source = "range"

        self.stdout.write(self.style.WARNING(SIMULATION_BANNER))
        summary = run_replay(
            team_id=team_id,
            cases=cases,
            date_from=date_from,
            date_to=date_to,
            source=source,
            persist=not options["no_persist"],
        )
        payload = summary.to_dict()

        self.stdout.write(
            f"Total: {payload['total']} | would-auto-resolve: {payload['would_auto_resolve']} "
            f"({payload['would_auto_resolve_pct']}%)"
        )
        for cat, stats in (payload.get("by_category") or {}).items():
            self.stdout.write(
                f"  [{cat}] {stats['would_auto_resolve']}/{stats['total']} "
                f"({stats['would_auto_resolve_pct']}%)"
            )
        if payload.get("replay_run_id"):
            self.stdout.write(f"ReplayRun id={payload['replay_run_id']} (simulation=True)")

        out = options.get("output_path")
        if out:
            Path(out).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
            self.stdout.write(f"Wrote {out}")
        else:
            self.stdout.write(json.dumps(payload, indent=2, default=str))
