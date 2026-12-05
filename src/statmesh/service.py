"""Service layer: REST, MCP and CLI call only these functions."""

from __future__ import annotations

import difflib
import gzip
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import threading
import zipfile
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from statmesh.core.api_models import (
    Citation,
    GraphResult,
    ObservationsResult,
    RecentObservations,
    RelatedHit,
    RelatedResult,
    SchemaResult,
    SearchResult,
    SeriesDetail,
    SeriesHit,
    SourceStatus,
    SqlResult,
)
from statmesh.core.connector import load_connector
from statmesh.core.generic.file import robots_ok
from statmesh.core.geo import find_geos_in_text
from statmesh.core.http import HttpClient, get_http
from statmesh.core.licence import can_serve
from statmesh.core.models import FetchRequest, Licence, Manifest
from statmesh.core.storage import Storage
from statmesh.ingest import uploads
from statmesh.ingest.blobstore import S3Store
from statmesh.ingest.ondemand import fetch_on_demand
from statmesh.orrery import rate_check
from statmesh.query import QueryEngine
from statmesh.search.search import SEARCH_POOL, dataset_info, search, series_topics
from statmesh.search.topics import TAXONOMY, check_topics
from statmesh.settings import Settings


class OffsetBeyondPool(ValueError):
    """offset + limit goes past the first SEARCH_POOL search results (REST answers 422)."""


MAX_LIMIT = 10_000  # observations rows per call
MAX_SEARCH = 100
_SUBNAT = re.compile(
    r"(?:US|IN)-[A-Z0-9]{2,3}"
)  # ISO 3166-2 states: census, bea, eia, datacommons, mospi
_lock = threading.Lock()
_engine_: QueryEngine | None = None
_owner_engines: OrderedDict[str, QueryEngine] = OrderedDict()  # viewer id -> engine, LRU of 4
OWNER_ENGINES = 4
_http_for = get_http  # (source_id, settings, catalog) -> HttpClient; tests and the bench swap it


def configure(settings: Settings | None = None, http_for=get_http) -> QueryEngine:
    """Set (or reset to env) the settings behind the service. Tests and `serve` call this.
    `http_for` builds the HTTP client of on-demand fetches (default: the shared live clients)."""
    global _engine_, _http_for
    with _lock:
        _http_for = http_for
        if _engine_:
            _engine_.close()
        _hydrated.clear()
        _owner_engines.clear()  # ponytail: evicted engines are not closed (a reader may hold one)
        _engine_ = QueryEngine(settings or Settings.from_env())
        return _engine_


def _engine() -> QueryEngine:
    with _lock:
        eng = _engine_
    return eng or configure()


def _owner_engine(viewer: str) -> QueryEngine:
    """Private engine over `viewer`'s uploads (`viewer` is the verified owner id)."""
    base = _engine()
    with _lock:
        eng = _owner_engines.pop(viewer, None) or QueryEngine(base.settings, owner=viewer)
        _owner_engines[viewer] = eng
        while len(_owner_engines) > OWNER_ENGINES:
            _owner_engines.popitem(last=False)
        return eng


def _engine_for(series_id: str, viewer: str | None = None) -> QueryEngine:
    """The owner's engine when `series_id` belongs to `viewer`, else the public engine."""
    eng = _engine()
    src = series_id.split(":", 1)[0]
    if viewer is not None and eng.catalog.licence_index().owner(src) == viewer:
        return _owner_engine(viewer)
    return eng


def _ok(eng: QueryEngine, key: str, viewer: str | None = None) -> bool:
    """May `viewer` (None = anonymous) read series/dataset key `src:ds[:ind]` through `eng`?"""
    ix = eng.catalog.licence_index()
    return can_serve(
        ix.licence(key), eng.settings.mode, owner=ix.owner(key.split(":", 1)[0]), viewer=viewer
    )


def _uploads(eng: QueryEngine, viewer: str | None = None) -> list[str] | None:
    """Upload sources a search may scan: hosted -> only `viewer`'s; self-host -> None (all)."""
    if eng.settings.mode != "hosted":
        return None
    return sorted(
        s for s, o in eng.catalog.licence_index()._owners.items() if viewer and o == viewer
    )


