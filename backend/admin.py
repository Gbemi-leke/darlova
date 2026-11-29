from django.contrib import admin, messages
from django.db.models import Count
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from frontend.models import Photo, User

from . import push, services
from .models import (Announcement, Block, Like, Match, Message, Notification, ProfileView, PushSubscription,
                     Report, Verification)


def photo_strip(user, height=90):
    photos = user.photos.all()[:6]
    if not photos:
        return "No photos"
    return format_html_join("", '<a href="{}" target="_blank"><img src="{}" style="height:{}px;border-radius:10px;margin:0 6px 6px 0"></a>',
                            ((p.image.url, p.image.url, height) for p in photos))


def user_link(user):
    return format_html('<a href="{}">{}</a>', reverse("admin:frontend_user_change", args=[user.pk]), user)


# ---------------------------------------------------------------------------
# Verification: compare the selfie with the profile photos, approve or reject
# ---------------------------------------------------------------------------
@admin.register(Verification)
class VerificationAdmin(admin.ModelAdmin):
    list_display = ("member", "status", "pose_short", "created_at", "reviewed_at")
    list_filter = ("status",)
    search_fields = ("user__email", "user__first_name")
    readonly_fields = ("member", "pose_to_copy", "selfie_preview", "profile_photos", "created_at", "reviewed_at")
    fields = ("member", "pose_to_copy", "selfie_preview", "profile_photos", "status", "note", "created_at", "reviewed_at")
    actions = ["approve", "reject"]

    @admin.display(description="Member")
    def member(self, obj):
        return user_link(obj.user)

    @admin.display(description="Pose")
    def pose_short(self, obj):
        return f"{obj.pose_emoji} {obj.pose}"

    @admin.display(description="Pose they had to copy")
    def pose_to_copy(self, obj):
        return format_html('<span style="font-size:28px">{}</span> {}', obj.pose_emoji, obj.pose_text)

    @admin.display(description="Selfie")
    def selfie_preview(self, obj):
        if not obj.selfie:
            return "—"
        url = reverse("private_selfie", args=[obj.pk])
        return format_html('<a href="{}" target="_blank"><img src="{}" style="height:260px;border-radius:14px"></a>', url, url)

    @admin.display(description="Profile photos (should be the same person)")
    def profile_photos(self, obj):
        return photo_strip(obj.user, 130)

    def save_model(self, request, obj, form, change):
        before = Verification.objects.filter(pk=obj.pk).values_list("status", flat=True).first()
        if change and obj.status != before:
            if obj.status == Verification.APPROVED:
                return services.approve_verification(obj)
            if obj.status == Verification.REJECTED:
                return services.reject_verification(obj, obj.note)
        super().save_model(request, obj, form, change)

    @admin.action(description="✅ Approve: same person, pose copied")
    def approve(self, request, queryset):
        for v in queryset:
            services.approve_verification(v)
        self.message_user(request, f"Approved {queryset.count()}.", messages.SUCCESS)

    @admin.action(description="❌ Reject (uses the reason field, or a standard reason)")
    def reject(self, request, queryset):
        for v in queryset:
            services.reject_verification(v, v.note)
        self.message_user(request, f"Rejected {queryset.count()}.", messages.WARNING)


