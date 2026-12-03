"""Check src/build_fuel_day.py against the database built by src/build_fuel_db.py.

For one day of every format era and source, the single-day script must give
exactly the rows of that day in data/fuel_prices_database/. The days are
fetched from MIMIT (quarterly archives streamed up to the day, correction
zips, saved live files), three at a time, before the comparisons run.

Needs network access and the database built (tests are skipped without it).

Usage:
    python -m pytest tests/test_one_day.py -v
"""

from __future__ import annotations

import datetime as dt
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from build_fuel_day import build_day  # noqa: E402
from build_fuel_db import DATA_DIR, HEADER, Config, _quarter_of  # noqa: E402
from ingest import FVG_PROVINCES  # noqa: E402

DATABASE = DATA_DIR / "fuel_prices_database"
KEY = ["extraction_date", "station_id", "fuel_name", "self_service"]
DAYS = {  # day: (case, source of the prices)
    "2015-01-20": ("no preamble line, 'Id impianto' header", "archive"),
    "2015-08-01": ("preamble back, 'Id impianto' header", "archive"),
    "2019-05-15": ("';' era, plain", "archive"),
    "2023-08-10": ("';' era, HTML entities", "archive"),
    "2022-12-21": ("correction zip, Dec 2022, ISO dtComu", "correction"),
    "2025-01-11": ("correction zip rev4, day missing from the archive", "correction"),
    "2026-01-15": ("2026 Q1 archive re-exported with '|'", "archive"),
    "2026-08-20": ("'|' era, gestori.prezzibenzina.it artifact", "archive"),
    "2026-12-02": ("live file (saved)", "live"),
    "2020-06-23": ("115 repeated 'Estrazione del' lines before the header", "archive"),
    "2021-02-22": ("stub file, usable copy later in the archive", "archive"),
}


def _read(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, quoting=3)


def _database_day(day: str) -> pd.DataFrame:
    year, quarter = _quarter_of(dt.date.fromisoformat(day))
    df = _read(DATABASE / f"fuel_prices_{year}_Q{quarter}.tsv")
    return df[df["extraction_date"] == day]


def _build(day: str, folder: Path) -> Path | Exception:
    dest = folder / f"fuel_prices-{day.replace('-', '')}.tsv"
    try:
        build_day(Config(frozenset(FVG_PROVINCES), DATA_DIR), dt.date.fromisoformat(day), dest)
    except Exception as e:  # reported by the test of that day
        return e
    return dest


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path | Exception]:
    """Build every test day with the single-day script, three days at a time."""
    if not any(DATABASE.glob("fuel_prices_*.tsv")):
        pytest.skip(f"no database in {DATABASE}: run src/build_fuel_db.py first")
    folder = tmp_path_factory.mktemp("days")
    with ThreadPoolExecutor(3) as pool:
        return dict(zip(DAYS, pool.map(lambda d: _build(d, folder), DAYS), strict=True))


@pytest.mark.parametrize("day", DAYS, ids=[f"{d} {case}" for d, (case, _) in DAYS.items()])
def test_day_matches_database(built: dict[str, Path | Exception], day: str) -> None:
    """The single-day output equals the database rows of that day."""
    result = built[day]
    if isinstance(result, Exception):
        raise result
    one_day = _read(result)
    expected = _database_day(day)
    assert list(one_day.columns) == list(HEADER.values())
    assert len(one_day) > 1000, "an FVG day has ~2000 rows"
    assert set(one_day["source_prices"].str.split(":").str[0]) == {DAYS[day][1]}
    assert not one_day.duplicated(KEY).any()
    pd.testing.assert_frame_equal(one_day.sort_values(KEY).reset_index(drop=True),
                                  expected.sort_values(KEY).reset_index(drop=True))
