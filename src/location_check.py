"""Check stations' registered coordinates against OpenStreetMap.

MIMIT's registry gives each station's address and coordinates, typed in by the
operator, so a coordinate can be wrong (swapped, rounded, the company office).
This module checks a few stations (e.g. a "cheapest stations" table) against an
independent map, OpenStreetMap, through its Nominatim service:

- the fuel stations (amenity=fuel) mapped within about `box_m` metres of the
  coordinates. Many carry the tag `ref:mise`, MIMIT's own station ID: if the
  station's ID is found there, the map confirms which station it is and how
  far it is from the registered point;
- the municipality the coordinates fall in, to compare with the registered one.

Google Maps cannot be queried without an API key, so links to it are made for
checking by eye: one searching the address, one at the coordinates; if both
show the same station, the coordinates are right.

Results are cached in a JSON file, so the service is asked once per station
(its usage policy asks for at most one request a second).

Usage (in a notebook):
    from location_check import check_locations, maps_search_url, maps_point_url
    checked = check_locations(df)   # df: station_id, lat, lon, municipality

From the command line, for a station ID and its coordinates:
    python src/location_check.py 62555 45.958779 13.463721
"""

from __future__ import annotations

import argparse
import json
import math
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote_plus

import requests

CACHE = Path(__file__).resolve().parent.parent / "data" / "location_check.json"
NOMINATIM = "https://nominatim.openstreetmap.org"
HEADERS = {"User-Agent": "fuel-price-notebook/1.0 (location check)"}
TIMEOUT = 60
CONFIRMED_M = 150  # registered point within this distance of the mapped station: confirmed


def maps_point_url(lat: float, lon: float) -> str:
    """Google Maps at the coordinates."""
    return f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"


def maps_search_url(*parts: str) -> str:
    """Google Maps search for a text such as 'Agip Eni, Via Roma 1, Udine'."""
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(", ".join(p for p in parts if p))


def _m(lat1, lon1, lat2, lon2) -> int:
    """Distance in metres (haversine)."""
    la1, la2 = math.radians(lat1), math.radians(lat2)
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return round(2 * 6371000 * math.asin(math.sqrt(h)))


def _plain(text: str) -> str:
    """Upper case without accents or punctuation, to compare town names."""
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return " ".join("".join(c if c.isalnum() else " " for c in text.upper()).split())


def _get(path: str, params: dict):
    for attempt in range(3):
        r = requests.get(f"{NOMINATIM}/{path}", params=params, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code not in (429, 502, 503, 504):
            r.raise_for_status()
            return r.json()
        time.sleep(5 * (attempt + 1))
    r.raise_for_status()


def fuel_stations_near(lat: float, lon: float, box_m: int = 500) -> list[dict]:
    """Fuel stations mapped in OpenStreetMap within about box_m metres (a square box)."""
    dlat = box_m / 111_320
    dlon = box_m / (111_320 * math.cos(math.radians(lat)))
    found = _get("search", {"q": "fuel", "format": "jsonv2", "limit": 20, "bounded": 1, "extratags": 1,
                            "viewbox": f"{lon - dlon},{lat + dlat},{lon + dlon},{lat - dlat}"})
    out = []
    for el in found or []:
        if el.get("category") != "amenity" or el.get("type") != "fuel":
            continue
        tags = el.get("extratags") or {}
        out.append({"distance_m": _m(lat, lon, float(el["lat"]), float(el["lon"])),
                    "ref_mise": tags.get("ref:mise", ""), "name": el.get("name", ""),
                    "brand": tags.get("brand", tags.get("operator", "")),
                    "osm": f"https://www.openstreetmap.org/{el['osm_type']}/{el['osm_id']}"})
    return sorted(out, key=lambda e: e["distance_m"])


def town_at(lat: float, lon: float) -> str:
    """Municipality at the coordinates (Nominatim reverse geocoding)."""
    a = (_get("reverse", {"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 10,
                          "accept-language": "it"}) or {}).get("address", {})
    return a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or ""


def check_station(station_id, lat: float, lon: float) -> dict:
    """OpenStreetMap evidence for one station: the mapped station with the same MIMIT ID
    (or else the nearest one) and the town at the point."""
    near = fuel_stations_near(lat, lon)
    time.sleep(1)
    town = town_at(lat, lon)
    time.sleep(1)
    same = [e for e in near if e["ref_mise"].strip() == str(station_id)]
    best = same[0] if same else (near[0] if near else {})
    return {"osm_match": "same ID" if same else ("nearest" if near else "none"),
            "osm_distance_m": best.get("distance_m"), "osm_name": best.get("name", ""),
            "osm_brand": best.get("brand", ""), "osm_url": best.get("osm", ""), "osm_town": town}


def _brand_ok(brand: str, name: str, osm_brand: str) -> bool:
    """Does the mapped station carry the registry brand? Any word of the brand (e.g. 'Agip'
    or 'Eni' of 'Agip Eni') found in the map's name or brand counts; no-logo stations pass."""
    words = [w for w in _plain(brand).split() if len(w) >= 2]
    if not words or _plain(brand) in ("POMPE BIANCHE", "SENZA LOGO"):
        return True
    mapped = _plain(f"{name} {osm_brand}")
    return any(w in mapped for w in words)


def _verdict(match, dist, town_ok, brand_ok, osm_label) -> str:
    if match == "same ID" and dist <= CONFIRMED_M and town_ok:
        return "confirmed: same station on the map"
    if match == "same ID":
        return f"station is {dist} m from the registered point: check"
    if not town_ok:
        return "different town at the point: check"
    if match == "nearest" and dist <= CONFIRMED_M and brand_ok:
        return f"a station of this brand is mapped here ({dist} m, no ID on the map)"
    if match == "nearest" and dist <= CONFIRMED_M:
        return f"the map shows {osm_label} here ({dist} m): check"
    return "not on the map nearby: check by eye"


def check_locations(df, cache: Path | str = CACHE):
    """Add OpenStreetMap checks to a DataFrame with station_id, lat, lon, municipality
    and (optional) brand.

    New columns: osm_match ('same ID', 'nearest' or 'none'), osm_distance_m, osm_name,
    osm_brand, osm_url, osm_town, verdict.
    """
    cache = Path(cache)
    done = json.loads(cache.read_text()) if cache.exists() else {}
    rows = []
    for sid, lat, lon in zip(df["station_id"], df["lat"], df["lon"]):
        key = f"{sid}@{lat:.6f},{lon:.6f}"
        if key not in done:
            done[key] = check_station(sid, lat, lon)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(done, indent=1, ensure_ascii=False))
        rows.append(done[key])
    out = df.copy()
    for col in rows[0] if rows else []:
        out[col] = [r[col] for r in rows]
    town_ok = [_plain(b) != "" and (_plain(a) in _plain(b) or _plain(b) in _plain(a))
               for a, b in zip(out["municipality"], out["osm_town"])]
    brands = out["brand"] if "brand" in out else [""] * len(out)
    brand_ok = [_brand_ok(b, n, ob) for b, n, ob in zip(brands, out["osm_name"], out["osm_brand"])]
    labels = [(n or ob or "another station") for n, ob in zip(out["osm_name"], out["osm_brand"])]
    out["verdict"] = [_verdict(*a) for a in zip(out["osm_match"], out["osm_distance_m"], town_ok, brand_ok, labels)]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("station_id")
    parser.add_argument("lat", type=float)
    parser.add_argument("lon", type=float)
    args = parser.parse_args()
    print(json.dumps(check_station(args.station_id, args.lat, args.lon), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
