"""Orrery app support: service-token auth for /mcp, the app manifest, structuredContent helpers.

Contract: Orrery's docs/design/apps-integration.md. Authentication uses legacy HS256 when
ORRERY_APP_SECRET is set, and Orrery's published ES256 JWKS otherwise.
"""

from __future__ import annotations

import base64
import collections
import contextvars
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit
from urllib.request import urlopen

import anyio
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

SKEW_S = 30
JWKS_CACHE_S = 600
JWKS_UNKNOWN_KID_REFRESH_S = 60
ROW_CAP = 5000  # rows/points in structuredContent and text; the warning says when cut
BYTE_BUDGET = 800_000  # JSON bytes of structuredContent; Orrery refuses larger results
RATE_PER_MIN = 60  # default tool calls per user per minute; env ORRERY_RATE_LIMIT_PER_MIN overrides, <=0 turns it off
MAX_BODY = 1_000_000  # request body bytes buffered by OrreryAuth; larger gets 413
log = logging.getLogger("statmesh.orrery")
current_sub: contextvars.ContextVar[str | None] = contextvars.ContextVar("orrery_sub", default=None)


class AuthError(Exception):
    pass


# ponytail: in-memory sliding window, so the ceiling is per process (N workers or instances allow
# N x the limit, and a restart forgets it). A shared store (Redis) is the upgrade path.
_calls: dict[str, collections.deque[float]] = {}
_calls_lock = threading.Lock()
_jwks_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
_jwks_last_attempt: dict[str, float] = {}
_jwks_lock = threading.Lock()
_jwks_condition = threading.Condition(_jwks_lock)
_jwks_fetching: set[str] = set()


def rate_limit_per_min() -> int:
    try:
        return int(_env("ORRERY_RATE_LIMIT_PER_MIN", str(RATE_PER_MIN)))  # type: ignore[arg-type]
    except ValueError:
        return RATE_PER_MIN


def rate_check(sub: str, n: int = 1, *, now: float | None = None, limit: int | None = None) -> int:
    """Count `n` calls for `sub`. Returns 0 if allowed, else seconds until a call is allowed.
    `limit` overrides the per-minute Orrery default (hosted uploads pass their own)."""
    limit = rate_limit_per_min() if limit is None else limit
    if limit <= 0 or n <= 0:
        return 0
    t = time.monotonic() if now is None else now
    with _calls_lock:
        q = _calls.setdefault(sub, collections.deque())
        while q and q[0] <= t - 60:
            q.popleft()
        if len(q) + n > limit:
            return max(1, int(q[0] + 60 - t) + 1) if q else 60
        q.extend([t] * n)
        if len(_calls) > 10_000:  # bound memory: drop idle users
            for k in [k for k, v in _calls.items() if not v or v[-1] <= t - 60]:
                del _calls[k]
    return 0


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


def auth_mode() -> str:
    if _env("STATMESH_MCP_PUBLIC", "0") == "1" and not _env("ORRERY_APP_SECRET"):
        return "none"
    return "orrery-jwt" if _env("ORRERY_APP_SECRET") else "orrery-jwks"


def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_hs256(
    token: str, secret: str, *, iss: str, aud: str, now: float | None = None
) -> dict[str, Any]:
    """Verify an HS256 JWT: signature, iss, aud, exp, iat and a non-empty string sub."""
    try:
        h, p, s = token.split(".")
        header, claims, sig = json.loads(_b64(h)), json.loads(_b64(p)), _b64(s)
    except Exception as e:
        raise AuthError("malformed token") from e
    if not isinstance(header, dict) or header.get("alg") != "HS256":  # rejects none and others
        raise AuthError("alg must be HS256")
    want = hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(want, sig):
        raise AuthError("bad signature")
    if not isinstance(claims, dict):
        raise AuthError("bad claims")
    t = time.time() if now is None else now
    if claims.get("iss") != iss:
        raise AuthError("bad iss")
    got_aud = claims.get("aud")
    if aud != got_aud and not (isinstance(got_aud, list) and aud in got_aud):
        raise AuthError("bad aud")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or exp + SKEW_S < t:
        raise AuthError("expired")
    if not isinstance(iat, (int, float)) or iat - SKEW_S > t:
        raise AuthError("iat in the future")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise AuthError("missing sub")
    return claims


