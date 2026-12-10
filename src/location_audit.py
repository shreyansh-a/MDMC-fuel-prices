"""Audit the registered coordinates of every station in a region and flag the doubtful ones.

MIMIT's registry (anagrafica_impianti_attivi) gives each station's address and
coordinates, typed in by the operator. Some are wrong: typing errors, a point
next to a different station, or the coordinates of another town. This script
checks every active station of the region (FVG by default) and gives each one
a verdict, the reasons, and, where the evidence allows, suggested coordinates.

Checks, for each station of the latest registry in data/:

1. basic (no web): coordinates missing, outside the region, latitude and
   longitude swapped, few decimals (3 decimals = within about 100 m), the same
   point as another station with a different address;
2. history: the registry records of the last finished quarter (by default;
   its daily files in data/, from `python src/ingest.py --quarter YYYYQN --fvg`),
   or of every quarter since 2015 with --history all (data/history/, from
   src/ingest_history.py): the station's coordinates moved between records; or
   a former station ID at the same address (a station re-registered under a new
   ID) had coordinates far from today's. Stations 59251 (Trieste) and 53346
   (Romans d'Isonzo) are re-registrations with typing errors, from before 2026,
   so only --history all finds their former IDs;
3. map (OpenStreetMap, through Nominatim; cached in data/location_audit/):
   the mapped fuel station with the same MIMIT ID (`ref:mise`, current or
   former) and its distance; else the nearest mapped fuel station and whether
   it carries the same brand; the municipality at the point.

Verdicts:
- confirmed: on the map under its ID (or a former ID) within 150 m;
- likely ok: a station of the same brand is mapped within 150 m, in the right town;
- check: not enough evidence either way (e.g. not on the map), or minor issues;
- likely wrong: strong evidence the point is wrong (another town, the same ID
  mapped far away, a former record far away, outside the region, ...).

Nothing is corrected by hand: every station gets the verdict of the checks on
its registered point, with the reasons. A likely wrong point stays likely wrong.

Output: data/location_audit/station_locations-YYYYMMDD.csv (YYYYMMDD = registry
date), one row per station, with Google Maps links to check by eye.

Usage:
    python src/location_audit.py                  # latest FVG registry in data/
    python src/location_audit.py --offline        # only the checks that need no web
    python src/location_audit.py --refresh-map    # download the map's stations again
    python src/location_audit.py --history all    # compare with every quarter since 2015
    python src/location_audit.py --quarter 2026Q2 # compare with another quarter's records
    python src/location_audit.py --for-quarter 2026Q3   # the stations of 2026 Q3, for station_flags.py

In a notebook:
    from location_audit import audit
    result = audit()
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import time
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
import pandas as pd

import location_check as lc
from ingest import DATA_DIR, FVG_PROVINCES, parse_quarter as _parse_quarter

OUT_DIR = DATA_DIR / "location_audit"
HISTORY_DIR = DATA_DIR / "history"
FVG_BOX = (45.55, 46.70, 12.30, 13.95)  # lat min, lat max, lon min, lon max
NEAR_M = 150      # a mapped station within this distance is "at the point"
FAR_M = 500       # the same station this far away: the point is likely wrong
MOVED_M = 300     # coordinates that moved this much between registries are reported
SAME_POINT_M = 10  # two stations closer than this share a point
MAP_MAX_AGE_DAYS = 30


# ----------------------------------------------------------------------------- inputs

def read_registry(path: Path | str) -> pd.DataFrame:
    """One raw registry file (anagrafica_impianti_attivi, any year's format) as a table."""
    lines = Path(path).read_text(encoding="latin-1").splitlines()
    start = next(i for i, l in enumerate(lines) if l.lower().replace(" ", "").startswith("idimpianto"))
    delim = "|" if "|" in lines[start] else ";"
    rows = []
    for line in lines[start + 1:]:
        f = line.split(delim)
        if len(f) < 10 or not f[0].strip().isdigit():
            continue
        name_address = f[4:-4]
        rows.append({
            "station_id": int(f[0]), "operator": f[1].strip(), "brand": f[2].strip(), "station_type": f[3].strip(),
            "station_name": delim.join(name_address[:-1]).strip() if len(name_address) > 1 else name_address[0].strip(),
            "address": name_address[-1].strip() if len(name_address) > 1 else "",
            "municipality": f[-4].strip(), "province": f[-3].strip().upper(),
            "latitude_raw": f[-2].strip(), "longitude_raw": f[-1].strip(),
        })
    df = pd.DataFrame(rows)
    df["latitude"] = pd.to_numeric(df["latitude_raw"].str.replace(",", "."), errors="coerce")
    df["longitude"] = pd.to_numeric(df["longitude_raw"].str.replace(",", "."), errors="coerce")
    return df


def _registry_files(provinces, data_dir: Path) -> list[Path]:
    sfx = "-" + "_".join(sorted({p.upper() for p in provinces}))  # src/ingest.py names files in upper case
    return sorted(Path(data_dir).glob(f"anagrafica_impianti_attivi-????????{sfx}.csv"))


def _file_day(path: Path) -> dt.date:
    return dt.datetime.strptime(path.name.split("-")[1], "%Y%m%d").date()


def latest_registry(provinces=FVG_PROVINCES, data_dir: Path = DATA_DIR) -> tuple[pd.DataFrame, dt.date]:
    """The newest registry file for the provinces in data_dir (as saved by src/ingest.py)."""
    files = _registry_files(provinces, data_dir)
    if not files:
        raise FileNotFoundError(f"No registry in {data_dir}: run python src/ingest.py --fvg")
    return read_registry(files[-1]), _file_day(files[-1])


def last_finished_quarter(day: dt.date) -> tuple[int, int]:
    """The last quarter that ended before `day`, e.g. 2026-12-08 -> (2026, 3)."""
    q = (day.month - 1) // 3 + 1
    return (day.year - 1, 4) if q == 1 else (day.year, q - 1)


def quarter_registries(year: int, quarter: int, provinces=FVG_PROVINCES, data_dir: Path = DATA_DIR,
                       history_dir: Path = HISTORY_DIR) -> pd.DataFrame:
    """Every registry entry of one quarter, one row per distinct (station, address, point).

    Uses the quarter's daily files in data_dir (python src/ingest.py --quarter YYYYQN --fvg) if
    there are any, else the quarter's first-day file in history_dir (src/ingest_history.py).
    """
    first = dt.date(year, 3 * quarter - 2, 1)
    end = dt.date(year + quarter // 4, 3 * quarter % 12 + 1, 1)
    files = [f for f in _registry_files(provinces, data_dir) if first <= _file_day(f) < end]
    if files:
        h = pd.concat((read_registry(f).assign(registry_day=_file_day(f).isoformat()) for f in files),
                      ignore_index=True)
        source = f"{len(files)} daily registries"
    else:
        h = history_registries(history_dir)
        h = h[h["registry_day"].str[:7].between(f"{first:%Y-%m}", f"{end - dt.timedelta(1):%Y-%m}")]
        source = "the quarter's first-day registry in data/history"
    print(f"History: {year} Q{quarter} only ({source})")
    keep = ["registry_day", "station_id", "address", "municipality", "latitude", "longitude"]
    return h[keep].sort_values("registry_day").drop_duplicates(keep[1:], keep="last").reset_index(drop=True)


def history_registries(history_dir: Path = HISTORY_DIR) -> pd.DataFrame:
    """Every quarterly registry entry saved by src/ingest_history.py (empty if none)."""
    files = sorted(Path(history_dir).glob("stations-*.tsv"))
    if not files:
        return pd.DataFrame(columns=["registry_day", "station_id", "address", "municipality", "latitude", "longitude"])
    h = pd.concat((pd.read_csv(f, sep="\t", dtype=str, keep_default_na=False) for f in files), ignore_index=True)
    h["station_id"] = h["station_id"].astype(int)
    for c in ("latitude", "longitude"):
        h[c] = pd.to_numeric(h[c].str.replace(",", "."), errors="coerce")
    return h


def quarter_stations(year: int, quarter: int, provinces=FVG_PROVINCES,
                     data_dir: Path = DATA_DIR) -> tuple[pd.DataFrame, dt.date]:
    """The stations of one quarter: every station in its daily registries, with its latest
    details in the quarter (as src/station_flags.py takes them). Returns (stations, last day)."""
    first = dt.date(year, 3 * quarter - 2, 1)
    end = dt.date(year + quarter // 4, 3 * quarter % 12 + 1, 1)
    files = [f for f in _registry_files(provinces, data_dir) if first <= _file_day(f) < end]
    if not files:
        raise FileNotFoundError(f"No daily registries of {year} Q{quarter} in {data_dir}: "
                                f"run python src/ingest.py --quarter {year}Q{quarter} --fvg")
    st = (pd.concat((read_registry(f) for f in files), ignore_index=True)
          .drop_duplicates("station_id", keep="last").reset_index(drop=True))
    return st, _file_day(files[-1])


def _km_between(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    h = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * np.arcsin(np.sqrt(h))


# ----------------------------------------------------------------------------- the map

def map_fuel_stations(box=FVG_BOX, cache: Path = OUT_DIR / "osm_fuel_stations.json", refresh: bool = False,
                      tile: float = 0.15) -> pd.DataFrame:
    """Every fuel station mapped on OpenStreetMap in the box (Nominatim, tile by tile).

    Nominatim returns at most 40 results a query, so a tile with 40 is split in four
    and asked again. About 100-200 queries at one a second; cached for MAP_MAX_AGE_DAYS.
    """
    cache = Path(cache)
    if cache.exists() and not refresh:
        saved = json.loads(cache.read_text())
        age = (dt.date.today() - dt.date.fromisoformat(saved["fetched"])).days
        if age <= MAP_MAX_AGE_DAYS:
            return pd.DataFrame(saved["stations"])
        print(f"map cache is {age} days old: fetching again")
    found: dict[str, dict] = {}
    todo = [(la, min(la + tile, box[1]), lo, min(lo + tile, box[3]))
            for la in np.arange(box[0], box[1], tile) for lo in np.arange(box[2], box[3], tile)]
    queries = 0
    while todo:
        s, n, w, e = todo.pop()
        res = lc._get("search", {"q": "fuel", "format": "jsonv2", "limit": 40, "bounded": 1, "extratags": 1,
                                 "addressdetails": 1, "viewbox": f"{w},{n},{e},{s}"}) or []
        queries += 1
        time.sleep(1)
        if len(res) >= 40 and (n - s) > 0.005:  # saturated: split the tile
            ml, mo = (s + n) / 2, (w + e) / 2
            todo += [(s, ml, w, mo), (s, ml, mo, e), (ml, n, w, mo), (ml, n, mo, e)]
            continue
        for el in res:
            if el.get("category") != "amenity" or el.get("type") != "fuel":
                continue
            tags, addr = el.get("extratags") or {}, el.get("address") or {}
            found[f"{el['osm_type']}/{el['osm_id']}"] = {
                "osm": f"https://www.openstreetmap.org/{el['osm_type']}/{el['osm_id']}",
                "lat": float(el["lat"]), "lon": float(el["lon"]), "name": el.get("name", ""),
                "brand": tags.get("brand", ""), "operator": tags.get("operator", ""),
                "ref_mise": tags.get("ref:mise", "").strip(),
                "town": addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality") or "",
            }
        if queries % 25 == 0:
            print(f"  map: {queries} queries, {len(found)} fuel stations so far", flush=True)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"fetched": dt.date.today().isoformat(), "box": box,
                                 "stations": list(found.values())}, ensure_ascii=False, indent=0))
    print(f"  map: {len(found)} fuel stations in {queries} queries")
    return pd.DataFrame(found.values())


def towns_at(points: pd.DataFrame, cache: Path = OUT_DIR / "towns_at_points.json") -> list[str]:
    """Municipality at each (latitude, longitude) point, reverse-geocoded once and cached."""
    cache = Path(cache)
    done = json.loads(cache.read_text()) if cache.exists() else {}
    out = []
    for i, (la, lo) in enumerate(zip(points["latitude"], points["longitude"])):
        key = f"{la:.6f},{lo:.6f}"
        if key not in done:
            done[key] = lc.town_at(la, lo)
            time.sleep(1)
            if len(done) % 20 == 0:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(done, ensure_ascii=False, indent=0))
        out.append(done[key])
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(done, ensure_ascii=False, indent=0))
    return out


