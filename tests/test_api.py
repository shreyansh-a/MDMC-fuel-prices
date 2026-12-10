"""Checks of the Django API (api/, docs/api.md) against docs/db_sample.tsv in PostgreSQL.

The database tests need FUEL_PRICES_TEST_DATABASE_URL (tests/conftest.py): the
sample is built into its own test_api_<random> schema, dropped afterwards.

Usage:
    FUEL_PRICES_TEST_DATABASE_URL=postgresql:///fuel_test python -m pytest tests/test_api.py -v
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "api"))

URL = os.environ.get("FUEL_PRICES_TEST_DATABASE_URL")
SCHEMA = f"test_api_{uuid.uuid4().hex[:10]}"
_ENV = {"DJANGO_SETTINGS_MODULE": "fuelapi.settings", "FUEL_PRICES_SCHEMA": SCHEMA,
        "FUEL_PRICES_API_DATABASE_URL": URL or "postgresql:///unused",
        "FUEL_PRICES_API_ALLOWED_HOSTS": "testserver"}
_saved = {k: os.environ.get(k) for k in _ENV}
os.environ |= _ENV

import django  # noqa: E402

django.setup()  # reads the settings once; the environment is then restored for the other tests
for _k, _v in _saved.items():
    if _v is None:
        os.environ.pop(_k)
    else:
        os.environ[_k] = _v

import build_relational_db as brd  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import Client  # noqa: E402
from prices import models, queries  # noqa: E402

FVG = frozenset({"GO", "PN", "TS", "UD"})
LAST = "2015-03-31"
BAD, GOOD = None, None  # station ids given a rating by the fixture


@pytest.fixture(scope="module")
def db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    """The sample in SCHEMA, with a 2014Q4 rating (one untrustworthy, one fine station) and
    one placeholder price."""
    if not URL:
        pytest.skip("set FUEL_PRICES_TEST_DATABASE_URL to run the API tests")
    brd.build([ROOT / "docs" / "db_sample.tsv"], URL, SCHEMA, FVG, flags_dir=tmp_path_factory.mktemp("flags"))
    conn = brd.connect(URL, SCHEMA)
    rdb = brd.RelationalDB(conn, "GO_PN_TS_UD")
    bad, good = (r[0] for r in conn.execute(
        "SELECT station_id FROM station_day WHERE extraction_date = %s ORDER BY station_id LIMIT 2", (LAST,)))
    flags = pd.DataFrame({"days": 90, "not_updated_share": [0.7, 0.0], "implausible_share": 0.0,
                          "median_age_days": 1.0, "flag": ["not updated", "fine"],
                          "untrustworthy": [True, False], "held_by_band": False},
                         index=pd.Index([bad, good], name="idimpianto"))
    run = rdb.add_run("2014Q4", flags, "table")
    conn.execute("UPDATE daily_detail SET performance_run_id = %s", (run,))
    fuel = conn.execute("SELECT fuel_name, self_service FROM fuel_price WHERE extraction_date = %s "
                        "AND station_id = %s LIMIT 1", (LAST, good)).fetchone()
    conn.execute("UPDATE fuel_price SET price = 9.999 WHERE extraction_date = %s AND station_id = %s "
                 "AND fuel_name = %s AND self_service = %s", (LAST, good, *fuel))
    conn.execute("INSERT INTO fuel_price_qc_flag VALUES (%s, %s, %s, %s, 'price_placeholder')",
                 (LAST, good, *fuel))
    counts = dict(conn.execute("SELECT extraction_date::text, count(*) FROM fuel_price GROUP BY 1").fetchall())
    yield {"bad": bad, "good": good, "counts": counts, "conn": conn}
    connection.close()
    brd.drop_schema(conn, SCHEMA)
    conn.close()


@pytest.fixture
def client() -> Client:
    return Client()


def _get(client: Client, url: str, status: int = 200, **params: object) -> dict:
    response = client.get(url, params)
    assert response.status_code == status, response.content
    return response.json()


def test_models_match_the_schema_contract() -> None:
    """Every unmanaged model has the YAML table's columns, in order, with the same nullability."""
    tables = brd.schema_tables()
    for model in (models.FuelStandard, models.FuelName, models.QcFlag, models.PerformanceRun,
                  models.DailyDetail, models.ArchiveLoad, models.Station, models.StationVersion):
        assert not model._meta.managed
        columns = tables[model._meta.db_table]["columns"]
        fields = model._meta.concrete_fields
        assert [f.column for f in fields] == [c["name"] for c in columns], model.__name__
        nullable = {c["name"]: c["nullable"] for c in columns}
        assert all(f.null == nullable[f.column] for f in fields if not f.primary_key), model.__name__