def verify_jwt(token: str, *, now: float | None = None) -> dict[str, Any]:
    """Verify an Orrery service token using the configured auth mode."""
    secret = _env("ORRERY_APP_SECRET")
    if not secret:
        return _verify_jwks_jwt(token, now=now)
    claims = verify_hs256(
        token,
        secret,
        iss=_env("ORRERY_ISSUER", "orrery"),  # type: ignore[arg-type]
        aud=_env("ORRERY_APP_ID", "statmesh"),  # type: ignore[arg-type]
        now=now,
    )
    if "purpose" in claims:  # handoff (e.g. sso) tokens are not service tokens
        raise AuthError("not a service token")
    return claims


def _orrery_origin() -> str:
    configured = _env("ORRERY_URL", "https://dev-chat-beta.vercel.app")
    try:
        parts = urlsplit(configured)
        hostname = parts.hostname
        port = parts.port
    except ValueError as e:
        raise AuthError("bad ORRERY_URL") from e
    if (
        parts.scheme.lower() not in ("http", "https")
        or not hostname
        or parts.username
        or parts.password
        or (
            parts.scheme.lower() == "http"
            and hostname.lower() not in ("localhost", "127.0.0.1", "::1")
        )
    ):
        raise AuthError("bad ORRERY_URL")
    scheme = parts.scheme.lower()
    hostname = f"[{hostname.lower()}]" if ":" in hostname else hostname.lower()
    if (
        port is not None
        and not (scheme == "https" and port == 443)
        and not (scheme == "http" and port == 80)
    ):
        hostname = f"{hostname}:{port}"
    return f"{scheme}://{hostname}"


def _jwks_url() -> str:
    configured = _env("ORRERY_JWKS_URL")
    if configured:
        try:
            parts = urlsplit(configured)
            hostname = parts.hostname
            _ = parts.port
        except ValueError as e:
            raise AuthError("bad ORRERY_JWKS_URL") from e
        if (
            parts.scheme.lower() not in ("http", "https")
            or not hostname
            or parts.username
            or parts.password
            or (
                parts.scheme.lower() == "http"
                and hostname.lower() not in ("localhost", "127.0.0.1", "::1")
            )
        ):
            raise AuthError("bad ORRERY_JWKS_URL")
        return configured
    return f"{_orrery_origin()}/.well-known/jwks.json"


def _fetch_jwks(url: str) -> dict[str, Any]:
    with urlopen(url, timeout=5) as response:
        result = json.loads(response.read())
    if not isinstance(result, dict) or not isinstance(result.get("keys"), list):
        raise AuthError("invalid JWKS")
    return result


def _jwks_key(url: str, kid: str) -> dict[str, Any]:
    with _jwks_condition:
        now = time.monotonic()
        cached = _jwks_cache.get(url)
        if cached and cached[0] > now:
            found = cached[1].get(kid)
            if found:
                return found

        if url in _jwks_fetching:
            if cached and (found := cached[1].get(kid)):
                return found
            _jwks_condition.wait(timeout=0.1)
            cached = _jwks_cache.get(url)
            if cached and (found := cached[1].get(kid)):
                return found
            if url in _jwks_fetching:
                raise AuthError("JWKS refresh in progress")

        now = time.monotonic()
        last_attempt = _jwks_last_attempt.get(url)
        if last_attempt is not None and now - last_attempt < JWKS_UNKNOWN_KID_REFRESH_S:
            if cached and (found := cached[1].get(kid)):
                return found
            if cached and cached[0] > now:
                raise AuthError("unknown kid")
            raise AuthError("JWKS refresh recently attempted")

        _jwks_last_attempt[url] = now
        _jwks_fetching.add(url)

    try:
        document = _fetch_jwks(url)
        keys = {
            entry["kid"]: entry
            for entry in document["keys"]
            if isinstance(entry, dict) and isinstance(entry.get("kid"), str)
        }
    except Exception as e:
        with _jwks_condition:
            _jwks_fetching.discard(url)
            _jwks_condition.notify_all()
            cached = _jwks_cache.get(url)
            if cached and (found := cached[1].get(kid)):
                return found
        if isinstance(e, AuthError):
            raise
        raise AuthError("unable to fetch JWKS") from e

    with _jwks_condition:
        _jwks_cache[url] = (time.monotonic() + JWKS_CACHE_S, keys)
        _jwks_fetching.discard(url)
        _jwks_condition.notify_all()
        found = keys.get(kid)
        if not found:
            raise AuthError("unknown kid")
        return found