def _j(v: Any) -> Any:
    """Raw DuckDB values -> JSON-safe."""
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dict):
        return {str(k): _j(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_j(x) for x in v]
    return v


_FKEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_FVAL = re.compile(r"[A-Za-z0-9 _.,:+-]{0,256}")  # no / \ ? # % : filters go into URL paths


def parse_filters(items: list[str]) -> dict[str, str] | None:
    """`key=value` strings -> filters dict (REST/CLI form)."""
    out = {}
    for it in items:
        k, sep, v = it.partition("=")
        if not sep:
            raise ValueError(f"filter {it!r} must be key=value")
        out[k] = v
    return out or None


def _check_filters(f: dict[str, str] | None) -> dict[str, str]:
    f = dict(f or {})
    if len(f) > 16:
        raise ValueError("at most 16 filters")
    for k, v in f.items():
        if not (
            isinstance(k, str)
            and isinstance(v, str)
            and _FKEY.fullmatch(k)
            and _FVAL.fullmatch(v)
            and ".." not in v
            and "." not in re.split(r"[,+ ]+", v)  # a lone "." is an HTTP dot segment
        ):
            raise ValueError(f"bad filter {k!r}")
    return f


def _truncated_datasets(cat, cites) -> list[str]:
    """Cited datasets whose rows were cut by a row cap (ingest or on-demand fetch)."""
    bad = set()
    for c in cites:
        err = (cat.get_dataset(c.source_id, c.dataset_id) or {}).get("last_error") or ""
        if err.startswith("truncated:"):
            bad.add(f"{c.source_id}/{c.dataset_id}")
    return sorted(bad)


def _cut_ids(eng, series_id: str, geo: str | None = None) -> bool:
    """Was this series cut by a row cap? The ids recorded at ingest / on-demand fetch time in
    manifest["cut"]; a 3-part key matches any of its geos."""
    src, ds = series_id.split(":")[:2]
    ids = Storage(eng.settings.data_dir).read_manifest().get("cut", {}).get(f"{src}/{ds}")
    if ids is None:  # no record (truncated before cuts were recorded): the dataset flag decides
        return True
    want = f"{series_id}:{geo}" if geo else None
    return any(
        i == series_id or (i.startswith(series_id + ":") if want is None else i == want)
        for i in ids
    )


def _trunc_warning(cat, cites) -> str | None:
    bad = _truncated_datasets(cat, cites)
    return (
        f"Partial result, a row cap cut the data and results may be incomplete: {', '.join(bad)}"
        if bad else None
    )  # fmt: skip


def _limit(limit: int | None, hi: int) -> int | None:
    if limit is not None and not 1 <= limit <= hi:
        raise ValueError(f"limit must be between 1 and {hi}")
    return limit


def _offset(offset: int) -> int:
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be an integer >= 0")
    return offset


def _resolve_geo(eng: QueryEngine, geo: str | None) -> str | None:
    """The catalogue code for `geo`: a code (IND, region:EMU, US-CA), an ISO alpha-2 (IN) or a
    country or region name or alias (India, United States, World). Unknown -> ValueError with
    close matches."""
    if geo is None:
        return None
    g = geo.strip()
    if _SUBNAT.fullmatch(g.upper()):
        return g.upper()
    if g.lower().startswith("region:"):
        g = "region:" + g[7:].upper()
    row = eng._run(
        "SELECT geo FROM geos WHERE geo=? OR geo=upper(?) OR iso2=upper(?) OR lower(name)=lower(?) "
        "ORDER BY (geo=?) DESC, geo LIMIT 1", [g, g, g, g, g], 1,
    )[1]  # fmt: skip
    if row:
        return row[0][0]
    found, rest = find_geos_in_text(g)  # aliases ("US", "Holland"); reuse, no second table
    if len(found) == 1 and not rest:
        return found[0]
    names = [r[0] for r in eng._run("SELECT name FROM geos", [], 10_000)[1]]
    near = [
        n for n in difflib.get_close_matches(g, names, n=4, cutoff=0.6) if n.lower() != g.lower()
    ]
    hint = f"; did you mean {', '.join(near[:3])}?" if near else "; use an ISO code or a name"
    raise ValueError(f"unknown geo {geo!r}{hint}")


def _norm_ids(eng: QueryEngine, series_id: str, geo: str | None) -> tuple[str, str | None]:
    """Resolve `geo` and the geo part of a 4-part series id to catalogue codes."""
    parts = series_id.split(":", 3)
    if len(parts) == 4:
        parts[3] = _resolve_geo(eng, parts[3]) or parts[3]
        series_id = ":".join(parts)
    return series_id, _resolve_geo(eng, geo)


def _cites(eng: QueryEngine, sql: str, cols: list[str], rows: list[list[Any]]):
    return eng.citations(sql, cols, rows)[0]


def _hit(
    eng: QueryEngine, series_id: str, key: str, row: dict, score: float, viewer: str | None = None
) -> SeriesHit | None:
    # row may carry `topics` (see _annotate); start_date/end_date are observed coverage when known
    cat = eng.catalog
    src, ds = key.split(":")[:2]
    ix = cat.licence_index()
    lic = ix.licence(key)
    if not _ok(eng, key, viewer):
        return None
    parts = series_id.split(":", 3)
    return SeriesHit(
        series_id=series_id, title=row["title"], unit=row.get("unit"), freq=row.get("freq"),
        geo=parts[3] if len(parts) == 4 else None,
        start=row.get("start_date"), end=row.get("end_date"), source_id=src, dataset_id=ds,
        licence_name=lic.name, redistribute=lic.redistribute,
        status=ix.status(src, ds), score=score,
        topics=row.get("topics", []),
    )  # fmt: skip


_REDIST = ("yes", "review", "no")


def _multi(v: str | list[str] | None) -> list[str]:
    """Repeatable or comma-separated query value -> list of non-empty parts."""
    return [
        p.strip()
        for x in ([v] if isinstance(v, str) else v or [])
        for p in x.split(",")
        if p.strip()
    ]


def _iso_day(v: str | None, name: str) -> str | None:
    if not v:
        return None
    try:
        if len(v) != 10:
            raise ValueError
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ValueError(f"{name} must be an ISO date (YYYY-MM-DD)") from None


def _one_of(v: str | None, allowed: tuple[str, ...], name: str) -> str | None:
    if v in (None, ""):
        return None
    if v not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}")
    return v


def _topics_arg(v: str | list[str] | None) -> list[str]:
    names = _multi(v)
    ok = check_topics(names)
    if len(ok) != len({n.lower() for n in names}):
        raise ValueError("unknown topic; use Health, Economy, Labour, Prices, Trade, Population, "
                         "Environment, Energy or Companies")  # fmt: skip
    return ok


def _memo(eng: QueryEngine, name: str, args: tuple, build):
    """Per-request-args memo, valid while the engine views (manifest version) and the catalog are
    unchanged. Callers get deep copies (pydantic models), never the cached object."""
    eng._ensure()  # refreshes eng._key (manifest version + SQLite data_version)
    memo = eng._memo  # lives on the engine, so a reconfigured engine never sees stale entries
    key = (eng._key, eng.catalog.version(), name, args)
    hit = memo.get(key)
    if hit is None:
        if len(memo) >= 64:  # entries of older versions are dead; ponytail: drop all
            memo.clear()
        hit = memo[key] = build()
    return (
        [x.model_copy(deep=True) for x in hit]
        if isinstance(hit, list)
        else hit.model_copy(deep=True)
    )


def _coverage(eng: QueryEngine, rows: list[dict], viewer: str | None = None) -> None:
    """Replace start_date/end_date of series rows by observed min/max where observations exist
    (one batched query). Idempotent. Rows of `viewer`'s own sources go to their owner engine."""
    if viewer is not None:
        own = eng.catalog.licence_index().owner
        mine = [r for r in rows if own(r.get("source_id") or "") == viewer]
        if mine:
            _coverage(_owner_engine(viewer), mine)
            rows = [r for r in rows if not any(r is m for m in mine)]
    todo = [r for r in rows if r.get("dataset_id") and "_cov" not in r]
    for r in todo:
        r["_cov"] = True
    keys = sorted({r["series_key"] for r in todo})
    if not keys:
        return
    k = "source_id||':'||dataset_id||':'||indicator_id"
    srcs, dss = sorted({r["source_id"] for r in todo}), sorted({r["dataset_id"] for r in todo})
    inds = sorted({k.split(":", 2)[2] for k in keys})  # plain-column predicates push down
    mark = lambda xs: ",".join("?" * len(xs))
    _, got, _ = eng._run(
        f"SELECT {k}, min(period_start), max(period_end) FROM observations "
        f"WHERE source_id IN ({mark(srcs)}) AND dataset_id IN ({mark(dss)}) "
        f"AND indicator_id IN ({mark(inds)}) AND {k} IN ({mark(keys)}) GROUP BY 1",
        [*srcs, *dss, *inds, *keys], len(keys),
    )  # fmt: skip
    cov = {key: (lo, hi) for key, lo, hi in got}
    for r in todo:
        if r["series_key"] in cov:
            r["start_date"], r["end_date"] = cov[r["series_key"]]


def _year(v: Any) -> int | None:
    return int(str(v)[:4]) if v else None


def _ingested(cat, key: str) -> bool:
    src, ds = key.split(":")[:2]
    return cat.licence_index().status(src, ds) != "remote"


def _servable_offline(eng, cat, key: str) -> bool:
    """`key` is 'src:ds:ind', or 'src:ds' for a dataset-level search row (a dataset with no
    listed series, see Catalog.upsert_discovery); the core-indicator check needs an indicator."""
    src, _, *ind = key.split(":")[:3]
    return _ingested(cat, key) and not (
        ind and _outside_core(eng.settings, {"source_id": src, "indicator_id": ind[0]})
    )


