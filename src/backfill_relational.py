"""Load the MIMIT history into the relational database, straight from the archives.

The same flow as the daily load, for many days at once and with no TSV file in
between: MIMIT archives -> QC and sanification with the current
docs/fuel_name_map.csv (src/build_fuel_db.py, `build_quarter`) -> relational
database (src/build_relational_db.py, `RelationalDB.load_day`).

For every archived quarter, in date order:

1. the two archives are downloaded and sanified into daily parts, in a work
   folder (data/backfill_work/), by up to --jobs quarters at the same time;
2. each day is loaded into the database (station versions open on the first
   day a detail changes);
3. a finished quarter is rated (performance_run, station_performance), from
   data/flags/station_flags-YYYYQN-<provinces>.csv if it exists, otherwise from
   the quarter's own prices; the following days are linked to that run;
4. the quarter is recorded in archive_load (src/catchup_relational.py skips it)
   and its parts and archives are deleted.

The days of the current quarter, not archived yet, come from the live files and
correction zips (`build_live`). Sanification reports (qc_files.tsv,
rejected_rows.tsv, unmapped_fuels.tsv) are written to
data/backfill_work/qc/<scope>/; fuel names missing from the map are also
logged as warnings.

The database is PostgreSQL (--db, else $FUEL_PRICES_DATABASE_URL, else
postgresql:///fuel_prices). The schema (--schema, else
fuel_prices_relational[_<scope>]) is written as <schema>_part and renamed when
complete. If the run is interrupted (Ctrl+C, a closed terminal, a crash, a
network outage), the next run resumes by itself from <schema>_part: the
quarters already loaded are skipped and a half-loaded quarter is reloaded (a day
already loaded is replaced). Ctrl+C or SIGTERM stops cleanly after the quarter
being loaded. An existing schema is replaced only with --force, which also
discards an interrupted run; to add one day, use src/daily_relational_db.py.

Usage:
    python src/backfill_relational.py                         # FVG, all dates
    python src/backfill_relational.py --jobs 3                # run it again to resume
    python src/backfill_relational.py --from 2022-10-01 --to 2022-12-31 --schema try --force
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import shutil
import signal
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd
import psycopg

import station_flags
from build_fuel_db import (
    DATA_DIR,
    FVG_PROVINCES,
    HEADER,
    OUT_COLUMNS,
    ROME,
    Config,
    _marker,
    _part_path,
    _quarter_days,
    _quarter_of,
    build_live,
    build_quarter,
    download_corrections,
    index_corrections,
    load_fuel_map,
    quarters,
    short_source,
)
from build_relational_db import (
    DEFAULT_URL,
    FLAT_COLUMNS,
    SCHEMA_PREFIX,
    URL_ENV,
    RelationalDB,
    _parse_label,
    analyze,
    connect,
    create_schema,
    drop_schema,
    publish_schema,
    quarter_flags,
    schema_exists,
    schema_name,
    use_schema,
)
from daily_pipeline import FLAGS_DIR, previous_quarter

log = logging.getLogger("backfill_relational")

WORK_SUBDIR = "backfill_work"


def read_part(path: Path) -> pd.DataFrame:
    """Read a daily part of src/build_fuel_db.py (gzip TSV without header) as a flat table."""
    try:
        df = pd.read_csv(path, sep="\t", header=None, names=[HEADER[c] for c in OUT_COLUMNS],
                         dtype=str, keep_default_na=False, quoting=3)
    except pd.errors.EmptyDataError:
        return pd.DataFrame(columns=FLAT_COLUMNS)
    for column in ("source_prices", "source_registry"):
        df[column] = df[column].map(short_source)
    return df[FLAT_COLUMNS]


def _prepare_work_dir(cfg: Config, data_dir: Path) -> None:
    """Copy the live files and correction zips already on disk into the work folder."""
    for sub in ("live", "corrections"):
        source, target = data_dir / "raw" / sub, cfg.raw_dir / sub
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            for path in source.iterdir():
                if path.is_file() and not (target / path.name).exists():
                    shutil.copy2(path, target / path.name)


def _quarter_parts(cfg: Config, days: list[dt.date]) -> list[Path]:
    return [p for p in (_part_path(cfg, d) for d in days) if p.exists()]


def _drop_parts(cfg: Config, parts: list[Path], unit: str) -> None:
    for part in parts:
        part.unlink(missing_ok=True)
    _marker(cfg, unit).unlink(missing_ok=True)


def quarter_table(cfg: Config, year: int, quarter: int, days: list[dt.date] | None = None) -> pd.DataFrame:
    """The sanified parts of a quarter's days (all of them by default) as one flat table."""
    parts = _quarter_parts(cfg, days if days is not None else _quarter_days(year, quarter))
    frames = [df for df in (read_part(p) for p in parts) if not df.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=FLAT_COLUMNS)


