"""Upload folders (synthetic fixtures, offline): write -> ingest -> query -> delete."""

import pytest

from statmesh import service
from statmesh.core.catalog import Catalog
from statmesh.core.connector import _roots, list_connectors
from statmesh.core.storage import Storage
from statmesh.ingest import runner, uploads
from statmesh.settings import Settings

LONG = b"Country,Period,Series,Val\nIndia,2020,gdp,1000\nViet Nam,2021,gdp,2\n"
MAPPING = {"geo": "Country", "geo_scheme": "name", "period": "Period", "indicator": "Series",
           "value": "Val", "unit": "usd"}  # fmt: skip


@pytest.fixture
def st(tmp_path):
    s = Settings(data_dir=tmp_path)
    service.configure(s)
    return s


def put(st, body=LONG, filename="my data.csv"):
    uid, raw = uploads.start_upload(st.data_dir, filename)
    raw.write_bytes(body)
    return uid


def upload(st, body=LONG):
    uid = put(st, body)
    return uid, uploads.write_connector(st, uid, MAPPING, {}, "My GDP")


def rows(st, sql):
    cat = Catalog(st.data_dir / "catalog.sqlite")
    try:
        return cat._all(sql)
    finally:
        cat.close()


def test_long_layout_is_queryable(st):
    _, sid = upload(st)
    assert sid.startswith("up_my_gdp_")
    assert uploads.ingest_upload(st, sid)["rows"] == 2
    key = f"{sid}:data:gdp"
    assert any(h.series_id.startswith(key) for h in service.search_series("gdp").hits)
    assert service.run_sql(f"SELECT count(*) FROM observations WHERE source_id='{sid}'").rows == [
        [2]
    ]
    assert service.describe_series(key).series_id == key
    assert service.get_observations(f"{key}:IND").rows
    assert service.run_sql(f"SELECT count(*) FROM series WHERE source_id='{sid}'").rows == [[1]]


def test_delete_leaves_nothing(st):
    uid, sid = upload(st)
    uploads.ingest_upload(st, sid)
    uploads.delete_upload(st, sid)
    assert sid not in str(Storage(st.data_dir).read_manifest())
    for sub in (f"obs/{sid}", f"raw/{sid}", f"user_connectors/{sid}", f"uploads/{uid}"):
        assert not (st.data_dir / sub).exists()
    for t, col in (("sources", "id"), ("datasets", "source_id"), ("series", "source_id"),
                   ("series_fts", "source_id"), ("lineage", "source_id")):  # fmt: skip
        assert rows(st, f"SELECT 1 FROM {t} WHERE {col}='{sid}'") == []
    assert sid not in list_connectors(st)


def test_reingest_replaces(st):
    _, sid = upload(st)
    uploads.ingest_upload(st, sid)
    uid = uploads.list_uploads(st)[0]["upload_id"]
    uploads.upload_dir(st.data_dir, uid)
    (st.data_dir / "uploads" / uid / "raw.csv").write_bytes(LONG.replace(b"gdp", b"cpi"))
    assert uploads.write_connector(st, uid, MAPPING, {}, "My GDP") == sid
    assert uploads.ingest_upload(st, sid)["rows"] == 2
    got = {
        r["indicator_id"]
        for r in rows(st, f"SELECT indicator_id FROM series WHERE source_id='{sid}'")
    }
    assert got == {"cpi"}
    assert service.run_sql(f"SELECT count(*) FROM observations WHERE source_id='{sid}'").rows == [
        [2]
    ]


def test_hosted_has_no_user_connectors(tmp_path):
    assert tmp_path / "user_connectors" in _roots(Settings(data_dir=tmp_path))
    assert tmp_path / "user_connectors" not in _roots(Settings(data_dir=tmp_path, mode="hosted"))


def test_filename_is_never_a_path(st):
    uid, raw = uploads.start_upload(st.data_dir, "../../x.csv")
    assert raw == st.data_dir / "uploads" / uid / "raw.csv"
    with pytest.raises(ValueError):
        uploads.start_upload(st.data_dir, "evil.exe")
    with pytest.raises(KeyError):
        uploads.upload_dir(st.data_dir, "../etc")
    with pytest.raises(KeyError):
        uploads.delete_upload(st, "../x")


def test_dry_run_writes_nothing(st):
    uid = put(st)
    before = sorted(p for p in st.data_dir.rglob("*"))
    rep = uploads.dry_run(st, uid, MAPPING, {})
    assert rep["rows_out"] == 2 and rep["indicators"] == ["gdp"] and rep["years"] == [2020, 2021]
    assert rep["geos"] == ["IND", "VNM"]
    assert sorted(p for p in st.data_dir.rglob("*")) == before
    header, sample = uploads.read_sample(st.data_dir, uid, n=1)
    assert header[0] == "Country" and len(sample) == 1


def test_engine_built_first_sees_ingest_and_delete(st):
    assert service.run_sql("SELECT count(*) FROM series").rows == [[0]]  # engine exists already
    _, sid = upload(st)
    uploads.ingest_upload(st, sid)
    assert any(h.series_id.startswith(sid) for h in service.search_series("gdp").hits)
    uploads.delete_upload(st, sid)
    assert not any(h.series_id.startswith(sid) for h in service.search_series("gdp").hits)
    assert service.run_sql(f"SELECT count(*) FROM observations WHERE source_id='{sid}'").rows == [
        [0]
    ]


def test_delete_waits_for_ingest(st):
    uid, sid = upload(st)
    uploads.ingest_upload(st, sid)
    with uploads._busy(st, sid):  # an ingest (or rewrite) of this upload is running
        with pytest.raises(runner.DatasetBusy):
            uploads.delete_upload(st, sid)
        with pytest.raises(runner.DatasetBusy):
            uploads.ingest_upload(st, sid)
    assert (st.data_dir / "user_connectors" / sid).is_dir()
    uploads.delete_upload(st, sid)
    with pytest.raises(KeyError):  # a rewrite after the delete must not resurrect the folder
        uploads.write_connector(st, uid, MAPPING, {}, "My GDP")
    assert not (st.data_dir / "user_connectors" / sid).exists()


def test_shadowed_id_is_not_an_upload(st, tmp_path):
    _, sid = upload(st)
    op = tmp_path / "operator" / sid
    op.mkdir(parents=True)
    (op / "manifest.yaml").write_text(
        (st.data_dir / "user_connectors" / sid / "manifest.yaml").read_text()
    )
    shadowed = Settings(data_dir=st.data_dir, connectors_dir=tmp_path / "operator")
    with pytest.raises(KeyError):
        uploads.delete_upload(shadowed, sid)
    with pytest.raises(KeyError):
        uploads.ingest_upload(shadowed, sid)


def test_single_series_title_is_the_upload_name(st):
    uid = put(st, b"Country,Period,Val\nIndia,2020,1\n")
    m = {"geo": "Country", "geo_scheme": "name", "period": "Period", "value": "Val"}
    sid = uploads.write_connector(st, uid, m, {}, "Rice yield")
    uploads.ingest_upload(st, sid)
    assert [r["title"] for r in rows(st, f"SELECT title FROM series WHERE source_id='{sid}'")] == [
        "Rice yield"
    ]