def _verify_jwks_jwt(token: str, *, now: float | None = None) -> dict[str, Any]:
    try:
        h, p, s = token.split(".")
        header, claims, signature = json.loads(_b64(h)), json.loads(_b64(p)), _b64(s)
    except Exception as e:
        raise AuthError("malformed token") from e
    if not isinstance(header, dict) or header.get("alg") != "ES256":
        raise AuthError("alg must be ES256")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise AuthError("missing kid")
    if not isinstance(claims, dict):
        raise AuthError("bad claims")

    jwk = _jwks_key(_jwks_url(), kid)
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or "d" in jwk:
        raise AuthError("invalid signing key")
    try:
        x, y = _b64(jwk["x"]), _b64(jwk["y"])
        if len(x) != 32 or len(y) != 32 or len(signature) != 64:
            raise ValueError("invalid ES256 key or signature size")
        public_key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()
        ).public_key()
        der_signature = utils.encode_dss_signature(
            int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
        )
        public_key.verify(der_signature, f"{h}.{p}".encode(), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, KeyError, TypeError, ValueError) as e:
        raise AuthError("bad signature") from e

    t = time.time() if now is None else now
    if claims.get("iss") != _orrery_origin():
        raise AuthError("bad iss")
    aud = claims.get("aud")
    want_aud = _env("ORRERY_APP_ID", "statmesh")
    if want_aud != aud and not (isinstance(aud, list) and want_aud in aud):
        raise AuthError("bad aud")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or exp + SKEW_S < t:
        raise AuthError("expired")
    if not isinstance(iat, (int, float)) or iat - SKEW_S > t:
        raise AuthError("iat in the future")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise AuthError("missing sub")
    if not isinstance(claims.get("jti"), str) or not claims["jti"]:
        raise AuthError("missing jti")
    if "purpose" in claims:
        raise AuthError("not a service token")
    return claims


