"""Hosted uploads over REST/MCP (synthetic data, offline; S3 is the dict-backed fake from
tests/ingest/test_hosted_uploads_backend.py; tokens are minted with a test secret)."""

import asyncio
import base64
import hashlib
import hmac
import importlib.util
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from statmesh import orrery, service
from statmesh.api.app import create_app
from statmesh.core.generic.file import ROBOTS_MAX_BYTES, robots_ok
from statmesh.core.http import ERROR_BODY_CAP, HttpClient
from statmesh.core.models import Licence, Manifest
from statmesh.mcp_server import build_server
from statmesh.settings import Settings

_spec = importlib.util.spec_from_file_location(
    "hosted_backend", Path(__file__).parents[1] / "ingest" / "test_hosted_uploads_backend.py"
)
backend = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backend)

SECRET = "t" * 40
CSV, MAPPING = backend.CSV, backend.MAPPING
UP = {"X-Statmesh-Upload": "1"}
NAME = "Zebra Private GDP"


def _b(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def tok(sub="user-a", secret=SECRET, **over):
    now = int(time.time())
    claims = {"iss": "statmesh-web", "aud": "statmesh-api", "sub": sub, "typ": "user",
              "iat": now, "exp": now + 60} | over  # fmt: skip
    h, p = _b(b'{"alg":"HS256","typ":"JWT"}'), _b(json.dumps(claims).encode())
    sig = hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{_b(sig)}"


def hdr(sub="user-a", **kw):
    return {"x-statmesh-user": tok(sub, **kw)}


def start(tmp_path, monkeypatch, *, flag=True, **kw):
    for k, v in {"STATMESH_USER_TOKEN_SECRET": SECRET, "STATMESH_MODE": "hosted",
                 "STATMESH_DATA_DIR": str(tmp_path)}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    if flag:
        monkeypatch.setenv("STATMESH_HOSTED_UPLOADS", "1")
    store = backend.fake()[0]
    monkeypatch.setattr(service, "_upload_store", store)
    orrery._calls.clear()
    service.configure(Settings(
        data_dir=tmp_path, mode="hosted", hosted_uploads=flag, upload_max_mb=1, ondemand=False,
        allowed_hosts=("testserver",), **kw))  # fmt: skip
    return TestClient(create_app())


@pytest.fixture
def c(tmp_path, monkeypatch):
    with start(tmp_path, monkeypatch) as c:
        yield c
    service.configure(Settings(data_dir=tmp_path / "x"))


def ingest_as_a(c, name=NAME):
    r = c.post("/uploads", params={"filename": "d.csv"}, content=CSV, headers={**UP, **hdr()})
    assert r.status_code == 200, r.text
    uid = r.json()["upload_id"]
    r = c.post(f"/uploads/{uid}/ingest", headers={**UP, **hdr()},
               json={"mapping": MAPPING, "geo_fixes": {}, "name": name})  # fmt: skip
    assert r.status_code == 200, r.text
    return uid, r.json()["source_id"]


def test_owner_sees_own_everyone_else_nothing(c, monkeypatch):
    uid, sid = ingest_as_a(c)
    # A: search, describe, observations, query, CSV
    hits = c.get("/search", params={"q": "gdp"}, headers=hdr()).json()["hits"]
    assert hits
    key = hits[0]["series_id"]
    assert c.get(f"/series/{key}", headers=hdr()).status_code == 200
    assert c.get(f"/series/{key}/observations", headers=hdr()).json()["rows"]
    q = c.post("/query", json={"sql": "SELECT count(*) FROM observations"}, headers=hdr())
    assert q.json()["rows"] == [[2]]
    csv = c.get(f"/series/{key}/observations.csv", headers=hdr())
    assert csv.status_code == 200 and "1000" in csv.text
    assert [u["source_id"] for u in c.get("/uploads", headers=hdr()).json()] == [sid]
    # anonymous, user B, bad-flag-free: nothing
    for h in ({}, hdr("user-b")):
        assert c.get("/search", params={"q": "gdp"}, headers=h).json()["hits"] == []
        assert c.get(f"/series/{key}", headers=h).status_code == 404
        assert c.get(f"/series/{key}/observations", headers=h).status_code == 404
        assert c.get(f"/series/{key}/observations.csv", headers=h).status_code == 404
        qq = c.post("/query", json={"sql": "SELECT count(*) FROM observations"}, headers=h)
        assert qq.json()["rows"] == [[0]]
        assert c.get(f"/series/{key}/related", headers=h).status_code == 404
        for path in ("/sources", "/graph"):
            t = c.get(path, headers=h).text
            assert NAME not in t and sid not in t
    assert c.get("/uploads", headers=hdr("user-b")).json() == []
    assert c.get("/uploads").status_code == 401  # flag on, no viewer
    assert c.get(f"/uploads/{uid}/preview", headers=hdr("user-b")).status_code == 404
    # shares and the public-only MCP tools never carry A's data (even for A's own token elsewhere)
    ev = [{"t": "call", "id": "c0", "name": "describe_series", "input": {"series_id": key}},
          {"t": "result", "id": "c0", "name": "describe_series",
           "output": {"series_id": key, "title": NAME}}]  # fmt: skip
    r = c.post("/shares", json={"question": "q", "events": ev}, headers=hdr("user-b"))
    if r.status_code == 200:
        got = c.get(f"/shares/{r.json()['id']}").text
        assert "1000" not in got and "Private upload" not in got
    mh = {"accept": "application/json, text/event-stream", "authorization": "Bearer x"}
    monkeypatch.setenv("ORRERY_APP_SECRET", "test-secret-not-real")
    monkeypatch.setattr(orrery, "verify_jwt", lambda token: {"sub": "m@example.com"})
    assert mh  # MCP is exercised in-process (same service calls, no viewer)

    async def go():
        async with Client(build_server()) as m:
            return (
                await m.call_tool("search_series", {"q": "gdp"}),
                await m.call_tool("describe_series", {"series_id": key}),
                await m.call_tool("get_observations", {"series_id": key}),
                await m.call_tool("run_sql", {"sql": "SELECT count(*) AS n FROM observations"}),
            )

    s, d, o, sql = asyncio.run(go())
    assert not s.structured_content["hits"]
    assert d.is_error and o.is_error
    assert sql.structured_content["rows"] == [[0]]


def test_cache_headers_and_bad_token(c):
    assert c.get("/search", params={"q": "gdp"}, headers=hdr()).headers["cache-control"] == (
        "private, no-store"
    )
    assert "private" not in c.get("/search", params={"q": "gdp"}).headers["cache-control"]
    for bad in (tok(secret="z" * 40), "garbage", tok(typ="svc"), tok(iss="x")):
        r = c.get("/search", params={"q": "gdp"}, headers={"x-statmesh-user": bad})
        assert r.status_code == 401 and r.headers["cache-control"] == "private, no-store"
    assert c.get("/search", params={"q": "gdp"}, headers={"x-statmesh-user": ""}).status_code == 200


def test_upload_error_mapping(tmp_path, monkeypatch):
    with start(tmp_path, monkeypatch, upload_rate_per_min=1) as c:
        r = c.post("/uploads", params={"filename": "d.csv"}, content=CSV, headers={**UP, **hdr()})
        assert r.status_code == 200
        r = c.post("/uploads", params={"filename": "d.csv"}, content=CSV, headers={**UP, **hdr()})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
        # mutating routes still need the CSRF header
        assert c.post("/uploads", params={"filename": "d.csv"}, content=CSV,
                      headers=hdr("user-c")).status_code == 403  # fmt: skip
        for exc, code in ((service.UploadBusy("b"), 429), (service.UploadStoreError("s"), 502),
                          (service.UploadQuotaExceeded("q"), 413)):  # fmt: skip

            def boom(*a, _e=exc, **k):
                raise _e

            monkeypatch.setattr(service, "list_uploads", boom)
            assert c.get("/uploads", headers=hdr("user-c")).status_code == code
    service.configure(Settings(data_dir=tmp_path / "x"))


def test_flag_off_routes_absent_and_header_ignored(tmp_path, monkeypatch):
    with start(tmp_path, monkeypatch, flag=False) as c:
        assert c.get("/uploads", headers=hdr()).status_code == 404
        assert c.post("/uploads", params={"filename": "d.csv"}, content=CSV,
                      headers={**UP, **hdr()}).status_code == 404  # fmt: skip
        plain = c.get("/search", params={"q": "gdp"})
        withh = c.get("/search", params={"q": "gdp"}, headers=hdr())
        bad = c.get("/search", params={"q": "gdp"}, headers={"x-statmesh-user": "garbage"})
        assert plain.content == withh.content == bad.content and bad.status_code == 200
        q = {"sql": "SELECT count(*) FROM observations"}
        assert c.post("/query", json=q, headers=hdr()).content == c.post("/query", json=q).content
    service.configure(Settings(data_dir=tmp_path / "x"))


# ---- review leftovers: robots.txt and error-body caps ----------------------------------------


def _client(tmp_path, handler):
    man = Manifest(id="t", name="t", kind="file", licence=Licence(
        name="x", url="", redistribute="no", attribution="x"))  # fmt: skip
    return HttpClient(
        man, Settings(data_dir=tmp_path), None, transport=httpx.MockTransport(handler)
    )


def test_robots_body_cap(tmp_path):
    big = "User-agent: *\nAllow: /\n" + "#" * ROBOTS_MAX_BYTES
    ok = "User-agent: *\nDisallow: /private\n"
    for body, want in ((ok, True), (big, False)):
        c = _client(tmp_path, lambda r, b=body: httpx.Response(200, text=b))
        assert robots_ok("https://h.test/pub", c) is want
    c = _client(tmp_path, lambda r: httpx.Response(200, text=ok))
    assert robots_ok("https://h.test/private/x", c) is False


def test_download_error_body_is_capped(tmp_path):
    served = []

    def handler(req):
        def gen():
            for _ in range(200):  # 200 x 16 KB, far over the cap
                served.append(1)
                yield b"e" * 16384

        return httpx.Response(404, content=gen())

    c = _client(tmp_path, handler)
    with pytest.raises(httpx.HTTPStatusError) as e:
        c.download("https://h.test/f", tmp_path / "f")
    assert len(e.value.response.content) <= ERROR_BODY_CAP and len(served) < 20


# ---- hydration must not break reads (bucket outage, busy gate) -------------------------------


def test_hydrate_failure_degrades_reads_only(c, monkeypatch):
    real = service.uploads.hydrate

    def down(*a, **k):
        raise httpx.ConnectError("bucket down")

    monkeypatch.setattr(service.uploads, "hydrate", down)
    r = c.get("/search", params={"q": "gdp"}, headers=hdr())
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert c.get("/uploads", headers=hdr()).status_code == 502
    assert not service._hydrated  # retried next time
    monkeypatch.setattr(service.uploads, "hydrate", real)
    assert c.get("/search", params={"q": "gdp"}, headers=hdr()).status_code == 200
    assert len(service._hydrated) == 1


def test_busy_gate_bounded_wait(c, monkeypatch):
    monkeypatch.setattr(service, "HYDRATE_WAIT_S", 0.05)
    assert service._upload_gate.acquire(blocking=False)  # another user's ingest
    try:
        t = time.monotonic()
        assert c.get("/search", params={"q": "gdp"}, headers=hdr()).status_code == 200
        assert c.get(f"/series/{'x' * 8}", headers=hdr()).status_code == 404
        r = c.get("/uploads", headers=hdr())
        assert r.status_code == 429 and r.headers["retry-after"] == "5"
        assert time.monotonic() - t < 2
        assert not service._hydrated
    finally:
        service._upload_gate.release()
    assert c.get("/uploads", headers=hdr()).status_code == 200


def test_vary_and_flag_off_header_parity(tmp_path, monkeypatch):
    with start(tmp_path, monkeypatch, cache_max_age_s=60) as c:
        assert "x-statmesh-user" in c.get("/search", params={"q": "gdp"}).headers["vary"]
    with start(tmp_path, monkeypatch, flag=False, cache_max_age_s=60) as c:
        plain = c.get("/search", params={"q": "gdp"})
        withh = c.get("/search", params={"q": "gdp"}, headers=hdr())
        drop = ("x-request-id", "date", "server-timing")
        assert {k: v for k, v in plain.headers.items() if k not in drop} == {
            k: v for k, v in withh.headers.items() if k not in drop
        }
        assert "x-statmesh-user" not in plain.headers.get("vary", "")
    service.configure(Settings(data_dir=tmp_path / "x"))