# ---------------------------------------------------------------------------
# Reports: see the reported member, suspend, warn or dismiss
# ---------------------------------------------------------------------------
@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ("reported_member", "reason", "times_reported", "reporter", "created_at", "resolved")
    list_filter = ("resolved", "reason")
    search_fields = ("reported__email", "reported__first_name", "reporter__email")
    readonly_fields = ("reported_member", "reported_photos", "reported_bio", "times_reported", "reporter", "reason",
                       "details", "created_at")
    fields = ("reported_member", "reported_photos", "reported_bio", "times_reported", "reporter", "reason", "details",
              "created_at", "resolved")
    actions = ["suspend_reported", "warn_reported", "dismiss"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("reported", "reporter").annotate(
            _count=Count("reported__reports_received"))

    @admin.display(description="Reported member")
    def reported_member(self, obj):
        state = "" if obj.reported.is_active else " (suspended)"
        return format_html("{}{}", user_link(obj.reported), state)

    @admin.display(description="Their photos")
    def reported_photos(self, obj):
        return photo_strip(obj.reported, 110)

    @admin.display(description="Their bio")
    def reported_bio(self, obj):
        p = getattr(obj.reported, "profile", None)
        return p.bio if p else ""

    @admin.display(description="Times reported", ordering="_count")
    def times_reported(self, obj):
        return getattr(obj, "_count", None) or obj.reported.reports_received.count()

    @admin.action(description="🚫 Suspend the reported members (and resolve)")
    def suspend_reported(self, request, queryset):
        for r in queryset:
            services.suspend(r.reported, f"Reported for: {r.get_reason_display()}")
        queryset.update(resolved=True)
        self.message_user(request, f"Suspended {queryset.count()} account(s). They are logged out and hidden.", messages.WARNING)

    @admin.action(description="⚠️ Send a guidelines warning (and resolve)")
    def warn_reported(self, request, queryset):
        for r in queryset:
            services.warn(r.reported, f"you were reported for {r.get_reason_display().lower()}. Please follow our community guidelines.")
        queryset.update(resolved=True)
        self.message_user(request, "Warning sent.", messages.SUCCESS)

    @admin.action(description="✔️ Dismiss: nothing wrong")
    def dismiss(self, request, queryset):
        queryset.update(resolved=True)


# ---------------------------------------------------------------------------
# Photos: remove anything that breaks the guidelines
# ---------------------------------------------------------------------------
@admin.register(Photo)
class PhotoAdmin(admin.ModelAdmin):
    list_display = ("thumb", "user", "order")
    search_fields = ("user__email", "user__first_name")
    list_per_page = 60
    actions = ["remove_photos"]

    @admin.display(description="Photo")
    def thumb(self, obj):
        return format_html('<img src="{}" style="height:90px;border-radius:10px">', obj.image.url) if obj.image else ""

    @admin.action(description="🗑️ Remove photos and tell the member why")
    def remove_photos(self, request, queryset):
        n = 0
        for photo in queryset.select_related("user"):
            user = photo.user
            photo.image.delete(save=False)
            photo.delete()
            services.warn(user, "one of your photos was removed because it breaks our photo rules. Please add a clear photo of you.")
            n += 1
        self.message_user(request, f"Removed {n} photo(s).", messages.SUCCESS)


# ---------------------------------------------------------------------------
# Suspended members (unsuspend from here)
# ---------------------------------------------------------------------------
class SuspendedUser(User):
    class Meta:
        proxy = True
        verbose_name = "suspended member"
        verbose_name_plural = "suspended members"


@admin.register(SuspendedUser)
class SuspendedUserAdmin(admin.ModelAdmin):
    list_display = ("email", "first_name", "reason", "date_joined")
    search_fields = ("email", "first_name")
    actions = ["unsuspend"]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(is_active=False, profile__isnull=False).select_related("profile")

    def has_add_permission(self, request):
        return False

    @admin.display(description="Reason")
    def reason(self, obj):
        return obj.profile.suspended_reason

    @admin.action(description="Unsuspend: let them log in again")
    def unsuspend(self, request, queryset):
        for u in queryset:
            services.unsuspend(u)
        self.message_user(request, "Unsuspended.", messages.SUCCESS)


@admin.register(Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = ("user_a", "user_b", "created_at", "last_message_at")
    search_fields = ("user_a__email", "user_b__email")
    raw_id_fields = ("user_a", "user_b")


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    """For handling reports. Messages are private, so only open them when investigating."""
    list_display = ("sender", "match", "created_at", "is_deleted")
    search_fields = ("sender__email",)
    raw_id_fields = ("match", "sender", "reply_to")


@admin.register(Like)
class LikeAdmin(admin.ModelAdmin):
    list_display = ("from_user", "kind", "to_user", "created_at")
    list_filter = ("kind",)
    raw_id_fields = ("from_user", "to_user")


@admin.register(Block)
class BlockAdmin(admin.ModelAdmin):
    list_display = ("blocker", "blocked", "created_at")
    raw_id_fields = ("blocker", "blocked")


admin.site.register(Notification)
admin.site.register(ProfileView)


@admin.register(Announcement)
class AnnouncementAdmin(admin.ModelAdmin):
    """Send a message to members' notifications — and to their phones if they turned push on."""

    list_display = ("title", "audience", "sent_at", "sent_count")
    readonly_fields = ("sent_at", "sent_count")
    filter_horizontal = ("recipients",)
    fields = ("title", "message", "link", "audience", "recipients", "send_push", "sent_at", "sent_count")
    actions = ["send_again"]

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)  # recipients are saved here
        a = form.instance
        if not a.sent_at:
            n = services.send_announcement(a)
            phones = "" if push.enabled() else " (phone alerts are off: add VAPID keys to .env)"
            self.message_user(request, f"Sent to {n} member{'s' if n != 1 else ''}{phones}.", messages.SUCCESS)

    @admin.action(description="Send selected announcements again")
    def send_again(self, request, queryset):
        total = sum(services.send_announcement(a) for a in queryset)
        self.message_user(request, f"Sent again ({total} deliveries).", messages.SUCCESS)


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "user_agent", "created_at", "last_used")
    search_fields = ("user__email",)
    raw_id_fields = ("user",)


# ---------------------------------------------------------------------------
# Admin home: "Needs attention" box
# ---------------------------------------------------------------------------
_index = admin.site.index


def _index_with_tasks(request, extra_context=None):
    extra = {
        "pending_verifications": Verification.objects.filter(status=Verification.PENDING).count(),
        "open_reports": Report.objects.filter(resolved=False).count(),
        "suspended_count": User.objects.filter(is_active=False, profile__isnull=False).count(),
    }
    return _index(request, {**(extra_context or {}), **extra})


admin.site.index = _index_with_tasks
admin.site.index_template = "admin/darlova_index.html"
