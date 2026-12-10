# MDMC-fuel-prices

**The Price Is (Not Always) Right: detecting stale and implausible fuel prices in Italian open data.**

Every Italian fuel station must report its prices to the Ministry of Enterprises
and Made in Italy (MIMIT), which publishes them daily as open data. This project
downloads those files, cleans them, rates how far each station's prices can be
trusted, loads them into a database and serves them through an API and a map.
It started with Friuli Venezia Giulia (provinces GO, PN, TS, UD) and can be run
for all of Italy.

## What it does

```
MIMIT open data ──► download ──► clean ──► station flags ──► PostgreSQL ──► API + map
 (daily files,      ingest.py    build_fuel_db.py   station_flags.py   relational    Django,
  quarterly         fetch_mimit  build_fuel_day.py                     schema        Leaflet
  archives)
```

- **Download**: the daily files (`prezzo_alle_8`, prices in force at 08:00, and
  `anagrafica_impianti_attivi`, the station list), live or from the quarterly archives.
- **Clean**: fix technical defects in the raw files and record every decision; raw
  files are never modified.
- **Rate stations**: flag stations whose prices have not been updated for more than
  7 days, or are implausibly far from nearby stations.
- **Store and serve**: a normalized PostgreSQL database, updated every day by a
  worker, with a read-only JSON API and a map to search prices by day, fuel and place.
- **Analyse**: notebooks on price levels, anomalies and how often stations update.

## Some findings (FVG)

- 8.6 million price rows from 1,120 stations, 2015–2026; 96.7% need no correction
  ([data sanification report](docs/data_sanification_report.md)).
- Placeholder prices such as 8.888 €/l appear in the data and are hidden by default.
- In 2026 Q3 the median station reports on 3.8 days a week and changes a price on
  2.4; only 3% report every day
  ([update_frequency.ipynb](visualization/update_frequency.ipynb)).

## Quick start

Python 3.12 or newer, with the packages in [requirements.txt](requirements.txt):

```
pip install -r requirements.txt
```

Download and analyse data:

```
python src/ingest.py --fvg                        # latest day, FVG stations
python src/ingest.py --quarter 2026Q3 --fvg       # a whole finished quarter
python src/daily_pipeline.py                      # latest day, cleaned and flagged
python src/station_flags.py --fvg                 # station flags, last two quarters
python -m pytest                                  # tests
```

Run the server (database, daily update worker, API and map) with Docker:

```
cp deploy/.env.example deploy/.env                # set the two passwords
docker compose -f deploy/compose.yaml up -d --build
```

The map is then at http://127.0.0.1:8000/ and the API at http://127.0.0.1:8000/api/.
On first start the worker loads the history, which takes a while; see
[docs/server.md](docs/server.md).

## Repository layout

| Folder | Contents |
|---|---|
| [`src/`](src/) | download, cleaning, flags, database and worker scripts (each runs from the command line and can be imported) |
| [`api/`](api/) | Django read-only API and the map page |
| [`deploy/`](deploy/) | Docker Compose: PostgreSQL with PostGIS, worker, API |
| [`visualization/`](visualization/) | Jupyter notebooks with the analyses |
| [`docs/`](docs/) | documentation, data schemas and metadata |
| [`tests/`](tests/) | tests (`python -m pytest`) |
| `data/` | downloaded and generated data (not in git) |

## Documentation

| Topic | |
|---|---|
| Data source and columns | [fuel_prices_metadata.md](docs/fuel_prices_metadata_english_only.md), [fuel_name_map.md](docs/fuel_name_map.md) |
| Downloading live files | [api_ingestion.md](docs/api_ingestion.md) |
| Cleaning | [data_sanification_report.md](docs/data_sanification_report.md) |
| Station flags | [station_flags.md](docs/station_flags.md) |
| Daily pipeline | [daily_pipeline.md](docs/daily_pipeline.md) |
| Database | [relational_db.md](docs/relational_db.md) |
| Server | [server.md](docs/server.md) |
| API and map | [api.md](docs/api.md), [map.md](docs/map.md), [django_architecture.md](docs/django_architecture.md) |

## Data source

Fuel prices and station registry: [MIMIT open data](https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti),
with the [historical archive](https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-archivio-prezzi).
A new day is published each morning around 08:45 Rome time.

## Team

MDMC applied AI project: Shreyansh Agrawal, Sergio Senci, Peace Udoka Success,
Federica Conte, Abasitewen.

## Activity log

- 2026-12-02 ingest: raw files to data/
- 2026-12-02 validate.py: checks vs docs yaml
- 2026-12-02 raw anagrafica: 116 rows bad '|'
- 2026-12-02 raw: idImpianto, unsorted, spaces
- 2026-12-02 curate.py: data/curated/ by extr.
- 2026-12-02 rm '| gestori.prezzibenzina.it'
- 2026-12-02 trim spaces/tabs/quotes, ''->null
- 2026-12-02 rename idimpianto, sort per docs
- 2026-12-02 curated: 0 FAIL, 6 WARN left
- 2026-12-02 open: fuel names, price outliers
- 2026-12-02 docs/actual_schema.json: observed
- 2026-12-02 metadata yaml 1.2 + md: observed
- 2026-12-02 curate: same opts as ingest (--fvg)
- 2026-12-02 raw files named by extraction date
- 2026-12-03 ingest --quarter: whole quarter, 1 pass
- 2026-12-03 2026 Q3 FVG: 91 days, no 09-05 file
- 2026-12-03 update_frequency.py: reports vs changes
- 2026-12-03 visualization/update_frequency.ipynb
- [ssenci97] download metadata, bilingual translation, machine and human readable formats. Original kept (see folder: `docs`)
- [ssenci97] Data was downloaded. Claude opus 5.5 was used to redact bilingual documents in both machine readable (.json) and human readable (.md)
- 2026-12-02 docs/fuel_name_map.csv: EN 16942
- 2026-12-02 visualization_standardized.ipynb
- 2026-12-03 ingest --quarter: 1 pass/archive
- 2026-12-03 station_anomalies.ipynb: Q3 FVG
- 2026-12-03 station_flags.py: flags, Q2->Q3
- 2026-12-03 flags: no motorway peers; band 30%
- 2026-12-03 merge station_analysis + data_sanification
- 2026-12-03 daily_pipeline.py: day prices + Q flags
- 2026-12-03 docs/fuel_prices_flagged_metadata: schema
- 2026-12-04 docs/fuel_prices_relational_metadata: 12 tables, normalized
- 2026-12-04 build/daily_relational_db.py: sqlite
- 2026-12-04 daily_pipeline step 2: relational db
- 2026-12-09 relational db: SQLite -> PostgreSQL (one schema per scope)
- 2026-12-09 catchup_relational.py: archived quarters after the backfill; daily flags from the db
- 2026-12-09 server: deploy/ (Docker Compose: PostgreSQL + worker), server_worker.py; docs/server.md
- 2026-12-09 api/: Django read-only JSON API (prices by date and area, stations); docs/api.md
- 2026-12-09 api/prices/ui/: map page (Leaflet) at /, search by day, fuel and area; docs/map.md
- 2026-12-09 docs/django_architecture.md: how the Django API and map are organised
