"""The optimal stations of /api/optimal: src/optimal_station.py on the prices of the database.

The road network (settings.ROAD_GRAPH, data/osm/fvg_drive.graphml, downloaded by
`python src/optimal_station.py download-map` or by the worker on its first start)
is loaded once per process, at the first request or at start-up (wsgi.py), and
kept in memory: about 10 s and 1 GB for Friuli Venezia Giulia. While the file is
missing the endpoint answers 503 and the next request tries again.
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path

from django.conf import settings

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

log = logging.getLogger(__name__)

# rank=cost: what a refill costs, the fuel burnt driving there and back included, so a
# farther station wins only if it saves money (checked on real FVG data: docs/api.md)
REFILL_LITRES = 40
CONSUMPTION_L_PER_KM = 0.07  # an average car, 7 l/100 km
RANKS = ("cost", "distance")


def trip_cost(price: float, drive_km: float) -> float:
    """EUR: REFILL_LITRES at `price`, plus the fuel to drive `drive_km` there and back."""
    return price * (REFILL_LITRES + 2 * drive_km * CONSUMPTION_L_PER_KM)

_lock = threading.Lock()
_graph = None


class RoadMapUnavailable(RuntimeError):
    """The road network is not there (yet) or cannot be read."""


def graph():
    """The road network, loaded at the first call."""
    global _graph
    if _graph is not None:
        return _graph
    with _lock:
        if _graph is None:
            path = Path(settings.ROAD_GRAPH)
            if not path.exists():
                raise RoadMapUnavailable(
                    f"the road network is not available yet ({path.name}): "
                    "run `python src/optimal_station.py download-map`")
            import optimal_station

            log.info("loading the road network %s", path)
            try:
                loaded = optimal_station.load_graph(path)
                optimal_station.nearest_nodes(loaded, [0.0], [0.0])  # builds the node index now
            except Exception as e:  # a partial or corrupt file: report it, retry on the next request
                log.exception("cannot load the road network %s", path)
                raise RoadMapUnavailable(f"the road network cannot be read: {e}") from e
            log.info("road network loaded: %d nodes, %d edges", loaded.number_of_nodes(),
                     loaded.number_of_edges())
            _graph = loaded
    return _graph


def warm_up() -> None:
    """Load the road network now if it is there (gunicorn --preload shares it between workers)."""
    try:
        graph()
    except RoadMapUnavailable as e:
        log.warning("%s; /api/optimal answers 503 until it is", e)


def stations_frame(rows: list[dict]):
    """The prices of queries.day_prices as the station table of optimal_station: one row per
    (station, fuel class), its cheapest price. Rows without a fuel class are left out."""
    import pandas as pd

    columns = ["station_id", "brand", "station_name", "address", "municipality", "province",
               "latitude", "longitude", "fuel_class", "fuel_name", "fuel_standard_name", "self_service",
               "price", "reported_at", "flag", "untrustworthy"]
    df = pd.DataFrame([{c: r.get(c) for c in columns} for r in rows if r.get("fuel_class")], columns=columns)
    if df.empty:
        return df
    df[["latitude", "longitude", "price"]] = df[["latitude", "longitude", "price"]].astype(float)
    return (df.sort_values(["price", "station_id"]).drop_duplicates(["station_id", "fuel_class"])
            .reset_index(drop=True))


def optimal(rows: list[dict], lat: float, lon: float, radius_km: float, rank: str, routes: int) -> list[dict]:
    """The stations of `rows` within `radius_km` of (lat, lon) that can be reached by road, best
    first: by `trip_cost` (rank "cost") or by driving distance ("distance"); the first `routes`
    with their route (a few kB each), the others with route None."""
    import optimal_station

    road = graph()
    stations = stations_frame(rows)
    if stations.empty:
        return []
    classes = sorted(stations["fuel_class"].unique())
    found = optimal_station.find_stations(road, stations, lon, lat, radius_km, classes, routes=True)
    found["trip_cost"] = trip_cost(found["price"], found["drive_km"])
    by = ["trip_cost", "drive_km"] if rank == "cost" else ["drive_km", "price"]
    found = found.sort_values(by, kind="stable")
    out = []
    for i, r in enumerate(found.itertuples(index=False)):
        out.append({
            "station_id": int(r.station_id), "brand": r.brand, "station_name": r.station_name,
            "address": r.address, "municipality": r.municipality, "province": r.province,
            "rating": None if r.flag is None else {"flag": r.flag, "untrustworthy": bool(r.untrustworthy)},
            "fuel": r.fuel_name, "standard": r.fuel_standard_name, "class": r.fuel_class,
            "self_service": r.self_service == 1, "price": float(r.price), "reported_at": r.reported_at,
            "straight_km": round(float(r.straight_km), 2), "drive_km": round(float(r.drive_km), 2),
            "drive_min": round(float(r.drive_min), 1), "trip_cost": round(float(r.trip_cost), 2),
            "geometry": {"type": "Point", "coordinates": [float(r.longitude), float(r.latitude)]},
            "route": None if i >= routes else {
                "type": "LineString", "coordinates": [[round(x, 6), round(y, 6)] for x, y in r.route]},
        })
    return out
