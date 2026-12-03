# Daily fuel price table with station flags: metadata

Final table of the first step of the daily pipeline, written by
[`src/daily_pipeline.py`](../src/daily_pipeline.py). Machine-readable version:
[`fuel_prices_flagged_metadata.yaml`](fuel_prices_flagged_metadata.yaml).

| | |
|---|---|
| **File** | `data/fuel_prices_flagged/fuel_prices_flagged-YYYYMMDD[-<scope>].tsv`, one per extraction date (no suffix = FVG: GO, PN, TS, UD) |
| **Grain** | day × station × fuel × self/attended |
| **Primary key** | `extraction_date`, `station_id`, `fuel_name`, `self_service` |
| **Sort order** | `station_id` (numeric), `fuel_name`, `self_service` |
| **Format** | TSV, UTF-8, header row, no preamble, no quoting, `\n` line ends, `.` decimals, empty string = null, 28 fields |

Read every column as text with quoting disabled, e.g.
`pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, quoting=3)`.

## Notes

- Columns up to `qc_flags` follow [`db_sample.tsv`](db_sample.tsv), the database format contract. The 7 `station_*` columns follow them.
- Values are as published by MIMIT, cleaned of technical defects only. Names, municipalities and brands are not standardized.
- Rows with problems are labelled in `qc_flags`, never altered or dropped.
- The `station_*` columns describe the station over the **previous quarter** (`station_flags_quarter`), not on the extraction date.
- Coordinates are entered voluntarily by operators and are not always verified.

## Price columns

| Column | Type | Null | Description |
|---|---|---|---|
| `extraction_date` | date `YYYY-MM-DD` | no | Day the data refers to (08:00 snapshot); published the next day |
| `station_id` | int | no | MIMIT station code (`idImpianto`), stable over time |
| `fuel_name` | string | no | Fuel name as published (`descCarburante`), often a brand name |
| `fuel_class` | category | yes | `petrol`, `diesel`, `lpg`, `natural_gas`; empty if `fuel_unmapped` |
| `fuel_standard_name` | category | yes | EN 16942: `E5`, `B7`, `XTL`, `LPG`, `CNG`, `LNG`; empty if `fuel_unmapped` |
| `price` | decimal, 3 places | no | EUR per litre (per kg for CNG and LNG) at 08:00. Placeholders and outliers kept and flagged |
| `self_service` | 0/1 | no | 1 self-service, 0 attended |
| `price_reported_at` | datetime `YYYY-MM-DDTHH:MM:SS` | yes | When the operator reported the price (`dtComu`), Europe/Rome local time, no offset |

## Station columns (registry of the same day)

| Column | Type | Null | Description |
|---|---|---|---|
| `operator` | string | yes | Operating company (`Gestore`) |
| `brand` | string | yes | Brand (`Bandiera`); `Pompe Bianche` for independents |
| `station_type` | category | yes | `Stradale`, `Autostradale`, `Strada Statale`, `Altro` |
| `station_name` | string | yes | Name given by the operator |
| `address` | string | yes | Address as published |
| `municipality` | string | yes | Free upper-case text, not yet linked to ISTAT codes |
| `province` | string | yes | Two-letter province code |
| `latitude`, `longitude` | float | yes | Decimal degrees as published; empty if missing or not numeric |

## Provenance

| Column | Type | Null | Description |
|---|---|---|---|
| `registry_date` | date | yes | Date of the registry row used; normally `extraction_date`. Empty if `station_missing` |
| `source_prices` | string | no | `archive:YYYY_Q`, `correction:<zip>` or `live:<file>` |
| `source_registry` | string | yes | Same, for the registry file |

## Row quality: `qc_flags`

Comma-separated; empty = no remark.

| Flag | Meaning |
|---|---|
| `dtcomu_older_than_1y` | price last reported more than 365 days before the extraction date |
| `dtcomu_after_extraction_8am` | price reported after 08:00 of the extraction date |
| `dtcomu_date_only` | `dtComu` without a time; written as 00:00:00 |
| `dtcomu_invalid` | `dtComu` not readable; `price_reported_at` empty |
| `fuel_unmapped` | `fuel_name` not in `docs/fuel_name_map.csv` |
| `price_placeholder` | 0.000 or 0.001, or a repeated-digit price of 5 or more (8.888, 9.999) |
| `price_out_of_range` | outside 0.40–5.00 € and not a placeholder |
| `price_row_repaired`, `station_row_repaired` | raw row had extra delimiters and was repaired |
| `station_missing` | station not in the registry; station columns empty |
| `registry_from_other_day` | station columns from another day of the quarter (full build only) |
| `coords_missing` | latitude or longitude empty |
| `coords_invalid` | latitude or longitude not numeric; emptied |
| `coords_outside_italy` | outside lat 35.0–47.2, lon 6.5–18.6 |

## Station flags

From `data/flags/station_flags-<station_flags_quarter>-<provinces>.csv`
(see [`station_flags.md`](station_flags.md)), joined on `station_id`.

| Column | Type | Null | Description |
|---|---|---|---|
| `station_flag` | category | no | `fine`, `not updated`, `implausible`, `both`, `too few days` (<14 days), `absent` (no prices that quarter) |
| `station_untrustworthy` | 0/1 | no | 1 for `not updated`, `implausible`, `both` |
| `station_flag_held_by_band` | 0/1 | no | 1 if flagged only because it was flagged the quarter before and its share is still ≥ 30% |
| `station_not_updated_share` | decimal 0–1, 3 places | yes | Share of days with a price reported more than 7 days before 08:00; empty if `absent` |
| `station_implausible_share` | decimal 0–1, 3 places | yes | Share of days with a price outside 0.50–5.00 € or more than 15% from its peers' median; empty if `absent` |
| `station_flag_days` | int | yes | Days of the quarter with prices; empty if `absent` |
| `station_flags_quarter` | `YYYYQN` | no | Quarter of the flags: normally the one before `extraction_date`'s; an earlier one until that quarter is archived |

Thresholds (defaults of `Thresholds` in `src/station_flags.py`): stale after 7 days;
plausible 0.50–5.00 €; 15% from the peer median; peer groups of at least 5; flagged
at 50% of days; band clears below 30%; at least 14 days to classify; motorway
stations not compared with peers.
