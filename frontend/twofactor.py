"""
Two-step login (2FA).

Members choose one method in Settings:
- "app":   a 6-digit code from an authenticator app (Google Authenticator, Microsoft Authenticator, Authy…)
- "email": a 6-digit code emailed at each login
Both come with 8 one-time backup codes for when the phone or inbox isn't available.
"""
import hashlib
import io
import secrets
import time

import pyotp
import qrcode
import qrcode.image.svg
from django.contrib.auth.hashers import check_password, make_password

ISSUER = "Darlova"
EMAIL_CODE_TTL = 10 * 60  # seconds
MAX_ATTEMPTS = 5


# ---------- authenticator app ----------
def new_secret():
    return pyotp.random_base32()


def otp_uri(secret, email):
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def qr_svg(text):
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=9, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


def check_totp(secret, code):
    code = "".join(ch for ch in str(code) if ch.isdigit())
    return bool(secret) and len(code) == 6 and pyotp.TOTP(secret).verify(code, valid_window=1)


# ---------- email codes (kept hashed in the session) ----------
def new_email_code(session, key):
    code = f"{secrets.randbelow(10**6):06d}"
    session[key] = {"hash": make_password(code), "exp": time.time() + EMAIL_CODE_TTL, "tries": 0}
    return code


def check_email_code(session, key, code):
    data = session.get(key)
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if not data or time.time() > data["exp"] or data["tries"] >= MAX_ATTEMPTS:
        return False
    data["tries"] += 1
    session[key] = data
    if len(code) == 6 and check_password(code, data["hash"]):
        session.pop(key, None)
        return True
    return False


# ---------- backup codes ----------
def _h(code):
    return hashlib.sha256(code.replace("-", "").lower().encode()).hexdigest()


def new_backup_codes(n=8):
    """Returns (plain codes to show once, hashes to store)."""
    plain = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)]
    return plain, [_h(c) for c in plain]


def use_backup_code(profile, code):
    code = str(code).strip()
    if len(code.replace("-", "")) != 8:
        return False
    h = _h(code)
    if h in profile.backup_codes:
        profile.backup_codes = [x for x in profile.backup_codes if x != h]
        profile.save(update_fields=["backup_codes"])
        return True
    return False
