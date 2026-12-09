# Daily pipeline, step 1: prices with station flags

[`src/daily_pipeline.py`](../src/daily_pipeline.py) builds the fuel prices of
one day and adds the flags of their stations. It is the first step of a
pipeline that updates prices daily and station flags quarterly.

```
python src/daily_pipeline.py                        # latest published day, FVG
python src/daily_pipeline.py --date 2026-11-15
python src/daily_pipeline.py --refresh-flags        # recompute the quarter's flags
python src/daily_pipeline.py --no-db                # skip the relational database
```

Run it once a day, after MIMIT publishes the files (around 08:45 Rome time).
The live files hold only the latest day, so a missed day of the current
quarter can only be rebuilt once the quarter is archived.

## Live files: one download path

[`src/fetch_mimit.py`](../src/fetch_mimit.py) is the only code that downloads
the live files (details in [api_ingestion.md](api_ingestion.md)): retries, a
check of the file, saved unchanged in `data/raw/live/`, one line per attempt in
`data/raw/live/manifest.jsonl`. `daily_pipeline.py`, `build_fuel_day.py` and
`daily_relational_db.py` use it too: finding the latest day
(`build_fuel_day.latest_day`) and fetching a live file that is not on disk
(`build_fuel_day.fetch_live`) both go through `fetch_mimit.fetch_dataset`, so
the file saved there is the one the build then reads.

Run it on its own, before the pipeline, to wait for the new day. With
`--wait 90` it polls until yesterday's files are published, and exits with 1 if
a file is stale, invalid or unreachable, so cron can alert.

```
python src/fetch_mimit.py --wait 90 && python src/daily_pipeline.py
```

With the relational database, run the catch-up first (it does nothing until
MIMIT archives a quarter the database lacks):

```
python src/catchup_relational.py && python src/fetch_mimit.py --wait 90 && python src/daily_pipeline.py
```

Tests: `tests/test_fetch_mimit.py` (the fetch) and `tests/test_live_integration.py`
(the build using it) run offline.

## Two update rates

| Rate | What | Code | Output |
|---|---|---|---|
| daily | QC, sanification, registry and fuel-name joins of the day's two raw files | `build_fuel_day.build_day` ([report](data_sanification_report.md)) | `data/fuel_prices_days/fuel_prices-YYYYMMDD.tsv` (+ `.qc.tsv`, `.rejected.tsv`) |
| quarterly | station flags of the last finished quarter | `station_flags.flag_quarter` ([flags](station_flags.md)) | `data/flags/station_flags-YYYYQN-GO_PN_TS_UD.csv` |
| daily | the day's prices joined with the flags | `daily_pipeline.add_station_flags` | `data/fuel_prices_flagged/fuel_prices_flagged-YYYYMMDD.tsv` |
| daily | step 2: the day loaded into the relational database | `daily_relational_db.run_for_day`, `RelationalDB.load_day` ([database](relational_db.md)) | PostgreSQL schema `fuel_prices_relational` |
| daily (does something once a quarter) | archived quarters not loaded yet: replace live days, add missed days, rate the quarter | `catchup_relational.catch_up` ([catch-up](relational_db.md#catch-up-catchup_relationalpy)) | PostgreSQL schema `fuel_prices_relational` |

The quarterly step has no schedule of its own. The first daily run that needs
a quarter's flags computes and saves them. Later runs read the saved file.

## Which quarter's flags

A day gets the flags of the **quarter before its own quarter**, e.g. 2026-12-02
(Q4) gets the flags of 2026 Q3. The flags describe how a station behaved last
quarter, not on that day.

- **Band.** A previous flag stays until its share falls below 30%. To apply
  this band, the quarter's flags are computed with the quarter before it. That
  quarter is read from `data/flags/` if saved, otherwise computed first
  (without its own band).
- **Archive not published yet.** MIMIT archives a quarter some weeks after
  it ends. Until then, the latest flags file on disk is used, with a warning.
  For example, in January 2027 the 2026 Q3 flags are used until 2026 Q4 is
  archived. `station_flags_quarter` shows which quarter was used.
- With `--provinces` or `--national`, flags are computed for that scope. They
  need the quarter's raw files for that scope, so national flags are slow.

## Step 2: relational database

After the flagged TSV, the day is loaded into the relational database
(the PostgreSQL schema `fuel_prices_relational[_<scope>]`, created if missing;
`--db` for the connection string, default `$FUEL_PRICES_DATABASE_URL`;
`--schema` for another schema; `--no-db` to skip). A day already loaded is replaced.

With the database, the flags come from it: its station performance of the
quarter is used when it has one (from the backfill, the catch-up or an earlier
day), so no archive is downloaded again, and the flagged TSV shows the same
ratings as the database. Otherwise they are chosen as in
[`daily_relational_db.run_for_day`](relational_db.md#daily-update) and stored.
A database fed from the archives (backfill, catch-up) never downloads an
archive for flags: until the quarter is caught up, the latest earlier run
stands in, and the catch-up relinks those days. Without the database
(`--no-db`), the flags come from `data/flags/` as described above.

## Backfill: the whole history in one run

[`src/backfill_relational.py`](../src/backfill_relational.py) builds the same
relational database straight from the MIMIT archives, with no TSV files in
between: archives, then QC and sanification (`build_fuel_db.build_quarter`),
then `RelationalDB.load_day`, quarter by quarter. It resumes after an
interruption (partial schema `<schema>_part`) and replaces an existing schema
only with `--force`. Use `daily_pipeline.py` afterwards to add new days.

```
python src/backfill_relational.py --jobs 3
python src/backfill_relational.py --from 2022-10-01 --to 2022-12-31 --schema try --force
```

## Columns

The columns of [`db_sample.tsv`](db_sample.tsv) (see the
[sanification report](data_sanification_report.md#6-columns)), followed by:

| Column | Values | From `station_flags-YYYYQN.csv` |
|---|---|---|
| station_flag | `fine`, `not updated`, `implausible`, `both`, `too few days`, `absent` | `flag`; `absent` = no prices in that quarter (e.g. a new station) |
| station_untrustworthy | 1 / 0 | `untrustworthy` (1 for `not updated`, `implausible`, `both`) |
| station_flag_held_by_band | 1 / 0 | `held_by_band` |
| station_not_updated_share | 0.000-1.000, empty if `absent` | `not_updated_share` |
| station_implausible_share | 0.000-1.000, empty if `absent` | `implausible_share` |
| station_flag_days | days with prices in the quarter, empty if `absent` | `days` |
| station_flags_quarter | e.g. `2026Q3` | quarter of the flags used |

The flags are joined on `station_id`, one value per station. They do not
replace the row-level `qc_flags`, which describe the day's own price.

## Example: 2026-12-02, FVG

1,890 rows, 474 stations, flags of 2026 Q3: fine 449, implausible 6, both 5,
not updated 5, absent 9.

## Tests

`tests/test_daily_pipeline.py` runs offline. It checks the join, the flags
file round trip, the choice of quarter, the fallback when the archive is not
published, and that step 2 loads the day with the same flags as the TSV.