def test_price_range_matches_the_pipeline() -> None:
    import build_fuel_db
    from prices import insights

    assert queries.PRICE_RANGE == tuple(build_fuel_db.PRICE_RANGE)
    assert insights.STALE_DAYS == build_fuel_db.STALE.days
    assert (insights.LAT_MIN, insights.LAT_MAX, insights.LON_MIN, insights.LON_MAX) == build_fuel_db.ITALY_BBOX


def test_health_dates_fuels(db: dict, client: Client) -> None:
    assert _get(client, "/api/health") == {"status": "ok", "latest_day": LAST}
    dates = _get(client, "/api/dates")
    assert (dates["count"], dates["first"], dates["last"]) == (7, "2015-03-25", LAST)
    # the map's default day: asked again on every load, so a newly loaded day shows at once
    assert client.get("/api/dates")["Cache-Control"] == "no-cache"
    assert "max-age=300" in client.get("/api/fuels")["Cache-Control"]
    fuels = _get(client, "/api/fuels")
    assert {f["code"] for f in fuels["fuels"]} >= {"E5", "B7", "LPG", "CNG"}
    assert fuels["classes"] == ["diesel", "lpg", "natural_gas", "petrol"]


def test_prices_of_a_day(db: dict, client: Client) -> None:
    """Every price of the latest day, one feature per station; the placeholder is hidden."""
    data = _get(client, "/api/prices")
    assert data["type"] == "FeatureCollection" and data["date"] == LAST
    assert data["stats"]["prices"] == db["counts"][LAST] - 1  # the 9.999
    assert data["stats"]["stations"] == len(data["features"]) and data["stats"]["without_location"] == 0
    assert data["rating_quarter"] == "2014Q4"
    feature = data["features"][0]
    lon, lat = feature["geometry"]["coordinates"]
    assert 12 < lon < 14.5 and 45.5 < lat < 47
    by_id = {f["id"]: f["properties"] for f in data["features"]}
    assert by_id[db["bad"]]["rating"] == {"flag": "not updated", "untrustworthy": True, "location": None,
                                             "location_reasons": None}
    assert by_id[db["good"]]["rating"] == {"flag": "fine", "untrustworthy": False, "location": None,
                                              "location_reasons": None}
    other = next(i for i in by_id if i not in (db["bad"], db["good"]))
    assert by_id[other]["rating"]["flag"] == "absent"
    e5 = data["stats"]["by_fuel"]["E5"]
    assert e5["min"] <= e5["median"] <= e5["max"] < 5

    with_suspect = _get(client, "/api/prices", suspect="true")
    assert with_suspect["stats"]["prices"] == db["counts"][LAST]
    assert any(p["suspect"] and p["price"] == 9.999
               for f in with_suspect["features"] for p in f["properties"]["prices"])
    earlier = _get(client, "/api/prices", date="2015-03-25")
    assert earlier["stats"]["prices"] == db["counts"]["2015-03-25"]


def test_price_filters(db: dict, client: Client) -> None:
    def prices(**params: object) -> list[dict]:
        data = _get(client, "/api/prices", **params)
        return [p | {"station": f["id"], "where": f["geometry"]["coordinates"]}
                for f in data["features"] for p in f["properties"]["prices"]]

    assert {p["standard"] for p in prices(fuel="petrol")} == {"E5"}
    assert {p["standard"] for p in prices(fuel="b7,lpg")} == {"B7", "LPG"}
    assert {p["self_service"] for p in prices(service="self")} == {True}
    assert {p["self_service"] for p in prices(service="attended")} == {False}
    assert db["bad"] not in {p["station"] for p in prices(reliable="true")}

    everything = prices()
    box = [13.6, 45.55, 13.9, 45.75]  # around Trieste
    inside = prices(bbox=",".join(map(str, box)))
    assert 0 < len(inside) < len(everything)
    assert all(box[0] <= p["where"][0] <= box[2] and box[1] <= p["where"][1] <= box[3] for p in inside)

    lon, lat = everything[0]["where"]
    near = _get(client, "/api/prices", lat=lat, lon=lon, radius_km=2)["features"]
    assert everything[0]["station"] in {f["id"] for f in near}
    assert all(f["properties"]["distance_km"] <= 2 for f in near)


