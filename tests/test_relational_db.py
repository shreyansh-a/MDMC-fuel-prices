"""Offline checks of src/build_relational_db.py and src/daily_relational_db.py.

- the PostgreSQL tables match docs/fuel_prices_relational_metadata.yaml;
- docs/db_sample.tsv round-trips through the database (view fuel_price_flat);
- every qc flag, stored or derived, comes back in the flat table's order;
- station versions: changes, days loaded out of order, reloaded days;
- days are linked to the previous quarter's station performance;
- the location check of a run (location_flag, location_reasons) is read from the
  station_locations file, and an older schema gets its columns when opened;
- the catch-up loads an archived quarter once, keeps the days the archive
  lacks, and relinks the following quarter's days to the new rating.

The database tests need a PostgreSQL server: see tests/conftest.py
(FUEL_PRICES_TEST_DATABASE_URL); without it they are skipped.

Usage:
    FUEL_PRICES_TEST_DATABASE_URL=postgresql:///fuel_test python -m pytest tests/test_relational_db.py -v
"""

from __future__ import annotations

import datetime as dt
import sys
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import build_relational_db as brd  # noqa: E402
import catchup_relational as cu  # noqa: E402
import daily_relational_db as drd  # noqa: E402

SAMPLE = ROOT / "docs" / "db_sample.tsv"
FVG = frozenset({"GO", "PN", "TS", "UD"})
KEY = ["extraction_date", "station_id", "fuel_name", "self_service"]


@pytest.fixture
def rdb(pg) -> Iterator[brd.RelationalDB]:
    """An empty database in the test schema, with two mapped fuel names."""
    conn = brd.connect(pg.url)
    brd.create_schema(conn, pg.schema)
    db = brd.RelationalDB(conn, "GO_PN_TS_UD")
    db.add_fuel_map(pd.DataFrame({"fuel_name": ["Benzina", "Gasolio"],
                                  "fuel_standard_name": ["E5", "B7"]}))
    yield db
    conn.close()


def _row(day: str, station: int = 1, fuel: str = "Benzina", self_service: str = "1",
         price: str = "1.800", reported: str | None = None, name: str = "A",
         registry: str | None = None, qc: str = "", **kw: str) -> dict[str, str]:
    """One flat row with sensible defaults; `registry`='' means station_missing."""
    row = {c: "" for c in brd.FLAT_COLUMNS}
    row.update(extraction_date=day, station_id=str(station), fuel_name=fuel,
               fuel_class="petrol" if fuel == "Benzina" else "", self_service=self_service,
               fuel_standard_name="E5" if fuel == "Benzina" else "", price=price,
               price_reported_at=reported if reported is not None else f"{day}T07:00:00",
               operator="Op", brand="Brand", station_type="Stradale", station_name=name,
               address="Via 1", municipality="TRIESTE", province="TS", latitude="45.6",
               longitude="13.7", registry_date=day if registry is None else registry,
               source_prices="archive:2026_3", source_registry="archive:2026_3", qc_flags=qc)
    if row["registry_date"] == "":
        for c in brd.TRACKED + ["source_registry"]:
            row[c] = ""
    row.update(kw)
    return row


def _flat(rdb: brd.RelationalDB) -> pd.DataFrame:
    return brd.read_sql(rdb.conn, "SELECT * FROM fuel_price_flat ORDER BY extraction_date, station_id, "
                        "fuel_name, self_service")


def _versions(rdb: brd.RelationalDB, station: int = 1) -> list[tuple]:
    return rdb.conn.execute("SELECT version_number, valid_from::text, valid_to::text, station_name "
                            "FROM station_version WHERE station_id = %s ORDER BY valid_from",
                            (station,)).fetchall()


