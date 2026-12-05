"""Synthetic, offline tables for the upload column guesser."""

from statmesh.ingest.uploads import guess_mapping

LONG = [
    ["2020-01-01", "FRA", "GDP", "1,000.5"],
    ["2021-01-01", "DEU", "GDP", "2000"],
    ["2022-01-01", "ITA", "Pop", ".."],
    ["2023-01-01", "ESP", "Pop", "-5"],
]


def test_long_table():
    g = guess_mapping(["date", "iso3", "indicator", "value"], LONG)
    assert g["period"]["column"] == "date" and g["period"]["confidence"] == 1.0
    assert g["geo"]["column"] == "iso3" and g["geo"]["scheme"] == "iso3"
    assert g["geo"]["unmatched"] == []
    assert g["value"] == {"columns": ["value"], "confidence": 1.0, "melt": False}
    assert g["indicator"]["column"] == "indicator"
    assert not g["wide_years"] and not g["pii"]


def test_wide_numeric_melts():
    rows = [["2020", "FRA", "1", "2"], ["2021", "DEU", "3", "4"]]
    g = guess_mapping(["year", "country", "gdp", "pop"], rows)
    assert g["period"]["column"] == "year"
    assert g["value"]["columns"] == ["gdp", "pop"] and g["value"]["melt"]
    assert g["indicator"]["column"] is None


def test_years_as_columns():
    rows = [["FRA", "1", "2", "3"], ["DEU", "4", "5", "6"]]
    g = guess_mapping(["country", "1990", "1991", "1992"], rows)
    assert g["wide_years"]
    assert any("years as columns are not supported" in w for w in g["warnings"])


def test_ambiguous_dm_and_fallback_format():
    rows = [["01/02/2020", "FRA", "1"], ["03/04/2020", "DEU", "2"]]
    g = guess_mapping(["date", "iso3", "v"], rows)
    assert g["period"]["format"] == "%d/%m/%Y" and g["period"]["ambiguous_dm"]
    rows.append(["25/04/2020", "ITA", "3"])
    g = guess_mapping(["date", "iso3", "v"], rows)
    assert g["period"]["format"] == "%d/%m/%Y" and not g["period"]["ambiguous_dm"]


def test_country_names_with_unmatched():
    rows = [[n, "2020", "1"] for n in ["France", "Germany", "Italy", "Spain", "Narnia"]]
    g = guess_mapping(["country", "year", "v"], rows)
    assert g["geo"]["scheme"] == "name" and g["geo"]["column"] == "country"
    assert g["geo"]["unmatched"] == ["Narnia"] and g["geo"]["confidence"] == 0.8


def test_weak_geo_is_geo_not_indicator():
    # 75% matched (below the 0.8 bar): still the geo column, never the indicator
    names = ["France", "Germany", "Italy", "Narnia"]
    rows = [[n, y, "gdp", "1"] for n in names for y in ("2020", "2021")]
    g = guess_mapping(["Country", "year", "series", "v"], rows)
    assert g["geo"]["column"] == "Country" and g["geo"]["confidence"] == 0.75
    assert g["geo"]["unmatched"] == ["Narnia"]
    assert g["indicator"]["column"] == "series"
    assert any("75%" in w for w in g["warnings"])


def test_no_geo():
    rows = [["2020", "apple", "1"], ["2021", "pear", "2"], ["2022", "plum", "3"]]
    g = guess_mapping(["year", "fruit", "v"], rows)
    assert g["geo"]["column"] is None and g["geo"]["confidence"] == 0.0
    assert any("geo" in w for w in g["warnings"])


def test_pii():
    rows = [
        ["Ann Lee", "ann@example.com", "+44 7700 900123", "2020", "5"],
        ["Bob Roe", "bob@example.org", "+44 7700 900456", "2021", "6"],
    ]
    g = guess_mapping(["Name", "contact", "ph", "year", "v"], rows)
    got = {(p["column"], p["kind"], p["where"]) for p in g["pii"]}
    assert got == {
        ("Name", "name", "header"),
        ("contact", "email", "values"),
        ("ph", "phone", "values"),
    }
    assert g["value"]["columns"] == ["v"] and g["warnings"]


def test_common_misfires():
    # unit codes are valid ISO2 (MW = Malawi); codes and month numbers are not values;
    # a constant column (Source) is not the indicator when a varying one exists
    rows = [["Germany", "MW", str(2000 + i), str(i % 12 + 1), "17", ["gdp", "pop"][i % 2], "x", str(i)]
            for i in range(20)]  # fmt: skip
    g = guess_mapping(
        ["Country", "Unit", "Year", "Month", "Item Code", "Series", "Source", "V"], rows
    )
    assert g["geo"]["column"] == "Country" and g["geo"]["scheme"] == "name"
    assert g["value"]["columns"] == ["V"]
    assert g["indicator"]["column"] == "Series"


def test_us_dates_pick_best_format():
    rows = [[f"{m:02d}/{d:02d}/2020", "FRA", "1"] for m in (1, 2) for d in range(1, 13)]
    rows.append(["01/13/2020", "FRA", "1"])  # d/m fits 24/25 = 0.96, m/d fits all
    g = guess_mapping(["date", "iso3", "v"], rows)
    assert g["period"]["format"] == "%m/%d/%Y"
