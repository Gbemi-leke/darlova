import json
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout, password_validation
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import CITY_CHOICES, INTEREST_CHOICES, LoginForm, RegisterForm
from .models import PasswordResetCode, Profile

User = get_user_model()


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------
def showcase_members(limit=18):
    """
    The most-liked members for the public pages (landing page, login).
    Ranked by likes in the last 30 days (a super like counts double), then all-time likes,
    then recent activity. Only visible members with a photo who allow "Show me on the homepage".
    Shows first name, age, city, job and photos — never contact details.
    """
    since = timezone.now() - timedelta(days=30)
    liked = Q(likes_received__kind__in=["like", "super"])
    qs = (User.objects.filter(is_active=True, profile__is_visible=True, profile__feature_on_home=True,
                              photos__isnull=False)
          .annotate(
              recent=Count("likes_received", filter=liked & Q(likes_received__created_at__gte=since), distinct=True),
              recent_super=Count("likes_received", filter=Q(likes_received__kind="super",
                                                            likes_received__created_at__gte=since), distinct=True),
              total=Count("likes_received", filter=liked, distinct=True))
          .annotate(score=F("recent") + F("recent_super"))
          .select_related("profile").prefetch_related("photos")
          .order_by("-score", "-total", F("last_seen").desc(nulls_last=True), "-date_joined")[:limit])
    people = []
    for u in qs:
        p = u.profile
        photos = [ph.image.url for ph in u.photos.all()][:4]
        people.append({
            "id": u.pk,
            "first": u.display_name,
            "name": f"{u.display_name}, {p.age}",
            "city": p.city,
            "job": " · ".join(x for x in (p.job_title, p.city) if x),
            "tags": p.interests[:3],
            "verified": p.is_verified,
            "img": photos[0],
            "photos": photos,
            "likes": u.total,
        })
    return people


def home(request):
    people = showcase_members()
    members = User.objects.filter(is_active=True, profile__isnull=False).count()
    window = timezone.now() - timedelta(seconds=getattr(settings, "ONLINE_WINDOW_SECONDS", 180))
    online = User.objects.filter(last_seen__gte=window, profile__show_online=True).count()
    return render(request, "frontend/index.html", {
        "showcase": people,
        "phone_person": people[1] if len(people) > 1 else (people[0] if people else None),
        "member_count": members,
        "online_count": online,
    })


def premium(request):
    return render(request, "frontend/premium.html")


def safety(request):
    return render(request, "frontend/safety.html")


def forgot_password(request):
    return render(request, "frontend/forgot-password.html")


def page_not_found(request, exception=None):
    return render(request, "frontend/404.html", status=404)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------
def _safe_next(request):
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return nxt
    return None


def finish_login(request, user, remember=True, backend="frontend.backends.EmailOrPhoneBackend"):
    """Log the member in. If they turned on 2-step login, ask for the code first."""
    p = getattr(user, "profile", None)
    if p and p.two_factor:
        request.session["2fa"] = {"user": user.pk, "remember": bool(remember), "backend": backend,
                                  "next": _safe_next(request) or "", "at": timezone.now().timestamp()}
        if p.two_factor == "email":
            from backend import emails
            from . import twofactor
            emails.send_login_code(user, twofactor.new_email_code(request.session, "2fa_email"))
        return redirect("login_verify")
    login(request, user, backend=backend)
    if not remember:
        request.session.set_expiry(0)  # log out when the browser closes
    messages.success(request, f"Welcome back, {user.display_name}!")
    return redirect(_safe_next(request) or "discover")


def _suspended_message(identifier, password):
    """If the email/phone + password are right but the account is suspended, say so."""
    from .backends import normalize_phone
    q = User.objects.filter(email__iexact=identifier)
    if "@" not in identifier:
        q = User.objects.filter(phone=normalize_phone(identifier))
    u = q.filter(is_active=False).select_related("profile").first()
    if u and u.check_password(password) and getattr(getattr(u, "profile", None), "suspended_reason", ""):
        return (f"Your account is suspended ({u.profile.suspended_reason}). "
                f"If you think this is a mistake, email {settings.SUPPORT_EMAIL}.")
    return None


