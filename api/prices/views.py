"""JSON endpoints of the fuel prices API (docs/api.md). Every endpoint is GET only.

/api/health                      database reachable, latest day
/api/dates                       days with prices
/api/fuels                       fuel standards and classes, to filter on
/api/prices                      prices of a day as GeoJSON, one feature per station
/api/stations/<id>               a station on a day: details, prices with quality flags, rating
/api/stations/<id>/prices        a station's prices over a period
/api/optimal                     around a point: the best stations by price and driving distance, with routes
/api/geocode                     address suggestions while typing, for the map's search bar
/api/insights                    monthly prices by province since 2015, with events that moved them
"""

from __future__ import annotations

import datetime as dt
import functools
import logging
from collections.abc import Callable

from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.utils.cache import patch_cache_control
from django.views.decorators.http import require_GET

from . import geocode, insights, queries, routing
from .models import DailyDetail, FuelStandard, Station, StationVersion

log = logging.getLogger(__name__)

MAX_RADIUS_KM = 200
MAX_OPTIMAL_RADIUS_KM = 25  # the route search grows with the radius (src/optimal_station.py)
DEFAULT_OPTIMAL_RADIUS_KM = 5
DEFAULT_PRICE_WEIGHT = 0.85  # the map's "cheapest", chosen on real data (docs/api.md)
DEFAULT_ROUTES = 5  # routes returned, best stations first
MAX_ROUTES = 100
MAX_HISTORY_DAYS = 400
DEFAULT_HISTORY_DAYS = 90
CACHE_SECONDS = 300  # the data changes once a day


class BadRequest(ValueError):
    """A parameter is missing or invalid (HTTP 400)."""


class NotFound(LookupError):
    """No such day or station (HTTP 404)."""

    def __init__(self, message: str, **extra: object) -> None:
        super().__init__(message)
        self.extra = extra


def api(view: Callable | None = None, *, max_age: int = CACHE_SECONDS) -> Callable:
    """GET only; errors as JSON: 400 bad parameter, 404 not found, 503 database down.

    Successful answers may be cached `max_age` seconds; 0 makes the browser ask again
    every time (`@api(max_age=0)`), for answers that change when a new day is loaded.
    """
    if view is None:
        return functools.partial(api, max_age=max_age)

    @require_GET
    @functools.wraps(view)
    def wrapper(request: HttpRequest, *args: object, **kwargs: object) -> JsonResponse:
        try:
            response = JsonResponse(view(request, *args, **kwargs), json_dumps_params={"ensure_ascii": False})
        except BadRequest as e:
            return JsonResponse({"error": str(e)}, status=400)
        except NotFound as e:
            return JsonResponse({"error": str(e), **e.extra}, status=404)
        except DatabaseError:
            log.exception("database error")
            return JsonResponse({"error": "database unavailable"}, status=503)
        except (routing.RoadMapUnavailable, geocode.GeocoderUnavailable) as e:
            return JsonResponse({"error": str(e)}, status=503)
        except insights.NotReady as e:
            response = JsonResponse({"error": str(e)}, status=503)
            response["Retry-After"] = "15"
            return response
        if max_age:
            patch_cache_control(response, public=True, max_age=max_age)
        else:
            patch_cache_control(response, no_cache=True)
        return response

    return wrapper


# ---------------------------------------------------------------- parameters


def _date(request: HttpRequest, name: str, default: dt.date | None = None) -> dt.date | None:
    value = request.GET.get(name)
    if not value:
        return default
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise BadRequest(f"{name}: expected a date YYYY-MM-DD, got {value!r}") from None


def _floats(request: HttpRequest, name: str, count: int) -> list[float] | None:
    value = request.GET.get(name)
    if not value:
        return None
    try:
        numbers = [float(v) for v in value.split(",")]
    except ValueError:
        numbers = []
    if len(numbers) != count:
        raise BadRequest(f"{name}: expected {count} numbers separated by commas, got {value!r}")
    return numbers


def _number(request: HttpRequest, name: str) -> float | None:
    numbers = _floats(request, name, 1)
    return numbers[0] if numbers else None


def _flag(request: HttpRequest, name: str) -> bool:
    value = request.GET.get(name, "").lower()
    if value in ("", "0", "false", "no"):
        return False
    if value in ("1", "true", "yes"):
        return True
    raise BadRequest(f"{name}: expected true or false, got {value!r}")


def _service(request: HttpRequest) -> int | None:
    value = request.GET.get("service", "")
    services = {"": None, "self": 1, "attended": 0}
    if value not in services:
        raise BadRequest(f"service: expected self or attended, got {value!r}")
    return services[value]


