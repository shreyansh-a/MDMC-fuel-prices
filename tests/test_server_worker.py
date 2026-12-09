"""Offline checks of src/server_worker.py: schedule, health, update steps, bootstrap, lock, loop.

The bootstrap and lock tests need PostgreSQL (tests/conftest.py); the others run anywhere.

Usage:
    python -m pytest tests/test_server_worker.py -v
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import build_relational_db as brd  # noqa: E402
import server_worker as sw  # noqa: E402
from fetch_mimit import FetchResult  # noqa: E402

ROME = sw.ROME
FVG = frozenset({"GO", "PN", "TS", "UD"})


def _settings(tmp_path: Path, db: str | None = None, schema: str = "s", **kw) -> sw.Settings:
    return sw.Settings(db, schema, FVG, tmp_path, **kw)


def _fetched(day: dt.date, status: str = "new") -> list[FetchResult]:
    return [FetchResult(ds, status, "", "", extraction_date=day.isoformat(), path=f"raw/live/{ds}.csv")
            for ds in ("anagrafica_impianti_attivi", "prezzo_alle_8")]


@pytest.fixture
def fake_steps(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace the pipeline steps of an update; record the days loaded."""
    state = {"loaded": [], "fetched": _fetched(dt.datetime.now(ROME).date() - dt.timedelta(days=1)),
             "in_db": False}
    monkeypatch.setattr(sw, "catch_up", lambda *a, **k: [])
    monkeypatch.setattr(sw, "fetch_live", lambda settings, wait, sleep=None: state["fetched"])
    monkeypatch.setattr(sw, "day_loaded", lambda settings, day: state["in_db"])
    monkeypatch.setattr(sw, "run_day", lambda day, *a, **k: state["loaded"].append(day))
    return state


def test_next_run() -> None:
    """The next daily run, in Rome time, across a DST change."""
    at = dt.time(9, 0)
    rome = lambda *a: dt.datetime(*a, tzinfo=ROME)  # noqa: E731
    assert sw.next_run(rome(2026, 12, 9, 8, 0), at) == rome(2026, 12, 9, 9, 0)
    assert sw.next_run(rome(2026, 12, 9, 9, 0), at) == rome(2026, 12, 10, 9, 0)
    assert sw.next_run(rome(2026, 12, 31, 23, 0), at) == rome(2027, 1, 1, 9, 0)
    spring = sw.next_run(rome(2026, 3, 28, 10, 0), at)  # clocks go forward on 2026-03-29
    assert spring == rome(2026, 3, 29, 9, 0) and spring.utcoffset() == dt.timedelta(hours=2)
    utc = dt.datetime(2026, 12, 9, 7, 30, tzinfo=dt.UTC)  # 08:30 in Rome
    assert sw.next_run(utc, at) == rome(2026, 12, 9, 9, 0)


def test_healthy() -> None:
    """Busy or recently successful is healthy; a day and more without success is not."""
    now = dt.datetime(2026, 12, 9, 12, 0, tzinfo=ROME)
    age = dt.timedelta(hours=26)
    ago = lambda h: (now - dt.timedelta(hours=h)).isoformat()  # noqa: E731
    assert not sw.healthy({}, now, age)[0]
    assert sw.healthy({"phase": "bootstrapping", "worker_started": ago(100)}, now, age)[0]
    assert sw.healthy({"phase": "waiting", "last_success": ago(3)}, now, age)[0]
    assert sw.healthy({"phase": "waiting", "worker_started": ago(2)}, now, age)[0]  # first update failed
    assert not sw.healthy({"phase": "waiting", "last_success": ago(30), "bootstrap_finished": ago(1)},
                          now, age)[0]


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment variables give the defaults; the command line overrides them."""
    monkeypatch.delenv("FUEL_PRICES_SCHEMA", raising=False)
    monkeypatch.setenv("FUEL_PRICES_PROVINCES", "ALL")
    monkeypatch.setenv("FUEL_PRICES_HISTORY_FROM", "2026-04-01")
    monkeypatch.setenv("FUEL_PRICES_DAILY_AT", "08:50")
    command, s, _ = sw.settings_from_args(["run"])
    assert (command, s.provinces, s.schema) == ("run", None, "fuel_prices_relational_all")
    assert (s.history_from, s.daily_at) == (dt.date(2026, 4, 1), dt.time(8, 50))
    _, s, _ = sw.settings_from_args(["update", "--provinces", "ts", "ud"])
    assert s.provinces == frozenset({"TS", "UD"}) and s.schema == "fuel_prices_relational_ts_ud"


def test_update_ok(tmp_path: Path, fake_steps: dict) -> None:
    """Yesterday published: the day is loaded; if loaded and unchanged, it is skipped."""
    result = sw.update(_settings(tmp_path))
    assert result.ok and fake_steps["loaded"] == [dt.date.fromisoformat(result.day)]
    fake_steps.update(fetched=[r for r in fake_steps["fetched"] if not setattr(r, "status", "unchanged")],
                      in_db=True)
    result = sw.update(_settings(tmp_path))
    assert result.ok and len(fake_steps["loaded"]) == 1 and "already loaded" in result.steps["day"]


def test_update_catch_up_failure_still_loads_the_day(tmp_path: Path, fake_steps: dict,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*a, **k):
        raise RuntimeError("archive server down")

    monkeypatch.setattr(sw, "catch_up", broken)
    result = sw.update(_settings(tmp_path))
    assert not result.ok and "archive server down" in result.steps["catch_up"]
    assert len(fake_steps["loaded"]) == 1


def test_update_yesterday_not_published(tmp_path: Path, fake_steps: dict) -> None:
    """The latest day is loaded anyway, but the update fails (and is retried)."""
    older = dt.datetime.now(ROME).date() - dt.timedelta(days=2)
    fake_steps["fetched"] = _fetched(older)
    result = sw.update(_settings(tmp_path))
    assert not result.ok and fake_steps["loaded"] == [older]
    assert "not published yet" in result.steps["fetch"]


def test_run_loop_retries_then_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed update is retried after --retry-minutes; the status file follows the loop."""
    calls = []

    def fake_update(settings, wait, sleep):
        calls.append(wait)
        if len(calls) == 2:
            raise sw.WorkerStopped("stop")
        return sw.UpdateResult(started="x", ok=False, steps={"fetch": "not published"})

    class Lock:
        def close(self) -> None:
            calls.append("unlocked")

    monkeypatch.setattr(sw, "wait_for_db", lambda settings: None)
    monkeypatch.setattr(sw, "acquire_lock", lambda settings: Lock())
    monkeypatch.setattr(sw, "bootstrap", lambda settings: False)
    monkeypatch.setattr(sw, "update", fake_update)
    monkeypatch.setattr(sw.signal, "signal", lambda *a: None)
    road = []
    monkeypatch.setattr(sw, "ensure_road_map", road.append)
    sw.run(_settings(tmp_path, retry_minutes=0.001))
    assert calls == [False, False, "unlocked"]  # the start and the retry do not wait for MIMIT
    assert len(road) == 1  # the road network is checked once, in the background
    status = sw.read_status(tmp_path)
    assert status["phase"] == "stopped" and status["last_update"]["ok"] is False
    assert "last_success" not in status and "next_update" in status


