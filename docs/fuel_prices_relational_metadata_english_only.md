# Relational fuel price database: metadata

Splits the flagged daily table
([`fuel_prices_flagged_metadata.yaml`](fuel_prices_flagged_metadata.yaml)) into
normalized tables. Machine-readable version:
[`fuel_prices_relational_metadata.yaml`](fuel_prices_relational_metadata.yaml).

```
fuel_standard ◄── fuel_name ◄──────────────┐
                                           │
performance_run ◄── daily_detail ◄── station_day ◄── fuel_price ◄── fuel_price_qc_flag ──► qc_flag
      ▲                                │    │    ▲                                             ▲
      │                                │    │    └── station_day_qc_flag ──────────────────────┘
station_performance ──► station ◄──────┘    │
                           ▲                ▼
                           └──────── station_version
```

| Table | One row per | Primary key |
|---|---|---|
| `fuel_standard` | EN 16942 fuel (fixed, 6 rows) | `fuel_standard_name` |
| `fuel_name` | published fuel name | `fuel_name` |
| `qc_flag` | quality flag (fixed, 14 rows) | `qc_flag` |
| `performance_run` | quarter × scope (one `station_flags.py` run) | `performance_run_id` |
| `daily_detail` | extraction date | `extraction_date` |
| `archive_load` | quarter loaded from its archive (no links) | `quarter` |
| `station` | station | `station_id` |
| `station_version` | station × period with unchanged details | `station_version_id` |
| `station_performance` | run × station with prices | `performance_run_id`, `station_id` |
| `station_day` | day × station with prices | `extraction_date`, `station_id` |
| `station_day_qc_flag` | day × station × stored flag | `extraction_date`, `station_id`, `qc_flag` |
| `fuel_price` | day × station × fuel × self/attended | `extraction_date`, `station_id`, `fuel_name`, `self_service` |
| `fuel_price_qc_flag` | price × stored flag | price key + `qc_flag` |

Tables are listed in load order. There are no circular references.

Built by [`src/build_relational_db.py`](../src/build_relational_db.py) and updated
daily by [`src/daily_relational_db.py`](../src/daily_relational_db.py)
(see [`relational_db.md`](relational_db.md)).

## Notes

- PostgreSQL. The SQL types are in the YAML (`sql_type`); surrogate keys are `IDENTITY` columns.
- One schema holds one scope (FVG, a province list or ALL): `fuel_prices_relational[_<scope>]`.
- Values are as published by MIMIT, cleaned of technical defects only. Problem rows are flagged, never altered or dropped.
- **A quality flag is stored only if it cannot be recomputed** from stored columns. The rest are computed by the view `price_qc_flag_all`.
- What depends on (day, station) is in `station_day`; only what also depends on fuel and service mode is in `fuel_price`.
- Station details are a type 2 slowly changing dimension. Intervals are half-open `[valid_from, valid_to)`; the current version has an empty `valid_to`.
- A day's prices use the station performance of `daily_detail.performance_run_id`, normally the previous quarter.

## `fuel_standard`

| `fuel_standard_name` | `fuel_class` | `unit` | Description |
|---|---|---|---|
| `E5` | petrol | EUR/l | Petrol, up to 5% ethanol |
| `B7` | diesel | EUR/l | Diesel, up to 7% biodiesel |
| `XTL` | diesel | EUR/l | Paraffinic diesel (HVO) |
| `LPG` | lpg | EUR/l | Liquefied petroleum gas |
| `CNG` | natural_gas | EUR/kg | Compressed natural gas |
| `LNG` | natural_gas | EUR/kg | Liquefied natural gas |

Also has `description_it` and `description_en`.

## `fuel_name`

From [`fuel_name_map.csv`](fuel_name_map.csv). Every published name is present.

| Column | Type | Null | Description |
|---|---|---|---|
| `fuel_name` | string | no | Name as published (`descCarburante`), case sensitive |
| `fuel_standard_name` | → `fuel_standard` | yes | Empty = unmapped (derived flag `fuel_unmapped`) |

## `qc_flag`

| Flag | Level | Storage | Meaning / rule |
|---|---|---|---|
| `price_placeholder` | price | stored | 0.000, 0.001, or repeated digits ≥ 5 (8.888); matched on the raw text |
| `price_row_repaired` | price | stored | raw price row had extra delimiters |
| `dtcomu_date_only` | price | stored | `dtComu` had no time; the raw format is not kept |
| `price_out_of_range` | price | derived | `price` outside 0.40–5.00 and not `price_placeholder` |
| `dtcomu_invalid` | price | derived | `price_reported_at` is empty |
| `dtcomu_after_extraction_8am` | price | derived | `price_reported_at` > `extraction_date` 08:00 |
| `dtcomu_older_than_1y` | price | derived | `price_reported_at` < `extraction_date` − 365 days |
| `fuel_unmapped` | price | derived | `fuel_name.fuel_standard_name` is empty |
| `station_row_repaired` | station_day | stored | raw registry row had extra delimiters |
| `coords_invalid` | station_day | stored | coordinate not numeric; the value was emptied |
| `coords_missing` | station_day | derived | latitude or longitude empty and not `coords_invalid` |
| `coords_outside_italy` | station_day | derived | outside lat 35.0–47.2, lon 6.5–18.6 |
| `station_missing` | station_day | derived | `station_day.station_version_id` is empty |
| `registry_from_other_day` | station_day | derived | `station_day.registry_date` ≠ `extraction_date` |

