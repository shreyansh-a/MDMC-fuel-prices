"""SQL of the API: prices of a day for the map, one station, a station's price history.

Every query reads the schema set as the connection's search_path (settings.SCHEMA)
inside a read-only transaction. Station details are those valid on the day
(station_day.station_version_id); the rating is the station performance linked to
the day (daily_detail.performance_run_id, normally the previous quarter), with
"absent" for a station the run did not rate, as in the view fuel_price_flat,
and its location check (station_performance.location_flag, empty if not checked).
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass
from decimal import Decimal

from django.db import connection

PRICE_RANGE = (0.40, 5.00)  # EUR, as build_fuel_db.PRICE_RANGE (checked by tests/test_api.py)
EARTH_RADIUS_KM = 6371.0088
STATION_FIELDS = ["station_name", "brand", "operator", "station_type", "address", "municipality", "province"]
# location_flag values saying the stored point is wrong (docs/station_flags.md#location-flag): the
# optimal station leaves these stations out, as their distance and route would be wrong too
LOCATION_WRONG = ("likely wrong", "corrected by hand")

_RATING = """
    CASE WHEN pr.performance_run_id IS NULL THEN NULL ELSE coalesce(sp.flag, 'absent') END AS flag,
    coalesce(sp.untrustworthy, 0) = 1 AS untrustworthy, pr.quarter AS rating_quarter,
    sp.location_flag"""
_RATING_JOINS = """
    JOIN daily_detail dd ON dd.extraction_date = fp.extraction_date
    LEFT JOIN performance_run pr ON pr.performance_run_id = dd.performance_run_id
    LEFT JOIN station_performance sp
        ON sp.performance_run_id = dd.performance_run_id AND sp.station_id = fp.station_id"""
_SUSPECT = """(fp.price NOT BETWEEN %(price_min)s AND %(price_max)s OR EXISTS (
        SELECT 1 FROM fuel_price_qc_flag q WHERE q.extraction_date = fp.extraction_date
        AND q.station_id = fp.station_id AND q.fuel_name = fp.fuel_name
        AND q.self_service = fp.self_service AND q.qc_flag = 'price_placeholder')) AS suspect"""


@dataclass(frozen=True)
class Box:
    """A longitude/latitude rectangle."""

    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float


@dataclass(frozen=True)
class Circle:
    """A point and a radius in km."""

    lat: float
    lon: float
    radius_km: float

    def box(self) -> Box:
        """The rectangle around the circle (a cheap pre-filter)."""
        dlat = math.degrees(self.radius_km / EARTH_RADIUS_KM)
        dlon = dlat / max(math.cos(math.radians(self.lat)), 0.01)
        return Box(self.lon - dlon, self.lat - dlat, self.lon + dlon, self.lat + dlat)


def _rows(query: str, params: dict | list | tuple = ()) -> list[dict]:
    with connection.cursor() as cur:
        cur.execute(query, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _float(value: Decimal | float | None) -> float | None:
    return None if value is None else float(value)


def latest_day() -> dt.date | None:
    """The last extraction date loaded."""
    return _rows("SELECT max(extraction_date) AS day FROM daily_detail")[0]["day"]


def day_prices(day: dt.date, standards: list[str] | None = None, self_service: int | None = None,
               area: Box | Circle | None = None, reliable_only: bool = False) -> list[dict]:
    """Every price of `day` at a station with coordinates, with station details and rating.

    `standards` keeps those fuel standards (fuel_standard_name), `self_service`
    one service mode, `area` the stations inside it, `reliable_only` the
    stations not rated untrustworthy. One dict per price, ordered by station.
    """
    params: dict = {"day": day, "price_min": PRICE_RANGE[0], "price_max": PRICE_RANGE[1]}
    where = ["fp.extraction_date = %(day)s", "sv.latitude IS NOT NULL", "sv.longitude IS NOT NULL"]
    distance = ""
    if standards is not None:
        where.append("fn.fuel_standard_name = ANY(%(standards)s)")
        params["standards"] = standards
    if self_service is not None:
        where.append("fp.self_service = %(self_service)s")
        params["self_service"] = self_service
    if reliable_only:
        where.append("coalesce(sp.untrustworthy, 0) = 0")
    if area is not None:
        box = area.box() if isinstance(area, Circle) else area
        where.append("sv.longitude BETWEEN %(min_lon)s AND %(max_lon)s "
                     "AND sv.latitude BETWEEN %(min_lat)s AND %(max_lat)s")
        params |= vars(box)
    if isinstance(area, Circle):
        haversine = (f"2 * {EARTH_RADIUS_KM} * asin(sqrt(power(sin(radians(sv.latitude - %(lat)s) / 2), 2) "
                     "+ cos(radians(%(lat)s)) * cos(radians(sv.latitude)) "
                     "* power(sin(radians(sv.longitude - %(lon)s) / 2), 2)))")
        distance = f", {haversine} AS distance_km"
        where.append(f"{haversine} <= %(radius_km)s")
        params |= {"lat": area.lat, "lon": area.lon, "radius_km": area.radius_km}
    rows = _rows(f"""
        SELECT fp.station_id, {', '.join(f'sv.{c}' for c in STATION_FIELDS)}, sv.latitude, sv.longitude,
            fp.fuel_name, fn.fuel_standard_name, fs.fuel_class, fs.unit, fp.self_service, fp.price,
            to_char(fp.price_reported_at, 'YYYY-MM-DD"T"HH24:MI:SS') AS reported_at,
            {_SUSPECT}, {_RATING}{distance}
        FROM fuel_price fp
        JOIN station_day sd ON sd.extraction_date = fp.extraction_date AND sd.station_id = fp.station_id
        JOIN station_version sv ON sv.station_version_id = sd.station_version_id
        JOIN fuel_name fn ON fn.fuel_name = fp.fuel_name
        LEFT JOIN fuel_standard fs ON fs.fuel_standard_name = fn.fuel_standard_name
        {_RATING_JOINS}
        WHERE {' AND '.join(where)}
        ORDER BY fp.station_id, fn.fuel_standard_name, fp.fuel_name, fp.self_service DESC""", params)
    for r in rows:
        r["price"] = _float(r["price"])
    return rows


def stations_without_location(day: dt.date) -> int:
    """Stations with prices on `day` that cannot be placed on the map."""
    return _rows("""
        SELECT count(*) AS n FROM station_day sd
        LEFT JOIN station_version sv ON sv.station_version_id = sd.station_version_id
        WHERE sd.extraction_date = %s AND (sv.latitude IS NULL OR sv.longitude IS NULL)""", [day])[0]["n"]


def price_stats(prices: list[float]) -> dict:
    """min, median, max and count of prices."""
    return {"count": len(prices), "min": min(prices), "median": round(statistics.median(prices), 3),
            "max": max(prices)}


def station_day(station_id: int, day: dt.date) -> dict:
    """A station's prices on `day`, every quality flag included, and its rating."""
    prices = _rows("""
        SELECT fuel_name, fuel_standard_name, fuel_class, self_service, price, price_reported_at,
               qc_flags, station_flag, station_untrustworthy, station_flags_quarter
        FROM fuel_price_flat WHERE extraction_date = %s AND station_id = %s
        ORDER BY fuel_standard_name, fuel_name, self_service DESC""", [day, station_id])
    rating = None
    if prices and prices[0]["station_flag"] is not None:
        first = prices[0]
        rating = {"flag": first["station_flag"], "untrustworthy": bool(first["station_untrustworthy"]),
                  "quarter": first["station_flags_quarter"], **station_location(station_id, day)}
    return {
        "rating": rating,
        "prices": [{"fuel": p["fuel_name"], "standard": p["fuel_standard_name"], "class": p["fuel_class"],
                    "self_service": bool(p["self_service"]), "price": float(p["price"]),
                    "reported_at": p["price_reported_at"] or None,
                    "qc_flags": p["qc_flags"].split(",") if p["qc_flags"] else []} for p in prices],
    }


