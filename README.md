# MDMC-fuel-prices

**The Price Is (Not Always) Right: detecting stale and implausible fuel prices in Italian open data.**

Every Italian fuel station must report its prices to the Ministry of Enterprises
and Made in Italy (MIMIT), which publishes them daily as open data. This project
downloads those files, cleans them, rates how far each station's prices can be
trusted, loads them into a database and serves them through an API and a map.
It started with Friuli Venezia Giulia (provinces GO, PN, TS, UD) and can be run
for all of Italy.

![The map: stations of Friuli Venezia Giulia coloured by price, cheapest listed first](docs/map_screenshot.jpg)

## Run the web app

You need **Git** and **Docker** (with Docker Compose).

1. **Get the code**

   ```
   git clone https://github.com/shreyansh-a/MDMC-fuel-prices.git
   cd MDMC-fuel-prices
   ```

2. **Create the settings file**

   ```
   cp deploy/.env.example deploy/.env
   ```

   Open `deploy/.env` and replace the two passwords
   (`POSTGRES_PASSWORD` and `FUEL_PRICES_READER_PASSWORD`).

3. **Start it**

   ```
   docker compose -f deploy/compose.yaml up -d --build
   ```

4. **Wait for the first data load**

   ```
   docker compose -f deploy/compose.yaml logs -f worker
   ```

   The first start downloads the price history (a few minutes) and the road
   map used by **Best stations nearby** (about 10 minutes). Press `Ctrl+C` to
   stop watching (the app keeps running).

5. **Open the map** at <http://127.0.0.1:8000/>

   Prices are updated every day without you doing anything.

## Stop it

```
docker compose -f deploy/compose.yaml down
```

The data is kept: step 3 starts it again.

More details (all settings, health checks, reset): [docs/server.md](docs/server.md).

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
- **Check locations**: flag stations whose registered coordinates look wrong.
- **Store and serve**: a normalized PostgreSQL database, updated every day by a
  worker, with a read-only JSON API, a map to search prices by day, fuel and place,
  and monthly price trends by province.
- **Analyse**: notebooks on price levels, anomalies and how often stations update.

## Some findings (FVG)

- 8.6 million price rows from 1,120 stations, 2015–2026; 96.7% need no correction
  ([data sanification report](docs/data_sanification_report.md)).
- Placeholder prices such as 8.888 €/l appear in the data and are hidden by default.
- In 2026 Q3 the median station reports on 3.8 days a week and changes a price on
  2.4; only 3% report every day
  ([update_frequency.ipynb](visualization/update_frequency.ipynb)).

## Work with the data

Without Docker: Python 3.12 or newer, with the packages in [requirements.txt](requirements.txt):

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

The team's running log of who did what is in [docs/CHANGELOG.md](docs/CHANGELOG.md).