def load_quarter(rdb: RelationalDB, label: str, table: pd.DataFrame, provinces: frozenset[str] | None,
                 flags_dir: Path, archived: bool) -> int:
    """Load the days of one quarter's flat table, in date order; return the number of rows.

    Each day is linked to the latest run before the quarter. An `archived`
    quarter (its days from the archive) is also rated, unless a run of it is
    already stored, recorded in archive_load, and the days of the following
    quarter are relinked to its run.
    """
    run = rdb.latest_run_before(label)
    for _, day in table.groupby("extraction_date", sort=True):
        rdb.load_day(day, run[0] if run else None)
    if archived:
        prev_label = station_flags.quarter_label(*previous_quarter(*_parse_label(label)))
        own = rdb.run_id(label)
        if own is None and not table.empty:
            flags, source = quarter_flags(table, label, provinces, flags_dir, rdb.run_flags(prev_label))
            own = rdb.add_run(label, flags, source)
            rdb.link_locations(own, provinces, flags_dir)
        archive, live, missing = rdb.record_archive_load(label)
        log.info("%s: archive loaded (%d days from the archive, %d kept from live files, %d missing)",
                 label, archive, live, missing)
        if own is not None:
            rdb.relink_following(label, own)
    return len(table)


class Loader:
    """Loads sanified days into the database and rates the quarters that finish."""

    def __init__(self, url: str | None, schema: str, provinces: frozenset[str] | None,
                 flags_dir: Path, force: bool = False) -> None:
        self.final, self.provinces, self.flags_dir = schema, provinces, flags_dir
        self.tmp = schema + "_part"
        self.conn = connect(url)
        self.resumed = schema_exists(self.conn, self.tmp) and not force
        if self.resumed:
            use_schema(self.conn, self.tmp)
        else:
            drop_schema(self.conn, self.tmp)
            create_schema(self.conn, self.tmp)
        self.rdb = RelationalDB(self.conn, Config(provinces).scope)
        self.rdb.add_fuel_map(load_fuel_map())

    def complete(self, year: int, quarter: int) -> bool:
        """True if the quarter was fully loaded from its archive by an earlier run."""
        return station_flags.quarter_label(year, quarter) in self.rdb.archived_quarters()

    def load(self, year: int, quarter: int, table: pd.DataFrame, archived: bool) -> int:
        """Load one quarter's days (see load_quarter); rate it if `archived`."""
        return load_quarter(self.rdb, station_flags.quarter_label(year, quarter), table,
                            self.provinces, self.flags_dir, archived)

    def finish(self) -> None:
        """Seal the database: <schema>_part replaces the final schema."""
        analyze(self.conn)
        publish_schema(self.conn, self.tmp, self.final)
        self.conn.close()

    def suspend(self) -> None:
        """Close <schema>_part as it is: the next run resumes from it."""
        self.conn.close()


def merge_qc(cfg: Config) -> Path | None:
    """Join the per-unit QC parts into qc_files.tsv, rejected_rows.tsv and unmapped_fuels.tsv."""
    names = {"files": "qc_files.tsv", "rejected": "rejected_rows.tsv", "unmapped": "unmapped_fuels.tsv"}
    unmapped = None
    for kind, name in names.items():
        frames = [pd.read_csv(p, sep="\t", dtype=str, keep_default_na=False)
                  for p in sorted((cfg.qc_dir / "parts").glob(f"*.{kind}.tsv"))]
        frames = [f for f in frames if not f.empty]
        target = cfg.qc_dir / name
        if not frames:
            target.unlink(missing_ok=True)
            continue
        table = pd.concat(frames, ignore_index=True).sort_values("extraction_date", kind="stable")
        table.to_csv(target, sep="\t", index=False)
        if kind == "unmapped":
            unmapped = target
            names_seen = table["descCarburante"].value_counts()
            log.warning("fuel names missing from docs/fuel_name_map.csv: %s (rows listed in %s)",
                        ", ".join(f"{n!r} ({c})" for n, c in names_seen.items()), target)
    return unmapped