def test_ensure_road_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Downloaded once, only for FVG and when allowed; a failure is logged, never raised."""
    import optimal_station

    downloads = []

    def fake_download(path: Path) -> None:
        downloads.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("graph")

    monkeypatch.setattr(optimal_station, "download_graph", fake_download)
    assert not sw.ensure_road_map(_settings(tmp_path, road_map=False))
    assert not sw.ensure_road_map(sw.Settings(None, "s", frozenset({"RM"}), tmp_path))
    assert not downloads
    assert sw.ensure_road_map(_settings(tmp_path))
    assert downloads == [tmp_path / "osm" / "fvg_drive.graphml"]
    assert sw.ensure_road_map(_settings(tmp_path, road_map=False))  # already there
    assert len(downloads) == 1

    def broken(path: Path) -> None:
        raise OSError("Overpass is down")

    monkeypatch.setattr(optimal_station, "download_graph", broken)
    assert not sw.ensure_road_map(_settings(tmp_path / "other"))


def test_road_map_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FUEL_PRICES_ROAD_MAP", raising=False)
    assert sw.settings_from_args(["run"])[1].road_map
    assert not sw.settings_from_args(["run", "--no-road-map"])[1].road_map
    monkeypatch.setenv("FUEL_PRICES_ROAD_MAP", "0")
    assert not sw.settings_from_args(["run"])[1].road_map


def test_bootstrap(tmp_path: Path, pg, monkeypatch: pytest.MonkeyPatch) -> None:
    """The history is loaded only when the schema is missing; a stopped load raises."""
    calls = []

    def fake_backfill(provinces, db, schema, data_dir, flags_dir, start, end, jobs):
        calls.append(start)
        with brd.connect(db) as conn:
            brd.create_schema(conn, schema)
        return 123

    monkeypatch.setattr(sw, "backfill", fake_backfill)
    settings = _settings(tmp_path, pg.url, pg.schema, history_from=dt.date(2026, 4, 1))
    assert sw.bootstrap(settings) is True
    assert sw.bootstrap(settings) is False
    assert calls == [dt.date(2026, 4, 1)]
    assert sw.read_status(tmp_path)["bootstrap_rows"] == 123

    monkeypatch.setattr(sw, "backfill", lambda *a: None)
    with pytest.raises(sw.WorkerStopped):
        sw.bootstrap(_settings(tmp_path, pg.url, pg.schema + "_part"))  # a schema that does not exist


def test_lock(tmp_path: Path, pg) -> None:
    """A second worker on the same schema is refused until the first one stops."""
    settings = _settings(tmp_path, pg.url, pg.schema)
    first = sw.acquire_lock(settings)
    with pytest.raises(RuntimeError, match="another worker"):
        sw.acquire_lock(settings)
    sw.acquire_lock(_settings(tmp_path, pg.url, pg.schema + "_other")).close()  # other schema: fine
    first.close()
    sw.acquire_lock(settings).close()
