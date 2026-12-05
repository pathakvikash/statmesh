"""Column guesser for an uploaded table (pure functions, run on a sample)."""

from __future__ import annotations

import re
from datetime import datetime

from statmesh.core.geo import to_geo
from statmesh.core.periods import parse_period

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
    best = (0.0, None)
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
            if f >= 0.8 and (f + 0.1 * hint) > best[0]:
                miss = sorted({v for v in vals if v not in ok})[:50]
                best = (f + 0.1 * hint, (name, scheme, f, miss))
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