@pytest.mark.parametrize("params", [
    {"date": "31/03/2015"}, {"fuel": "kerosene"}, {"bbox": "1,2,3"}, {"bbox": "14,46,13,45"},
    {"lat": "45.6", "lon": "13.7"}, {"lat": "45.6", "lon": "13.7", "radius_km": "500"},
    {"bbox": "13,45,14,46", "lat": "45.6", "lon": "13.7", "radius_km": "5"},
    {"service": "both"}, {"reliable": "maybe"},
])
def test_bad_parameters(db: dict, client: Client, params: dict) -> None:
    assert "error" in _get(client, "/api/prices", 400, **params)


def test_missing_day_and_method(db: dict, client: Client) -> None:
    missing = _get(client, "/api/prices", 404, date="2015-04-10")
    assert (missing["previous"], missing["next"]) == (LAST, None)
    assert client.post("/api/prices").status_code == 405


def test_station(db: dict, client: Client) -> None:
    data = _get(client, f"/api/stations/{db['bad']}", date=LAST)
    assert data["details"]["latitude"] is not None and data["details"]["valid_from"] <= LAST
    assert data["rating"] == {"flag": "not updated", "untrustworthy": True, "quarter": "2014Q4",
                              "location": None, "location_reasons": None}
    assert data["prices"] and all(isinstance(p["qc_flags"], list) for p in data["prices"])
    assert data["first_seen"] == "2015-03-25"
    _get(client, "/api/stations/999999999", 404)

    history = _get(client, f"/api/stations/{db['bad']}/prices", **{"from": "2015-03-20", "to": LAST})
    assert {p["date"] for p in history["prices"]} == {f"2015-03-{d}" for d in range(25, 32)}
    _get(client, f"/api/stations/{db['bad']}/prices", 400, **{"from": LAST, "to": "2015-03-25"})
    _get(client, f"/api/stations/{db['bad']}/prices", 400, **{"from": "2014-01-01", "to": LAST})


def test_connection_is_read_only(db: dict) -> None:
    from django.db import DatabaseError

    _get(Client(), "/api/health")
    with pytest.raises(DatabaseError, match="read-only"), connection.cursor() as cur:
        cur.execute("DELETE FROM fuel_price")
    connection.close()
    assert db["conn"].execute("SELECT count(*) FROM fuel_price").fetchone()[0] == sum(db["counts"].values())


def test_station_history_default_period(db: dict, client: Client) -> None:
    data = _get(client, f"/api/stations/{db['good']}/prices")
    assert data["to"] == LAST
    assert dt.date.fromisoformat(data["from"]) == dt.date(2015, 3, 31) - dt.timedelta(days=89)


# ---------------------------------------------------------------- map page (no database needed)


