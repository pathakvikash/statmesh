"""Column guesser for an uploaded table (pure functions, run on a sample)."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import uuid
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

import duckdb
import httpx
import yaml

from statmesh.core import http as _http
from statmesh.core.connector import connector_dir, list_connectors, load_connector
from statmesh.core.generic.file import _ALIAS, _FORMATS, FileConnector, _grid
from statmesh.core.geo import to_geo
from statmesh.core.models import _ID_RE, DatasetMeta, FetchRequest, Manifest, SeriesMeta
from statmesh.core.periods import parse_period
from statmesh.core.storage import Storage
from statmesh.ingest import runner
from statmesh.settings import Settings

FORMATS = ["%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d", "%b %Y", "%Y-%m"]
SCHEMES = ["iso3", "iso2", "m49", "name"]
_NULLS = {"", "..", "na", "n/a", "nan", "null", "-"}
_NUM = re.compile(r"-?\d+(\.\d+)?")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
_PERIOD_HINT = re.compile(r"date|year|period|time|month|quarter|\bq\b|week|day", re.IGNORECASE)
_ID_HINT = re.compile(r"code|\bid\b|_id\b|\bkey\b", re.IGNORECASE)  # numeric, but not a value
_INDEX_HINT = re.compile(r"month|quarter|week|day|\bq\b", re.IGNORECASE)  # 1..53 is an index
_GEO_HINT = re.compile(r"country|geo|nation|iso|m49|area|region|code|state", re.IGNORECASE)


def _is_num(s: str) -> bool:
    return bool(_NUM.fullmatch(s.replace(",", "").replace(" ", "")))


def _is_year(s: str) -> bool:
    return bool(re.fullmatch(r"\d{4}", s)) and 1800 <= int(s) <= 2100


def _native_period(s: str) -> bool:
    # ponytail: bare 4-digit numbers outside 1800-2100 are not years; a value column of
    # in-range integers with no header hint can still be mistaken for a period.
    try:
        parse_period(s)
    except ValueError:
        return False
    return not re.fullmatch(r"\d{4}", s) or _is_year(s)


def _strptime_ok(s: str, fmt: str) -> bool:
    try:
        datetime.strptime(s, fmt)
    except ValueError:
        return False
    return True


def _frac(cells: list[str], ok) -> float:
    return sum(map(ok, cells)) / len(cells) if cells else 0.0


def _guess_period(names, cols):
    best = (0.0, None)  # (score, result)
    for name, cells in zip(names, cols, strict=True):
        vals = [c for c in cells if c]
        if not vals:
            continue
        hint = 0.5 if _PERIOD_HINT.search(name) else 0.0
        found = None
        if (f := _frac(vals, _native_period)) >= 0.9:
            found = (f, None)
        else:
            f, fmt = max(
                ((_frac(vals, lambda s, fmt=fmt: _strptime_ok(s, fmt)), fmt) for fmt in FORMATS),
                key=lambda x: x[0],
            )  # best fit, not first >= 0.9: d/m must not beat m/d that parses every value
            found = (f, fmt) if f >= 0.9 else None
        if found and found[0] + hint > best[0]:
            best = (found[0] + hint, (name, found[0], found[1], vals))
    if not best[1]:
        return {"column": None, "confidence": 0.0, "format": None, "ambiguous_dm": False}
    name, conf, fmt, vals = best[1]
    amb = False
    for sep in "/-":
        d, m = f"%d{sep}%m{sep}%Y", f"%m{sep}%d{sep}%Y"
        if fmt in (d, m):
            amb = all(_strptime_ok(s, d) and _strptime_ok(s, m) for s in vals)
    return {"column": name, "confidence": conf, "format": fmt or "auto", "ambiguous_dm": amb}


def _guess_geo(names, cols, skip):
    # confident: >= 0.8 of values match; weak: a geo-like header with >= 0.5, returned with its
    # (low) confidence and unmatched list so the user fixes values instead of losing the column.
    best = weak = (0.0, None)
    for name, cells in zip(names, cols, strict=True):
        vals = [c for c in cells if c]
        if name == skip or not vals:
            continue
        hint = bool(_GEO_HINT.search(name))
        for scheme in SCHEMES:
            if scheme == "m49" and not (hint and all(v.isdigit() for v in vals)):
                continue  # ponytail: digits-only columns need a header hint, else any int column is "m49"
            if scheme == "iso2" and not hint:
                continue  # unit codes (MW, TJ, KG, MT, NO) and words (IN, IT) are valid ISO2
            ok = {v for v in set(vals) if not to_geo(v, scheme).startswith("unmapped:")}
            f = sum(v in ok for v in vals) / len(vals)
            miss = sorted({v for v in vals if v not in ok})[:50]
            if f >= 0.8 and (f + 0.1 * hint) > best[0]:
                best = (f + 0.1 * hint, (name, scheme, f, miss))
            elif hint and f >= 0.5 and f > weak[0]:
                weak = (f, (name, scheme, f, miss))
    best = best if best[1] else weak
    if not best[1]:
        return {
            "column": None,
            "scheme": None,
            "confidence": 0.0,
            "constant": None,
            "unmatched": [],
        }
    name, scheme, f, miss = best[1]
    return {"column": name, "scheme": scheme, "confidence": f, "constant": None, "unmatched": miss}


def _pii(names, cols, period_col):
    out = []
    for name, cells in zip(names, cols, strict=True):
        h = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
        toks = set(h.split())
        kind = None
        if "email" in h.replace(" ", "") or h == "e mail":
            kind = "email"
        elif toks & {"phone", "mobile", "tel"}:
            kind = "phone"
        elif re.fullmatch(r"((first|last|full|given|family) )?name|surname", h):
            kind = "name"
        elif "dob" in toks or "birth" in h:
            kind = "dob"
        elif toks & {"address", "street", "postcode", "zip"}:
            kind = "address"
        if kind:
            out.append({"column": name, "kind": kind, "where": "header"})
            continue
        vals = [c for c in cells if c]
        if name == period_col or not vals:
            continue
        # ponytail: regex heuristics only; no checksum, locale or name-dictionary detection.
        emails = _frac(vals, lambda s: bool(_EMAIL.fullmatch(s)))
        phones = _frac(vals, _phone_like)
        if emails >= 0.2:
            out.append({"column": name, "kind": "email", "where": "values"})
        elif phones >= 0.2:
            out.append({"column": name, "kind": "phone", "where": "values"})
    return out


def _phone_like(s: str) -> bool:
    digits = sum(ch.isdigit() for ch in s)
    sep = s.startswith("+") or bool(re.search(r"[\s().-]", s))
    return (
        digits >= 9
        and sep
        and not _is_num(s)
        and not _native_period(s)
        and bool(re.fullmatch(r"\+?[\d\s().-]+", s))
    )


def guess_mapping(header: list[str], rows: list[list[str]], sample: int = 500) -> dict:
    rows = rows[:sample]
    cols = [[(r[i].strip() if i < len(r) else "") for r in rows] for i in range(len(header))]
    names = [h.strip() for h in header]
    warnings: list[str] = []

    period = _guess_period(names, cols)
    geo = _guess_geo(names, cols, period["column"])
    pii = _pii(names, cols, period["column"])
    for p in pii:
        warnings.append(
            f"possible personal data ({p['kind']}) in {p['where']} of column {p['column']!r}"
        )

    wide_years = sum(_is_year(h) for h in names) >= 3
    if wide_years:
        warnings.append("years as columns are not supported; reshape to long format")
    if period["ambiguous_dm"]:
        warnings.append("dates could be day/month or month/day; please confirm the order")
    if not period["column"]:
        warnings.append("no period column found")
    if not geo["column"]:
        warnings.append("no geo column matched; supply a constant geo")
    elif geo["confidence"] < 0.8:
        warnings.append(f"only {geo['confidence']:.0%} of geo values matched; fix the rest")

    taken = {period["column"], geo["column"]}
    vcols, vconf = [], []
    for name, cells in zip(names, cols, strict=True):
        vals = [c for c in cells if c.lower() not in _NULLS]
        if name in taken or _is_year(name) or not vals or _ID_HINT.search(name):
            continue
        if _INDEX_HINT.search(name) and all(v.isdigit() and 1 <= int(v) <= 53 for v in vals):
            continue
        if (f := _frac(vals, _is_num)) >= 0.9:
            vcols.append(name)
            vconf.append(f)
    value = {
        "columns": vcols,
        "confidence": sum(vconf) / len(vconf) if vconf else 0.0,
        "melt": len(vcols) > 1,
    }
    if not vcols:
        warnings.append("no numeric value column found")

    indicator = {"column": None, "confidence": 0.0}
    if not value["melt"]:
        flagged = {p["column"] for p in pii}
        best = None
        for name, cells in zip(names, cols, strict=True):
            vals = [c for c in cells if c]
            if name in taken or name in vcols or name in flagged or not vals:
                continue
            n = len(set(vals))
            k = n if n > 1 else 10**9  # a constant column (unit, source) only if nothing varies
            if (n < len(vals) or len(vals) == 1) and (best is None or k < best[0]):
                best = (k, name, len(vals) / len(cells))
        if best:
            indicator = {"column": best[1], "confidence": best[2]}

    return {
        "period": period,
        "geo": geo,
        "value": value,
        "indicator": indicator,
        "wide_years": wide_years,
        "pii": pii,
        "warnings": warnings,
    }


# ---- upload folders: raw file -> generic `file` connector under data_dir/user_connectors -------

_UID = re.compile(r"^[0-9a-f]{12}$")
SUFFIXES = {*_FORMATS, *_ALIAS, "zip", "gz"}
DATASET = "data"
# mapping.yaml keys a user may set (file.py docs); `max_uncompressed_mb` stays operator-only.
_MAP_KEYS = {
    "format", "delimiter", "member", "sheet", "skip_rows", "encoding", "geo", "geo_const",
    "geo_scheme", "period", "period_format", "fiscal_start_month", "freq", "value", "indicator",
    "indicator_title", "indicator_id", "where", "melt", "unit", "unit_col", "units", "unit_mult",
    "dims", "status", "title",
}  # fmt: skip


def upload_dir(data_dir: Path, upload_id: str) -> Path:
    if not _UID.fullmatch(str(upload_id)):
        raise KeyError(f"invalid upload id {upload_id!r}")
    return Path(data_dir) / "uploads" / upload_id


def _meta(d: Path) -> dict:
    try:
        return json.loads((d / "meta.json").read_text())
    except FileNotFoundError:
        raise KeyError(f"unknown upload {d.name!r}") from None


def _atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _raw(d: Path) -> Path:
    return next(d.glob("raw.*"))


def start_upload(data_dir: Path, filename: str, owner: str | None = None) -> tuple[str, Path]:
    """Reserve uploads/<id>/raw.<suffix>; the filename only picks the suffix and is display text."""
    suffix = Path(str(filename)).suffix.lower().lstrip(".")
    if suffix not in SUFFIXES:
        raise ValueError(f"unsupported file type {suffix!r}; use one of {sorted(SUFFIXES)}")
    upload_id = uuid.uuid4().hex[:12]
    d = upload_dir(data_dir, upload_id)
    d.mkdir(parents=True)
    meta = {"filename": Path(str(filename)).name[:200], "created_at": datetime.now(UTC).isoformat(),
            "source_id": None, **({"owner": owner} if owner else {})}  # fmt: skip
    _atomic(d / "meta.json", json.dumps(meta))
    return upload_id, d / f"raw.{suffix}"


def _check_mapping(mapping: dict) -> dict:
    m = {k: v for k, v in mapping.items() if v not in (None, "")}
    if bad := sorted(set(m) - _MAP_KEYS):
        raise ValueError(f"unknown mapping keys {bad}")
    if "period" not in m:
        raise ValueError(
            "pick the column that holds the period; files with one column per year are not supported"
        )
    if "geo" not in m and "geo_const" not in m:
        raise ValueError("pick a geo column (or a single country)")
    if "value" not in m and "melt" not in m:
        raise ValueError("pick the value column")
    return m


def hosted_cap_mb(settings: Settings) -> int | None:
    """Operator uncompressed cap for hosted uploads (~10x the upload cap, zip-bomb guard)."""
    return settings.upload_max_mb * 10 if settings.mode == "hosted" else None


def _write_folder(
    d: Path, source_id: str, name: str, raw: Path, mapping: dict, geo_fixes: dict[str, str],
    owner: str | None = None, max_mb: int | None = None,
) -> None:  # fmt: skip
    d.mkdir(parents=True, exist_ok=True)
    man = {
        "id": source_id, "name": name, "kind": "file", "core_datasets": [DATASET],
        "licence": {"name": "Private upload", "url": "", "redistribute": "no", "attribution": name},
        "datasets": {DATASET: {"url": raw.resolve().as_uri()}},
        "options": {"upload": True, "upload_id": raw.parent.name, **({"owner": owner} if owner else {})},
    }  # fmt: skip
    Manifest.model_validate(man)
    _atomic(d / "manifest.yaml", yaml.safe_dump(man, sort_keys=False))
    m = {"title": name, **mapping, **({"max_uncompressed_mb": max_mb} if max_mb else {})}
    _atomic(d / "mapping.yaml", yaml.safe_dump({"datasets": {DATASET: m}}))
    geo = d / "geo_map.csv"
    if geo_fixes:
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows([["src_code", "geo"], *geo_fixes.items()])
        _atomic(geo, buf.getvalue())
    else:
        geo.unlink(missing_ok=True)


def read_sample(
    data_dir: Path,
    upload_id: str,
    *,
    sheet=None,
    skip_rows=0,
    encoding=None,
    member=None,
    n=50,
    max_mb: int | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Header and up to n rows, read through the same format code the ingest uses."""
    raw = _raw(upload_dir(data_dir, upload_id))
    m = {"skip_rows": int(skip_rows), "sheet": sheet, "encoding": encoding, "member": member}
    m = {k: v for k, v in m.items() if v not in (None, "")}
    with tempfile.TemporaryDirectory() as tmp:
        _write_folder(Path(tmp), "up_sample", "sample", raw, m, {}, max_mb=max_mb)
        conn = FileConnector(Manifest.load(Path(tmp) / "manifest.yaml"), Path(tmp))
        chunk = next(iter(conn.fetch(FetchRequest(DATASET), None)))  # type: ignore[arg-type]
        grid = list(islice(_grid(chunk, conn.mapping[DATASET]), n + 1))
    return (grid[0], grid[1:]) if grid else ([], [])