def _standards(request: HttpRequest) -> list[str] | None:
    """`fuel`: fuel standards (E5, B7, ...) or classes (petrol, diesel, ...), comma separated."""
    value = request.GET.get("fuel", "")
    if not value:
        return None
    rows = list(FuelStandard.objects.values_list("fuel_standard_name", "fuel_class"))
    by_code = {code.upper(): code for code, _ in rows}
    codes: list[str] = []
    for item in (v.strip() for v in value.split(",") if v.strip()):
        if item.upper() in by_code:
            codes.append(by_code[item.upper()])
        elif item.lower() in {c for _, c in rows}:
            codes += [code for code, c in rows if c == item.lower()]
        else:
            known = ", ".join([code for code, _ in rows] + sorted({c for _, c in rows}))
            raise BadRequest(f"fuel: unknown {item!r} (known: {known})")
    return sorted(set(codes))


def _area(request: HttpRequest) -> queries.Box | queries.Circle | None:
    box = _floats(request, "bbox", 4)
    lat, lon, radius = (_number(request, n) for n in ("lat", "lon", "radius_km"))
    if box is not None and (lat, lon, radius) != (None, None, None):
        raise BadRequest("give either bbox or lat, lon and radius_km, not both")
    if box is not None:
        min_lon, min_lat, max_lon, max_lat = box
        if not (-180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90):
            raise BadRequest("bbox: expected min_lon,min_lat,max_lon,max_lat with min < max")
        return queries.Box(min_lon, min_lat, max_lon, max_lat)
    if (lat, lon, radius) == (None, None, None):
        return None
    if None in (lat, lon, radius):
        raise BadRequest("a circle needs lat, lon and radius_km")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < radius <= MAX_RADIUS_KM):
        raise BadRequest(f"lat, lon or radius_km out of range (radius_km at most {MAX_RADIUS_KM})")
    return queries.Circle(lat, lon, radius)


def _latest_day() -> dt.date:
    """The latest day loaded; 404 while the database is empty."""
    latest = queries.latest_day()
    if latest is None:
        raise NotFound("the database has no prices yet")
    return latest


def _loaded_day(request: HttpRequest) -> dt.date:
    """`date`, which must be loaded; default the latest day."""
    day = _date(request, "date") or _latest_day()
    if not DailyDetail.objects.filter(extraction_date=day).exists():
        before = DailyDetail.objects.filter(extraction_date__lt=day).order_by("-extraction_date").first()
        after = DailyDetail.objects.filter(extraction_date__gt=day).order_by("extraction_date").first()
        raise NotFound(f"no prices for {day}", previous=before and before.extraction_date.isoformat(),
                       next=after and after.extraction_date.isoformat())
    return day


# ---------------------------------------------------------------- endpoints


@require_GET
def health(request: HttpRequest) -> JsonResponse:
    """Database reachable: 200 with the latest day, else 503."""
    try:
        latest = queries.latest_day()
    except DatabaseError as e:
        return JsonResponse({"status": "error", "error": str(e).strip().splitlines()[0]}, status=503)
    return JsonResponse({"status": "ok", "latest_day": latest and latest.isoformat()})


@api(max_age=0)
def dates(request: HttpRequest) -> dict:
    """Every loaded day, in order. Not cached: the map takes its default day from `last`."""
    days = [d.isoformat() for d in DailyDetail.objects.values_list("extraction_date", flat=True)]
    return {"count": len(days), "first": days[0] if days else None, "last": days[-1] if days else None,
            "days": days}


@api
def fuels(request: HttpRequest) -> dict:
    """The fuel standards and classes accepted by `fuel`."""
    rows = FuelStandard.objects.all()
    return {"fuels": [{"code": f.fuel_standard_name, "class": f.fuel_class, "unit": f.unit,
                       "name": f.description_en} for f in rows],
            "classes": sorted({f.fuel_class for f in rows})}


