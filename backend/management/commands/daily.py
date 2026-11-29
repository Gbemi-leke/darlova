from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    """
    Run once a day by a cron job:
        python manage.py daily
    - backs up the database and photos (keeps 14 days)
    - Mondays: sends the weekly summary emails
    - deletes verification selfies 90 days after review (as the privacy policy promises)
    - tidies old call data and expired logins
    """
    help = "Daily jobs: backup, weekly summary (Mondays), clean-up."

    def add_arguments(self, parser):
        parser.add_argument("--no-backup", action="store_true")
        parser.add_argument("--weekly", action="store_true", help="Send the weekly summary today, whatever the day.")

    def handle(self, *args, **opts):
        from django.contrib.auth import get_user_model

        from backend import emails
        from backend.api import _finish_call
        from backend.models import Call, CallSignal, Verification

        if not opts["no_backup"]:
            call_command("backup")

        now = timezone.now()
        if opts["weekly"] or timezone.localtime(now).weekday() == 0:
            sent = 0
            for user in get_user_model().objects.filter(is_active=True, profile__email_updates=True).select_related("profile"):
                sent += bool(emails.send_weekly_summary(user))
            self.stdout.write(f"Weekly summaries sent: {sent}")

        old = list(Verification.objects.filter(reviewed_at__lt=now - timedelta(days=90)).exclude(selfie=""))
        for v in old:
            v.selfie.delete(save=True)
        self.stdout.write(f"Old verification selfies deleted: {len(old)}")

        for c in Call.objects.filter(status__in=[Call.RINGING, Call.ACCEPTED], created_at__lt=now - timedelta(hours=3)):
            _finish_call(c, Call.MISSED if c.status == Call.RINGING else Call.ENDED)
        n, _ = CallSignal.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
        self.stdout.write(f"Old call data removed: {n}")

        call_command("clearsessions")
        self.stdout.write(self.style.SUCCESS("Daily jobs done."))
