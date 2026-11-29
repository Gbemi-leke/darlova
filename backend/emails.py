"""
Emails Darlova sends to members.

- Transactional (always sent): verification result, 2-step login codes.
- Alerts (members can switch each off in Settings or with the link in the email):
  new match, messages while away, weekly summary.

Sending happens in a background thread so pages never wait for the mail server.
"""
import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone

log = logging.getLogger(__name__)

SITE = getattr(settings, "SITE_URL", "https://darlova.com")
UNSUB_FIELDS = {"matches": "email_matches", "messages": "email_messages", "weekly": "email_updates"}
MESSAGE_EMAIL_GAP = timedelta(hours=3)   # at most one "you have messages" email every 3 hours
AWAY_FOR = timedelta(minutes=10)         # only email if they haven't been on Darlova for 10 minutes


def unsubscribe_url(user, kind):
    token = signing.dumps({"u": user.pk, "k": kind}, salt="darlova-unsub")
    return SITE + reverse("email_unsubscribe", args=[token])


def _abs(url):
    return url if not url or url.startswith("http") else SITE + url


def send(user, subject, *, headline, lines=(), button_text="", button_url="", image=None, stats=None,
         code=None, kind=None, sync=False):
    """Render the Darlova email layout and send it to one member."""
    if not user.email:
        return
    ctx = {
        "site": SITE, "logo": static("images/app/icon-192.png"), "headline": headline, "lines": list(lines),
        "button_text": button_text, "button_url": _abs(button_url), "image": _abs(image), "stats": stats,
        "code": code, "unsubscribe_url": unsubscribe_url(user, kind) if kind else "",
    }
    html = render_to_string("emails/base.html", ctx)
    text = "\n\n".join([headline, *ctx["lines"], *( [f"{button_text}: {ctx['button_url']}"] if button_url else []),
                        *( [f"Code: {code}"] if code else []), "— Darlova"])
    msg = EmailMultiAlternatives(subject=subject, body=text, to=[user.email])
    msg.attach_alternative(html, "text/html")
    if ctx["unsubscribe_url"]:
        msg.extra_headers["List-Unsubscribe"] = f"<{ctx['unsubscribe_url']}>"

    def go():
        try:
            msg.send()
        except Exception:
            log.exception("Email to %s failed", user.pk)

    if sync or getattr(settings, "EMAIL_SYNC", False):
        go()
    else:
        threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------------------
# The emails
# ---------------------------------------------------------------------------
def send_match(user, other, match):
    if not getattr(user.profile, "email_matches", False):
        return
    send(user, f"You matched with {other.display_name} 💘",
         headline=f"It's a match with {other.display_name}!",
         lines=["You both liked each other. Don't keep them waiting: say hi while the spark is fresh."],
         button_text="Say hi", button_url=f"/messages/?id={match.pk}", image=other.avatar_url, kind="matches")


def send_message_alert(user, sender, match):
    """'You have a new message' — only when they're away, and at most every 3 hours."""
    p = user.profile
    now = timezone.now()
    if not p.email_messages:
        return
    if user.last_seen and now - user.last_seen < AWAY_FOR:
        return  # they're on Darlova right now: the app already shows it
    if p.last_message_email_at and now - p.last_message_email_at < MESSAGE_EMAIL_GAP:
        return
    type(p).objects.filter(pk=p.pk).update(last_message_email_at=now)
    send(user, f"{sender.display_name} sent you a message",
         headline=f"{sender.display_name} sent you a message",
         lines=["Open Darlova to read it and reply."],
         button_text="Read message", button_url=f"/messages/?id={match.pk}", image=sender.avatar_url, kind="messages")


def send_verification_result(v):
    if v.status == "approved":
        send(v.user, "You're verified on Darlova ✅", headline="You're verified!",
             lines=["Your blue badge now shows on your profile, so people know you're really you."],
             button_text="See your profile", button_url="/my-profile/", sync=False)
    else:
        send(v.user, "About your Darlova verification", headline="We couldn't verify you yet",
             lines=[v.note, "Take a new selfie copying the pose, with your face clearly visible and good light."],
             button_text="Try again", button_url="/my-profile/")


def send_login_code(user, code):
    send(user, f"{code} is your Darlova login code", headline="Your login code",
         lines=["Enter this code to finish logging in. It works for 10 minutes.",
                "If you didn't just try to log in, change your password now."], code=code, sync=True)


def send_weekly_summary(user):
    """Monday email: last week's likes, views and matches. Skipped when nothing happened."""
    from backend.context_processors import unread_counts
    from backend.models import Like, Match, ProfileView

    if not user.profile.email_updates:
        return False
    week = timezone.now() - timedelta(days=7)
    likes = Like.objects.filter(to_user=user, kind__in=["like", "super"], created_at__gte=week).count()
    views = ProfileView.objects.filter(viewed=user, viewed_at__gte=week).count()
    matches = Match.for_user(user).filter(created_at__gte=week).count()
    unread = unread_counts(user)["unread_messages"]
    if not (likes or views or matches or unread):
        return False
    lines = [f"Here's your week on Darlova, {user.display_name}."]
    if unread:
        lines.append(f"You have {unread} unread message{'s' if unread != 1 else ''} waiting.")
    send(user, "Your week on Darlova 💌", headline="Your week on Darlova", lines=lines,
         stats=[("Likes", likes), ("Profile views", views), ("Matches", matches)],
         button_text="Open Darlova", button_url="/discover/", kind="weekly")
    return True
