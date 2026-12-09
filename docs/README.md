# Fuel prices pipeline: overview

The pipeline turns MIMIT's daily open data on Italian fuel prices into a
cleaned PostgreSQL database. A worker keeps the database up to date, and a
read-only API and a map page serve it. Around any point, the map also
finds the best stations to drive to, by price and road distance. It all runs
in Docker ([server.md](server.md)).

```
MIMIT website ──► fetch / ingest ──► clean one day ──► add station ratings ──► PostgreSQL ──► API ──► map
 (daily files +    (raw files,        (quality flags,    (from the previous      (one schema    (JSON)   (Leaflet)
  quarterly         unchanged)         fuel standards,    quarter)                per scope)   ▲
  archives)                            registry join)                                          │
                                                                                               │
OpenStreetMap ──► road network of FVG (downloaded once) ──► best stations ─────────────────────┤
Photon, Nominatim ──► addresses typed in the map's search bar ─────────────────────────────────┘
```

- [1. Source](#1-source-mimit-open-data) · [2. Download](#2-download) ·
  [3. Cleaning](#3-cleaning-one-day) · [4. Station ratings](#4-station-ratings-once-a-quarter) ·
  [5. Database](#5-postgresql-database) · [6. Server](#6-the-server) ·
  [7. API](#7-api) · [8. Map](#8-map) · [9. Best station](#9-best-station-by-price-and-distance)
- [Timeline of one day](#timeline-of-one-day) · [Test run](#test-run-fvg-from-2026-04-01) ·
  [Where the data is](#where-the-data-is) · [All the docs](#all-the-docs)

## 1. Source: MIMIT open data

MIMIT publishes two files every day
([source page](https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti)):

- **`prezzo_alle_8.csv`**: every station's prices in force at 08:00;
- **`anagrafica_impianti_attivi.csv`**: the station registry (name, brand,
  address, coordinates, type).

The file for day D comes out the next morning, around 08:45 Rome time. The live
address only ever holds the **latest** day. Past days are only available once
MIMIT publishes a **quarterly archive**, after the quarter ends.

Columns: [fuel_prices_metadata_english_only.md](fuel_prices_metadata_english_only.md).

## 2. Download

There are two ways in ([api_ingestion.md](api_ingestion.md)):

- **Live files**, [`fetch_mimit.py`](../src/fetch_mimit.py): retries, a check
  that the file is the expected day, saving to `data/raw/live/` unchanged, and
  one line per attempt in a manifest. It can poll until the new day is
  published.
- **Quarterly archives**, [`ingest.py`](../src/ingest.py): the past days, used
  for the first load and the catch-up.

Raw files are never modified.

## 3. Cleaning one day

[`build_fuel_day.py`](../src/build_fuel_day.py) cleans each day's two files and
joins them into one table: one row per station, fuel and service mode.

- **Quality flags**: placeholder prices (8.888) and prices outside
  0.40–5.00 €; report times that are missing, more than a year old, or after
  08:00 of the day; missing coordinates or coordinates outside Italy; registry
  rows taken from another day. Rows are **flagged, never deleted or changed**
  ([data_sanification_report.md](data_sanification_report.md)).
- **Fuel standards**: MIMIT's many fuel names ("Gasolio", "Blue Diesel",
  "HiQ Perform+"...) are mapped to EN 16942 standards (E5, B7, XTL, LPG, CNG,
  LNG) through [fuel_name_map.csv](fuel_name_map.csv) ([fuel_name_map.md](fuel_name_map.md)).

## 4. Station ratings, once a quarter

[`station_flags.py`](../src/station_flags.py) checks every station on every day
of a finished quarter ([station_flags.md](station_flags.md)):

- **not updated**: a price was last reported more than 7 days earlier;
- **implausible**: a price is outside 0.50–5.00 €, or more than 15% from the
  median of comparable prices that day.

A station that fails on at least 50% of its days is rated **untrustworthy**. A
station already flagged in the quarter before stays flagged until its share
drops below 30%.

**A day always shows the rating of the previous quarter**, because the current
quarter isn't finished yet. The daily table with the ratings added is described
in [fuel_prices_flagged_metadata_english_only.md](fuel_prices_flagged_metadata_english_only.md).

## 5. PostgreSQL database

[`build_relational_db.py`](../src/build_relational_db.py) defines the database
([relational_db.md](relational_db.md); tables and columns:
[fuel_prices_relational_metadata_english_only.md](fuel_prices_relational_metadata_english_only.md)):

- **Tables**: stations with versioned details (registry changes are kept with
  their valid dates), daily prices, quality flags, ratings per quarter, fuel
  standards, and the list of quarters loaded from archives.
- **Views**: e.g. `fuel_price_flat`, everything in one row.
- **One schema per region scope**: `fuel_prices_relational` is FVG.

Four scripts write to it:

| Script | When | What |
|---|---|---|
| [`backfill_relational.py`](../src/backfill_relational.py) | first start | loads the history from `FUEL_PRICES_HISTORY_FROM`, quarter by quarter, from the archives. It builds into `…_part` and renames it at the end, so nobody sees a half-loaded database; if interrupted, it resumes |
| [`daily_relational_db.py`](../src/daily_relational_db.py), via [`daily_pipeline.py`](../src/daily_pipeline.py) | daily | cleans the new day, attaches the previous quarter's rating, loads it; also writes TSV copies to `data/` ([daily_pipeline.md](daily_pipeline.md)) |
| [`catchup_relational.py`](../src/catchup_relational.py) | daily (usually does nothing) | when MIMIT archives a quarter the database lacks: replaces the days loaded from live files, fills the days that were missed, rates the quarter, and relinks the next quarter's days to the new rating |
| `build_relational_db.py` | by hand | full rebuild from a prepared table |

## 6. The server

[`deploy/compose.yaml`](../deploy/compose.yaml) runs three Docker containers
([server.md](server.md)):

- **`db`**: PostgreSQL 17 with PostGIS; the data lives in the `pgdata` volume.
- **`worker`** ([`server_worker.py`](../src/server_worker.py)):
  - if the schema doesn't exist, it runs the bootstrap (the backfill of step 5);
  - it then runs an update at once, and every day at **09:00 Rome time**:
    catch-up, then fetch the live files (waiting up to 90 minutes for
    publication), then the daily pipeline;
  - a failed update is retried hourly;
  - its status is in `data/server_status.json`, and the container is marked
    unhealthy after 26 hours without a successful update;
  - a database lock stops two workers from writing at once;
  - on its first start it also downloads the road network of FVG for
    [step 9](#9-best-station-by-price-and-distance), in the background (about
    10 minutes; the prices don't wait for it). `FUEL_PRICES_ROAD_MAP=0` turns
    this off.
- **`api`**: Django with gunicorn, connected as **`fuel_reader`**, a database
  user that can only read. It loads the road network from the `fuel_data`
  volume (read only) when it starts: about 1 GB of memory, shared by its
  processes.

## 7. API

`http://127.0.0.1:8000/api/` ([api.md](api.md); code organisation:
[django_architecture.md](django_architecture.md)):

| Endpoint | |
|---|---|
| `health`, `dates`, `fuels` | status, loaded days, fuel standards and classes |
| `prices` | one day as GeoJSON, by fuel, service, rectangle or circle, reliable stations only |
| `stations/<id>` | details, every price with its quality flags, rating |
| `stations/<id>/prices` | a station's price history |
| `optimal` | around a point, the stations worth driving to, ranked by price and road distance, with their routes ([step 9](#9-best-station-by-price-and-distance)) |
| `geocode` | addresses for the map's search bar: suggestions while typing (Photon), search on Enter (Nominatim) |

## 8. Map

`http://127.0.0.1:8000/` is a Leaflet page built only on the API
([map.md](map.md)):

- pick a day, fuel and area: the map view, or around a point chosen by a click,
  by typing an **address** (with suggestions), or by **Use my location**, which
  follows you and searches again every 200 m;
- stations are coloured by price, with untrustworthy ones outlined, and listed
  cheapest first; click a station for its details and a 90-day chart;
- around a point, the **five best stations** by price and road distance are
  shown above the list, with the route to the best one drawn on the map
  ([step 9](#9-best-station-by-price-and-distance));
- the search is kept in the address bar, so a view can be shared.

## 9. Best station by price and distance

[`src/optimal_station.py`](../src/optimal_station.py), served by
[`/api/optimal`](api.md#get-apioptimal):

1. it takes the stations within the radius (at most 25 km) in a straight line;
2. it finds the fastest route to each on the OpenStreetMap road network of
   Friuli Venezia Giulia, which gives the driving distance and time;
3. it ranks them by a score mixing the price rank and the distance rank: the
   map's **Best station** choice favours the cheapest, the closest, or a balance.

The road network (`data/osm/fvg_drive.graphml`, about 100 MB) is downloaded once
from OpenStreetMap, by the worker or with
`python src/optimal_station.py download-map`. Until it is there, `/api/optimal`
answers 503 and the rest of the map works as before. It covers FVG only.

## Timeline of one day

| When | What happens |
|---|---|
| 08:00 on day D | the prices are in force |
| ~08:45 on D+1 | MIMIT publishes them |
| 09:00 on D+1 | the worker fetches, cleans, rates (with the previous quarter's rating) and loads them; the API and the map show them at once |
| after the quarter ends | MIMIT publishes the archive; the catch-up replaces the live-loaded days with the archive versions, fills any missed days, and computes the quarter's rating, which the next quarter's days then show |

## Test run: FVG, from 2026-04-01

The test server loads only the current quarter and the two before it
(`FUEL_PRICES_HISTORY_FROM=2026-04-01` in
[`deploy/.env.example`](../deploy/.env.example)):

- 2026 Q2 and Q3 come from the archives (2026-09-05 is missing from MIMIT's Q3
  archive); Q4 from the first day the server ran (2026-12-08);
- **October and November 2026 cannot be loaded yet**: the live files only ever
  held the latest day, so these days wait for MIMIT's Q4 archive, which the
  catch-up then loads by itself.

## Where the data is

| Place | What |
|---|---|
| `data/raw/` | MIMIT files as downloaded, never modified (gitignored) |
| `data/fuel_prices_days/` | the cleaned day tables (TSV), with their QC and rejected rows |
| `data/flags/` | station ratings per quarter (CSV) |
| `data/fuel_prices_flagged/` | the day tables with the ratings added (TSV) |
| PostgreSQL, schema `fuel_prices_relational` | the database the API reads |
| `data/server_status.json` | the worker's status |
| `data/osm/` | the road network of FVG, for the best stations |

On the server, `data/` is the `fuel_data` volume and the database the `pgdata`
volume.

## All the docs

| Doc | About |
|---|---|
| [api_ingestion.md](api_ingestion.md), [api_ingestion.dot](api_ingestion.dot) | MIMIT sources and how the files are fetched (with a one-slide diagram) |
| [fuel_prices_metadata.md](fuel_prices_metadata.md), [fuel_prices_metadata_english_only.md](fuel_prices_metadata_english_only.md), [fuel_prices_metadata.yaml](fuel_prices_metadata.yaml), [Metadati_prezzi_carburanti_20260128.pdf](Metadati_prezzi_carburanti_20260128.pdf) | columns of the raw MIMIT files (bilingual, English, machine-readable, MIMIT's original) |
| [actual_schema.json](actual_schema.json) | the schema actually observed in the raw files |
| [data_sanification_report.md](data_sanification_report.md), [data_sanification_slides.pdf](data_sanification_slides.pdf) | the cleaning rules and their results on FVG |
| [fuel_name_map.md](fuel_name_map.md), [fuel_name_map.csv](fuel_name_map.csv) | fuel names to EN 16942 standards |
| [station_flags.md](station_flags.md) | the station ratings |
| [daily_pipeline.md](daily_pipeline.md) | the daily run |
| [fuel_prices_flagged_metadata_english_only.md](fuel_prices_flagged_metadata_english_only.md), [fuel_prices_flagged_metadata.yaml](fuel_prices_flagged_metadata.yaml) | the daily table with ratings |
| [relational_db.md](relational_db.md) | the PostgreSQL database: build, daily update, catch-up |
| [fuel_prices_relational_metadata_english_only.md](fuel_prices_relational_metadata_english_only.md), [fuel_prices_relational_metadata.yaml](fuel_prices_relational_metadata.yaml) | its tables and columns |
| [db_sample.tsv](db_sample.tsv) | a small sample used by the tests |
| [server.md](server.md) | Docker Compose, the worker, settings, the read-only user |
| [api.md](api.md) | the JSON API, including `/api/optimal` and `/api/geocode` |
| [django_architecture.md](django_architecture.md) | how the Django code is organised |
| [map.md](map.md) | the map page, including the address bar and the best stations |
