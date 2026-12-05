"""Private object store for hosted uploads: a hand-rolled SigV4 S3 client over httpx (R2/B2/S3).

Path-style URLs, no SDK. Keys are restricted to the upload layout so a bug elsewhere cannot
read or write outside `u/<owner>/<upload_id>/`."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx

# fullmatch only: `$` would accept a trailing newline, and `\w` alone matches non-ASCII.
KEY_RE = re.compile(r"u/[0-9a-f]{32}/[0-9a-f]{12}/(raw\.[A-Za-z0-9]{1,10}|meta\.json)")
_PREFIX_RE = re.compile(r"u/([0-9a-f]{32}(/([0-9a-f]{12}(/)?)?)?)?")
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
_ENV = ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    k = _hmac(("AWS4" + secret).encode(), date)
    for part in (region, service, "aws4_request"):
        k = _hmac(k, part)
    return k


def sign(
    method: str, url: str, payload_sha: str, now: datetime, key_id: str, secret: str, region: str,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:  # fmt: skip
    """Headers (incl. Authorization) for one S3 request. `extra` headers are signed too.
    The URL may be percent-encoded already: path and query are decoded, then encoded once
    (S3 canonical form), so `u%2Fx` and `u/x` sign the same and nothing is double-encoded."""
    u = urlsplit(url)
    amz = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz[:8]
    hdrs = {"host": u.netloc, "x-amz-content-sha256": payload_sha, "x-amz-date": amz}
    hdrs.update({k.lower(): v.strip() for k, v in (extra or {}).items()})
    names = sorted(hdrs)
    pairs = sorted(
        (quote(unquote(k), safe="-_.~"), quote(unquote(v), safe="-_.~"))
        for k, v in (p.split("=", 1) if "=" in p else (p, "") for p in u.query.split("&") if p)
    )
    creq = "\n".join(
        [
            method,
            quote(unquote(u.path) or "/", safe="/-_.~"),
            "&".join(f"{k}={v}" for k, v in pairs),
            "".join(f"{n}:{hdrs[n]}\n" for n in names),
            ";".join(names),
            payload_sha,
        ]
    )
    scope = f"{date}/{region}/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(creq.encode()).hexdigest()])
    sig = hmac.new(
        signing_key(secret, date, region, "s3"), sts.encode(), hashlib.sha256
    ).hexdigest()
    hdrs["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={sig}"
    )
    return hdrs


def _check(key: str) -> str:
    if not KEY_RE.fullmatch(key):
        raise ValueError(f"bad object key: {key!r}")
    return key


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class S3Store:
    def __init__(
        self, endpoint: str, bucket: str, region: str, key_id: str, secret: str, *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:  # fmt: skip
        self.endpoint, self.bucket, self.region = endpoint.rstrip("/"), bucket, region
        self._id, self._secret = key_id, secret
        self._http = httpx.Client(transport=transport, timeout=60, follow_redirects=False)

    @classmethod
    def from_env(cls) -> S3Store | None:
        """None when the store is not configured (any STATMESH_S3_* of the five unset)."""
        v = [os.environ.get(f"STATMESH_S3_{n}", "") for n in _ENV]
        return cls(*v) if all(v) else None

    def _url(self, key: str = "", query: str = "") -> str:
        u = f"{self.endpoint}/{quote(self.bucket, safe='')}"
        u += f"/{quote(key, safe='/-_.~')}" if key else ""
        return u + (f"?{query}" if query else "")

    def _headers(self, method: str, url: str, sha: str, extra: dict[str, str] | None = None):
        # the signed host header is sent as-is, so it cannot differ from httpx's own (e.g. :443)
        return sign(method, url, sha, datetime.now(UTC), self._id, self._secret, self.region, extra)

    def _check_ok(self, r: httpx.Response, what: str) -> None:
        if r.status_code >= 300:
            r.read()
            raise OSError(f"s3 {what}: HTTP {r.status_code} {r.text[:200]}")

    def put_bytes(self, key: str, data: bytes) -> None:
        url = self._url(_check(key))
        h = self._headers("PUT", url, hashlib.sha256(data).hexdigest())
        self._check_ok(self._http.put(url, content=data, headers=h), "put")

    def put(self, key: str, path: Path | str) -> None:
        p = Path(path)
        url = self._url(_check(key))
        h = self._headers("PUT", url, _file_sha(p))
        h["content-length"] = str(p.stat().st_size)
        with p.open("rb") as f:
            self._check_ok(self._http.put(url, content=f, headers=h), "put")

    def get(self, key: str, dest: Path | str) -> Path:
        dest = Path(dest)
        url = self._url(_check(key))
        with self._http.stream("GET", url, headers=self._headers("GET", url, EMPTY_SHA)) as r:
            self._check_ok(r, "get")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    f.write(chunk)
        tmp.replace(dest)
        return dest

    def delete(self, key: str) -> None:
        url = self._url(_check(key))
        r = self._http.delete(url, headers=self._headers("DELETE", url, EMPTY_SHA))
        if r.status_code != 404:  # S3 returns 204 for a missing key; 404 is also fine
            self._check_ok(r, "delete")

    def list(self, prefix: str) -> list[tuple[str, int]]:
        if not _PREFIX_RE.fullmatch(prefix):
            raise ValueError(f"bad prefix: {prefix!r}")
        return list(self._list(prefix))

    def _list(self, prefix: str) -> Iterator[tuple[str, int]]:
        token = ""
        while True:
            q = {"list-type": "2", "prefix": prefix}
            if token:
                q["continuation-token"] = token
            query = "&".join(f"{k}={quote(v, safe='-_.~')}" for k, v in sorted(q.items()))
            url = self._url(query=query)
            r = self._http.get(url, headers=self._headers("GET", url, EMPTY_SHA))
            self._check_ok(r, "list")
            root = ET.fromstring(r.content)
            ns = root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""
            for c in root.findall(f"{ns}Contents"):
                yield c.findtext(f"{ns}Key") or "", int(c.findtext(f"{ns}Size") or 0)
            if root.findtext(f"{ns}IsTruncated") != "true":
                return
            token = root.findtext(f"{ns}NextContinuationToken") or ""
            if not token:
                return
