"""Convert the full fuel price table into the relational database.

Reads the quarter files written by src/build_fuel_db.py
(data/fuel_prices_database[-<scope>]/fuel_prices_YYYY_QN.tsv, columns of
docs/db_sample.tsv) and writes them to PostgreSQL, in one schema (namespace) per
scope, with the tables and views of docs/fuel_prices_relational_metadata.yaml,
the schema contract:

- reference tables: fuel_standard and qc_flag (rows read from the schema),
  fuel_name (docs/fuel_name_map.csv plus any unmapped name in the data);
- per day, in date order: daily_detail, station, station_version (a new
  version whenever a tracked detail changes), station_day, fuel_price and the
  stored quality flags (station_day_qc_flag, fuel_price_qc_flag). Flags that
  can be recomputed are not stored: the view price_qc_flag_all derives them;
- per quarter loaded from its archive: archive_load (src/backfill_relational.py
  and src/catchup_relational.py; the daily load never writes it);
- per finished quarter: performance_run and station_performance. The flags are
  read from data/flags/station_flags-YYYYQN-<provinces>.csv when that file
  exists, otherwise computed from the table's own prices with the checks of
  src/station_flags.py (band included, chained quarter to quarter). A day uses
  the run of the quarter before its own (the latest earlier one if missing).
  The location check of the quarter (location_flag, location_reasons) comes
  from data/flags/station_locations-YYYYQN-<provinces>.csv: written by
  `python src/location_audit.py --for-quarter YYYYQN`, or, for the run a day
  is linked to, by the daily load itself (src/daily_relational_db.py, from the
  quarter's station details in the database); empty without it.

The view fuel_price_flat rebuilds the flat table (docs/fuel_prices_flagged_metadata.yaml).

Connection: --db, else the environment variable FUEL_PRICES_DATABASE_URL,
else postgresql:///fuel_prices (local server, current user). Schema: --schema,
else fuel_prices_relational for FVG and fuel_prices_relational_<scope> for other
scopes (e.g. fuel_prices_relational_ts_ud).

The schema is written as <schema>_part and renamed when complete, in one
transaction. An existing schema is replaced only with --force; to add days, use
src/daily_relational_db.py.

Usage:
    python src/build_relational_db.py                          # FVG
    python src/build_relational_db.py --provinces TS UD
    python src/build_relational_db.py --input data/fuel_prices_database.tsv
    python src/build_relational_db.py --db postgresql://user@host/fuel --schema try --force
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import psycopg
import yaml
from psycopg import sql

import station_flags
from build_fuel_db import (
    DATA_DIR,
    ITALY_BBOX,
    PRICE_RANGE,
    ROME,
    STALE,
    Config,
    _quarter_days,
    _quarter_of,
    load_fuel_map,
)
from daily_pipeline import FLAGS_DIR, flags_path, previous_quarter, read_flags
from ingest import FVG_PROVINCES

log = logging.getLogger("build_relational_db")

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "docs" / "fuel_prices_relational_metadata.yaml"
QUARTER_FILE = re.compile(r"fuel_prices_(\d{4})_Q([1-4])\.tsv$")
TRACKED = ["operator", "brand", "station_type", "station_name", "address",
           "municipality", "province", "latitude", "longitude"]
FLAT_COLUMNS = [  # docs/db_sample.tsv; extra columns (e.g. station_*) are ignored
    "extraction_date", "station_id", "fuel_name", "fuel_class", "fuel_standard_name", "price",
    "self_service", "price_reported_at", *TRACKED, "registry_date", "source_prices",
    "source_registry", "qc_flags",
]
URL_ENV = "FUEL_PRICES_DATABASE_URL"
DEFAULT_URL = "postgresql:///fuel_prices"
SCHEMA_PREFIX = "fuel_prices_relational"
RESERVED_SCHEMAS = re.compile(r"^(public|information_schema|pg_.*)$")
PERFORMANCE_COLUMNS = ["flag", "untrustworthy", "held_by_band", "days", "not_updated_share",
                       "implausible_share", "median_age_days"]
# verdicts of src/location_audit.py (station_performance.location_flag); empty = not checked
LOCATION_FLAGS = ("confirmed", "likely ok", "check", "likely wrong")

DDL = """
CREATE TABLE fuel_standard (
    fuel_standard_name  TEXT NOT NULL PRIMARY KEY,
    fuel_class          TEXT NOT NULL CHECK (fuel_class IN ('petrol', 'diesel', 'lpg', 'natural_gas')),
    unit                TEXT NOT NULL CHECK (unit IN ('EUR/l', 'EUR/kg')),
    description_it      TEXT NOT NULL,
    description_en      TEXT NOT NULL
);
CREATE TABLE fuel_name (
    fuel_name           TEXT NOT NULL PRIMARY KEY,
    fuel_standard_name  TEXT REFERENCES fuel_standard (fuel_standard_name)
);
CREATE TABLE qc_flag (
    qc_flag             TEXT NOT NULL PRIMARY KEY,
    level               TEXT NOT NULL CHECK (level IN ('price', 'station_day')),
    storage             TEXT NOT NULL CHECK (storage IN ('stored', 'derived')),
    rule                TEXT,
    description_en      TEXT NOT NULL
);
CREATE TABLE performance_run (
    performance_run_id  INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    quarter             TEXT NOT NULL,
    scope               TEXT NOT NULL,
    stale_days          DOUBLE PRECISION NOT NULL,
    plausible_min       NUMERIC(6,3) NOT NULL,
    plausible_max       NUMERIC(6,3) NOT NULL,
    far_from_peers      NUMERIC(4,3) NOT NULL,
    min_peers           INTEGER NOT NULL,
    regular             NUMERIC(4,3) NOT NULL,
    clear_below         NUMERIC(4,3) NOT NULL,
    min_days            INTEGER NOT NULL,
    motorway_peers      INTEGER NOT NULL,
    source              TEXT NOT NULL,
    computed_at         TIMESTAMP NOT NULL,
    UNIQUE (quarter, scope)
);
CREATE TABLE daily_detail (
    extraction_date     DATE NOT NULL PRIMARY KEY,
    quarter             TEXT NOT NULL,
    performance_run_id  INTEGER REFERENCES performance_run (performance_run_id),
    scope               TEXT NOT NULL,
    source_prices       TEXT NOT NULL,
    source_registry     TEXT,
    price_rows          INTEGER NOT NULL,
    loaded_at           TIMESTAMP NOT NULL
);
CREATE TABLE archive_load (
    quarter             TEXT NOT NULL PRIMARY KEY,
    scope               TEXT NOT NULL,
    archive_days        INTEGER NOT NULL,
    live_days           INTEGER NOT NULL,
    missing_days        INTEGER NOT NULL,
    loaded_at           TIMESTAMP NOT NULL
);
CREATE TABLE station (
    station_id          INTEGER NOT NULL PRIMARY KEY,
    first_seen_date     DATE,
    last_seen_date      DATE
);
CREATE TABLE station_version (
    station_version_id  INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    station_id          INTEGER NOT NULL REFERENCES station (station_id),
    version_number      INTEGER NOT NULL CHECK (version_number >= 1),
    valid_from          DATE NOT NULL,
    valid_to            DATE CHECK (valid_to IS NULL OR valid_to > valid_from),
    operator            TEXT,
    brand               TEXT,
    station_type        TEXT,
    station_name        TEXT,
    address             TEXT,
    municipality        TEXT,
    province            TEXT,
    latitude            DOUBLE PRECISION,
    longitude           DOUBLE PRECISION,
    source_registry     TEXT NOT NULL,
    UNIQUE (station_id, version_number),
    UNIQUE (station_id, valid_from)
);
CREATE UNIQUE INDEX station_version_current ON station_version (station_id) WHERE valid_to IS NULL;
CREATE TABLE station_performance (
    performance_run_id  INTEGER NOT NULL REFERENCES performance_run (performance_run_id),
    station_id          INTEGER NOT NULL REFERENCES station (station_id),
    flag                TEXT NOT NULL
                        CHECK (flag IN ('fine', 'not updated', 'implausible', 'both', 'too few days')),
    untrustworthy       INTEGER NOT NULL CHECK (untrustworthy IN (0, 1)),
    held_by_band        INTEGER NOT NULL CHECK (held_by_band IN (0, 1)),
    days                INTEGER NOT NULL,
    not_updated_share   NUMERIC(4,3) NOT NULL,
    implausible_share   NUMERIC(4,3) NOT NULL,
    median_age_days     DOUBLE PRECISION,
    location_flag       TEXT CHECK (location_flag IN ('confirmed', 'likely ok', 'check', 'likely wrong')),
    location_reasons    TEXT,
    PRIMARY KEY (performance_run_id, station_id)
);
CREATE TABLE station_day (
    extraction_date     DATE NOT NULL REFERENCES daily_detail (extraction_date) ON DELETE CASCADE,
    station_id          INTEGER NOT NULL REFERENCES station (station_id),
    station_version_id  INTEGER REFERENCES station_version (station_version_id)
                        DEFERRABLE INITIALLY DEFERRED,
    registry_date       DATE,
    PRIMARY KEY (extraction_date, station_id),
    CHECK ((station_version_id IS NULL) = (registry_date IS NULL))
);
CREATE INDEX station_day_station ON station_day (station_id, extraction_date);
CREATE TABLE station_day_qc_flag (
    extraction_date     DATE NOT NULL,
    station_id          INTEGER NOT NULL,
    qc_flag             TEXT NOT NULL REFERENCES qc_flag (qc_flag),
    PRIMARY KEY (extraction_date, station_id, qc_flag),
    FOREIGN KEY (extraction_date, station_id)
        REFERENCES station_day (extraction_date, station_id) ON DELETE CASCADE
);
CREATE TABLE fuel_price (
    extraction_date     DATE NOT NULL,
    station_id          INTEGER NOT NULL,
    fuel_name           TEXT NOT NULL REFERENCES fuel_name (fuel_name),
    self_service        INTEGER NOT NULL CHECK (self_service IN (0, 1)),
    price               NUMERIC(6,3) NOT NULL,
    price_reported_at   TIMESTAMP,
    PRIMARY KEY (extraction_date, station_id, fuel_name, self_service),
    FOREIGN KEY (extraction_date, station_id)
        REFERENCES station_day (extraction_date, station_id) ON DELETE CASCADE
);
CREATE INDEX fuel_price_fuel ON fuel_price (fuel_name, extraction_date);
CREATE TABLE fuel_price_qc_flag (
    extraction_date     DATE NOT NULL,
    station_id          INTEGER NOT NULL,
    fuel_name           TEXT NOT NULL,
    self_service        INTEGER NOT NULL,
    qc_flag             TEXT NOT NULL REFERENCES qc_flag (qc_flag),
    PRIMARY KEY (extraction_date, station_id, fuel_name, self_service, qc_flag),
    FOREIGN KEY (extraction_date, station_id, fuel_name, self_service)
        REFERENCES fuel_price (extraction_date, station_id, fuel_name, self_service) ON DELETE CASCADE
);
"""

_KEY = "fp.extraction_date, fp.station_id, fp.fuel_name, fp.self_service"
_STATION = """fuel_price fp
    JOIN station_day sd ON sd.extraction_date = fp.extraction_date AND sd.station_id = fp.station_id
    LEFT JOIN station_version sv ON sv.station_version_id = sd.station_version_id"""
_HAS = """EXISTS (SELECT 1 FROM {table} x WHERE x.extraction_date = fp.extraction_date
    AND x.station_id = fp.station_id{more} AND x.qc_flag = '{flag}')"""
_PRICE_HAS = _HAS.format(table="fuel_price_qc_flag", flag="{flag}",
                         more=" AND x.fuel_name = fp.fuel_name AND x.self_service = fp.self_service")
_STATION_HAS = _HAS.format(table="station_day_qc_flag", flag="{flag}", more="")
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = ITALY_BBOX

_VIEWS = f"""
CREATE VIEW current_station_version AS
SELECT * FROM station_version WHERE valid_to IS NULL;

