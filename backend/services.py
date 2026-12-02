"""Shared dating logic used by the dashboard pages and the JSON API."""

from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.templatetags.static import static
from django.utils import timezone

from .models import Block, Like, Match, Notification

User = get_user_model()


# ---------------------------------------------------------------------------
# Time / presence
# ---------------------------------------------------------------------------
def ago(dt):
    """'just now', '5m', '3h', 'Yesterday', '12 Nov'."""
    if not dt:
        return ""
    secs = (timezone.now() - dt).total_seconds()
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    if secs < 172800:
        return "Yesterday"
    return timezone.localtime(dt).strftime("%-d %b")


def ago_phrase(dt):
    """'just now', '5m ago', 'yesterday', 'on 12 Nov' — for use inside a sentence."""
    a = ago(dt)
    if a == "just now":
        return a
    if a == "Yesterday":
        return "yesterday"
    if a[-1] in "mh" and a[:-1].isdigit():
        return f"{a} ago"
    return f"on {a}"


def presence(user):
    """What other members see about someone's activity (respects 'Show online status')."""
    profile = getattr(user, "profile", None)
    if profile and not profile.show_online:
        return {"online": False, "status": ""}
    if user.is_online:
        return {"online": True, "status": "Online now"}
    if user.last_seen:
        return {"online": False, "status": f"Active {ago_phrase(user.last_seen)}"}
    return {"online": False, "status": ""}


# ---------------------------------------------------------------------------
# Serialising members for the page scripts
# ---------------------------------------------------------------------------
def photo_urls(user):
    urls = [p.image.url for p in user.photos.all()]
    return urls or [static("images/users/default-avatar.png")]


def compatibility(me, other):
    """A friendly 50–99% score from shared interests, intentions and city."""
    mp, op = getattr(me, "profile", None), getattr(other, "profile", None)
    if not mp or not op:
        return 60
    shared = len(set(mp.interests) & set(op.interests))
    score = 52 + shared * 8 + (10 if mp.looking_for and mp.looking_for == op.looking_for else 0) + (
        8 if mp.city == op.city else 0)
    return max(50, min(99, score))


def member_card(user, viewer=None, full=False):
    p = user.profile
    data = {
        "id": user.pk,
        "name": user.display_name,
        "age": p.age,
        "city": p.city,
        "job": p.job_title,
        "bio": p.bio,
        "interests": p.interests,
        "verified": p.is_verified,
        "photos": photo_urls(user),
        "looking": p.get_looking_for_display() if p.looking_for else "",
        **presence(user),
    }
    data["img"] = data["photos"][0]
    if viewer is not None and viewer.pk != user.pk:
        data["compat"] = compatibility(viewer, user)
        data["shared"] = sorted(set(viewer.profile.interests) & set(p.interests)) if hasattr(viewer, "profile") else []
    if full:
        data.update({
            "height": p.height,
            "education": p.education,
            "languages": p.languages,
            "prompts": p.prompts,
            "joined": user.date_joined.strftime("%B %Y"),
        })
    return data


# ---------------------------------------------------------------------------
# Who can see whom
# ---------------------------------------------------------------------------
def blocked_ids(user):
    """Members hidden from `user` because either side blocked the other."""
    ids = set(Block.objects.filter(blocker=user).values_list("blocked_id", flat=True))
    ids |= set(Block.objects.filter(blocked=user).values_list("blocker_id", flat=True))
    return ids


def is_blocked(u1, u2):
    return Block.objects.filter(Q(blocker=u1, blocked=u2) | Q(blocker=u2, blocked=u1)).exists()


def _years_ago(n):
    today = date.today()
    try:
        return today.replace(year=today.year - n)
    except ValueError:  # 29 February
        return today.replace(year=today.year - n, day=28)


def _gender_for(show_me):
    return {"women": ["woman"], "men": ["man"]}.get(show_me)