# ----------------------------------------------------------------------------- checks

def _address_key(address: str) -> tuple[set[str], set[str]]:
    """(words, numbers) of an address without the postcode, for fuzzy matching."""
    a = lc._plain(re.sub(r"\b\d{5}\b", " ", str(address)))
    a = re.sub(r"\b(VIA|VIALE|V LE|PIAZZA|STRADA|STATALE|SS|S S|SP|S P|KM|SN|SNC|LOC|LOCALITA|DIR|DI|DEL|DELLA)\b",
               " ", a)
    words = {w for w in a.split() if not w.isdigit() and len(w) > 2}
    numbers = {w.lstrip("0") or "0" for w in re.findall(r"\d+", a)}
    return words, numbers


def same_address(a: str, b: str) -> bool:
    """Do two registry addresses name the same place? (same house/km numbers and similar words)"""
    (wa, na), (wb, nb) = _address_key(a), _address_key(b)
    # The numbers must agree: all of them, or at least two (road and km). One shared number
    # is not enough: stations on the same road share the road's number.
    if not na or not nb or not (na == nb or len(na & nb) >= 2):
        return False
    if wa and wb and len(wa & wb) / len(wa | wb) >= 0.34:
        return True
    return SequenceMatcher(None, " ".join(sorted(wa)), " ".join(sorted(wb))).ratio() >= 0.75