def search_series(
    q: str = "",
    *,
    geo: str | None = None,
    freq: str | None = None,
    source: str | list[str] | None = None,
    topic: str | list[str] | None = None,
    start_year: int | None = None,
    end_year: int | None = None,
    updated_since: str | None = None,
    redistribute: str | None = None,
    limit: int = 10,
    offset: int = 0,
    _log_gaps: bool = True,  # bench passes False: its misses are not user demand
    viewer: str | None = None,  # verified owner id: also finds that owner's uploads
) -> SearchResult:
    """Search series. All filters combine (AND); `source` and `topic` take several values
    (any-of). `q` may be empty when at least one filter is set: newest-updated series first.
    start_year/end_year keep series whose coverage overlaps the range (unknown coverage ranks after the known matches).
    `offset` pages through the same order; next_offset is None on the last page and at the end
    of the first SEARCH_POOL (2000) results, which is the most a query can page through."""
    eng = _engine()
    cat = eng.catalog
    _limit(limit, MAX_SEARCH)
    offset = _offset(offset)
    if offset + limit > SEARCH_POOL:
        raise OffsetBeyondPool(f"offset beyond the first {SEARCH_POOL} results; narrow the query")
    sources, topics = _multi(source), _topics_arg(topic)
    since = _iso_day(updated_since, "updated_since")
    redistribute = _one_of(redistribute, _REDIST, "redistribute")
    for name, y in (("start_year", start_year), ("end_year", end_year)):
        if y is not None and not 1 <= y <= 9999:
            raise ValueError(f"{name} must be a year between 1 and 9999")
    strict = bool(topics or since or redistribute or start_year or end_year)
    if not q.strip() and not (strict or sources or geo or freq):
        raise ValueError("q is empty: give a query or at least one filter")
    geos = list(dict.fromkeys(g for p in _multi(geo) if (g := _resolve_geo(eng, p))))
    geo = geos[0] if len(geos) == 1 else None  # several geos: no geo suffix on the ids
    sq = find_geos_in_text(q)[1] if len(geos) > 1 else q  # the filter wins over names in q
    info = dataset_info(cat)
    lic = cat.licence_index()  # one batched, version-cached resolution (series > dataset > source)

    def annotate(rows: list[dict]) -> list[dict]:
        for r in rows:
            if "topics" not in r:
                k = r["series_key"].split(":")
                r["topics"] = series_topics(r["title"], info.get((k[0], k[1])))
        return rows

    def refine(rows: list[dict]) -> list[dict]:
        annotate(rows)
        if topics:
            rows = [r for r in rows if set(topics) & set(r["topics"])]
        if redistribute:
            rows = [r for r in rows if lic.licence(r["series_key"]).redistribute == redistribute]
        if since:
            rows = [r for r in rows
                    if (info.get(tuple(r["series_key"].split(":")[:2])) or {}).get("updated", "")[:10] >= since]  # fmt: skip
        if start_year or end_year:
            _coverage(eng, rows, viewer)
            known = [r for r in rows if r.get("start_date") or r.get("end_date")]
            unknown = [r for r in rows if not (r.get("start_date") or r.get("end_date"))]
            known = [r for r in known
                     if (start_year is None or (_year(r.get("end_date")) or 9999) >= start_year)
                     and (end_year is None or (_year(r.get("start_date")) or 0) <= end_year)]  # fmt: skip
            rows = known + unknown  # unknown coverage ranks after confirmed matches
        return rows

    rows = search(  # one extra row tells whether a next page exists
        cat, sq, geo=geo, freq=freq, source=sources, limit=limit + 1, offset=offset,
        keep=lambda r: _ok(eng, r["series_key"], viewer)
        and (len(geos) < 2 or all(g in (r.get("geos") or g).split() for g in geos))
        and (eng.settings.ondemand or _servable_offline(eng, cat, r["series_key"])),
        refine=refine if strict else None,
        listing=True,  # pool defaults to SEARCH_POOL for every page
        uploads=_uploads(eng, viewer),
    )  # fmt: skip
    # ponytail: filters apply to the first SEARCH_POOL candidates; a stricter index if that bites
    more = len(rows) > limit and offset + limit < SEARCH_POOL
    rows = rows[:limit]
    _coverage(eng, annotate(rows), viewer)
    hits = [
        h for r in rows if (h := _hit(eng, r["series_id"], r["series_key"], r, r["score"], viewer))
    ]
    if (
        _log_gaps
        and not hits
        and offset == 0
        and q.strip()
        and not (
            freq
            or since
            or redistribute
            or start_year
            or end_year  # strict filters: not a data gap
        )
    ):
        from statmesh import gaps  # record() never raises

        known = {r["id"] for r in cat._all("SELECT id FROM sources")}
        gaps.record(eng.settings, q, source=sources, geo=geos, topic=topics, known_sources=known)
    return SearchResult(query=q, hits=hits, next_offset=offset + limit if more else None)


def top_gaps(limit: int = 50, since_days: int | None = None) -> list[dict]:
    """Most-searched queries that found nothing (owner-only: CLI, never REST or MCP)."""
    from statmesh import gaps

    return gaps.top(_engine().settings, limit, since_days)


def _series(eng: QueryEngine, series_id: str, viewer: str | None = None) -> tuple[str, dict]:
    parts = series_id.split(":", 3)
    key = ":".join(parts[:3])
    s = eng.catalog.get_series(key) if len(parts) >= 3 else None
    if not s or not _ok(eng, key, viewer):
        raise KeyError(series_id)
    return key, s


def series_freq(series_id: str, viewer: str | None = None) -> str | None:
    """Catalog frequency of a series (A S Q M W D), None when unknown."""
    return _series(_engine(), series_id, viewer)[1].get("freq")


def _source_url(eng: QueryEngine, source_id: str, ds: dict, src: dict) -> str | None:
    if source_id.startswith("up_"):  # the dataset url is a server path: show the filename only
        return uploads.display_name(eng.settings, source_id)
    return ds.get("source_url") or src.get("endpoint")


def describe_series(series_id: str, viewer: str | None = None) -> SeriesDetail:
    eng = _engine_for(series_id, viewer)
    key, s = _series(eng, series_id, viewer)
    s["topics"] = series_topics(
        s["title"], dataset_info(eng.catalog).get((s["source_id"], s["dataset_id"]))
    )
    _coverage(eng, [s])
    hit = _hit(eng, series_id, key, s, 0.0, viewer)
    assert hit
    cat = eng.catalog
    ds = cat.get_dataset(s["source_id"], s["dataset_id"]) or {}
    src = cat.get_source(s["source_id"]) or {}
    cites = _cites(eng, "", ["series_id"], [[series_id]])
    return SeriesDetail(
        **hit.model_dump(), description=s["description"], dims=json.loads(s["dims_json"]),
        geos=s["geos"].split(), source_url=_source_url(eng, s["source_id"], ds, src),
        last_updated=ds.get("source_updated_at"), last_ingested_at=ds.get("last_ingested_at"),
        citation=cites[0],
    )  # fmt: skip


def _words(title: str) -> set[str]:
    return {w for w in re.findall(r"\w+", title.lower()) if len(w) > 2}