def dry_run(settings: Settings, upload_id: str, mapping: dict, geo_fixes: dict[str, str]) -> dict:
    """Normalize the whole file with this mapping; writes nothing to storage or catalog."""
    m = _check_mapping(mapping)
    raw = _raw(upload_dir(settings.data_dir, upload_id))
    with tempfile.TemporaryDirectory() as tmp:
        _write_folder(
            Path(tmp), "up_dryrun", "dry run", raw, m, geo_fixes, max_mb=hosted_cap_mb(settings)
        )
        conn = FileConnector(Manifest.load(Path(tmp) / "manifest.yaml"), Path(tmp))
        chunk = next(iter(conn.fetch(FetchRequest(DATASET), None)))  # type: ignore[arg-type]
        t = conn.normalize(chunk)
    keep = t.select(["geo", "indicator_id", "period_start", "value", "unit"]).slice(0, 20)
    starts = t["period_start"].to_pylist()
    return {
        **conn.last_report,
        "series": len(set(t["indicator_id"].to_pylist())),  # catalog rows: one per indicator
        "indicators": sorted(set(t["indicator_id"].to_pylist())),
        "geos": sorted(set(t["geo"].to_pylist())),
        "years": [min(starts).year, max(starts).year] if starts else [],
        "sample": json.loads(json.dumps(keep.to_pylist(), default=str)),
    }