def _station_day_names(rdb: brd.RelationalDB, station: int = 1) -> list[tuple]:
    return rdb.conn.execute(
        "SELECT sd.extraction_date::text, sv.station_name FROM station_day sd "
        "JOIN station_version sv USING (station_version_id) WHERE sd.station_id = %s "
        "ORDER BY sd.extraction_date", (station,)).fetchall()


def test_schema_matches_yaml(rdb: brd.RelationalDB) -> None:
    """Every table of the YAML exists with the same columns, order and nullability."""
    for name, table in brd.schema_tables().items():
        info = rdb.conn.execute(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s ORDER BY ordinal_position",
            (name,)).fetchall()
        assert [c[0] for c in info] == [c["name"] for c in table["columns"]], name
        nullable = {c["name"]: c["nullable"] for c in table["columns"]}
        for col, is_nullable in info:
            assert (is_nullable == "YES") == nullable[col], f"{name}.{col}"


def test_sample_round_trip(tmp_path: Path, pg) -> None:
    """docs/db_sample.tsv comes back unchanged from the fuel_price_flat view."""
    brd.build([SAMPLE], pg.url, pg.schema, FVG, flags_dir=tmp_path)
    src = pd.read_csv(SAMPLE, sep="\t", dtype=str, keep_default_na=False, quoting=3)
    with brd.connect(pg.url, pg.schema) as conn:
        out = brd.read_sql(conn, "SELECT * FROM fuel_price_flat")[src.columns]
        assert not brd.schema_exists(conn, pg.schema + "_part")
    for c in ("latitude", "longitude"):
        src[c] = pd.to_numeric(src[c].replace("", None))
    text = [c for c in src.columns if c not in ("latitude", "longitude")]
    out[text] = out[text].astype(object).where(out[text].notna(), "").astype(str)
    src, out = (d.sort_values(KEY).reset_index(drop=True) for d in (src, out))
    pd.testing.assert_frame_equal(out, src, check_dtype=False)
    with pytest.raises(FileExistsError):
        brd.build([SAMPLE], pg.url, pg.schema, FVG, flags_dir=tmp_path)
    assert brd.build([SAMPLE], pg.url, pg.schema, FVG, flags_dir=tmp_path, force=True) == len(src)


def test_every_qc_flag_round_trips(rdb: brd.RelationalDB) -> None:
    """Stored flags are kept, derived ones recomputed, in the flat table's order."""
    d = "2026-07-10"
    rows = [
        _row(d, 1, "Benzina", "1", price="8.888", qc="price_row_repaired,price_placeholder"),
        _row(d, 1, "Benzina", "0", price="6.100", qc="price_out_of_range"),
        _row(d, 1, "Gasolio", "1", reported="", qc="dtcomu_invalid"),
        _row(d, 1, "Gasolio", "0", reported=f"{d}T00:00:00",
             qc="dtcomu_date_only"),
        _row(d, 1, "Blue X", "1", reported=f"{d}T09:30:00",
             qc="dtcomu_after_extraction_8am,fuel_unmapped"),
        _row(d, 1, "Blue X", "0", reported="2025-07-09T23:00:00", qc="dtcomu_older_than_1y,fuel_unmapped"),
        # both coordinates not numeric (emptied); one invalid and one missing is not rebuilt
        _row(d, 2, latitude="", longitude="", qc="station_row_repaired,coords_invalid"),
        _row(d, 3, latitude="", qc="coords_missing"),
        _row(d, 4, latitude="52.0", qc="coords_outside_italy,registry_from_other_day",
             registry="2026-07-03"),
        _row(d, 5, registry="", qc="station_missing"),
    ]
    flat = pd.DataFrame(rows)
    rdb.load_day(flat, None)
    out = _flat(rdb).set_index(["station_id", "fuel_name", "self_service"])["qc_flags"].fillna("")
    expected = flat.assign(station_id=flat["station_id"].astype(int),
                           self_service=flat["self_service"].astype(int))
    expected = expected.set_index(["station_id", "fuel_name", "self_service"])["qc_flags"]
    assert out.sort_index().to_dict() == expected.sort_index().to_dict()
    stored = rdb.conn.execute("SELECT qc_flag FROM fuel_price_qc_flag UNION ALL "
                              "SELECT qc_flag FROM station_day_qc_flag").fetchall()
    assert sorted(f for (f,) in stored) == ["coords_invalid", "dtcomu_date_only", "price_placeholder",
                                             "price_row_repaired", "station_row_repaired"]


