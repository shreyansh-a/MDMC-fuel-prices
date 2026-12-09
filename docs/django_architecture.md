# Django architecture of the API and the map

How the Django code in [`api/`](../api/) is organised. What the endpoints
return is in [api.md](api.md), the map page in [map.md](map.md), and the
deployment in [server.md](server.md).

The Django part is deliberately small. It is a **read-only** layer over a
database that the pipeline owns ([relational_db.md](relational_db.md)), so it
leaves out most of what Django normally brings: no admin, users, sessions,
forms or migrations, and no Django REST Framework.

- [Layout](#layout)
- [How a request flows](#how-a-request-flows)
- [The layers](#the-layers): [settings](#1-settings) · [models](#2-models) ·
  [queries](#3-queries) · [views](#4-views) · [map page](#5-the-map-page)
- [Deployment](#deployment)
- [Design choices](#design-choices)
- [Changing it](#changing-it)

## Layout

```
api/
├── manage.py                  # runserver, check (never migrate)
├── fuelapi/                   # the Django project: configuration only
│   ├── settings.py            # everything read from FUEL_PRICES_* environment variables
│   ├── urls.py                # /  →  map page;  /ui/…  →  page files;  /api/…  →  prices app
│   └── wsgi.py                # entry point for gunicorn
└── prices/                    # the single Django app
    ├── urls.py                # the 8 API routes
    ├── views.py               # read parameters → call queries → build JSON
    ├── queries.py             # raw SQL for the heavy queries
    ├── routing.py             # /api/optimal: road network + src/optimal_station.py
    ├── geocode.py             # /api/geocode: address suggestions (Photon) and search (Nominatim)
    ├── models.py              # unmanaged models mirroring the pipeline's tables
    ├── ui.py                  # view of the map page (+ security headers)
    └── ui/                    # index.html, app.js, app.css, vendor/leaflet/
```

## How a request flows

```
browser ──► gunicorn (3 worker processes, port 8000)
              └─► fuelapi.wsgi ─► middleware ─► fuelapi/urls.py
                    ├─ "/"        ─► prices/ui.py: index       → the HTML page
                    ├─ "/ui/…"    ─► django.views.static.serve → JS, CSS and Leaflet files
                    └─ "/api/…"   ─► prices/urls.py ─► views.py
                                          ├─ models.py  (ORM: small lookups)
                                          ├─ queries.py (raw SQL: map, station, history)
                                          │       └─► PostgreSQL, as fuel_reader (read-only)
                                          ├─ routing.py (road network in memory, optimal_station.py)
                                          └─ geocode.py (─► Photon, Nominatim: addresses)
```

The middleware is minimal:

| Middleware | Why |
|---|---|
| `SecurityMiddleware` | `X-Content-Type-Options: nosniff` and the `Referrer-Policy` header |
| `CommonMiddleware` | standard request handling |
| `XFrameOptionsMiddleware` | stops other sites from framing the pages |

There is no session, authentication or CSRF middleware. Nothing is signed,
nothing is stored, and only GET (and HEAD for the page) is accepted, so they
would have nothing to protect.

## The layers

### 1. Settings

[`api/fuelapi/settings.py`](../api/fuelapi/settings.py) reads everything from
environment variables, so the same code runs locally, in the tests and in
Docker (the variables are listed in [api.md](api.md#implementation)).

- **Connection.** The connection string is parsed with psycopg's
  `conninfo_to_dict`, so both URIs and `key=value` strings work. A missing
  password is read from `PGPASSWORD`.
- **Two options on every connection:**
  - `search_path=<schema>`: the SQL names tables without a schema, so pointing
    the API at another region is only a matter of `FUEL_PRICES_SCHEMA`;
  - `default_transaction_read_only=on`: a second guard on top of the read-only
    database user.
- **`INSTALLED_APPS = ["prices"]`** only, so Django has no tables of its own and
  `migrate` is never needed.
- **`CONN_MAX_AGE=60`** with health checks reuses connections across requests.
- **`SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"`**: tile
  servers such as OpenStreetMap's need the page's origin in the `Referer`
  ([map.md](map.md#map-tiles)).

### 2. Models

[`api/prices/models.py`](../api/prices/models.py) holds **unmanaged** models
(`managed = False`). The pipeline creates and owns the tables, so Django never
creates, migrates or changes them.

There are models only for the tables with a single-column primary key:
`FuelStandard`, `FuelName`, `QcFlag`, `PerformanceRun`, `DailyDetail`,
`ArchiveLoad`, `Station` and `StationVersion`. They are used for simple
lookups:

- the list of loaded days (`/api/dates`) and the fuels (`/api/fuels`);
- checking that a day or a station exists, and finding the nearest loaded days
  for a 404;
- the station version valid on a day.

A test (`test_models_match_the_schema_contract`) checks every model against
the database definition
([`fuel_prices_relational_metadata.yaml`](fuel_prices_relational_metadata.yaml)):
same columns, same order, same nullability. A change to the schema that the
models do not follow fails the tests.

### 3. Queries

[`api/prices/queries.py`](../api/prices/queries.py) runs the heavy reads as
**raw SQL**. Prices, quality flags and ratings span several tables with
composite keys, which the ORM handles poorly; SQL keeps them fast (under 30 ms
on the test run) and readable.

| Function | Used by |
|---|---|
| `day_prices` | `/api/prices`: prices joined with the station details valid that day, the fuel standards and the previous quarter's rating; filtered by fuel, service, area and reliability; marks suspect prices |
| `Box`, `Circle` | area filters: a rectangle, or a rectangle pre-filter plus the haversine distance |
| `station_day` | `/api/stations/<id>`, through the database view `fuel_price_flat`, which has every quality flag |
| `station_history` | `/api/stations/<id>/prices` |
| `latest_day`, `stations_without_location`, `price_stats` | helpers |

All values go in as SQL parameters, never pasted into the query text, so there
is no SQL injection. `PRICE_RANGE` (0.40–5.00 €) must equal the pipeline's
range in `build_fuel_db.py`; a test checks it.

### 4. Views

[`api/prices/views.py`](../api/prices/views.py) holds plain functions returning
`JsonResponse`; the routes are in
[`api/prices/urls.py`](../api/prices/urls.py). Every view but `health` is
wrapped by one `@api` decorator:

- **GET only:** other methods get 405.
- **Errors as JSON:**

  | Exception or error | Status |
  |---|---|
  | `BadRequest` (a parameter is missing or invalid) | 400 |
  | `NotFound` (unknown day or station; for a day, with the previous and next loaded days) | 404 |
  | `DatabaseError` | 503, logged |
  | `RoadMapUnavailable`, `GeocoderUnavailable` (no road network yet; address service down) | 503 |

- **Caching:** `Cache-Control: public, max-age=300`, since the data changes once
  a day.

Parameters are parsed by small helpers (`_date`, `_area`, `_standards`,
`_service`, `_flag`) that raise `BadRequest` with a message saying what was
expected. `_standards` resolves classes to standards (`fuel=diesel` becomes
B7 + XTL). The `prices` view then groups the SQL rows into one GeoJSON feature
per station, with summary statistics per fuel.

`health` sits outside the decorator so that it is never cached and reports a
database failure itself (`{"status": "error"}`, 503); Docker's health check
calls it.

### 5. The map page

[`api/prices/ui.py`](../api/prices/ui.py) serves the page of
[`api/prices/ui/`](../api/prices/ui/) at `/`.

- **Not a Django template.** `index.html` is a static file. The view only fills
  in the map-tile URL and credit (HTML-escaped) from the settings, and caches
  the result per process.
- **Security headers.** The view adds a strict Content-Security-Policy: the
  page can load only its own scripts and styles, call only its own origin
  (`/api/`), and show images only from itself and the tile server.
  `tile_origin` derives the tile server's origin from the URL template.
- **Static files.** `fuelapi/urls.py` maps `/ui/…` to Django's
  `django.views.static.serve`, limited to `api/prices/ui/`. That is enough for a
  handful of small files and needs no `collectstatic` or separate web server.
- **All logic in the browser.** `app.js` calls the JSON API like any other
  client, so the page has no special access to the server.

## Deployment

- **Process.** gunicorn runs `fuelapi.wsgi` with 3 worker processes
  (`FUEL_PRICES_API_WORKERS`), from the same Docker image as the update worker,
  started with a different command
  ([`deploy/compose.yaml`](../deploy/compose.yaml)).
- **Database user.** The API connects as `fuel_reader`, which has `SELECT` and
  nothing else ([server.md](server.md#the-read-only-user-of-the-api)).
- **Network.** It listens on `127.0.0.1:8000` only. Public access is meant to
  go through a reverse proxy with HTTPS
  ([server.md](server.md#the-read-only-user-of-the-api)).
- **Health.** Docker checks `/api/health`, which runs a real query.

## Design choices

| Choice | Why |
|---|---|
| The pipeline owns the data | Django never writes, migrates or defines the schema: one source of truth, the YAML definition, with tests holding the models to it |
| Read-only at every level | a database user with only `SELECT`, read-only transactions, GET-only views |
| Plain Django, not DRF | eight read-only endpoints need no serializers, viewsets or authentication |
| ORM for lookups, SQL for the heavy queries | each is used where it is clearer and faster |
| Stateless | no sessions or tables of its own, so gunicorn processes can be added freely |
| No front-end build | plain JavaScript and a vendored Leaflet: nothing to compile, and no files from a CDN |

## Changing it

- **A new endpoint:** a function in `views.py` decorated with `@api` that
  returns a dict, its SQL in `queries.py` (or the ORM for a simple lookup), a
  route in `prices/urls.py`, a test in
  [`tests/test_api.py`](../tests/test_api.py), and its section in
  [api.md](api.md).
- **A change to the database schema:** change the pipeline and the YAML
  definition first, then the unmanaged models and the SQL; the schema test shows
  what no longer matches. There are no Django migrations to write.
- **Check the configuration:** `python api/manage.py check`.
- **Run it locally:** see [api.md](api.md#run-it-locally).
