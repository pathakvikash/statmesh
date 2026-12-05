"""Hosted-uploads identity: viewer token, can_serve owner rule, LicenceIndex.owner, settings."""

import base64
import hashlib
import hmac
import json

import pytest

from statmesh import orrery
from statmesh.core.catalog import Catalog
from statmesh.core.licence import can_serve
from statmesh.core.models import Licence, Manifest
from statmesh.settings import Settings
from statmesh.userauth import viewer_from_token

SECRET = "u" * 40
NOW = 1_800_000_000


def _b(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def tok(secret=SECRET, alg="HS256", **over):
    claims = {"iss": "statmesh-web", "aud": "statmesh-api", "sub": "g123", "typ": "user",
              "iat": NOW, "exp": NOW + 60} | over  # fmt: skip
    h, p = _b(json.dumps({"alg": alg, "typ": "JWT"}).encode()), _b(json.dumps(claims).encode())
    sig = (
        b""
        if alg == "none"
        else hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    )
    return f"{h}.{p}.{_b(sig)}"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("STATMESH_USER_TOKEN_SECRET", SECRET)


def test_valid_token_gives_owner_id():
    want = hashlib.sha256(b"google:g123").hexdigest()[:32]
    assert viewer_from_token(tok(), now=NOW) == want and len(want) == 32


@pytest.mark.parametrize(
    "bad",
    [
        tok(exp=NOW - 100),
        tok(alg="none"),
        tok(aud="other"),
        tok(typ="service"),
        tok(iss="orrery"),
        tok(secret="o" * 40),  # e.g. an Orrery-secret token
        tok(sub=""),
        tok(exp=NOW + 3600),  # longer-lived than the web ever mints
        tok(exp=float("nan")),  # NaN slips past `exp + skew < now`
        tok(exp=float("inf")),
        "garbage",
    ],
)
def test_bad_tokens_rejected(bad):
    with pytest.raises(orrery.AuthError):
        viewer_from_token(bad, now=NOW)


# Cross-language vector: minted by web/src/lib/user-token.ts (user-token.test.ts holds the same string).
WEB_SECRET = "test-secret-0123456789abcdef0123456789"
WEB_NOW = 1700000000
WEB_TOKEN = (
    "eyJhbGciOiJIUzI1NiJ9.eyJ0eXAiOiJ1c2VyIiwiaXNzIjoic3RhdG1lc2gtd2ViIiwiYXVkIjoic3RhdG1lc2gtYXBp"
    "Iiwic3ViIjoiZ29vZ2xlLXN1Yi0xMjMiLCJpYXQiOjE3MDAwMDAwMDAsImV4cCI6MTcwMDAwMDA2MH0."
    "2n4a-VKgfTApxTXrdh5UtcFqg2QatCC1Qq4lK_KSi_Q"
)


def test_web_minted_token_verifies(monkeypatch):
    monkeypatch.setenv("STATMESH_USER_TOKEN_SECRET", WEB_SECRET + "\n")  # web trims; so must we
    want = hashlib.sha256(b"google:google-sub-123").hexdigest()[:32]
    assert viewer_from_token(WEB_TOKEN, now=WEB_NOW) == want
    assert viewer_from_token(WEB_TOKEN, now=WEB_NOW + 60 + orrery.SKEW_S) == want
    with pytest.raises(orrery.AuthError, match="expired"):
        viewer_from_token(WEB_TOKEN, now=WEB_NOW + 61 + orrery.SKEW_S)


def test_secret_unset_or_short_rejects(monkeypatch):
    monkeypatch.setenv("STATMESH_USER_TOKEN_SECRET", "short")
    with pytest.raises(orrery.AuthError):
        viewer_from_token(tok("short"), now=NOW)


@pytest.mark.parametrize(
    ("redistribute", "mode", "owner", "viewer", "ok"),
    [
        ("no", "hosted", "o1", "o1", True),
        ("no", "hosted", "o1", "o2", False),
        ("no", "hosted", "o1", None, False),
        ("yes", "hosted", "o1", "o2", False),  # owned data is never public
        ("no", "self_host", "o1", "o2", False),
        ("yes", "hosted", None, None, True),
        ("no", "hosted", None, "o1", False),
        ("no", "self_host", None, None, True),
    ],
)
def test_can_serve_owner_table(redistribute, mode, owner, viewer, ok):
    lic = Licence(name="n", url="u", redistribute=redistribute, attribution="a")
    assert can_serve(lic, mode, owner=owner, viewer=viewer) is ok


def test_licence_index_owner(tmp_path):
    lic = Licence(name="n", url="u", redistribute="no", attribution="a")
    c = Catalog(tmp_path / "c.sqlite")
    c.upsert_source(
        Manifest(id="up_a", name="A", kind="file", licence=lic, options={"owner": "o1"})
    )
    c.upsert_source(Manifest(id="up_b", name="B", kind="file", licence=lic))
    c.upsert_source(
        Manifest(id="pub", name="P", kind="custom", licence=lic, options={"owner": "x"})
    )
    ix = c.licence_index()
    assert (ix.owner("up_a"), ix.owner("up_b"), ix.owner("pub"), ix.owner("nope")) == (
        "o1",
        None,
        None,
        None,
    )
    c.upsert_source(
        Manifest(id="up_b", name="B", kind="file", licence=lic, options={"owner": "o2"})
    )
    assert c.licence_index().owner("up_b") == "o2"  # cache follows catalog version
    c.close()


def test_rate_check_limit_override():
    assert orrery.rate_check("rl-user", 2, now=1000.0, limit=2) == 0
    assert orrery.rate_check("rl-user", 1, now=1001.0, limit=2) > 0
    assert orrery.rate_check("rl-user", 1, now=1001.0, limit=0) == 0


S3 = {
    f"STATMESH_S3_{k}": "x"
    for k in ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
}


def test_settings_hosted_uploads(monkeypatch):
    d = Settings.from_env({})
    assert not d.hosted_uploads and d.upload_max_mb == 200 and d.upload_quota_mb == 25
    assert (d.upload_max_sources, d.upload_rate_per_min, d.viewer_duckdb_memory) == (10, 20, "64MB")
    s = Settings.from_env({"STATMESH_MODE": "hosted", "STATMESH_HOSTED_UPLOADS": "1"})
    assert s.hosted_uploads and s.upload_max_mb == 4
    assert Settings.from_env({"STATMESH_MODE": "hosted"}).upload_max_mb == 200
    s = Settings.from_env({"STATMESH_MODE": "hosted", "STATMESH_HOSTED_UPLOADS": "1",
                           "STATMESH_UPLOAD_MAX_MB": "2", "STATMESH_UPLOAD_QUOTA_MB": "5"})  # fmt: skip
    assert s.upload_max_mb == 2 and s.upload_quota_mb == 5
    base = {
        "STATMESH_MODE": "hosted",
        "STATMESH_HOSTED_UPLOADS": "1",
        "STATMESH_DISABLE": "sec_edgar",
    }
    for k, v in S3.items():
        monkeypatch.setenv(k, v)
    Settings.from_env(base).validate()
    monkeypatch.delenv("STATMESH_S3_BUCKET")
    with pytest.raises(ValueError, match="STATMESH_S3_BUCKET"):
        Settings.from_env(base).validate()
    monkeypatch.setenv("STATMESH_S3_BUCKET", "b")
    monkeypatch.setenv("STATMESH_USER_TOKEN_SECRET", "short")
    with pytest.raises(ValueError, match="TOKEN_SECRET"):
        Settings.from_env(base).validate()
