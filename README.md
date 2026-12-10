# MDMC-fuel-prices

Daily fuel prices of Italy (MIMIT open data) on a map.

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
