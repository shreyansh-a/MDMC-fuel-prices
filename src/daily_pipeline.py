"""Daily pipeline, step 1: the fuel prices of one day with the flags of their stations.

Joins the two branches of the pipeline, which run at different rates:

- quarterly: station flags (src/station_flags.py) of the last finished quarter.
  They are computed once, the first time a day of a new quarter is built, and
  kept in data/flags/station_flags-YYYYQN-<provinces>.csv. The band (a flag of
  the previous quarter stays until its share falls below 30%) uses the previous
  quarter's flags file when it is on disk, and computes it first otherwise.
- daily: the clean price table of the day (src/build_fuel_day.py: QC,
  sanification, registry and fuel-name joins), written to
  data/fuel_prices_days/ as before.

Step 2 loads the day into the relational database
(src/daily_relational_db.py, docs/relational_db.md): the PostgreSQL schema
fuel_prices_relational[_<scope>], created if missing. --no-db skips this step.

The flags of a day are those of the quarter before the day's quarter: the
latest finished one, whose archive MIMIT publishes some weeks after it ends.
With the database, they are its station performance of that quarter when it
has one (from the backfill or src/catchup_relational.py), so no archive is
downloaded again; otherwise they are chosen as in
daily_relational_db.run_for_day and stored there, and the flagged TSV and the
database always show the same flags. Without it (--no-db), they come from
data/flags/. Until the quarter is archived, the latest earlier flags are used,
and `station_flags_quarter` says which quarter the flags come from.

Outputs: data/fuel_prices_flagged/fuel_prices_flagged-YYYYMMDD[-<scope>].tsv,
the columns of docs/db_sample.tsv followed by STATION_FLAG_COLUMNS (described
in docs/daily_pipeline.md), and the day in the relational database.

Usage:
    python src/daily_pipeline.py                        # latest published day, FVG
    python src/daily_pipeline.py --date 2026-11-15
    python src/daily_pipeline.py --provinces TS UD
    python src/daily_pipeline.py --refresh-flags        # recompute the quarter's flags
    python src/daily_pipeline.py --no-db                # flagged TSV only
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import sys
from pathlib import Path

import pandas as pd
import psycopg
import requests

import station_flags
from build_fuel_day import build_day, latest_day
from build_fuel_db import DATA_DIR, Config, _quarter_of
from ingest import FVG_PROVINCES

log = logging.getLogger("daily_pipeline")

FLAGS_DIR = DATA_DIR / "flags"
OUT_SUBDIR = "fuel_prices_flagged"
ABSENT = "absent"  # station with no prices in the flags' quarter (e.g. opened since)
STATION_FLAG_COLUMNS = [
    "station_flag",
    "station_untrustworthy",
    "station_flag_held_by_band",
    "station_not_updated_share",
    "station_implausible_share",
    "station_flag_days",
    "station_flags_quarter",
]
FLAGS_FILE = re.compile(r"station_flags-(\d{4})Q([1-4])(-[A-Z_]+)?\.csv$")


# ---------------------------------------------------------------- quarterly: station flags


def previous_quarter(year: int, quarter: int) -> tuple[int, int]:
    """Return the quarter before (year, quarter)."""
    return (year, quarter - 1) if quarter > 1 else (year - 1, 4)


def flags_path(year: int, quarter: int, provinces: frozenset[str] | None,
               flags_dir: Path = FLAGS_DIR) -> Path:
    """Path of a quarter's flags file, named as src/station_flags.py names it."""
    label = station_flags.quarter_label(year, quarter)
    return flags_dir / f"station_flags-{label}{station_flags._suffix(provinces)}.csv"


def read_flags(path: Path) -> pd.DataFrame:
    """Read a flags file written by src/station_flags.py, indexed by idimpianto."""
    return pd.read_csv(path, index_col="idimpianto",
                       dtype={"flag": str, "quarter": str},
                       converters={"untrustworthy": _bool, "held_by_band": _bool})


def _bool(value: str) -> bool:
    return value.strip() == "True"