def _forget_http(source_id: str) -> None:
    with _http._clients_lock:
        for k in [k for k in _http._clients if k[0] == source_id]:
            del _http._clients[k]


def write_connector(
    settings: Settings, upload_id: str, mapping: dict, geo_fixes: dict[str, str], name: str
) -> str:
    """Write the connector folder for an upload; returns its source id (stable across rewrites)."""
    m = _check_mapping(mapping)
    d = upload_dir(settings.data_dir, upload_id)
    meta, raw = _meta(d), _raw(d)
    name = str(name).strip()[:100] or "Upload"
    sid = meta.get("source_id")
    if not sid:
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30] or "data"
        taken = set(list_connectors(settings))
        # hosted: other owners' sources may not be restored yet (lazy hydrate), so `taken` cannot
        # see them; a wider suffix makes a cross-owner collision negligible
        nhex = 6 if meta.get("owner") else 2
        while (sid := f"up_{slug}_{secrets.token_hex(nhex)}") in taken:
            pass
    if not (str(sid).startswith("up_") and _ID_RE.fullmatch(str(sid))):  # meta.json is on disk
        raise KeyError(f"invalid upload source id {sid!r}")
    with _busy(settings, sid):
        meta = _meta(d)  # KeyError if a delete removed the upload meanwhile
        _write_folder(
            settings.data_dir / "user_connectors" / sid,
            sid,
            name,
            raw,
            m,
            geo_fixes,
            meta.get("owner"),
            hosted_cap_mb(settings),
        )
        _atomic(  # name/mapping/geo_fixes let a restart rebuild the connector (hydrate)
            d / "meta.json",
            json.dumps(
                {**meta, "source_id": sid, "name": name, "mapping": m, "geo_fixes": geo_fixes}
            ),
        )
    _forget_http(sid)
    return sid