def basic_checks(st: pd.DataFrame, box=FVG_BOX) -> pd.Series:
    """Reasons from the coordinates alone, one ';'-joined string per station."""
    la, lo = st["latitude"], st["longitude"]
    reasons = [[] for _ in range(len(st))]
    add = lambda mask, text: [reasons[i].append(text) for i in np.flatnonzero(mask.to_numpy())]
    missing = la.isna() | lo.isna() | (la == 0) | (lo == 0)
    add(missing, "no coordinates")
    swapped = ~missing & la.between(box[2], box[3]) & lo.between(box[0], box[1])
    add(swapped, "latitude and longitude swapped")
    outside = ~missing & ~swapped & ~(la.between(box[0], box[1]) & lo.between(box[2], box[3]))
    add(outside, "outside the region")
    decimals = lambda s: s.str.replace(",", ".").str.split(".").str[1].fillna("").str.len()
    coarse = ~missing & ((decimals(st["latitude_raw"]) <= 3) | (decimals(st["longitude_raw"]) <= 3))
    add(coarse, "few decimals (point only within ~100 m)")
    ok = ~missing & ~outside & ~swapped
    pts = st[ok]
    if len(pts) > 1:
        d = 1000 * _km_between(pts["latitude"].to_numpy()[:, None], pts["longitude"].to_numpy()[:, None],
                               pts["latitude"].to_numpy()[None, :], pts["longitude"].to_numpy()[None, :])
        np.fill_diagonal(d, np.inf)
        idx = np.flatnonzero(ok.to_numpy())
        addresses = pts["address"].to_numpy()
        for k, row in enumerate(d):
            near = [j for j in np.flatnonzero(row < SAME_POINT_M) if not same_address(addresses[k], addresses[j])]
            if near:
                ids = ", ".join(str(pts["station_id"].iloc[j]) for j in near[:3])
                reasons[idx[k]].append(f"same point as station {ids} (another address)")
    return pd.Series(["; ".join(r) for r in reasons], index=st.index)


