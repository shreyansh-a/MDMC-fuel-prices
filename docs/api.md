# API: query the fuel prices

A read-only JSON API over the [relational database](relational_db.md): the
prices of any loaded day, by fuel and area, as GeoJSON for a map, plus the
details, quality flags and price history of each station. Code in
[`api/`](../api/) (Django); on the server it is the `api` service of
[`deploy/compose.yaml`](../deploy/compose.yaml) ([server.md](server.md)). The [map page](map.md) at `/` is built on it.

- [Quick start](#quick-start)
- [Conventions](#conventions)
- Endpoints: [`health`](#get-apihealth) · [`dates`](#get-apidates) ·
  [`fuels`](#get-apifuels) · [`prices`](#get-apiprices) ·
  [`stations/<id>`](#get-apistationsid) · [`stations/<id>/prices`](#get-apistationsidprices) ·
  [`optimal`](#get-apioptimal) · [`geocode`](#get-apigeocode)
- [Ratings and quality flags](#ratings-and-quality-flags)
- [Errors](#errors)
- [Implementation](#implementation) · [Run it locally](#run-it-locally) · [Tests](#tests)

The examples below are real responses from the test run (FVG, from 2026-04-01).

## Quick start

```
curl http://127.0.0.1:8000/api/health
curl http://127.0.0.1:8000/api/dates
curl "http://127.0.0.1:8000/api/prices?fuel=E5&service=self"                       # latest day
curl "http://127.0.0.1:8000/api/prices?date=2026-07-15&fuel=diesel&lat=45.6495&lon=13.7768&radius_km=5"
curl http://127.0.0.1:8000/api/stations/46821
curl "http://127.0.0.1:8000/api/stations/46821/prices?fuel=B7&service=self"
curl "http://127.0.0.1:8000/api/optimal?lat=46.0637&lon=13.2346&radius_km=5&fuel=diesel&service=self"
```

The server publishes the API on `127.0.0.1:8000` only; see
[server.md](server.md#the-read-only-user-of-the-api) to expose it.

## Conventions

| | |
|---|---|
| Base URL | `http://127.0.0.1:8000/api/` (no trailing slashes) |
| Methods | `GET` only; anything else returns 405 |
| Format | JSON, UTF-8. `/api/prices` is a GeoJSON `FeatureCollection` (RFC 7946) |
| Dates | `YYYY-MM-DD`. A day is an **extraction date**: the prices in force at 08:00 that day, published by MIMIT the next morning |
| Times | `YYYY-MM-DDTHH:MM:SS`, Rome local time, no offset |
| Prices | numbers with 3 decimals, EUR per litre (EUR per kg for `CNG` and `LNG`; see `unit`) |
| Coordinates | WGS 84 degrees; GeoJSON order `[longitude, latitude]` |
| Booleans in parameters | `true`/`false` (also `1`/`0`, `yes`/`no`) |
| Caching | responses carry `Cache-Control: public, max-age=300`; the data changes once a day. `/api/dates` is `no-cache`: the map takes its default day from it |
| Authentication | none; the API only reads public open data |

**Days with no data.** Only loaded days have prices: see `/api/dates`. In the
test run, October and November 2026 are missing until MIMIT publishes the Q4
archive, and 2026-09-05 is missing from MIMIT's archive.

## `GET /api/health`

Whether the database answers, and the latest day loaded. No caching.

```json
{"status": "ok", "latest_day": "2026-12-08"}
```

| Field | |
|---|---|
| `status` | `ok`, or `error` with HTTP 503 and an `error` message when the database is unreachable |
| `latest_day` | last extraction date in the database, `null` if empty |

## `GET /api/dates`

Every loaded day, in order: for a date picker.

```json
{"count": 183, "first": "2026-04-01", "last": "2026-12-08",
 "days": ["2026-04-01", "2026-04-02", "...", "2026-09-30", "2026-12-08"]}
```

| Field | |
|---|---|
| `count` | number of days |
| `first`, `last` | first and last day (`null` if empty) |
| `days` | every day with prices; gaps are days with no data |

## `GET /api/fuels`

The values accepted by `fuel`: fuel standards (EN 16942) and their classes.
MIMIT publishes many fuel names ("Gasolio", "Blue Diesel", "Benzina Plus"...);
each is mapped to one standard in [`fuel_name_map.csv`](fuel_name_map.csv).

```json
{
  "fuels": [
    {"code": "B7",  "class": "diesel",      "unit": "EUR/l",  "name": "Diesel, up to 7% biodiesel"},
    {"code": "CNG", "class": "natural_gas", "unit": "EUR/kg", "name": "Compressed natural gas"},
    {"code": "E5",  "class": "petrol",      "unit": "EUR/l",  "name": "Petrol, up to 5% ethanol"},
    {"code": "LNG", "class": "natural_gas", "unit": "EUR/kg", "name": "Liquefied natural gas"},
    {"code": "LPG", "class": "lpg",         "unit": "EUR/l",  "name": "Liquefied petroleum gas"},
    {"code": "XTL", "class": "diesel",      "unit": "EUR/l",  "name": "Paraffinic diesel (HVO)"}
  ],
  "classes": ["diesel", "lpg", "natural_gas", "petrol"]
}
```

## `GET /api/prices`

The prices of one day, one GeoJSON point per station, for the map.

| Parameter | Default | |
|---|---|---|
| `date` | latest day | `YYYY-MM-DD`; 404 if not loaded |
| `fuel` | all fuels | standards (`E5`, `B7`, `XTL`, `LPG`, `CNG`, `LNG`) and/or classes (`petrol`, `diesel`, `lpg`, `natural_gas`), comma separated, case-insensitive. `diesel` = `B7` + `XTL` |
| `service` | both | `self` (self-service) or `attended` |
| `bbox` | everywhere | `min_lon,min_lat,max_lon,max_lat` |
| `lat`, `lon`, `radius_km` | — | a circle instead of `bbox`, radius up to 200 km; adds `distance_km` to each station |
| `reliable` | `false` | `true`: leave out stations rated untrustworthy |
| `suspect` | `false` | `true`: include suspect prices (outside 0.40–5.00 EUR, or placeholders such as 8.888) |

Without `fuel`, a price whose fuel name is not mapped to a standard is included
with `standard`, `class` and `unit` set to `null`; with `fuel`, it is not.

```
GET /api/prices?date=2026-07-15&fuel=diesel&service=self&lat=45.6495&lon=13.7768&radius_km=1
```

```json
{
  "type": "FeatureCollection",
  "date": "2026-07-15",
  "rating_quarter": "2026Q2",
  "filters": {"fuel": ["B7", "XTL"], "service": "self", "reliable": false, "suspect": false},
  "stats": {
    "stations": 1, "prices": 1, "without_location": 0,
    "by_fuel": {"B7": {"count": 1, "min": 2.049, "median": 2.049, "max": 2.049}}
  },
  "features": [{
    "type": "Feature",
    "id": 46821,
    "geometry": {"type": "Point", "coordinates": [13.776447120613284, 45.655366833948875]},
    "properties": {
      "station_id": 46821,
      "station_name": "3885",
      "brand": "Tamoil",
      "operator": "T.D.M. S.R.L.",
      "station_type": "Stradale",
      "address": "FABIO SEVERO 2 34133",
      "municipality": "TRIESTE",
      "province": "TS",
      "rating": {"flag": "fine", "untrustworthy": false, "location": "confirmed",
                 "location_reasons": "on the map under its ID (12 m)"},
      "prices": [{
        "fuel": "Gasolio", "standard": "B7", "class": "diesel", "unit": "EUR/l",
        "self_service": true, "price": 2.049, "reported_at": "2026-07-14T13:04:29", "suspect": false
      }],
      "distance_km": 0.65
    }
  }]
}
```

**Top level**

| Field | |
|---|---|
| `date` | the day shown |
| `rating_quarter` | quarter of the station ratings used (normally the one before `date`'s); `null` if none |
| `filters` | the filters applied, after resolving `fuel` to standards (`null` = not filtered) |
| `stats.stations`, `stats.prices` | stations and prices returned |
| `stats.without_location` | stations with prices that day but no coordinates; they are not in `features` |
| `stats.by_fuel` | per standard: `count`, `min`, `median`, `max` of the prices returned (suspect ones never counted), e.g. for a colour scale |
| `features` | one per station, ordered by `id` |

**Feature `properties`** (the station's details are those valid on `date`)

| Field | |
|---|---|
| `station_id` (also the feature `id`) | MIMIT station code, stable over time |
| `station_name`, `brand`, `operator` | as published; `station_name` is sometimes only a code |
| `station_type` | as published: `Stradale` (road) or `Autostradale` (motorway); older archives also use `Strada Statale` and `Altro` |
| `address`, `municipality`, `province` | as published |
| `rating` | `{flag, untrustworthy, location, location_reasons}`, see [Ratings](#ratings-and-quality-flags); `null` if the day has no rating |
| `distance_km` | distance from the circle's centre (only with `lat`/`lon`/`radius_km`) |
| `prices` | the station's prices that day, ordered by standard, fuel name, self before attended |

**Each price**

| Field | |
|---|---|
| `fuel` | fuel name as published by the station |
| `standard`, `class`, `unit` | its fuel standard, class and unit (`null` if the name is not mapped) |
| `self_service` | `true` self-service, `false` attended |
| `price` | EUR per `unit` |
| `reported_at` | when the station last communicated the price (`dtComu`); it can be days or months before `date`; `null` if unreadable |
| `suspect` | `true` if outside 0.40–5.00 EUR or a placeholder; only returned with `suspect=true` |

## `GET /api/stations/<id>`

One station on one day: its details, every price with all its quality flags,
and its rating.

| Parameter | Default | |
|---|---|---|
| `date` | latest day | `YYYY-MM-DD`. Details are those valid that day (if the station did not exist yet, its first version); `prices` is empty on a day without prices |

```
GET /api/stations/46821?date=2026-07-15
```

```json
{
  "station_id": 46821,
  "date": "2026-07-15",
  "details": {
    "station_name": "3885", "brand": "Tamoil", "operator": "T.D.M. S.R.L.",
    "station_type": "Stradale", "address": "FABIO SEVERO 2 34133",
    "municipality": "TRIESTE", "province": "TS",
    "latitude": 45.655366833948875, "longitude": 13.776447120613284,
    "valid_from": "2026-04-01", "valid_to": null
  },
  "first_seen": "2026-04-01",
  "last_seen": "2026-12-08",
  "rating": {"flag": "fine", "untrustworthy": false, "quarter": "2026Q2",
             "location": "confirmed", "location_reasons": "on the map under its ID (12 m)"},
  "prices": [
    {"fuel": "Gasolio", "standard": "B7", "class": "diesel", "self_service": true,
     "price": 2.049, "reported_at": "2026-07-14T13:04:29", "qc_flags": []},
    {"fuel": "Gasolio", "standard": "B7", "class": "diesel", "self_service": false,
     "price": 2.049, "reported_at": "2026-07-14T12:58:42", "qc_flags": []},
    {"fuel": "Benzina", "standard": "E5", "class": "petrol", "self_service": true,
     "price": 1.929, "reported_at": "2026-07-14T13:04:29", "qc_flags": []},
    {"fuel": "Benzina", "standard": "E5", "class": "petrol", "self_service": false,
     "price": 1.929, "reported_at": "2026-07-14T12:58:42", "qc_flags": []}
  ]
}
```

| Field | |
|---|---|
| `details` | the station version valid on `date`: the fields of `/api/prices` plus `latitude`, `longitude` and `valid_from`/`valid_to` (`[valid_from, valid_to)`, `valid_to` `null` = still current); `null` if the registry never had the station |
| `first_seen`, `last_seen` | first and last day with a price in the database |
| `rating` | `{flag, untrustworthy, quarter, location, location_reasons}`, or `null` |
| `prices[].qc_flags` | every quality flag of the price, stored or derived; `[]` if none. Unlike `/api/prices`, suspect prices are always included |

404 if the station is not in the database.

## `GET /api/stations/<id>/prices`

A station's prices over a period, for a chart.

| Parameter | Default | |
|---|---|---|
| `from`, `to` | the 90 days up to the latest day | `YYYY-MM-DD`; at most 400 days at a time; `from` must not be after `to` |
| `fuel`, `service` | all | as in `/api/prices` |

```
GET /api/stations/46821/prices?fuel=B7&service=self&from=2026-07-13&to=2026-07-15
```

```json
{
  "station_id": 46821, "from": "2026-07-13", "to": "2026-07-15",
  "prices": [
    {"date": "2026-07-13", "fuel": "Gasolio", "standard": "B7", "self_service": true, "price": 1.999},
    {"date": "2026-07-14", "fuel": "Gasolio", "standard": "B7", "self_service": true, "price": 1.999},
    {"date": "2026-07-15", "fuel": "Gasolio", "standard": "B7", "self_service": true, "price": 2.049}
  ]
}
```

One entry per day, fuel name and service mode with a price, ordered by date.
Days without data are absent, not `null`. Suspect prices are included.

## `GET /api/optimal`

Around a point, the stations worth driving to: those within `radius_km` in a
straight line that can be reached by road, ranked by a trade-off between price
and driving distance, the best with their route. It runs
[`src/optimal_station.py`](../src/optimal_station.py) on the prices of the
database; the [map](map.md#best-stations-nearby) calls it whenever the
centre of an "around a point" search changes.

| Parameter | Default | |
|---|---|---|
| `lat`, `lon` | (required) | the start |
| `radius_km` | `5` | more than 0, at most 25 (the route search grows with it) |
| `date`, `fuel`, `service`, `reliable` | | as in `/api/prices` |
| `price_weight` | `0.85` | 0–1: the weight of the price in the score; `1` ranks by price only, `0` by driving distance only. The map sends `0.85` (cheapest), `0.55` (balanced) or `0.25` (closest) |
| `routes` | `5` | how many of the best stations get their route (0–100); the others have `route: null` |

How it ranks: the start and each station are joined to the nearest road of the
OpenStreetMap network; the fastest route (by travel time, with the speed limits
of the map) gives `drive_km` and `drive_min`. `score` is
`1 − (price_weight × price rank + (1 − price_weight) × distance rank)`, both ranks
scaled 0–1 among the stations found (the price within its fuel class), so 1 is
the cheapest and nearest.

**The map's weights**, chosen on real data (2026-12-09, E5 and B7, against the
nearest station), at the map's default radius of 5 km (340 points of FVG) and
checked at 10 km (230 points): `1` saves 4.0 c/l on average for 2.0 km more
driving (10 km: 6.1 c/l, 4.7 km). `0.85` keeps 98% of that saving with less
driving (82% of it; 10 km: 78%); `0.55` is the knee, 87% of the saving for 56%
of the driving (10 km: 85% for 33%); `0.25` stays within 0.1 km of the nearest on
average (10 km: 0.3 km) but skips a clearly dearer neighbour.

A station is ranked once per fuel class, with its
cheapest price for the `fuel` and `service` asked; suspect prices are left out.
Stations whose registered point is likely wrong are kept: their `rating.location`
(`likely wrong`, see [Ratings](#ratings-and-quality-flags)) says so, as their
distance and route may be wrong too.
The route starts at `lat`, `lon` and ends at the station: its first and last legs
are the straight lines to the nearest roads.

```
GET /api/optimal?lat=46.0637&lon=13.2346&radius_km=2&fuel=diesel&service=self&price_weight=0.5&routes=1
```

```json
{
  "date": "2026-12-08",
  "origin": {"type": "Point", "coordinates": [13.2346, 46.0637]},
  "radius_km": 2.0, "price_weight": 0.5,
  "filters": {"fuel": ["B7", "XTL"], "service": "self", "reliable": false},
  "count": 18, "best": 15815,
  "stations": [
    {"station_id": 15815, "brand": "Api-Ip", "station_name": "Covacich snc",
     "address": "Via Marsala 29 33100", "municipality": "UDINE", "province": "UD",
     "rating": {"flag": "both", "untrustworthy": true, "location": "likely ok",
                "location_reasons": "same brand mapped 9 m away (Api-Ip)"},
     "fuel": "Gasolio Oro Diesel", "standard": "B7", "class": "diesel", "self_service": true,
     "price": 1.597, "reported_at": "2025-05-14T07:23:23",
     "straight_km": 1.31, "drive_km": 1.49, "drive_min": 2.0, "score": 0.897,
     "geometry": {"type": "Point", "coordinates": [13.238290697336197, 46.05218858798084]},
     "route": {"type": "LineString",
               "coordinates": [[13.2346, 46.0637], [13.232124, 46.063918], "...", [13.238291, 46.052189]]}},
    {"station_id": 61588, "brand": "Agip Eni", "station_name": "ENI 04220 - UDINE VIALE DUODO",
     "price": 2.16, "straight_km": 0.86, "drive_km": 1.08, "drive_min": 1.6, "score": 0.532,
     "route": null, "...": "..."}
  ]
}
```

The best station here is rated untrustworthy and its price was last reported
a year and a half before: add `reliable=true` to leave such stations out.

**The road network** is `data/osm/fvg_drive.graphml` (Friuli Venezia Giulia
only), downloaded once by `python src/optimal_station.py download-map` or, on the
server, by the worker on its first start ([server.md](server.md#the-road-network)).
Each API process loads it once (about 10 s and 1 GB); a search then takes
0.3–1 s. Until the file is there the endpoint answers 503.

## `GET /api/geocode`

Where the user is, from an address: the search bar of the [map](map.md#using-it).
The page asks here, never another site, so its Content-Security-Policy stays
"own origin only".

| Parameter | Default | |
|---|---|---|
| `q` | (required) | 3 to 200 characters |
| `limit` | `5` | 1–10 places |
| `lat`, `lon` | — | both or neither: nearer places first (suggestions only) |
| `final` | `false` | `false`: suggestions while typing, from [Photon](https://photon.komoot.io); `true`: the search of Enter, from [Nominatim](https://nominatim.org) |

Two services because OpenStreetMap's Nominatim forbids search-as-you-type, which
Photon is made for; Nominatim is used for one deliberate search, at most one
request a second per process, so the search still works when the public Photon
is slow. Places outside Italy are left out; answers are cached per process. A
service that does not answer within 4 s (8 s for Nominatim) gives 503, and after
a Photon failure Photon is not asked again for a minute.

```
GET /api/geocode?q=via+aquileia+udine&lat=46.06&lon=13.23
```

```json
{"query": "via aquileia udine",
 "results": [{"label": "Via Aquileia, 33100 Udine, Friuli Venezia Giulia", "name": "Via Aquileia",
              "detail": "33100 Udine, Friuli Venezia Giulia", "lat": 46.0581399, "lon": 13.2444032,
              "type": "street"}]}
```

## `GET /api/insights`

Monthly prices by province since 2015, with the events that moved them: the
Shiny app of the `price_trend_plots` branch (`deploy/price_trend_plots/app.R`)
on the database, drawn by the page **http://127.0.0.1:8000/insights**.

| Parameter | Default | |
|---|---|---|
| `level` | `class` | `class` or `standard` |
| `fuel` | `diesel` | a class (`diesel`, `petrol`, `lpg`, `natural_gas`) or, with `level=standard`, a standard (`B7`, `E5`, ...) |
| `service` | both | `self` or `attended` |
| `station_type` | all | one of `station_types` in the answer (MIMIT's types, e.g. `Autostradale`) |

As the R preparation (`fuel_trends_data_prep.Rmd`): a price counts once per
report (station, fuel, service and `price_reported_at`), in the month it was
reported, and only with no [quality flag](#ratings-and-quality-flags); stations
whose town or province changed are left out. As `app.R`, a station's price in a
month is the mean of its reports; a province's `mean` is the mean over its
stations, each counting once, with the quartiles `q25`, `median`, `q75` (R's
default), `min`, `max` and the number of `stations`.

The monthly table takes about two minutes to read (8.6 million prices), once per
API process: the first request after a start answers **503** with
`Retry-After: 15` until it is ready, and the page waits for it. When a new day
is loaded the table is read again in the background, and meanwhile the previous
one is used.

```
GET /api/insights?level=class&fuel=diesel&service=self
```

```json
{"level": "class", "fuel": "diesel", "unit": "EUR/l", "service": "self", "station_type": null,
 "station_types": ["Altro", "Autostradale", "Autostradale; Stradale", "Strada Statale", "..."],
 "provinces": {"GO": ["..."], "PN": ["..."], "TS": ["..."],
               "UD": ["...", {"month": "2026-12", "mean": 2.203, "q25": 2.169, "median": 2.189, "q75": 2.23,
                              "min": 2.099, "max": 2.679, "stations": 213}]},
 "events": [{"date": "2014-11-27", "event": "OPEC decision not to reduce production"}, "..."]}
```

## Ratings and quality flags

**Station rating.** Each finished quarter, every station is checked
([station_flags.md](station_flags.md)): are its prices updated, and plausible
next to its peers (same fuel, service mode and station type that day)? A day shows the rating of the **quarter before** its
own (2026-07-15, in Q3, shows the Q2 rating), so it describes how the station
behaved, not that day's price. Until MIMIT archives the previous quarter, the
latest earlier rating stands in.

| `flag` | |
|---|---|
| `fine` | updated and plausible |
| `not updated` | on at least 50% of its days, a price was last communicated more than 7 days before |
| `implausible` | on at least 50% of its days, a price was outside 0.50–5.00 € or more than 15% from the median of its peers |
| `both` | both shares at least 50% |
| `too few days` | prices on fewer than 14 days: not classified |
| `absent` | no prices in the rated quarter (e.g. a new station) |

`untrustworthy` is `true` for `not updated`, `implausible` and `both`;
a station flagged in the quarter before stays flagged until the share
falls below 30% (the band, see station_flags.md).

**Location check** (`location`). The same quarter's stations are also checked
for their **registered coordinates** ([station_flags.md](station_flags.md#location-flag)):
is the station really at its point on the map? It is independent of `flag`: a
station can publish reliable prices from a wrong point.

| `location` | |
|---|---|
| `confirmed` | on OpenStreetMap under its MIMIT ID (or a former ID) within 150 m |
| `likely ok` | a station of the same brand is mapped within 150 m, in the registered town |
| `check` | not enough evidence either way |
| `likely wrong` | strong evidence the point is wrong (another town, the station mapped far away...) |
| `null` | not checked |

`location_reasons` says what led to it (e.g. "point is in Udine, not Pordenone").
No station is left out for its location, in any endpoint.

**Quality flags** (`qc_flags`) mark problems found when the raw files were
cleaned: placeholder prices, unreadable or future dates, prices older than a
year, unmapped fuel names, missing or invalid coordinates, registry taken from
another day... Rows are flagged, never altered. The full list:
[`qc_flag`](fuel_prices_relational_metadata_english_only.md#qc_flag).

## Errors

Every error is JSON with an `error` message.

| Status | When | Example |
|---|---|---|
| 400 | a parameter is invalid | `{"error": "fuel: unknown 'jetfuel' (known: B7, CNG, E5, LNG, LPG, XTL, diesel, lpg, natural_gas, petrol)"}` |
| | | `{"error": "a circle needs lat, lon and radius_km"}` |
| 404 | the day is not loaded (with the nearest loaded days) | `{"error": "no prices for 2026-10-15", "previous": "2026-09-30", "next": "2026-12-08"}` |
| | the station is unknown | `{"error": "no station 999999999"}` |
| 405 | a method other than `GET` | |
| 503 | the database is unreachable | `{"error": "database unavailable"}` |
| | `/api/geocode`: the address service did not answer | `{"error": "the street search is not available right now"}` |
| | `/api/optimal`: the road network is not downloaded yet | `{"error": "the road network is not available yet (fvg_drive.graphml): run ..."}` |

## Implementation

How the Django code is organised: [django_architecture.md](django_architecture.md).

| File | |
|---|---|
| [`api/fuelapi/settings.py`](../api/fuelapi/settings.py) | settings from environment variables (below) |
| [`api/prices/views.py`](../api/prices/views.py) | endpoints, parameter checks, errors |
| [`api/prices/queries.py`](../api/prices/queries.py) | SQL: the map query, a station's day, its history |
| [`api/prices/models.py`](../api/prices/models.py) | unmanaged models of the single-key tables |
| [`api/prices/geocode.py`](../api/prices/geocode.py) | `/api/geocode`: Photon suggestions, the Nominatim search, their cache and limits |
| [`api/prices/routing.py`](../api/prices/routing.py) | `/api/optimal`: the road network, loaded once per process, and the call to [`src/optimal_station.py`](../src/optimal_station.py) |
| [`deploy/db-init/10-reader-role.sh`](../deploy/db-init/10-reader-role.sh) | the read-only database user |
| [`api/prices/ui.py`](../api/prices/ui.py), [`api/prices/ui/`](../api/prices/ui/) | the [map page](map.md) |

- **Read only.** The API connects as `fuel_reader`, which has `SELECT` and
  nothing else, and every transaction is read-only. Django runs without admin,
  users or sessions, so it has no tables of its own and never migrates.
- **Models and SQL.** The tables belong to the pipeline: the models are
  unmanaged mirrors, checked against
  [the YAML](fuel_prices_relational_metadata.yaml) by the tests. The map query
  joins `fuel_price`, `station_day`, `station_version`, `fuel_name`,
  `daily_detail` and `station_performance` directly; `/api/stations/<id>` uses
  the view `fuel_price_flat` for the quality flags.
- **Area filters** use the stored latitude and longitude: a rectangle for
  `bbox`, and for a circle a rectangle pre-filter plus the haversine distance.
- **Speed.** On the test run (FVG, about 1,900 prices a day), every endpoint
  answers in under 30 ms.

| Variable | Default | |
|---|---|---|
| `FUEL_PRICES_API_DATABASE_URL` | `FUEL_PRICES_DATABASE_URL`, else `postgresql:///fuel_prices` | connection string (URI or `key=value`); a missing password is read from `PGPASSWORD` |
| `FUEL_PRICES_SCHEMA` | `fuel_prices_relational` | schema to read |
| `FUEL_PRICES_API_ALLOWED_HOSTS` | `localhost 127.0.0.1` | host names answered, space separated |
| `FUEL_PRICES_API_SECRET_KEY` | random per process | Django secret key (nothing is signed) |
| `FUEL_PRICES_API_DEBUG` | off | `1` for Django's debug pages; never in production |
| `FUEL_PRICES_UI_TILE_URL`, `FUEL_PRICES_UI_TILE_ATTRIBUTION` | OpenStreetMap | map tiles of the [map page](map.md#map-tiles) |
| `FUEL_PRICES_GEOCODER_URL`, `FUEL_PRICES_GEOCODER_BBOX` | Photon, Italy | suggestions of `/api/geocode` |
| `FUEL_PRICES_NOMINATIM_URL` | OpenStreetMap's Nominatim | the search of Enter |
| `FUEL_PRICES_ROAD_GRAPH` | `data/osm/fvg_drive.graphml` of the repository | road network of `/api/optimal` |

## Run it locally

Against any copy of the database, e.g. one filled by
[`daily_relational_db.py`](relational_db.md#daily-update):

```
pip install -r deploy/requirements-server.txt
FUEL_PRICES_API_DATABASE_URL=postgresql:///fuel_prices python api/manage.py runserver
```

The map is then at http://127.0.0.1:8000/. For `/api/optimal`, download the
road network first (`python src/optimal_station.py download-map`, once); the
development server loads it at the first route search.

## Tests

[`tests/test_api.py`](../tests/test_api.py) builds
[`db_sample.tsv`](db_sample.tsv) into a scratch schema and checks every
endpoint, every filter, the errors, the ratings, the hidden suspect prices,
the models against the YAML, and that the connection cannot write. `/api/optimal`
is checked on a grid of roads around a station of the sample (ranking, routes from
the start to each station, the placeholder left out, the 503 without a road network):

```
FUEL_PRICES_TEST_DATABASE_URL=postgresql:///fuel_test python -m pytest tests/test_api.py -v
```