def _connector_dir(settings: Settings, source_id: str) -> Path:
    d = settings.data_dir / "user_connectors" / str(source_id)
    if not (str(source_id).startswith("up_") and _ID_RE.fullmatch(source_id)):
        raise KeyError(f"not an upload source {source_id!r}")
    if not (d / "manifest.yaml").is_file():
        raise KeyError(f"unknown upload source {source_id!r}")
    if connector_dir(source_id, settings) != d:  # an operator/bundled connector shadows the id
        raise KeyError(f"{source_id!r} resolves to another connector, not an upload")
    return d


def _busy(settings: Settings, source_id: str):
    """One write (rewrite, ingest, delete) per upload at a time; a second caller gets DatasetBusy.
    Without it a delete racing an ingest leaves data whose connector folder is gone."""
    return runner._lock(Storage(settings.data_dir), f"{source_id}__upload")


def _sync_series(settings: Settings, cat, source_id: str) -> None:
    """Series rows from the ingested observations (the generic connector cannot list them)."""
    st = Storage(settings.data_dir)
    parts = [str(st.abs(p)) for p in st.read_manifest()["obs"].get(f"{source_id}/{DATASET}", [])]
    if not parts:
        return
    rows = (
        duckdb.connect()
        .execute(
            "SELECT indicator_id, any_value(unit), any_value(freq), list(DISTINCT geo), "
            "min(period_start), max(period_end), any_value(element_at(dims, 'indicator_title')[1]) "
            "FROM read_parquet(?) GROUP BY indicator_id ORDER BY indicator_id",
            [parts],
        )
        .fetchall()
    )
    man = load_connector(source_id, settings).manifest
    series = tuple(
        SeriesMeta(
            i,
            title or (man.name if i == DATASET else i),
            unit=unit,
            freq=freq,
            geos=tuple(sorted(g)),
            start=a,
            end=b,
        )
        for i, unit, freq, g, a, b, title in rows
    )
    ds = DatasetMeta(source_id, DATASET, man.name, man.licence, series=series)
    cat.upsert_discovery(source_id, [ds], [DATASET])


