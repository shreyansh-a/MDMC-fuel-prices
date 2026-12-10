# Server: PostgreSQL and the update worker

[`deploy/compose.yaml`](../deploy/compose.yaml) runs three containers:

| Service | What it does |
|---|---|
| `db` | PostgreSQL 17 with PostGIS. The data lives in the `pgdata` volume. |
| `worker` | [`src/server_worker.py`](../src/server_worker.py): loads the history on first start, then updates the database every day. The raw files, reports, status and road network are in the `fuel_data` volume (`/app/data`). |
| `api` | The [map](map.md) at `http://127.0.0.1:8000/` and the [API](api.md) at `http://127.0.0.1:8000/api/` (Django with gunicorn), reading the database as the read-only user `fuel_reader`, and the road network of [`/api/optimal`](api.md#get-apioptimal) from the `fuel_data` volume (read only). |

## What the worker does

1. **First start (bootstrap).** If the schema `fuel_prices_relational` does not
   exist, [`backfill_relational.py`](../src/backfill_relational.py) loads every
   day from `FUEL_PRICES_HISTORY_FROM` straight from the MIMIT archives. It is
   written as `fuel_prices_relational_part` and renamed at the end, so the API
   never sees a half-loaded database. If the worker stops or crashes during the
   load, the next start resumes it; quarters already loaded are kept.
2. **An update at once**, then **one every day at `FUEL_PRICES_DAILY_AT`** (Rome time):
   1. [catch-up](relational_db.md#catch-up-catchup_relationalpy): archived
      quarters the database lacks (usually nothing to do);
   2. the live files ([`fetch_mimit.py`](../src/fetch_mimit.py)); the scheduled
      update waits up to `FUEL_PRICES_WAIT_MINUTES` for yesterday's files,
      published around 08:45;
   3. [the daily pipeline](daily_pipeline.md): the latest day into the
      database, unless it is already there and the live files are unchanged.
      On the first load of a quarter it also rates the quarter just finished:
      the station flags and the [location check](station_flags.md#location-flag)
      (OpenStreetMap, about 10 minutes, once a quarter; saved in
      `/app/data/flags/station_locations-YYYYQN-<provinces>.csv`).

   A failed step does not stop the next one: the day is loaded even if the
   catch-up failed. A failed update, or yesterday's files not out yet, is
   retried every `FUEL_PRICES_RETRY_MINUTES` until the next scheduled update.
3. **Status and health.** `/app/data/server_status.json` holds the phase
   (`bootstrapping`, `updating`, `waiting`, `stopped`), the last update with
   each step's outcome, the last success and the next update. The container is
   `unhealthy` when no update has succeeded for 26 hours (always healthy while
   bootstrapping).

4. **The road network**, once, in the background (see [below](#the-road-network)).

Only one worker runs per schema (a PostgreSQL advisory lock). `docker stop`
ends the worker after the step it is running (2 minutes of grace); an
interrupted load is redone by the next update.

## Start it

```
cp deploy/.env.example deploy/.env      # set the two passwords (deploy/.env is gitignored)
docker compose -f deploy/compose.yaml up -d --build
docker compose -f deploy/compose.yaml logs -f worker
```

Settings, in `deploy/.env`:

| Variable | Default | |
|---|---|---|
| `POSTGRES_PASSWORD` | (required) | password of the database user `fuel` (the worker) |
| `FUEL_PRICES_READER_PASSWORD` | (required) | password of the read-only user `fuel_reader` (the API) |
| `FUEL_PRICES_HISTORY_FROM` | `2015-01-01` | first day loaded on first start |
| `FUEL_PRICES_PROVINCES` | `GO PN TS UD` | province codes, or `ALL` for Italy |
| `FUEL_PRICES_DAILY_AT` | `09:00` | daily update, Rome time |
| `FUEL_PRICES_WAIT_MINUTES` | `90` | how long the daily update waits for yesterday's files |
| `FUEL_PRICES_RETRY_MINUTES` | `60` | retry interval after a failed update |
| `FUEL_PRICES_JOBS` | `2` | quarters downloaded and sanified at once on first start |
| `FUEL_PRICES_ROAD_MAP` | `1` | `0`: the worker does not download the road network |
| `FUEL_PRICES_API_PORT` | `8000` | API port, on 127.0.0.1 only |
| `FUEL_PRICES_API_WORKERS` | `3` | gunicorn worker processes |
| `FUEL_PRICES_API_ALLOWED_HOSTS` | `localhost 127.0.0.1` | host names the API answers to |
| `FUEL_PRICES_UI_TILE_URL`, `FUEL_PRICES_UI_TILE_ATTRIBUTION` | OpenStreetMap | map tiles of the [map](map.md#map-tiles) |

### Test run: the current quarter and the two before it

`deploy/.env.example` sets `FUEL_PRICES_HISTORY_FROM=2026-04-01`: 2026 Q2 and Q3
come from their archives (2026-09-05 is missing from the Q3 archive), and Q4
from the first day the server runs. **October and November 2026 cannot be
loaded yet**: the live files hold only the latest day, and the Q4 archive is
published some weeks into 2027. The daily catch-up then loads it by itself,
replacing the Q4 days loaded from live files and filling the gap.

The history is loaded only when the schema does not exist: changing
`FUEL_PRICES_HISTORY_FROM` later has no effect. To start over with a longer
history, see [Reset](#reset).

## Operate it

```
docker compose -f deploy/compose.yaml ps                                   # health
docker compose -f deploy/compose.yaml exec worker python src/server_worker.py health
docker compose -f deploy/compose.yaml exec worker cat /app/data/server_status.json
docker compose -f deploy/compose.yaml exec db psql -U fuel -d fuel_prices \
    -c "SELECT max(extraction_date), count(*) FROM fuel_prices_relational.daily_detail"
```

To force an update now, restart the worker: every start runs one at once.
`server_worker.py update` and `bootstrap` take the same lock as the running
loop, so run them by hand only with the loop stopped:

```
docker compose -f deploy/compose.yaml stop worker
docker compose -f deploy/compose.yaml run --rm worker python src/server_worker.py update
docker compose -f deploy/compose.yaml start worker
```

Useful files in the `fuel_data` volume: `raw/live/manifest.jsonl` (every
download attempt), `fuel_prices_flagged/` (the flagged day tables),
`backfill_work/qc/` and `catchup_work/qc/` (sanification reports of the
archive loads).

### The read-only user of the API

[`deploy/db-init/10-reader-role.sh`](../deploy/db-init/10-reader-role.sh)
creates `fuel_reader` (SELECT only, read-only transactions) when the `pgdata`
volume is created. It also grants, by default, every schema and table the
worker creates later, so a rebuild needs nothing else. For a volume created
before the script existed, or after changing `FUEL_PRICES_READER_PASSWORD`,
run it by hand (it is idempotent):

```
docker compose -f deploy/compose.yaml exec db bash /docker-entrypoint-initdb.d/10-reader-role.sh
```

The API and the map are published on `127.0.0.1` only. To serve them on the
internet, put a reverse proxy with HTTPS in front (nginx, Caddy), add the public
host name to `FUEL_PRICES_API_ALLOWED_HOSTS`, and for more than light use set a
tile provider of your own ([map.md](map.md#map-tiles)).

### The road network

[`/api/optimal`](api.md#get-apioptimal), the best stations by price and driving
distance on the map, routes on the OpenStreetMap roads of Friuli Venezia Giulia:
`/app/data/osm/fvg_drive.graphml` in the `fuel_data` volume (about 100 MB). The
worker downloads it on its first start, in the background (about 10 minutes,
from OpenStreetMap's Overpass service; the prices do not wait for it). A failed
download is logged and retried on the next start. It is downloaded only for
the FVG provinces. To download it, or refresh it, by hand:

```
docker compose -f deploy/compose.yaml run --rm worker python src/optimal_station.py download-map --force
docker compose -f deploy/compose.yaml restart api
```

The API loads it when it starts (gunicorn `--preload`, about 10 s and 1 GB,
shared by its workers). If the file appears while the API is running, each
worker loads its own copy at its first route search: restart the `api` service
once the worker logs `road network: ... ready` to share it again. Until then,
`/api/optimal` answers 503 and the rest of the map works as before.

### Reset

To reload everything (e.g. a longer history): stop the worker, drop the schema,
start again.

```
docker compose -f deploy/compose.yaml stop worker
docker compose -f deploy/compose.yaml exec db psql -U fuel -d fuel_prices \
    -c "DROP SCHEMA fuel_prices_relational CASCADE; DROP SCHEMA IF EXISTS fuel_prices_relational_part CASCADE"
docker compose -f deploy/compose.yaml up -d worker
```

`docker compose -f deploy/compose.yaml down -v` removes the volumes too: the
database and every downloaded file.

## Without Docker

The worker runs the same on any machine with Python and a PostgreSQL server:

```
pip install -r deploy/requirements-server.txt
export FUEL_PRICES_DATABASE_URL=postgresql://user@localhost/fuel_prices
FUEL_PRICES_HISTORY_FROM=2026-04-01 python src/server_worker.py run
```

Tests: `tests/test_server_worker.py` (schedule, health, update steps, the loop;
bootstrap and lock with `FUEL_PRICES_TEST_DATABASE_URL`).