@api
def prices(request: HttpRequest) -> dict:
    """Prices of one day as a GeoJSON FeatureCollection, one Point per station.

    Parameters: date (default latest), fuel, service (self|attended), bbox or
    lat+lon+radius_km, reliable (only stations not rated untrustworthy),
    suspect (include prices outside the plausible range or placeholders).
    """
    day = _loaded_day(request)
    standards, service, area = _standards(request), _service(request), _area(request)
    reliable, with_suspect = _flag(request, "reliable"), _flag(request, "suspect")
    rows = queries.day_prices(day, standards, service, area, reliable)

    features: dict[int, dict] = {}
    by_standard: dict[str, list[float]] = {}
    rating_quarter = None
    for r in rows:
        if r["suspect"] and not with_suspect:
            continue
        rating_quarter = rating_quarter or r["rating_quarter"]
        feature = features.get(r["station_id"])
        if feature is None:
            props = {"station_id": r["station_id"], **{f: r[f] for f in queries.STATION_FIELDS},
                     "rating": None if r["flag"] is None else {"flag": r["flag"],
                                                               "untrustworthy": r["untrustworthy"],
                                                               "location": r["location_flag"],
                                                               "location_reasons": r["location_reasons"]},
                     "prices": []}
            if "distance_km" in r:
                props["distance_km"] = round(float(r["distance_km"]), 2)
            feature = features[r["station_id"]] = {
                "type": "Feature", "id": r["station_id"],
                "geometry": {"type": "Point", "coordinates": [r["longitude"], r["latitude"]]},
                "properties": props}
        feature["properties"]["prices"].append({
            "fuel": r["fuel_name"], "standard": r["fuel_standard_name"], "class": r["fuel_class"],
            "unit": r["unit"], "self_service": r["self_service"] == 1, "price": r["price"],
            "reported_at": r["reported_at"], "suspect": r["suspect"]})
        if r["fuel_standard_name"] and not r["suspect"]:
            by_standard.setdefault(r["fuel_standard_name"], []).append(r["price"])
    return {
        "type": "FeatureCollection",
        "date": day.isoformat(),
        "rating_quarter": rating_quarter,
        "filters": {"fuel": standards, "service": request.GET.get("service") or None,
                    "reliable": reliable, "suspect": with_suspect},
        "stats": {"stations": len(features),
                  "prices": sum(len(f["properties"]["prices"]) for f in features.values()),
                  "without_location": queries.stations_without_location(day),
                  "by_fuel": {code: queries.price_stats(v) for code, v in sorted(by_standard.items())}},
        "features": list(features.values()),
    }


@api
def optimal(request: HttpRequest) -> dict:
    """The stations worth driving to from a point: within radius_km in a straight line,
    reachable by road, ranked by a trade-off of price and driving distance
    (src/optimal_station.py), the best ones with their route as a GeoJSON LineString.

    Parameters: lat and lon (required), radius_km (default 5, at most 25), date
    (default latest), fuel, service (self|attended), reliable, price_weight (0-1,
    default 0.85: 1 ranks by price only, 0 by distance only), routes (how many of
    the best stations get their route, default 5, at most 100). Suspect prices are
    left out. A station is ranked once per fuel class, with its cheapest price.
    Every station is kept, also those whose location is likely wrong: rating.location
    says so, and the map marks them.
    """
    lat, lon = _number(request, "lat"), _number(request, "lon")
    if lat is None or lon is None:
        raise BadRequest("lat and lon are required")
    radius = _number(request, "radius_km")
    radius = DEFAULT_OPTIMAL_RADIUS_KM if radius is None else radius
    weight = _number(request, "price_weight")
    weight = DEFAULT_PRICE_WEIGHT if weight is None else weight
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise BadRequest("lat or lon out of range")
    if not 0 < radius <= MAX_OPTIMAL_RADIUS_KM:
        raise BadRequest(f"radius_km: expected more than 0 and at most {MAX_OPTIMAL_RADIUS_KM}")
    if not 0 <= weight <= 1:
        raise BadRequest("price_weight: expected a number from 0 to 1")
    routes = _number(request, "routes")
    routes = DEFAULT_ROUTES if routes is None else routes
    if not (routes == int(routes) and 0 <= routes <= MAX_ROUTES):
        raise BadRequest(f"routes: expected a whole number from 0 to {MAX_ROUTES}")
    day = _loaded_day(request)
    standards, service, reliable = _standards(request), _service(request), _flag(request, "reliable")
    rows = [r for r in queries.day_prices(day, standards, service, queries.Circle(lat, lon, radius), reliable)
            if not r["suspect"]]
    found = routing.optimal(rows, lat, lon, radius, weight, int(routes))
    return {
        "date": day.isoformat(),
        "origin": {"type": "Point", "coordinates": [lon, lat]},
        "radius_km": radius,
        "price_weight": weight,
        "filters": {"fuel": standards, "service": request.GET.get("service") or None, "reliable": reliable},
        "count": len(found),
        "best": found[0]["station_id"] if found else None,
        "stations": found,
    }