def ensure_flags(
    year: int,
    quarter: int,
    provinces: frozenset[str] | None,
    data_dir: Path = DATA_DIR,
    flags_dir: Path = FLAGS_DIR,
    refresh: bool = False,
    band_depth: int = 1,
) -> pd.DataFrame:
    """Return the flags of a finished quarter, computing and saving them if needed.

    With the previous quarter's flags (read from disk, or computed when
    `band_depth` > 0), the band applies; otherwise the flags are computed
    without it, as for the first quarter of a src/station_flags.py run.
    """
    path = flags_path(year, quarter, provinces, flags_dir)
    if path.exists() and not refresh:
        return read_flags(path)

    previous = None
    prev_path = flags_path(*previous_quarter(year, quarter), provinces, flags_dir)
    if prev_path.exists():
        previous = read_flags(prev_path)
    elif band_depth > 0:
        try:
            previous = ensure_flags(*previous_quarter(year, quarter), provinces, data_dir,
                                    flags_dir, band_depth=band_depth - 1)
        except (RuntimeError, ValueError) as e:
            log.warning("no flags for the quarter before %s (%s): computed without the band",
                        station_flags.quarter_label(year, quarter), e)

    log.info("computing station flags of %s", station_flags.quarter_label(year, quarter))
    prov = sorted(provinces) if provinces else None
    flags = station_flags.flag_quarter(year, quarter, prov, data_dir=data_dir, previous=previous)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags.to_csv(path)
    log.info("%s: %d stations, %d untrustworthy", path, len(flags), int(flags["untrustworthy"].sum()))
    return read_flags(path)


def latest_flags_on_disk(before: tuple[int, int], provinces: frozenset[str] | None,
                         flags_dir: Path = FLAGS_DIR) -> tuple[str, Path] | None:
    """Return (quarter label, path) of the latest flags file of a quarter before `before`."""
    suffix = station_flags._suffix(provinces)
    found = []
    for path in flags_dir.glob("station_flags-*.csv"):
        m = FLAGS_FILE.search(path.name)
        if m and (m.group(3) or "") == suffix and (int(m.group(1)), int(m.group(2))) < before:
            found.append(((int(m.group(1)), int(m.group(2))), path))
    if not found:
        return None
    (year, quarter), path = max(found)
    return station_flags.quarter_label(year, quarter), path


def flags_for_day(
    day: dt.date,
    provinces: frozenset[str] | None,
    data_dir: Path = DATA_DIR,
    flags_dir: Path = FLAGS_DIR,
    refresh: bool = False,
) -> tuple[str, pd.DataFrame]:
    """Return (quarter label, flags) to attach to the prices of `day`.

    The flags are those of the quarter before the day's quarter. If that
    quarter cannot be flagged yet (archive not published), the latest flags
    already on disk are used, with a warning.
    """
    target = previous_quarter(*_quarter_of(day))
    try:
        flags = ensure_flags(*target, provinces, data_dir, flags_dir, refresh)
        return station_flags.quarter_label(*target), flags
    except (RuntimeError, ValueError, requests.RequestException) as e:
        fallback = latest_flags_on_disk(target, provinces, flags_dir)
        if fallback is None:
            raise RuntimeError(f"no station flags for {station_flags.quarter_label(*target)} "
                               f"({e}) and none of an earlier quarter on disk") from e
        label, path = fallback
        log.warning("flags of %s not available (%s): using those of %s",
                    station_flags.quarter_label(*target), e, label)
        return label, read_flags(path)


# ---------------------------------------------------------------- daily: join


def add_station_flags(prices: pd.DataFrame, flags: pd.DataFrame, label: str) -> pd.DataFrame:
    """Append STATION_FLAG_COLUMNS to a day's price table (columns of docs/db_sample.tsv).

    `prices` is read as text (station_id a string); `flags` is indexed by
    idimpianto. Stations missing from `flags` get `station_flag` = "absent",
    `station_untrustworthy` = 0 and empty shares. Values are written as text:
    booleans as 0/1, shares with 3 decimals.
    """
    f = flags.copy()
    f.index = f.index.astype(str)
    cols = pd.DataFrame({
        "station_flag": f["flag"],
        "station_untrustworthy": f["untrustworthy"].astype(int).astype(str),
        "station_flag_held_by_band": f["held_by_band"].astype(int).astype(str),
        "station_not_updated_share": f["not_updated_share"].map("{:.3f}".format),
        "station_implausible_share": f["implausible_share"].map("{:.3f}".format),
        "station_flag_days": f["days"].astype(int).astype(str),
    }, index=f.index)
    out = prices.join(cols, on="station_id")
    missing = out["station_flag"].isna()
    out.loc[missing, "station_flag"] = ABSENT
    out.loc[missing, ["station_untrustworthy", "station_flag_held_by_band"]] = "0"
    out[STATION_FLAG_COLUMNS[:-1]] = out[STATION_FLAG_COLUMNS[:-1]].fillna("")
    out["station_flags_quarter"] = label
    return out[list(prices.columns) + STATION_FLAG_COLUMNS]


