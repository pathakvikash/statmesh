"""Hosted-uploads viewer identity: a 60 s HS256 JWT minted by the web proxy (x-statmesh-user)."""

from __future__ import annotations

import hashlib
import os

from statmesh.orrery import AuthError, verify_hs256

ISSUER = "statmesh-web"
AUDIENCE = "statmesh-api"
MIN_SECRET = 32
MAX_LIFE_S = 120  # the web mints 60 s tokens; refuse anything longer-lived (or NaN/inf times)


def viewer_from_token(token: str, now: float | None = None) -> str:
    """Owner id (sha256("google:"+sub)[:32]) for a valid user token; raises orrery.AuthError."""
    secret = os.environ.get("STATMESH_USER_TOKEN_SECRET", "").strip()  # web trims too
    if len(secret) < MIN_SECRET:
        raise AuthError("user token secret not configured")
    claims = verify_hs256(token, secret, iss=ISSUER, aud=AUDIENCE, now=now)
    if claims.get("typ") != "user":
        raise AuthError("not a user token")
    if not 0 < claims["exp"] - claims["iat"] <= MAX_LIFE_S:
        raise AuthError("token lifetime too long")
    return hashlib.sha256(f"google:{claims['sub']}".encode()).hexdigest()[:32]