def ingest_upload(settings: Settings, source_id: str) -> dict:
    """(Re-)ingest an upload: drop the old data first, since ingest merges over the live snapshot."""
    _connector_dir(settings, source_id)  # validates the id before it names a lock file
    with _busy(settings, source_id):
        _connector_dir(settings, source_id)  # a delete may have won the lock first
        cat = runner.open_catalog(settings)  # own handle: the engine's would not see these writes
        try:
            runner.remove_dataset(source_id, DATASET, settings, cat)
            rows = runner.ingest(source_id, DATASET, settings, cat)
            _sync_series(settings, cat, source_id)
            series = cat._one("SELECT count(*) n FROM series WHERE source_id=?", (source_id,))["n"]
        finally:
            cat.close()
    return {"source_id": source_id, "rows": rows, "series": series}


def list_uploads(settings: Settings, owner: str | None = None) -> list[dict]:
    out = []
    cat = runner.open_catalog(settings)
    try:
        for d in sorted((settings.data_dir / "uploads").glob("*")):
            if not _UID.fullmatch(d.name) or not (d / "meta.json").is_file():
                continue
            meta = _meta(d)
            if owner and meta.get("owner") != owner:
                continue
            sid = meta.get("source_id")
            ds = (cat.get_dataset(sid, DATASET) if sid else None) or {}
            raw = next(d.glob("raw.*"), None)
            out.append({
                "upload_id": d.name, "filename": meta.get("filename"),
                "created_at": meta.get("created_at"), "source_id": sid,
                "size": raw.stat().st_size if raw else 0,
                "status": ds.get("status"), "last_error": ds.get("last_error"),
            })  # fmt: skip
    finally:
        cat.close()
    return out