def test_station_versions(rdb: brd.RelationalDB) -> None:
    """A change opens a version; older and reloaded days rebuild the history."""
    for day, name in [("2026-07-01", "A"), ("2026-07-02", "A"), ("2026-07-03", "B")]:
        rdb.load_day(pd.DataFrame([_row(day, name=name)]), None)
    assert _versions(rdb) == [(1, "2026-07-01", "2026-07-03", "A"), (2, "2026-07-03", None, "B")]

    rdb.load_day(pd.DataFrame([_row("2026-06-30", name="B")]), None)  # an older day, other details
    assert _versions(rdb) == [(1, "2026-06-30", "2026-07-01", "B"), (2, "2026-07-01", "2026-07-03", "A"),
                              (3, "2026-07-03", None, "B")]
    assert [n for _, n in _station_day_names(rdb)] == ["B", "A", "A", "B"]

    rdb.load_day(pd.DataFrame([_row("2026-07-03", name="A")]), None)  # reloaded with the old details
    assert _versions(rdb) == [(1, "2026-06-30", "2026-07-01", "B"), (2, "2026-07-01", None, "A")]
    assert rdb.conn.execute("SELECT count(*) FROM fuel_price").fetchone()[0] == 4

    rdb.load_day(pd.DataFrame([_row("2026-07-04", name="C")]), None)  # back to the fast path
    assert _versions(rdb)[-1] == (3, "2026-07-04", None, "C")
    assert rdb.conn.execute("SELECT first_seen_date::text, last_seen_date::text FROM station").fetchone() == (
        "2026-06-30", "2026-07-04")


def test_performance_link_and_absent(rdb: brd.RelationalDB) -> None:
    """A Q4 day shows the Q3 run; a station not rated in Q3 is 'absent'."""
    flags = pd.DataFrame({"days": [90], "not_updated_share": [0.6], "implausible_share": [0.0],
                          "median_age_days": [9.0], "flag": ["not updated"],
                          "untrustworthy": [True], "held_by_band": [False]},
                         index=pd.Index([1], name="idimpianto"))
    run = rdb.add_run("2026Q3", flags, "table")
    assert rdb.add_run("2026Q3", flags, "table") == run  # kept unless replace
    rdb.load_day(pd.DataFrame([_row("2026-10-01", 1), _row("2026-10-01", 2)]), run)
    out = _flat(rdb)
    assert out["station_flag"].tolist() == ["not updated", "absent"]
    assert out["station_untrustworthy"].tolist() == [1, 0]
    assert out["station_not_updated_share"].iat[0] == "0.600"
    assert out["station_not_updated_share"].isna().iat[1]
    assert set(out["station_flags_quarter"]) == {"2026Q3"}


def test_performance_from_table() -> None:
    """The table's own prices give station_flags.py scores (here: one stale station)."""
    days = pd.date_range("2026-07-01", periods=20).strftime("%Y-%m-%d")
    rows = [_row(d, s, reported=("2026-06-01T07:00:00" if s == 1 else f"{d}T07:00:00"))
            for d in days for s in range(1, 7)]
    scores = brd.performance_from_table(pd.DataFrame(rows))
    assert scores.loc[1, "flag"] == "not updated"
    assert set(scores.loc[2:, "flag"]) == {"fine"}
    assert scores.loc[1, "days"] == 20


