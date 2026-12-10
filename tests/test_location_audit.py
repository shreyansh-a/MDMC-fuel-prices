"""Offline checks of src/location_audit.py: address matching, coordinate checks and verdicts.
No web request.

Usage:
    python -m pytest tests/test_location_audit.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import location_audit as la  # noqa: E402


def test_same_address_cases_found_by_hand():
    # Re-registrations with typing errors (stations 59251 and 53346)
    assert la.same_address("via enrico forti 2 34148", "via forti 2 34148")
    assert la.same_address("PALMANOVA SS 252 KM 37 SN 34076",
                           "Statale 252 di Palmanova, Km. 37+160, dir. Gorizia  34076")


def test_same_road_is_not_the_same_address():
    assert not la.same_address("Statale 56 di Gorizia, Km. 24, dir. GORIZIA - 34071",
                               "56 di Gorizia, Km. 21, ovest 34071")
    assert not la.same_address("Via Roma 1 33100", "Via Roma 12 33100")
    assert not la.same_address("Strada senza numero", "Strada senza numero")  # no number to compare


def _stations(rows):
    df = pd.DataFrame(rows, columns=["station_id", "address", "latitude_raw", "longitude_raw"])
    df["latitude"] = pd.to_numeric(df["latitude_raw"], errors="coerce")
    df["longitude"] = pd.to_numeric(df["longitude_raw"], errors="coerce")
    return df


def test_basic_checks():
    st = _stations([
        (1, "Via A 1", "46.061234", "13.231234"),   # fine
        (2, "Via B 2", "13.231234", "46.061234"),   # swapped
        (3, "Via C 3", "", ""),                      # missing
        (4, "Via D 4", "41.9", "12.5"),              # outside FVG (Rome), few decimals
        (5, "Via E 5", "46.061235", "13.231235"),   # same point as 1, another address
    ])
    r = la.basic_checks(st)
    assert r[0] == "same point as station 5 (another address)"
    assert r[1] == "latitude and longitude swapped"
    assert r[2] == "no coordinates"
    assert "outside the region" in r[3] and "few decimals" in r[3]


def _row(**kw):
    base = dict(basic="", map_match="none", map_m=np.nan, map_name="", map_lat=np.nan, map_lon=np.nan,
                map_brand_ok=None, town_ok=None, town_at_point="", municipality="UDINE", former_m=np.nan,
                former_ids=None, former_lat=np.nan, former_lon=np.nan, moved_m=np.nan)
    return base | kw


def test_verdicts():
    st = pd.DataFrame([
        _row(map_match="same ID", map_m=8),                                          # confirmed
        _row(map_match="nearest", map_m=12, map_brand_ok=True, map_name="Eni", town_ok=True),  # likely ok
        _row(),                                                                       # check: not mapped
        _row(town_ok=False, town_at_point="Castions di Strada"),                      # likely wrong
        _row(map_match="same ID", map_m=900, map_lat=46.1, map_lon=13.3),             # likely wrong + suggestion
        _row(map_match="former ID", map_m=203, former_ids="9331", former_m=201,       # re-registration typo:
             former_lat=45.618557, former_lon=13.818380, map_lat=45.61859, map_lon=13.81841),  # map and old record agree
        _row(map_match="nearest", map_m=17, map_brand_ok=True, town_ok=True, former_ids="61210",  # old record far
             former_m=2998, former_lat=46.05, former_lon=13.2),                         # but the map supports the point
        _row(town_ok=False, town_at_point="Castions di Strada", former_ids="34054", former_m=14782,  # 53346
             former_lat=45.896257, former_lon=13.411049),
    ])
    v = la.verdicts(st)
    assert v["verdict"].tolist() == ["confirmed", "likely ok", "check", "likely wrong", "likely wrong", "likely wrong",
                                     "likely ok", "likely wrong"]
    assert v.loc[4, "suggested_lat"] == 46.1 and "OpenStreetMap" in v.loc[4, "suggested_from"]
    assert v.loc[5, "suggested_from"] == "former MIMIT record 9331 (the map agrees)"
    assert v.loc[7, "suggested_lat"] == 45.896257


def test_last_finished_quarter():
    import datetime as dt

    assert la.last_finished_quarter(dt.date(2026, 12, 8)) == (2026, 3)
    assert la.last_finished_quarter(dt.date(2027, 2, 1)) == (2026, 4)
    assert la.last_finished_quarter(dt.date(2026, 4, 1)) == (2026, 1)



def test_registry_tables() -> None:
    """The database's station details become the stations (latest details) and the records."""
    reg = pd.DataFrame({"station_id": [1, 1, 2], "operator": "Op", "brand": ["Esso", "Esso", None],
                        "station_type": "Stradale", "station_name": "A", "address": ["Via 1", "Via 1", "Via 2"],
                        "municipality": "UDINE", "province": "UD", "latitude": [45.6, 45.61234, None],
                        "longitude": [13.2, 13.21234, None],
                        "first_day": pd.to_datetime(["2026-07-01", "2026-08-01", "2026-07-01"]).date,
                        "last_day": pd.to_datetime(["2026-07-31", "2026-09-30", "2026-09-30"]).date})
    st, hist = la.registry_tables(reg)
    assert st["station_id"].tolist() == [1, 2]
    assert st["latitude"].iat[0] == 45.61234 and st["latitude_raw"].iat[0] == "45.61234"
    assert st["latitude_raw"].iat[1] == "" and st["brand"].iat[1] == ""
    assert hist["registry_day"].tolist() == ["2026-07-01", "2026-07-01", "2026-08-01"]
    checked = la.check_stations(st, hist, offline=True)
    assert checked.columns.tolist() == la.OUTPUT_COLUMNS
    assert "no coordinates" in checked["reasons"].iat[1]


def test_lower_case_provinces(tmp_path) -> None:
    """Province codes in lower case find the registry files src/ingest.py saved in upper case,
    and name the location flags file in upper case."""
    for day in ("20260701", "20260801"):
        (tmp_path / f"anagrafica_impianti_attivi-{day}-GO_TS.csv").write_text(
            "idImpianto|Gestore|Bandiera|Tipo Impianto|Nome Impianto|Indirizzo|Comune|Provincia|Latitudine|Longitudine\n"
            "1|Op|Esso|Stradale|A|Via 1|TRIESTE|ts|45.6501|13.7702\n", encoding="latin-1")
    for provinces in (["ts", "go"], ["TS", "GO"]):
        assert [f.name for f in la._registry_files(provinces, tmp_path)] == [
            "anagrafica_impianti_attivi-20260701-GO_TS.csv", "anagrafica_impianti_attivi-20260801-GO_TS.csv"]
        st, day = la.quarter_stations(2026, 3, provinces, tmp_path)
        assert st["station_id"].tolist() == [1] and st["province"].tolist() == ["TS"]
        assert day.isoformat() == "2026-08-01"
    assert la.location_flags_path("2026Q3", ["ts", "go", "TS"], tmp_path).name == "station_locations-2026Q3-GO_TS.csv"
    result = la.audit(["ts", "go"], offline=True, for_quarter=(2026, 3), data_dir=tmp_path, out_dir=tmp_path / "out")
    assert result["station_id"].tolist() == [1]
    assert (tmp_path / "flags" / "station_locations-2026Q3-GO_TS.csv").exists()