CREATE VIEW price_qc_flag_all AS
SELECT extraction_date, station_id, fuel_name, self_service, qc_flag FROM fuel_price_qc_flag
UNION ALL
SELECT {_KEY}, sf.qc_flag FROM fuel_price fp
    JOIN station_day_qc_flag sf
        ON sf.extraction_date = fp.extraction_date AND sf.station_id = fp.station_id
UNION ALL
SELECT {_KEY}, 'price_out_of_range' FROM fuel_price fp
    WHERE fp.price NOT BETWEEN {PRICE_RANGE[0]} AND {PRICE_RANGE[1]}
    AND NOT {_PRICE_HAS.format(flag='price_placeholder')}
UNION ALL
SELECT {_KEY}, 'dtcomu_invalid' FROM fuel_price fp WHERE fp.price_reported_at IS NULL
UNION ALL
SELECT {_KEY}, 'dtcomu_after_extraction_8am' FROM fuel_price fp
    WHERE fp.price_reported_at > fp.extraction_date + TIME '08:00'
UNION ALL
SELECT {_KEY}, 'dtcomu_older_than_1y' FROM fuel_price fp
    WHERE fp.price_reported_at < fp.extraction_date - {STALE.days}
UNION ALL
SELECT {_KEY}, 'fuel_unmapped' FROM fuel_price fp JOIN fuel_name fn ON fn.fuel_name = fp.fuel_name
    WHERE fn.fuel_standard_name IS NULL
