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

## Two update rates

| Rate | What | Code | Output |
|---|---|---|---|
| daily | QC, sanification, registry and fuel-name joins of the day's two raw files | `build_fuel_day.build_day` ([report](data_sanification_report.md)) | `data/fuel_prices_days/fuel_prices-YYYYMMDD.tsv` (+ `.qc.tsv`, `.rejected.tsv`) |
| quarterly | station flags of the last finished quarter | `station_flags.flag_quarter` ([flags](station_flags.md)) | `data/flags/station_flags-YYYYQN-GO_PN_TS_UD.csv` |
| daily | the day's prices joined with the flags | `daily_pipeline.add_station_flags` | `data/fuel_prices_flagged/fuel_prices_flagged-YYYYMMDD.tsv` |
| daily | step 2: the day loaded into the relational database | `daily_relational_db.load_flagged_day` ([database](relational_db.md)) | `data/fuel_prices_relational.sqlite` |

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
(created if missing; `--db` to choose the file, `--no-db` to skip). It is
linked to the station performance of the same quarter as
`station_flags_quarter`. That quarter is added to the database the first time
a day uses it. If the database already has it (e.g. from the full build), the
stored run is kept, so earlier days stay linked to the same ratings. A day
already loaded is replaced.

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