def login_view(request):
    if request.user.is_authenticated:
        return redirect("discover")

    form = LoginForm(request.POST or None)
    error = None
    if request.method == "POST" and form.is_valid():
        identifier, password = form.cleaned_data["identifier"], form.cleaned_data["password"]
        user = authenticate(request, username=identifier, password=password)
        if user is not None:
            return finish_login(request, user, remember=form.cleaned_data.get("remember"))
        error = _suspended_message(identifier, password) or "That email/phone and password don't match. Please try again."

    return render(request, "frontend/login.html", {
        "side_photos": [m["img"] for m in showcase_members(limit=6)],
        "form": form,
        "error": error,
        "next": _safe_next(request) or "",
        "social": social_config(),
    })


def login_verify(request):
    """Second step of login: code from the authenticator app, an emailed code, or a backup code."""
    from . import twofactor
    pending = request.session.get("2fa")
    if not pending or timezone.now().timestamp() - pending["at"] > 15 * 60:
        request.session.pop("2fa", None)
        messages.error(request, "Your login timed out. Please log in again.")
        return redirect("login")
    user = User.objects.filter(pk=pending["user"], is_active=True).select_related("profile").first()
    if not user:
        return redirect("login")
    p = user.profile
    error = None
    if request.method == "POST":
        if request.POST.get("resend") and p.two_factor == "email":
            from backend import emails
            emails.send_login_code(user, twofactor.new_email_code(request.session, "2fa_email"))
            messages.success(request, f"New code sent to {user.email}.")
            return redirect("login_verify")
        code = request.POST.get("code", "").strip()
        pending["tries"] = pending.get("tries", 0) + 1
        request.session["2fa"] = pending
        ok = (twofactor.check_totp(p.totp_secret, code) if p.two_factor == "app"
              else twofactor.check_email_code(request.session, "2fa_email", code)) or twofactor.use_backup_code(p, code)
        if ok:
            request.session.pop("2fa", None)
            login(request, user, backend=pending["backend"])
            if not pending["remember"]:
                request.session.set_expiry(0)
            messages.success(request, f"Welcome back, {user.display_name}!")
            nxt = pending.get("next") or ""
            return redirect(nxt if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}) else "discover")
        if pending["tries"] >= twofactor.MAX_ATTEMPTS + 3:
            request.session.pop("2fa", None)
            messages.error(request, "Too many wrong codes. Please log in again.")
            return redirect("login")
        error = "That code isn't right. Try again."
    masked = user.email[:2] + "•••" + user.email[user.email.index("@"):] if "@" in user.email else ""
    return render(request, "frontend/login-verify.html", {"method": p.two_factor, "masked_email": masked, "error": error})


def register_view(request):
    if request.user.is_authenticated:
        return redirect("discover")

    social = request.session.get("social_signup") if request.GET.get("social") or request.method == "POST" else None
    if request.method == "POST":
        form = RegisterForm(request.POST, files=request.FILES, social=social)
        if form.is_valid():
            user = form.save()
            _link_pending_social(request, user)
            login(request, user, backend="frontend.backends.EmailOrPhoneBackend")
            messages.success(request, f"You're in, {user.display_name}! Welcome to Darlova.")
            return redirect("discover")
    else:
        form = RegisterForm(social=social, initial={"first_name": social["name"]} if social else None)

    return render(request, "frontend/register.html", {
        "form": form,
        "social_signup": social,
        "social": social_config(),
        "cities": CITY_CHOICES[1:],
        "looking_choices": Profile.LOOKING_FOR_CHOICES,
        "interest_choices": INTEREST_CHOICES,
        "error_step": form.error_step if form.is_bound else 1,
    })


@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, "You've been logged out. See you soon!")
    return redirect("home")


# ---------------------------------------------------------------------------
# Forgot password: email a 6-digit code → verify it → choose a new password
# ---------------------------------------------------------------------------
def _json(request):
    try:
        return json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return {}