Columns: `qc_flag`, `level`, `storage`, `rule` (empty when stored), `description_en`.
Rows are stored in the order the flags appear in the flat `qc_flags`.
`coords_missing` is not rebuilt when one coordinate was invalid and the other missing.

## `performance_run`

One run of [`src/station_flags.py`](../src/station_flags.py). Unique on (`quarter`, `scope`).
The shares depend on the thresholds and on the peers, so they depend on the scope too.

| Column | Type | Null | Description |
|---|---|---|---|
| `performance_run_id` | int | no | Surrogate key |
| `quarter` | `YYYYQN` | no | Quarter rated |
| `scope` | string | no | Provinces the peers were computed over |
| `stale_days` | float | no | Default 7 |
| `plausible_min`, `plausible_max` | decimal | no | Default 0.50–5.00 € |
| `far_from_peers` | decimal | no | Default 0.15 |
| `min_peers` | int | no | Default 5 |
| `regular` | decimal | no | Default 0.5 |
| `clear_below` | decimal | no | Default 0.3 |
| `min_days` | int | no | Default 14 |
| `motorway_peers` | 0/1 | no | Default 0 |
| `source` | string | no | `file:<name>` (a `station_flags.py` file), `table` (computed from the full table) or `database` |
| `computed_at` | datetime | no | When the run was computed or loaded |

## `daily_detail`

| Column | Type | Null | Description |
|---|---|---|---|
| `extraction_date` | date | no | Day the prices refer to (08:00 snapshot) |
| `quarter` | `YYYYQN` | no | Quarter of `extraction_date` |
| `performance_run_id` | → `performance_run` | yes | Run used for this day; normally the previous quarter. Empty if no earlier quarter is rated |
| `scope` | string | no | `FVG`, `ALL` or provinces joined by `_` |
| `source_prices` | string | no | `archive:YYYY_Q`, `correction:<zip>` or `live:<file>` |
| `source_registry` | string | yes | Same, for the registry file |
| `price_rows` | int | no | `fuel_price` rows for this date (load check) |
| `loaded_at` | datetime | no | When the day was loaded; reloading replaces it |

## `archive_load`

One row per quarter loaded from its quarterly archive. A quarter without a row
still has days from the live files (or none):
[`src/catchup_relational.py`](../src/catchup_relational.py) loads it once MIMIT
publishes the archive. `archive_days + live_days + missing_days` = days in the quarter.

| Column | Type | Null | Description |
|---|---|---|---|
| `quarter` | `YYYYQN` | no | Quarter loaded from its archive |
| `scope` | string | no | As `daily_detail.scope` |
| `archive_days` | int | no | Days with prices from the archive or a correction file |
| `live_days` | int | no | Days the archive lacks, kept from the live file |
| `missing_days` | int | no | Days with no prices in any source |
| `loaded_at` | datetime | no | When the quarter was loaded |

## `station`

| Column | Type | Null | Description |
|---|---|---|---|
| `station_id` | int | no | MIMIT station code (`idImpianto`), stable over time |
| `first_seen_date` | date | yes | First extraction date with a price; empty if known only from `station_performance` |
| `last_seen_date` | date | yes | Last extraction date with a price |

The current version is the view `current_station_version`.

## `station_version`

Unique on (`station_id`, `version_number`) and (`station_id`, `valid_from`). A partial
unique index on `station_id WHERE valid_to IS NULL` allows one current version per station.
Per station, intervals are contiguous and do not overlap. Consecutive versions differ
in at least one tracked attribute.

| Column | Type | Null | Description |
|---|---|---|---|
| `station_version_id` | int | no | Surrogate key |
| `station_id` | → `station` | no | Station the version belongs to |
| `version_number` | int ≥ 1 | no | 1 for the first version, +1 at each change |
| `valid_from` | date | no | First registry date with these details (inclusive) |
| `valid_to` | date | yes | `valid_from` of the next version (exclusive); empty = current |
| `operator` | string | yes | Operating company (`Gestore`) — tracked |
| `brand` | string | yes | `Bandiera`; `Pompe Bianche` for independents — tracked |
| `station_type` | category | yes | `Stradale`, `Autostradale`, `Strada Statale`, `Altro` — tracked |
| `station_name` | string | yes | Name given by the operator — tracked |
| `address` | string | yes | As published — tracked |
| `municipality` | string | yes | Free upper-case text — tracked |
| `province` | string | yes | Two-letter code — tracked |
| `latitude`, `longitude` | float | yes | Decimal degrees as published — tracked |
| `source_registry` | string | no | Registry file the version first appeared in |

