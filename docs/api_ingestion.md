# MIMIT data access: how the files are fetched

MIMIT (Ministero delle Imprese e del Made in Italy) publishes the fuel prices as
open data. There is no query API: everything is a static file, so "the API" is a
small set of URLs, file names and conventions. This page is the reference for
them. The diagram of the flow is [`api_ingestion.dot`](api_ingestion.dot)
(render command in its header; the PNG is gitignored). The format problems found
in the files are in the [sanification report](data_sanification_report.md#3-ordinary-applied-to-every-file);
the columns are in [`fuel_prices_metadata_english_only.md`](fuel_prices_metadata_english_only.md).

## Datasets

| Dataset | Content | One row per |
|---|---|---|
| `prezzo_alle_8` | prices in force at 08:00 | station, fuel, service mode (`isSelf`) |
| `anagrafica_impianti_attivi` | station registry (operator, brand, address, province, coordinates) | active station |

Both are national. Prices have no province column, so a province filter is
applied through the registry of the same day.

## Sources

| Source | URL | Covers | Published |
|---|---|---|---|
| Live files | `https://www.mimit.gov.it/images/exportCSV/{dataset}.csv` | the latest day only | every morning, about 08:45 Rome time, for the day before |
| Quarterly archives | `https://opendatacarburanti.mise.gov.it/categorized/{dataset}/{year}/{year}_{quarter}_tr.tar.gz` | one CSV per day, 2015 Q1 onwards | some weeks after the quarter ends |
| Correction zips | linked from the [daily page](https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti) | replace specific days (2022-12-21 to 23, 2025-01-11) | ad hoc |

The URL templates are `ingest.LATEST_URL` and `ingest.ARCHIVE_URL`; the daily
page and the correction links are read by `build_fuel_db`. The archive of a
quarter does not exist until it is published (HTTP 404, reported as
"not archived yet"). The current quarter is therefore only available day by day,
through the live file: a day not fetched on its day is lost until the archive
appears.

Priority when sources overlap: correction, then archive, then live.

## Conventions

- **Extraction date.** The first line of every file is `Estrazione del
  YYYY-MM-DD`: the day the prices are in force (08:00). The file for day D
  appears on the morning of D+1. Files are named by this date, never by the
  download date: `prezzo_alle_8-YYYYMMDD.csv`, so live and archived copies of
  the same day have the same name. The first 54 days of 2015 have no such line:
  the date comes from the archive member name.
- **Delimiter.** `;` until 2026-02-10 (live) or the 2026 Q1 re-export
  (archives), `|` after. Always read it from the header, never assume it.
- **Scope suffix.** Filtered downloads carry the provinces in the name:
  `prezzo_alle_8-20261208-GO_PN_TS_UD.csv`. The source only offers national files,
  so a filtered download still streams the whole file and writes the kept rows.
- **Raw files are never modified.** What is saved is what MIMIT sent.

## The three download paths

| Script | Source | Use |
|---|---|---|
| `src/fetch_mimit.py` | live files | the daily fetch: validated, idempotent, with a manifest; for cron. Also used by `build_fuel_day.py` (`latest_day`, `fetch_live`), so the daily pipeline downloads live files the same way |
| `src/ingest.py` | live file, one archived day, or a whole archived quarter (`--quarter`) | exploration and analysis notebooks; `--fvg` / `--provinces` filter |
| `src/build_fuel_db.py`, `src/backfill_relational.py` | archives, corrections, live | full history; download archives in 4 MiB range requests, 8 connections |

### `fetch_mimit.py` (daily)

1. `GET` the live URL. Retries connection errors, timeouts, HTTP 429/5xx and
   bodies shorter than `Content-Length`, up to 4 times, waiting 2, 4, 8, 16 s
   (or the server's `Retry-After` if longer). Other HTTP errors (404, 403) are
   not retried. Timeouts: 15 s to connect, 120 s to read.
2. Check the file: the `Estrazione del` line, a header, at least 100 rows
   (a national file has tens of thousands; fewer means a truncated download).
3. Save as `data/raw/live/<dataset>-YYYYMMDD.csv`. A day already on disk is never
   overwritten: identical bytes are `unchanged`; different bytes are kept next to
   it as `<dataset>-YYYYMMDD.<sha256[:8]>.csv` (`revised`) with a warning.
4. Append one line per attempt to `data/raw/live/manifest.jsonl`: time, URL,
   extraction date, bytes, rows, sha256, status.

| Status | Meaning | Exit code |
|---|---|---|
| `new`, `unchanged` | fine | 0 |
| `revised` | same day, different bytes | 1 |
| `stale` | extraction date more than `--max-lag-days` (2) old | 1 |
| `invalid` | failed the check, not saved | 1 |
| `error` | not reachable after the retries | 1 |

`--wait 90` polls every `--poll-minutes` until both files carry yesterday's date,
for a cron job shortly before the publication time. If the two files carry
different days, the summary warns to wait and retry.

### Archives (`ingest.py --quarter`, `build_fuel_db.py`)

An archive is a `.tar.gz` of daily CSVs, several hundred MB. `ingest.py` streams
it once per dataset and writes the days it keeps. `build_fuel_db.py` downloads it
with range requests so an interrupted transfer resumes (6 attempts, waiting 30
to 150 s, about 7 minutes of outage). A finished quarter pass leaves
`<dataset>-YYYYQN[-PROV].done`, so the archive is not downloaded again.

## Known gaps and quirks

- Days with no usable price file in any source: 2015-01-14, 2015-01-15,
  2016-06-01, 2019-10-03, 2019-10-04 and others (list in the sanification report).
- 2026-09-05 is missing from the 2026 Q3 archive.
- Some archive days are stubs, with the usable copy later in the same archive
  (2021-02-22); some days repeat the `Estrazione del` line over 100 times before
  the header (2020-06-23).
- A live file can be republished the same day with different content: `fetch_mimit`
  keeps both copies.
- Every request sends the `User-Agent` from `ingest.HEADERS`.

## Politeness

Static files from a public service: a daily fetch is two small requests. A
backfill streams the whole history, so run it once, keep the raw archives
(`--keep-raw`) if it will be repeated, and use `--jobs` moderately.