@api
def geocode_view(request: HttpRequest) -> dict:
    """Addresses and places in Italy matching `q` (at least 3 characters): where the user
    is, for the search bar of the map. Parameters: q, limit (1-10, default 5), lat and lon
    (optional: nearer places first), final (true: the search of Enter, from Nominatim; else
    suggestions while typing, from Photon). See api/prices/geocode.py.
    """
    query = " ".join(request.GET.get("q", "").split())
    if not geocode.MIN_CHARS <= len(query) <= geocode.MAX_CHARS:
        raise BadRequest(f"q: expected {geocode.MIN_CHARS} to {geocode.MAX_CHARS} characters")
    limit = _number(request, "limit")
    limit = 5 if limit is None else limit
    if not (limit == int(limit) and 1 <= limit <= geocode.MAX_RESULTS):
        raise BadRequest(f"limit: expected a whole number from 1 to {geocode.MAX_RESULTS}")
    lat, lon = _number(request, "lat"), _number(request, "lon")
    if (lat is None) != (lon is None):
        raise BadRequest("give both lat and lon, or neither")
    if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise BadRequest("lat or lon out of range")
    if _flag(request, "final"):
        return {"query": query, "results": geocode.search(query, int(limit))}
    return {"query": query, "results": geocode.suggest(query, int(limit), lat, lon)}


@api
def station(request: HttpRequest, station_id: int) -> dict:
    """A station on `date` (default latest): details valid that day, prices with every
    quality flag, rating, and the days it was seen."""
    row = Station.objects.filter(station_id=station_id).first()
    if row is None:
        raise NotFound(f"no station {station_id}")
    day = _date(request, "date") or _latest_day()
    versions = StationVersion.objects.filter(station_id=station_id)
    version = (versions.filter(valid_from__lte=day).exclude(valid_to__lte=day).first()
               or versions.order_by("valid_from").first())
    details = None
    if version is not None:
        details = {f: getattr(version, f) for f in queries.STATION_FIELDS}
        details |= {"latitude": version.latitude, "longitude": version.longitude,
                    "valid_from": version.valid_from.isoformat(),
                    "valid_to": version.valid_to and version.valid_to.isoformat()}
    return {"station_id": station_id, "date": day.isoformat(), "details": details,
            "first_seen": row.first_seen_date and row.first_seen_date.isoformat(),
            "last_seen": row.last_seen_date and row.last_seen_date.isoformat(),
            **queries.station_day(station_id, day)}


@api
def station_prices(request: HttpRequest, station_id: int) -> dict:
    """A station's prices from `from` to `to` (default: the 90 days up to the latest day)."""
    if not Station.objects.filter(station_id=station_id).exists():
        raise NotFound(f"no station {station_id}")
    end = _date(request, "to") or _latest_day()
    start = _date(request, "from", end - dt.timedelta(days=DEFAULT_HISTORY_DAYS - 1))
    if start > end:
        raise BadRequest("from is after to")
    if (end - start).days >= MAX_HISTORY_DAYS:
        raise BadRequest(f"at most {MAX_HISTORY_DAYS} days at a time")
    rows = queries.station_history(station_id, start, end, _standards(request), _service(request))
    return {"station_id": station_id, "from": start.isoformat(), "to": end.isoformat(),
            "prices": [r | {"date": r["date"].isoformat()} for r in rows]}


@api
def insights_view(request: HttpRequest) -> dict:
    """Monthly prices by province, as the Shiny app of deploy/price_trend_plots (see
    api/prices/insights.py). Parameters: level (class|standard, default class), fuel (a
    class or a standard of that level, default diesel), service (self|attended), station_type
    (one of station_types; absent: all). 503 while the monthly prices are first prepared.
    """
    level = request.GET.get("level") or "class"
    if level not in ("class", "standard"):
        raise BadRequest(f"level: expected class or standard, got {level!r}")
    fuels = list(FuelStandard.objects.values_list("fuel_standard_name", "fuel_class", "unit"))
    choices = {(code if level == "standard" else cls): unit for code, cls, unit in fuels}
    fuel = request.GET.get("fuel") or "diesel"
    if fuel not in choices:
        raise BadRequest(f"fuel: expected one of {', '.join(sorted(choices))} with level={level}, got {fuel!r}")
    service = _service(request)
    table = insights.station_months(_latest_day())
    types = sorted(table["station_type"].unique())
    station_type = request.GET.get("station_type") or None
    if station_type is not None and station_type not in types:
        raise BadRequest(f"station_type: expected one of {', '.join(types)}, got {station_type!r}")
    return {
        "level": level, "fuel": fuel, "unit": choices[fuel], "service": request.GET.get("service") or None,
        "station_type": station_type, "station_types": types,
        "provinces": insights.province_months(table, level, fuel, service, station_type),
        "events": [{"date": d, "event": e} for d, e in insights.EVENTS],
    }