UNION ALL
SELECT {_KEY}, 'coords_missing' FROM {_STATION}
    WHERE sd.station_version_id IS NOT NULL AND (sv.latitude IS NULL OR sv.longitude IS NULL)
    AND NOT {_STATION_HAS.format(flag='coords_invalid')}
UNION ALL
SELECT {_KEY}, 'coords_outside_italy' FROM {_STATION}
    WHERE sv.latitude IS NOT NULL AND sv.longitude IS NOT NULL
    AND NOT (sv.latitude BETWEEN {LAT_MIN} AND {LAT_MAX} AND sv.longitude BETWEEN {LON_MIN} AND {LON_MAX})
UNION ALL
SELECT {_KEY}, 'registry_from_other_day' FROM {_STATION}
    WHERE sd.registry_date IS NOT NULL AND sd.registry_date <> sd.extraction_date
UNION ALL
SELECT {_KEY}, 'station_missing' FROM {_STATION} WHERE sd.station_version_id IS NULL;

CREATE VIEW fuel_price_flat AS
SELECT fp.extraction_date, fp.station_id, fp.fuel_name, fs.fuel_class, fn.fuel_standard_name,
    fp.price::text AS price, fp.self_service,
    to_char(fp.price_reported_at, 'YYYY-MM-DD"T"HH24:MI:SS') AS price_reported_at,
    sv.operator, sv.brand, sv.station_type, sv.station_name, sv.address, sv.municipality,
    sv.province, sv.latitude, sv.longitude, sd.registry_date, dd.source_prices,
    CASE WHEN sd.registry_date IS NOT NULL THEN dd.source_registry END AS source_registry,
    (SELECT string_agg(a.qc_flag, ',' ORDER BY array_position(__QC_ORDER__, a.qc_flag))
        FROM price_qc_flag_all a
        WHERE a.extraction_date = fp.extraction_date AND a.station_id = fp.station_id
        AND a.fuel_name = fp.fuel_name AND a.self_service = fp.self_service) AS qc_flags,
    CASE WHEN pr.performance_run_id IS NULL THEN NULL
        ELSE coalesce(sp.flag, 'absent') END AS station_flag,
    CASE WHEN pr.performance_run_id IS NULL THEN NULL
        ELSE coalesce(sp.untrustworthy, 0) END AS station_untrustworthy,
    CASE WHEN pr.performance_run_id IS NULL THEN NULL
        ELSE coalesce(sp.held_by_band, 0) END AS station_flag_held_by_band,
    CASE WHEN sp.station_id IS NOT NULL THEN sp.not_updated_share::text END
        AS station_not_updated_share,
    CASE WHEN sp.station_id IS NOT NULL THEN sp.implausible_share::text END
        AS station_implausible_share,
    sp.days AS station_flag_days,
    pr.quarter AS station_flags_quarter
FROM {_STATION}
    JOIN fuel_name fn ON fn.fuel_name = fp.fuel_name
    LEFT JOIN fuel_standard fs ON fs.fuel_standard_name = fn.fuel_standard_name
    JOIN daily_detail dd ON dd.extraction_date = fp.extraction_date
    LEFT JOIN performance_run pr ON pr.performance_run_id = dd.performance_run_id
    LEFT JOIN station_performance sp
        ON sp.performance_run_id = dd.performance_run_id AND sp.station_id = fp.station_id;
"""


# ---------------------------------------------------------------- schema


def schema_tables(schema: Path = SCHEMA) -> dict[str, dict]:
    """The tables of docs/fuel_prices_relational_metadata.yaml, by name."""
    with open(schema, encoding="utf-8") as f:
        return {t["name"]: t for t in yaml.safe_load(f)["tables"]}


def views(qc_order: list[str]) -> str:
    """The views; qc_flags lists the flags in `qc_order` (the qc_flag rows of the YAML)."""
    bad = [f for f in qc_order if not re.fullmatch(r"[a-z0-9_]+", f)]
    if bad:
        raise ValueError(f"unexpected qc_flag names {bad}")
    return _VIEWS.replace("__QC_ORDER__", "ARRAY[" + ", ".join(f"'{f}'" for f in qc_order) + "]")


def database_url(url: str | None = None) -> str:
    """The connection string: `url`, else $FUEL_PRICES_DATABASE_URL, else the local fuel_prices."""
    return url or os.environ.get(URL_ENV) or DEFAULT_URL


def schema_name(provinces: frozenset[str] | None) -> str:
    """Default schema: fuel_prices_relational[_<scope>] (no suffix for FVG)."""
    if provinces == frozenset(FVG_PROVINCES):
        return SCHEMA_PREFIX
    return f"{SCHEMA_PREFIX}_{Config(provinces).scope.lower()}"


def connect(url: str | None = None, schema: str | None = None) -> psycopg.Connection:
    """Open an autocommit connection (atomic steps use conn.transaction()).

    With `schema`, unqualified names refer to that schema (search_path).
    """
    conn = psycopg.connect(database_url(url), autocommit=True)
    if schema is not None:
        use_schema(conn, schema)
    return conn


def use_schema(conn: psycopg.Connection, schema: str) -> None:
    """Make `schema` the only schema of the connection's search_path."""
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))