def history_checks(st: pd.DataFrame, hist: pd.DataFrame) -> pd.DataFrame:
    """Per station: how far its coordinates moved across registries, and former IDs at the same address.

    Columns: moved_m, former_ids, former_m (distance from today's point to the former record's),
    former_lat, former_lon.
    """
    out = pd.DataFrame(index=st.index, columns=["moved_m", "former_ids", "former_m", "former_lat", "former_lon"])
    if hist.empty:
        return out
    hist = hist[hist["latitude"].between(*FVG_BOX[:2]) & hist["longitude"].between(*FVG_BOX[2:])]  # drop broken points
    last_rec = hist.sort_values("registry_day").drop_duplicates("station_id", keep="last").set_index("station_id")
    active = set(st["station_id"])
    gone = last_rec[~last_rec.index.isin(active)]
    by_town = {t: g for t, g in gone.groupby(gone["municipality"].map(lc._plain))}
    for i, s in st.iterrows():
        mine = hist[hist["station_id"] == s["station_id"]]
        if len(mine) and pd.notna(s["latitude"]):
            d = 1000 * _km_between(s["latitude"], s["longitude"], mine["latitude"].to_numpy(),
                                   mine["longitude"].to_numpy())
            out.at[i, "moved_m"] = round(float(np.nanmax(d)))
        cands = by_town.get(lc._plain(s["municipality"]))
        if cands is None or pd.isna(s["latitude"]):
            continue
        same = cands[[same_address(s["address"], a) for a in cands["address"]]]
        if len(same):
            d = 1000 * _km_between(s["latitude"], s["longitude"], same["latitude"].to_numpy(),
                                   same["longitude"].to_numpy())
            j = int(np.argmin(d)) if (d < FAR_M).any() else int(np.argmax(d))
            out.at[i, "former_ids"] = ",".join(str(x) for x in same.index)
            out.at[i, "former_m"] = round(float(d[j]))
            out.at[i, "former_lat"], out.at[i, "former_lon"] = same["latitude"].iloc[j], same["longitude"].iloc[j]
    return out