def related_series(series_id: str, geo: str | None = None, limit: int = 8) -> RelatedResult:
    """Deterministic neighbours of a series: same dataset +3, each shared topic +2, title-word
    Jaccard x2, explicitly covers the geo +2 (a soft preference: unknown geos stay); ties by series_id. One slot goes to another source if any."""
    eng = _engine()
    cat = eng.catalog
    _limit(limit, MAX_SEARCH)
    key, s = _series(eng, series_id)
    parts = series_id.split(":", 3)
    # an explicit geo is resolved; the geo inside a series id is used verbatim (it may be unmapped)
    geo = _resolve_geo(eng, geo) if geo else (parts[3] if len(parts) == 4 else None)
    info = dataset_info(cat)
    mine = series_topics(s["title"], info.get((s["source_id"], s["dataset_id"])))
    mywords = _words(s["title"])
    # candidates: siblings (first 200 by key), then search hits by title and by each topic
    cands = {
        r["series_key"]: r
        for r in cat._all(
            "SELECT * FROM series WHERE source_id=? AND dataset_id=? ORDER BY series_key LIMIT 200",
            (s["source_id"], s["dataset_id"]),
        )
    }
    for q in [s["title"], *mine]:
        for r in search(
            cat, q, limit=30, uploads=_uploads(eng),
            keep=lambda r: _ok(eng, r["series_key"]),
        ):  # fmt: skip
            if r["series_key"].count(":") == 2:
                cands.setdefault(r["series_key"], cat.get_series(r["series_key"]) or r)
    scored = []
    for k, r in cands.items():
        if k == key or not _ok(eng, k):
            continue
        r["topics"] = series_topics(r["title"], info.get((r["source_id"], r["dataset_id"])))
        shared = [t for t in mine if t in r["topics"]]
        w = _words(r["title"])
        jac = len(mywords & w) / len(mywords | w) if mywords | w else 0.0
        same_ds = (r["source_id"], r["dataset_id"]) == (s["source_id"], s["dataset_id"])
        why = ["Same dataset"] if same_ds else []
        if shared:
            why.append(
                "Also about "
                + ", ".join(shared[:-1])
                + (" and " if shared[1:] else "")
                + shared[-1]
            )
        if jac >= 0.3:
            why.append("Similar title")
        if r["source_id"] != s["source_id"]:
            why.append(
                f"Other source: {(cat.get_source(r['source_id']) or {}).get('name', r['source_id'])}"
            )
        score = (
            3 * same_ds
            + 2 * len(shared)
            + 2 * jac
            + (2 if geo and geo in (r.get("geos") or "").split() else 0)
        )
        scored.append((-score, k, r, why))
    scored.sort(key=lambda t: (t[0], t[1]))
    picks = scored[:limit]
    if picks and all(t[2]["source_id"] == s["source_id"] for t in picks):
        other = next((t for t in scored[limit:] if t[2]["source_id"] != s["source_id"]), None)
        if other:
            picks = sorted([*picks[:-1], other], key=lambda t: (t[0], t[1]))
    hits = []
    for neg, k, r, why in picks:
        h = _hit(eng, f"{k}:{geo}" if geo else k, k, r, -neg)
        if h:
            hits.append(
                RelatedHit(**h.model_dump(), reason=" · ".join(why) or "Related search result")
            )
    return RelatedResult(
        series_id=series_id, hits=hits, citation=_cites(eng, "", ["series_id"], [[series_id]])[0]
    )


_NOT_MIRRORED = (
    "Not mirrored on this instance; this dataset is fetched on demand only on self-hosted installs."
)


@cache
def _core_indicators(
    source_id: str, settings: Settings
) -> frozenset | None:  # load_connector is slow
    try:
        core = load_connector(source_id, settings).manifest.options.get("core_indicators")
    except KeyError:
        return None
    return frozenset(core) if core else None


def _outside_core(settings: Settings, s: dict) -> bool:
    """An ingested dataset whose manifest lists `core_indicators` holds only those; any other
    indicator of it (e.g. the ~3k non-core WHO GHO ones) is still fetched on demand."""
    core = _core_indicators(s["source_id"], settings)
    return core is not None and s["indicator_id"] not in core


_EMPTY_SOURCE = "The source returned no data for this series (it may be archived or unavailable)."


def _has_rows(eng: QueryEngine, series_id: str) -> bool:
    """Any ingested row (not an on-demand cache row) for `src:ds:ind` or `src:ds:ind:geo`.
    Cached rows do not count: such a series keeps going through fetch_on_demand (a cache hit)."""
    parts = series_id.split(":", 3)
    w = "source_id=? AND dataset_id=? AND indicator_id=?" + (
        " AND series_id=?" if len(parts) == 4 else ""
    )
    p = [*parts[:3], series_id] if len(parts) == 4 else parts[:3]
    return bool(eng._run(f"SELECT 1 FROM _obs_ingested WHERE {w} LIMIT 1", p, 1)[1])


def _prepare(eng, series_id, start, end, geo, filters, viewer=None):
    """Validation, licence gate and on-demand fetch shared by get_observations and
    stream_observations. -> (status, retry, start, end, remote, filters, empty); status "ok" = read.
    `empty`: an on-demand fetch ran and the source returned nothing (fetch_on_demand gave no path)."""
    cat = eng.catalog
    parts = series_id.split(":", 3)
    filters = _check_filters(filters)
    s = cat.get_series(":".join(parts[:3])) if len(parts) >= 3 else None
    if not s:
        return "not_found", None, start, end, False, filters, False
    if (o := cat.licence_index().owner(s["source_id"])) is not None and o != viewer:
        return "not_found", None, start, end, False, filters, False  # never reveal others' uploads
    if not _ok(eng, s["series_key"], viewer):
        return "forbidden", None, start, end, False, filters, False
    status = (cat.get_dataset(s["source_id"], s["dataset_id"]) or {}).get("status")
    # An ingested dataset can still lack this series: the ingest (or a fixture/demo build) fetched
    # a subset of its indicators or geos. Such a series is served like a remote one.
    remote = status == "remote" or _outside_core(eng.settings, s) or not _has_rows(eng, series_id)
    empty = False
    if remote and eng.settings.ondemand:
        g = geo or (parts[3] if len(parts) == 4 else None)
        req = FetchRequest(
            s["dataset_id"], (s["indicator_id"],), geos=(g,) if g else (), start=start, end=end, filters=filters,
        )  # fmt: skip  # limit is a reply cap, not a fetch cap
        path, retry = fetch_on_demand(
            req,
            s["source_id"],
            eng.settings,
            cat,
            http=_http_for(s["source_id"], eng.settings, cat),
        )
        if retry is not None:
            return "rate_limited", retry, start, end, remote, filters, False
        empty = path is None
    if "period" in filters:  # the fetch is already scoped to that frame; start/end would hide it
        start = end = None
    return "ok", None, start, end, remote, filters, empty


def _result(eng, series_id, status, cols=(), rows=(), trunc=False, retry=None, note=None,
            next_offset=None, geo=None):  # fmt: skip
    ra = None
    if "retrieved_at" in cols:
        i = list(cols).index("retrieved_at")
        ra = max((r[i] for r in rows if r[i] is not None), default=None)
    cites = (
        []
        if status == "not_found"
        else _cites(eng, "", ["series_id", "retrieved_at"], [[series_id, ra]])
    )
    # No rows: a row cap did not cut this answer, the note says why it is empty. Otherwise partial
    # only if the dataset is flagged AND this series was recorded as cut (see _cut_ids).
    partial = (
        status == "ok" and bool(rows) and bool(_truncated_datasets(eng.catalog, cites))
        and _cut_ids(eng, series_id, geo)
    )  # fmt: skip
    trunc_warn = _trunc_warning(eng.catalog, cites) if partial else None
    return ObservationsResult(
        series_id=series_id, status=status, columns=list(cols), rows=_j(list(rows)),
        truncated=trunc, partial=partial, next_offset=next_offset,
        retry_after=retry, citations=cites,
        warning=" ".join(w for w in (trunc_warn, note) if w) or None,
    )  # fmt: skip