class OrreryAuth:
    """ASGI wrapper for the MCP app: guards /mcp and logs each call."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/mcp"):
            return await self.app(scope, receive, send)
        if auth_mode() == "none":
            sub = "public"
        else:
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            try:
                if not auth[:7].lower() == "bearer ":
                    raise AuthError("missing bearer token")
                sub = (await anyio.to_thread.run_sync(verify_jwt, auth[7:].strip()))["sub"]
            except AuthError as e:
                body = json.dumps({"error": "unauthorized", "detail": str(e)}).encode()
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer")]})  # fmt: skip
                return await send({"type": "http.response.body", "body": body})
        tool, calls, rid = None, 0, None
        if (
            scope["method"] == "POST"
        ):  # buffer the (small) JSON-RPC body to log the tool, then replay
            chunks, size, more = [], 0, True
            while more:
                m = await receive()
                chunks.append(m.get("body", b""))
                size += len(chunks[-1])
                if size > MAX_BODY:
                    body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {
                        "code": -32600, "message": "request body too large"}}).encode()  # fmt: skip
                    await send({"type": "http.response.start", "status": 413, "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())]})  # fmt: skip
                    return await send({"type": "http.response.body", "body": body})
                more = m.get("more_body", False)
            raw = b"".join(chunks)
            try:
                msg = json.loads(raw)
                for m in msg if isinstance(msg, list) else [msg]:  # a batch counts per call
                    if isinstance(m, dict) and m.get("method") == "tools/call":
                        calls += 1
                        rid = m.get("id") if rid is None else rid
                        tool = (
                            (m.get("params") or {}).get("name")
                            if isinstance(m.get("params"), dict)
                            else None
                        )
            except ValueError:
                pass
            # Only tools/call counts: Orrery sends initialize + initialized + tools/call per tool call.
            if wait := rate_check(sub, calls):
                log.info(json.dumps({"event": "orrery_rate_limited", "sub": sub, "retry_s": wait}))
                body = json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32000, "message": f"Rate limit: too many tool calls, retry in {wait} s."}}).encode()  # fmt: skip
                await send({"type": "http.response.start", "status": 429, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"retry-after", str(wait).encode())]})  # fmt: skip
                return await send({"type": "http.response.body", "body": body})
            sent = False

            async def replay():
                nonlocal sent
                if sent:
                    return await receive()
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}

            inner = replay
        else:
            inner = receive
        log.info(
            json.dumps({"event": "orrery_mcp", "sub": sub, "method": scope["method"], "tool": tool})
        )
        token = current_sub.set(sub)
        try:
            await self.app(scope, inner, send)
        finally:
            current_sub.reset(token)


def request_origin(scheme: str, host: str, fwd_proto: str = "", fwd_host: str = "") -> str:
    """Public origin of a request. X-Forwarded-* headers win (the API already sits behind a
    proxy and reads them for its own URLs); only localhost may be plain http."""
    host = (fwd_host.split(",")[0].strip() or host).strip()
    proto = (fwd_proto.split(",")[0].strip() or scheme).lower()
    if host.split(":")[0] not in ("localhost", "127.0.0.1", "[::1]"):
        proto = "https"
    return f"{proto}://{host}"


def manifest(request_origin: str) -> dict[str, Any]:
    """The /.well-known/orrery-app.json body. ORRERY_BASE_URL pins the one public origin
    (e.g. the Vercel web app that rewrites /mcp and this file to the API); without it the
    request origin is used and only API-side fields are advertised (no icon, sso or deep links:
    the web app serves those). `/sso` handoffs are verified by the web app using the configured
    Orrery auth mode."""
    pinned = _env("ORRERY_BASE_URL")
    base = (pinned or request_origin).rstrip("/")
    m: dict[str, Any] = {
        "manifestVersion": 1,
        "id": _env("ORRERY_APP_ID", "statmesh"),
        "name": "StatMesh",
        "icon": f"{base}/icon.svg",
        "baseUrl": base,
        "description": "Open statistics: search series, read observations, run read-only SQL, with citations.",
        "goodFor": "Public statistics (economy, health, labour, prices, trade) as tables and time series.",
        "mcp": {"url": f"{base}/mcp"},
        "auth": auth_mode(),
        "capabilities": ["table", "timeseries", "link"],
        "permission": "read",
    }
    if not pinned:
        del m["icon"]  # the icon is served by the web app, not the API
    else:
        m["sso"] = {"path": "/sso"}
        m["deepLinks"] = {"home": "/", "sql": "/sql?sql={sql}&run=1", "search": "/search?q={q}"}
    return m


# --- structuredContent -------------------------------------------------------------------------


def cap_note(total: int, keep: int | None = None) -> str:
    keep = ROW_CAP if keep is None else keep
    why = "the size cap" if keep < min(total, ROW_CAP) else "the row cap"
    return f"Showing the first {keep} of {total} rows ({why}); narrow the query to see the rest."


def fit_rows(rows: list[Any], budget: int = BYTE_BUDGET) -> int:
    """How many leading rows fit in `budget` JSON bytes, at most ROW_CAP."""
    used = 0
    for n, r in enumerate(rows[:ROW_CAP]):
        used += len(json.dumps(r, default=str)) + 1
        if used > budget:
            return n
    return min(len(rows), ROW_CAP)


def table(title: str, columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    return {"orrery": 1, "type": "table", "title": title, "columns": columns, "rows": rows}


PARAM_MAX = 200  # Orrery refuses link params longer than this; the link is dropped, never truncated
LABEL_MAX = 60


def link(label: str, name: str, params: dict[str, str]) -> dict[str, Any] | None:
    """A `link` result for manifest deepLink `name`, or None: no deep links without ORRERY_BASE_URL,
    and no link for a param that is empty, "." or "..", or over PARAM_MAX UTF-16 units (the host's measure)."""
    if not _env("ORRERY_BASE_URL"):
        return None
    for v in params.values():
        if not isinstance(v, str) or not v.strip() or v in (".", ".."):
            return None
        if len(v.encode("utf-16-le")) // 2 > PARAM_MAX:
            return None
    return {"orrery": 1, "type": "link", "label": label[:LABEL_MAX], "link": name, "params": params}


def refresh(tool: str, args: dict[str, Any], every_ms: int = 60_000) -> dict[str, Any]:
    """`refresh` field: Orrery re-calls `tool` with `args` every `every_ms` ms (2000..60000)."""
    return {"tool": tool, "args": args, "everyMs": every_ms}


def _ms(v: Any) -> int | None:
    try:
        d = v if isinstance(v, date) else date.fromisoformat(str(v)[:10])
    except ValueError:
        return None
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)


def timeseries(
    title: str, series_id: str, columns: list[str], rows: list[list[Any]]
) -> tuple[dict, int]:
    """Group rows by geo into series of [epoch_ms, value]; returns (payload, points_dropped)."""
    try:
        gi, pi, vi = (columns.index(c) for c in ("geo", "period_start", "value"))
    except ValueError:
        return {"orrery": 1, "type": "timeseries", "title": title, "series": []}, 0
    by: dict[str, list[list[float]]] = {}
    n = dropped = 0
    for r in rows:
        t, v = _ms(r[pi]), r[vi]
        if t is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if n >= ROW_CAP:
            dropped += 1
            continue
        n += 1
        by.setdefault(r[gi] or "", []).append([t, v])
    one = len(by) <= 1
    series = [
        {"name": series_id if one or not g else f"{series_id} ({g})", "points": p}
        for g, p in by.items()
    ]
    return {"orrery": 1, "type": "timeseries", "title": title, "series": series}, dropped
