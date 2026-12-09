"""Address suggestions of /api/geocode: where the user is, for the search bar of the map.

Photon (https://photon.komoot.io, settings.GEOCODER_URL) is OpenStreetMap search
made for suggestions while typing, which Nominatim forbids. When the user presses
Enter, one search goes to Nominatim (settings.NOMINATIM_URL; at most one request a
second, as its usage policy asks), so a slow Photon does not stop the search. The page sends what is typed here, never to another site, so its
Content-Security-Policy stays "own origin only". Photon's answers are cached per
process. The API's workers wait for it, so the timeout is short, and after a
failure Photon is not asked again for a minute: the public instance can be slow.
"""

from __future__ import annotations

import functools
import logging
import threading
import time

import requests
from django.conf import settings


log = logging.getLogger(__name__)

TIMEOUT_S = 4
PAUSE_AFTER_FAILURE_S = 60
USER_AGENT = "mdmc-fuel-prices-map/1.0"
MIN_CHARS = 3
MAX_CHARS = 200
MAX_RESULTS = 10


class GeocoderUnavailable(RuntimeError):
    """The geocoding service did not answer, or answered with an error."""


_down_until = 0.0
_down_lock = threading.Lock()


def _label(props: dict) -> tuple[str, str]:
    """(name, detail) of a Photon feature: "Via Aquileia 12", "33100 Udine (UD), Friuli Venezia Giulia"."""
    street = " ".join(p for p in (props.get("street"), props.get("housenumber")) if p)
    name = props.get("name") or street or props.get("city") or ""
    if props.get("name") and street and street != name:
        name = f"{name}, {street}"
    place = props.get("city") or props.get("town") or props.get("village") or props.get("locality")
    detail = [" ".join(p for p in (props.get("postcode"), place) if p and p != name)]
    detail += [props.get(k) for k in ("county", "state") if props.get(k) and props.get(k) not in (name, place)]
    return name, ", ".join(d for d in detail if d)


def parse(collection: dict, limit: int) -> list[dict]:
    """The suggestions of a Photon FeatureCollection: label, name, detail, lat, lon, type.
    Places outside Italy and duplicates (same label) are left out."""
    out, seen = [], set()
    for feature in collection.get("features", []):
        props, geometry = feature.get("properties", {}), feature.get("geometry") or {}
        if props.get("countrycode", "IT").upper() != "IT" or geometry.get("type") != "Point":
            continue
        name, detail = _label(props)
        label = ", ".join(p for p in (name, detail) if p)
        if not name or label in seen:
            continue
        seen.add(label)
        lon, lat = geometry["coordinates"][:2]
        out.append({"label": label, "name": name, "detail": detail, "lat": float(lat), "lon": float(lon),
                    "type": props.get("type") or props.get("osm_value"), })
        if len(out) == limit:
            break
    return out


def _fetch(query: str, limit: int, bias: tuple[float, float] | None) -> dict:
    """One request to Photon (more results than asked: some are dropped by `parse`)."""
    global _down_until
    if time.monotonic() < _down_until:
        raise GeocoderUnavailable("the street search is not available right now")
    params: dict = {"q": query, "limit": min(limit * 2, 20), "bbox": settings.GEOCODER_BBOX}
    if bias is not None:
        params["lat"], params["lon"] = bias
    try:
        response = requests.get(settings.GEOCODER_URL, params=params, timeout=TIMEOUT_S,
                                headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("geocoder: %s; not asked again for %d s", e, PAUSE_AFTER_FAILURE_S)
        with _down_lock:
            _down_until = time.monotonic() + PAUSE_AFTER_FAILURE_S
        raise GeocoderUnavailable("the street search is not available right now") from e


@functools.lru_cache(maxsize=2048)
def _cached(query: str, limit: int, bias: tuple[float, float] | None) -> tuple[dict, ...]:
    return tuple(parse(_fetch(query, limit, bias), limit))


def suggest(query: str, limit: int = 5, lat: float | None = None, lon: float | None = None) -> list[dict]:
    """Up to `limit` places in Italy from Photon matching `query`, nearest to (lat, lon) first
    when given. The bias is rounded to about 10 km, so nearby searches share the cache."""
    query = " ".join(query.split()).lower()
    bias = None if lat is None or lon is None else (round(lat, 1), round(lon, 1))
    return [dict(r) for r in _cached(query, limit, bias)]


_nominatim_lock = threading.Lock()
_nominatim_last = 0.0


def parse_nominatim(places: list[dict]) -> list[dict]:
    """The results of a Nominatim jsonv2 search, as `parse` gives Photon's."""
    out = []
    for place in places:
        a = place.get("address") or {}
        parts = [p.strip() for p in place.get("display_name", "").split(",") if p.strip()]
        if not parts:
            continue
        road = " ".join(p for p in (a.get("road"), a.get("house_number")) if p)
        name = road or place.get("name") or parts[0]
        town = a.get("city") or a.get("town") or a.get("village") or a.get("municipality")
        detail = ", ".join(p for p in (" ".join(p for p in (a.get("postcode"), town) if p), a.get("county"),
                                       a.get("state")) if p and p != name)
        out.append({"label": ", ".join(p for p in (name, detail) if p), "name": name, "detail": detail,
                    "lat": float(place["lat"]), "lon": float(place["lon"]), "type": place.get("type")})
    return out


@functools.lru_cache(maxsize=1024)
def _cached_search(query: str, limit: int) -> tuple[dict, ...]:
    global _nominatim_last
    with _nominatim_lock:  # at most one request a second from this process
        time.sleep(max(0.0, _nominatim_last + 1.0 - time.monotonic()))
        _nominatim_last = time.monotonic()
        try:
            response = requests.get(
                settings.NOMINATIM_URL, timeout=TIMEOUT_S * 2,
                params={"q": query, "format": "jsonv2", "countrycodes": "it", "limit": limit,
                        "addressdetails": 1},
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            response.raise_for_status()
            places = response.json()
        except (requests.RequestException, ValueError) as e:
            log.warning("nominatim: %s", e)
            raise GeocoderUnavailable("the address search is not available right now") from e
    return tuple(parse_nominatim(places))


def search(query: str, limit: int = 5) -> list[dict]:
    """Up to `limit` places in Italy for `query` from Nominatim: one deliberate search (Enter)."""
    return [dict(r) for r in _cached_search(" ".join(query.split()).lower(), limit)]