def test_map_page(client: Client) -> None:
    """The page fills in the tile settings, escaped, and only allows its own files, the API and the tiles."""
    from django.conf import settings
    from prices import ui

    response = client.get("/")
    assert response.status_code == 200
    page = response.content.decode()
    assert "{tile_url}" not in page and "{tile_attribution}" not in page
    assert f'data-tile-url="{settings.UI_TILE_URL}"' in page
    assert "&lt;a href=" in page  # the attribution's HTML is escaped inside the attribute
    csp = response["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "connect-src 'self'" in csp
    assert f"img-src 'self' data: {ui.tile_origin(settings.UI_TILE_URL)}" in csp
    assert response["Referrer-Policy"] == "strict-origin-when-cross-origin"  # tile servers need the origin
    assert client.head("/").status_code == 200
    assert client.post("/").status_code == 405


def test_map_page_files(client: Client) -> None:
    """Every file the page links is served, and nothing outside api/prices/ui/."""
    import re

    page = client.get("/").content.decode()
    trends = client.get("/insights").content.decode()
    for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', page + trends):
        assert client.get(path).status_code == 200, path
    assert re.search(r'src="/ui/insights\.js\?v=[0-9a-f]{12}"', trends)
    # a new app.js or app.css gets a new link, so no browser runs a stale copy from its cache
    assert re.search(r'src="/ui/app\.js\?v=[0-9a-f]{12}"', page)
    assert re.search(r'href="/ui/app\.css\?v=[0-9a-f]{12}"', page)
    # Django refuses a path out of the folder (SuspiciousFileOperation: 400 to the client)
    outside = Client(raise_request_exception=False)
    for path in ["/ui/../ui.py", "/ui/%2e%2e/ui.py", "/ui/../../fuelapi/settings.py", "/ui/missing.js"]:
        assert outside.get(path).status_code in (400, 404), path


@pytest.mark.parametrize("url, origin", [
    ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", "https://tile.openstreetmap.org"),
    ("https://{s}.tile.example.org/{z}/{x}/{y}.png", "https://*.tile.example.org"),
    ("http://tiles.local:8080/{z}/{x}/{y}.png", "http://tiles.local:8080"),
])
def test_tile_origin(url: str, origin: str) -> None:
    from prices import ui

    assert ui.tile_origin(url) == origin


# ---------------------------------------------------------------- /api/optimal


@pytest.fixture
def road_grid(db: dict, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[float, float]]:
    """A 41 x 41 grid of roads (0.005 degrees apart) centred on a station of the sample, used as
    the road network; yields the centre (lat, lon)."""
    import networkx as nx
    from geopy.distance import geodesic
    from prices import routing

    lat, lon = db["conn"].execute(
        "SELECT sv.latitude, sv.longitude FROM station_day sd JOIN station_version sv USING (station_version_id) "
        "WHERE sd.extraction_date = %s AND sv.latitude IS NOT NULL ORDER BY sd.station_id LIMIT 1",
        (LAST,)).fetchone()
    lat, lon, n, step = float(lat), float(lon), 41, 0.005
    g = nx.MultiDiGraph(crs="epsg:4326")
    for i in range(n):
        for j in range(n):
            g.add_node(i * n + j, x=lon + (i - n // 2) * step, y=lat + (j - n // 2) * step)
    for a in list(g.nodes):
        for b in (a + n, a + 1):
            if b in g.nodes and not (b == a + 1 and b % n == 0):
                metres = geodesic((g.nodes[a]["y"], g.nodes[a]["x"]), (g.nodes[b]["y"], g.nodes[b]["x"])).m
                g.add_edge(a, b, length=metres, travel_time=metres / (50 / 3.6))
                g.add_edge(b, a, length=metres, travel_time=metres / (50 / 3.6))
    monkeypatch.setattr(routing, "_graph", g)
    yield lat, lon


def test_optimal_stations_and_routes(db: dict, client: Client, road_grid: tuple[float, float]) -> None:
    lat, lon = road_grid
    data = _get(client, "/api/optimal", lat=lat + 0.01, lon=lon, radius_km=5, fuel="diesel", service="self")
    assert data["date"] == LAST and data["count"] == len(data["stations"]) > 0
    assert data["best"] == data["stations"][0]["station_id"]
    assert data["origin"]["coordinates"] == [lon, lat + 0.01]
    scores = [s["score"] for s in data["stations"]]
    assert scores == sorted(scores, reverse=True)
    assert [s["route"] is not None for s in data["stations"]] == [i < 5 for i in range(data["count"])]
    every = _get(client, "/api/optimal", lat=lat + 0.01, lon=lon, radius_km=5, fuel="diesel", service="self",
                 routes=100)
    for s in every["stations"]:
        assert s["class"] == "diesel" and s["self_service"] and s["straight_km"] <= 5
        assert s["drive_km"] >= s["straight_km"] - 0.5 and s["drive_min"] > 0
        route = s["route"]["coordinates"]
        assert route[0] == [round(lon, 6), round(lat + 0.01, 6)]
        assert route[-1] == [round(c, 6) for c in s["geometry"]["coordinates"]]
    ids = [s["station_id"] for s in data["stations"]]
    assert len(ids) == len(set(ids))  # one fuel class: one row per station
    near = _get(client, "/api/prices", lat=lat + 0.01, lon=lon, radius_km=5, fuel="diesel", service="self")
    assert set(ids) <= {f["id"] for f in near["features"]}
    by_distance = _get(client, "/api/optimal", lat=lat + 0.01, lon=lon, radius_km=5, fuel="diesel",
                       service="self", price_weight=0)
    km = [s["drive_km"] for s in by_distance["stations"]]
    assert km == sorted(km)


def test_optimal_leaves_out_the_placeholder(db: dict, client: Client, road_grid: tuple[float, float]) -> None:
    lat, lon = road_grid
    data = _get(client, "/api/optimal", lat=lat, lon=lon, radius_km=25)
    assert all(s["price"] < 9 for s in data["stations"])


def test_location_check(db: dict, client: Client, road_grid: tuple[float, float]) -> None:
    """A station whose location is likely wrong is marked, with the reason, in /api/prices,
    /api/stations and /api/optimal, and still ranked by /api/optimal."""
    lat, lon = road_grid
    query = {"lat": lat + 0.01, "lon": lon, "radius_km": 5, "fuel": "diesel", "service": "self"}
    before = _get(client, "/api/optimal", **query)
    best = before["best"]
    conn = db["conn"]
    run = conn.execute("SELECT performance_run_id FROM daily_detail WHERE extraction_date = %s",
                       (LAST,)).fetchone()[0]
    rated = conn.execute("SELECT 1 FROM station_performance WHERE performance_run_id = %s AND station_id = %s",
                         (run, best)).fetchone()
    if rated:
        conn.execute("UPDATE station_performance SET location_flag = 'likely wrong', location_reasons = %s "
                     "WHERE performance_run_id = %s AND station_id = %s", ("point is in Udine", run, best))
    else:
        conn.execute("INSERT INTO station_performance VALUES (%s, %s, 'fine', 0, 0, 90, 0, 0, 1, "
                     "'likely wrong', %s)", (run, best, "point is in Udine"))
    try:
        after = _get(client, "/api/optimal", **query)
        assert after["count"] == before["count"] and after["best"] == best  # nothing left out
        rating = after["stations"][0]["rating"]
        assert rating["location"] == "likely wrong" and rating["location_reasons"] == "point is in Udine"
        assert all(s["rating"] is None or s["rating"]["location"] is None for s in after["stations"][1:])
        near = _get(client, "/api/prices", **query)
        rating = next(f for f in near["features"] if f["id"] == best)["properties"]["rating"]
        assert rating["location"] == "likely wrong" and rating["location_reasons"] == "point is in Udine"
        station = _get(client, f"/api/stations/{best}", date=LAST)
        assert station["rating"]["location"] == "likely wrong"
        assert station["rating"]["location_reasons"] == "point is in Udine"
        other = _get(client, f"/api/stations/{db['good']}", date=LAST)
        assert other["rating"]["location"] is None and other["rating"]["location_reasons"] is None
    finally:
        if rated:
            conn.execute("UPDATE station_performance SET location_flag = NULL, location_reasons = NULL "
                         "WHERE performance_run_id = %s AND station_id = %s", (run, best))
        else:
            conn.execute("DELETE FROM station_performance WHERE performance_run_id = %s AND station_id = %s",
                         (run, best))


@pytest.mark.parametrize("params", [
    {}, {"lat": "45.6"}, {"lat": "45.6", "lon": "13.7", "radius_km": "30"},
    {"lat": "45.6", "lon": "13.7", "radius_km": "0"}, {"lat": "45.6", "lon": "13.7", "price_weight": "2"},
    {"lat": "95", "lon": "13.7"}, {"lat": "45.6", "lon": "13.7", "routes": "2.5"},
    {"lat": "45.6", "lon": "13.7", "routes": "101"},
])
def test_optimal_bad_parameters(db: dict, client: Client, params: dict) -> None:
    assert "error" in _get(client, "/api/optimal", 400, **params)


def test_optimal_without_road_network(db: dict, client: Client, monkeypatch: pytest.MonkeyPatch,
                                      tmp_path: Path) -> None:
    from django.test import override_settings
    from prices import routing

    monkeypatch.setattr(routing, "_graph", None)
    with override_settings(ROAD_GRAPH=str(tmp_path / "missing.graphml")):
        data = _get(client, "/api/optimal", 503, lat=45.65, lon=13.77)
    assert "road network" in data["error"]


# ---------------------------------------------------------------- /api/geocode

PHOTON = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [13.2444032, 46.0581399]},
     "properties": {"type": "street", "name": "Via Aquileia", "city": "Udine", "county": "Udine",
                    "state": "Friuli Venezia Giulia", "postcode": "33100", "countrycode": "IT"}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [13.2444, 46.0581]},
     "properties": {"type": "street", "name": "Via Aquileia", "city": "Udine", "county": "Udine",
                    "state": "Friuli Venezia Giulia", "postcode": "33100", "countrycode": "IT"}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [13.80, 45.65]},
     "properties": {"type": "house", "street": "Via Roma", "housenumber": "3", "city": "Trieste",
                    "state": "Friuli Venezia Giulia", "countrycode": "IT"}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [14.5, 46.05]},
     "properties": {"type": "city", "name": "Ljubljana", "countrycode": "SI"}},
]}


