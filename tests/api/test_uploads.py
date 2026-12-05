"""Upload REST routes (synthetic data, offline; URL import via httpx.MockTransport)."""

import io
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from statmesh import service
from statmesh.api.app import create_app
from statmesh.settings import Settings

CSV = b"Country,Period,Series,Val\nIndia,2020,gdp,1000\nViet Nam,2021,gdp,2\n"
MAPPING = {"geo": "Country", "geo_scheme": "name", "period": "Period", "indicator": "Series",
           "value": "Val", "unit": "usd"}  # fmt: skip
H = {"X-Statmesh-Upload": "1"}


def make(tmp_path, **kw):
    kw.setdefault("allowed_hosts", ("testserver",))
    service.configure(Settings(data_dir=tmp_path, upload_max_mb=1, **kw))
    return TestClient(create_app())


@pytest.fixture
def c(tmp_path):
    with make(tmp_path) as c:
        yield c


def up(c, body=CSV):
    r = c.post("/uploads", params={"filename": "d.csv"}, content=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["upload_id"]


def test_full_flow(c, tmp_path):
    uid = up(c)
    p = c.get(f"/uploads/{uid}/preview").json()
    assert p["header"] == ["Country", "Period", "Series", "Val"] and len(p["rows"]) == 2
    assert p["mapping"]["geo"]["column"] == "Country" and p["wide_years_message"] is None
    body = {"mapping": MAPPING, "name": "My GDP"}
    rep = c.post(f"/uploads/{uid}/mapping", json=body, headers=H).json()
    assert rep["series"] == 2 and rep["years"] == [2020, 2021]
    ing = c.post(f"/uploads/{uid}/ingest", json=body, headers=H).json()
    sid = ing["source_id"]
    assert sid.startswith("up_my_gdp_") and ing["rows"] == 2 and ing["series"] == 1
    hits = c.get("/search", params={"q": "gdp", "source": sid}).json()["hits"]
    assert hits
    sql = f"SELECT count(*) FROM observations WHERE source_id='{sid}'"
    assert c.post("/query", json={"sql": sql}).json()["rows"] == [[2]]
    obs = c.get(f"/series/{hits[0]['series_id']}/observations").json()
    assert obs["status"] == "ok" and obs["rows"]
    lst = c.get("/uploads").json()
    assert lst[0]["upload_id"] == uid and lst[0]["source_id"] == sid
    assert c.delete(f"/uploads/{sid}", headers=H).status_code == 200
    assert c.get("/uploads").json() == []
    assert c.post("/query", json={"sql": sql}).json()["rows"] == [[0]]
    assert not (tmp_path / "uploads" / uid).exists()


def test_wide_years_message(c):
    uid = up(c, b"Country,2019,2020,2021\nIndia,1,2,3\n")
    assert "years as columns" in c.get(f"/uploads/{uid}/preview").json()["wide_years_message"]


@pytest.mark.parametrize("with_length", [True, False])
def test_too_large_413_leaves_nothing(c, tmp_path, with_length):
    big = b"a,b\n" + b"x" * (1 << 20)

    def gen():
        yield big[:1000]
        yield big[1000:]

    r = c.post("/uploads", params={"filename": "d.csv"}, headers=H,
               content=big if with_length else gen())  # fmt: skip
    assert r.status_code == 413
    assert not list((tmp_path / "uploads").glob("*"))


def test_hosted_404_everywhere(tmp_path):
    with make(tmp_path, mode="hosted") as c:
        for m, path in [("post", "/uploads"), ("post", "/uploads/url"), ("get", "/uploads"),
                        ("get", "/uploads/abcdef012345/preview"),
                        ("post", "/uploads/abcdef012345/mapping"),
                        ("post", "/uploads/abcdef012345/ingest"),
                        ("delete", "/uploads/abcdef012345")]:  # fmt: skip
            assert getattr(c, m)(path, headers=H).status_code == 404, path
    # the service refuses on its own too
    for fn in (service.list_uploads, lambda: service.delete_upload("up_x_1234")):
        with pytest.raises(KeyError):
            fn()


def test_missing_header_403(c):
    assert c.post("/uploads", params={"filename": "d.csv"}, content=CSV).status_code == 403
    assert c.post("/uploads/url", json={"url": "https://x.test/a.csv"}).status_code == 403
    uid = up(c)
    assert c.post(f"/uploads/{uid}/ingest", json={"mapping": MAPPING}).status_code == 403
    assert c.post(f"/uploads/{uid}/mapping", json={"mapping": MAPPING}).status_code == 403
    assert c.delete(f"/uploads/{uid}").status_code == 403
    assert c.get("/uploads").status_code == 200


def test_url_import(c, monkeypatch):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, content=CSV)

    monkeypatch.setattr(service, "_upload_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(
        service.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )
    r = c.post("/uploads/url", json={"url": "https://data.test/a/d.csv"}, headers=H)
    assert r.status_code == 200 and r.json()["size"] == len(CSV)
    assert c.get(f"/uploads/{r.json()['upload_id']}/preview").status_code == 200
    r = c.post("/uploads/url", json={"url": "http://data.test/d.csv"}, headers=H)
    assert r.status_code == 400
    monkeypatch.setattr(
        service.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("10.0.0.5", 0))]
    )
    r = c.post("/uploads/url", json={"url": "https://data.test/d.csv"}, headers=H)
    assert r.status_code == 400 and "non-public" in r.json()["detail"]


def test_delete_never_ingested(c, tmp_path):
    uid = up(c)
    assert c.get("/uploads").json()[0]["source_id"] is None
    assert c.delete(f"/uploads/{uid}", headers=H).status_code == 200
    assert not (tmp_path / "uploads" / uid).exists() and c.get("/uploads").json() == []
    assert c.delete(f"/uploads/{uid}", headers=H).status_code == 404
    assert c.delete("/uploads/not-valid", headers=H).status_code == 404


def test_bad_files_400_without_server_paths(c, tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("notes.txt", "hi")
    for body, fn in [
        (buf.getvalue(), "a.zip"),
        (b"PK\x03\x04junk", "b.xlsx"),
        (b"\x1f\x8bxx", "c.gz"),
    ]:
        r = c.post("/uploads", params={"filename": fn}, content=body, headers=H)
        uid = r.json()["upload_id"]
        for r in (c.get(f"/uploads/{uid}/preview"),
                  c.post(f"/uploads/{uid}/mapping", json={"mapping": MAPPING}, headers=H)):  # fmt: skip
            assert r.status_code == 400, (fn, r.text)
            assert str(tmp_path.resolve()) not in r.text and "file://" not in r.text


@pytest.mark.parametrize("ip", ["64:ff9b::a00:5", "::7f00:1", "::ffff:127.0.0.1", "0.0.0.0", "::"])
def test_url_import_refuses_embedded_private_v4(c, monkeypatch, ip):
    monkeypatch.setattr(service.socket, "getaddrinfo", lambda h, p: [(10, 1, 6, "", (ip, 0, 0, 0))])
    r = c.post("/uploads/url", json={"url": "https://data.test/d.csv"}, headers=H)
    assert r.status_code == 400 and "non-public" in r.json()["detail"]
