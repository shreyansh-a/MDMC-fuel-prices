"""Offline checks of src/ingest_history.py (reading old and new raw formats) and
src/location_check.py (the verdict rules). No download, no web request.

Usage:
    python -m pytest tests/test_history_and_locations.py -v
"""

from __future__ import annotations

import datetime as dt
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



def test_lower_case_provinces(tmp_path, monkeypatch):
    """Province codes in lower case give the same files as in upper case, and load back."""
    registry = ("idImpianto;Gestore;Bandiera;Tipo Impianto;Nome Impianto;Indirizzo;Comune;Provincia;Latitudine;Longitudine\n"
                "1;Op;Esso;Stradale;A;Via 1;TRIESTE;TS;45.6;13.7\n2;Op;Q8;Stradale;B;Via 2;MILANO;MI;45.4;9.1\n")
    prices = ("idImpianto;descCarburante;prezzo;isSelf;dtComu\n"
              "1;Benzina;1,600;1;01/01/2015 07:00:00\n2;Benzina;1,700;1;01/01/2015 07:00:00\n")
    monkeypatch.setattr(ih, "_stream_members", lambda dataset, year, quarter: iter(
        [(dt.date(2015, 1, 1), (registry if dataset.startswith("anagrafica") else prices).splitlines())]))
    stations_file = ih.fetch_stations(2015, 1, ["ts", "go"], tmp_path)
    prices_file = ih.fetch_prices(2015, 1, {"1"}, ["ts", "go"], tmp_path)
    assert stations_file.name == "stations-2015Q1-GO_TS.tsv"
    assert prices_file.name == "prices-2015Q1-GO_TS.tsv.gz"
    for provinces in (["ts", "go"], ["TS", "GO"]):
        loaded, stations = ih.load_history(provinces, tmp_path)
        assert loaded["station_id"].tolist() == [1] and loaded["price"].tolist() == pytest.approx([1.6])
        assert stations.index.tolist() == [1] and stations.loc[1, "province"] == "TS"
