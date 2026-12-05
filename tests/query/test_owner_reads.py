"""Owner-aware reads (hosted uploads, H4). Synthetic data: owners A and B each hold an upload-like
source (`options.owner`, redistribute=no); `open` is public. Self-host stays unchanged."""

import pytest

from statmesh import service
from statmesh.core.catalog import Catalog
from statmesh.core.models import DatasetMeta, Manifest, SeriesMeta
from statmesh.core.storage import Storage
from statmesh.query import QueryEngine
from statmesh.settings import Settings

from .test_query import NO, YES, obs_table

A, B = "a" * 32, "b" * 32
SERIES = {"A": "up_a:D:UNEMP", "B": "up_b:D:UNEMP"}


@pytest.fixture
def data_dir(tmp_path):
    cat = Catalog(tmp_path / "catalog.sqlite")
    st = Storage(tmp_path)
    for sid, lic, opts in (
        ("open", YES, {}), ("up_a", NO, {"owner": A}), ("up_b", NO, {"owner": B}),
    ):  # fmt: skip
        cat.upsert_source(Manifest(id=sid, name=sid, kind="custom", licence=lic, options=opts))
        cat.upsert_discovery(
            sid,
            [DatasetMeta(sid, "D", f"{sid} data", lic, source_url="https://x.example",
                         series=(SeriesMeta("UNEMP", f"{sid} unemployment", freq="A"),))],
            core=[],
        )  # fmt: skip
        cat.set_dataset_status(sid, "D", "ingested")
        with st.update_manifest() as m:
            m["obs"][f"{sid}/D"] = st.write_parts(
                obs_table(sid, "D", "UNEMP", ["IND"]), f"obs/{sid}/D", "r1"
            )
    cat.close()
    return tmp_path


def cfg(data_dir, mode="hosted"):
    service.configure(Settings(data_dir=data_dir, mode=mode, ondemand=False))


def keys(res):
    return {h.source_id for h in res.hits}


def test_search_describe_series_freq(data_dir):
    cfg(data_dir)
    assert keys(service.search_series("unemployment")) == {"open"}
    assert keys(service.search_series("unemployment", viewer=B)) == {"open", "up_b"}
    assert keys(service.search_series("unemployment", viewer=A)) == {"open", "up_a"}
    h = next(h for h in service.search_series("up_a", viewer=A).hits)
    assert (h.start, h.end) != (None, None)  # coverage came from the owner engine
    for v in (None, B):
        with pytest.raises(KeyError):
            service.describe_series(SERIES["A"], viewer=v)
        with pytest.raises(KeyError):
            service.series_freq(SERIES["A"], viewer=v)
    d = service.describe_series(SERIES["A"], viewer=A)
    assert d.series_id == SERIES["A"] and d.citation.source_id == "up_a"
    assert service.series_freq(SERIES["A"], viewer=A) == "A"


@pytest.mark.parametrize("viewer", [None, B])
def test_others_get_not_found(data_dir, viewer):
    cfg(data_dir)
    k = SERIES["A"]
    for r in (
        service.get_observations(k, viewer=viewer),
        service.get_observations_recent(k, viewer=viewer),
        service.stream_observations(k, viewer=viewer),
    ):
        assert r.status == "not_found" and not r.rows and not r.citations


def test_owner_reads_own_data(data_dir):
    cfg(data_dir)
    k = SERIES["A"]
    r = service.get_observations(k, viewer=A)
    assert r.status == "ok" and len(r.rows) == 3 and r.citations[0].source_id == "up_a"
    assert service.get_observations_recent(k, viewer=A).status == "ok"
    s = service.stream_observations(k, viewer=A)
    assert sum(len(b) for b in s.batches) == 3 and s.citation.source_id == "up_a"
    # public series still readable by an owner
    assert service.get_observations("open:D:UNEMP", viewer=A).status == "ok"


def test_sql_and_citations(data_dir):
    cfg(data_dir)
    q = "SELECT DISTINCT source_id FROM observations"
    assert service.run_sql(q).rows == [["open"]]
    assert service.run_sql(q, viewer=A).rows == [["up_a"]]  # owner engine: own sources only
    assert service.run_sql(q, viewer=B).rows == [["up_b"]]
    r = service.run_sql("SELECT series_id FROM observations", viewer=A)
    assert {c.source_id for c in r.citations} == {"up_a"}
    # anonymous / other viewer: citations never name the owner's source
    pub = QueryEngine(Settings(data_dir=data_dir, mode="hosted"))
    cols, rows = ["series_id"], [[SERIES["A"]]]
    assert pub.citations("", cols, rows)[0] == []
    assert (
        QueryEngine(Settings(data_dir=data_dir, mode="hosted"), owner=B).citations("", cols, rows)[
            0
        ]
        == []
    )
    assert pub.execute("SELECT count(*) FROM sources")[1] == [[1]]


def test_owner_engine_lru(data_dir):
    cfg(data_dir)
    for i in range(6):
        service._owner_engine(f"{i:032d}")
    assert len(service._owner_engines) == service.OWNER_ENGINES


def test_self_host_unchanged(data_dir):
    cfg(data_dir, "self_host")
    # no owner in practice: everything stays visible to everyone, viewer is irrelevant
    cat = Catalog(data_dir / "catalog.sqlite")
    cat.upsert_source(Manifest(id="plain", name="plain", kind="custom", licence=NO))
    cat.close()
    assert service.get_observations("open:D:UNEMP").status == "ok"
    assert service.get_observations("open:D:UNEMP", viewer=A).status == "ok"
    assert service.run_sql("SELECT count(*) FROM sources", viewer=A).rows[0][0] >= 3
    eng = service._engine()
    assert (
        eng.execute("SELECT count(DISTINCT source_id) FROM observations")[1][0][0] == 3
    )  # public engine in self-host: not filtered


def test_others_uploads_never_fill_the_search_pool(data_dir):
    from statmesh.search.search import search

    cat = Catalog(data_dir / "catalog.sqlite")
    fts = lambda **kw: {r["source_id"] for r in cat.fts("unemployment", limit=10, **kw)}
    assert fts() == {"open", "up_a", "up_b"}  # self-host: no filter
    assert fts(uploads=[]) == {"open"}
    assert fts(uploads=["up_a"]) == {"open", "up_a"}
    recent = lambda u: {r["source_id"] for r in search(cat, "", listing=True, uploads=u)}
    assert recent([]) == {"open"} and recent(["up_b"]) == {"open", "up_b"}
    cat.close()


def test_graph_sources_readyz_skip_uploads_even_if_licence_yes(data_dir):
    from statmesh.api.ops import readiness

    cat = Catalog(data_dir / "catalog.sqlite")  # defence in depth: a yes licence on an upload
    cat.upsert_source(
        Manifest(id="up_a", name="up_a", kind="custom", licence=YES, options={"owner": A})
    )
    cat.close()
    cfg(data_dir)
    g = service.graph()
    assert not any("up_a" in n.id for n in g.nodes)
    with pytest.raises(KeyError):
        service.graph("source:up_a")
    assert {s.id for s in service.list_sources()} == {"open"}
    assert readiness(Settings(data_dir=data_dir, mode="hosted"))[1]["sources"] == 1
    assert readiness(Settings(data_dir=data_dir, mode="self_host"))[1]["sources"] == 3