def schema_exists(conn: psycopg.Connection, schema: str) -> bool:
    """True if the schema exists in the database."""
    return conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is not None


def drop_schema(conn: psycopg.Connection, schema: str) -> None:
    """Drop a schema and everything in it, if it exists."""
    _check_name(schema)
    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def publish_schema(conn: psycopg.Connection, part: str, schema: str) -> None:
    """Replace `schema` with the completed `part`, in one transaction."""
    _check_name(schema)
    with conn.transaction():
        drop_schema(conn, schema)
        conn.execute(sql.SQL("ALTER SCHEMA {} RENAME TO {}").format(
            sql.Identifier(part), sql.Identifier(schema)))


def _check_name(schema: str) -> None:
    if RESERVED_SCHEMAS.match(schema) or len(schema) > 63:
        raise ValueError(f"cannot use the schema name {schema!r}")


def create_schema(conn: psycopg.Connection, schema: str, metadata: Path = SCHEMA) -> None:
    """Create the schema with its tables and views, fill the fixed reference tables from
    the YAML and make it the connection's search_path."""
    _check_name(schema)
    tables = schema_tables(metadata)
    flags = tables["qc_flag"]["rows"]  # in the flat table's order: the views sort by it
    with conn.transaction():
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        use_schema(conn, schema)
        conn.execute(DDL + views([r["qc_flag"] for r in flags]))
        copy_rows(conn, "fuel_standard",
                  [(r["fuel_standard_name"], r["fuel_class"], r["unit"], r["it"], r["en"])
                   for r in tables["fuel_standard"]["rows"]])
        copy_rows(conn, "qc_flag", [(r["qc_flag"], r["level"], r["storage"], r.get("rule"), r["en"])
                                    for r in flags])


def upgrade_schema(conn: psycopg.Connection) -> None:
    """Add to a schema written by an older version the columns added since: the location
    check of station_performance (location_flag, location_reasons). Nothing if present."""
    have = {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'station_performance'")}
    if not have or "location_flag" in have:
        return
    allowed = ", ".join(f"'{v}'" for v in LOCATION_FLAGS)
    with conn.transaction():
        conn.execute(f"ALTER TABLE station_performance "
                     f"ADD COLUMN location_flag TEXT CHECK (location_flag IN ({allowed})), "
                     f"ADD COLUMN location_reasons TEXT")
    log.info("station_performance: location_flag and location_reasons added")


def copy_rows(conn: psycopg.Connection, table: str, rows: Iterable[tuple]) -> None:
    """Append rows (every column, in table order) with COPY."""
    with conn.cursor() as cur, cur.copy(
            sql.SQL("COPY {} FROM STDIN").format(sql.Identifier(table))) as copy:
        for row in rows:
            copy.write_row(row)


def read_sql(conn: psycopg.Connection, query: str, params: tuple = ()) -> pd.DataFrame:
    """A query's result as a DataFrame."""
    cur = conn.execute(query, params)
    return pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])


def analyze(conn: psycopg.Connection) -> None:
    """Refresh the planner statistics of the schema's tables."""
    for name in schema_tables():
        conn.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(name)))


def quarter_label(day: str | dt.date) -> str:
    """'2026Q3' for a date or an ISO date string."""
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)
    return station_flags.quarter_label(*_quarter_of(day))


def _parse_label(label: str) -> tuple[int, int]:
    return int(label[:4]), int(label[5])


def _now() -> str:
    return dt.datetime.now(ROME).strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------- input


