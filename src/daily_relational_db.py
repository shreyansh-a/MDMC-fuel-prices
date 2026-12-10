"""Daily update of the relational database: load one extraction date.

Builds the day's clean price table with src/build_fuel_day.py (QC,
sanification, registry and fuel-name joins; written to data/fuel_prices_days/
as before) and loads it into the database of src/build_relational_db.py
(docs/fuel_prices_relational_metadata.yaml). A day already in the database is
replaced. Station details that changed open a new station_version.

The day is linked to the station performance of the quarter before its own:

1. the run already in the database, if any (unless --refresh-flags);
2. otherwise, if the database holds at least MIN_COVERAGE of that quarter's
   days, the flags are computed from those prices (source "database");
3. otherwise, if the database is kept up to date from the archives (it has
   archive_load rows: src/backfill_relational.py, src/catchup_relational.py),
   that quarter's archive is not loaded yet: the latest earlier run in the
   database stands in, and the catch-up relinks the day once the quarter is
   rated. No archive is downloaded for flags;
4. otherwise daily_pipeline.flags_for_day: the station_flags.py file in
   data/flags/, computed and saved if missing, or the latest earlier quarter
   on disk if that quarter's archive is not published yet.

With --refresh-flags, step 3 is skipped.

The run's location check (station_performance.location_flag, location_reasons)
is updated the same way, once a quarter: if data/flags/ has no
station_locations file for the run's quarter, src/location_audit.py checks
that quarter's stations, with their details from the database, against
OpenStreetMap (about 10 minutes, one request a second) and saves the file; the
run then takes its values. A failed check (e.g. OpenStreetMap unreachable)
does not stop the load and is tried again at the next one. FVG only: the
location check knows FVG's map. With --refresh-flags the check is redone.

The schema (fuel_prices_relational[_<scope>], or --schema) is created empty if it
does not exist. The connection is --db, else $FUEL_PRICES_DATABASE_URL, else
postgresql:///fuel_prices.

Usage:
    python src/daily_relational_db.py                        # latest published day, FVG
    python src/daily_relational_db.py --date 2026-11-15
    python src/daily_relational_db.py --from-file data/fuel_prices_days/fuel_prices-20261202.tsv
    python src/daily_relational_db.py --provinces TS UD
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

import psycopg
import requests

import station_flags
from build_fuel_day import build_day, latest_day
from build_fuel_db import DATA_DIR, Config, _quarter_of, load_fuel_map
from build_relational_db import (
    DEFAULT_URL,
    locations_path,
    SCHEMA_PREFIX,
    URL_ENV,
    RelationalDB,
    connect,
    create_schema,
    performance_from_table,
    read_flat,
    read_sql,
    schema_exists,
    schema_name,
    use_schema,
)
from daily_pipeline import FLAGS_DIR, flags_for_day, flags_path, previous_quarter
from ingest import FVG_PROVINCES

log = logging.getLogger("daily_relational_db")

MIN_COVERAGE = 0.8  # share of a quarter's days the database must hold to rate it from its prices
LOCATION_PROVINCES = frozenset(FVG_PROVINCES)  # the location check knows only FVG's map


def open_db(url: str | None, schema: str, scope: str) -> RelationalDB:
    """Connect to the schema, creating it (tables, views and fuel names) if missing."""
    conn = connect(url)
    if schema_exists(conn, schema):
        use_schema(conn, schema)
    else:
        create_schema(conn, schema)
        log.info("schema %s: created", schema)
    rdb = RelationalDB(conn, scope)
    rdb.add_fuel_map(load_fuel_map())
    return rdb


def _days_held(rdb: RelationalDB, year: int, quarter: int) -> tuple[int, int, str, str]:
    """(days in the database, days in the quarter, first day, last day) of a quarter."""
    days = station_flags.quarter_days(year, quarter)
    first, last = days[0].date().isoformat(), days[-1].date().isoformat()
    held = rdb.conn.execute("SELECT count(*) FROM daily_detail WHERE extraction_date BETWEEN %s AND %s",
                            (first, last)).fetchone()[0]
    return held, len(days), first, last


def run_for_day(rdb: RelationalDB, day: dt.date, provinces: frozenset[str] | None,
                data_dir: Path = DATA_DIR, flags_dir: Path = FLAGS_DIR,
                refresh: bool = False) -> int | None:
    """The performance_run to link to `day`'s prices, added to the database if needed,
    with its location check (update_locations)."""
    run = _performance_run(rdb, day, provinces, data_dir, flags_dir, refresh)
    if run is not None:
        update_locations(rdb, run, provinces, data_dir, flags_dir, refresh)
    return run


def update_locations(rdb: RelationalDB, run: int, provinces: frozenset[str] | None,
                     data_dir: Path = DATA_DIR, flags_dir: Path = FLAGS_DIR, refresh: bool = False,
                     check=None) -> int:
    """Give run `run` the location check of its quarter: check the quarter's stations (from
    the database) if data/flags/ has no station_locations file for it (or `refresh`), then
    copy the file's verdicts into station_performance. Return the rows changed.

    Never raises: a failed check is logged and tried again at the next load. `check` is
    location_audit.audit_registry (replaceable in tests).
    """
    if provinces != LOCATION_PROVINCES:
        return 0
    quarter = rdb.run_quarter(run)
    path = locations_path(quarter, provinces, flags_dir)
    if refresh or not path.exists():
        try:
            registry = rdb.quarter_registry(quarter)
            if registry.empty:
                log.warning("location check of %s: no station details in the database", quarter)
            else:
                if check is None:
                    from location_audit import audit_registry as check
                log.info("location check of %s: %d stations, checked against OpenStreetMap",
                         quarter, registry["station_id"].nunique())
                check(registry, quarter, provinces, flags_dir, Path(data_dir) / "location_audit")
        except Exception:  # noqa: BLE001 - the prices must still be loaded; retried at the next load
            log.exception("location check of %s failed; tried again at the next load", quarter)
    try:
        return rdb.link_locations(run, provinces, flags_dir)
    except Exception:  # noqa: BLE001 - e.g. a broken file: logged, the load goes on
        log.exception("location check of %s: cannot copy %s into the database", quarter, path.name)
        return 0


def _performance_run(rdb: RelationalDB, day: dt.date, provinces: frozenset[str] | None,
                     data_dir: Path = DATA_DIR, flags_dir: Path = FLAGS_DIR,
                     refresh: bool = False) -> int | None:
    """The performance_run to link to `day`'s prices, added to the database if needed."""
    year, quarter = previous_quarter(*_quarter_of(day))
    label = station_flags.quarter_label(year, quarter)
    run = rdb.run_id(label)
    if run is not None and not refresh:
        return run

    held, total, first, last = _days_held(rdb, year, quarter)
    if held >= MIN_COVERAGE * total:
        flat = read_sql(rdb.conn, "SELECT * FROM fuel_price_flat WHERE extraction_date BETWEEN %s AND %s",
                        (first, last))
        band = rdb.run_flags(station_flags.quarter_label(*previous_quarter(year, quarter)))
        log.info("rating %s from the %d of its %d days in the database", label, held, total)
        return rdb.add_run(label, performance_from_table(flat, band), "database", replace=refresh)

    if not refresh and rdb.archived_quarters():
        fallback = rdb.latest_run_before(label)
        log.warning("%s: not loaded from its archive yet (src/catchup_relational.py); %s", label,
                    f"using the run of {fallback[1]}" if fallback else "no run linked")
        return fallback[0] if fallback else None

    try:
        used, flags = flags_for_day(day, provinces, data_dir, flags_dir, refresh)
    except RuntimeError as e:  # no flags at all: keep the day, without a run
        fallback = rdb.latest_run_before(label)
        log.warning("%s; %s", e, f"using the run of {fallback[1]}" if fallback else "no run linked")
        return fallback[0] if fallback else None
    name = flags_path(int(used[:4]), int(used[5]), provinces, flags_dir).name
    return rdb.add_run(used, flags, f"file:{name}", replace=refresh)