@pytest.fixture
def photon(monkeypatch: pytest.MonkeyPatch) -> list:
    """Photon replaced by PHOTON; records the requests."""
    from prices import geocode

    calls = []

    def fetch(query: str, limit: int, bias: tuple[float, float] | None) -> dict:
        calls.append((query, limit, bias))
        return PHOTON

    geocode._cached.cache_clear()
    monkeypatch.setattr(geocode, "_fetch", fetch)
    yield calls
    geocode._cached.cache_clear()


def test_geocode_suggestions(client: Client, photon: list) -> None:
    data = _get(client, "/api/geocode", q="  Via   Aquileia ", lat="46.0637", lon="13.2346")
    assert data["query"] == "Via Aquileia"
    assert data["results"] == [
        {"label": "Via Aquileia, 33100 Udine, Friuli Venezia Giulia", "name": "Via Aquileia",
         "detail": "33100 Udine, Friuli Venezia Giulia", "lat": 46.0581399, "lon": 13.2444032, "type": "street"},
        {"label": "Via Roma 3, Trieste, Friuli Venezia Giulia", "name": "Via Roma 3",
         "detail": "Trieste, Friuli Venezia Giulia", "lat": 45.65, "lon": 13.8, "type": "house"},
    ]  # the duplicate and the place outside Italy are left out
    assert photon == [("via aquileia", 5, (46.1, 13.2))]
    _get(client, "/api/geocode", q="via aquileia", lat="46.08", lon="13.24")  # same words, ~same place: cached
    assert len(photon) == 1
    assert len(_get(client, "/api/geocode", q="via aquileia", limit=1)["results"]) == 1