def read_flat(path: Path) -> pd.DataFrame:
    """Read a flat price table (docs/db_sample.tsv format) as text, empty string = null."""
    df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, quoting=3)
    missing = [c for c in FLAT_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{path}: missing columns {missing}")
    return df[FLAT_COLUMNS]


def input_files(paths: Iterable[Path]) -> list[Path]:
    """Expand folders to their quarter files, in quarter order."""
    out = []
    for path in paths:
        if path.is_dir():
            found = [p for p in path.glob("fuel_prices_*.tsv") if QUARTER_FILE.search(p.name)]
            out += sorted(found, key=lambda p: tuple(map(int, QUARTER_FILE.search(p.name).groups())))
        elif path.exists():
            out.append(path)
        else:
            raise FileNotFoundError(path)
    return out


def _none(value: str) -> str | None:
    return value if value != "" else None


def _float(value: str) -> float | None:
    return float(value) if value != "" else None


# ---------------------------------------------------------------- station performance


def performance_from_table(flat: pd.DataFrame, previous: pd.DataFrame | None = None,
                           t: station_flags.Thresholds = station_flags.Thresholds()) -> pd.DataFrame:
    """Station flags of one quarter computed from flat price rows (src/station_flags.py checks).

    Same output as station_flags.flag_quarter, indexed by idimpianto. It can
    differ slightly from a run on the raw files, which keeps rows that the
    sanification rejects or deduplicates.
    """
    flat = flat.fillna("").astype(str)
    reported = pd.to_datetime(flat["price_reported_at"], format="%Y-%m-%dT%H:%M:%S", errors="coerce")
    date_only = flat["qc_flags"].str.contains("dtcomu_date_only", regex=False)
    standard = flat["fuel_standard_name"].where(flat["fuel_standard_name"] != "", flat["fuel_name"])
    prices = pd.DataFrame({
        "idimpianto": flat["station_id"].astype("int64"),
        "day": pd.to_datetime(flat["extraction_date"]),
        "fuel_name": flat["fuel_name"],
        "descCarburante": standard,
        "isSelf": flat["self_service"].astype("int8"),
        "prezzo": pd.to_numeric(flat["price"], errors="coerce"),
        "dtComu": reported.where(~date_only),  # as station_flags.load_quarter: no time = unknown
    })
    names = {"station_name": "Nome Impianto", "brand": "Bandiera", "station_type": "Tipo Impianto",
             "municipality": "Comune", "province": "Provincia"}
    stations = (flat.assign(idimpianto=prices["idimpianto"])
                .sort_values("extraction_date", kind="stable")
                .drop_duplicates("idimpianto", keep="last")
                .rename(columns=names)[["idimpianto", *names.values()]]
                .replace("", None)
                .reset_index(drop=True))
    checked = station_flags.daily_checks(prices, stations, t)
    return station_flags.score_stations(checked, stations, t, previous)


def locations_path(quarter: str, provinces: frozenset[str] | None, flags_dir: Path = FLAGS_DIR) -> Path:
    """The location check of a quarter written by `python src/location_audit.py --for-quarter`."""
    return Path(flags_dir) / f"station_locations-{quarter}{station_flags._suffix(provinces)}.csv"


def read_locations(quarter: str, provinces: frozenset[str] | None,
                   flags_dir: Path = FLAGS_DIR) -> pd.DataFrame | None:
    """(location_flag, location_reasons) of a quarter's stations, indexed by idimpianto,
    or None without the file. Stations "not checked" are left out."""
    path = locations_path(quarter, provinces, flags_dir)
    if not path.exists():
        return None
    df = pd.read_csv(path, dtype={"location_flag": str, "location_reasons": str}, keep_default_na=False)
    df = df[df["location_flag"].isin(LOCATION_FLAGS)]
    return df.set_index("idimpianto")[["location_flag", "location_reasons"]]


# ---------------------------------------------------------------- loader


@dataclass
class _Current:
    """The current version of a station and the latest registry date it was observed on."""

    version_id: int
    number: int
    attrs: tuple
    last_obs: str


class RelationalDB:
    """Loads days and quarterly runs into a database created by create_schema()."""

    def __init__(self, conn: psycopg.Connection, scope: str) -> None:
        self.conn = conn
        self.scope = scope
        upgrade_schema(conn)
        self.fuel_names = {r[0] for r in conn.execute("SELECT fuel_name FROM fuel_name")}
        self.all_flags = {r[0] for r in conn.execute("SELECT qc_flag FROM qc_flag")}
        self.stored = {level: {r[0] for r in conn.execute(
            "SELECT qc_flag FROM qc_flag WHERE storage = 'stored' AND level = %s", (level,))}
            for level in ("price", "station_day")}
        self.current: dict[int, _Current] = {}
        cols = ", ".join(f"sv.{c}" for c in TRACKED)
        for row in conn.execute(f"""
                SELECT sv.station_id, sv.station_version_id, sv.version_number, {cols},
                       (SELECT max(registry_date)::text FROM station_day sd
                        WHERE sd.station_id = sv.station_id)
                FROM station_version sv WHERE sv.valid_to IS NULL"""):
            self.current[row[0]] = _Current(row[1], row[2], tuple(row[3:-1]), row[-1] or "")

    # ------------------------------------------------------------ reference and runs

    def add_fuel_map(self, fuel_map: pd.DataFrame) -> None:
        """Insert the names of docs/fuel_name_map.csv not in fuel_name yet."""
        rows = [(n, s or None) for n, s in zip(fuel_map["fuel_name"], fuel_map["fuel_standard_name"],
                                                strict=True) if n not in self.fuel_names]
        with self.conn.transaction():
            copy_rows(self.conn, "fuel_name", rows)
        self.fuel_names.update(n for n, _ in rows)

    def run_id(self, quarter: str) -> int | None:
        """The run of a quarter for this scope, if loaded."""
        row = self.conn.execute("SELECT performance_run_id FROM performance_run "
                                "WHERE quarter = %s AND scope = %s", (quarter, self.scope)).fetchone()
        return row[0] if row else None

    def latest_run_before(self, quarter: str) -> tuple[int, str] | None:
        """(id, quarter) of the latest run of a quarter before `quarter`."""
        return self.conn.execute(
            "SELECT performance_run_id, quarter FROM performance_run WHERE scope = %s AND quarter < %s "
            "ORDER BY quarter DESC LIMIT 1", (self.scope, quarter)).fetchone()

    def run_flags(self, quarter: str) -> pd.DataFrame | None:
        """The station_performance of a quarter's run indexed by idimpianto (for the band)."""
        run = self.run_id(quarter)
        if run is None:
            return None
        return read_sql(self.conn, "SELECT station_id AS idimpianto, flag FROM station_performance "
                        "WHERE performance_run_id = %s", (run,)).set_index("idimpianto")

    def add_run(self, quarter: str, flags: pd.DataFrame, source: str,
                t: station_flags.Thresholds = station_flags.Thresholds(), replace: bool = False) -> int:
        """Store a quarter's station flags (station_flags.py format, indexed by idimpianto).

        An existing run of the quarter is kept unless `replace`; days already
        pointing to it keep pointing to it.
        """
        existing = self.run_id(quarter)
        if existing is not None and not replace:
            return existing
        computed_at = _now()
        values = (t.stale_days, t.plausible[0], t.plausible[1], t.far_from_peers, t.min_peers,
                  t.regular, t.clear_below, t.min_days, 0, source, computed_at)
        f = flags[PERFORMANCE_COLUMNS]
        rows = [(int(sid), r.flag, int(bool(r.untrustworthy)), int(bool(r.held_by_band)), int(r.days),
                 round(float(r.not_updated_share), 3), round(float(r.implausible_share), 3),
                 None if pd.isna(r.median_age_days) else float(r.median_age_days),
                 None, None)  # location_flag, location_reasons: see link_locations
                for sid, r in zip(f.index, f.itertuples(index=False), strict=True)]
        with self.conn.transaction():
            if existing is None:
                run = self.conn.execute(
                    "INSERT INTO performance_run (quarter, scope, stale_days, plausible_min, "
                    "plausible_max, far_from_peers, min_peers, regular, clear_below, min_days, "
                    "motorway_peers, source, computed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING performance_run_id", (quarter, self.scope, *values)).fetchone()[0]
            else:
                run = existing
                self.conn.execute(
                    "UPDATE performance_run SET stale_days = %s, plausible_min = %s, plausible_max = %s, "
                    "far_from_peers = %s, min_peers = %s, regular = %s, clear_below = %s, min_days = %s, "
                    "motorway_peers = %s, source = %s, computed_at = %s WHERE performance_run_id = %s",
                    (*values, run))
                self.conn.execute("DELETE FROM station_performance WHERE performance_run_id = %s", (run,))
            self._add_stations([r[0] for r in rows])
            copy_rows(self.conn, "station_performance", [(run, *r) for r in rows])
        log.info("run %s (%s): %d stations, %d untrustworthy", quarter, source, len(rows),
                 sum(r[2] for r in rows))
        return run

    def run_quarter(self, run: int) -> str:
        """The quarter a run rates."""
        return self.conn.execute("SELECT quarter FROM performance_run WHERE performance_run_id = %s",
                                 (run,)).fetchone()[0]

    def link_locations(self, run: int, provinces: frozenset[str] | None, flags_dir: Path = FLAGS_DIR) -> int:
        """Make location_flag and location_reasons of a run's stations those of the location
        check of its quarter (read_locations): rows that differ are updated, stations not in
        the file emptied. Return the rows changed; 0 without the file (nothing is changed).
        Cheap enough to call on every load: a run gets its locations whenever the file
        appears or is written again, even after the run was stored."""
        locations = read_locations(self.run_quarter(run), provinces, flags_dir)
        if locations is None:
            return 0
        rows = [(r.location_flag, r.location_reasons or None, run, int(sid))
                for sid, r in zip(locations.index, locations.itertuples(index=False), strict=True)]
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany("UPDATE station_performance SET location_flag = %s, location_reasons = %s "
                            "WHERE performance_run_id = %s AND station_id = %s "
                            "AND (location_flag, location_reasons) IS DISTINCT FROM (%s, %s)",
                            [(*r, r[0], r[1]) for r in rows])
            changed = cur.rowcount
            cur.execute("UPDATE station_performance SET location_flag = NULL, location_reasons = NULL "
                        "WHERE performance_run_id = %s AND location_flag IS NOT NULL "
                        "AND NOT station_id = ANY(%s)", (run, [r[3] for r in rows]))
            changed += cur.rowcount
        if changed:
            log.info("run %s: location check of %d stations updated", run, changed)
        return changed

    def quarter_registry(self, quarter: str) -> pd.DataFrame:
        """The station details in force on the days of `quarter` (e.g. "2026Q3"): one row per
        station and version, with the first and last day it was used (first_day, last_day).
        The registry records the location check compares (location_audit.registry_tables)."""
        return read_sql(self.conn, f"""
            SELECT sd.station_id, {', '.join(f'sv.{c}' for c in TRACKED)},
                   min(sd.extraction_date) AS first_day, max(sd.extraction_date) AS last_day
            FROM station_day sd
            JOIN daily_detail dd ON dd.extraction_date = sd.extraction_date
            JOIN station_version sv ON sv.station_version_id = sd.station_version_id
            WHERE dd.quarter = %s
            GROUP BY sd.station_id, sv.station_version_id
            ORDER BY sd.station_id, first_day""", (quarter,))

    def run_table(self, run: int) -> tuple[str, pd.DataFrame]:
        """(quarter, flags) of a run, the flags as src/station_flags.py writes them
        (indexed by idimpianto), e.g. for daily_pipeline.add_station_flags."""
        quarter = self.conn.execute("SELECT quarter FROM performance_run WHERE performance_run_id = %s",
                                    (run,)).fetchone()[0]
        flags = read_sql(self.conn, f"SELECT station_id AS idimpianto, {', '.join(PERFORMANCE_COLUMNS)} "
                                    "FROM station_performance WHERE performance_run_id = %s", (run,))
        flags = flags.set_index("idimpianto").astype({
            "untrustworthy": bool, "held_by_band": bool, "days": int, "not_updated_share": float,
            "implausible_share": float, "median_age_days": float})
        return quarter, flags

    def relink_following(self, quarter: str, run: int) -> int:
        """Link the days of the quarter after `quarter` to its run `run`.

        Those days were loaded before `quarter` was rated and use an older run as
        a stand-in (or none). Return the number of days relinked.
        """
        following = station_flags.quarter_label(*_next_quarter(*_parse_label(quarter)))
        cur = self.conn.execute(
            "UPDATE daily_detail SET performance_run_id = %s "
            "WHERE quarter = %s AND performance_run_id IS DISTINCT FROM %s", (run, following, run))
        if cur.rowcount:
            log.info("%s: %d days relinked to the station performance of %s", following, cur.rowcount, quarter)
        return cur.rowcount

    # ------------------------------------------------------------ archive loads

    def archived_quarters(self) -> set[str]:
        """The quarters already loaded from their archive."""
        return {r[0] for r in self.conn.execute("SELECT quarter FROM archive_load")}

    def record_archive_load(self, quarter: str) -> tuple[int, int, int]:
        """Record that `quarter` was loaded from its archive; return (archive, live, missing) days.

        Days of the quarter still from live files are those the archive lacks.
        """
        days = _quarter_days(*_parse_label(quarter))
        archive, live = self.conn.execute(
            "SELECT count(*) FILTER (WHERE source_prices NOT LIKE 'live:%%'), "
            "count(*) FILTER (WHERE source_prices LIKE 'live:%%') "
            "FROM daily_detail WHERE extraction_date BETWEEN %s AND %s",
            (days[0], days[-1])).fetchone()
        counts = (archive, live, len(days) - archive - live)
        self.conn.execute(
            "INSERT INTO archive_load VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (quarter) DO UPDATE "
            "SET scope = EXCLUDED.scope, archive_days = EXCLUDED.archive_days, "
            "live_days = EXCLUDED.live_days, missing_days = EXCLUDED.missing_days, "
            "loaded_at = EXCLUDED.loaded_at", (quarter, self.scope, *counts, _now()))
        return counts

    # ------------------------------------------------------------ days

    def load_day(self, day_df: pd.DataFrame, run_id: int | None) -> int:
        """Load the flat rows of one extraction date, replacing the day if already loaded.

        Return the number of price rows.
        """
        days = day_df["extraction_date"].unique()
        if len(days) != 1:
            raise ValueError(f"load_day needs one extraction date, got {len(days)}")
        day = str(days[0])
        df = day_df.reset_index(drop=True)
        key = ["station_id", "fuel_name", "self_service"]
        if df.duplicated(key).any():
            raise ValueError(f"{day}: duplicate price keys")
        flags = df["qc_flags"].map(lambda v: [f for f in v.split(",") if f])
        unknown = set().union(*flags) - self.all_flags
        if unknown:
            raise ValueError(f"{day}: unknown qc_flags {sorted(unknown)}")

        with self.conn.transaction():
            if self.conn.execute("SELECT 1 FROM daily_detail WHERE extraction_date = %s",
                                 (day,)).fetchone():
                self._delete_day(day)
            self._add_fuel_names(df)
            own_registry = df.loc[df["registry_date"] == day, "source_registry"]
            self.conn.execute(
                "INSERT INTO daily_detail VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (day, quarter_label(day), run_id, self.scope, df["source_prices"].mode().iat[0],
                 own_registry.mode().iat[0] if len(own_registry) else None, len(df), _now()))
            self._load_stations(day, df, flags)
            copy_rows(self.conn, "fuel_price", zip(
                [day] * len(df), df["station_id"].astype(int).tolist(), df["fuel_name"].tolist(),
                df["self_service"].astype(int).tolist(), df["price"].astype(float).tolist(),
                [_none(v) for v in df["price_reported_at"]], strict=True))
            stored = self.stored["price"]
            copy_rows(
                self.conn, "fuel_price_qc_flag",
                [(day, int(r.station_id), r.fuel_name, int(r.self_service), f)
                 for r, fl in zip(df.itertuples(index=False), flags, strict=True)
                 for f in fl if f in stored])
        return len(df)

    def _add_fuel_names(self, df: pd.DataFrame) -> None:
        new = (df.loc[~df["fuel_name"].isin(self.fuel_names), ["fuel_name", "fuel_standard_name"]]
               .drop_duplicates("fuel_name"))
        copy_rows(self.conn, "fuel_name", [(n, _none(s)) for n, s in new.itertuples(index=False)])
        self.fuel_names.update(new["fuel_name"])

    def _add_stations(self, ids: list[int]) -> None:
        self.conn.execute("INSERT INTO station (station_id) SELECT unnest(%s::integer[]) "
                          "ON CONFLICT DO NOTHING", (ids,))

    def _load_stations(self, day: str, df: pd.DataFrame, flags: pd.Series) -> None:
        """station, station_version, station_day and station_day_qc_flag of one day."""
        first = df.drop_duplicates("station_id")
        ids = first["station_id"].astype(int).tolist()
        self._add_stations(ids)
        self.conn.execute(  # least/greatest ignore nulls
            "UPDATE station SET first_seen_date = least(first_seen_date, %(day)s::date), "
            "last_seen_date = greatest(last_seen_date, %(day)s::date) WHERE station_id = ANY(%(ids)s)",
            {"day": day, "ids": ids})
        station_days = []
        for sid, r in zip(ids, first.itertuples(index=False), strict=True):
            if r.registry_date == "":
                station_days.append((day, sid, None, None))
                continue
            attrs = (*(_none(getattr(r, c)) for c in TRACKED[:-2]),
                     _float(r.latitude), _float(r.longitude))
            source = r.source_registry or df["source_prices"].iat[0]
            version = self._version_for(sid, r.registry_date, attrs, source)
            station_days.append((day, sid, version, r.registry_date))
        copy_rows(self.conn, "station_day", station_days)
        stored = self.stored["station_day"]
        pairs = {(int(s), f) for s, fl in zip(df["station_id"], flags, strict=True)
                 for f in fl if f in stored}
        copy_rows(self.conn, "station_day_qc_flag", [(day, s, f) for s, f in sorted(pairs)])

    def _version_for(self, sid: int, date: str, attrs: tuple, source: str) -> int:
        """The station_version of `sid` with `attrs` valid on registry date `date`, created if needed."""
        cur = self.current.get(sid)
        if cur is None and not self.conn.execute(
                "SELECT 1 FROM station_version WHERE station_id = %s", (sid,)).fetchone():
            vid = self._insert_version(sid, 1, date, None, attrs, source)
            self.current[sid] = _Current(vid, 1, attrs, date)
            return vid
        if cur is not None and (date > cur.last_obs or (date == cur.last_obs and attrs == cur.attrs)):
            cur.last_obs = date  # the usual case: days loaded in date order
            if attrs == cur.attrs:
                return cur.version_id
            self.conn.execute("UPDATE station_version SET valid_to = %s WHERE station_version_id = %s",
                              (date, cur.version_id))
            vid = self._insert_version(sid, cur.number + 1, date, None, attrs, source)
            self.current[sid] = _Current(vid, cur.number + 1, attrs, date)
            return vid
        return self._rebuild_versions(sid, (date, attrs, source))

    def _insert_version(self, sid: int, number: int, valid_from: str, valid_to: str | None,
                        attrs: tuple, source: str) -> int:
        return self.conn.execute(
            "INSERT INTO station_version (station_id, version_number, valid_from, valid_to, "
            f"{', '.join(TRACKED)}, source_registry) VALUES ({', '.join(['%s'] * (len(TRACKED) + 5))}) "
            "RETURNING station_version_id", (sid, number, valid_from, valid_to, *attrs, source)).fetchone()[0]

    def _rebuild_versions(self, sid: int, extra: tuple[str, tuple, str] | None = None) -> int | None:
        """Rebuild the versions of a station from its station_day observations (plus `extra`).

        Used when a day older than the station's latest observation is loaded,
        or a day is removed. Return the version valid on `extra`'s date.
        """
        cols = ", ".join(f"sv.{c}" for c in TRACKED)
        obs: dict[str, tuple[tuple, str]] = {}
        for row in self.conn.execute(f"""
                SELECT sd.registry_date::text, {cols}, sv.source_registry FROM station_day sd
                JOIN station_version sv ON sv.station_version_id = sd.station_version_id
                WHERE sd.station_id = %s ORDER BY sd.registry_date""", (sid,)):
            obs.setdefault(row[0], (tuple(row[1:-1]), row[-1]))
        if extra:
            obs[extra[0]] = (extra[1], extra[2])
        segments: list[list] = []  # [valid_from, attrs, source]
        for date in sorted(obs):
            attrs, source = obs[date]
            if not segments or segments[-1][1] != attrs:
                segments.append([date, attrs, source])
        self.conn.execute("DELETE FROM station_version WHERE station_id = %s", (sid,))
        self.current.pop(sid, None)
        found = None
        for n, (start, attrs, source) in enumerate(segments, 1):
            end = segments[n][0] if n < len(segments) else None
            vid = self._insert_version(sid, n, start, end, attrs, source)
            self.conn.execute(
                "UPDATE station_day SET station_version_id = %s WHERE station_id = %s "
                "AND registry_date >= %s" + ("" if end is None else " AND registry_date < %s"),
                (vid, sid, start) + (() if end is None else (end,)))
            if extra and start <= extra[0] and (end is None or extra[0] < end):
                found = vid
            if end is None:
                self.current[sid] = _Current(vid, n, attrs, max(obs))
        return found

    def _delete_day(self, day: str) -> None:
        """Remove a loaded day (cascading to its rows) and rebuild its stations' versions."""
        stations = [r[0] for r in self.conn.execute(
            "SELECT station_id FROM station_day WHERE extraction_date = %s AND registry_date IS NOT NULL",
            (day,))]
        all_stations = [r[0] for r in self.conn.execute(
            "SELECT station_id FROM station_day WHERE extraction_date = %s", (day,))]
        self.conn.execute("DELETE FROM daily_detail WHERE extraction_date = %s", (day,))
        for sid in stations:
            self._rebuild_versions(sid)
        self.conn.execute(
            "UPDATE station s SET "
            "first_seen_date = (SELECT min(extraction_date) FROM station_day d WHERE d.station_id = s.station_id), "
            "last_seen_date = (SELECT max(extraction_date) FROM station_day d WHERE d.station_id = s.station_id) "
            "WHERE s.station_id = ANY(%s)", (all_stations,))
        log.info("%s: replaced", day)


