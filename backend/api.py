"""JSON endpoints used by the dashboard page scripts (all need a logged-in member)."""

import json
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import logout, password_validation, update_session_auth_hash
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Max, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from frontend.backends import normalize_phone
from frontend.forms import CITY_CHOICES, INTEREST_CHOICES, process_photo
from frontend.models import Photo, Profile, User

from . import services
from .context_processors import unread_counts
from .models import Block, Call, CallSignal, Like, Match, Message, Notification, Report
from .views import HEIGHT_CHOICES, PROMPT_CHOICES

MAX_PHOTOS = 6


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def api(view):
    """Logged-in members only; turns errors into {"error": "..."} JSON."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Please log in again."}, status=401)
        if not hasattr(request.user, "profile"):
            return JsonResponse({"error": "This account has no dating profile."}, status=403)
        try:
            return view(request, *args, **kwargs)
        except ValidationError as e:
            return JsonResponse({"error": " ".join(e.messages)}, status=400)
        except PermissionError as e:
            return JsonResponse({"error": str(e)}, status=403)
        except ValueError as e:
            return JsonResponse({"error": str(e) or "Something went wrong."}, status=400)
    return wrapper


def body(request):
    """Accepts JSON bodies and normal form posts."""
    if request.content_type == "application/json":
        try:
            return json.loads(request.body or b"{}")
        except json.JSONDecodeError:
            raise ValueError("Invalid request.")
    return request.POST


def ok(**data):
    return JsonResponse({"ok": True, **data})


def get_member(pk):
    try:
        return User.objects.select_related("profile").get(pk=int(pk), is_active=True, profile__isnull=False)
    except (User.DoesNotExist, ValueError, TypeError):
        raise ValueError("That member isn't available.")


def as_bool(v):
    return v in (True, "true", "1", "on", 1)


# ---------------------------------------------------------------------------
# Badges / heartbeat
# ---------------------------------------------------------------------------
@require_GET
@api
def pulse(request):
    """Polled every ~15s on dashboard pages: keeps you 'online', refreshes badges, live stats
    and the newest notification (for the in-app alert)."""
    n = Notification.objects.filter(user=request.user, is_read=False).exclude(kind="view").select_related("actor").first()
    latest = None
    if n:
        latest = {"key": f"{n.pk}-{int(n.created_at.timestamp())}", "kind": n.kind, "text": n.text,
                  "link": f"/notifications/{n.pk}/open/", "img": n.actor.avatar_url if n.actor else None}
    return ok(**unread_counts(request.user), stats=services.live_stats(request.user), latest=latest)


# ---------------------------------------------------------------------------
# Push notifications
# ---------------------------------------------------------------------------
@require_GET
@api
def push_key(request):
    from . import push
    return ok(key=settings.VAPID_PUBLIC_KEY if push.enabled() else None)


@require_POST
@api
def push_subscribe(request):
    from .models import PushSubscription
    d = body(request)
    endpoint = str(d.get("endpoint", ""))
    keys = d.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("Invalid subscription.")
    PushSubscription.objects.update_or_create(endpoint=endpoint[:500], defaults={
        "user": request.user, "p256dh": str(keys["p256dh"])[:200], "auth": str(keys["auth"])[:100],
        "user_agent": request.META.get("HTTP_USER_AGENT", "")[:300]})
    return ok()


@require_POST
@api
def push_unsubscribe(request):
    from .models import PushSubscription
    PushSubscription.objects.filter(user=request.user, endpoint=str(body(request).get("endpoint", ""))).delete()
    return ok()


@require_POST
@api
def push_test(request):
    from . import push
    if not push.enabled():
        raise ValueError("Push notifications aren't set up on the server yet.")
    if not request.user.push_subscriptions.exists():
        raise ValueError("Turn on notifications on this phone first.")
    push.send(request.user, "Notifications are on ✅", "This is how Darlova will tell you about new messages.",
              url="/messages/", tag="test")
    return ok()


@require_POST
@api
def notifications_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return ok(**unread_counts(request.user))


# ---------------------------------------------------------------------------
# Discover
# ---------------------------------------------------------------------------
@require_GET
@api
def discover(request):
    g = request.GET
    age_min = max(18, min(int(g.get("min") or request.user.profile.age_min), 99))
    age_max = max(age_min, min(int(g.get("max") or request.user.profile.age_max), 99))
    same_city = None if g.get("global") is None else not as_bool(g.get("global"))
    qs, liked_me = services.discover_queryset(
        request.user, age_min=age_min, age_max=age_max, same_city=same_city,
        verified=as_bool(g.get("verified")), online=as_bool(g.get("online")))
    people = list(qs.order_by("-last_seen")[:60])
    people.sort(key=lambda u: (u.pk not in liked_me,))  # people who liked you first
    reasons = []
    if not people:  # explain the empty deck in plain English
        reasons = services.discover_reasons(
            request.user, age_min=age_min, age_max=age_max,
            same_city=(not request.user.profile.global_mode) if same_city is None else same_city,
            verified=as_bool(g.get("verified")), online=as_bool(g.get("online")))
    return ok(people=[services.member_card(u, viewer=request.user) for u in people[:30]],
              likesLeft=services.likes_left_today(request.user), reasons=reasons)


@require_POST
@api
def reset_passes(request):
    """Let people you passed on appear in Discover again."""
    n, _ = Like.objects.filter(from_user=request.user, kind=Like.PASS).exclude(
        to_user_id__in=services.blocked_ids(request.user)).delete()
    return ok(count=n)


@require_GET
@api
def search(request):
    return ok(results=services.search_members(request.user, request.GET.get("q")))


@require_POST
@api
def swipe(request):
    data = body(request)
    target = get_member(data.get("user_id"))
    match = services.swipe(request.user, target, data.get("action"))
    resp = {"likesLeft": services.likes_left_today(request.user), "match": None,
            "stats": services.live_stats(request.user)}
    if match:
        resp["match"] = {"id": match.pk, "name": target.display_name, "img": target.avatar_url,
                         "interests": target.profile.interests[:3]}
    return ok(**resp)


@require_POST
@api
def save_filters(request):
    data = body(request)
    p = request.user.profile
    p.age_min = max(18, min(int(data.get("min", p.age_min)), 99))
    p.age_max = max(p.age_min, min(int(data.get("max", p.age_max)), 99))
    if "global" in data:
        p.global_mode = as_bool(data.get("global"))
    p.save(update_fields=["age_min", "age_max", "global_mode"])
    return ok()


# ---------------------------------------------------------------------------
# Matches, blocking, reporting
# ---------------------------------------------------------------------------
@require_POST
@api
def unmatch(request):
    match = get_object_or_404(Match.for_user(request.user), pk=body(request).get("match_id"))
    services.unmatch(request.user, match)
    return ok()


@require_POST
@api
def block(request):
    services.block(request.user, get_member(body(request).get("user_id")))
    return ok()


@require_POST
@api
def unblock(request):
    Block.objects.filter(blocker=request.user, blocked_id=body(request).get("user_id")).delete()
    return ok()


@require_POST
@api
def report(request):
    data = body(request)
    target = get_member(data.get("user_id"))
    reason = data.get("reason")
    if reason not in dict(Report.REASONS):
        raise ValueError("Please choose a reason.")
    Report.objects.create(reporter=request.user, reported=target, reason=reason,
                          details=str(data.get("details", ""))[:1000])
    if as_bool(data.get("block")):
        services.block(request.user, target)
    return ok()


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------
def _msg(m, me, read_receipts_ok):
    mine = m.sender_id == me.pk
    reply = None
    if m.reply_to_id and m.reply_to:
        reply = {"id": m.reply_to_id, "mine": m.reply_to.sender_id == me.pk,
                 "body": "Message unsent" if m.reply_to.is_deleted else (m.reply_to.body[:120] or ("📷 Photo" if m.reply_to.image else ""))}
    return {
        "id": m.pk,
        "mine": mine,
        "image": f"/api/messages/{m.pk}/image/" if m.image and not m.is_deleted else None,
        "call": m.call or None,
        "body": "" if m.is_deleted else m.body,
        "deleted": m.is_deleted,
        "reply": reply,
        "reaction": m.reaction,
        "edited": bool(m.edited_at) and not m.is_deleted,
        "at": m.created_at.isoformat(),
        "read": bool(m.read_at) and mine and read_receipts_ok,
    }


def _call_label(call):
    if not call:
        return ""
    kind, status, secs = (call.split(":") + ["", "", "0"])[:3]
    name = "Video call" if kind == "video" else "Voice call"
    if status == "answered":
        s = int(secs or 0)
        return f"{name} · {s // 60}:{s % 60:02d}"
    return f"Missed {name.lower()}" if status == "missed" else f"{name} {status}"


def _conversation(match, me):
    other = match.other(me)
    msgs = match.visible_messages(me)
    last = msgs.last()
    unread = msgs.filter(read_at__isnull=True, is_deleted=False).exclude(sender=me).count()
    if last:
        text = "Message unsent" if last.is_deleted else (last.body or ("📷 Photo" if last.image else _call_label(last.call)))
        preview = ("You: " if last.sender_id == me.pk and not last.call else "") + text
    else:
        preview = ""
    return {
        "id": match.pk,
        "user": {"id": other.pk, "name": other.display_name, "age": other.profile.age, "img": other.avatar_url,
                 "interests": other.profile.interests[:3], **services.presence(other)},
        "last": preview[:90],
        "lastAt": (last.created_at if last else match.created_at).isoformat(),
        "unread": unread,
        "typing": match.is_typing(other),
        "new": not getattr(match, f"seen_{match.side(me)}"),
    }


@require_GET
@api
def chats(request):
    me = request.user
    matches = (Match.for_user(me).select_related("user_a__profile", "user_b__profile")
               .prefetch_related("user_a__photos", "user_b__photos"))
    convs = [_conversation(m, me) for m in matches]
    convs.sort(key=lambda c: c["lastAt"], reverse=True)
    return ok(chats=convs)


def _my_match(request, match_id):
    match = get_object_or_404(Match.objects.select_related("user_a__profile", "user_b__profile"), pk=match_id)
    if not match.has(request.user):
        raise ValueError("That conversation isn't available.")
    return match


@require_GET
@api
def chat_messages(request, match_id):
    """New messages since ?after=<id>, plus read receipts, typing and online status."""
    me = request.user
    match = _my_match(request, match_id)
    other = match.other(me)

    # Opening a chat marks their messages as read (and the match as seen).
    now = timezone.now()
    match.messages.filter(read_at__isnull=True).exclude(sender=me).update(read_at=now)
    side = match.side(me)
    if not getattr(match, f"seen_{side}"):
        setattr(match, f"seen_{side}", True)
        match.save(update_fields=[f"seen_{side}"])
    Notification.objects.filter(user=me, actor=other, kind__in=["msg", "match"], is_read=False).update(is_read=True)

    msgs = match.visible_messages(me).select_related("reply_to")
    after = request.GET.get("after")
    full = not after
    if not full:
        msgs = msgs.filter(pk__gt=int(after))
    msgs = list(msgs.order_by("-id")[:200])[::-1]

    receipts_ok = other.profile.read_receipts and me.profile.read_receipts
    mine_read = match.messages.filter(sender=me, read_at__isnull=False).aggregate(m=Max("id"))["m"] if receipts_ok else None

    # Reactions / unsends on older messages: send the recent window so the page can refresh them.
    changed = []
    if not full:
        recent = match.visible_messages(me).filter(
            Q(is_deleted=True) | ~Q(reaction="") | Q(edited_at__isnull=False)).order_by("-id")[:50]
        changed = [{"id": m.pk, "reaction": m.reaction, "deleted": m.is_deleted,
                    "edited": bool(m.edited_at), "body": "" if m.is_deleted else m.body} for m in recent]

    return ok(
        messages=[_msg(m, me, receipts_ok) for m in msgs],
        readUpTo=mine_read,
        typing=match.is_typing(other),
        user={"id": other.pk, "name": other.display_name, "age": other.profile.age, "img": other.avatar_url,
              "interests": other.profile.interests[:3], "matched": services.ago_phrase(match.created_at),
              **services.presence(other)},
        changed=changed,
    )


@require_POST
@api
def chat_send(request, match_id):
    me = request.user
    match = _my_match(request, match_id)
    other = match.other(me)
    if services.is_blocked(me, other):
        raise PermissionError("You can't message this member.")
    data = body(request)
    text = str(data.get("body", "")).strip()
    if not text:
        raise ValueError("Type a message first.")
    if len(text) > 2000:
        raise ValueError("Messages can be up to 2,000 characters.")
    reply_to = None
    if data.get("reply_to"):
        reply_to = match.messages.filter(pk=data.get("reply_to")).first()

    with transaction.atomic():
        msg = Message.objects.create(match=match, sender=me, body=text, reply_to=reply_to)
        side = match.side(me)
        setattr(match, f"typing_{side}_until", None)
        match.last_message_at = msg.created_at
        match.save(update_fields=[f"typing_{side}_until", "last_message_at"])
    services.notify(other, "msg", f"{me.display_name} sent you a message", actor=me, link=f"/messages/?id={match.pk}",
                    push_body=text if len(text) <= 120 else text[:117] + "…", push_tag=f"chat-{match.pk}")
    from . import emails
    emails.send_message_alert(other, me, match)
    return ok(message=_msg(msg, me, False))


@require_POST
@api
def chat_typing(request, match_id):
    match = _my_match(request, match_id)
    side = match.side(request.user)
    until = timezone.now() + timedelta(seconds=5) if as_bool(body(request).get("typing", True)) else None
    Match.objects.filter(pk=match.pk).update(**{f"typing_{side}_until": until})
    return ok()


@require_POST
@api
def chat_clear(request, match_id):
    match = _my_match(request, match_id)
    Match.objects.filter(pk=match.pk).update(**{f"cleared_{match.side(request.user)}_at": timezone.now()})
    return ok()


@require_POST
@api
def message_react(request, msg_id):
    msg = get_object_or_404(Message.objects.select_related("match"), pk=msg_id)
    if not msg.match.has(request.user) or msg.sender_id == request.user.pk or msg.is_deleted:
        raise ValueError("You can only react to messages you received.")
    emoji = str(body(request).get("emoji", "❤️"))[:8]
    if emoji not in REACTIONS:
        raise ValueError("Pick one of the reactions.")
    msg.reaction = "" if msg.reaction == emoji else emoji
    msg.save(update_fields=["reaction"])
    return ok(reaction=msg.reaction)


REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"]
EDIT_MINUTES = 15  # like WhatsApp: you can fix a message for 15 minutes after sending it


@require_POST
@api
def message_edit(request, msg_id):
    msg = get_object_or_404(Message.objects.select_related("match"), pk=msg_id, sender=request.user)
    if msg.is_deleted or msg.call or (msg.image and not msg.body):
        raise ValueError("This message can't be edited.")
    if timezone.now() - msg.created_at > timedelta(minutes=EDIT_MINUTES):
        raise ValueError(f"Messages can only be edited for {EDIT_MINUTES} minutes after sending.")
    text = str(body(request).get("body", "")).strip()
    if not text:
        raise ValueError("Type the new message.")
    text = text[:2000]
    if text != msg.body:
        msg.body, msg.edited_at = text, timezone.now()
        msg.save(update_fields=["body", "edited_at"])
    return ok(message=_msg(msg, request.user, False))


@require_POST
@api
def message_forward(request, msg_id):
    """Send a copy of a message (text or photo) to other chats."""
    from django.core.files.base import ContentFile
    msg = get_object_or_404(Message.objects.select_related("match"), pk=msg_id)
    me = request.user
    if not msg.match.has(me) or msg.is_deleted or msg.call or not msg.match.visible_messages(me).filter(pk=msg.pk).exists():
        raise ValueError("This message can't be forwarded.")
    ids = body(request).get("match_ids") or []
    if not isinstance(ids, list) or not ids:
        raise ValueError("Pick at least one chat.")
    targets = list(Match.for_user(me).filter(pk__in=[int(i) for i in ids[:5]]))
    if not targets:
        raise ValueError("Pick at least one chat.")
    image_bytes = None
    if msg.image:
        with msg.image.open("rb") as f:
            image_bytes = f.read()
    sent = 0
    for match in targets:
        other = match.other(me)
        if services.is_blocked(me, other):
            continue
        new = Message(match=match, sender=me, body=msg.body)
        if image_bytes:
            new.image.save("forwarded.jpg", ContentFile(image_bytes), save=False)
        new.save()
        Match.objects.filter(pk=match.pk).update(last_message_at=new.created_at)
        services.notify(other, "msg", f"{me.display_name} sent you a message", actor=me,
                        link=f"/messages/?id={match.pk}", push_body=msg.body[:120] or "📷 Photo",
                        push_tag=f"chat-{match.pk}")
        sent += 1
    return ok(sent=sent)


@require_POST
@api
def message_unsend(request, msg_id):
    msg = get_object_or_404(Message, pk=msg_id, sender=request.user)
    if msg.image:
        msg.image.delete(save=False)
    msg.is_deleted, msg.body, msg.reaction = True, "", ""
    msg.save(update_fields=["is_deleted", "body", "reaction", "image"])
    return ok()


# ---------------------------------------------------------------------------
# My profile
# ---------------------------------------------------------------------------
def _photos(user):
    return [{"id": p.pk, "url": p.image.url} for p in user.photos.all()]


def _reorder(user, first_id=None):
    photos = list(user.photos.all())
    if first_id:
        photos.sort(key=lambda p: p.pk != first_id)
    for i, p in enumerate(photos):
        if p.order != i:
            p.order = i
            p.save(update_fields=["order"])


@require_POST
@api
def profile_save(request):
    me = request.user
    p = me.profile
    d = body(request)

    name = str(d.get("first_name", me.first_name)).strip()
    if not name:
        raise ValueError("Please add your first name.")
    interests = d.get("interests", p.interests)
    if isinstance(interests, str):
        interests = [i for i in interests.split(",") if i]
    interests = [i for i in interests if i in INTEREST_CHOICES]
    if not 3 <= len(interests) <= 8:
        raise ValueError("Pick between 3 and 8 interests.")
    looking = d.get("looking_for", p.looking_for)
    if looking and looking not in dict(Profile.LOOKING_FOR_CHOICES):
        raise ValueError("Choose what you're looking for.")
    height = d.get("height", p.height)
    if height and height not in HEIGHT_CHOICES:
        raise ValueError("Choose a height from the list.")
    city = d.get("city", p.city)
    if city not in dict(CITY_CHOICES[1:]):
        raise ValueError("Choose a city from the list.")

    def prompt(key):
        v = str(d.get(key, getattr(p, key))).strip()
        if key.endswith("_q") and v and v not in PROMPT_CHOICES:
            raise ValueError("Choose a prompt from the list.")
        return v

    me.first_name = name[:40]
    me.save(update_fields=["first_name"])
    p.job_title = str(d.get("job_title", p.job_title)).strip()[:80]
    p.bio = str(d.get("bio", p.bio)).strip()[:300]
    p.looking_for = looking
    p.height = height
    p.education = str(d.get("education", p.education)).strip()[:100]
    p.languages = str(d.get("languages", p.languages)).strip()[:100]
    p.city = city
    p.interests = interests
    p.prompt1_q, p.prompt1_a = prompt("prompt1_q"), prompt("prompt1_a")[:200]
    p.prompt2_q, p.prompt2_a = prompt("prompt2_q"), prompt("prompt2_a")[:200]
    p.save()
    return ok(name=me.display_name)


@require_POST
@api
def photo_upload(request):
    me = request.user
    if me.photos.count() >= MAX_PHOTOS:
        raise ValueError(f"You can have up to {MAX_PHOTOS} photos. Remove one first.")
    upload = request.FILES.get("photo")
    if not upload:
        raise ValueError("Choose a photo to upload.")
    try:
        image = process_photo(upload)
    except Exception as e:  # forms.ValidationError from process_photo
        raise ValueError(" ".join(getattr(e, "messages", [str(e)])))
    photo = Photo(user=me, order=me.photos.count())
    photo.image.save(image.name, image, save=True)
    return ok(photos=_photos(me))


@require_POST
@api
def photo_delete(request, photo_id):
    me = request.user
    photo = get_object_or_404(Photo, pk=photo_id, user=me)
    if me.photos.count() <= 1:
        raise ValueError("Keep at least one photo so people can see you.")
    photo.image.delete(save=False)
    photo.delete()
    _reorder(me)
    return ok(photos=_photos(me))


@require_POST
@api
def photo_main(request, photo_id):
    me = request.user
    get_object_or_404(Photo, pk=photo_id, user=me)
    _reorder(me, first_id=int(photo_id))
    return ok(photos=_photos(me))


# ---------------------------------------------------------------------------
# Selfie verification
# ---------------------------------------------------------------------------
@require_POST
@api
def verify_start(request):
    """Pick a random pose for the selfie (kept in the session so it can't be swapped)."""
    import random
    from .models import Verification
    v = services.latest_verification(request.user)
    if request.user.profile.is_verified:
        raise ValueError("You're already verified.")
    if v and v.status == Verification.PENDING:
        raise ValueError("Your selfie is already being reviewed.")
    pose = random.choice(list(Verification.POSES))
    request.session["verify_pose"] = pose
    emoji, text = Verification.POSES[pose]
    return ok(pose=pose, emoji=emoji, text=text)


@require_POST
@api
def verify_submit(request):
    from .models import Verification
    pose = request.session.get("verify_pose")
    if not pose:
        raise ValueError("Start again: tap Get verified.")
    upload = request.FILES.get("selfie")
    if not upload:
        raise ValueError("Take a selfie first.")
    try:
        image = process_photo(upload)
    except Exception as e:
        raise ValueError(" ".join(getattr(e, "messages", [str(e)])))
    v = Verification(user=request.user, pose=pose)
    v.selfie.save(image.name, image, save=True)
    request.session.pop("verify_pose", None)
    return ok(status=v.status)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
PREF_FIELDS = {"is_visible", "show_online", "read_receipts", "notify_matches", "notify_messages",
               "notify_likes", "email_updates", "email_matches", "email_messages", "global_mode", "feature_on_home"}


@require_POST
@api
def settings_account(request):
    me = request.user
    d = body(request)
    email = str(d.get("email", "")).strip().lower()
    validate_email(email)
    if User.objects.filter(email__iexact=email).exclude(pk=me.pk).exists():
        raise ValueError("Another account already uses that email.")
    phone_raw = str(d.get("phone", "")).strip()
    phone = normalize_phone(phone_raw) if phone_raw else None
    if phone_raw and len(phone) != 14:
        raise ValueError("Enter a valid Nigerian phone number, e.g. 0801 234 5678.")
    if phone and User.objects.filter(phone=phone).exclude(pk=me.pk).exists():
        raise ValueError("Another account already uses that phone number.")
    city = d.get("city", me.profile.city)
    if city not in dict(CITY_CHOICES[1:]):
        raise ValueError("Choose a city from the list.")
    me.email, me.phone = email, phone
    me.save(update_fields=["email", "phone"])
    me.profile.city = city
    me.profile.save(update_fields=["city"])
    return ok()


@require_POST
@api
def settings_prefs(request):
    d = body(request)
    p = request.user.profile
    changed = []
    for key, value in d.items():
        if key in PREF_FIELDS:
            setattr(p, key, as_bool(value))
            changed.append(key)
    if "show_me" in d:
        if d["show_me"] not in dict(Profile.SHOW_ME_CHOICES):
            raise ValueError("Choose women, men or everyone.")
        p.show_me = d["show_me"]
        changed.append("show_me")
    if "age_min" in d or "age_max" in d:
        p.age_min = max(18, min(int(d.get("age_min", p.age_min)), 99))
        p.age_max = max(p.age_min, min(int(d.get("age_max", p.age_max)), 99))
        changed += ["age_min", "age_max"]
    if not changed:
        raise ValueError("Nothing to save.")
    p.save(update_fields=changed)
    return ok()


@require_POST
@api
def settings_password(request):
    me = request.user
    d = body(request)
    # Members who joined with Google/Apple have no password yet: they can set one here.
    if me.has_usable_password() and not me.check_password(str(d.get("current", ""))):
        raise ValueError("Your current password isn't right.")
    new = str(d.get("new", ""))
    password_validation.validate_password(new, me)
    me.set_password(new)
    me.save(update_fields=["password"])
    update_session_auth_hash(request, me)  # stay logged in on this device
    return ok()


@require_POST
@api
def settings_signout_others(request):
    me = request.user
    current = request.session.session_key
    removed = 0
    for s in Session.objects.filter(expire_date__gt=timezone.now()).exclude(session_key=current):
        if str(s.get_decoded().get("_auth_user_id")) == str(me.pk):
            s.delete()
            removed += 1
    return ok(removed=removed)


@require_POST
@api
def settings_delete(request):
    me = request.user
    d = body(request)
    if d.get("confirm") != "DELETE":
        raise ValueError("Type DELETE to confirm.")
    if me.has_usable_password() and not me.check_password(str(d.get("password", ""))):
        raise ValueError("Your password isn't right.")
    for photo in me.photos.all():
        photo.image.delete(save=False)
    logout(request)
    me.delete()
    return ok()



# ---------------------------------------------------------------------------
# Two-step login (2FA)
# ---------------------------------------------------------------------------
def _confirm_identity(user, d):
    """Turning 2FA off / new backup codes needs the password (or a code, for Google/Apple-only accounts)."""
    from frontend import twofactor
    if user.has_usable_password():
        if not user.check_password(str(d.get("password", ""))):
            raise ValueError("Your password isn't right.")
        return
    p = user.profile
    code = str(d.get("password", ""))
    if not (twofactor.check_totp(p.totp_secret, code) or twofactor.use_backup_code(p, code)):
        raise ValueError("Enter a current code from your authenticator app or a backup code.")


@require_POST
@api
def twofa_start(request):
    from backend import emails
    from frontend import twofactor
    method = body(request).get("method")
    me = request.user
    if method == "app":
        secret = twofactor.new_secret()
        request.session["2fa_setup_secret"] = secret
        uri = twofactor.otp_uri(secret, me.email)
        return ok(qr=twofactor.qr_svg(uri), secret=secret, uri=uri)
    if method == "email":
        emails.send_login_code(me, twofactor.new_email_code(request.session, "2fa_setup_email"))
        return ok(sentTo=me.email)
    raise ValueError("Choose a method.")


@require_POST
@api
def twofa_confirm(request):
    from frontend import twofactor
    d = body(request)
    method, code = d.get("method"), str(d.get("code", ""))
    p = request.user.profile
    if method == "app":
        secret = request.session.get("2fa_setup_secret")
        if not secret or not twofactor.check_totp(secret, code):
            raise ValueError("That code isn't right. Check your authenticator app and try again.")
        p.totp_secret = secret
    elif method == "email":
        if not twofactor.check_email_code(request.session, "2fa_setup_email", code):
            raise ValueError("That code isn't right or has expired.")
        p.totp_secret = ""
    else:
        raise ValueError("Choose a method.")
    plain, hashes = twofactor.new_backup_codes()
    p.two_factor, p.backup_codes = method, hashes
    p.save(update_fields=["two_factor", "totp_secret", "backup_codes"])
    request.session.pop("2fa_setup_secret", None)
    return ok(backupCodes=plain)


@require_POST
@api
def twofa_disable(request):
    _confirm_identity(request.user, body(request))
    p = request.user.profile
    p.two_factor, p.totp_secret, p.backup_codes = "", "", []
    p.save(update_fields=["two_factor", "totp_secret", "backup_codes"])
    return ok()


@require_POST
@api
def twofa_backup_codes(request):
    from frontend import twofactor
    _confirm_identity(request.user, body(request))
    plain, hashes = twofactor.new_backup_codes()
    p = request.user.profile
    p.backup_codes = hashes
    p.save(update_fields=["backup_codes"])
    return ok(backupCodes=plain)


@require_POST
@api
def social_unlink(request):
    me = request.user
    provider = body(request).get("provider")
    if not me.has_usable_password() and me.social_accounts.count() <= 1:
        raise ValueError("Set a password first, so you can still log in.")
    me.social_accounts.filter(provider=provider).delete()
    return ok()



# ---------------------------------------------------------------------------
# Photo messages
# ---------------------------------------------------------------------------
@require_POST
@api
def chat_photo(request, match_id):
    me = request.user
    match = _my_match(request, match_id)
    other = match.other(me)
    if services.is_blocked(me, other):
        raise PermissionError("You can't message this member.")
    upload = request.FILES.get("photo")
    if not upload:
        raise ValueError("Choose a photo.")
    try:
        image = process_photo(upload)
    except Exception as e:
        raise ValueError(" ".join(getattr(e, "messages", [str(e)])))
    reply_to = match.messages.filter(pk=request.POST.get("reply_to") or 0).first()
    caption = str(request.POST.get("body", "")).strip()[:2000]
    msg = Message(match=match, sender=me, body=caption, reply_to=reply_to)
    msg.image.save(image.name, image, save=True)
    match.last_message_at = msg.created_at
    match.save(update_fields=["last_message_at"])
    services.notify(other, "msg", f"{me.display_name} sent you a photo", actor=me, link=f"/messages/?id={match.pk}",
                    push_body="📷 Photo" + (f": {caption[:100]}" if caption else ""), push_tag=f"chat-{match.pk}")
    from . import emails
    emails.send_message_alert(other, me, match)
    return ok(message=_msg(msg, me, False))


def message_image(request, msg_id):
    """Chat photos are private: only the two people in the chat can open them."""
    from .views import _send_private
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Please log in."}, status=401)
    msg = get_object_or_404(Message.objects.select_related("match"), pk=msg_id)
    if not msg.match.has(request.user) or msg.is_deleted or not msg.image:
        return JsonResponse({"error": "Not found."}, status=404)
    return _send_private(msg.image)


# ---------------------------------------------------------------------------
# Voice / video calls — the server only passes connection details between the phones
# ---------------------------------------------------------------------------
def _call_json(call, me):
    other = call.callee if call.caller_id == me.pk else call.caller
    return {"id": call.pk, "matchId": call.match_id, "video": call.video, "status": call.status,
            "incoming": call.callee_id == me.pk,
            "user": {"id": other.pk, "name": other.display_name, "img": other.avatar_url}}


def _expire_ringing(call):
    if call.status == Call.RINGING and (timezone.now() - call.created_at).total_seconds() > Call.RING_SECONDS:
        _finish_call(call, Call.MISSED)
    return call


def _finish_call(call, status):
    """End a call and leave a line in the chat ('Missed voice call', 'Video call · 3:12')."""
    if not call.is_live:
        return
    now = timezone.now()
    call.status, call.ended_at = status, now
    call.save(update_fields=["status", "ended_at"])
    kind = "video" if call.video else "audio"
    if status == Call.ENDED and call.answered_at:
        line = f"{kind}:answered:{int((now - call.answered_at).total_seconds())}"
    elif status in (Call.MISSED, Call.CANCELLED):
        line = f"{kind}:missed:0"
        services.notify(call.callee, "msg", f"Missed {'video' if call.video else 'voice'} call from {call.caller.display_name}",
                        actor=call.caller, link=f"/messages/?id={call.match_id}",
                        push_body=f"Missed {'video' if call.video else 'voice'} call", push_tag=f"chat-{call.match_id}")
    else:
        line = f"{kind}:declined:0"
    Message.objects.create(match=call.match, sender=call.caller, call=line)
    Match.objects.filter(pk=call.match_id).update(last_message_at=now)


def _my_call(request, call_id):
    call = get_object_or_404(Call.objects.select_related("caller", "callee", "match"), pk=call_id)
    if request.user.pk not in (call.caller_id, call.callee_id):
        raise ValueError("That call isn't available.")
    return _expire_ringing(call)


@require_GET
@api
def call_config(request):
    return ok(iceServers=settings.ICE_SERVERS)


@require_POST
@api
def call_start(request):
    me = request.user
    d = body(request)
    match = _my_match(request, d.get("match_id"))
    other = match.other(me)
    if services.is_blocked(me, other):
        raise PermissionError("You can't call this member.")
    if not str(d.get("sdp", "")).startswith("v=0"):
        raise ValueError("Couldn't start the call.")
    busy = Call.objects.filter(Q(caller=other) | Q(callee=other), status__in=[Call.RINGING, Call.ACCEPTED],
                               created_at__gte=timezone.now() - timedelta(hours=3))
    for c in busy:
        _expire_ringing(c)
    if busy.filter(status__in=[Call.RINGING, Call.ACCEPTED]).exclude(caller=me, callee=other).exists():
        raise ValueError(f"{other.display_name} is on another call. Try again soon.")
    Call.objects.filter(caller=me, status=Call.RINGING).update(status=Call.CANCELLED, ended_at=timezone.now())
    call = Call.objects.create(match=match, caller=me, callee=other, video=as_bool(d.get("video")), offer=d["sdp"])
    _ring_push(call, 1)
    return ok(call=_call_json(call, me))


RING_REPEAT = 4      # seconds between repeat alerts
RING_MAX = 9         # alerts per call (about 35 seconds)


def _ring_push(call, n):
    """One "is calling…" alert. Phones (iPhone especially) can't loop a ringtone for a web app, so the caller's
    screen asks for a fresh alert every few seconds: each one plays the notification sound, like a ring."""
    from . import push
    me = call.caller
    push.send(call.callee, f"{me.display_name} is calling…",
              "Tap to answer the " + ("video" if call.video else "voice") + " call",
              url=f"/messages/?id={call.match_id}&call={call.pk}", tag=f"call-{call.pk}-{n}",
              urgent=True, ttl=Call.RING_SECONDS, extra={"call": call.pk, "ring": n}, sync=True)


@require_POST
@api
def call_ring(request, call_id):
    """Asked by the caller's screen every few seconds while the other phone hasn't answered."""
    from django.core.cache import cache
    call = get_object_or_404(Call, pk=call_id, caller=request.user)
    _expire_ringing(call)
    if call.status != Call.RINGING:
        return ok(ringing=False)
    key = f"call-ring-{call.pk}"
    n = cache.get(key, 1)
    age = (timezone.now() - call.created_at).total_seconds()
    if n >= RING_MAX or age < n * (RING_REPEAT - 1):   # too many, or asked too soon
        return ok(ringing=True)
    cache.set(key, n + 1, Call.RING_SECONDS + 30)
    _ring_push(call, n + 1)
    return ok(ringing=True)


@require_GET
@api
def call_incoming(request):
    """Polled every few seconds on dashboard pages so calls ring wherever you are in the app."""
    me = request.user
    call = (Call.objects.filter(callee=me, status=Call.RINGING,
                                created_at__gte=timezone.now() - timedelta(seconds=Call.RING_SECONDS))
            .select_related("caller", "callee").first())
    if not call:
        return ok(call=None)
    data = _call_json(call, me)
    data["offer"] = call.offer
    return ok(call=data)


@require_POST
@api
def call_answer(request, call_id):
    call = _my_call(request, call_id)
    if call.callee_id != request.user.pk or call.status != Call.RINGING:
        raise ValueError("This call has ended.")
    sdp = str(body(request).get("sdp", ""))
    if not sdp.startswith("v=0"):
        raise ValueError("Couldn't answer the call.")
    call.answer, call.status, call.answered_at = sdp, Call.ACCEPTED, timezone.now()
    call.save(update_fields=["answer", "status", "answered_at"])
    return ok(call=_call_json(call, request.user))


@require_POST
@api
def call_decline(request, call_id):
    call = _my_call(request, call_id)
    if call.status == Call.RINGING:
        _finish_call(call, Call.DECLINED if call.callee_id == request.user.pk else Call.CANCELLED)
    return ok()


@require_POST
@api
def call_end(request, call_id):
    call = _my_call(request, call_id)
    if call.status == Call.RINGING:
        _finish_call(call, Call.CANCELLED if call.caller_id == request.user.pk else Call.DECLINED)
    elif call.status == Call.ACCEPTED:
        _finish_call(call, Call.ENDED)
    return ok()


@require_POST
@api
def call_signal(request, call_id):
    call = _my_call(request, call_id)
    if not call.is_live:
        raise ValueError("This call has ended.")
    data = body(request).get("candidate")
    if data:
        CallSignal.objects.create(call=call, sender=request.user, data=json.dumps(data)[:4000])
    return ok()


@require_GET
@api
def call_poll(request, call_id):
    """During a call: status, the other side's answer, and their new network details."""
    me = request.user
    call = _my_call(request, call_id)
    after = int(request.GET.get("after") or 0)
    signals = list(call.signals.filter(pk__gt=after).exclude(sender=me)[:50])
    return ok(status=call.status,
              answer=call.answer if call.caller_id == me.pk else "",
              candidates=[{"id": s.pk, "candidate": json.loads(s.data)} for s in signals])
