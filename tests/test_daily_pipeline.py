"""Offline checks of src/daily_pipeline.py: the flag join and the choice of the flags' quarter.

Usage:
    python -m pytest tests/test_daily_pipeline.py -v
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import daily_pipeline as dp  # noqa: E402

FVG = frozenset({"GO", "PN", "TS", "UD"})


def _flags(quarter: str, rows: dict[int, str]) -> pd.DataFrame:
    """A flags table as src/station_flags.py writes it, one station per flag."""
    df = pd.DataFrame({
        "idimpianto": list(rows),
        "quarter": quarter,
        "days": 90,
        "not_updated_share": 0.6,
        "implausible_share": 0.0,
        "median_age_days": 1.0,
        "flag": list(rows.values()),
    }).set_index("idimpianto")
    df["untrustworthy"] = df["flag"].isin(["not updated", "implausible", "both"])
    df["held_by_band"] = False
    return df


def test_add_station_flags() -> None:
    """Every price row gets its station's flag; unknown stations are 'absent'."""
    prices = pd.DataFrame({"station_id": ["1", "2", "2", "3"], "price": ["1.7"] * 4})
    out = dp.add_station_flags(prices, _flags("2026Q3", {1: "fine", 2: "not updated"}), "2026Q3")
    assert list(out.columns) == ["station_id", "price"] + dp.STATION_FLAG_COLUMNS
    assert out["station_flag"].tolist() == ["fine", "not updated", "not updated", "absent"]
    assert out["station_untrustworthy"].tolist() == ["0", "1", "1", "0"]
    assert out["station_not_updated_share"].tolist() == ["0.600"] * 3 + [""]
    assert set(out["station_flags_quarter"]) == {"2026Q3"}
    assert len(out) == len(prices)


def test_flags_roundtrip(tmp_path: Path) -> None:
    """read_flags reads back what station_flags writes (booleans included)."""
    path = dp.flags_path(2026, 3, FVG, tmp_path)
    assert path.name == "station_flags-2026Q3-GO_PN_TS_UD.csv"
    _flags("2026Q3", {1: "fine", 2: "both"}).to_csv(path)
    back = dp.read_flags(path)
    assert back["untrustworthy"].tolist() == [False, True]


def test_flags_for_day_uses_previous_quarter(tmp_path: Path) -> None:
    """A day of 2026 Q4 gets the flags of 2026 Q3, read from disk."""
    _flags("2026Q3", {1: "fine"}).to_csv(dp.flags_path(2026, 3, FVG, tmp_path))
    label, flags = dp.flags_for_day(dt.date(2026, 12, 2), FVG, tmp_path, tmp_path)
    assert label == "2026Q3"
    assert flags.index.tolist() == [1]


def test_flags_for_day_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Before the previous quarter is archived, the latest flags on disk are used."""
    def not_archived(*args, **kwargs):
        raise ValueError("not archived yet")

    monkeypatch.setattr(dp.station_flags, "flag_quarter", not_archived)
    for q in (2, 3):
        _flags(f"2026Q{q}", {q: "fine"}).to_csv(dp.flags_path(2026, q, FVG, tmp_path))
    _flags("2026Q1", {9: "fine"}).to_csv(dp.flags_path(2026, 1, frozenset({"TS"}), tmp_path))
    label, flags = dp.flags_for_day(dt.date(2027, 1, 5), FVG, tmp_path, tmp_path)  # wants 2026Q4
    assert label == "2026Q3"
    assert flags.index.tolist() == [3]


def test_flags_for_day_without_any_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no flags at all and none computable, the day is not built."""
    monkeypatch.setattr(dp.station_flags, "flag_quarter",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no files")))
    with pytest.raises(RuntimeError, match="no station flags"):
        dp.flags_for_day(dt.date(2027, 1, 5), FVG, tmp_path, tmp_path)