def test_daily_from_file(tmp_path: Path, pg) -> None:
    """The daily script loads a flat file and links the saved flags of the previous quarter."""
    flags_dir = tmp_path / "flags"
    flags_dir.mkdir()
    pd.DataFrame({"idimpianto": [1], "quarter": ["2026Q3"], "days": [90], "not_updated_share": [0.0],
                  "implausible_share": [0.0], "median_age_days": [1.0], "flag": ["fine"],
                  "untrustworthy": [False], "held_by_band": [False]}).to_csv(
        flags_dir / "station_flags-2026Q3-GO_PN_TS_UD.csv", index=False)
    day_file = tmp_path / "day.tsv"
    pd.DataFrame([_row("2026-12-02", 1), _row("2026-12-02", 2)]).to_csv(
        day_file, sep="\t", index=False)
    assert drd.update_day(None, FVG, tmp_path, flags_dir, pg.url, day_file, schema=pg.schema) == 2
    assert drd.update_day(None, FVG, tmp_path, flags_dir, pg.url, day_file, schema=pg.schema) == 2  # reload
    conn = brd.connect(pg.url, pg.schema)
    assert conn.execute("SELECT quarter, source FROM performance_run").fetchall() == [
        ("2026Q3", "file:station_flags-2026Q3-GO_PN_TS_UD.csv")]
    assert conn.execute("SELECT station_flag FROM fuel_price_flat ORDER BY station_id").fetchall() == [
        ("fine",), ("absent",)]
    assert conn.execute("SELECT count(*) FROM daily_detail").fetchone()[0] == 1
    conn.close()


def _run_flags(stations: list[int]) -> pd.DataFrame:
    return pd.DataFrame({"days": 90, "not_updated_share": 0.0, "implausible_share": 0.0,
                         "median_age_days": 1.0, "flag": "fine", "untrustworthy": False,
                         "held_by_band": False}, index=pd.Index(stations, name="idimpianto"))


def test_link_locations(rdb: brd.RelationalDB, tmp_path: Path) -> None:
    """The location check of a run's quarter sets location_flag and location_reasons from the
    file of src/location_audit.py, and follows it when it is written again; "not checked" and
    unknown stations are skipped."""
    run = rdb.add_run("2026Q3", _run_flags([1, 2, 3]), "table")
    assert rdb.link_locations(run, FVG, tmp_path) == 0  # no file yet
    pd.DataFrame({"idimpianto": [1, 2, 3, 99],
                  "location_flag": ["likely wrong", "confirmed", "not checked", "check"],
                  "location_reasons": ["point is in Udine, not Pordenone", "on the map under its ID (12 m)", "",
                                       "no station mapped nearby"],
                  "quarter": "2026Q3"}).to_csv(brd.locations_path("2026Q3", FVG, tmp_path), index=False)
    assert rdb.link_locations(run, FVG, tmp_path) == 2
    assert rdb.link_locations(run, FVG, tmp_path) == 0  # already the same
    stored = lambda: rdb.conn.execute("SELECT station_id, location_flag, location_reasons FROM station_performance "
                                      "WHERE performance_run_id = %s ORDER BY station_id", (run,)).fetchall()
    assert stored() == [(1, "likely wrong", "point is in Udine, not Pordenone"),
                        (2, "confirmed", "on the map under its ID (12 m)"), (3, None, None)]
    pd.DataFrame({"idimpianto": [1, 3], "location_flag": ["check", "likely ok"],
                  "location_reasons": ["no station mapped nearby", "same brand mapped 7 m away (Esso)"],
                  "quarter": "2026Q3"}).to_csv(brd.locations_path("2026Q3", FVG, tmp_path), index=False)
    assert rdb.link_locations(run, FVG, tmp_path) == 3  # 1 changed, 3 filled, 2 no longer in the file
    assert stored() == [(1, "check", "no station mapped nearby"), (2, None, None),
                        (3, "likely ok", "same brand mapped 7 m away (Esso)")]
    rdb.load_day(pd.DataFrame([_row("2026-10-01", 1)]), run)
    assert _flat(rdb)["station_flag"].tolist() == ["fine"]  # the flat view is unchanged


