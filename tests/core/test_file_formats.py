import io
import json
import logging
import zipfile
from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from statmesh.core.connector import load_connector
from statmesh.core.models import RawChunk
from statmesh.devtools.scaffold import scaffold
from statmesh.settings import Settings

ROWS = [("IND", "2020", "1"), ("BGD", "2021", "3")]
MAP = {"geo": "Country", "period": "Year", "value": "V", "indicator_id": "x"}


def _parquet() -> bytes:
    out = io.BytesIO()
    t = pa.table({"Country": ["IND", "BGD"], "Year": [2020, 2021], "V": [1.0, 3.0]})
    pq.write_table(t, out)
    return out.getvalue()


def _recs():
    return [{"Country": c, "Year": int(y), "V": int(v)} for c, y, v in ROWS]


BODIES = {  # id -> (file name, bytes, extra mapping)
    "csv": ("a.csv", b"Country;Year;V\nIND;2020;1\nBGD;2021;3\n", {"delimiter": ";"}),
    "tsv": ("a.tsv", b"Country\tYear\tV\nIND\t2020\t1\nBGD\t2021\t3\n", {}),
    "json": ("a.json", json.dumps(_recs()).encode(), {}),
    "jsonl": ("a.jsonl", "\n".join(map(json.dumps, _recs())).encode(), {}),
    "parquet": ("a.parquet", _parquet(), {}),
}


def _zip(name, data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(name, data)
    return out.getvalue()


def _conn(tmp_path, mapping):
    d = scaffold("c", "file", tmp_path)
    (d / "mapping.yaml").write_text(yaml.dump({"datasets": {"d": mapping}}))
    return load_connector("c", Settings(connectors_dir=tmp_path))


def _chunk(content, media):
    return RawChunk("c", "d", content, media, "u", {}, datetime.now(UTC))


def _run(c, name, body, fmt=None):
    from statmesh.core.generic.file import _FORMATS, _suffix

    media = "application/zip" if fmt == "zip" else _FORMATS[_suffix(name)]
    return c.normalize(_chunk(body, media)).to_pylist()


def _check(rows):
    assert [(r["geo"], r["value"], str(r["period_start"])) for r in rows] == [
        ("IND", 1.0, "2020-01-01"),
        ("BGD", 3.0, "2021-01-01"),
    ]


@pytest.mark.parametrize("kind", BODIES)
@pytest.mark.parametrize("zipped", [False, True])
def test_formats(tmp_path, kind, zipped):
    name, body, extra = BODIES[kind]
    c = _conn(tmp_path, {**MAP, **extra})
    if zipped:
        _check(_run(c, name, _zip(name, body), "zip"))
    else:
        _check(_run(c, name, body))
    assert c.last_report["rows_out"] == 2


def test_format_key_and_fetch_media(tmp_path):
    c = _conn(tmp_path, {**MAP, "format": "tab"})
    c.manifest.datasets["d"] = {"url": f"file://{tmp_path}/a.txt"}
    (tmp_path / "a.txt").write_bytes(BODIES["tsv"][1])
    from statmesh.core.models import FetchRequest

    (chunk,) = c.fetch(FetchRequest(dataset_id="d"), None)
    assert chunk.media_type == "text/tab-separated-values"
    _check(c.normalize(chunk).to_pylist())


@pytest.mark.parametrize("kind", ["csv", "json", "parquet"])
def test_cap_fires(tmp_path, kind):
    name, body, extra = BODIES[kind]
    c = _conn(tmp_path, {**MAP, **extra, "max_uncompressed_mb": 0})
    with pytest.raises(ValueError, match="refusing|unpacks"):
        _run(c, name, body)
    with pytest.raises(ValueError, match="refusing|unpacks"):
        _run(c, name, _zip(name, body), "zip")


def test_last_report(tmp_path, caplog):
    body = b"Country,Year,V\nIND,2020,1\nATLANTIS,2020,2\nIND,bad,3\nIND\n\nMUUU,2021,4\n"
    c = _conn(tmp_path, MAP)
    with caplog.at_level(logging.INFO):
        _run(c, "a.csv", body)
    r = c.last_report
    assert r["rows_in"] == 5 and r["rows_out"] == 3 and r["skipped"] == 2
    assert r["skip_reasons"] == {"unparseable_period": 1, "short_row": 1}
    assert r["unmapped"] == {"ATLANTIS": 1, "MUUU": 1}
    assert "skipped 2 rows" in caplog.text and "ATLANTIS=1" in caplog.text


def test_parquet_uncompressed_cap(tmp_path):
    out = io.BytesIO()  # ~16 MB of zeros compresses to a few KB
    pq.write_table(pa.table({"Country": ["IND"] * 2_000_000, "Year": [2020] * 2_000_000,
                             "V": [0.0] * 2_000_000}), out, compression="zstd")  # fmt: skip
    assert len(out.getvalue()) < 1 << 20
    c = _conn(tmp_path, {**MAP, "max_uncompressed_mb": 1})
    with pytest.raises(ValueError, match="unpacks"):
        _run(c, "a.parquet", out.getvalue())


def test_zip_default_member_prefers_csv(tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("meta.json", b'{"not": "records"}')
        z.writestr("a.csv", b"Country,Year,V\nIND,2020,1\nBGD,2021,3\n")
    _check(_run(_conn(tmp_path, MAP), "a.zip", out.getvalue(), "zip"))


def test_json_must_be_records(tmp_path):
    with pytest.raises(ValueError, match="array of objects"):
        _run(_conn(tmp_path, MAP), "a.json", b"[[1, 2], [3, 4]]")
