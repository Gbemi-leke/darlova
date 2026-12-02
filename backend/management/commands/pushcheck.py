"""Check push notifications for one member:  python manage.py pushcheck someone@email.com"""
import json
from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand

from frontend.models import User


class Command(BaseCommand):
    help = "Shows a member's push devices and sends each one a test alert, printing the result."

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, email, **opts):
        from backend import push
        from backend.models import PushSubscription

        ok = lambda m: self.stdout.write(self.style.SUCCESS("✔ " + m))  # noqa: E731
        bad = lambda m: self.stdout.write(self.style.ERROR("✘ " + m))  # noqa: E731

        if not push.enabled():
            return bad("VAPID keys are missing from .env. Run: python manage.py vapid_keys")
        ok("VAPID keys are set")
        try:
            from pywebpush import WebPushException, webpush
        except ImportError:
            return bad("pywebpush isn't installed. Run: pip install -r requirements.txt")
        ok("pywebpush is installed")

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return bad(f"No member with email {email}")
        subs = list(PushSubscription.objects.filter(user=user))
        if not subs:
            return bad(f"{email} has no devices with notifications on. On the phone: open Darlova from the "
                       "Home Screen icon → Settings → Notifications → This device → turn on.")
        payload = json.dumps({"title": "Darlova test 🔔", "body": "Push notifications reach this device.",
                              "url": "/settings/", "tag": "pushcheck"})
        for s in subs:
            host = urlparse(s.endpoint).netloc
            kind = "iPhone/Mac Safari" if "apple.com" in host else "Android/Chrome" if "google" in host else host
            try:
                webpush(subscription_info={"endpoint": s.endpoint, "keys": {"p256dh": s.p256dh, "auth": s.auth}},
                        data=payload, vapid_private_key=settings.VAPID_PRIVATE_KEY,
                        vapid_claims={"sub": settings.VAPID_SUBJECT}, ttl=60, timeout=10,
                        headers={"Urgency": "high"})
                ok(f"Sent to {kind} (device #{s.pk}) — it should show on that device now")
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                text = getattr(e.response, "text", "")[:200] if e.response is not None else str(e)
                bad(f"{kind} (device #{s.pk}) refused: {code} {text}")
                if code in (404, 410):
                    s.delete()
                    self.stdout.write("   That subscription is dead and was removed. Turn notifications on again on the phone.")
                elif code == 403:
                    self.stdout.write("   The VAPID keys changed since the phone subscribed. Turn notifications off and on again on the phone.")
                elif code == 400 and "apple" in host:
                    self.stdout.write("   Apple rejected it: check VAPID_SUBJECT in .env is mailto:you@darlova.com or https://darlova.com")
            except Exception as e:
                bad(f"{kind} (device #{s.pk}): the server couldn't reach the push service: {e}")
                self.stdout.write("   Your host may block outgoing connections. Ask Namecheap support to allow HTTPS to "
                                  "web.push.apple.com and fcm.googleapis.com.")