def delete_upload(settings: Settings, source_id: str) -> None:
    """Remove an upload's data, catalog rows, connector folder and raw file."""
    _connector_dir(settings, source_id)  # validates the id before it names a lock file
    with _busy(settings, source_id):
        d = _connector_dir(settings, source_id)
        upload_id = Manifest.load(d / "manifest.yaml").options.get("upload_id", "")
        udir = upload_dir(settings.data_dir, upload_id)
        cat = runner.open_catalog(settings)
        try:
            for r in cat._all("SELECT dataset_id FROM datasets WHERE source_id=?", (source_id,)):
                runner.remove_dataset(source_id, r["dataset_id"], settings, cat)
            cat.delete_source(source_id)
        finally:
            cat.close()
        shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(udir, ignore_errors=True)
    _forget_http(source_id)


# ---- hosted: ownership, private object store (bucket = source of truth), display ---------------

_OWNER = re.compile(r"[0-9a-f]{32}")


def _prefix(owner: str, upload_id: str = "") -> str:
    if not _OWNER.fullmatch(str(owner)):
        raise KeyError("invalid owner")
    return f"u/{owner}/" + (f"{upload_id}/" if upload_id else "")


def source_upload_id(settings: Settings, source_id: str) -> str:
    """Upload id behind an `up_` source id (KeyError if it is not an upload connector)."""
    d = _connector_dir(settings, source_id)
    return str(Manifest.load(d / "manifest.yaml").options.get("upload_id", ""))


def check_owner(settings: Settings, owner: str, upload_or_source_id: str) -> str:
    """Upload id of `upload_or_source_id` if `owner` owns it, else KeyError (never "forbidden")."""
    if upload_or_source_id.startswith("up_"):
        upload_id = source_upload_id(settings, upload_or_source_id)
    else:
        upload_id = upload_or_source_id
    if _meta(upload_dir(settings.data_dir, upload_id)).get("owner") != owner:
        raise KeyError(f"unknown upload {upload_or_source_id!r}")
    return upload_id


def display_name(settings: Settings, source_id: str) -> str | None:
    """The original filename of an upload source (the dataset url is a local path: never show it)."""
    try:
        return _meta(upload_dir(settings.data_dir, source_upload_id(settings, source_id))).get(
            "filename"
        )
    except (KeyError, ValueError, OSError):
        return None


def pending(settings: Settings, owner: str | None = None) -> list[tuple[Path, dict]]:
    """Uploads not yet ingested (no source id), optionally only `owner`'s."""
    out = []
    for d in sorted((settings.data_dir / "uploads").glob("*")):
        try:
            meta = _meta(d)
        except (KeyError, ValueError):
            continue
        if (
            _UID.fullmatch(d.name)
            and not meta.get("source_id")
            and (owner is None or meta.get("owner") == owner)
        ):
            out.append((d, meta))
    return out


def sweep_pending(settings: Settings, max_age_s: float = 3600) -> None:
    """Drop pending uploads older than `max_age_s` (they were never persisted)."""
    now = datetime.now(UTC)
    for d, meta in pending(settings):
        try:
            age = (now - datetime.fromisoformat(meta["created_at"])).total_seconds()
        except (KeyError, ValueError):
            age = max_age_s + 1
        if age > max_age_s:
            shutil.rmtree(d, ignore_errors=True)


def persist(settings: Settings, store, upload_id: str) -> None:
    """Copy an ingested upload (raw file, then meta.json) to the bucket; raises on store errors."""
    d = upload_dir(settings.data_dir, upload_id)
    meta, raw = _meta(d), _raw(d)
    base = _prefix(meta["owner"], upload_id)
    store.put(base + raw.name, raw)
    store.put_bytes(base + "meta.json", json.dumps(meta).encode())  # last: marks it complete