def test_upgrade_adds_the_location_columns(rdb: brd.RelationalDB) -> None:
    """A schema written before the location check gets its two columns when opened."""
    rdb.conn.execute("ALTER TABLE station_performance DROP COLUMN location_flag, DROP COLUMN location_reasons")
    brd.RelationalDB(rdb.conn, "GO_PN_TS_UD")
    columns = [r[0] for r in rdb.conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'station_performance' ORDER BY ordinal_position")]
    assert columns[-2:] == ["location_flag", "location_reasons"]
    assert columns == [c["name"] for c in brd.schema_tables()["station_performance"]["columns"]]
    rdb.add_run("2026Q3", _run_flags([1]), "table")  # rows still fit


def test_quarter_registry_and_update_locations(rdb: brd.RelationalDB, tmp_path: Path) -> None:
    """The run of a day gets the location check of its quarter: run once, from the station
    details the database kept for that quarter, then copied into station_performance."""
    rdb.load_day(pd.DataFrame([_row("2026-07-01", 1), _row("2026-07-01", 2, name="B")]), None)
    rdb.load_day(pd.DataFrame([_row("2026-08-01", 1, latitude="45.7"), _row("2026-08-01", 2, name="B")]), None)
    rdb.load_day(pd.DataFrame([_row("2026-10-01", 1, latitude="45.9")]), None)  # Q4: not in the Q3 registry
    registry = rdb.quarter_registry("2026Q3")
    assert registry[["station_id", "latitude"]].values.tolist() == [[1, 45.6], [1, 45.7], [2, 45.6]]
    assert registry["first_day"].astype(str).tolist() == ["2026-07-01", "2026-08-01", "2026-07-01"]
    run = rdb.add_run("2026Q3", _run_flags([1, 2]), "table")
    calls = []

    def check(reg, quarter, provinces, flags_dir, cache_dir):
        calls.append(quarter)
        pd.DataFrame({"idimpianto": [1, 2], "location_flag": ["likely wrong", "confirmed"],
                      "location_reasons": ["coordinates moved 11119 m across registries", "on the map (5 m)"],
                      "quarter": quarter}).to_csv(brd.locations_path(quarter, provinces, flags_dir), index=False)

    assert drd.update_locations(rdb, run, FVG, tmp_path, tmp_path, check=check) == 2
    assert drd.update_locations(rdb, run, FVG, tmp_path, tmp_path, check=check) == 0
    assert calls == ["2026Q3"]  # once a quarter: the file is there now
    assert drd.update_locations(rdb, run, FVG, tmp_path, tmp_path, refresh=True, check=check) == 0
    assert calls == ["2026Q3", "2026Q3"]  # --refresh-flags checks again
    assert drd.update_locations(rdb, run, frozenset({"TS"}), tmp_path, tmp_path, check=check) == 0  # FVG only


def test_failed_location_check_does_not_stop_the_load(rdb: brd.RelationalDB, tmp_path: Path) -> None:
    rdb.load_day(pd.DataFrame([_row("2026-07-01", 1)]), None)
    run = rdb.add_run("2026Q3", _run_flags([1]), "table")

    def offline(*a):
        raise ConnectionError("OpenStreetMap unreachable")

    assert drd.update_locations(rdb, run, FVG, tmp_path, tmp_path, check=offline) == 0
    assert rdb.conn.execute("SELECT location_flag FROM station_performance").fetchall() == [(None,)]


def test_location_file_names_agree(tmp_path: Path) -> None:
    """The file location_audit writes is the one the database reads."""
    import location_audit as la

    assert la.location_flags_path("2026Q3", FVG, tmp_path) == brd.locations_path("2026Q3", FVG, tmp_path)


def test_location_flags_match_the_schema() -> None:
    """LOCATION_FLAGS, the YAML's allowed values and the verdicts of src/location_audit.py agree."""
    column = {c["name"]: c for c in brd.schema_tables()["station_performance"]["columns"]}["location_flag"]
    assert tuple(v["value"] for v in column["allowed_values"]) == brd.LOCATION_FLAGS


def test_run_table(rdb: brd.RelationalDB) -> None:
    """A stored run comes back in the station_flags.py format."""
    flags = _run_flags([1, 2])
    quarter, back = rdb.run_table(rdb.add_run("2026Q3", flags, "table"))
    assert quarter == "2026Q3"
    pd.testing.assert_frame_equal(back[flags.columns].sort_index(), flags, check_dtype=False)


def test_catch_up(tmp_path: Path, pg, monkeypatch: pytest.MonkeyPatch, rdb: brd.RelationalDB) -> None:
    """An archived quarter replaces its live days, is rated once and relinks the next quarter."""
    live = {"source_prices": "live:prezzo_alle_8-x.csv", "source_registry": "live:anagrafica-x.csv"}
    stand_in = rdb.add_run("2024Q4", _run_flags([1]), "table")
    for day in ("2025-01-10", "2025-01-11"):
        rdb.load_day(pd.DataFrame([_row(day, **live)]), stand_in)
    rdb.load_day(pd.DataFrame([_row("2025-04-02", **live)]), stand_in)  # Q2, before Q1 was rated

    archive = pd.DataFrame([_row(d, source_prices="archive:2025_1", source_registry="archive:2025_1")
                            for d in ("2025-01-10", "2025-01-12")])  # 2025-01-11 is not in the archive
    calls: list[tuple[int, int]] = []

    def fake_build(cfg, year, quarter, corrections):
        calls.append((year, quarter))
        return f"{year}_{quarter}: 2 rows in 0 s" if (year, quarter) == (2025, 1) else "x: not archived yet"

    monkeypatch.setattr(cu, "build_quarter", fake_build)
    monkeypatch.setattr(cu, "quarter_table", lambda cfg, year, quarter: archive)
    monkeypatch.setattr(cu, "download_corrections", lambda cfg: [])
    assert cu.catch_up(FVG, pg.url, pg.schema, tmp_path, tmp_path / "flags") == ["2025Q1"]

    q = rdb.conn.execute
    assert q("SELECT extraction_date::text, source_prices FROM daily_detail ORDER BY 1").fetchall() == [
        ("2025-01-10", "archive:2025_1"), ("2025-01-11", "live:prezzo_alle_8-x.csv"),
        ("2025-01-12", "archive:2025_1"), ("2025-04-02", "live:prezzo_alle_8-x.csv")]
    assert q("SELECT quarter, archive_days, live_days, missing_days FROM archive_load").fetchall() == [
        ("2025Q1", 2, 1, 87)]
    assert q("SELECT pr.quarter, pr.source FROM daily_detail dd JOIN performance_run pr "
             "USING (performance_run_id) WHERE dd.extraction_date = '2025-04-02'").fetchone() == (
        "2025Q1", "table")

    calls.clear()
    assert cu.catch_up(FVG, pg.url, pg.schema, tmp_path, tmp_path / "flags") == []
    assert (2025, 1) not in calls and (2025, 2) in calls  # only quarters still waiting for their archive


def test_run_for_day_waits_for_the_archive(rdb: brd.RelationalDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """A database fed from the archives uses its latest run, without downloading flags."""
    run = rdb.add_run("2025Q1", _run_flags([1]), "table")
    rdb.record_archive_load("2025Q1")

    def no_files(*a, **k):
        raise AssertionError("no archive should be downloaded for flags")

    monkeypatch.setattr(drd, "flags_for_day", no_files)
    assert drd.run_for_day(rdb, dt.date(2025, 7, 3), FVG) == run  # 2025Q2 is not archived yet