def discover_queryset(user, *, age_min=None, age_max=None, same_city=None, verified=False, online=False):
    """Members `user` hasn't decided on yet, who match both people's 'Show me' settings."""
    me = user.profile
    acted = Like.objects.filter(from_user=user).values_list("to_user_id", flat=True)
    qs = (User.objects.filter(is_active=True, profile__isnull=False, profile__is_visible=True, photos__isnull=False)
          .exclude(pk=user.pk).exclude(pk__in=acted).exclude(pk__in=blocked_ids(user))
          .distinct())

    genders = _gender_for(me.show_me)
    if genders:
        qs = qs.filter(profile__gender__in=genders)
    # ...and they must want to see someone like me
    qs = qs.filter(Q(profile__show_me="everyone") | Q(profile__show_me={"woman": "women", "man": "men"}.get(me.gender, "everyone")))

    age_min = age_min if age_min is not None else me.age_min
    age_max = age_max if age_max is not None else me.age_max
    # age >= age_min  <=>  born on/before today minus age_min years
    # age <= age_max  <=>  born after today minus (age_max + 1) years
    qs = qs.filter(profile__date_of_birth__lte=_years_ago(age_min),
                   profile__date_of_birth__gt=_years_ago(age_max + 1))

    if same_city if same_city is not None else not me.global_mode:
        qs = qs.filter(profile__city=me.city)
    if verified:
        qs = qs.filter(profile__is_verified=True)
    if online:
        window = timezone.now() - timedelta(seconds=getattr(settings, "ONLINE_WINDOW_SECONDS", 180))
        qs = qs.filter(last_seen__gte=window, profile__show_online=True)

    # Super-likers and people who already liked me first, then the most recently active.
    liked_me = Like.objects.filter(to_user=user, kind__in=[Like.LIKE, Like.SUPER]).values_list("from_user_id", flat=True)
    return qs.select_related("profile").prefetch_related("photos"), set(liked_me)


def _today_start():
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


def live_stats(user):
    """Numbers on the dashboard that change as members act (polled by the page)."""
    from .models import ProfileView  # local import: avoid a cycle at module load

    today = _today_start()
    week = timezone.now() - timedelta(days=7)
    likes = [Like.LIKE, Like.SUPER]
    matches = Match.for_user(user)
    return {
        "likes_sent_today": Like.objects.filter(from_user=user, kind__in=likes, created_at__gte=today).count(),
        "likes_received_today": Like.objects.filter(to_user=user, kind__in=likes, created_at__gte=today).count(),
        "matches_today": matches.filter(created_at__gte=today).count(),
        "likes_left": likes_left_today(user),
        "views_7d": ProfileView.objects.filter(viewed=user, viewed_at__gte=week).count(),
        "likes_7d": Like.objects.filter(to_user=user, kind__in=likes, created_at__gte=week).count(),
        "matches_7d": matches.filter(created_at__gte=week).count(),
    }


def likes_left_today(user):
    start = _today_start()
    used = Like.objects.filter(from_user=user, kind__in=[Like.LIKE, Like.SUPER], created_at__gte=start).count()
    return max(0, getattr(settings, "DAILY_LIKE_LIMIT", 50) - used)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
PUSH_TITLES = {
    "match": "It's a match! 💘",
    "like": "Someone likes you ❤️",
    "super": "You got a super like ⭐",
    "system": "Darlova",
}


def notify(user, kind, text, actor=None, link="", push_body=None, push_tag=None):
    """Save an in-app notification and, if they turned it on, send it to their phone too."""
    prefs = getattr(user, "profile", None)
    if prefs:
        if kind == "match" and not prefs.notify_matches:
            return
        if kind in ("like", "super") and not prefs.notify_likes:
            return
        if kind == "msg" and not prefs.notify_messages:
            return
    if kind == "msg" and actor:
        # One "sent you a message" row per person, moved back to the top on each new message.
        n = Notification.objects.filter(user=user, actor=actor, kind="msg").first()
        if n:
            n.text, n.created_at, n.is_read = text, timezone.now(), False
            n.save(update_fields=["text", "created_at", "is_read"])
        else:
            Notification.objects.create(user=user, actor=actor, kind=kind, text=text, link=link)
    else:
        Notification.objects.create(user=user, actor=actor, kind=kind, text=text, link=link)

    if kind == "view":
        return  # profile views stay in the app; a phone alert for each would be too much
    from . import push
    from .context_processors import unread_counts

    if kind == "msg" and actor:
        title, body = actor.display_name, push_body or text
    else:
        title = PUSH_TITLES.get(kind, "Darlova")
        body = {"like": "Open Darlova to see who.", "super": "Someone really wants to meet you. Open Darlova to see who."}.get(kind, text)
    c = unread_counts(user)
    urgent = kind in ("msg", "match")
    send = lambda: push.send(user, title, body, url=link or "/notifications/", tag=push_tag or kind,  # noqa: E731
                             badge_count=c["unread_messages"] + c["unread_notifications"], urgent=urgent,
                             # messages and matches go out right away inside the request: on shared hosting a
                             # background thread can sit paused until the next visit, which made them arrive late
                             sync=urgent)
    # after the database change is saved, so a slow push never holds the database lock
    transaction.on_commit(send)


