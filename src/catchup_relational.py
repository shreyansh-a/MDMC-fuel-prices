"""Catch up the relational database with the quarters MIMIT has archived since.

The daily load (src/daily_pipeline.py) adds one day from the live files, which
hold only the latest day: a day missed then, or the days of a quarter loaded
before its archive existed, are only in the quarterly archive, published some
weeks after the quarter ends. This script loads, for every archived quarter
from the first day in the database onwards that is not in archive_load yet:

1. the quarter's archives, sanified as in src/backfill_relational.py (work
   folder data/catchup_work/, deleted afterwards);
2. every day of the archive into the database: days loaded earlier from live
   files are replaced, missing days are added; a day the archive lacks keeps
   its live-file version;
3. the quarter's station performance, unless the database already has it
   (rated as in the backfill), and the days of the following quarter, loaded
   with an older quarter's run as a stand-in, are relinked to it;
4. an archive_load row, so the quarter is not loaded again.

A quarter whose archive is not published yet is left for a later run. Run it
once a day, before the daily pipeline, so that a new quarter's station
performance comes from the database:

    python src/catchup_relational.py && python src/daily_pipeline.py

The connection and schema are those of src/build_relational_db.py (--db,
$FUEL_PRICES_DATABASE_URL; --schema, fuel_prices_relational[_<scope>]). The
schema must exist: create it with src/backfill_relational.py.

Usage:
    python src/catchup_relational.py                      # FVG
    python src/catchup_relational.py --from 2026-04-01    # also quarters before the first day loaded
    python src/catchup_relational.py --provinces TS UD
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
from backfill_relational import _drop_parts, _prepare_work_dir, _quarter_parts, load_quarter, merge_qc, quarter_table
from build_fuel_db import (
    DATA_DIR,
    FVG_PROVINCES,
    ROME,
    Config,
    _quarter_days,
    build_quarter,
    download_corrections,
    index_corrections,
    load_fuel_map,
    quarters,
)
from build_relational_db import (
    DEFAULT_URL,
    SCHEMA_PREFIX,
    URL_ENV,
    RelationalDB,
    connect,
    schema_exists,
    schema_name,
    use_schema,
)
from daily_pipeline import FLAGS_DIR

log = logging.getLogger("catchup_relational")

WORK_SUBDIR = "catchup_work"


def pending_quarters(rdb: RelationalDB, start: dt.date | None = None) -> list[tuple[int, int]]:
    """Finished quarters from `start` (default: the first day loaded) not loaded from their archive."""
    if start is None:
        start = rdb.conn.execute("SELECT min(extraction_date) FROM daily_detail").fetchone()[0]
        if start is None:
            return []
    done = rdb.archived_quarters()
    today = dt.datetime.now(ROME).date()
    return [q for q in quarters(start, today) if station_flags.quarter_label(*q) not in done]


def catch_up(provinces: frozenset[str] | None, db: str | None, schema: str, data_dir: Path = DATA_DIR,
             flags_dir: Path = FLAGS_DIR, start: dt.date | None = None) -> list[str]:
    """Load the archived quarters missing from the schema; return the quarters loaded."""
    conn = connect(db)
    try:
        if not schema_exists(conn, schema):
            raise RuntimeError(f"schema {schema} does not exist: build it with src/backfill_relational.py")
        use_schema(conn, schema)
        rdb = RelationalDB(conn, Config(provinces).scope)
        todo = pending_quarters(rdb, start)
        if not todo:
            log.info("schema %s: every archived quarter is loaded", schema)
            return []
        log.info("schema %s: %d quarters not loaded from their archive: %s", schema, len(todo),
                 ", ".join(station_flags.quarter_label(*q) for q in todo))
        rdb.add_fuel_map(load_fuel_map())
        cfg = Config(provinces, data_dir / WORK_SUBDIR, keep_raw=False, force=True)
        _prepare_work_dir(cfg, data_dir)
        corrections = index_corrections(download_corrections(cfg))
        loaded = []
        for year, quarter in todo:
            label = station_flags.quarter_label(year, quarter)
            result = build_quarter(cfg, year, quarter, corrections)
            if result.endswith("not archived yet"):
                log.info("%s: not archived yet, left for a later run", label)
                continue
            rows = load_quarter(rdb, label, quarter_table(cfg, year, quarter), provinces, flags_dir,
                                archived=True)
            _drop_parts(cfg, _quarter_parts(cfg, _quarter_days(year, quarter)), f"{year}_{quarter}")
            log.info("%s -> schema %s: %d rows (%s)", label, schema, rows, result.split(": ", 1)[-1])
            loaded.append(label)
        if loaded:
            merge_qc(cfg)
        return loaded
    finally:
        conn.close()


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--from", dest="start", type=dt.date.fromisoformat, default=None,
                        help="first day to cover (default: the first day in the database)")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--flags-dir", type=Path, default=None,
                        help="station flags folder (default: <data-dir>/flags)")
    parser.add_argument("--db", default=None, metavar="URL",
                        help=f"PostgreSQL connection string (default: ${URL_ENV}, else {DEFAULT_URL})")
    parser.add_argument("--schema", default=None, help=f"schema to update (default: {SCHEMA_PREFIX}[_<scope>])")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    try:
        catch_up(provinces, args.db, args.schema or schema_name(provinces), args.data_dir,
                 args.flags_dir or args.data_dir / "flags", args.start)
    except (RuntimeError, OSError, ValueError, psycopg.Error, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
