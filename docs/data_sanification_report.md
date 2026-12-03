# Data sanification report: MIMIT fuel prices, FVG

For the data manager. What `src/build_fuel_db.py` (whole history) and
`src/build_fuel_day.py` (one day) do to the raw MIMIT files, and every
anomaly found in them, with dates and counts.

Scope: stations in the provinces GO, PN, TS, UD. Period: 2015-01-01 to
2026-12-02. Database built on 2026-12-03.

Raw files are read, never modified. Nothing is standardized yet (accents,
municipality names, brands): values are kept as published, only cleaned of
technical defects. Every decision is traceable in the QC tables.

## 1. Result

| | |
|---|---|
| Rows | 8,609,162 (one per day × station × fuel × self/served) |
| Days with prices | 4,280 of 4,354 |
| Stations | 1,120 |
| Rows with no QC flag | 8,328,261 (96.7 %) |
| Output | `data/fuel_prices_database/fuel_prices_YYYY_QN.tsv`, one file per quarter (48 files, 2,075 MB) |
| Format contract | `docs/db_sample.tsv` (7 days, same header and formats) |
| QC tables | `data/qc/GO_PN_TS_UD/qc_files.tsv` (one row per raw file), `rejected_rows.tsv` (every line left out, verbatim) |

Primary key: `extraction_date, station_id, fuel_name, self_service`. No
duplicate keys. No value contains `|` or `;`.

## 2. Sources

| Source | What | Used for |
|---|---|---|
| Quarterly archives `opendatacarburanti.mise.gov.it/categorized/{dataset}/{year}/{year}_{q}_tr.tar.gz` | one CSV per day, 2015 Q1 onwards | every quarter that is over |
| Correction zips linked from the MIMIT daily page | `Prezzi_12_2022.zip` (2022-12-21, -22, -23), `prezzo_alle_8-20250111.zip` (`_rev4.csv`) | replace the archived file of that day |
| Live files `www.mimit.gov.it/images/exportCSV/{dataset}.csv` | latest day only | the current quarter, not archived yet |

Priority for a day: correction, then archive, then live. Live days are
replaced by the archive when the quarter is published.

## 3. ORDINARY: applied to every file

File level (`qc_files.tsv`):

1. **Encoding**: UTF-8, else Latin-1. BOM removed. CRLF and CR line ends normalised.
2. **Preamble** `Estrazione del YYYY-MM-DD`: read as the extraction date and
   checked against the date in the file name. The file name is the extraction
   date (published the day after).
3. **Header**: located, delimiter taken from it (`;` or `|`), column names
   checked (case/space-insensitive: `idImpianto`, `Idimpianto`, `Id impianto` are the same column).
4. **Rows**: split on the delimiter; a row with the wrong number of fields is
   repaired if it can be done unambiguously, otherwise rejected (section 4).

Row level:

5. **Text**: whitespace runs collapsed, leading/trailing spaces removed,
   typographic quotes normalised, empty string → empty, literal `NULL` → empty.
6. **Scope**: registry rows kept if `Provincia` is GO/PN/TS/UD; price rows kept
   if their station is in that registry.
7. **Registry duplicates**: identical rows dropped; a second different row for
   the same `idImpianto` rejected.
8. **Price duplicates**: identical rows dropped; for the same
   station × fuel × self/served, the most recent `dtComu` is kept, the older rejected.
9. **Types**: `station_id` integer; `price` 3 decimals; `self_service` 0/1;
   `price_reported_at` ISO 8601 (`YYYY-MM-DDTHH:MM:SS`, Europe/Rome local time as published);
   latitude/longitude decimal degrees as published.
10. **Joins**: the fuel name lookup `docs/fuel_name_map.csv` (adds `fuel_class`,
    `fuel_standard_name`, exact match on the published name) and the
    registry of the same day (station columns).
11. **QC flags** (`qc_flags`, comma separated, empty = no remark). Rows are
    flagged, never altered or dropped, for:

| Flag | Meaning | Rows |
|---|---|---|
| dtcomu_older_than_1y | price last reported more than 365 days before the extraction date | 167,712 |
| dtcomu_after_extraction_8am | price reported after 08:00 of the extraction date (the snapshot is at 08:00) | 62,823 |
| fuel_unmapped | fuel name not in `docs/fuel_name_map.csv` | 48,016 |
| price_placeholder | 0.000 or 0.001, or a repeated-digit price ≥ 5 (8.888, 9.999) | 1,263 |
| coords_missing | latitude or longitude empty (including literal `NULL`) | 742 |
| price_out_of_range | outside 0.40-5.00 EUR and not a placeholder | 394 |
| registry_from_other_day | station absent from that day's registry: station columns from another day of the quarter | 277 |
| dtcomu_date_only | `dtComu` without a time: written as 00:00:00 | 35 |
| coords_outside_italy | coordinates outside the Italy bounding box | 12 |
| station_row_repaired, price_row_repaired, coords_invalid, dtcomu_invalid, station_missing | defined, no FVG row has them | 0 |

## 4. UNORDINARY: specific cases

Counts are rows of the national files unless marked FVG.

| # | Case | When | Count | Handling |
|---|---|---|---|---|
| 1 | No `Estrazione del` line | 2015-01-01 to 2015-02-25 | 54 days, both datasets | date taken from the file name |
| 2 | Station id header spelled `Id impianto` / `Idimpianto` | registry 2015-01-01 to 2015-10-07 | 278 files | names compared ignoring case and spaces |
| 3 | Delimiter `\|` instead of `;` | archives from 2026-01-01 (2026 Q1 re-exported), live files from 2026-02-10 | 274 days | delimiter read from the header |
| 4 | Text `\| gestori.prezzibenzina.it` appended inside registry values (adds fields) | registry, 2026 | 18,457 | removed |
| 5 | HTML entities (`&#039;` for `'`): the `;` of the entity splits the field | registry 2022-2024 | 11,735 | decoded before splitting |
| 6 | Delimiter inside a text value (operator, name, address) | registry 2015, 2022-2026; prices 2022 | 1,703 registry rows + 1 price row, national; 0 in FVG | repaired: fields re-anchored on `Tipo Impianto` (closed set of 4 values), extra pieces joined back |
| 7 | Corrupted lines: one truncated (`55220;Benzina;1.`), two records merged in one, one with no visible text | prices 2022-12-27 | 3 lines, national | rejected; kept verbatim in `rejected_rows.tsv` |
| 8 | Empty files (0 bytes) | 2015-01-14, 2015-01-15 (both datasets), 2016-06-01 (registry; no price file) | 5 files | day without prices |
| 9 | Stub files: 8,216 bytes of 315 `Estrazione del` lines, no data | prices 2019-10-03, 2019-10-04; both datasets 2020-05-07, 2020-12-25, 2021-02-20, -21, -22, 2021-03-09 | 14 files | status `preamble_only`, not used; a usable copy in the same archive is used instead (see 10) |
| 10 | Two files for the same day in one archive | registry 2020-05-07, 2021-02-20, -21, -22, 2021-03-09, 2022-07-08; prices 2020-09-09, 2021-02-22, 2021-03-09, 2022-07-08 | 10 days | the later usable copy is used; when both copies are usable they are byte-identical (checked 2020-09-09, 2022-07-08); the replaced file gets status `superseded` |
| 11 | 115 repeated `Estrazione del` lines before the header | prices 2020-06-23 | 1 file | skipped, file used |
| 12 | `dtComu` as `YYYY-MM-DD HH:MM:SS` instead of `DD/MM/YYYY HH:MM:SS` | prices 2022-12-21, -22, -23 (correction zip; same rows as the archive) | 5,786 FVG rows | both formats read |
| 13 | Correction for a day missing from the archive | prices 2025-01-11 (`_rev4.csv`) | 1 file | correction used |
| 14 | Same registry line repeated | 2015 | 855 lines national, 171 FVG | duplicates dropped |
| 15 | Literal `NULL` as a value (mostly coordinates) | registry 2015-2022 | 478 FVG values | emptied |
| 16 | Prices of stations missing from that day's registry | 2015-2023, none since 2024 | 207,172 rows national (152,951 in 2015) | outside FVG: left out (province unknown); FVG: 277 rows, flag `registry_from_other_day` |
| 17 | Same price line repeated | 2015, 2019, 2022 | 8 lines national | duplicates dropped |
| 18 | Placeholder prices | all years | 0.001 × 1,231, 0.000 × 25, 8.888 × 7 (FVG) | flagged `price_placeholder` |
| 19 | No file in any source | 2018-01-29, 2022-03-15, 2022-03-16, 2026-09-05 | 4 days | day without prices |

