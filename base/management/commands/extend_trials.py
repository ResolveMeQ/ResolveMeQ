"""Give trial accounts more time, e.g. while online payment is unavailable.

    python manage.py extend_trials --days 30 --dry-run
    python manage.py extend_trials --days 30
    python manage.py extend_trials --days 30 --email someone@example.com

Each trial is set to end ``--days`` from now. A trial that already ends later
than that is left alone, so the command never shortens anyone's trial.
Subscriptions linked to a payment gateway are never touched.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from base.models import Subscription


class Command(BaseCommand):
    help = 'Extend trial subscriptions so each ends N days from now (never shortens one).'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, required=True, help='Days from now the trial should end.')
        parser.add_argument('--email', help='Only this user (case-insensitive).')
        parser.add_argument('--dry-run', action='store_true', help='Show what would change; save nothing.')

    def handle(self, *args, days, email=None, dry_run=False, **options):
        if not 1 <= days <= 365:
            raise CommandError('--days must be between 1 and 365.')
        new_end = timezone.now() + timedelta(days=days)
        qs = (
            Subscription.objects.select_related('user')
            .filter(status=Subscription.Status.TRIAL)
            .filter(Q(gateway_subscription_id__isnull=True) | Q(gateway_subscription_id=''))
            .filter(Q(trial_ends_at__isnull=True) | Q(trial_ends_at__lt=new_end))
        )
        if email:
            qs = qs.filter(user__email__iexact=email.strip())
        changed = 0
        for sub in qs.order_by('trial_ends_at'):
            old = sub.trial_ends_at.date().isoformat() if sub.trial_ends_at else 'none'
            self.stdout.write(f'{sub.user.email}: {old} -> {new_end.date().isoformat()}')
            if not dry_run:
                sub.trial_ends_at = new_end
                sub.save(update_fields=['trial_ends_at', 'updated_at'])
            changed += 1
        verb = 'Would extend' if dry_run else 'Extended'
        self.stdout.write(self.style.SUCCESS(f'{verb} {changed} trial(s) to {new_end.date().isoformat()}.'))