def map_checks(st: pd.DataFrame, osm: pd.DataFrame) -> pd.DataFrame:
    """Per station: the mapped station with its ID (or a former ID), else the nearest one.

    Columns: map_match ('same ID', 'former ID', 'nearest', 'none'), map_m, map_name, map_url,
    map_lat, map_lon, map_brand_ok.
    """
    cols = ["map_match", "map_m", "map_name", "map_url", "map_lat", "map_lon", "map_brand_ok"]
    out = pd.DataFrame(index=st.index, columns=cols)
    if osm.empty:
        out["map_match"] = "none"
        return out
    by_ref = {r: g for r, g in osm[osm["ref_mise"] != ""].groupby("ref_mise")}
    for i, s in st.iterrows():
        if pd.isna(s["latitude"]):
            out.at[i, "map_match"] = "none"
            continue
        d = 1000 * _km_between(s["latitude"], s["longitude"], osm["lat"].to_numpy(), osm["lon"].to_numpy())
        hit, how = None, None
        for ref, label in [(str(s["station_id"]), "same ID")] + [
                (x, "former ID") for x in str(s.get("former_ids") or "").split(",") if x]:
            if ref in by_ref:
                g = by_ref[ref]
                k = g.index[np.argmin(d[osm.index.get_indexer(g.index)])]
                hit, how = k, label
                break
        if hit is None:
            k = int(np.argmin(d))
            hit, how = (osm.index[k], "nearest") if d[k] <= FAR_M else (None, "none")
        out.at[i, "map_match"] = how
        if hit is not None:
            m = osm.loc[hit]
            pos = osm.index.get_loc(hit)
            out.loc[i, ["map_m", "map_name", "map_url", "map_lat", "map_lon"]] = [
                round(float(d[pos])), m["name"] or m["brand"] or m["operator"], m["osm"], m["lat"], m["lon"]]
            out.at[i, "map_brand_ok"] = lc._brand_ok(s["brand"], m["name"], f"{m['brand']} {m['operator']}")
    return out


def _town_ok(registered: str, found: str) -> bool | None:
    if not found:
        return None
    a, b = lc._plain(registered), lc._plain(found)
    return a in b or b in a