## `station_performance`

From `data/flags/station_flags-YYYYQN-<provinces>.csv` (see [`station_flags.md`](station_flags.md)).
A station with no prices in the quarter has no row (the flat table's `absent`).

| Column | Type | Null | Description |
|---|---|---|---|
| `performance_run_id` | → `performance_run` | no | Run that produced the row |
| `station_id` | → `station` | no | Station rated |
| `flag` | category | no | `fine`, `not updated`, `implausible`, `both`, `too few days` |
| `untrustworthy` | 0/1 | no | 1 for `not updated`, `implausible`, `both` |
| `held_by_band` | 0/1 | no | Flagged only because it was flagged the quarter before and its share is still ≥ `clear_below` |
| `days` | int 1–92 | no | Days of the quarter with prices |
| `not_updated_share` | decimal 0–1 | no | Share of days with a price older than `stale_days` at 08:00 |
| `implausible_share` | decimal 0–1 | no | Share of days with a price outside the plausible range or further than `far_from_peers` from the peer median |
| `median_age_days` | float | yes | Median days from `dtComu` to 08:00 |
| `location_flag` | category | yes | Are the registered coordinates right? `confirmed`, `likely ok`, `check`, `likely wrong`, `corrected by hand`, `verified by hand`; empty = not checked. From `data/flags/station_locations-YYYYQN-<provinces>.csv` ([`station_flags.md`](station_flags.md#location-flag)) |
| `location_reasons` | text | yes | What led to `location_flag`, e.g. "point is in Udine, not Pordenone" |

## `station_day`

`station_version_id` and `registry_date` are both empty or both present. The version
belongs to the same station and is valid on `registry_date`.

| Column | Type | Null | Description |
|---|---|---|---|
| `extraction_date` | → `daily_detail` | no | Extraction |
| `station_id` | → `station` | no | Station |
| `station_version_id` | → `station_version` | yes | Details in force that day; empty = `station_missing` |
| `registry_date` | date | yes | Registry file the details came from; ≠ `extraction_date` → `registry_from_other_day` |

## `station_day_qc_flag`

Key (`extraction_date`, `station_id`, `qc_flag`) → `station_day`, `qc_flag`.
Only `station_row_repaired` and `coords_invalid`.

## `fuel_price`

(`extraction_date`, `station_id`) → `station_day`. Suggested index: (`fuel_name`, `extraction_date`).

| Column | Type | Null | Description |
|---|---|---|---|
| `extraction_date` | date | no | Extraction the price belongs to |
| `station_id` | int | no | Station publishing the price |
| `fuel_name` | → `fuel_name` | no | Name as published |
| `self_service` | 0/1 | no | 1 self-service, 0 attended |
| `price` | decimal, 3 places | no | Price at 08:00 in `fuel_standard.unit`. Placeholders and outliers kept and flagged |
| `price_reported_at` | datetime | yes | When the operator reported the price (`dtComu`), Europe/Rome, no offset |

## `fuel_price_qc_flag`

Key: the `fuel_price` key + `qc_flag`. Only `price_placeholder`, `price_row_repaired`
and `dtcomu_date_only`.

## Views

| View | What it gives |
|---|---|
| `current_station_version` | `station_version WHERE valid_to IS NULL` |
| `price_qc_flag_all` | Every flag of every price: stored price flags, the stored flags of its station-day, and the derived flags from `qc_flag.rule` |
| `fuel_price_flat` | The flat `fuel_prices_flagged-YYYYMMDD.tsv` rebuilt |

## Rebuilding the flat table (`fuel_price_flat`)

| Flat column | Relational source |
|---|---|
| `extraction_date`, `station_id`, `fuel_name`, `price`, `self_service`, `price_reported_at` | `fuel_price` |
| `fuel_standard_name` | `fuel_name` |
| `fuel_class` | `fuel_standard` |
| `operator` … `longitude` | `station_version` via `station_day` |
| `registry_date` | `station_day` |
| `source_prices`, `source_registry` | `daily_detail` (`source_registry` is the day's file, empty if `station_missing`) |
| `qc_flags` | `price_qc_flag_all`, comma-aggregated |
| `station_flags_quarter` | `performance_run.quarter` via `daily_detail` |
| `station_flag`, `station_untrustworthy`, `station_flag_held_by_band`, shares, `station_flag_days` | `station_performance` on (`station_id`, `daily_detail.performance_run_id`); no row → `absent`, 0, 0, empty |