def _read_table(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, quoting=3)


def run_day(
    day: dt.date,
    provinces: frozenset[str] | None = frozenset(FVG_PROVINCES),
    data_dir: Path = DATA_DIR,
    flags_dir: Path = FLAGS_DIR,
    refresh_flags: bool = False,
    db: str | None = None,
    load_db: bool = True,
    schema: str | None = None,
) -> Path:
    """Build the day's price table, attach the station flags and return the output path.

    With `load_db`, the flags are the database's station performance
    (daily_relational_db.run_for_day) and the day is loaded into it: `db` is the
    PostgreSQL connection string (default: $FUEL_PRICES_DATABASE_URL) and `schema`
    the schema (default: fuel_prices_relational[_<scope>]). Otherwise they come
    from data/flags/ (flags_for_day).
    """
    cfg = Config(provinces, data_dir)
    if not load_db:
        label, flags = flags_for_day(day, provinces, data_dir, flags_dir, refresh_flags)
        return _write_day(cfg, day, label, flags)[0]

    # imported here: the relational modules import this one
    from build_relational_db import schema_name
    from daily_relational_db import open_db, run_for_day
    rdb = open_db(db, schema or schema_name(provinces), cfg.scope)
    try:
        run = run_for_day(rdb, day, provinces, data_dir, flags_dir, refresh_flags)
        if run is None:
            raise RuntimeError(f"{day}: no station flags in the database or in {flags_dir}")
        label, flags = rdb.run_table(run)
        dest, prices = _write_day(cfg, day, label, flags)
        if prices.empty:
            log.warning("%s: no prices, relational database not updated", day)
        else:
            rows = rdb.load_day(prices, run)
            log.info("%s: %d rows loaded into schema %s (station performance of %s)",
                     day, rows, schema or schema_name(provinces), label)
        return dest
    finally:
        rdb.conn.close()


def _write_day(cfg: Config, day: dt.date, label: str, flags: pd.DataFrame) -> tuple[Path, pd.DataFrame]:
    """Build the day's price table, write it with the flags of `label`; return (path, prices)."""
    suffix = "" if cfg.provinces == frozenset(FVG_PROVINCES) else f"-{cfg.scope}"

    day_table = cfg.data_dir / "fuel_prices_days" / f"fuel_prices-{day:%Y%m%d}{suffix}.tsv"
    day_table.parent.mkdir(parents=True, exist_ok=True)
    build_day(cfg, day, day_table)

    prices = _read_table(day_table)
    out = add_station_flags(prices, flags, label)
    dest = cfg.data_dir / OUT_SUBDIR / f"fuel_prices_flagged-{day:%Y%m%d}{suffix}.tsv"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    out.to_csv(tmp, sep="\t", index=False, quoting=3, lineterminator="\n")
    tmp.replace(dest)

    counts = out.drop_duplicates("station_id")["station_flag"].value_counts()
    log.info("%s: %d rows, %d stations (flags of %s: %s)", dest, len(out), out["station_id"].nunique(),
             label, ", ".join(f"{k} {v}" for k, v in counts.items()))
    return dest, prices


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="extraction date YYYY-MM-DD (default: the latest published day)")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true",
                       help="every station in Italy (flags need the national quarter files)")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--flags-dir", type=Path, default=None,
                        help="station flags folder (default: <data-dir>/flags)")
    parser.add_argument("--refresh-flags", action="store_true",
                        help="recompute the flags of the day's previous quarter even if saved")
    parser.add_argument("--db", default=None, metavar="URL",
                        help="PostgreSQL connection string of the relational database "
                             "(default: $FUEL_PRICES_DATABASE_URL, else postgresql:///fuel_prices)")
    parser.add_argument("--schema", default=None,
                        help="schema of the relational database (default: fuel_prices_relational[_<scope>])")
    parser.add_argument("--no-db", action="store_true",
                        help="do not load the day into the relational database")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    try:
        day = args.date or latest_day(args.data_dir)
        run_day(day, provinces, args.data_dir, args.flags_dir or args.data_dir / "flags",
                args.refresh_flags, args.db, not args.no_db, args.schema)
    except (RuntimeError, OSError, ValueError, psycopg.Error, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