def verdicts(st: pd.DataFrame) -> pd.DataFrame:
    """Verdict, reasons and suggested coordinates from the checks' columns."""
    rows = []
    for _, s in st.iterrows():
        reasons = [r for r in str(s["basic"]).split("; ") if r]
        strong = any(r.startswith(("no coordinates", "latitude and longitude", "outside")) for r in reasons)
        suggest = (None, None, "")
        how, m = s["map_match"], s["map_m"]
        town_ok = s.get("town_ok")
        if how in ("same ID", "former ID"):
            label = "its ID" if how == "same ID" else f"its former ID {s['former_ids']}"
            if m <= NEAR_M:
                reasons.append(f"on the map under {label} ({m} m)")
            else:
                reasons.append(f"on the map under {label}, {m} m away")
                if m >= FAR_M:
                    strong = True
                    suggest = (s["map_lat"], s["map_lon"], f"OpenStreetMap ({label})")
        elif how == "nearest" and m <= NEAR_M:
            reasons.append(f"{'same' if s['map_brand_ok'] else 'another'} brand mapped {m} m away ({s['map_name']})")
        else:
            reasons.append("no station mapped nearby")
        if town_ok is False:
            reasons.append(f"point is in {s['town_at_point']}, not {s['municipality'].title()}")
            strong = True
        if pd.notna(s["former_m"]) and s["former_m"] > NEAR_M:
            reasons.append(f"former record {s['former_ids']} at the same address is {s['former_m']} m away")
            if not suggest[0] and not (how == "same ID" and m <= NEAR_M):
                agrees = how == "former ID" and pd.notna(s["map_lat"]) and 1000 * _km_between(
                    s["map_lat"], s["map_lon"], s["former_lat"], s["former_lon"]) <= NEAR_M
                suggest = (s["former_lat"], s["former_lon"],
                           f"former MIMIT record {s['former_ids']}" + (" (the map agrees)" if agrees else ""))
                # Two independent sources (the map and the old record) agree on another point
                strong = strong or (agrees and m > NEAR_M)
            # A far former record alone may be the old record's error: "likely wrong" needs a second
            # source (the map agrees with it, above, or the point is in another town)
            strong = strong or (s["former_m"] >= FAR_M and how != "same ID" and town_ok is False)
        if pd.notna(s["moved_m"]) and s["moved_m"] >= MOVED_M:
            reasons.append(f"coordinates moved {s['moved_m']} m across registries")

        confirmed = how in ("same ID", "former ID") and m <= NEAR_M and town_ok is not False
        if strong and not confirmed:
            verdict = "likely wrong"
        elif confirmed and not strong:
            verdict = "confirmed"
        elif how == "nearest" and m <= NEAR_M and s["map_brand_ok"] and town_ok is not False and not strong:
            verdict = "likely ok"
        else:
            verdict = "check"
        rows.append({"verdict": verdict, "reasons": "; ".join(reasons),
                     "suggested_lat": suggest[0], "suggested_lon": suggest[1], "suggested_from": suggest[2]})
    return pd.DataFrame(rows, index=st.index)


# ----------------------------------------------------------------------------- the audit

OUTPUT_COLUMNS = ["station_id", "verdict", "reasons", "brand", "station_name", "operator", "station_type",
                  "address", "municipality", "province", "latitude", "longitude", "suggested_lat", "suggested_lon",
                  "suggested_from", "map_match", "map_m", "map_name", "map_url", "town_at_point", "former_ids",
                  "former_m", "moved_m", "maps_address", "maps_point"]