def backfill(provinces: frozenset[str] | None, db: str | None, schema: str, data_dir: Path,
             flags_dir: Path, start: dt.date, end: dt.date, jobs: int = 1, force: bool = False) -> int | None:
    """Build the schema from the archives and live files; resume an interrupted run.

    `db` is the PostgreSQL connection string. Return the number of price rows in
    the schema, or None if the run was stopped (the next run resumes it).
    """
    with connect(db) as conn:
        if schema_exists(conn, schema) and not force:
            raise FileExistsError(f"schema {schema} exists: use --force to rebuild it, "
                                  "or src/daily_relational_db.py to add days")
    cfg = Config(provinces, data_dir / WORK_SUBDIR, keep_raw=False, force=True)
    _prepare_work_dir(cfg, data_dir)
    corrections = index_corrections(download_corrections(cfg))
    loader = Loader(db, schema, provinces, flags_dir, force)
    archived = quarters(start, end)
    todo = [q for q in archived if not (loader.resumed and loader.complete(*q))]
    if loader.resumed:
        log.info("resuming %s: %d of %d quarters already loaded", loader.tmp, len(archived) - len(todo),
                 len(archived))
    log.info("scope %s: %d archived quarters to load into schema %s", cfg.scope, len(todo), schema)
    pending = {_quarter_of(dt.datetime.now(ROME).date())}

    stop = {"requested": False}

    def request_stop(signum: int, frame: object) -> None:
        if stop["requested"]:
            raise KeyboardInterrupt  # second request: leave now; the next run still resumes
        log.warning("stop requested: finishing the quarter being loaded, then the next run resumes "
                    "(repeat to leave at once)")
        stop["requested"] = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            futures = [(q, pool.submit(build_quarter, cfg, q[0], q[1], corrections)) for q in todo]
            for (year, quarter), future in futures:  # in date order, while later quarters build
                if stop["requested"]:
                    break
                result = future.result()
                if result.endswith("not archived yet"):
                    pending.add((year, quarter))
                    log.info(result)
                    continue
                unit = f"{year}_{quarter}"
                rows = loader.load(year, quarter, quarter_table(cfg, year, quarter), archived=True)
                _drop_parts(cfg, _quarter_parts(cfg, _quarter_days(year, quarter)), unit)
                log.info("%s -> database: %d rows (%s)", unit, rows, result.split(": ", 1)[-1])
            if stop["requested"]:
                for _, future in futures:
                    future.cancel()
        if stop["requested"]:
            loader.suspend()
            log.info("stopped: run the same command again to resume from %s", loader.tmp)
            return None

        for line in build_live(cfg, corrections, start, end, pending):
            log.info(line)
        live_parts: list[Path] = []
        for year, quarter in sorted(pending):
            days = [d for d in _quarter_days(year, quarter) if start <= d <= end]
            parts = _quarter_parts(cfg, days)
            if parts:
                live_parts += parts
                rows = loader.load(year, quarter, quarter_table(cfg, year, quarter, days), archived=False)
                log.info("%d_%d (not archived): %d days from live files and corrections, %d rows",
                         year, quarter, len(parts), rows)
        _drop_parts(cfg, live_parts, "live")
        merge_qc(cfg)
        total = loader.conn.execute("SELECT count(*) FROM fuel_price").fetchone()[0]
        loader.finish()
    except BaseException:
        loader.suspend()  # whatever went wrong, what is loaded stays and the next run resumes
        raise
    log.info("schema %s: %d price rows", schema, total)
    return total


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--from", dest="start", type=dt.date.fromisoformat,
                        default=dt.date(2015, 1, 1),
                        help="first extraction date to load")
    parser.add_argument("--to", dest="end", type=dt.date.fromisoformat, default=dt.date(2100, 1, 1),
                        help="last extraction date to load")
    parser.add_argument("--jobs", type=int, default=1, help="quarters downloaded and sanified at once")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--flags-dir", type=Path, default=FLAGS_DIR)
    parser.add_argument("--db", default=None, metavar="URL",
                        help=f"PostgreSQL connection string (default: ${URL_ENV}, else {DEFAULT_URL})")
    parser.add_argument("--schema", default=None,
                        help=f"schema to write (default: {SCHEMA_PREFIX}[_<scope>])")
    parser.add_argument("--force", action="store_true",
                        help="replace an existing database and discard an interrupted run")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    provinces = None if args.national else frozenset(args.provinces or FVG_PROVINCES)
    try:
        backfill(provinces, args.db, args.schema or schema_name(provinces), args.data_dir,
                 args.flags_dir, args.start, args.end, args.jobs, args.force)
    except (FileExistsError, psycopg.Error) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