def get_observations(
    series_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    geo: str | None = None,
    limit: int | None = None,
    filters: dict[str, str] | None = None,
    offset: int = 0,
    viewer: str | None = None,
) -> ObservationsResult:
    """`offset` skips rows in (geo, period) order; next_offset is None when no rows follow."""
    eng = _engine_for(series_id, viewer)
    _limit(limit, MAX_LIMIT)
    offset = _offset(offset)
    series_id, geo = _norm_ids(eng, series_id, geo)
    status, retry, start, end, remote, filters, empty = _prepare(
        eng, series_id, start, end, geo, filters, viewer
    )
    if status != "ok":
        return _result(eng, series_id, status, retry=retry)
    cols, rows, trunc = eng.observations(
        series_id, start, end, geo, limit, filters, strict=not remote, offset=offset
    )  # on-demand filters may be connector-only keys
    note = _NOT_MIRRORED if remote and not rows and not eng.settings.ondemand else None
    if empty and not rows:
        note = _EMPTY_SOURCE
    return _result(
        eng, series_id, "ok", cols, rows, trunc, note=note,
        next_offset=offset + len(rows) if trunc else None, geo=geo,
    )  # fmt: skip


def get_observations_recent(
    series_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    geo: str | None = None,
    filters: dict[str, str] | None = None,
    max_rows: int = 200,
    viewer: str | None = None,
) -> RecentObservations:
    """A short answer for a model: at most `max_rows` rows, the latest periods of every geo
    (max_rows // n_geos each; more geos than max_rows: the first max_rows geos, latest row each).
    Never pages: `truncated` and `next_offset` stay empty, `omitted_rows` and `warning` say what
    was left out. Use get_observations with `limit` for exact paging."""
    eng = _engine_for(series_id, viewer)
    series_id, geo = _norm_ids(eng, series_id, geo)
    status, retry, start, end, remote, filters, empty = _prepare(
        eng, series_id, start, end, geo, filters, viewer
    )
    if status != "ok":
        return RecentObservations(**_result(eng, series_id, status, retry=retry).model_dump())
    cols, rows, total, n = eng.recent_observations(
        series_id, start, end, geo, filters, strict=not remote, cap=max_rows
    )
    note = _NOT_MIRRORED if remote and not rows and not eng.settings.ondemand else None
    if empty and not rows:
        note = _EMPTY_SOURCE
    omitted = total - len(rows)
    if omitted:
        shown = len({r[cols.index("geo")] for r in rows})
        per = max(1, max_rows // max(n, 1))
        note = " ".join(x for x in (note, (
            f"Cut to {len(rows)} of {total} rows: the latest {per} per geo. "
            + (f"Only {shown} of {n} geos are shown, the rest are omitted entirely; "
               "pass geo, or a 4-part series_id." if shown < n else
               "Earlier periods are omitted; narrow with start/end, or pass limit to page."))
        ) if x)  # fmt: skip
    r = _result(eng, series_id, "ok", cols, rows, False, note=note, geo=geo)
    return RecentObservations(**r.model_dump(), omitted_rows=omitted)


@dataclass
class ObservationsStream:
    series_id: str
    columns: list[str]
    batches: Iterator[list[list[Any]]]  # raw DuckDB values, <= export_max_rows rows in total
    citation: Citation | None


def stream_observations(
    series_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    geo: str | None = None,
    filters: dict[str, str] | None = None,
    viewer: str | None = None,
) -> ObservationsResult | ObservationsStream:
    """All rows of a series (every geo of a 3-part key) for export. A non-ok status comes back as
    the ObservationsResult that get_observations would return; otherwise a stream."""
    eng = _engine_for(series_id, viewer)
    series_id, geo = _norm_ids(eng, series_id, geo)
    status, retry, start, end, remote, filters, _ = _prepare(
        eng, series_id, start, end, geo, filters, viewer
    )
    if status != "ok":
        return _result(eng, series_id, status, retry=retry)
    cols, batches = eng.iter_observations(series_id, start, end, geo, filters, strict=not remote)
    cites = _cites(eng, "", ["series_id", "retrieved_at"], [[series_id, None]])
    return ObservationsStream(series_id, cols, batches, cites[0] if cites else None)


def run_sql(sql: str, viewer: str | None = None) -> SqlResult:
    """With a `viewer` (hosted) the SQL sees only that owner's uploads; without, public data."""
    eng = _engine()
    if viewer is not None and eng.settings.mode == "hosted":
        eng = _owner_engine(viewer)
    cols, rows, trunc = eng.execute(sql)
    cites, warning = eng.citations(sql, cols, rows)
    warning = " ".join(w for w in (warning, _trunc_warning(eng.catalog, cites)) if w) or None
    return SqlResult(
        sql=sql, columns=cols, rows=_j(rows), truncated=trunc, citations=cites, warning=warning
    )


def python_enabled() -> bool:
    st = _engine().settings
    return st.python_sandbox and st.mode == "self_host"


def run_python(code: str):
    from statmesh.sandbox import run_python as run

    if not python_enabled():
        raise KeyError("run_python is disabled")
    return run(code, _engine().settings.data_dir / "obs")


def list_sources(
    *,
    q: str | None = None,
    kind: str | None = None,
    topic: str | list[str] | None = None,
    redistribute: str | None = None,
    auth: str | None = None,
    status: str | None = None,
) -> list[SourceStatus]:
    """Sources, optionally filtered (all AND). `q`: substring of name, id or a dataset title.
    `auth`: keyless | key. `status`: data (has ingested or stale datasets) | catalogue (none).
    `topic`: any-of; a source's topics come from its name and dataset titles."""
    eng = _engine()
    cat = eng.catalog
    topics = _topics_arg(topic)
    redistribute = _one_of(redistribute, _REDIST, "redistribute")
    auth = _one_of(auth, ("keyless", "key"), "auth")
    status = _one_of(status, ("data", "catalogue"), "status")
    needle = (q or "").strip().lower()
    envs = tuple(  # key_configured reads os.environ, so it belongs in the cache key
        bool(os.environ.get(r["key_env"] or ""))
        for r in cat._all("SELECT key_env FROM sources ORDER BY id")
    )
    return _memo(
        eng, "sources", (kind, tuple(topics), redistribute, auth, status, needle, envs),
        lambda: _list_sources(eng, kind, topics, redistribute, auth, status, needle),
    )  # fmt: skip


def _list_sources(eng, kind, topics, redistribute, auth, status, needle) -> list[SourceStatus]:
    cat = eng.catalog
    hosted = eng.settings.mode == "hosted"
    info = dataset_info(cat)
    if hosted:  # the engine views hold exactly the servable datasets/series
        ds_rows = eng._run(
            "SELECT source_id, dataset_id, title, status FROM datasets", None, 10**7
        )[1]
        dq = (
            "SELECT source_id, count(*) n, max(last_ingested_at) last,"
            " coalesce(sum((status='stale')::int),0) stale FROM datasets GROUP BY source_id"
        )
        nq = "SELECT source_id, count(*) FROM series GROUP BY source_id"
        agg = {r[0]: {"n": r[1], "last": r[2], "stale": r[3]} for r in eng._run(dq, None, 10**7)[1]}
        counts = {r[0]: r[1] for r in eng._run(nq, None, 10**7)[1]}
    else:
        ds_rows = [
            list(r.values())
            for r in cat._all("SELECT source_id, dataset_id, title, status FROM datasets")
        ]
        agg = {
            r["source_id"]: r
            for r in cat._all(
                "SELECT source_id, COUNT(*) n, MAX(last_ingested_at) last, "
                "COALESCE(SUM(status='stale'),0) stale FROM datasets GROUP BY source_id"
            )
        }
        counts = {
            r["source_id"]: r["n"]
            for r in cat._all("SELECT source_id, COUNT(*) n FROM series GROUP BY source_id")
        }
    by_src: dict[str, list[list]] = {}
    for r in ds_rows:
        by_src.setdefault(r[0], []).append(r)
    out = []
    for s in cat.list_sources():
        dss = by_src.get(s["id"], [])
        if hosted and not dss:
            continue
        found = {t for _, d, title, _ in dss for t in series_topics(title, info.get((s["id"], d)))}
        found |= set(series_topics(s["name"], None))
        stopics = [t for t in TAXONOMY if t in found]
        has_data = any(r[3] in ("ingested", "stale") for r in dss)
        if (
            (kind and s["kind"] != kind)
            or (redistribute and s["redistribute"] != redistribute)
            or (auth and (s["auth"] == "none") != (auth == "keyless"))
            or (status and has_data != (status == "data"))
            or (topics and not set(topics) & set(stopics))
            or (
                needle
                and not any(needle in x.lower() for x in (s["name"], s["id"], *(r[2] for r in dss)))
            )
        ):
            continue
        d = agg.get(s["id"]) or {"n": 0, "last": None, "stale": 0}
        n = counts.get(s["id"], 0)
        out.append(SourceStatus(
            id=s["id"], name=s["name"], kind=s["kind"], auth=s["auth"],
            key_configured=s["auth"] == "none" or bool(os.environ.get(s["key_env"] or "")),
            enabled=s["id"] not in eng.settings.disabled, redistribute=s["redistribute"],
            datasets=d["n"], series=n, last_ingested_at=d["last"], stale_datasets=d["stale"],
            topics=stopics,
        ))  # fmt: skip
    return out


@cache
def _schema() -> SchemaResult:
    text = resources.files("statmesh.data").joinpath("schema.yaml").read_text("utf-8")
    return SchemaResult.model_validate(yaml.safe_load(text))


def describe_schema() -> SchemaResult:
    """Every SQL view run_sql can read, with columns, types and join hints."""
    return _schema()


GRAPH_CAP = 60


def graph(expand: str | None = None) -> GraphResult:
    """Home-page knowledge graph, every node servable here. No `expand`: the biggest topics and
    sources with source<->topic edges. `expand=source:<id>|topic:<name>|indicator:<key>` returns
    that node's neighbours (edges point at the expanded id). Unknown id -> KeyError (404)."""
    if expand is None:  # the home page graph: same for every caller until the data changes
        eng = _engine()
        return _memo(eng, "graph", (), lambda: _graph(None))
    return _graph(expand)


def _graph(expand: str | None) -> GraphResult:
    from urllib.parse import quote

    from statmesh.core.api_models import GraphEdge, GraphNode
    from statmesh.core.geo import geo_name

    eng = _engine()
    cat = eng.catalog
    info = dataset_info(cat)
    own = cat.licence_index().owner  # uploads are private: never on the shared graph
    rows = [
        r
        for r in cat._all(
            "SELECT s.series_key k, s.source_id src, s.dataset_id ds, s.title, s.geos, "
            "COALESCE(s.licence_name, d.licence_name, o.licence_name) lic, "
            "COALESCE(s.redistribute, d.redistribute, o.redistribute) red "
            "FROM series s JOIN datasets d ON d.source_id=s.source_id AND d.dataset_id=s.dataset_id "
            "JOIN sources o ON o.id=s.source_id ORDER BY s.series_key"
        )
        if (eng.settings.mode == "self_host" or r["red"] == "yes") and not own(r["src"])
    ]
    for r in rows:
        r["topics"] = series_topics(r["title"], info.get((r["src"], r["ds"])))
    names = {s["id"]: s["name"] for s in cat.list_sources()}

    def top(counts: dict, n: int) -> list:
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]

    def tally(key) -> dict:
        out: dict = {}
        for r in rows:
            for k in key(r):
                out[k] = out.get(k, 0) + 1
        return out

    def node_src(i: str, n: int | None = None) -> GraphNode:
        return GraphNode(id=f"source:{i}", kind="source", label=names.get(i, i), count=n,
                         href=f"/sources/{i}")  # fmt: skip

    def node_ind(r: dict) -> GraphNode:
        return GraphNode(id=f"indicator:{r['k']}", kind="indicator", label=r["title"],
                         href="/series/" + r["k"].replace(":", "%3A"), licence=r["lic"])  # fmt: skip

    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    trunc = False
    kind, _, ident = (expand or "").partition(":")
    if expand is None:
        tcount, scount = tally(lambda r: r["topics"]), tally(lambda r: [r["src"]])
        topics, srcs = top(tcount, 8), top(scount, 12)
        trunc = len(tcount) > 8 or len(scount) > 12
        pair = tally(lambda r: [(r["src"], t) for t in r["topics"]])
        nodes = [GraphNode(id=f"topic:{t}", kind="topic", label=t, count=n,
                           href=f"/search?topic={quote(t, safe='')}") for t, n in topics]  # fmt: skip
        nodes += [node_src(i, n) for i, n in srcs]
        edges = [
            GraphEdge(**{"from": f"source:{i}", "to": f"topic:{t}", "kind": "topic",
                         "reason": f"{names.get(i, i)} has {pair[i, t]} series on {t}"})
            for i, _ in srcs for t, _ in topics if (i, t) in pair
        ]  # fmt: skip
    elif kind == "source" and any(r["src"] == ident for r in rows):
        ds = tally(lambda r: [r["ds"]] if r["src"] == ident else [])
        trunc = len(ds) > 8
        for d, _ in top(ds, 8):
            r = next(r for r in rows if r["src"] == ident and r["ds"] == d)
            nodes.append(node_ind(r))
            edges.append(GraphEdge(**{"from": f"indicator:{r['k']}", "to": expand,
                                      "kind": "published_by",
                                      "reason": f"Published by {names.get(ident, ident)}"}))  # fmt: skip
    elif kind == "topic" and any(ident in r["topics"] for r in rows):
        by: dict = {}
        for r in rows:
            if ident in r["topics"]:
                by.setdefault(r["src"], []).append(r)
        order = [i for i, _ in top({i: len(v) for i, v in by.items()}, 99)]
        picks = [by[i][j] for j in range(8) for i in order if j < len(by[i])]
        trunc = sum(map(len, by.values())) > 8
        for r in picks[:8]:
            nodes.append(node_ind(r))
            edges.append(GraphEdge(**{"from": f"indicator:{r['k']}", "to": expand,
                                      "kind": "topic", "reason": f"About {ident}"}))  # fmt: skip
    elif kind == "indicator":
        key, s = _series(eng, ident)
        rel = related_series(key, limit=8)
        for h in rel.hits:
            r = next((r for r in rows if r["k"] == h.series_id), None)
            if r:
                nodes.append(node_ind(r))
                edges.append(GraphEdge(**{"from": expand, "to": f"indicator:{r['k']}",
                                          "kind": "related", "reason": h.reason}))  # fmt: skip
        geos = [g for g in s["geos"].split() if not g.startswith("unmapped:")]
        trunc = len(geos) > 4
        for g in geos[:4]:
            nodes.append(GraphNode(id=f"country:{g}", kind="country", label=geo_name(g)))
            edges.append(GraphEdge(**{"from": expand, "to": f"country:{g}", "kind": "covers",
                                      "reason": f"Covers {geo_name(g)}"}))  # fmt: skip
    else:
        raise KeyError(f"Unknown graph node: {expand}")
    return GraphResult(nodes=nodes[:GRAPH_CAP], edges=edges, truncated=trunc, cap=GRAPH_CAP)