@pytest.mark.parametrize("params", [
    {}, {"q": "ab"}, {"q": "x" * 201}, {"q": "udine", "limit": "0"}, {"q": "udine", "limit": "11"},
    {"q": "udine", "lat": "46"}, {"q": "udine", "lat": "95", "lon": "13"},
])
def test_geocode_bad_parameters(client: Client, photon: list, params: dict) -> None:
    assert "error" in _get(client, "/api/geocode", 400, **params)
    assert not photon


def test_geocode_final_search_uses_nominatim(client: Client, monkeypatch: pytest.MonkeyPatch,
                                             photon: list) -> None:
    from prices import geocode

    sent = []

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> list:
            return [{"display_name": "Bar Roma, 3, Via Roma, Città Vecchia, Trieste, Friuli Venezia Giulia, 34121, Italia",
                     "lat": "45.6500", "lon": "13.7700", "type": "house",
                     "address": {"road": "Via Roma", "house_number": "3", "city": "Trieste", "postcode": "34121",
                                 "state": "Friuli Venezia Giulia"}}]

    def get(url: str, params: dict, **kwargs: object) -> Response:
        sent.append(params)
        return Response()

    geocode._cached_search.cache_clear()
    monkeypatch.setattr(geocode.requests, "get", get)
    data = _get(client, "/api/geocode", q="Via Roma 3 Trieste", final="true", limit=1)
    assert data["results"] == [{"label": "Via Roma 3, 34121 Trieste, Friuli Venezia Giulia", "name": "Via Roma 3",
                                "detail": "34121 Trieste, Friuli Venezia Giulia",
                                "lat": 45.65, "lon": 13.77, "type": "house"}]
    assert sent[0]["countrycodes"] == "it" and sent[0]["limit"] == 1 and not photon
    geocode._cached_search.cache_clear()