# ---------------------------------------------------------------- full build


def _next_quarter(year: int, quarter: int) -> tuple[int, int]:
    return (year, quarter + 1) if quarter < 4 else (year + 1, 1)


def quarter_flags(table: pd.DataFrame, label: str, provinces: frozenset[str] | None,
                  flags_dir: Path, previous: pd.DataFrame | None) -> tuple[pd.DataFrame, str]:
    """(flags, source) of a quarter: the station_flags.py file if saved, else computed from `table`."""
    path = flags_path(*_parse_label(label), provinces, flags_dir)
    if path.exists():
        return read_flags(path), f"file:{path.name}"
    return performance_from_table(table, previous), "table"


def build(inputs: list[Path], url: str | None, schema: str, provinces: frozenset[str] | None,
          flags_dir: Path = FLAGS_DIR, force: bool = False) -> int:
    """Write the relational schema from flat quarter files. Return the number of price rows."""
    files = input_files(inputs)
    if not files:
        raise FileNotFoundError(f"no input files in {', '.join(map(str, inputs))}")
    part = schema + "_part"
    with connect(url) as conn:
        if schema_exists(conn, schema) and not force:
            raise FileExistsError(f"schema {schema} exists: use --force to rebuild it, "
                                  "or src/daily_relational_db.py to add days")
        drop_schema(conn, part)
        create_schema(conn, part)
        rows = _load_files(conn, files, provinces, flags_dir)
        analyze(conn)
        publish_schema(conn, part, schema)
    log.info("schema %s: %d price rows from %d files", schema, rows, len(files))
    return rows