# ---- data uploads (the REST router in api/uploads.py is a thin wrapper) --------------------------
# Self-host: `viewer` is ignored. Hosted: off (KeyError) unless settings.hosted_uploads; then
# `viewer` (verified owner id) is required (NotSignedIn), every id must be the viewer's (KeyError),
# files live in a private object store and are restored lazily per viewer (ensure_hydrated).

_log = logging.getLogger(__name__)
_upload_transport = None  # tests swap in an httpx.MockTransport for URL import
_upload_store = None  # tests swap in an S3Store over a fake transport; None -> S3Store.from_env()
_hydrated: set[str] = set()
_hydrate_lock = threading.Lock()
_hydrate_locks: dict[str, threading.Lock] = {}
_upload_gate = threading.BoundedSemaphore(1)  # hosted: one heavy upload job at a time
MAX_PENDING = 3
HYDRATE_WAIT_S = 3.0


class UploadTooLarge(Exception):
    pass


class UploadQuotaExceeded(UploadTooLarge):
    """Quota, source count or pending count exceeded (REST: 413)."""


class NotSignedIn(Exception):
    """Hosted uploads need a verified viewer (REST: 401)."""


class UploadRateLimited(Exception):
    """Per-user upload rate hit (REST: 429, Retry-After: retry_after)."""

    def __init__(self, retry_after: int):
        super().__init__(f"too many uploads; retry in {retry_after}s")
        self.retry_after = retry_after


