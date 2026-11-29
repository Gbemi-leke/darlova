from django.conf import settings


def site(request):
    """Values every template can use: support email and social links (set them in .env)."""
    return {
        "support_email": settings.SUPPORT_EMAIL,
        "social_links": [(name, icon, url) for name, icon, url in (
            ("Instagram", "instagram", settings.SOCIAL_INSTAGRAM),
            ("TikTok", "tiktok", settings.SOCIAL_TIKTOK),
            ("X (Twitter)", "twitter-x", settings.SOCIAL_X),
            ("Facebook", "facebook", settings.SOCIAL_FACEBOOK),
        ) if url],
    }
