# Relational database

Two scripts write the PostgreSQL database described in
[`fuel_prices_relational_metadata_english_only.md`](fuel_prices_relational_metadata_english_only.md)
(machine-readable: [`fuel_prices_relational_metadata.yaml`](fuel_prices_relational_metadata.yaml)).

```
python src/backfill_relational.py                  # once: the MIMIT history -> new schema
python src/build_relational_db.py                  # or once: the full table -> new schema
python src/catchup_relational.py                   # daily: archived quarters not loaded yet
python src/daily_pipeline.py                       # daily: flagged TSV, then this database
python src/daily_relational_db.py                  # daily, database only
python src/daily_relational_db.py --date 2026-11-15
python src/daily_relational_db.py --from-file data/fuel_prices_days/fuel_prices-20261202.tsv
```

## Connection and schema

Needs a PostgreSQL server (tested with 18) and the `psycopg` package
(`requirements.txt`). Every script takes:

- `--db URL`: the connection string, e.g. `postgresql://user:password@host:5432/fuel_prices`.
  Default: the environment variable `FUEL_PRICES_DATABASE_URL`, else
  `postgresql:///fuel_prices` (local server, current user, database `fuel_prices`).
  Keep passwords out of the command line: use `FUEL_PRICES_DATABASE_URL` or `~/.pgpass`.
- `--schema NAME`: the PostgreSQL schema (namespace) holding the tables and views.
  One scope per schema: `fuel_prices_relational` for FVG,
  `fuel_prices_relational_<scope>` otherwise (e.g. `fuel_prices_relational_ts_ud`).

The database must exist, and the user needs the right to create schemas in it:

```
createdb fuel_prices
export FUEL_PRICES_DATABASE_URL=postgresql:///fuel_prices
```

Readers (notebooks, an API) set `search_path` to the schema, or qualify the
names: `SELECT * FROM fuel_prices_relational.fuel_price_flat`. In
`fuel_price_flat`, `price`, the station shares and `price_reported_at` are text
in the flat-table format (`1.800`, `2026-11-30T07:00:58`); the tables hold them
as `NUMERIC` and `TIMESTAMP`. Dates are `DATE` everywhere.

## Full build: `build_relational_db.py`

Reads the quarter files of [`src/build_fuel_db.py`](../src/build_fuel_db.py)
(`data/fuel_prices_database/fuel_prices_YYYY_QN.tsv`, or `--input` files) one at
a time and loads every day in date order. Station performance is added for each
finished quarter:

- from `data/flags/station_flags-YYYYQN-<provinces>.csv` if that file exists
  (`source` = `file:...`);
- otherwise computed from the table's own prices with the checks of
  [`src/station_flags.py`](../src/station_flags.py), with the band chained
  from the previous quarter (`source` = `table`). This can differ slightly from
  a run on the raw files, which keeps rows that sanification rejects.

A day is linked to the run of the quarter before its own. The first quarter of
the data has none. The schema is written as `<schema>_part` and renamed at the
end, in one transaction, so readers never see a half-built schema. An existing
schema is replaced only with `--force`.

## Daily update

[`src/daily_pipeline.py`](daily_pipeline.md#step-2-relational-database) loads
each day it builds (step 2). It picks the station performance as below and
writes the same flags into the flagged TSV, so the two always agree.

`daily_relational_db.py` on its own updates only the database. It builds the day with [`src/build_fuel_day.py`](../src/build_fuel_day.py) (or
reads `--from-file`) and loads it. A day already loaded is replaced. The run of
the previous quarter is, in order:

1. the one already in the database (unless `--refresh-flags`);
2. computed from the database's own prices if it holds at least 80% of that
   quarter's days (`source` = `database`);
3. if the database is kept up to date from the archives (it has `archive_load`
   rows), the quarter is not archived or not caught up yet: the latest earlier
   run stands in, with a warning, and no archive is downloaded for flags. The
   catch-up relinks the day once the quarter is rated (skipped with `--refresh-flags`);
4. otherwise the flags file of [`daily_pipeline.flags_for_day`](daily_pipeline.md#which-quarters-flags),
   computed and saved if needed, or the latest earlier quarter on disk.

The schema is created if missing, so daily loading can start without a full
build. Each day is loaded in one transaction: readers see the old day or the new
one, never a mix.

## Catch-up: `catchup_relational.py`

The live files hold only the latest day. A day missed by the daily run, and the
days of a quarter loaded before MIMIT archived it (October and November 2026 for
a server started in December), exist only in the quarterly archive, published
some weeks after the quarter ends. `catchup_relational.py` loads every finished
quarter, from the first day in the schema (or `--from`), that has no
`archive_load` row:

1. downloads and sanifies the quarter's archives (as the backfill, in
   `data/catchup_work/`, deleted afterwards);
2. loads every archived day: live-file days are replaced, missing days added,
   and a day the archive lacks keeps its live version;
3. rates the quarter unless the schema already has its run, and relinks the
   days of the following quarter that used an older run as a stand-in;
4. records the quarter in `archive_load`, so it is loaded once.

A quarter whose archive is not published yet is left for a later run. Run it
daily, before the pipeline, so a new quarter's rating comes from the database:

```
python src/catchup_relational.py && python src/fetch_mimit.py --wait 90 && python src/daily_pipeline.py
```

The backfill records the quarters it loads from archives; the full build
records a quarter when none of its days come from live files.

On the server, [`src/server_worker.py`](../src/server_worker.py) runs the
backfill on first start and this sequence every day ([server.md](server.md)).

## Station versions

Days are normally loaded in date order: a station whose details differ from its
current version gets a new version from that registry date. When an older day
is loaded, or a day is replaced, the versions of its stations are rebuilt from
all their `station_day` rows, so the history stays contiguous whatever the load order.

## Checks

`tests/test_relational_db.py` runs offline against a PostgreSQL server named by
`FUEL_PRICES_TEST_DATABASE_URL` (skipped if unset). Each test writes to its own
`test_<random>` schema and drops it afterwards:

```
FUEL_PRICES_TEST_DATABASE_URL=postgresql:///fuel_test python -m pytest tests/
```

It checks:

- the tables against the YAML;
- the round trip of `docs/db_sample.tsv` through the `fuel_price_flat` view;
- every QC flag, stored or derived;
- station versions with days loaded out of order and reloaded;
- the link to station performance and the daily load from a file;
- the catch-up (one load per archived quarter, live days the archive lacks
  kept, the following quarter relinked) and the stand-in run while a quarter
  is not archived.