## 5. Days without prices

74 of 4,354 days have no prices:

- **13 days without a usable price file in any source**: 2015-01-14,
  2015-01-15, 2016-06-01 (empty or absent), 2019-10-03, 2019-10-04,
  2020-05-07, 2020-12-25, 2021-02-20, 2021-02-21 (stubs only), 2018-01-29,
  2022-03-15, 2022-03-16, 2026-09-05 (no file).
- **61 days from 2026-10-01 to 2026-12-01**: 2026 Q4 is not archived yet and
  the live file holds only the latest day (kept from 2026-12-02 on). They are
  filled when MIMIT publishes the 2026 Q4 archive (early 2027); run the build
  daily until then.

Recovered by reading stubs, duplicate files and repeated preambles as in
section 4 (cases 9-11): 2020-06-23, 2021-02-22, 2021-03-09.

## 6. Columns

| Column | From | Notes |
|---|---|---|
| extraction_date | file name / preamble | the day the data refers to, 08:00 snapshot |
| station_id | idImpianto | MIMIT station id, stable over time |
| fuel_name | descCarburante | as published (about 30 variants of 8 fuels, often brand names) |
| fuel_class, fuel_standard_name | `docs/fuel_name_map.csv` | e.g. petrol / E5; empty if the name is not in the map (flag `fuel_unmapped`) |
| price | prezzo | EUR per litre (per kg for CNG and LNG) |
| self_service | isSelf | 1 self-service, 0 served |
| price_reported_at | dtComu | when the operator last reported this price |
| operator, brand, station_type, station_name, address, municipality, province, latitude, longitude | Gestore, Bandiera, Tipo Impianto, Nome Impianto, Indirizzo, Comune, Provincia, Latitudine, Longitudine | registry of `registry_date` |
| registry_date | | date of the registry row used (normally = extraction_date) |
| source_prices, source_registry | | `archive:YYYY_Q`, `correction:<zip>` or `live:<file>` |
| qc_flags | | see section 3 |

## 7. Open points for the standardization phase

1. **Unmapped fuel names** (48,016 rows: `Gasolio Speciale` 22,569, `R100` 11,703, `Diesel e+10` 11,366, `Benzina Speciale` 2,371, `Gasolio Spciale` 7): decide their class and add them to `docs/fuel_name_map.csv`.
2. **municipality**: free text, upper case, variants and accents
   as published. Proposal: join to ISTAT municipality codes.
3. **brand / operator**: free text, many spellings of the same company.
4. **station_type**: four values (`Altro` 50 %, `Stradale`, `Strada Statale`, `Autostradale`);
   `Altro` is the most common and says little.
5. **Placeholder prices** (0.000, 0.001, 8.888, 9.999) and **stale prices**
   (`dtcomu_older_than_1y`): flagged only. Decide whether analyses exclude them.
6. **Coordinates**: missing for some stations on some days; not checked
   against the municipality.

## 8. One day at a time

`src/build_fuel_day.py --date YYYY-MM-DD` applies the same code to the two
files of one day and writes `data/fuel_prices_days/fuel_prices-YYYYMMDD.tsv`
in the same format. `tests/test_one_day.py` checks it on 11 days covering every
format era, source and case 9-12 above: its output equals the database rows
of each day (11 passed, 3 min for all).

Speed: a quarterly archive is one gzip stream with no index, so a past day
needs the archive bytes up to that day's file (on average half of the ~60 MB
price and ~115 MB registry archives). They are fetched as byte ranges on 8
connections per file (about 2× one connection) and the two files at once:
a mid-quarter day takes about 25 s. Future days need only the live files
(about 10 MB, a few seconds): run the script daily.
