from django.urls import path

from . import pwa, views

urlpatterns = [
    path("", views.home, name="home"),
    path("premium/", views.premium, name="premium"),
    path("safety/", views.safety, name="safety"),
    path("terms/", views.terms, name="terms"),
    path("privacy/", views.privacy, name="privacy"),
    path("cookies/", views.cookies, name="cookies"),
    path("guidelines/", views.guidelines, name="guidelines"),
    path("about/", views.about, name="about"),
    path("contact/", views.contact, name="contact"),

    # Accounts
    path("login/", views.login_view, name="login"),
    path("login/verify/", views.login_verify, name="login_verify"),
    path("auth/social/<str:provider>/", views.social_auth, name="social_auth"),
    path("auth/apple/callback/", views.apple_callback, name="apple_callback"),
    path("register/", views.register_view, name="register"),
    path("logout/", views.logout_view, name="logout"),
    path("forgot-password/", views.forgot_password, name="forgot_password"),

    # Installable app (Add to Home Screen)
    path("manifest.webmanifest", pwa.manifest, name="manifest"),
    path("sw.js", pwa.service_worker, name="service_worker"),
    path("offline/", pwa.offline, name="offline"),
    path("healthz/", pwa.healthz, name="healthz"),
    path("api/password/request/", views.reset_request, name="reset_request"),
    path("api/password/verify/", views.reset_verify, name="reset_verify"),
    path("api/password/reset/", views.reset_password, name="reset_password"),
]