def test_geocode_service_down(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    from prices import geocode

    def down(*args: object, **kwargs: object) -> None:
        raise requests.ConnectionError("no route to host")

    geocode._cached.cache_clear()
    monkeypatch.setattr(geocode.requests, "get", down)
    monkeypatch.setattr(geocode, "_down_until", 0.0)
    assert "not available" in _get(client, "/api/geocode", 503, q="udine")["error"]
    assert "not available" in _get(client, "/api/geocode", 503, q="trieste")["error"]  # paused: not asked
    geocode._cached_search.cache_clear()
    assert "not available" in _get(client, "/api/geocode", 503, q="udine", final="true")["error"]


def test_insights(db: dict, client: Client) -> None:
    """Monthly prices by province as deploy/price_trend_plots/app.R: a price once per report (its
    last extraction), none with a quality flag (the view price_qc_flag_all), each station once."""
    import time

    deadline = time.monotonic() + 60
    while (response := client.get("/api/insights")).status_code == 503:  # the first read, in the background
        assert response["Retry-After"] and time.monotonic() < deadline
        time.sleep(0.2)
    data = _get(client, "/api/insights", level="class", fuel="diesel", service="self")
    assert (data["unit"], data["station_type"]) == ("EUR/l", None)
    assert len(data["events"]) == 11 and "Altro" in data["station_types"]

    raw = pd.read_sql_query("""
        SELECT fp.extraction_date, fp.station_id, fp.fuel_name, fp.self_service, fp.price::float AS price,
            fp.price_reported_at, sv.province, (a.qc_flag IS NOT NULL) AS flagged
        FROM fuel_price fp
        JOIN fuel_name fn ON fn.fuel_name = fp.fuel_name
        JOIN fuel_standard fs ON fs.fuel_standard_name = fn.fuel_standard_name
        JOIN station_day sd ON sd.extraction_date = fp.extraction_date AND sd.station_id = fp.station_id
        JOIN station_version sv ON sv.station_version_id = sd.station_version_id
        LEFT JOIN (SELECT DISTINCT extraction_date, station_id, fuel_name, self_service, 'x' AS qc_flag
                   FROM price_qc_flag_all) a
            ON (a.extraction_date, a.station_id, a.fuel_name, a.self_service)
             = (fp.extraction_date, fp.station_id, fp.fuel_name, fp.self_service)
        WHERE fs.fuel_class = 'diesel' AND fp.self_service = 1 AND fp.price_reported_at IS NOT NULL""",
                            db["conn"])
    reports = (raw.sort_values("extraction_date")
               .drop_duplicates(["station_id", "fuel_name", "self_service", "price_reported_at"], keep="last"))
    reports = reports[~reports["flagged"]].assign(month=lambda d: d["price_reported_at"].dt.strftime("%Y-%m"))
    assert len(reports) < len(raw)  # repeated reports and the placeholder are left out
    stations = reports.groupby(["province", "month", "station_id"])["price"].mean().reset_index()
    expected = {(r.province, r.month): r for r in stations.groupby(["province", "month"])["price"]
                .agg(mean="mean", q25=lambda p: p.quantile(0.25), stations="size").reset_index().itertuples()}
    got = {(p, r["month"]): r for p, rows in data["provinces"].items() for r in rows}
    assert got.keys() == expected.keys()
    for key, r in got.items():
        assert r["mean"] == pytest.approx(expected[key].mean, abs=1e-4), key
        assert r["q25"] == pytest.approx(expected[key].q25, abs=1e-4), key
        assert r["stations"] == expected[key].stations, key

    standard = _get(client, "/api/insights", level="standard", fuel="LPG")
    assert standard["fuel"] == "LPG" and standard["provinces"]
    for params in [{"level": "any"}, {"level": "class", "fuel": "B7"}, {"fuel": "petrol", "station_type": "no"},
                   {"service": "both"}]:
        _get(client, "/api/insights", 400, **params)