@transaction.atomic
def swipe(user, target, kind):
    """Record a like / super like / pass. Returns the Match if one was created."""
    if kind not in (Like.LIKE, Like.SUPER, Like.PASS):
        raise ValueError("Unknown action.")
    if target.pk == user.pk or is_blocked(user, target):
        raise ValueError("You can't do that.")
    if kind != Like.PASS and likes_left_today(user) <= 0:
        raise PermissionError("You're out of likes for today. They reset at midnight.")

    Like.objects.update_or_create(from_user=user, to_user=target, defaults={"kind": kind})
    if kind == Like.PASS:
        return None

    theirs = Like.objects.filter(from_user=target, to_user=user, kind__in=[Like.LIKE, Like.SUPER]).exists()
    if not theirs:
        notify(target, kind, f"Someone {'super ' if kind == Like.SUPER else ''}liked you{' ⭐' if kind == Like.SUPER else ''}",
               actor=None, link="/matches/?tab=liked")
        return None

    a, b = Match.pair(user, target)
    try:
        match, created = Match.objects.get_or_create(user_a=a, user_b=b)
    except IntegrityError:
        match, created = Match.objects.get(user_a=a, user_b=b), False
    if created:
        setattr(match, f"seen_{match.side(user)}", True)
        match.save(update_fields=["seen_a", "seen_b"])
        notify(target, "match", f"{user.display_name} matched with you. Say hi!", actor=user,
               link=f"/messages/?id={match.pk}")
        from . import emails
        emails.send_match(target, user, match)
    return match


def unmatch(user, match):
    other = match.other(user)
    match.delete()  # also deletes the conversation
    Like.objects.filter(from_user=user, to_user=other).update(kind=Like.PASS)


def block(user, target):
    Block.objects.get_or_create(blocker=user, blocked=target)
    m = Match.between(user, target)
    if m:
        m.delete()
    Like.objects.update_or_create(from_user=user, to_user=target, defaults={"kind": Like.PASS})


# ---------------------------------------------------------------------------
# "Why is Discover empty?" — plain-English reasons for the empty deck
# ---------------------------------------------------------------------------
SHOW_LABEL = {"women": "women", "men": "men", "everyone": "everyone"}


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def discover_reasons(user, *, age_min, age_max, same_city, verified=False, online=False):
    """Count the members Discover skipped, by the first rule that hid each one."""
    me = user.profile
    others = list(User.objects.filter(is_active=True, profile__isnull=False).exclude(pk=user.pk)
                  .select_related("profile").prefetch_related("photos"))
    blocked = blocked_ids(user)
    decided = dict(Like.objects.filter(from_user=user).values_list("to_user_id", "kind"))
    my_gender_word = {"woman": "women", "man": "men"}.get(me.gender, "")
    window = timezone.now() - timedelta(seconds=getattr(settings, "ONLINE_WINDOW_SECONDS", 180))

    counts = {k: 0 for k in ("blocked", "liked", "passed", "hidden", "nophoto", "you_show", "they_show",
                             "age", "city", "verified", "online")}
    for o in others:
        p = o.profile
        if o.pk in blocked:
            counts["blocked"] += 1
        elif decided.get(o.pk) in (Like.LIKE, Like.SUPER):
            counts["liked"] += 1
        elif decided.get(o.pk) == Like.PASS:
            counts["passed"] += 1
        elif not p.is_visible:
            counts["hidden"] += 1
        elif not o.photos.all():
            counts["nophoto"] += 1
        elif not me.shows(p.gender):
            counts["you_show"] += 1
        elif not p.shows(me.gender):
            counts["they_show"] += 1
        elif p.age is None or not age_min <= p.age <= age_max:
            counts["age"] += 1
        elif same_city and p.city != me.city:
            counts["city"] += 1
        elif verified and not p.is_verified:
            counts["verified"] += 1
        elif online and not (o.last_seen and o.last_seen >= window and p.show_online):
            counts["online"] += 1

    c = counts
    reasons = []
    if not others:
        reasons.append({"text": "You're one of the first members. Invite friends to join Darlova!", "fix": None})
    if c["you_show"]:
        reasons.append({"text": f"{_plural(c['you_show'], 'person', 'people')} not shown because you're set to see "
                                f"{SHOW_LABEL.get(me.show_me, me.show_me)} only.", "fix": "settings"})
    if c["they_show"]:
        reasons.append({"text": f"{_plural(c['they_show'], 'person is', 'people are')} not looking for "
                                f"{my_gender_word or 'people like you'}.", "fix": None})
    if c["age"]:
        reasons.append({"text": f"{_plural(c['age'], 'person is', 'people are')} outside your {age_min}–{age_max} age range.",
                        "fix": "filters"})
    if c["city"]:
        reasons.append({"text": f"{_plural(c['city'], 'person is', 'people are')} outside {me.city}.", "fix": "filters"})
    if c["verified"] or c["online"]:
        reasons.append({"text": f"{_plural(c['verified'] + c['online'], 'person is', 'people are')} hidden by your "
                                "'Verified only' / 'Online now' filters.", "fix": "filters"})
    if c["liked"]:
        reasons.append({"text": f"You already liked {_plural(c['liked'], 'person', 'people')}. "
                                "If they like you back, you'll match.", "fix": None})
    if c["passed"]:
        reasons.append({"text": f"You passed on {_plural(c['passed'], 'person', 'people')}.", "fix": "passes"})
    if c["hidden"]:
        reasons.append({"text": f"{_plural(c['hidden'], 'person has', 'people have')} paused their profile.", "fix": None})
    return reasons