class UploadBusy(Exception):
    """Another heavy upload job is running (REST: 429)."""


class UploadStoreError(Exception):
    """The object store failed (REST: 502)."""


def _upload_settings(viewer: str | None = None) -> tuple[Settings, str | None]:
    """(settings, owner id): owner is None in self-host."""
    s = _engine().settings
    if s.mode != "hosted":
        return s, None
    if not s.hosted_uploads:
        raise KeyError("not found")
    if not viewer:
        raise NotSignedIn("sign in to use uploads")
    return s, viewer


def _store():
    global _upload_store
    if _upload_store is None:
        _upload_store = S3Store.from_env()
    if _upload_store is None:
        raise UploadStoreError("object store is not configured")
    return _upload_store


@contextmanager
def _store_errors() -> Iterator[None]:
    try:
        yield
    except (OSError, httpx.HTTPError) as e:
        raise UploadStoreError(f"object store error: {type(e).__name__}") from None


def ensure_hydrated(viewer: str | None, *, strict: bool = True) -> None:
    """Hosted uploads: restore `viewer`'s uploads from the bucket once per process (call before
    owner reads). No-op otherwise. Waits at most HYDRATE_WAIT_S for another hydrate or upload job.
    strict (upload routes): busy -> UploadBusy, store failure -> UploadStoreError. Not strict (read
    routes): log and return, so a bucket outage or a long ingest never breaks public reads; the
    owner just doesn't see uploads yet. Either way the next call retries."""
    s = _engine().settings
    if not (viewer and s.mode == "hosted" and s.hosted_uploads) or viewer in _hydrated:
        return
    with _hydrate_lock:
        lock = _hydrate_locks.setdefault(viewer, threading.Lock())
    try:
        if not lock.acquire(timeout=HYDRATE_WAIT_S):
            raise UploadBusy("your uploads are still being restored; retry shortly")
        try:
            if viewer in _hydrated:
                return
            # bounded: cold-start restores never run beside an ingest, nor stall a read for one
            if not _upload_gate.acquire(timeout=HYDRATE_WAIT_S):
                raise UploadBusy("another upload is being processed; retry shortly")
            try:
                with _store_errors():
                    uploads.hydrate(s, _store(), viewer)
            finally:
                _upload_gate.release()
            _hydrated.add(viewer)
        finally:
            lock.release()
    except Exception as e:
        if strict:
            raise
        _log.warning("hydrate skipped for this request: %s", e)


def _owner_ctx(viewer: str | None, upload_id: str | None = None) -> tuple[Settings, str | None]:
    """Settings + owner for an upload call: hydrates, then checks `upload_id` (or `up_` source
    id) belongs to the owner."""
    s, owner = _upload_settings(viewer)
    if owner:
        ensure_hydrated(owner)
        if upload_id is not None:
            uploads.check_owner(s, owner, upload_id)
    return s, owner


def _rate(s: Settings, owner: str | None) -> None:
    if owner and (wait := rate_check(f"upload:{owner}", limit=s.upload_rate_per_min)):
        raise UploadRateLimited(wait)


@contextmanager
def _gate(owner: str | None) -> Iterator[None]:
    if not owner:
        yield
        return
    if not _upload_gate.acquire(blocking=False):
        raise UploadBusy("another upload is being processed; retry shortly")
    try:
        yield
    finally:
        _upload_gate.release()


def _admit_pending(s: Settings, owner: str) -> None:
    """Before a new file is written: sweep stale pending uploads, cap how many wait."""
    uploads.sweep_pending(s)
    if len(uploads.pending(s, owner)) >= MAX_PENDING:
        raise UploadQuotaExceeded(f"at most {MAX_PENDING} files can wait to be ingested")


def _admit_size(s: Settings, owner: str, size: int) -> None:
    """After a new file is on disk: bucket + other pending files + this one within the quota."""
    with _store_errors():
        used, _ = uploads.stored_usage(_store(), owner)
    used += sum(
        r.stat().st_size for d, _ in uploads.pending(s, owner) for r in d.glob("raw.*")
    )  # includes the new file
    if used > s.upload_quota_mb << 20:
        raise UploadQuotaExceeded(f"upload quota of {s.upload_quota_mb} MB exceeded")


_V4_IN_V6 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("::/96"))


def _scrub(s: Settings, msg: str) -> str:
    """Error text without the server's file paths (file.py prefixes errors with the file:// URL)."""
    msg = re.sub(r"file://\S*?/uploads/[0-9a-f]{12}/(raw\.\w+)", r"\1", msg)
    for root in {str(s.data_dir.resolve()), str(s.data_dir)}:
        msg = msg.replace(root, "<data_dir>")
    return msg