def _err(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


@require_POST
def reset_request(request):
    email = str(_json(request).get("email", "")).strip().lower()
    if "@" not in email:
        return _err("Enter the email you signed up with.")
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if user:
        last = user.reset_codes.order_by("-created_at").first()
        if last and timezone.now() - last.created_at < timedelta(seconds=30):
            return _err("Please wait 30 seconds before asking for another code.", 429)
        user.reset_codes.filter(used=False).update(used=True)  # only the newest code works
        code = f"{secrets.randbelow(10**6):06d}"
        PasswordResetCode.objects.create(user=user, code_hash=make_password(code))
        ctx = {"name": user.display_name, "code": code, "minutes": 15,
               "logo": request.build_absolute_uri(static("images/brand/logo-icon.png"))}
        send_mail(
            subject=f"{code} is your Darlova reset code",
            message=render_to_string("emails/reset_code.txt", ctx),
            html_message=render_to_string("emails/reset_code.html", ctx),
            from_email=None,
            recipient_list=[user.email],
            fail_silently=False,
        )
    # Same answer whether or not the email exists, so nobody can fish for accounts.
    request.session["reset_email"] = email
    request.session.pop("reset_ok_user", None)
    return JsonResponse({"ok": True})


@require_POST
def reset_verify(request):
    email = request.session.get("reset_email")
    code = "".join(ch for ch in str(_json(request).get("code", "")) if ch.isdigit())
    if not email:
        return _err("Start again: enter your email first.")
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    rc = user.reset_codes.filter(used=False).order_by("-created_at").first() if user else None
    if not rc or not rc.is_valid:
        return _err("That code has expired. Ask for a new one.")
    rc.attempts += 1
    rc.save(update_fields=["attempts"])
    if len(code) != 6 or not check_password(code, rc.code_hash):
        left = PasswordResetCode.MAX_ATTEMPTS - rc.attempts
        return _err(f"That code isn't right. {left} {'try' if left == 1 else 'tries'} left." if left > 0
                    else "Too many wrong tries. Ask for a new code.")
    request.session["reset_ok_user"] = user.pk
    request.session["reset_ok_code"] = rc.pk
    request.session["reset_ok_at"] = timezone.now().isoformat()
    return JsonResponse({"ok": True})


@require_POST
def reset_password(request):
    uid, rc_id, at = (request.session.get(k) for k in ("reset_ok_user", "reset_ok_code", "reset_ok_at"))
    if not uid or not at or timezone.now() - timezone.datetime.fromisoformat(at) > timedelta(minutes=15):
        return _err("Your reset session expired. Start again.")
    user = User.objects.filter(pk=uid, is_active=True).first()
    rc = PasswordResetCode.objects.filter(pk=rc_id, user_id=uid, used=False).first()
    if not user or not rc:
        return _err("Your reset session expired. Start again.")
    password = str(_json(request).get("password", ""))
    try:
        password_validation.validate_password(password, user)
    except ValidationError as e:
        return _err(" ".join(e.messages))
    user.set_password(password)
    user.save(update_fields=["password"])  # also logs out every other device
    user.reset_codes.update(used=True)
    for k in ("reset_email", "reset_ok_user", "reset_ok_code", "reset_ok_at"):
        request.session.pop(k, None)
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------------------
# Legal and company pages
# ---------------------------------------------------------------------------
def terms(request):
    return render(request, "frontend/legal/terms.html")


def privacy(request):
    return render(request, "frontend/legal/privacy.html")


def cookies(request):
    return render(request, "frontend/legal/cookies.html")


def guidelines(request):
    return render(request, "frontend/legal/guidelines.html")


def about(request):
    return render(request, "frontend/legal/about.html")


CONTACT_TOPICS = ["General question", "Account or login problem", "Safety concern", "Verification",
                  "Premium and payments", "Partnership or press", "Feedback"]


def contact(request):
    form = {}
    if request.user.is_authenticated:
        form = {"name": request.user.first_name, "email": request.user.email}
    if request.method == "POST":
        form = {k: request.POST.get(k, "").strip() for k in ("name", "email", "topic", "message")}
        if request.POST.get("website"):  # hidden field only bots fill in
            return redirect("contact")
        last = request.session.get("contact_sent_at", 0)
        if timezone.now().timestamp() - last < 60:
            messages.error(request, "Please wait a minute before sending another message.")
        elif not form["name"] or "@" not in form["email"] or len(form["message"]) < 10:
            messages.error(request, "Please add your name, a valid email and a message (at least 10 characters).")
        else:
            body = (f"From: {form['name']} <{form['email']}>\nTopic: {form['topic']}\n"
                    f"Member account: {request.user.email if request.user.is_authenticated else 'not logged in'}\n\n"
                    f"{form['message']}")
            try:
                from django.core.mail import EmailMessage
                EmailMessage(subject=f"[Darlova contact] {form['topic']}", body=body,
                             to=[settings.SUPPORT_EMAIL], reply_to=[form["email"]]).send()
            except Exception:
                messages.error(request, f"We couldn't send that right now. Please email {settings.SUPPORT_EMAIL}.")
            else:
                request.session["contact_sent_at"] = timezone.now().timestamp()
                messages.success(request, "Thanks! Your message has been sent. We'll reply by email.")
                return redirect("contact")
    return render(request, "frontend/contact.html", {"form": form, "topics": CONTACT_TOPICS})


# ---------------------------------------------------------------------------
# Sign in with Google / Apple
# ---------------------------------------------------------------------------
def social_config():
    return {"google": settings.GOOGLE_CLIENT_ID or None, "apple": settings.APPLE_CLIENT_ID or None,
            "site": settings.SITE_URL}


def _social_login(request, provider, info, name=""):
    """Log in / link / start sign-up for a verified Google or Apple identity.
    Returns (redirect_url, error)."""
    from .models import SocialAccount
    link = SocialAccount.objects.filter(provider=provider, uid=info["uid"]).select_related("user").first()
    user = link.user if link else User.objects.filter(email__iexact=info["email"]).first()
    if request.user.is_authenticated:  # connecting from Settings
        if user and user.pk != request.user.pk:
            return None, "That account is already connected to another Darlova account."
        SocialAccount.objects.get_or_create(provider=provider, uid=info["uid"],
                                            defaults={"user": request.user, "email": info["email"]})
        return "/settings/#security", None
    if user:
        if not user.is_active:
            reason = getattr(getattr(user, "profile", None), "suspended_reason", "")
            return None, (f"Your account is suspended ({reason}). Email {settings.SUPPORT_EMAIL}." if reason
                          else "This account is not active.")
        if not link:  # same verified email: connect Google/Apple to the existing account
            SocialAccount.objects.create(user=user, provider=provider, uid=info["uid"], email=info["email"])
        return finish_login(request, user, remember=True).url, None
    # New person: finish sign-up (profile, photos) with the verified email.
    request.session["social_signup"] = {"provider": provider, "uid": info["uid"], "email": info["email"],
                                        "name": (name.strip() or info["name"])[:40]}
    return "/register/?social=1", None


@require_POST
def social_auth(request, provider):
    """Receives the ID token from the Google/Apple button."""
    from .social import SocialError, verify
    data = _json(request)
    try:
        info = verify(provider, str(data.get("token", "")))
    except SocialError as e:
        return _err(str(e))
    url, error = _social_login(request, provider, info, str(data.get("name", "")))
    return _err(error) if error else JsonResponse({"ok": True, "redirect": url})


def _link_pending_social(request, user):
    from .models import SocialAccount
    s = request.session.pop("social_signup", None)
    if s and s["email"].lower() == user.email.lower():
        SocialAccount.objects.get_or_create(provider=s["provider"], uid=s["uid"],
                                            defaults={"user": user, "email": s["email"]})


@csrf_exempt  # Apple posts here from appleid.apple.com (only used when the popup is blocked)
@require_POST
def apple_callback(request):
    from .social import SocialError, verify
    try:
        info = verify("apple", request.POST.get("id_token", ""))
    except SocialError as e:
        messages.error(request, str(e))
        return redirect("login")
    name = ""
    try:
        name = json.loads(request.POST.get("user", "{}")).get("name", {}).get("firstName", "")
    except (ValueError, AttributeError):
        pass
    url, error = _social_login(request, "apple", info, name)
    if error:
        messages.error(request, error)
        return redirect("login")
    return redirect(url)