def check_stations(st: pd.DataFrame, hist: pd.DataFrame, offline: bool = False, refresh_map: bool = False,
                   cache_dir: Path = OUT_DIR) -> pd.DataFrame:
    """Every check on the stations `st` (one row each, the columns of read_registry), compared
    with the registry records `hist` (those of quarter_registries); OUTPUT_COLUMNS, one row
    per station. OpenStreetMap answers are cached in `cache_dir`."""
    st = st.reset_index(drop=True)
    st["basic"] = basic_checks(st)
    st = st.join(history_checks(st, hist))
    if offline:
        osm = pd.DataFrame()
        st["town_at_point"], st["town_ok"] = "", None
    else:
        osm = map_fuel_stations(cache=Path(cache_dir) / "osm_fuel_stations.json", refresh=refresh_map)
        print(f"Map: {len(osm)} fuel stations on OpenStreetMap, {int((osm['ref_mise'] != '').sum())} with a MIMIT ID")
    st = st.join(map_checks(st, osm))
    if not offline:
        # Town at the point: only where the map has not already placed the station by its ID
        ask = ~(st["map_match"].isin(["same ID", "former ID"]) & (st["map_m"].fillna(1e9) <= NEAR_M)) & st["latitude"].notna()
        print(f"Town at the point: {int(ask.sum())} stations to look up (about one a second, cached)")
        st["town_at_point"] = ""
        st.loc[ask, "town_at_point"] = towns_at(st[ask], cache=Path(cache_dir) / "towns_at_points.json")
        st["town_ok"] = [_town_ok(a, b) for a, b in zip(st["municipality"], st["town_at_point"])]
    st = st.join(verdicts(st))

    st["maps_point"] = [lc.maps_point_url(a, b) if pd.notna(a) else "" for a, b in zip(st["latitude"], st["longitude"])]
    st["maps_address"] = [lc.maps_search_url(b, a, m.title()) for b, a, m in zip(st["brand"], st["address"], st["municipality"])]
    return st[OUTPUT_COLUMNS]


def location_flags_path(label: str, provinces=FVG_PROVINCES, flags_dir: Path = DATA_DIR / "flags") -> Path:
    """data/flags/station_locations-YYYYQN-<PROV_...>.csv: the location flags of a quarter, read by
    src/station_flags.py and by the relational database (station_performance.location_flag)."""
    return Path(flags_dir) / f"station_locations-{label}-{'_'.join(sorted({p.upper() for p in provinces}))}.csv"