def forget(store, owner: str, upload_id: str) -> None:
    """Delete everything stored for one upload."""
    for key, _ in store.list(_prefix(owner, upload_id)):
        store.delete(key)


def is_persisted(store, owner: str, upload_id: str) -> bool:
    """True if the bucket holds a complete copy (meta.json) of the upload."""
    return any(k.endswith("/meta.json") for k, _ in store.list(_prefix(owner, upload_id)))


def stored_usage(store, owner: str, skip_upload: str = "") -> tuple[int, int]:
    """(bytes, upload count) in the bucket for `owner`, leaving out `skip_upload`."""
    size, ids = 0, set()
    for key, n in store.list(_prefix(owner)):
        parts = key.split("/")
        if len(parts) == 4 and parts[2] == skip_upload:
            continue
        size += n  # stray keys still count against the quota
        if len(parts) == 4 and parts[3] == "meta.json":
            ids.add(parts[2])
    return size, len(ids)


class _StoreFailed(Exception):
    pass


def _get(store, key: str, dest: Path) -> Path:
    try:
        return store.get(key, dest)
    except (OSError, httpx.HTTPError) as e:
        raise _StoreFailed from e


def hydrate(settings: Settings, store, owner: str) -> int:
    """Restore `owner`'s uploads from the bucket into data_dir (raw file, connector, ingest,
    catalog). Everything read back is validated; a bad or failing upload is skipped. Returns the
    number restored. Raises OSError if a bucket read failed (the rest are still restored)."""
    by_id: dict[str, dict[str, str]] = {}
    for key, _ in store.list(_prefix(owner)):
        parts = key.split("/")
        if len(parts) == 4 and parts[1] == owner and _UID.fullmatch(parts[2]):
            by_id.setdefault(parts[2], {})["meta" if parts[3] == "meta.json" else "raw"] = key
    done, store_failed = 0, False
    for uid, keys in sorted(by_id.items()):
        d = settings.data_dir / "uploads" / uid
        if "meta" not in keys or "raw" not in keys or (d / "meta.json").exists():
            continue
        suffix = keys["raw"].rsplit(".", 1)[-1].lower()
        sid = None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                meta = json.loads(_get(store, keys["meta"], Path(tmp) / "m").read_text())
                sid = meta.get("source_id")
                if (
                    meta.get("owner") != owner
                    or suffix not in SUFFIXES
                    or not (
                        isinstance(sid, str) and sid.startswith("up_") and _ID_RE.fullmatch(sid)
                    )
                    or not isinstance(meta.get("mapping"), dict)
                    or not isinstance(meta.get("geo_fixes"), dict)
                ):
                    continue
                other = settings.data_dir / "user_connectors" / sid / "manifest.yaml"
                if other.is_file() and Manifest.load(other).options.get("owner") != owner:
                    continue  # that id belongs to someone else: never overwrite
                geo_fixes = {str(k): str(v) for k, v in meta["geo_fixes"].items()}
                _check_mapping(meta["mapping"])
                d.mkdir(parents=True)
                _get(store, keys["raw"], d / f"raw.{suffix}")
                _atomic(d / "meta.json", json.dumps({
                    "filename": str(meta.get("filename", ""))[:200],
                    "created_at": str(meta.get("created_at", "")), "owner": owner,
                    "source_id": sid,
                }))  # fmt: skip
                write_connector(
                    settings, uid, meta["mapping"], geo_fixes, str(meta.get("name", ""))
                )
                ingest_upload(settings, sid)
                done += 1
        except Exception as e:  # noqa: BLE001 - one broken upload must not block the rest
            store_failed |= isinstance(e, _StoreFailed)  # transient: retry on the next request
            try:  # sid came from the bucket: only remove a connector this owner holds
                mine = settings.data_dir / "user_connectors" / str(sid) / "manifest.yaml"
                if sid and Manifest.load(mine).options.get("owner") == owner:
                    delete_upload(settings, sid)
            except Exception:  # noqa: BLE001, S110 - best effort; the raw folder goes below
                pass
            shutil.rmtree(d, ignore_errors=True)
    if store_failed:  # the caller must not mark this owner hydrated; restored ones are kept
        raise OSError("object store error during restore")
    return done
