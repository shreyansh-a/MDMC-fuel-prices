"""Offline checks of src/ingest_history.py (reading old and new raw formats) and
src/location_check.py (the verdict rules). No download, no web request.

Usage:
    python -m pytest tests/test_history_and_locations.py -v
"""

from __future__ import annotations

import gzip
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import ingest_history as ih  # noqa: E402
import location_check as lc  # noqa: E402

OLD_PRICES = """idImpianto;descCarburante;prezzo;isSelf;dtComu
3463;Benzina;1.619;1;21/12/2014 15:01:56
3463;Blue Super;1.719;1;21/12/2014 15:01:56
""".splitlines()

NEW_PRICES = """Estrazione del 2026-07-01
idImpianto|descCarburante|prezzo|isSelf|dtComu
3898|Gasolio|2.306|0|01/07/2026 00:00:02
""".splitlines()


def test_rows_skip_preamble_and_header_in_both_formats():
    assert list(ih._rows(OLD_PRICES))[0] == ["3463", "Benzina", "1.619", "1", "21/12/2014 15:01:56"]
    assert list(ih._rows(NEW_PRICES)) == [["3898", "Gasolio", "2.306", "0", "01/07/2026 00:00:02"]]


def test_iso_time_reads_both_date_styles():
    assert ih._iso_time("21/12/2014 15:01:56") == "2014-12-21 15:01:56"
    assert ih._iso_time("2026-07-01 08:00:00") == "2026-07-01 08:00:00"
    assert ih._iso_time("garbage") == ""


def test_station_row_counts_place_from_the_end():
    # A ';' inside the name must not shift the town, province or coordinates
    fields = "11;GESTORE SRL;Q8;Altro;BAR; DA MARIO;VIA ROMA 1 34100;TRIESTE;ts;45.6;13.7".split(";")
    row = dict(zip(ih.STATION_COLUMNS, ih._station_row(fields)))
    assert row["brand"] == "Q8" and row["station_type"] == "Altro"
    assert row["municipality"] == "TRIESTE" and row["province"] == "TS"
    assert (row["latitude"], row["longitude"]) == ("45.6", "13.7")
    assert ih._station_row(["too", "short"]) is None


def test_load_history_joins_quarters(tmp_path):
    sfx = "-GO_PN_TS_UD"
    for q, price in (("2015Q1", "1.5"), ("2015Q2", "1.6")):
        (tmp_path / f"stations-{q}{sfx}.tsv").write_text(
            "registry_day\t" + "\t".join(ih.STATION_COLUMNS) + "\n"
            f"{q[:4]}-0{q[-1]}-01\t7\tEsso\tAltro\tX\tVia Y\tUDINE\tUD\t46.0\t13.2\n")
        with gzip.open(tmp_path / f"prices-{q}{sfx}.tsv.gz", "wt") as f:
            f.write("\t".join(ih.PRICE_COLUMNS) + "\n")
            f.write(f"{q[:4]}-0{q[-1]}-01\t7\tBenzina\t1\t{price}\t2015-01-01 08:00:00\n")
    prices, stations = ih.load_history(out_dir=tmp_path)
    assert len(prices) == 2 and prices["price"].tolist() == pytest.approx([1.5, 1.6])
    assert stations.loc[7, "first_seen"] == "2015-01-01" and stations.loc[7, "last_seen"] == "2015-02-01"


def test_brand_match():
    assert lc._brand_ok("Agip Eni", "Enilive", "")
    assert not lc._brand_ok("Agip Eni", "ESSO", "")
    assert lc._brand_ok("Pompe Bianche", "Distributore", "")  # no-logo: nothing to compare


def test_verdicts():
    assert lc._verdict("same ID", 8, True, True, "").startswith("confirmed")
    assert lc._verdict("same ID", 900, True, True, "").startswith("station is 900 m")
    assert lc._verdict("nearest", 13, True, True, "").startswith("a station of this brand")
    assert "ESSO" in lc._verdict("nearest", 96, True, False, "ESSO")
    assert lc._verdict("none", None, False, True, "").startswith("different town")


def test_check_locations_uses_cache(tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text('{"1@46.000000,13.000000": {"osm_match": "same ID", "osm_distance_m": 5, "osm_name": "Q8",'
                     ' "osm_brand": "Q8", "osm_url": "", "osm_town": "Udine"}}')
    df = pd.DataFrame({"station_id": [1], "lat": [46.0], "lon": [13.0], "municipality": ["UDINE"], "brand": ["Q8"]})
    out = lc.check_locations(df, cache=cache)  # no web request: the station is in the cache
    assert out.loc[0, "verdict"].startswith("confirmed")


def test_corrections_apply_only_where_the_registry_still_matches(tmp_path):
    import station_corrections as sc

    path = tmp_path / "fixes.csv"
    path.write_text(
        "station_id,field,registry_value,corrected_value,source,checked_on,note\n"
        "1,address,via enrico forti 2,Via Sergio Forti 2,maps,2026-12-09,\n"
        "1,latitude,45.618563,45.62,maps,2026-12-09,\n"
        "2,latitude,46.0,,pending,2026-12-09,\n"
        "3,address,old street,New street,maps,2026-12-09,\n")
    df = pd.DataFrame({"station_id": [1, 1, 2, 3], "address": ["VIA ENRICO FORTI 2"] * 2 + ["x", "moved since"],
                       "lat": [45.618563, 45.618563, 46.0, 45.0]})
    out = sc.apply_corrections(df, columns={"lat": "latitude"}, path=path, verbose=False)
    assert out["address"].tolist() == ["Via Sergio Forti 2", "Via Sergio Forti 2", "x", "moved since"]
    assert out["lat"].tolist() == [45.62, 45.62, 46.0, 45.0]  # pending row not applied
    assert sc.load_corrections(path)["status"].tolist() == ["ready", "ready", "pending", "ready"]