def write_location_flags(result: pd.DataFrame, label: str, provinces=FVG_PROVINCES,
                         flags_dir: Path = DATA_DIR / "flags") -> Path:
    """Save a quarter's verdicts as location flags (idimpianto, location_flag, location_reasons, quarter)."""
    path = location_flags_path(label, provinces, flags_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    (result[["station_id", "verdict", "reasons"]]
     .rename(columns={"station_id": "idimpianto", "verdict": "location_flag", "reasons": "location_reasons"})
     .assign(quarter=label).to_csv(path, index=False))
    return path


def registry_tables(registry: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(stations, registry records) of a quarter from the station details the relational
    database kept for it (RelationalDB.quarter_registry: one row per station and version, with
    first_day and last_day): each station with its latest details, as quarter_stations, and every
    distinct record, as quarter_registries.

    The database keeps coordinates as numbers, not as typed: a point typed with trailing
    zeros (45.610000) counts as having few decimals.
    """
    reg = registry.copy()
    reg["station_id"] = reg["station_id"].astype(int)
    for c in ("latitude", "longitude"):
        reg[c] = pd.to_numeric(reg[c], errors="coerce")
        reg[f"{c}_raw"] = [repr(float(v)) if pd.notna(v) else "" for v in reg[c]]
    for c in ("operator", "brand", "station_type", "station_name", "address", "municipality", "province"):
        reg[c] = reg[c].fillna("").astype(str)
    st = (reg.sort_values(["last_day", "station_id"]).drop_duplicates("station_id", keep="last")
          .sort_values("station_id").reset_index(drop=True))
    keep = ["registry_day", "station_id", "address", "municipality", "latitude", "longitude"]
    hist = (reg.assign(registry_day=pd.to_datetime(reg["first_day"]).dt.strftime("%Y-%m-%d"))[keep]
            .sort_values("registry_day").drop_duplicates(keep[1:], keep="last").reset_index(drop=True))
    return st[["station_id", "operator", "brand", "station_type", "station_name", "address", "municipality",
               "province", "latitude_raw", "longitude_raw", "latitude", "longitude"]], hist


def audit_registry(registry: pd.DataFrame, label: str, provinces=FVG_PROVINCES,
                   flags_dir: Path = DATA_DIR / "flags", cache_dir: Path = OUT_DIR,
                   offline: bool = False) -> Path:
    """The location check of quarter `label` (e.g. "2026Q3") from the database's station details
    (registry_tables), saved as its location flags file; return its path. Used by the
    quarterly update of the relational database (src/daily_relational_db.py)."""
    st, hist = registry_tables(registry)
    print(f"Location check of {label}: {len(st)} stations, {len(hist)} registry records (database)")
    result = check_stations(st, hist, offline=offline, cache_dir=cache_dir)
    path = write_location_flags(result, label, provinces, flags_dir)
    print(f"Saved {path}: " + ", ".join(f"{v} {n}" for v, n in result["verdict"].value_counts().items()))
    return path


def audit(provinces=FVG_PROVINCES, offline: bool = False, refresh_map: bool = False,
          history: str = "quarter", quarter: tuple[int, int] | None = None,
          for_quarter: tuple[int, int] | None = None,
          data_dir: Path = DATA_DIR, out_dir: Path = OUT_DIR) -> pd.DataFrame:
    """Run every check on the latest registry; save and return one row per station.

    history: "quarter" (default) compares with the registry records of one quarter only,
    `quarter` (default: the last finished one, e.g. 2026 Q3 in December 2026); "all"
    compares with every quarter since 2015 (data/history), which also finds stations
    re-registered years ago.

    for_quarter: check the stations of that quarter instead of the latest registry
    (their latest details in the quarter, compared with that quarter's records), and also
    save data/flags/station_locations-YYYYQN-<PROV_...>.csv, the file src/station_flags.py
    reads for its `location_flag` column.

    Province codes may be given in any case ("ts" = "TS").
    """
    provinces = sorted({p.upper() for p in provinces})
    if for_quarter:
        st, day = quarter_stations(*for_quarter, provinces, data_dir)
        quarter = quarter or for_quarter
        print(f"Stations of {for_quarter[0]} Q{for_quarter[1]}: {len(st)}")
    else:
        st, day = latest_registry(provinces, data_dir)
        print(f"Registry of {day}: {len(st)} stations")
    if history == "all":
        hist = history_registries()
        print("History: every quarter since 2015 (data/history)")
    else:
        hist = quarter_registries(*(quarter or last_finished_quarter(day)), provinces, data_dir)

    result = check_stations(st, hist, offline=offline, refresh_map=refresh_map, cache_dir=out_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{for_quarter[0]}Q{for_quarter[1]}" if for_quarter else f"{day:%Y%m%d}"
    path = out_dir / f"station_locations-{name}{'-history_all' if history == 'all' else ''}.csv"
    result.to_csv(path, index=False)
    print(f"Saved {path}")
    if for_quarter:  # the file src/station_flags.py reads (same name pattern as its flags)
        flags_path = write_location_flags(result, f"{for_quarter[0]}Q{for_quarter[1]}", provinces,
                                          Path(data_dir) / "flags")
        print(f"Saved {flags_path} (read by src/station_flags.py)")
    print(result["verdict"].value_counts().to_string())
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--provinces", nargs="+", default=list(FVG_PROVINCES), metavar="CODE")
    parser.add_argument("--offline", action="store_true", help="only the checks that need no web requests")
    parser.add_argument("--refresh-map", action="store_true", help="download the map's fuel stations again")
    parser.add_argument("--history", choices=["quarter", "all"], default="quarter",
                        help="registry records to compare with: one quarter (default) or every quarter since 2015")
    parser.add_argument("--quarter", type=_parse_quarter, default=None, metavar="YYYYQN",
                        help="the quarter for --history quarter (default: the last finished one)")
    parser.add_argument("--for-quarter", type=_parse_quarter, default=None, metavar="YYYYQN",
                        help="check that quarter's stations and save the location flags "
                             "src/station_flags.py reads (data/flags/station_locations-YYYYQN-...csv)")
    args = parser.parse_args()
    audit(args.provinces, offline=args.offline, refresh_map=args.refresh_map, history=args.history,
          quarter=args.quarter, for_quarter=args.for_quarter)


if __name__ == "__main__":
    main()
