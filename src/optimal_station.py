"""Optimal station (draft): the stations worth driving to from a starting position.

The user gives a starting position (an address or "lon,lat"), a maximum distance
(--max-dist, 8 km by default) and the fuel classes (diesel and petrol by default).
Only the live data are used: the latest published day.

1. restrict to the stations within the radius in a straight line (a bounding box
   with math, then the geodesic distance with geopy);
2. for those, the distance and the time by driving on the OpenStreetMap road
   network of Friuli Venezia Giulia (osmnx graph, shortest path by travel time);
3. a trade-off between price and driving distance ranks the stations.

Everything is a function that takes and returns plain pandas objects, and the
figures are Plotly figures, so a Django view can reuse them. The API endpoint
/api/optimal (api/prices/routing.py, docs/api.md) does, with the prices of the
database instead of the live files and the route of each station:

    stations = load_live_stations()                      # once a day, cache it
    found = find_stations(graph, stations, lon, lat, routes=True)   # DataFrame, JSON-ready
    html = position_figure(found, "Trieste", 8).to_html(full_html=False, include_plotlyjs="cdn")

Usage:
    python src/optimal_station.py download-map                       # FVG roads, once
    python src/optimal_station.py find --address "Piazza Libertà, Udine"
    python src/optimal_station.py find --lonlat 13.23,46.06 --max-dist 5 --fuel diesel
    python src/optimal_station.py demo --open                        # 5 positions -> HTML
"""

from __future__ import annotations

import argparse
import html
import logging
import math
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import networkx as nx
import numpy as np
import pandas as pd
from geopy.distance import geodesic

from ingest import DATA_DIR, FVG_PROVINCES

if TYPE_CHECKING:  # plotly is imported by the figure functions only: the API does not need it
    import plotly.graph_objects as go

log = logging.getLogger("optimal_station")

OSM_PLACE = "Friuli-Venezia Giulia, Italy"
OSM_DIR = DATA_DIR / "osm"
GRAPH_PATH = OSM_DIR / "fvg_drive.graphml"
BOUNDARY_PATH = OSM_DIR / "fvg_boundary.geojson"
DEFAULT_MAX_DIST_KM = 8.0
DEFAULT_FUEL_CLASSES = ("diesel", "petrol")
DETOUR_LIMIT = 3.0  # the road may be at most this many times the radius: bounds the search
SEARCH_SPEED_KMH = 30.0  # slowest speed assumed to turn that limit into a time cutoff
KM_PER_DEGREE = 111.32
MAX_SNAP_KM = 1.0  # warn if the start is farther than this from the nearest road
# rows with these flags are not usable for a price comparison or a map (see docs/data_sanification_report.md)
EXCLUDE_FLAGS = frozenset({"price_placeholder", "price_out_of_range", "coords_missing",
                           "coords_outside_italy", "fuel_unmapped"})
# fixed hue per fuel class (reference categorical slots 1-4: the colour follows the entity)
FUEL_COLORS = {"diesel": "#257de0", "petrol": "#f47230", "lpg": "#00b894", "natural_gas": "#f2a600"}
INK, INK_2, GRID, SURFACE = "#191919", "#666666", "#efefef", "#ffffff"
LONLAT = re.compile(r"\s*(-?\d+(?:\.\d+)?)\s*[,;]\s*(-?\d+(?:\.\d+)?)\s*")


@dataclass(frozen=True)
class Position:
    """A starting position."""

    label: str
    lon: float
    lat: float
    query: str = ""


# ---------------------------------------------------------------- map

