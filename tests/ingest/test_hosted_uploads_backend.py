"""Hosted multi-user uploads, service layer. Synthetic data; the S3 bucket is a dict-backed
MockTransport fake (tests/ingest/test_blobstore.py)."""

import asyncio
import re
import shutil
from xml.sax.saxutils import escape

import httpx
import pytest

from statmesh import orrery, service
from statmesh.ingest.blobstore import S3Store
from statmesh.settings import Settings


def fake(pagesize=2):
    """Dict-backed S3: PUT/GET/DELETE and paginated ListObjectsV2 over httpx.MockTransport."""
    objs: dict[str, bytes] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        assert re.search(r"Signature=[0-9a-f]{64}$", req.headers["authorization"])
        path = req.url.path.removeprefix("/bkt").lstrip("/")
        if req.method == "PUT":
            objs[path] = req.read()
            return httpx.Response(200)
        if req.method == "DELETE":
            objs.pop(path, None)
            return httpx.Response(204)
        if path:
            return httpx.Response(200, content=objs[path]) if path in objs else httpx.Response(404)
        q = req.url.params
        keys = sorted(k for k in objs if k.startswith(q["prefix"]))
        start = int(q.get("continuation-token", 0))
        more = start + pagesize < len(keys)
        body = "".join(
            f"<Contents><Key>{escape(k)}</Key><Size>{len(objs[k])}</Size></Contents>"
            for k in keys[start : start + pagesize]
        )
        nxt = f"<NextContinuationToken>{start + pagesize}</NextContinuationToken>" if more else ""
        return httpx.Response(200, content=(
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{body}{nxt}</ListBucketResult>"))  # fmt: skip

    store = S3Store("https://s3.test", "bkt", "auto", "id", "secret",
                    transport=httpx.MockTransport(handler))  # fmt: skip
    return store, objs, None


A, B = "a" * 32, "b" * 32
CSV = b"Country,Period,Series,Val\nIndia,2020,gdp,1000\nViet Nam,2021,gdp,2\n"
MAPPING = {"geo": "Country", "geo_scheme": "name", "period": "Period", "indicator": "Series",
           "value": "Val", "unit": "usd"}  # fmt: skip


async def _chunks(b):
    yield b


def save(data=CSV, viewer=A, name="d.csv"):
    return asyncio.run(service.save_upload(name, _chunks(data), len(data), viewer=viewer))


def ingest(uid, viewer=A, name="My GDP"):
    return service.ingest_upload(uid, MAPPING, {}, name, viewer=viewer)


def configure(tmp_path, **kw):
    service.configure(Settings(
        data_dir=tmp_path, mode="hosted", hosted_uploads=True, upload_max_mb=1, ondemand=False,
        allowed_hosts=("testserver",), **kw))  # fmt: skip


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k, v in {"STATMESH_MODE": "hosted", "STATMESH_HOSTED_UPLOADS": "1",
                 "STATMESH_DATA_DIR": str(tmp_path), "STATMESH_USER_TOKEN_SECRET": "s" * 40,
                 **{f"STATMESH_S3_{n}": "x" for n in
                    ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")},
                 }.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    store, objs, _ = fake()
    monkeypatch.setattr(service, "_upload_store", store)
    orrery._calls.clear()
    configure(tmp_path)
    yield tmp_path, store, objs
    service.configure(Settings(data_dir=tmp_path / "x"))


def hits(viewer):
    return service.search_series("gdp", viewer=viewer).hits


def test_two_users_flow_and_isolation(env):
    tmp, _, objs = env
    uid = save()["upload_id"]
    assert service.preview_upload(uid, viewer=A)["header"][0] == "Country"
    assert service.check_upload_mapping(uid, MAPPING, {}, viewer=A)["series"] == 1
    out = ingest(uid)
    sid = out["source_id"]
    assert out["rows"] == 2 and sorted(objs) == [f"u/{A}/{uid}/meta.json", f"u/{A}/{uid}/raw.csv"]
    sid_hits = hits(A)
    assert sid_hits and hits(B) == [] and hits(None) == []
    sidr = sid_hits[0].series_id
    d = service.describe_series(sidr, viewer=A)
    assert d.source_url == "d.csv" and "file:" not in d.model_dump_json()
    assert service.get_observations(sidr, viewer=A).rows
    assert service.run_sql("SELECT count(*) FROM observations", viewer=A).rows == [[2]]
    assert service.run_sql("SELECT count(*) FROM observations", viewer=B).rows == [[0]]
    assert (
        service._owner_engine(A)._ensure().execute("SELECT * FROM _denied_series").fetchall() == []
    )
    # B: lists nothing; every id of A's is a 404 (KeyError), never "forbidden"
    assert service.list_uploads(viewer=B) == [] and len(service.list_uploads(viewer=A)) == 1
    for fn in (
        lambda: service.preview_upload(uid, viewer=B),
        lambda: service.check_upload_mapping(uid, MAPPING, {}, viewer=B),
        lambda: ingest(uid, viewer=B),
        lambda: ingest(sid, viewer=B),
        lambda: service.delete_upload(uid, viewer=B),
        lambda: service.delete_upload(sid, viewer=B),
    ):
        with pytest.raises(KeyError):
            fn()
    assert len(objs) == 2 and hits(A)
    service.delete_upload(sid, viewer=A)
    assert objs == {} and hits(A) == [] and service.list_uploads(viewer=A) == []
    assert not (tmp / "uploads" / uid).exists()


def test_viewer_required(env):
    for fn in (lambda: save(viewer=None), lambda: service.list_uploads(),
               lambda: service.delete_upload("abcdef012345"),
               lambda: service.preview_upload("abcdef012345")):  # fmt: skip
        with pytest.raises(service.NotSignedIn):
            fn()


def test_quota_pending_and_source_count(env, tmp_path):
    configure(tmp_path, upload_quota_mb=1)
    big = CSV + b"#" * 600_000
    save(big)
    with pytest.raises(service.UploadQuotaExceeded):  # 2 x 0.6 MB pending > 1 MB quota
        save(big)
    assert len(service.list_uploads(viewer=A)) == 1  # nothing left behind by the refusal
    configure(tmp_path, upload_quota_mb=25)
    shutil.rmtree(tmp_path / "uploads")
    ids = [save()["upload_id"] for _ in range(3)]
    with pytest.raises(service.UploadQuotaExceeded, match="wait"):
        save()
    configure(tmp_path, upload_quota_mb=25, upload_max_sources=1)
    ingest(ids[0])
    with pytest.raises(service.UploadQuotaExceeded, match="per user"):
        ingest(ids[1])
    ingest(ids[0])  # re-ingest of the same upload does not count against itself
    assert service.ingest_upload(ids[0], MAPPING, {}, "x", viewer=A)["rows"] == 2


def test_rate_limit_and_busy(env, monkeypatch):
    configure(env[0], upload_rate_per_min=2)
    save()
    save()
    with pytest.raises(service.UploadRateLimited) as e:
        save()
    assert e.value.retry_after > 0
    service.ensure_hydrated(B)  # hydration waits for the gate; do it before holding it
    assert service._upload_gate.acquire(blocking=False)
    try:
        uid = save(viewer=B)["upload_id"]
        with pytest.raises(service.UploadBusy):
            service.preview_upload(uid, viewer=B)
    finally:
        service._upload_gate.release()


def test_persist_failure_rolls_back(env, monkeypatch):
    _, store, objs = env
    uid = save()["upload_id"]

    def boom(key, path):
        raise OSError("s3 put: HTTP 500")

    monkeypatch.setattr(store, "put", boom)
    with pytest.raises(service.UploadStoreError):
        ingest(uid)
    assert objs == {} and hits(A) == [] and service.list_uploads(viewer=A) == []
    assert not list((env[0] / "user_connectors").glob("up_*"))


def test_failed_reingest_keeps_bucket_copy(env, monkeypatch):
    _, store, objs = env
    uid = save()["upload_id"]
    sid = ingest(uid)["source_id"]
    before = dict(objs)

    def boom(*a):
        raise OSError("s3 put: HTTP 503")

    monkeypatch.setattr(store, "put", boom)
    monkeypatch.setattr(store, "put_bytes", boom)
    with pytest.raises(service.UploadStoreError):
        ingest(uid, name="Renamed")
    assert objs == before  # the last good version is untouched
    monkeypatch.undo()
    monkeypatch.setattr(service, "_upload_store", store)
    # the next request restores it from the bucket
    assert [r["source_id"] for r in service.list_uploads(viewer=A)] == [sid]
    assert hits(A)
    assert ingest(uid, name="Renamed")["rows"] == 2


def test_hydrate_retries_after_transient_get_error(env, monkeypatch):
    tmp, store, objs = env
    uid = save()["upload_id"]
    sid = ingest(uid)["source_id"]
    objs[f"u/{A}/{uid}/x/stray"] = b"junk"  # a malformed key must not break listing
    service.configure(Settings(data_dir=tmp / "other"))
    shutil.rmtree(tmp)
    tmp.mkdir()
    configure(tmp)
    real_get = store.get

    def flaky(key, dest):
        raise OSError("s3 get: HTTP 500")

    monkeypatch.setattr(store, "get", flaky)
    with pytest.raises(service.UploadStoreError):
        service.list_uploads(viewer=A)
    monkeypatch.setattr(store, "get", real_get)
    assert [r["source_id"] for r in service.list_uploads(viewer=A)] == [sid]
    assert service.uploads.stored_usage(store, A)[1] == 1


def test_local_file_hosted_confined(env, tmp_path):
    from statmesh.core.generic.file import _local_file

    outside = tmp_path / "secret.csv"
    outside.write_text("x")
    (tmp_path / "uploads" / "abcdef012345").mkdir(parents=True)
    link = tmp_path / "uploads" / "abcdef012345" / "raw.csv"
    link.symlink_to(outside)
    for url in (outside.as_uri(), link.as_uri(), (tmp_path / "uploads" / ".." / "nope").as_uri()):
        with pytest.raises(PermissionError):
            _local_file(url, 1 << 20)


def test_hydrate_after_wipe_restores_owner_only(env):
    tmp, _, objs = env
    uid = save()["upload_id"]
    sid = ingest(uid)["source_id"]
    service.configure(Settings(data_dir=tmp / "other"))
    shutil.rmtree(tmp)
    tmp.mkdir()
    configure(tmp)  # a cold start: same bucket, empty disk
    assert hits(A) == []
    assert service.list_uploads(viewer=B) == [] and hits(B) == []  # B hydrates nothing of A's
    assert [r["source_id"] for r in service.list_uploads(viewer=A)] == [sid]
    found = hits(A)
    assert found and service.get_observations(found[0].series_id, viewer=A).rows
    assert hits(B) == [] and hits(None) == []
    assert service.run_sql("SELECT count(*) FROM observations", viewer=B).rows == [[0]]
    assert len(objs) == 2
    assert ingest(uid)["rows"] == 2  # still editable after the restore


def test_hydrate_skips_tampered_meta(env):
    tmp, store, _ = env
    uid = save()["upload_id"]
    ingest(uid)
    store.put_bytes(
        f"u/{A}/{uid}/meta.json", b'{"owner": "%s", "source_id": "up_x_1"}' % B.encode()
    )
    shutil.rmtree(tmp / "uploads")
    shutil.rmtree(tmp / "user_connectors")
    service._hydrated.clear()
    assert service.list_uploads(viewer=A) == []  # owner mismatch / no mapping: skipped


def test_url_import_redirect_to_metadata_refused(env, monkeypatch):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(302, headers={"location": "https://169.254.169.254/latest/x.csv"})

    monkeypatch.setattr(service, "_upload_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(service.socket, "getaddrinfo", lambda h, p: [
        (2, 1, 6, "", ("93.184.216.34" if h == "data.test" else h, 0))])  # fmt: skip
    with pytest.raises(ValueError, match="non-public"):
        service.fetch_upload_url("https://data.test/d.csv", viewer=A)
    assert service.list_uploads(viewer=A) == []
    assert not list((env[0] / "uploads").glob("*"))


def test_url_import_ok_when_public(env, monkeypatch):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if req.url.path == "/a.csv":
            return httpx.Response(302, headers={"location": "https://cdn.test/d.csv"})
        return httpx.Response(200, content=CSV)

    monkeypatch.setattr(service, "_upload_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(service.socket, "getaddrinfo",
                        lambda h, p: [(2, 1, 6, "", ("93.184.216.34", 0))])  # fmt: skip
    assert service.fetch_upload_url("https://data.test/a.csv", viewer=A)["size"] == len(CSV)


def test_flag_off_404_everywhere(tmp_path, monkeypatch):
    store, objs, _ = fake()
    monkeypatch.setattr(service, "_upload_store", store)
    service.configure(Settings(data_dir=tmp_path, mode="hosted", upload_max_mb=1))
    calls = [
        lambda: save(),
        lambda: service.fetch_upload_url("https://x.test/a.csv", viewer=A),
        lambda: service.list_uploads(viewer=A),
        lambda: service.preview_upload("abcdef012345", viewer=A),
        lambda: service.check_upload_mapping("abcdef012345", MAPPING, {}, viewer=A),
        lambda: ingest("abcdef012345"),
        lambda: service.delete_upload("abcdef012345", viewer=A),
        lambda: service.delete_upload("up_x_1234", viewer=A),
    ]
    for fn in calls:
        with pytest.raises(KeyError):
            fn()
    service.ensure_hydrated(A)  # no-op
    assert objs == {}


def test_self_host_ignores_viewer(tmp_path):
    service.configure(Settings(data_dir=tmp_path, upload_max_mb=1))
    uid = save(viewer="whoever")["upload_id"]
    sid = ingest(uid, viewer="someone-else")["source_id"]
    assert service.list_uploads(viewer=B)[0]["upload_id"] == uid
    assert "owner" not in (tmp_path / "uploads" / uid / "meta.json").read_text()
    assert service.search_series("gdp", source=sid).hits
    service.delete_upload(sid, viewer=B)
