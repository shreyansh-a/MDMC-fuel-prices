"""Draft of the optimal-station search (offline, on a small synthetic road grid).

One test uses the real FVG road network if `src/optimal_station.py download-map`
was run; it is skipped otherwise.

Usage:
    python -m pytest tests/test_optimal_station.py -v
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import networkx as nx
import pandas as pd
import pytest
from geopy.distance import geodesic

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import optimal_station as op  # noqa: E402

LON0, LAT0, STEP = 13.00, 46.00, 0.01  # grid origin and spacing in degrees (about 0.8 x 1.1 km)
SPEED_KMH = 50.0


def grid(n: int = 21, one_way_column: int | None = None) -> nx.MultiDiGraph:
    """An n x n grid of two-way roads at 50 km/h (a column can be made one-way, going north)."""
    g = nx.MultiDiGraph(crs="epsg:4326")
    for i in range(n):
        for j in range(n):
            g.add_node(i * n + j, x=LON0 + i * STEP, y=LAT0 + j * STEP)

    def edge(a: int, b: int) -> None:
        length = geodesic((g.nodes[a]["y"], g.nodes[a]["x"]), (g.nodes[b]["y"], g.nodes[b]["x"])).m
        g.add_edge(a, b, length=length, speed_kph=SPEED_KMH, travel_time=length / (SPEED_KMH / 3.6))

    for i in range(n):
        for j in range(n):
            a = i * n + j
            for b in (a + n, a + 1):  # the neighbour to the east and the one to the north
                if (b == a + n and i == n - 1) or (b == a + 1 and j == n - 1):
                    continue
                edge(a, b)
                edge(b, a)
    if one_way_column is not None:  # the road i = one_way_column only goes north
        for j in range(n - 1):
            a = one_way_column * n + j
            g.remove_edge(a + 1, a)
    return g


def stations(offsets_km: list[tuple[str, float, float, float]]) -> pd.DataFrame:
    """(fuel_class, price, dx_km east, dy_km north) from the grid centre -> a live-stations table."""
    rows = []
    for i, (fuel, price, dx, dy) in enumerate(offsets_km, 1):
        rows.append({"extraction_date": "2026-12-08", "station_id": i, "brand": f"B{i}", "station_name": f"S{i}",
                     "address": f"Via {i}", "municipality": "X", "province": "UD",
                     "latitude": LAT0 + 0.1 + dy / op.KM_PER_DEGREE,
                     "longitude": LON0 + 0.1 + dx / (op.KM_PER_DEGREE * math.cos(math.radians(LAT0 + 0.1))),
                     "fuel_class": fuel, "price": price, "self_service": 1})
    return pd.DataFrame(rows)


CENTRE = (LON0 + 0.1, LAT0 + 0.1)


# ---------------------------------------------------------------- positions

@pytest.mark.parametrize("text", ["13.23,46.06", " 13.23 , 46.06 ", "13.23;46.06"])
def test_parse_lonlat(text: str) -> None:
    pos = op.parse_position(text)
    assert (pos.lon, pos.lat) == (13.23, 46.06)


def test_parse_lonlat_rejects_impossible_values() -> None:
    with pytest.raises(ValueError, match="lon,lat"):
        op.parse_position("13.2,146.0")


def test_parse_address_uses_the_geocoder() -> None:
    pos = op.parse_position("Piazza Libertà, Udine", "Udine", geocoder=lambda a: (13.234, 46.062))
    assert (pos.label, pos.lon, pos.lat) == ("Udine", 13.234, 46.062)


# ---------------------------------------------------------------- radius

def test_within_radius_matches_geodesic() -> None:
    s = stations([("diesel", 1.8, 0, 5), ("diesel", 1.8, 0, 9), ("diesel", 1.8, 7.9, 0), ("diesel", 1.8, -6, -6)])
    near = op.within_radius(s, *CENTRE, 8.0)
    assert sorted(near["station_id"]) == [1, 3]  # 9 km and 8.5 km (6,6) are out
    for r in near.itertuples():
        assert r.straight_km == pytest.approx(geodesic((CENTRE[1], CENTRE[0]), (r.latitude, r.longitude)).km)
        assert r.straight_km <= 8.0


# ---------------------------------------------------------------- live data

def test_prepare_live_drops_flagged_rows_and_keeps_the_cheapest() -> None:
    def row(station: str, fuel: str, price: str, flags: str = "", self_service: str = "1") -> dict:
        return {"extraction_date": "2026-12-08", "station_id": station, "fuel_name": "x", "fuel_class": fuel,
                "price": price, "self_service": self_service, "brand": "B", "station_name": "N", "address": "A",
                "municipality": "M", "province": "UD", "latitude": "46.0", "longitude": "13.0", "qc_flags": flags}

    table = pd.DataFrame([
        row("1", "diesel", "1.900", self_service="0"), row("1", "diesel", "1.800"),  # served vs self: 1.800 stays
        row("2", "diesel", "0.001", "price_placeholder"), row("3", "petrol", "1.9", "fuel_unmapped"),
        row("4", "", "1.5"), row("5", "petrol", "1.95", "dtcomu_older_than_1y"),
    ])
    out = op.prepare_live(table)
    assert sorted(zip(out["station_id"], out["fuel_class"], out["price"], strict=True)) == [
        (1, "diesel", 1.8), (5, "petrol", 1.95)]
    assert out["latitude"].dtype == float


# ---------------------------------------------------------------- driving

def test_drive_metrics_on_the_grid() -> None:
    g = grid()
    n = 21
    origin, target = 10 * n + 10, 10 * n + 15  # five steps north: 5 x 1.11 km at 50 km/h
    out = op.drive_metrics(g, origin, [target], cutoff_s=3600)
    km, minutes = out[target]
    straight = geodesic((g.nodes[origin]["y"], g.nodes[origin]["x"]), (g.nodes[target]["y"], g.nodes[target]["x"])).km
    assert km == pytest.approx(straight, rel=1e-3)
    assert minutes == pytest.approx(km / SPEED_KMH * 60, rel=1e-3)


def test_drive_distance_is_never_shorter_than_straight_and_cutoff_applies() -> None:
    g = grid()
    n = 21
    origin, diagonal = 10 * n + 10, 15 * n + 15
    km, _ = op.drive_metrics(g, origin, [diagonal], cutoff_s=3600)[diagonal]
    straight = geodesic((g.nodes[origin]["y"], g.nodes[origin]["x"]), (g.nodes[diagonal]["y"], g.nodes[diagonal]["x"])).km
    assert km > straight * 1.1, "a diagonal on a grid needs a detour"
    assert diagonal not in op.drive_metrics(g, origin, [diagonal], cutoff_s=60)


def test_one_way_road_forces_a_longer_route() -> None:
    n = 21
    origin, target = 10 * n + 10, 10 * n + 5  # five steps south on the one-way (northbound) column
    two_way = op.drive_metrics(grid(), origin, [target], 3600)[target][0]
    one_way = op.drive_metrics(grid(one_way_column=10), origin, [target], 3600)[target][0]
    g = grid()
    block = g[10 * n + 10][11 * n + 10][0]["length"] / 1000  # one block east
    assert one_way == pytest.approx(two_way + 2 * block, rel=1e-3)  # a block east, five south, a block back


# ---------------------------------------------------------------- trade-off and search

def test_tradeoff_ranks_cheap_and_near_first() -> None:
    df = pd.DataFrame({"fuel_class": ["diesel"] * 3, "price": [1.7, 1.9, 1.9], "drive_km": [3.0, 3.0, 8.0]})
    out = op.tradeoff(df)
    assert out["score"].tolist() == [1.0, 0.5, 0.0]
    same = op.tradeoff(pd.DataFrame({"fuel_class": ["diesel"] * 2, "price": [1.8, 1.8], "drive_km": [2.0, 2.0]}))
    assert not same["score"].isna().any()


def test_find_stations_end_to_end() -> None:
    g = grid()
    s = stations([("diesel", 1.80, 0, 3), ("petrol", 1.90, 2, 0), ("lpg", 0.8, 1, 1),
                  ("diesel", 1.70, 0, 12), ("diesel", 1.75, -5, -2)])
    found = op.find_stations(g, s, *CENTRE, max_dist_km=8.0)
    assert sorted(found["station_id"]) == [1, 2, 5]  # lpg is not a default class; 12 km is outside
    assert (found["drive_km"] >= found["straight_km"] - 1.0).all()  # snapping to a node can shave under a cell
    assert (found["drive_min"] > 0).all()
    assert found["score"].is_monotonic_decreasing
    assert {"drive_km", "drive_min", "score", "straight_km"} <= set(found.columns)
    only_diesel = op.find_stations(g, s, *CENTRE, fuel_classes=("diesel",))
    assert set(only_diesel["fuel_class"]) == {"diesel"}
    none = op.find_stations(g, s, *CENTRE, max_dist_km=0.5)
    assert none.empty and "drive_km" in none.columns


def test_nearest_nodes_is_the_closest_node() -> None:
    g = grid()
    lons, lats = [LON0 + 0.034, LON0 + 0.151, LON0 - 1.0], [LAT0 + 0.071, LAT0 + 0.149, LAT0]
    found = op.nearest_nodes(g, lons, lats)
    for node, lon, lat in zip(found, lons, lats, strict=True):
        best = min(g.nodes, key=lambda n: geodesic((lat, lon), (g.nodes[n]["y"], g.nodes[n]["x"])).m)
        assert node == best


def test_find_stations_routes_follow_the_roads() -> None:
    g = grid()
    s = stations([("diesel", 1.80, 0, 3), ("diesel", 1.75, 2, 2)])
    found = op.find_stations(g, s, *CENTRE, max_dist_km=8.0, routes=True)
    for r in found.itertuples():
        route = r.route
        assert route[0] == CENTRE and route[-1] == (r.longitude, r.latitude)
        road = sum(geodesic((a[1], a[0]), (b[1], b[0])).km for a, b in zip(route[1:-2], route[2:-1], strict=False))
        assert road == pytest.approx(r.drive_km, rel=1e-3)  # the line between the nodes is the route measured
        for a, b in zip(route[1:-2], route[2:-1], strict=False):  # grid roads: one coordinate changes at a time
            assert a[0] == pytest.approx(b[0]) or a[1] == pytest.approx(b[1])
    assert "route" not in op.find_stations(g, s, *CENTRE).columns
    assert "route" in op.find_stations(g, s, *CENTRE, max_dist_km=0.1, routes=True).columns


def test_route_coords_uses_the_edge_shape_in_the_direction_of_travel() -> None:
    from shapely.geometry import LineString

    g = nx.MultiDiGraph(crs="epsg:4326")
    g.add_node(1, x=13.0, y=46.0)
    g.add_node(2, x=13.01, y=46.0)
    bend = LineString([(13.01, 46.0), (13.005, 46.004), (13.0, 46.0)])  # stored from 2 to 1
    g.add_edge(1, 2, length=900.0, travel_time=60.0, geometry=bend)
    g.add_edge(1, 2, length=2000.0, travel_time=500.0)  # a slower parallel road, not taken
    assert op.route_coords(g, [1, 2]) == [(13.0, 46.0), (13.005, 46.004), (13.01, 46.0)]
    assert op.route_coords(g, []) == []


# ---------------------------------------------------------------- figures

def test_figures_and_report() -> None:
    g = grid()
    s = stations([("diesel", 1.80, 0, 3), ("petrol", 1.90, 2, 0), ("diesel", 1.75, -5, -2)])
    s.loc[0, "brand"] = "<i>Q&A</i>"
    pos = [op.Position("Centre", *CENTRE), op.Position("Far away", LON0 + 0.5, LAT0 + 0.5)]
    founds = [op.find_stations(g, s, p.lon, p.lat) for p in pos]
    fig = op.position_figure(founds[0], "1. Centre", 8.0)
    assert sorted(t.name for t in fig.data) == ["diesel", "petrol"]
    diesel = next(t for t in fig.data if t.name == "diesel")
    assert diesel.marker.color == op.FUEL_COLORS["diesel"] and len(diesel.x) == 2
    assert list(diesel.marker.size) == sorted(diesel.marker.size, reverse=True)  # best first = biggest
    stars = op.stations_figure(s, pos).data[-1]
    assert stars.marker.symbol == "star" and len(stars.x) == 2
    empty = op.position_figure(founds[1], "2. Far away", 8.0)
    assert empty.layout.annotations[-1].text == "no station within the radius"
    page = op.report_html(s, pos, founds, 8.0)
    assert page.count("plotly-graph-div") == 3 and page.count("<table>") == 2
    table = op.results_table(founds[0])
    assert "<i>Q&A</i>" not in table and "&lt;i&gt;Q&amp;A&lt;/i&gt;" in table, "table cells must be escaped"


@pytest.mark.skipif(not op.GRAPH_PATH.exists(), reason="run `python src/optimal_station.py download-map` first")
def test_real_network_drive_is_not_shorter_than_straight() -> None:
    g = op.load_graph()
    udine, near_udine = (13.2345, 46.0620), (13.2000, 46.0400)
    origin, target = op.nearest_nodes(g, [udine[0], near_udine[0]], [udine[1], near_udine[1]])
    km, minutes = op.drive_metrics(g, origin, [target], 3600)[target]
    straight = geodesic((udine[1], udine[0]), (near_udine[1], near_udine[0])).km
    assert straight * 0.9 <= km <= straight * 3 and 1 < minutes < 40
