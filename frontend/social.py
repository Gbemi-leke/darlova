"""
Sign in with Google / Apple.

The browser gets a signed ID token from Google or Apple; we check its signature with the
provider's public keys, then log the member in, link the account, or start sign-up.
Set GOOGLE_CLIENT_ID / APPLE_CLIENT_ID in .env to show the buttons.
"""
import jwt
from django.conf import settings

PROVIDERS = {
    "google": {
        "jwks": "https://www.googleapis.com/oauth2/v3/certs",
        "issuers": ["https://accounts.google.com", "accounts.google.com"],
        "client_id": lambda: settings.GOOGLE_CLIENT_ID,
    },
    "apple": {
        "jwks": "https://appleid.apple.com/auth/keys",
        "issuers": ["https://appleid.apple.com"],
        "client_id": lambda: settings.APPLE_CLIENT_ID,
    },
}
_jwk_clients = {}


class SocialError(Exception):
    pass


def verify(provider, token):
    """Returns {'uid', 'email', 'name'} from a valid ID token, or raises SocialError."""
    cfg = PROVIDERS.get(provider)
    if not cfg or not cfg["client_id"]():
        raise SocialError("This sign-in option isn't available.")
    try:
        client = _jwk_clients.setdefault(provider, jwt.PyJWKClient(cfg["jwks"], cache_keys=True, timeout=10))
        key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=cfg["client_id"](),
                            issuer=cfg["issuers"], leeway=60)
    except Exception as e:  # bad signature, expired, wrong audience, network…
        raise SocialError("We couldn't confirm your sign-in. Please try again.") from e
    email = (claims.get("email") or "").lower()
    verified = str(claims.get("email_verified", "")).lower() == "true"
    if not email or not verified:
        raise SocialError("Your account needs a verified email address.")
    return {"uid": str(claims["sub"]), "email": email, "name": (claims.get("given_name") or "").strip()}