@contextmanager
def _upload_errors(s: Settings) -> Iterator[None]:
    try:
        yield
    except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError) as e:  # a corrupt file, not a 500
        raise ValueError(_scrub(s, f"cannot read the file: {e}")) from None
    except ValueError as e:
        if (msg := _scrub(s, str(e))) != str(e):
            raise ValueError(msg) from None
        raise


def _check_public_host(host: str) -> None:
    # ponytail: DNS can change after this check (rebinding); hosted URL import re-checks each hop
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ValueError(f"cannot resolve host {host!r}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.version == 6 and any(ip in n for n in _V4_IN_V6):  # NAT64 / IPv4-compatible
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if not ip.is_global:
            raise ValueError(f"{host!r} resolves to a non-public address; refusing")


async def save_upload(
    filename: str, stream, content_length: int | None = None, viewer: str | None = None
) -> dict:
    s, owner = _owner_ctx(viewer)
    cap = s.upload_max_mb << 20
    if content_length is not None and content_length > cap:
        raise UploadTooLarge(f"file exceeds {s.upload_max_mb} MB")
    if owner:
        _rate(s, owner)
        _admit_pending(s, owner)
    upload_id, raw = uploads.start_upload(s.data_dir, filename, owner)
    n = 0
    try:
        # ponytail: blocking writes on the event loop; fine for localhost use
        with open(raw, "wb") as f:  # noqa: ASYNC230
            async for b in stream:
                n += len(b)
                if n > cap:
                    raise UploadTooLarge(f"file exceeds {s.upload_max_mb} MB")
                f.write(b)
        if n == 0:
            raise ValueError("empty file")
        if owner:
            _admit_size(s, owner, n)
    except BaseException:
        shutil.rmtree(raw.parent, ignore_errors=True)
        try:
            raw.parent.parent.rmdir()  # the uploads dir itself, if now empty
        except OSError:
            pass
        raise
    return {"upload_id": upload_id, "filename": Path(filename).name[:200], "size": n}


def fetch_upload_url(url: str, viewer: str | None = None) -> dict:
    s, owner = _owner_ctx(viewer)
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("only https:// URLs are supported")
    if owner:
        _rate(s, owner)
        _admit_pending(s, owner)
    _check_public_host(p.hostname)
    upload_id, raw = uploads.start_upload(s.data_dir, p.path, owner)
    man = Manifest(id="uploads", name="uploads", kind="file", licence=Licence(
        name="Private upload", url="", redistribute="no", attribution="upload"))  # fmt: skip
    http = HttpClient(
        man, s, None, transport=_upload_transport,
        check_host=_check_public_host if owner else None,  # every redirect hop, hosted only
    )  # fmt: skip
    try:
        if not robots_ok(url, http):
            raise ValueError("robots.txt forbids fetching this URL")
        try:
            http.download(url, raw, max_bytes=s.upload_max_mb << 20)
        except ValueError as e:
            if "exceeds" in str(e):
                raise UploadTooLarge(f"file exceeds {s.upload_max_mb} MB") from None
            raise
        if owner:
            _admit_size(s, owner, raw.stat().st_size)
    except BaseException:
        shutil.rmtree(raw.parent, ignore_errors=True)
        raise
    finally:
        http._client.close()
    return {"upload_id": upload_id, "filename": Path(p.path).name[:200], "size": raw.stat().st_size}


def preview_upload(
    upload_id: str, sheet: str | None = None, skip_rows: int = 0, viewer: str | None = None
) -> dict:
    s, owner = _owner_ctx(viewer, upload_id)
    if owner:
        _rate(s, owner)
    with _gate(owner), _upload_errors(s):
        header, rows = uploads.read_sample(
            s.data_dir,
            upload_id,
            sheet=sheet,
            skip_rows=skip_rows,
            n=500,
            max_mb=uploads.hosted_cap_mb(s),
        )
    mapping = uploads.guess_mapping(header, rows)
    msg = "years as columns are not supported; reshape to long format"
    return {"header": header, "rows": rows[:50], "mapping": mapping,
            "wide_years_message": msg if mapping["wide_years"] else None}  # fmt: skip


def check_upload_mapping(
    upload_id: str, mapping: dict, geo_fixes: dict[str, str], viewer: str | None = None
) -> dict:
    s, owner = _owner_ctx(viewer, upload_id)
    if owner:
        _rate(s, owner)
    with _gate(owner), _upload_errors(s):
        return uploads.dry_run(s, upload_id, mapping, geo_fixes)


def ingest_upload(
    upload_id: str, mapping: dict, geo_fixes: dict[str, str], name: str, viewer: str | None = None
) -> dict:
    s, owner = _owner_ctx(viewer, upload_id)
    if owner:
        _rate(s, owner)
    with _gate(owner), _upload_errors(s):
        report = uploads.dry_run(s, upload_id, mapping, geo_fixes)  # validates before any write
        if owner:
            store = _store()
            with _store_errors():
                used, count = uploads.stored_usage(store, owner, upload_id)
            raw = next(uploads.upload_dir(s.data_dir, upload_id).glob("raw.*"))
            if used + raw.stat().st_size > s.upload_quota_mb << 20:
                raise UploadQuotaExceeded(f"upload quota of {s.upload_quota_mb} MB exceeded")
            if count >= s.upload_max_sources:
                raise UploadQuotaExceeded(f"at most {s.upload_max_sources} uploads per user")
            with _store_errors():
                was_persisted = uploads.is_persisted(store, owner, upload_id)
        sid = uploads.write_connector(s, upload_id, mapping, geo_fixes, name)
        out = uploads.ingest_upload(s, sid)
        if owner:
            try:
                with _store_errors():
                    uploads.persist(s, store, upload_id)
            except UploadStoreError:
                # local copy goes either way (it must agree with the bucket). A re-ingest leaves
                # the bucket's last good version alone: the next request restores it (hydrate).
                # Only a first ingest's partial objects are removed.
                uploads.delete_upload(s, sid)
                if was_persisted:
                    _hydrated.discard(owner)
                else:
                    try:
                        uploads.forget(store, owner, upload_id)
                    except (OSError, httpx.HTTPError):
                        pass
                raise
        return {**report, **out}


def list_uploads(viewer: str | None = None) -> list[dict]:
    s, owner = _owner_ctx(viewer)
    rows = uploads.list_uploads(s, owner)
    for r in rows:
        r["last_error"] = r["last_error"] and _scrub(s, r["last_error"])
    return rows


def delete_upload(upload_or_source_id: str, viewer: str | None = None) -> None:
    s, owner = _owner_ctx(viewer, upload_or_source_id)
    if owner:  # the bucket first: if it fails the upload stays and can be retried
        uid = uploads.check_owner(s, owner, upload_or_source_id)
        with _store_errors():
            uploads.forget(_store(), owner, uid)
    if upload_or_source_id.startswith("up_"):
        return uploads.delete_upload(s, upload_or_source_id)
    d = uploads.upload_dir(s.data_dir, upload_or_source_id)  # KeyError unless 12 hex
    sid = uploads._meta(d).get("source_id")  # KeyError if no such upload
    if sid and (s.data_dir / "user_connectors" / sid).is_dir():
        return uploads.delete_upload(s, sid)
    shutil.rmtree(d)