def _load_files(conn: psycopg.Connection, files: list[Path], provinces: frozenset[str] | None,
                flags_dir: Path) -> int:
    rdb = RelationalDB(conn, Config(provinces).scope)
    rdb.add_fuel_map(load_fuel_map())
    current = station_flags.quarter_label(*_quarter_of(dt.datetime.now(ROME).date()))
    previous: tuple[str, pd.DataFrame] | None = None
    rows = 0
    for path in files:
        table = read_flat(path)
        quarters = table["extraction_date"].map(quarter_label)
        for label, qdf in table.groupby(quarters, sort=True):
            run = rdb.latest_run_before(label)
            if run and run[1] != station_flags.quarter_label(*previous_quarter(*_parse_label(label))):
                log.warning("%s: no run of the previous quarter, using %s", label, run[1])
            for _, ddf in qdf.groupby("extraction_date", sort=True):
                rows += rdb.load_day(ddf, run[0] if run else None)
            log.info("%s: %d days, %d rows", label, qdf["extraction_date"].nunique(), len(qdf))
            if label < current:
                prev_label = station_flags.quarter_label(*previous_quarter(*_parse_label(label)))
                band = previous[1] if previous and previous[0] == prev_label else None
                flags, source = quarter_flags(qdf, label, provinces, flags_dir, band)
                rdb.link_locations(rdb.add_run(label, flags, source), provinces, flags_dir)
                previous = (label, flags)
                if not qdf["source_prices"].str.startswith("live:").any():
                    rdb.record_archive_load(label)  # else src/catchup_relational.py loads its archive
    return rows


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--input", type=Path, nargs="+", default=None,
                        help="flat table files or folders of quarter files (default: "
                             "<data-dir>/fuel_prices_database[-<scope>])")
    parser.add_argument("--db", default=None, metavar="URL",
                        help=f"PostgreSQL connection string (default: ${URL_ENV}, else {DEFAULT_URL})")
    parser.add_argument("--schema", default=None,
                        help=f"schema to write (default: {SCHEMA_PREFIX}[_<scope>])")
    parser.add_argument("--flags-dir", type=Path, default=None,
                        help="station flags folder (default: <data-dir>/flags)")
    parser.add_argument("--force", action="store_true", help="replace an existing schema")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    suffix = "" if provinces == frozenset(FVG_PROVINCES) else f"-{Config(provinces).scope}"
    inputs = args.input or [args.data_dir / f"fuel_prices_database{suffix}"]
    try:
        build(inputs, args.db, args.schema or schema_name(provinces), provinces,
              args.flags_dir or args.data_dir / "flags", args.force)
    except (OSError, ValueError, RuntimeError, psycopg.Error) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