def station_location(station_id: int, day: dt.date) -> dict:
    """The location check of the run linked to `day`: location (location_flag) and
    location_reasons, both None when the station was not checked."""
    rows = _rows("""
        SELECT sp.location_flag, sp.location_reasons
        FROM daily_detail dd
        JOIN station_performance sp
            ON sp.performance_run_id = dd.performance_run_id AND sp.station_id = %s
        WHERE dd.extraction_date = %s""", [station_id, day])
    first = rows[0] if rows else {}
    return {"location": first.get("location_flag"), "location_reasons": first.get("location_reasons")}


def station_history(station_id: int, start: dt.date, end: dt.date, standards: list[str] | None = None,
                    self_service: int | None = None) -> list[dict]:
    """The prices of a station from `start` to `end`, by day."""
    params: dict = {"station": station_id, "start": start, "end": end}
    where = ["fp.station_id = %(station)s", "fp.extraction_date BETWEEN %(start)s AND %(end)s"]
    if standards is not None:
        where.append("fn.fuel_standard_name = ANY(%(standards)s)")
        params["standards"] = standards
    if self_service is not None:
        where.append("fp.self_service = %(self_service)s")
        params["self_service"] = self_service
    rows = _rows(f"""
        SELECT fp.extraction_date AS date, fp.fuel_name AS fuel, fn.fuel_standard_name AS standard,
               fp.self_service = 1 AS self_service, fp.price
        FROM fuel_price fp JOIN fuel_name fn ON fn.fuel_name = fp.fuel_name
        WHERE {' AND '.join(where)}
        ORDER BY fp.extraction_date, fn.fuel_standard_name, fp.fuel_name, fp.self_service DESC""", params)
    for r in rows:
        r["price"] = _float(r["price"])
    return rows