def download_graph(path: Path = GRAPH_PATH, place: str = OSM_PLACE, force: bool = False):
    """Download the drivable road network of `place` from OpenStreetMap and save it.

    The place polygon (Friuli Venezia Giulia) is also saved as GeoJSON for the plots.
    An existing file is kept unless `force`. Returns the graph, with edge speeds
    (km/h) and travel times (s).
    """
    import osmnx as ox

    path = Path(path)
    if path.exists() and not force:
        return ox.load_graphml(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ox.settings.use_cache = True
    ox.settings.cache_folder = str(path.parent / "cache")
    ox.settings.requests_timeout = 300
    area = ox.geocode_to_gdf(place)
    area.to_file(path.parent / BOUNDARY_PATH.name, driver="GeoJSON")
    graph = ox.graph_from_polygon(area.geometry.iloc[0], network_type="drive")
    graph = ox.routing.add_edge_travel_times(ox.routing.add_edge_speeds(graph))
    partial = path.with_name(path.name + ".part")  # readers (the API) never see half a file
    ox.save_graphml(graph, partial)
    partial.replace(path)
    log.info("%s: %d nodes, %d edges", path, len(graph.nodes), len(graph.edges))
    return graph


def load_graph(path: Path = GRAPH_PATH):
    """Load the saved road network (run `download-map` first)."""
    import osmnx as ox

    if not Path(path).exists():
        raise FileNotFoundError(f"{path} not found: run `python src/optimal_station.py download-map`")
    return ox.load_graphml(path)


def load_boundary(path: Path = BOUNDARY_PATH) -> list[tuple[list[float], list[float]]]:
    """The outline of the region as a list of (lons, lats) rings, empty if not downloaded."""
    if not Path(path).exists():
        return []
    import json

    geometry = json.loads(Path(path).read_text())["features"][0]["geometry"]
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    return [([p[0] for p in ring], [p[1] for p in ring]) for poly in polygons for ring in poly[:1]]


# ---------------------------------------------------------------- live data

def prepare_live(table: pd.DataFrame) -> pd.DataFrame:
    """One row per (station, fuel class) of a day's table: the cheapest usable price.

    Rows flagged as placeholders, out-of-range prices, missing coordinates or
    unmapped fuels are dropped. Self-service and served prices are both candidates.
    """
    flags = table["qc_flags"].fillna("").str.split(",")
    keep = ~flags.map(lambda f: bool(EXCLUDE_FLAGS.intersection(f)))
    df = table[keep & (table["fuel_class"] != "")].copy()
    for col in ("price", "latitude", "longitude"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["station_id"] = df["station_id"].astype(int)
    df = df.dropna(subset=["price", "latitude", "longitude"])
    df = df.sort_values("price").drop_duplicates(["station_id", "fuel_class"])
    cols = ["extraction_date", "station_id", "brand", "station_name", "address", "municipality",
            "province", "latitude", "longitude", "fuel_class", "price", "self_service"]
    return df[cols].reset_index(drop=True)


def load_live_stations(data_dir: Path = DATA_DIR) -> pd.DataFrame:
    """The latest published day (live files, fetched if needed) for the FVG stations."""
    from build_fuel_day import build_day, latest_day
    from build_fuel_db import Config

    day = latest_day(data_dir)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "live.tsv"
        build_day(Config(frozenset(FVG_PROVINCES), data_dir), day, out)
        table = pd.read_csv(out, sep="\t", dtype=str, keep_default_na=False, quoting=3)
    return prepare_live(table)


# ---------------------------------------------------------------- positions

def parse_position(text: str, label: str = "", geocoder: Callable[[str], tuple[float, float]] | None = None
                   ) -> Position:
    """A position from "lon,lat" or from an address (geocoded with OpenStreetMap Nominatim)."""
    m = LONLAT.fullmatch(text)
    if m:
        lon, lat = float(m[1]), float(m[2])
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError(f"{text!r}: expected lon,lat in degrees (longitude first)")
        return Position(label or text.strip(), lon, lat, text.strip())
    lon, lat = (geocoder or geocode)(text)
    return Position(label or text.strip(), lon, lat, text.strip())


def geocode(address: str) -> tuple[float, float]:
    """(lon, lat) of an address in Italy, from Nominatim (one request, rate limited by the service)."""
    from geopy.geocoders import Nominatim

    where = Nominatim(user_agent="mdmc-fuel-prices-optimal-station", timeout=20).geocode(
        address, country_codes="it")
    if where is None:
        raise ValueError(f"address not found: {address!r}")
    return where.longitude, where.latitude


# ---------------------------------------------------------------- distances

def within_radius(stations: pd.DataFrame, lon: float, lat: float, max_dist_km: float) -> pd.DataFrame:
    """Stations within `max_dist_km` in a straight line, with `straight_km`.

    A bounding box (math) discards the far ones cheaply; the survivors get the
    geodesic distance (geopy) and the final cut.
    """
    dlat = max_dist_km / KM_PER_DEGREE
    dlon = max_dist_km / (KM_PER_DEGREE * max(math.cos(math.radians(lat)), 1e-6))
    box = stations[stations["latitude"].between(lat - dlat, lat + dlat)
                   & stations["longitude"].between(lon - dlon, lon + dlon)]
    km = [geodesic((lat, lon), (r.latitude, r.longitude)).km for r in box.itertuples()]
    out = box.assign(straight_km=km)
    return out[out["straight_km"] <= max_dist_km].reset_index(drop=True)


def _node_index(graph):
    """(node ids, BallTree on their lat/lon in radians), built once per graph and kept in it.

    The same haversine BallTree as osmnx's nearest_nodes on an unprojected graph,
    without rebuilding it on every call (about 0.6 s for the FVG network).
    """
    from sklearn.neighbors import BallTree

    cached = graph.graph.get("_node_index")
    if cached is None or cached[0].size != graph.number_of_nodes():
        nodes = np.asarray(list(graph.nodes))
        coords = np.radians([[graph.nodes[n]["y"], graph.nodes[n]["x"]] for n in nodes])
        cached = graph.graph["_node_index"] = (nodes, BallTree(coords, metric="haversine"))
    return cached


def nearest_nodes(graph, lons, lats) -> np.ndarray:
    """Nearest graph node of each (lon, lat) (great-circle distance)."""
    nodes, tree = _node_index(graph)
    points = np.radians(np.column_stack([np.asarray(lats, dtype=float), np.asarray(lons, dtype=float)]))
    return nodes[tree.query(points, k=1, return_distance=False)[:, 0]]


def _fastest_edge(graph, u, v) -> dict:
    """The data of the edge u->v that the fastest route takes (the quickest of the parallel edges)."""
    return min(graph[u][v].values(), key=lambda d: d.get("travel_time", math.inf))


def _edge_length_m(graph, u, v) -> float:
    """Length of the edge u->v that the fastest route takes."""
    return float(_fastest_edge(graph, u, v).get("length", 0.0))


def drive_routes(graph, origin, targets: list, cutoff_s: float) -> dict:
    """{node: (km, minutes, path)} of the fastest route from `origin` to each reachable target
    node; `path` is the list of nodes of the route."""
    times, paths = nx.single_source_dijkstra(graph, origin, weight="travel_time", cutoff=cutoff_s)
    out = {}
    for node in set(targets):
        if node in times:
            path = paths[node]
            metres = sum(_edge_length_m(graph, u, v) for u, v in zip(path, path[1:], strict=False))
            out[node] = (metres / 1000.0, times[node] / 60.0, path)
    return out


def drive_metrics(graph, origin, targets: list, cutoff_s: float) -> dict:
    """{node: (km, minutes)} of the fastest route from `origin` to each reachable target node."""
    return {node: (km, minutes) for node, (km, minutes, _) in drive_routes(graph, origin, targets, cutoff_s).items()}


def route_coords(graph, path: list) -> list[tuple[float, float]]:
    """The (lon, lat) points of a route along the roads: the shape of each edge where the
    map has it (osmnx `geometry`), else the straight line between its two nodes."""
    if not path:
        return []
    points = [(graph.nodes[path[0]]["x"], graph.nodes[path[0]]["y"])]
    for u, v in zip(path, path[1:], strict=False):
        end = (graph.nodes[v]["x"], graph.nodes[v]["y"])
        geometry = _fastest_edge(graph, u, v).get("geometry")
        if geometry is None:
            points.append(end)
            continue
        coords = [tuple(c[:2]) for c in geometry.coords]
        if math.dist(coords[0], points[-1]) > math.dist(coords[-1], points[-1]):
            coords.reverse()  # make the shape run from u to v
        points.extend(coords[1:-1])
        points.append(end)
    return points


def tradeoff(df: pd.DataFrame, price_weight: float = 0.5) -> pd.DataFrame:
    """`score` 0-1 (1 = best) mixing a cheap price (within its fuel class) and a short drive.

    The price is scaled within each fuel class (diesel and petrol are not comparable),
    the distance across all rows. `price_weight` is the weight of the price.
    """
    out = df.copy()

    def scaled(s: pd.Series) -> pd.Series:
        span = s.max() - s.min()
        return (s - s.min()) / span if span > 0 else s * 0.0

    out["price_rank"] = out.groupby("fuel_class")["price"].transform(scaled)
    out["drive_rank"] = scaled(out["drive_km"]) if len(out) else out["drive_km"]
    out["score"] = 1.0 - (price_weight * out["price_rank"] + (1 - price_weight) * out["drive_rank"])
    return out.drop(columns=["price_rank", "drive_rank"])


def find_stations(graph, stations: pd.DataFrame, lon: float, lat: float,
                  max_dist_km: float = DEFAULT_MAX_DIST_KM,
                  fuel_classes: tuple[str, ...] | list[str] = DEFAULT_FUEL_CLASSES,
                  price_weight: float = 0.5, routes: bool = False) -> pd.DataFrame:
    """The stations within `max_dist_km` of (lon, lat) for the fuel classes, with the driving
    distance (`drive_km`), time (`drive_min`) and `score`; best first. Empty if none.

    With `routes`, a `route` column: the (lon, lat) points of the fastest route, from the
    start to the station (the first and last legs join them to the nearest roads).
    """
    near = within_radius(stations[stations["fuel_class"].isin(fuel_classes)], lon, lat, max_dist_km)
    columns = [*near.columns, "drive_km", "drive_min", "score", *(["route"] if routes else [])]
    if near.empty:
        return pd.DataFrame(columns=columns)
    origin = nearest_nodes(graph, [lon], [lat])[0]
    snap = geodesic((lat, lon), (graph.nodes[origin]["y"], graph.nodes[origin]["x"])).km
    if snap > MAX_SNAP_KM:
        log.warning("the start is %.1f km from the nearest road of the map", snap)
    nodes = nearest_nodes(graph, near["longitude"], near["latitude"])
    metrics = drive_routes(graph, origin, list(nodes), max_dist_km * DETOUR_LIMIT / SEARCH_SPEED_KMH * 3600)
    near = near.assign(node=nodes)
    near["drive_km"] = near["node"].map(lambda n: metrics.get(n, (np.nan, np.nan))[0])
    near["drive_min"] = near["node"].map(lambda n: metrics.get(n, (np.nan, np.nan))[1])
    near = near.dropna(subset=["drive_km"])
    if routes:
        near["route"] = [[(lon, lat), *route_coords(graph, metrics[r.node][2]), (r.longitude, r.latitude)]
                         for r in near.itertuples()]
    near = near.drop(columns="node")
    if near.empty:
        return pd.DataFrame(columns=columns)
    return tradeoff(near, price_weight).sort_values("score", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------- figures

def _layout(fig: go.Figure, title: str, xtitle: str, ytitle: str) -> go.Figure:
    fig.update_layout(
        title={"text": title, "font": {"size": 16, "color": INK}}, paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE, font={"color": INK_2, "family": "Helvetica, Arial, sans-serif"},
        xaxis={"title": xtitle, "gridcolor": GRID, "zeroline": False, "linecolor": GRID},
        yaxis={"title": ytitle, "gridcolor": GRID, "zeroline": False, "linecolor": GRID},
        legend={"title": {"text": "Fuel class"}, "orientation": "h", "y": -0.18}, height=520,
        margin={"l": 60, "r": 20, "t": 60, "b": 40}, hoverlabel={"bgcolor": SURFACE, "font": {"color": INK}})
    return fig


def stations_figure(stations: pd.DataFrame, positions: list[Position],
                    boundary: list[tuple[list[float], list[float]]] | None = None) -> go.Figure:
    """Scatter of the live stations (lon, lat) with a star for each tested position."""
    import plotly.graph_objects as go

    fig = go.Figure()
    for lons, lats in boundary or []:
        fig.add_trace(go.Scatter(x=lons, y=lats, mode="lines", line={"color": "#b5b5b5", "width": 1},
                                 hoverinfo="skip", showlegend=False))
    one = stations.drop_duplicates("station_id")
    fig.add_trace(go.Scatter(
        x=one["longitude"], y=one["latitude"], mode="markers", name=f"Live stations ({len(one)})",
        marker={"size": 5, "color": FUEL_COLORS["diesel"], "opacity": 0.55,
                "line": {"width": 0.5, "color": SURFACE}},
        customdata=one[["brand", "station_name", "municipality"]].to_numpy(),
        hovertemplate="%{customdata[0]}<br>%{customdata[1]}<br>%{customdata[2]}<extra></extra>"))
    fig.add_trace(go.Scatter(
        x=[p.lon for p in positions], y=[p.lat for p in positions], mode="markers+text", name="Tested positions",
        text=[str(i) for i, _ in enumerate(positions, 1)], textposition="top right",
        textfont={"color": INK, "size": 13},
        marker={"symbol": "star", "size": 20, "color": FUEL_COLORS["petrol"], "line": {"width": 1.5, "color": INK}},
        customdata=[[i, p.label] for i, p in enumerate(positions, 1)],
        hovertemplate="%{customdata[0]}. %{customdata[1]}<extra></extra>"))
    fig = _layout(fig, "Live stations and tested positions", "Longitude", "Latitude")
    fig.update_yaxes(scaleanchor="x", scaleratio=1 / math.cos(math.radians(46.0)))
    fig.update_layout(height=620)
    return fig


def position_figure(found: pd.DataFrame, label: str, max_dist_km: float = DEFAULT_MAX_DIST_KM) -> go.Figure:
    """Scatter for one position: x price, y driving distance, colour = fuel class,
    size = trade-off between the two (a bigger dot is a better compromise)."""
    import plotly.graph_objects as go

    fig = go.Figure()
    for fuel, group in found.groupby("fuel_class"):
        size = 8 + 24 * group["score"].clip(0, 1)
        fig.add_trace(go.Scatter(
            x=group["price"], y=group["drive_km"], mode="markers", name=fuel,
            marker={"size": size, "sizemode": "diameter", "color": FUEL_COLORS.get(fuel, "#888888"),
                    "opacity": 0.85, "line": {"width": 2, "color": SURFACE}},
            customdata=group[["brand", "station_name", "address", "drive_min", "straight_km", "score"]].to_numpy(),
            hovertemplate=("%{customdata[0]} %{customdata[1]}<br>%{customdata[2]}<br>"
                           "price %{x:.3f} EUR<br>%{y:.1f} km, %{customdata[3]:.0f} min by road "
                           "(%{customdata[4]:.1f} km straight)<br>trade-off %{customdata[5]:.2f}<extra></extra>")))
        best = group.iloc[0]
        fig.add_annotation(x=best["price"], y=best["drive_km"], text=f"best {fuel}: {best['brand']}",
                           showarrow=True, arrowhead=0, ax=30, ay=-28, font={"color": INK, "size": 11},
                           arrowcolor=INK_2)
    title = f"{label}: {len(found)} stations within {max_dist_km:g} km (dot size = price/distance trade-off)"
    fig = _layout(fig, title, "Price (EUR per litre)", "Distance by driving (km)")
    if found.empty:
        fig.add_annotation(text="no station within the radius", showarrow=False, font={"size": 16})
    return fig


def results_table(found: pd.DataFrame, top: int = 5) -> str:
    """The best stations as an HTML table (the table view of the figure)."""
    head = ("fuel", "brand", "station", "address", "price", "km", "min", "straight km")
    rows = []
    for fuel, group in found.groupby("fuel_class"):
        for r in group.head(top).itertuples():
            cells = (fuel, r.brand, r.station_name, r.address, f"{r.price:.3f}", f"{r.drive_km:.1f}",
                     f"{r.drive_min:.0f}", f"{r.straight_km:.1f}")
            rows.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells) + "</tr>")
    return ("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>")


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Optimal station (draft)</title>
<style>body{{font-family:Helvetica,Arial,sans-serif;color:#191919;max-width:1100px;margin:2em auto;padding:0 1em}}
h1,h2{{font-weight:600}}p.note{{color:#666}}table{{border-collapse:collapse;font-size:13px;margin:0 0 2.5em}}
th,td{{border-bottom:1px solid #efefef;padding:4px 10px;text-align:left}}th{{color:#666;font-weight:600}}</style>
</head><body><h1>Optimal station (draft)</h1><p class="note">{note}</p>{body}</body></html>"""


def report_html(stations: pd.DataFrame, positions: list[Position], founds: list[pd.DataFrame],
                max_dist_km: float, boundary=None) -> str:
    """One self-contained HTML page: the map of stations and one chart + table per position."""
    day = stations["extraction_date"].iat[0] if len(stations) else "?"
    note = (f"Live data of {day} (latest published day), {stations['station_id'].nunique()} stations. "
            f"Radius {max_dist_km:g} km straight line, then distance and time by driving on OpenStreetMap roads.")
    figures = [stations_figure(stations, positions, boundary)]
    body = []
    for i, (pos, found) in enumerate(zip(positions, founds, strict=True), 1):
        figures.append(position_figure(found, f"{i}. {pos.label}", max_dist_km))
    parts = []
    for n, fig in enumerate(figures):
        parts.append(fig.to_html(full_html=False, include_plotlyjs=True if n == 0 else False))
        if n:
            parts.append(results_table(founds[n - 1]))
    body = "".join(parts)
    return PAGE.format(note=html.escape(note), body=body)


# ---------------------------------------------------------------- command line

DEMO_POSITIONS = [  # 3 addresses (geocoded) and 2 coordinates, from the coast to the mountains
    ("Trieste centre", "Piazza Unità d'Italia, Trieste"),
    ("Udine centre", "Piazza Libertà, Udine"),
    ("Pordenone centre", "12.6603,45.9569"),
    ("Gorizia centre", "Piazza della Vittoria, Gorizia"),
    ("Forni di Sopra (mountains)", "12.5833,46.4167"),
]


def _open(path: Path) -> None:
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("download-map", help="download the FVG road network from OpenStreetMap").add_argument(
        "--force", action="store_true")
    for name in ("find", "demo"):
        p = sub.add_parser(name)
        p.add_argument("--max-dist", type=float, default=DEFAULT_MAX_DIST_KM, metavar="KM")
        p.add_argument("--fuel", nargs="+", default=list(DEFAULT_FUEL_CLASSES),
                       choices=sorted(FUEL_COLORS), metavar="CLASS")
        p.add_argument("--data-dir", type=Path, default=DATA_DIR)
    where = sub.choices["find"].add_mutually_exclusive_group(required=True)
    where.add_argument("--address")
    where.add_argument("--lonlat", metavar="LON,LAT")
    demo = sub.choices["demo"]
    demo.add_argument("--output", type=Path, default=None)
    demo.add_argument("--open", action="store_true", help="open the HTML when done")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "download-map":
        download_graph(force=args.force)
        return
    graph = load_graph(args.data_dir / "osm" / GRAPH_PATH.name)
    stations = load_live_stations(args.data_dir)
    if args.command == "find":
        pos = parse_position(args.address or args.lonlat)
        found = find_stations(graph, stations, pos.lon, pos.lat, args.max_dist, args.fuel)
        cols = ["fuel_class", "brand", "station_name", "address", "price", "drive_km", "drive_min",
                "straight_km", "score"]
        print(found[cols].round(3).to_string(index=False) if len(found) else "no station within the radius")
        return
    positions = [parse_position(text, label) for label, text in DEMO_POSITIONS]
    founds = [find_stations(graph, stations, p.lon, p.lat, args.max_dist, args.fuel) for p in positions]
    output = args.output or args.data_dir / "optimal_station" / "demo.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    boundary = load_boundary(args.data_dir / "osm" / BOUNDARY_PATH.name)
    output.write_text(report_html(stations, positions, founds, args.max_dist, boundary), encoding="utf-8")
    log.info("%s written (%d positions)", output, len(positions))
    if args.open:
        _open(output)


if __name__ == "__main__":
    main()
