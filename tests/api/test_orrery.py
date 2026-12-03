"""Orrery app support: service JWT on /mcp, manifest, structuredContent, readOnlyHint.

Synthetic tokens and fixture data; offline.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
from fastapi.testclient import TestClient
from mcp import Client

from statmesh import mcp_server, orrery, service
from statmesh.api.app import create_app
from statmesh.mcp_server import build_server
from statmesh.settings import Settings

from ..query.test_paging_and_partial import data  # noqa: F401

SECRET = "test-secret-not-real"


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def token(secret=SECRET, alg="HS256", **over):
    now = int(time.time())
    claims = {
        "iss": "orrery",
        "aud": "statmesh",
        "sub": "a@example.com",
        "iat": now,
        "exp": now + 60,
    }
    claims |= over
    head = b64(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    sig = (
        b""
        if alg == "none"
        else hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    )
    return f"{head}.{body}.{b64(sig)}"


@pytest.fixture
def jwks(monkeypatch):
    private_key = ec.generate_private_key(ec.SECP256R1())
    public = private_key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": b64(public.x.to_bytes(32, "big")),
        "y": b64(public.y.to_bytes(32, "big")),
        "kid": "test-key",
        "alg": "ES256",
        "use": "sig",
    }
    monkeypatch.delenv("ORRERY_APP_SECRET", raising=False)
    monkeypatch.delenv("STATMESH_MCP_PUBLIC", raising=False)
    monkeypatch.setenv("ORRERY_URL", "https://dev-chat-beta.vercel.app")
    monkeypatch.setenv("ORRERY_JWKS_URL", "https://keys.example.test/jwks.json")
    orrery._jwks_cache.clear()
    orrery._jwks_last_attempt.clear()
    monkeypatch.setattr(orrery, "_fetch_jwks", lambda url: {"keys": [jwk]})

    def sign(kid="test-key", **over):
        now = int(time.time())
        claims = {
            "iss": "https://dev-chat-beta.vercel.app",
            "aud": "statmesh",
            "sub": "a@example.com",
            "iat": now,
            "exp": now + 60,
            "jti": "test-jti",
        }
        claims.update(over)
        head = b64(json.dumps({"alg": "ES256", "typ": "JWT", "kid": kid}).encode())
        body = b64(json.dumps(claims).encode())
        der = private_key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{head}.{body}.{b64(signature)}"

    return private_key, jwk, sign


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("ORRERY_APP_SECRET", SECRET)


@pytest.mark.parametrize(
    "tok",
    [
        token(secret="other"),
        token(aud="someone-else"),
        token(iss="evil"),
        token(exp=int(time.time()) - 120),
        token(alg="none"),
        token(alg="HS512"),
        token(sub=""),
        token(purpose="sso"),  # handoff tokens are not service tokens
        "garbage",
    ],
)
def test_bad_tokens_rejected(secret, tok):
    with pytest.raises(orrery.AuthError):
        orrery.verify_jwt(tok)


def test_good_token_and_skew(secret):
    assert orrery.verify_jwt(token())["sub"] == "a@example.com"
    assert orrery.verify_jwt(token(exp=int(time.time()) - 10))  # inside the 30 s skew


def test_custom_app_id_and_issuer(secret, monkeypatch):
    monkeypatch.setenv("ORRERY_APP_ID", "stats2")
    monkeypatch.setenv("ORRERY_ISSUER", "o2")
    with pytest.raises(orrery.AuthError):
        orrery.verify_jwt(token())
    assert orrery.verify_jwt(token(aud="stats2", iss="o2"))


def app_client(tmp_path):
    service.configure(Settings(data_dir=tmp_path, allowed_hosts=("testserver",)))
    return TestClient(create_app())


def post_mcp(c, tok=None):
    h = {"accept": "application/json, text/event-stream"}
    if tok:
        h["authorization"] = f"Bearer {tok}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    return c.post("/mcp", json=body, headers=h)


def test_mcp_requires_token_when_secret_set(secret, tmp_path, caplog):
    with app_client(tmp_path) as c:
        assert post_mcp(c).status_code == 401
        assert post_mcp(c, token(secret="x")).status_code == 401
        with caplog.at_level(logging.INFO, logger="statmesh.orrery"):
            assert post_mcp(c, token()).status_code != 401
        assert "a@example.com" in caplog.text
        assert c.get("/sources").status_code == 200  # REST untouched


def test_jwks_mode_requires_and_accepts_token(tmp_path, jwks):
    _, _, sign = jwks
    with app_client(tmp_path) as c:
        assert post_mcp(c).status_code == 401
        assert post_mcp(c, sign()).status_code != 401
        assert c.get("/.well-known/orrery-app.json").json()["auth"] == "orrery-jwks"


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "someone-else"},
        {"iss": "https://evil.example"},
        {"exp": int(time.time()) - 120},
        {"iat": int(time.time()) + 120},
        {"purpose": "sso"},
    ],
)
def test_jwks_rejects_bad_claims(jwks, claims):
    _, _, sign = jwks
    with pytest.raises(orrery.AuthError):
        orrery.verify_jwt(sign(**claims))


def test_jwks_rejects_alg_none_and_hs256(jwks):
    _, _, _ = jwks
    with pytest.raises(orrery.AuthError, match="alg"):
        orrery.verify_jwt(token(alg="none"))
    with pytest.raises(orrery.AuthError, match="alg"):
        orrery.verify_jwt(token())


def test_jwks_rejects_unknown_kid(jwks):
    _, _, sign = jwks
    unknown = sign(kid="unknown-key")
    with pytest.raises(orrery.AuthError, match="unknown kid"):
        orrery.verify_jwt(unknown)


def test_jwks_rejects_private_jwk(jwks, monkeypatch):
    private_key, jwk, sign = jwks
    private_numbers = private_key.private_numbers()
    private_jwk = {**jwk, "d": b64(private_numbers.private_value.to_bytes(32, "big"))}
    monkeypatch.setattr(orrery, "_fetch_jwks", lambda url: {"keys": [private_jwk]})
    orrery._jwks_cache.clear()
    with pytest.raises(orrery.AuthError, match="invalid signing key"):
        orrery.verify_jwt(sign())


def test_jwks_accepts_valid_token(jwks):
    _, _, sign = jwks
    assert orrery.verify_jwt(sign())["sub"] == "a@example.com"


def test_failed_jwks_fetch_is_not_retried_within_60_seconds(jwks, monkeypatch):
    fetches = 0

    def fail_fetch(url):
        nonlocal fetches
        fetches += 1
        raise OSError("offline")

    monkeypatch.setattr(orrery, "_fetch_jwks", fail_fetch)
    for _ in range(2):
        with pytest.raises(orrery.AuthError):
            orrery._jwks_key(orrery._jwks_url(), "missing")
    assert fetches == 1


def test_stale_jwks_key_is_used_when_refresh_fails(jwks, monkeypatch):
    _, jwk, _ = jwks
    url = orrery._jwks_url()
    orrery._jwks_cache[url] = (time.monotonic() - 1, {"test-key": jwk})
    orrery._jwks_last_attempt.pop(url, None)

    def fail_fetch(url):
        raise OSError("offline")

    monkeypatch.setattr(orrery, "_fetch_jwks", fail_fetch)
    assert orrery._jwks_key(url, "test-key") == jwk


def test_http_jwks_url_is_rejected(monkeypatch):
    monkeypatch.setenv("ORRERY_JWKS_URL", "http://keys.example.test/jwks.json")
    with pytest.raises(orrery.AuthError, match="bad ORRERY_JWKS_URL"):
        orrery._jwks_url()


def test_http_orrery_url_is_only_allowed_for_localhost(monkeypatch):
    monkeypatch.setenv("ORRERY_URL", "http://orrery.example/path")
    with pytest.raises(orrery.AuthError, match="bad ORRERY_URL"):
        orrery._orrery_origin()
    monkeypatch.setenv("ORRERY_URL", "http://localhost:3000/path")
    assert orrery._orrery_origin() == "http://localhost:3000"
    monkeypatch.setenv("ORRERY_URL", "http://[::1]:3000/path")
    assert orrery._orrery_origin() == "http://[::1]:3000"
    monkeypatch.setenv("ORRERY_JWKS_URL", "http://[::1]:3000/keys")
    assert orrery._jwks_url() == "http://[::1]:3000/keys"


def test_default_jwks_url_uses_orrery_origin(monkeypatch):
    monkeypatch.setenv("ORRERY_URL", "https://orrery.example/a/path/")
    monkeypatch.delenv("ORRERY_JWKS_URL", raising=False)
    assert orrery._jwks_url() == "https://orrery.example/.well-known/jwks.json"


def test_mcp_jwt_verification_runs_in_worker_thread(monkeypatch):
    monkeypatch.delenv("ORRERY_APP_SECRET", raising=False)
    monkeypatch.delenv("STATMESH_MCP_PUBLIC", raising=False)
    event_loop_thread = threading.get_ident()
    verification_threads = []
    unrelated_ran = False

    def verify(token):
        time.sleep(0.05)
        verification_threads.append(threading.get_ident())
        return {"sub": "threaded-user"}

    async def app(scope, receive, send):
        return None

    async def main():
        nonlocal unrelated_ran
        auth = orrery.OrreryAuth(app)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            return None

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "GET",
            "headers": [(b"authorization", b"Bearer test")],
        }

        async def unrelated_request():
            nonlocal unrelated_ran
            await asyncio.sleep(0)
            unrelated_ran = True

        await asyncio.gather(auth(scope, receive, send), unrelated_request())

    monkeypatch.setattr(orrery, "verify_jwt", verify)
    asyncio.run(main())
    assert unrelated_ran
    assert verification_threads and verification_threads[0] != event_loop_thread


def test_public_mcp_mode_has_no_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("ORRERY_APP_SECRET", raising=False)
    monkeypatch.setenv("STATMESH_MCP_PUBLIC", "1")
    with app_client(tmp_path) as c:
        assert post_mcp(c).status_code != 401
        assert c.get("/.well-known/orrery-app.json").json()["auth"] == "none"


def test_public_mcp_mode_enforces_body_limit(tmp_path, monkeypatch):
    monkeypatch.delenv("ORRERY_APP_SECRET", raising=False)
    monkeypatch.setenv("STATMESH_MCP_PUBLIC", "1")
    with app_client(tmp_path) as c:
        response = c.post(
            "/mcp",
            content=b"x" * (orrery.MAX_BODY + 1),
            headers={"accept": "application/json, text/event-stream"},
        )
    assert response.status_code == 413


def test_public_mcp_mode_audits_call(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("ORRERY_APP_SECRET", raising=False)
    monkeypatch.setenv("STATMESH_MCP_PUBLIC", "1")
    with app_client(tmp_path) as c, caplog.at_level(logging.INFO, logger="statmesh.orrery"):
        assert post_mcp(c).status_code != 401
    assert '"event": "orrery_mcp"' in caplog.text
    assert '"sub": "public"' in caplog.text


def test_manifest_shape(secret, tmp_path, monkeypatch):
    monkeypatch.delenv("ORRERY_BASE_URL", raising=False)
    with app_client(tmp_path) as c:
        m = c.get("/.well-known/orrery-app.json", headers={"host": "testserver"}).json()
    assert m["manifestVersion"] == 1 and m["id"] == "statmesh" and m["auth"] == "orrery-jwt"
    assert m["permission"] == "read" and m["capabilities"] == ["table", "timeseries", "link"]
    assert m["mcp"]["url"] == m["baseUrl"] + "/mcp" and "sso" not in m


def test_manifest_jwks_auth(tmp_path, jwks, monkeypatch):
    monkeypatch.delenv("ORRERY_BASE_URL", raising=False)
    with app_client(tmp_path) as c:
        manifest = c.get("/.well-known/orrery-app.json", headers={"host": "testserver"}).json()
    assert manifest["auth"] == "orrery-jwks"


def test_manifest_pinned_origin(secret, tmp_path, monkeypatch):
    monkeypatch.setenv("ORRERY_BASE_URL", "https://web.example.com/")
    with app_client(tmp_path) as c:
        m = c.get("/.well-known/orrery-app.json").json()
    assert (
        m["baseUrl"] == "https://web.example.com"
        and m["mcp"]["url"] == "https://web.example.com/mcp"
    )
    assert m["icon"].startswith("https://web.example.com/") and m["sso"] == {"path": "/sso"}
    assert m["deepLinks"]["sql"].startswith("/sql?") and m["deepLinks"]["search"].startswith(
        "/search?"
    )


def test_manifest_home_link_and_forwarded_origin(secret, tmp_path, monkeypatch):
    monkeypatch.setenv("ORRERY_BASE_URL", "https://web.example.com")
    with app_client(tmp_path) as c:
        assert c.get("/.well-known/orrery-app.json").json()["deepLinks"]["home"] == "/"
        monkeypatch.delenv("ORRERY_BASE_URL")
        h = {"x-forwarded-host": "statmesh.example.com", "x-forwarded-proto": "http"}
        m = c.get("/.well-known/orrery-app.json", headers=h).json()
    assert (
        m["baseUrl"] == "https://statmesh.example.com" and "sso" not in m
    )  # never http off localhost
    assert orrery.request_origin("http", "localhost:8000") == "http://localhost:8000"


def test_oversize_body_is_413(secret, tmp_path):
    with app_client(tmp_path) as c:
        h = {"accept": "application/json, text/event-stream", "authorization": f"Bearer {token()}"}
        r = c.post("/mcp", content=b"x" * (orrery.MAX_BODY + 1), headers=h)
    assert r.status_code == 413 and r.json()["error"]["code"] == -32600


def call(name, **args):
    async def go():
        async with Client(build_server()) as c:
            return await c.call_tool(name, args)

    return asyncio.run(go())


def test_tools_are_read_only():
    async def go():
        async with Client(build_server()) as c:
            return (await c.list_tools()).tools

    tools = asyncio.run(go())
    assert tools and all(t.annotations and t.annotations.read_only_hint for t in tools)


def test_open_sql_and_open_search_return_link_results(monkeypatch):
    monkeypatch.setenv("ORRERY_BASE_URL", "https://x.test")
    links = orrery.manifest("https://x.test")["deepLinks"]
    for name, arg, key, value in (
        ("open_sql", "sql", "sql", "SELECT 1 AS x"),
        ("open_search", "q", "search", "unemployment"),
    ):
        s = call(name, **{arg: value}).structured_content
        assert s["orrery"] == 1 and s["type"] == "link" and s["link"] == key
        assert s["params"] == {arg: value} and 0 < len(s["label"]) <= 60
        assert "{" + arg + "}" in links[key]  # params match the template placeholders exactly


def test_open_sql_and_open_search_omit_the_link_when_too_long_or_empty(monkeypatch):
    monkeypatch.setenv("ORRERY_BASE_URL", "https://x.test")
    for name, arg in (("open_sql", "sql"), ("open_search", "q")):
        for v in ("x" * 201, "  "):
            r = call(name, **{arg: v})
            assert not r.is_error and r.structured_content is None
            assert json.loads(r.content[0].text)["link"] is None
    ok = "SELECT " + "1" * 190  # 197 chars, a valid SELECT
    assert call("open_sql", sql=ok).structured_content["params"] == {"sql": ok}
    assert call("open_search", q="y" * 200).structured_content["params"] == {"q": "y" * 200}


def test_open_sql_runs_sqlsafe_first(monkeypatch):
    monkeypatch.setenv("ORRERY_BASE_URL", "https://x.test")
    for bad in ("DROP TABLE series", "SELECT 1; SELECT 2", "just words"):
        r = call("open_sql", sql=bad)
        assert not r.is_error and r.structured_content is None
        assert json.loads(r.content[0].text)["link"] is None


def test_link_needs_base_url_and_measures_like_the_host(monkeypatch):
    monkeypatch.delenv("ORRERY_BASE_URL", raising=False)
    assert orrery.link("l", "search", {"q": "gdp"}) is None  # no deepLinks in the manifest
    monkeypatch.setenv("ORRERY_BASE_URL", "https://x.test")
    assert orrery.link("l", "search", {"q": "gdp"})["params"] == {"q": "gdp"}
    for v in (".", ".."):
        assert orrery.link("l", "search", {"q": v}) is None
    assert orrery.link("l", "search", {"q": "..."}) is not None
    assert orrery.link("l", "search", {"q": "a" * 200}) is not None
    assert orrery.link("l", "search", {"q": "😀" * 100}) is not None  # 200 UTF-16 units
    assert orrery.link("l", "search", {"q": "😀" * 101}) is None  # 101 code points, 202 units


def test_run_sql_structured(data):  # noqa: F811
    r = call("run_sql", sql="SELECT 1 AS x")
    s = r.structured_content
    assert (
        s["orrery"] == 1 and s["type"] == "table" and s["columns"] == ["x"] and s["rows"] == [[1]]
    )
    assert json.loads(r.content[0].text)["rows"] == [[1]]  # text output unchanged


def test_run_sql_row_cap(data, monkeypatch):  # noqa: F811
    monkeypatch.setattr(orrery, "ROW_CAP", 3)
    r = call("run_sql", sql="SELECT value FROM observations")
    s = r.structured_content
    assert len(s["rows"]) == 3 and s["truncated"] and "first 3 of" in s["warning"]
    assert "first 3 of" in r.content[0].text


def test_run_sql_byte_budget(data, monkeypatch):  # noqa: F811
    monkeypatch.setattr(orrery, "BYTE_BUDGET", 2200)
    r = call("run_sql", sql="SELECT series_id, value FROM observations")
    s = r.structured_content
    assert (
        0 < len(s["rows"]) < 30 and len(json.dumps(s)) <= 2000 + 40
    )  # + `rows` re-added warning slack
    assert s["truncated"] and "size cap" in r.content[0].text


def test_non_contract_tools_have_no_structured_content(data):  # noqa: F811
    assert call("list_sources").structured_content is None
    assert call("describe_schema").structured_content is None
    r = call("related_series", series_id="open:D:U1").structured_content
    assert r["type"] == "table" and r["columns"][0] == "series_id"


def test_get_observations_timeseries(data):  # noqa: F811
    s = call("get_observations", series_id="open:D:U1").structured_content
    assert (
        s["orrery"] == 1 and s["type"] == "timeseries" and s["columns"][0] == "geo"
    )  # old shape kept
    assert {x["name"] for x in s["series"]} == {"open:D:U1 (IND)", "open:D:U1 (USA)"}
    t, v = s["series"][0]["points"][0]
    assert isinstance(t, int) and t == 1577836800000 and isinstance(v, (int, float))


def set_freq(data, series_key, freq):  # noqa: F811
    with closing(sqlite3.connect(data / "catalog.sqlite")) as db, db:
        db.execute("UPDATE series SET freq=? WHERE series_key=?", (freq, series_key))


def test_refresh_only_on_daily_get_observations(data):  # noqa: F811
    assert "refresh" not in call("get_observations", series_id="open:D:U1").structured_content
    set_freq(data, "open:D:U1", "D")
    r = call("get_observations", series_id="open:D:U1", geo="IND", start="2020-01-01", limit=5)
    ref = r.structured_content["refresh"]
    assert ref == {
        "tool": "get_observations",
        "args": {"series_id": "open:D:U1", "start": "2020-01-01", "geo": "IND", "limit": 5},
        "everyMs": 60000,
    }
    assert 2000 <= ref["everyMs"] <= 60000
    again = call(ref["tool"], **ref["args"]).structured_content  # the refresh call itself
    assert again["type"] == "timeseries" and again["series"] and "refresh" in again
    assert "refresh" not in call("run_sql", sql="SELECT 1 AS x").structured_content
    assert "refresh" not in call("search_series", q="Unemployment").structured_content


def test_search_and_describe_structured(data):  # noqa: F811
    s = call("search_series", geo="IND").structured_content
    assert (
        s["type"] == "table" and s["columns"][0] == "series_id" and len(s["rows"]) == len(s["hits"])
    )
    d = call("describe_series", series_id="open:D:U1").structured_content
    assert (
        d["type"] == "table"
        and d["columns"] == ["field", "value"]
        and d["series_id"] == "open:D:U1"
    )


def test_mcp_server_still_exports_default_rows():
    assert mcp_server.DEFAULT_ROWS == 200


# --- user-caused tool errors reach the model as isError with the reason ---------------------------


def call_raw(name, **args):
    async def go():
        async with Client(build_server()) as c:
            return await c.call_tool(name, args)

    return asyncio.run(go())


def err_text(r):
    assert r.is_error
    return r.content[0].text


def test_bad_sql_error_is_readable(data):  # noqa: F811
    t = err_text(call_raw("run_sql", sql="SELEC 1"))
    assert "syntax error" in t.lower() and "Traceback" not in t


def test_rejected_sql_error_is_readable_and_read_only_holds(data):  # noqa: F811
    assert "only a single SELECT" in err_text(call_raw("run_sql", sql="DROP TABLE observations"))
    assert "not allowed" in err_text(
        call_raw("run_sql", sql="SELECT * FROM read_csv('/etc/passwd')")
    )
    assert "not allowed" in err_text(call_raw("run_sql", sql="SELECT getenv('ORRERY_APP_SECRET')"))


def test_unknown_series_and_bad_parameter_are_readable(data):  # noqa: F811
    assert "unknown series" in err_text(call_raw("get_observations", series_id="nope"))
    assert "unknown series" in err_text(call_raw("get_observations", series_id="open:D:NOPE"))
    assert err_text(
        call_raw("describe_series", series_id="open:D:NOPE")
    )  # KeyError carries its text
    assert "unknown geo" in err_text(
        call_raw("get_observations", series_id="open:D:U1", geo="ZZZZ")
    )
    assert "offset needs limit" in err_text(
        call_raw("get_observations", series_id="open:D:U1", offset=1)
    )


def test_user_error_masks_paths_and_keeps_one_line():
    e = ValueError("IO Error: No files found at '/srv/app/data/obs/x/part.parquet'\nLINE 1: SELECT")
    t = mcp_server.user_error(e)
    assert "/srv" not in t and "<path>" in t and "\n" not in t
    assert mcp_server.user_error(KeyError("unknown series x")) == "unknown series x"
    assert len(mcp_server.user_error(ValueError("x" * 5000))) <= mcp_server._MAX_ERR


def test_unexpected_errors_stay_generic(data, monkeypatch):  # noqa: F811
    def boom(sql):
        raise RuntimeError("secret-internal /srv/db postgres://u:pw@h/db")

    monkeypatch.setattr(service, "run_sql", boom)
    t = err_text(call_raw("run_sql", sql="SELECT 1"))
    assert t == "Error executing tool run_sql"


# --- per-user quota on tools/call only ---------------------------------------------------------


def rpc_post(c, tok, method, id=1, **params):
    h = {"accept": "application/json, text/event-stream", "authorization": f"Bearer {tok}"}
    body = {"jsonrpc": "2.0", "id": id, "method": method, "params": params}
    return c.post("/mcp", json=body, headers=h)


@pytest.fixture(autouse=True)
def _fresh_quota():
    orrery._calls.clear()


def test_quota_counts_tool_calls_only_and_is_per_user(secret, tmp_path, monkeypatch):
    monkeypatch.setenv("ORRERY_RATE_LIMIT_PER_MIN", "2")
    a, b = token(), token(sub="b@example.com")
    with app_client(tmp_path) as c:
        for _ in range(
            5
        ):  # handshake and list never count (400: no MCP session here, not our concern)
            assert rpc_post(c, a, "tools/list").status_code != 429
        assert rpc_post(c, a, "tools/call", name="list_sources", arguments={}).status_code != 429
        assert rpc_post(c, a, "tools/call", name="list_sources", arguments={}).status_code != 429
        r = rpc_post(c, a, "tools/call", id=7, name="list_sources", arguments={})
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
        assert r.json()["id"] == 7 and "retry in" in r.json()["error"]["message"]
        assert rpc_post(c, a, "tools/list").status_code != 429  # list is still allowed
        assert rpc_post(c, b, "tools/call", name="list_sources", arguments={}).status_code != 429


def test_quota_window_slides_and_default_is_60(monkeypatch):
    monkeypatch.delenv("ORRERY_RATE_LIMIT_PER_MIN", raising=False)
    assert orrery.rate_limit_per_min() == 60
    monkeypatch.setenv("ORRERY_RATE_LIMIT_PER_MIN", "2")
    assert orrery.rate_check("u", now=100) == 0 and orrery.rate_check("u", now=110) == 0
    assert 49 <= orrery.rate_check("u", now=111) <= 50
    assert orrery.rate_check("u", now=161) == 0  # the first call left the window
    monkeypatch.setenv("ORRERY_RATE_LIMIT_PER_MIN", "0")
    assert orrery.rate_check("u", 1000, now=162) == 0  # off


def test_quota_counts_batches(secret, tmp_path, monkeypatch):
    monkeypatch.setenv("ORRERY_RATE_LIMIT_PER_MIN", "2")
    call_msg = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "list_sources"}}
    h = {"accept": "application/json, text/event-stream", "authorization": f"Bearer {token()}"}
    with app_client(tmp_path) as c:
        r = c.post("/mcp", json=[{**call_msg, "id": i} for i in range(3)], headers=h)
    assert r.status_code == 429
