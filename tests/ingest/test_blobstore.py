"""Offline S3 client tests: SigV4 vectors from the AWS docs, a dict-backed fake server."""

import re
from datetime import UTC, datetime
from xml.sax.saxutils import escape

import httpx
import pytest

from statmesh.ingest.blobstore import EMPTY_SHA, S3Store, sign, signing_key

OWNER, UP = "a" * 32, "b" * 12
RAW, META = f"u/{OWNER}/{UP}/raw.csv", f"u/{OWNER}/{UP}/meta.json"


def test_signing_key_aws_getsignaturekey_vector():
    k = signing_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20120215", "us-east-1", "iam")
    assert k.hex() == "f4780e2d9f65fa895f9c67b32ce1baf0b0d8a43505a000a1a9e090d414db404d"


def test_sigv4_aws_docs_get_object_range_vector():
    """AWS S3 SigV4 docs, 'GET Object' example (examplebucket/test.txt, Range 0-9)."""
    h = sign(
        "GET", "https://examplebucket.s3.amazonaws.com/test.txt", EMPTY_SHA,
        datetime(2013, 5, 24, tzinfo=UTC), "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1", {"Range": "bytes=0-9"},
    )  # fmt: skip
    assert h["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_sigv4_aws_docs_list_objects_vector():
    """AWS S3 SigV4 docs, 'GET Bucket (List Objects)' example (max-keys=2&prefix=J)."""
    h = sign(
        "GET", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", EMPTY_SHA,
        datetime(2013, 5, 24, tzinfo=UTC), "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1",
    )  # fmt: skip
    assert h["authorization"].endswith(
        "Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"
    )


def test_sign_encodes_path_and_query_once():
    """The client sends percent-encoded URLs; signing must not encode them a second time."""
    t = datetime(2026, 1, 2, tzinfo=UTC)
    args = ("id", "s", "auto")
    q = sign("GET", "https://h/b?list-type=2&prefix=u%2Fab%2F", EMPTY_SHA, t, *args)
    assert q == sign("GET", "https://h/b?list-type=2&prefix=u/ab/", EMPTY_SHA, t, *args)
    p = sign("GET", "https://h/b/a%20b", EMPTY_SHA, t, *args)
    assert p == sign("GET", "https://h/b/a b", EMPTY_SHA, t, *args)


def test_sign_is_deterministic_and_secret_dependent():
    a = [sign("PUT", "https://h/b/k", EMPTY_SHA, datetime(2026, 1, 2, tzinfo=UTC), "id", s, "auto")
         for s in ("s1", "s1", "s2")]  # fmt: skip
    assert a[0] == a[1] and a[0]["authorization"] != a[2]["authorization"]


def fake(pagesize=2):
    objs: dict[str, bytes] = {}
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        assert re.search(r"Signature=[0-9a-f]{64}$", req.headers["authorization"])
        path = req.url.path.removeprefix("/bkt").lstrip("/")
        if req.method == "PUT":
            assert req.headers["x-amz-content-sha256"] != EMPTY_SHA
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
        page = keys[start : start + pagesize]
        more = start + pagesize < len(keys)
        body = "".join(
            f"<Contents><Key>{escape(k)}</Key><Size>{len(objs[k])}</Size></Contents>" for k in page
        )
        nxt = f"<NextContinuationToken>{start + pagesize}</NextContinuationToken>" if more else ""
        xml = (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{body}{nxt}</ListBucketResult>"
        )
        return httpx.Response(200, content=xml)

    s = S3Store(
        "https://s3.test", "bkt", "auto", "id", "secret", transport=httpx.MockTransport(handler)
    )
    return s, objs, seen


def test_roundtrip_put_get_delete(tmp_path):
    s, objs, _ = fake()
    src = tmp_path / "in.csv"
    src.write_bytes(b"a,b\n1,2\n" * 1000)
    s.put(RAW, src)
    s.put_bytes(META, b'{"x":1}')
    assert objs[RAW] == src.read_bytes()
    out = s.get(RAW, tmp_path / "sub" / "out.csv")
    assert out.read_bytes() == src.read_bytes() and not list(out.parent.glob("*.part"))
    s.delete(RAW)
    s.delete(RAW)  # idempotent
    assert RAW not in objs
    with pytest.raises(OSError, match="404"):
        s.get(RAW, tmp_path / "gone")


def test_list_paginates():
    s, _, seen = fake(pagesize=2)
    keys = [f"u/{OWNER}/{i:012x}/meta.json" for i in range(5)]
    for k in keys:
        s.put_bytes(k, b"12")
    s.put_bytes(f"u/{'c' * 32}/{UP}/meta.json", b"x")
    assert s.list(f"u/{OWNER}/") == [(k, 2) for k in keys]
    assert sum(1 for r in seen if r.method == "GET") == 3
    assert all(r.headers["host"] == "s3.test" for r in seen)  # the signed host is the one sent


@pytest.mark.parametrize(
    "key",
    [
        "",
        "raw.csv",
        f"u/{OWNER}/{UP}/../x",
        f"u/{OWNER}/{UP}/raw",
        "u/ABC/x/meta.json",
        f"u/{OWNER}/{UP}/sub/raw.csv",
        f"{META}\n",  # `$` alone would accept this
        f"u/{OWNER}/{UP}/raw.\u00e9",  # non-ASCII extension
    ],
)
def test_bad_key_rejected(key, tmp_path):
    s, _, seen = fake()
    for call in (lambda: s.put_bytes(key, b"x"), lambda: s.get(key, tmp_path / "o"),
                 lambda: s.delete(key)):  # fmt: skip
        with pytest.raises(ValueError):
            call()
    assert not seen
    for prefix in ("../", f"u/{OWNER}/\n"):
        with pytest.raises(ValueError):
            s.list(prefix)


def test_from_env(monkeypatch):
    for n in ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
        monkeypatch.delenv(f"STATMESH_S3_{n}", raising=False)
    assert S3Store.from_env() is None
    for n, v in zip(("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"),
                    ("https://s3.test/", "bkt", "auto", "id", "sec")):  # fmt: skip
        monkeypatch.setenv(f"STATMESH_S3_{n}", v)
    s = S3Store.from_env()
    assert s and s.endpoint == "https://s3.test" and s.bucket == "bkt"