def search_members(user, q, limit=30):
    """Find members by first name. Matches always show; others only if Discover could show them."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    matched = {m.other(user).pk: m.pk for m in Match.for_user(user).select_related("user_a", "user_b")}
    blocked = blocked_ids(user)
    me = user.profile
    qs = (User.objects.filter(is_active=True, profile__isnull=False, first_name__icontains=q, photos__isnull=False)
          .exclude(pk=user.pk).exclude(pk__in=blocked)
          .select_related("profile").prefetch_related("photos").distinct()[:200])
    results = []
    for u in qs:
        p = u.profile
        is_match = u.pk in matched
        if not is_match and not (p.is_visible and me.shows(p.gender) and p.shows(me.gender)):
            continue
        card = member_card(u, viewer=user)
        card["match_id"] = matched.get(u.pk)
        results.append(card)
    results.sort(key=lambda c: (c["match_id"] is None, not c["online"], c["name"].lower()))
    return results[:limit]


def send_announcement(announcement):
    """Deliver an admin announcement to members' notifications (and phones). Returns how many got it."""
    from . import push

    members = User.objects.filter(is_active=True, profile__isnull=False)
    if announcement.audience == "selected":
        members = members.filter(pk__in=announcement.recipients.values("pk"))
    members = list(members)
    text = f"{announcement.title}: {announcement.message}"
    Notification.objects.bulk_create(
        [Notification(user=u, kind="system", text=text[:200], link=announcement.link) for u in members],
        batch_size=500)
    if announcement.send_push:
        push.send(members, announcement.title, announcement.message, url=announcement.link or "/notifications/",
                  tag=f"announcement-{announcement.pk}")
    announcement.sent_at = timezone.now()
    announcement.sent_count = len(members)
    announcement.save(update_fields=["sent_at", "sent_count"])
    return len(members)


# ---------------------------------------------------------------------------
# Selfie verification
# ---------------------------------------------------------------------------
def latest_verification(user):
    from .models import Verification
    return Verification.objects.filter(user=user).first()


def approve_verification(v):
    from .models import Verification
    v.status, v.reviewed_at, v.note = Verification.APPROVED, timezone.now(), ""
    v.save(update_fields=["status", "reviewed_at", "note"])
    p = v.user.profile
    p.is_verified = True
    p.save(update_fields=["is_verified"])
    notify(v.user, "system", "You're verified! Your blue badge is now on your profile.", link="/my-profile/")
    from . import emails
    emails.send_verification_result(v)


def reject_verification(v, note=""):
    from .models import Verification
    v.status, v.reviewed_at = Verification.REJECTED, timezone.now()
    v.note = note or v.note or "We couldn't match your selfie to your profile photos."
    v.save(update_fields=["status", "reviewed_at", "note"])
    notify(v.user, "system", f"Verification not approved: {v.note} You can try again.", link="/my-profile/")
    from . import emails
    emails.send_verification_result(v)


# ---------------------------------------------------------------------------
# Moderation
# ---------------------------------------------------------------------------
def suspend(user, reason="Breaking the community guidelines"):
    """Block the account: can't log in, hidden everywhere, logged out on every device."""
    from django.contrib.sessions.models import Session
    user.is_active = False
    user.save(update_fields=["is_active"])
    if hasattr(user, "profile"):
        user.profile.suspended_reason = reason[:200]
        user.profile.save(update_fields=["suspended_reason"])
    for s in Session.objects.filter(expire_date__gt=timezone.now()):
        if str(s.get_decoded().get("_auth_user_id")) == str(user.pk):
            s.delete()


def unsuspend(user):
    user.is_active = True
    user.save(update_fields=["is_active"])
    if hasattr(user, "profile"):
        user.profile.suspended_reason = ""
        user.profile.save(update_fields=["suspended_reason"])


def warn(user, text):
    notify(user, "system", f"Warning from the Darlova team: {text}", link="/guidelines/")