def update_day(
    day: dt.date | None,
    provinces: frozenset[str] | None = frozenset(FVG_PROVINCES),
    data_dir: Path = DATA_DIR,
    flags_dir: Path = FLAGS_DIR,
    db: str | None = None,
    from_file: Path | None = None,
    refresh_flags: bool = False,
    schema: str | None = None,
) -> int:
    """Load one day into the database and return its number of price rows.

    With `from_file`, the day's flat table is read from that file (any file in
    the docs/db_sample.tsv format, e.g. data/fuel_prices_days/ or
    data/fuel_prices_flagged/) instead of being built; `day` then selects one
    date of the file and may be None if the file holds one date only. `db` is the
    connection string and `schema` defaults to schema_name(provinces).
    """
    cfg = Config(provinces, data_dir)
    if from_file is not None:
        table = read_flat(from_file)
        if day is not None:
            table = table[table["extraction_date"] == day.isoformat()]
        dates = table["extraction_date"].unique()
        if len(dates) != 1:
            raise ValueError(f"{from_file}: {len(dates)} extraction dates; choose one with --date")
        day = dt.date.fromisoformat(str(dates[0]))
    else:
        day = day or latest_day(data_dir)
        suffix = "" if provinces == frozenset(FVG_PROVINCES) else f"-{cfg.scope}"
        path = data_dir / "fuel_prices_days" / f"fuel_prices-{day:%Y%m%d}{suffix}.tsv"
        path.parent.mkdir(parents=True, exist_ok=True)
        build_day(cfg, day, path)
        table = read_flat(path)
        if table.empty:
            raise RuntimeError(f"{day}: no prices built")

    rdb = open_db(db, schema or schema_name(provinces), cfg.scope)
    try:
        run = run_for_day(rdb, day, provinces, data_dir, flags_dir, refresh_flags)
        rows = rdb.load_day(table, run)
        stations = table["station_id"].nunique()
        log.info("%s: %d rows, %d stations loaded (performance run %s)", day, rows, stations, run)
        return rows
    finally:
        rdb.conn.close()


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="extraction date YYYY-MM-DD (default: the latest published day)")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--db", default=None, metavar="URL",
                        help=f"PostgreSQL connection string (default: ${URL_ENV}, else {DEFAULT_URL})")
    parser.add_argument("--schema", default=None,
                        help=f"schema to load into (default: {SCHEMA_PREFIX}[_<scope>])")
    parser.add_argument("--flags-dir", type=Path, default=None,
                        help="station flags folder (default: <data-dir>/flags)")
    parser.add_argument("--from-file", type=Path, default=None,
                        help="load this flat table instead of building the day")
    parser.add_argument("--refresh-flags", action="store_true",
                        help="recompute the previous quarter's station performance")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    try:
        update_day(args.date, provinces, args.data_dir, args.flags_dir or args.data_dir / "flags",
                   args.db, args.from_file, args.refresh_flags, args.schema)
    except (RuntimeError, OSError, ValueError, psycopg.Error, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
