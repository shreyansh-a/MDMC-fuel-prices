"""Offline checks of the location_flag column of src/station_flags.py (no download).

Usage:
    python -m pytest tests/test_station_flags_location.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import station_flags as sf  # noqa: E402

FVG = ("GO", "PN", "TS", "UD")


def _scores():
    return pd.DataFrame({"quarter": "2026Q3", "flag": ["fine", "implausible", "fine"],
                         "untrustworthy": [False, True, False]},
                        index=pd.Index([1, 2, 3], name="idimpianto"))


def test_location_flag_read_from_the_audit_file(tmp_path):
    (tmp_path / "station_locations-2026Q3-GO_PN_TS_UD.csv").write_text(
        "idimpianto,location_flag,location_reasons,quarter\n"
        "1,confirmed,on the map under its ID (8 m),2026Q3\n"
        "2,likely wrong,point is in Udine,2026Q3\n")
    out = sf.add_location_flags(_scores(), 2026, 3, FVG, locations_dir=tmp_path)
    assert out["location_flag"].tolist() == ["confirmed", "likely wrong", sf.NOT_CHECKED]  # 3 not in the file
    assert list(out.columns)[-1] == "location_flag"  # appended: existing columns keep their places
    assert out["flag"].tolist() == ["fine", "implausible", "fine"]  # price flags unchanged


def test_location_flag_without_audit_file(tmp_path):
    out = sf.add_location_flags(_scores(), 2026, 3, FVG, locations_dir=tmp_path)
    assert (out["location_flag"] == sf.NOT_CHECKED).all()


def test_other_provinces_do_not_read_the_fvg_file(tmp_path):
    (tmp_path / "station_locations-2026Q3-GO_PN_TS_UD.csv").write_text(
        "idimpianto,location_flag,location_reasons,quarter\n1,confirmed,,2026Q3\n")
    out = sf.add_location_flags(_scores(), 2026, 3, ("TS",), locations_dir=tmp_path)
    assert (out["location_flag"] == sf.NOT_CHECKED).all()
