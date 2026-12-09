"""Server worker: load the MIMIT history on first start, then update the database daily.

The long-running process of the server (deploy/compose.yaml, docs/server.md):

1. bootstrap: if the schema does not exist, src/backfill_relational.py loads
   every day from --history-from into it. An interrupted load (a stop, a crash,
   a network outage) resumes from where it was on the next start;
2. an update at once, then one every day at --daily-at (Rome time):
   a. src/catchup_relational.py: archived quarters the database lacks;
   b. src/fetch_mimit.py: the live files; the scheduled update waits up to
      --wait-minutes for yesterday's, published around 08:45;
   c. src/daily_pipeline.py: the latest day into the database, unless it is
      already loaded and the live files are unchanged.
   A step that fails does not stop the next one: the day is loaded even if the
   catch-up failed. A failed update (or yesterday not published yet) is retried
   every --retry-minutes until the next scheduled one.

In the background, on its first start, the worker also downloads the road network
of Friuli Venezia Giulia (src/optimal_station.py download-map, about 10 minutes)
that the API's /api/optimal routes on; a failure is logged and retried on the next
start, and nothing else waits for it. Only for the FVG provinces; --no-road-map
[FUEL_PRICES_ROAD_MAP=0] skips it.

data/server_status.json records the phase, the last update and the last
success; `health` exits 1 when no update has succeeded for --max-age-hours
(the Docker HEALTHCHECK). A PostgreSQL advisory lock keeps two workers from
running on the same schema. SIGTERM (docker stop) ends the worker after the
step being run; anything interrupted is redone by the next update.

Settings come from the command line or, in a container, from environment
variables (in brackets):
  --db URL                 connection string [FUEL_PRICES_DATABASE_URL]
  --schema NAME            schema [FUEL_PRICES_SCHEMA], default fuel_prices_relational[_<scope>]
  --provinces CODE...      or ALL [FUEL_PRICES_PROVINCES], default GO PN TS UD
  --history-from DATE      first day loaded by the bootstrap [FUEL_PRICES_HISTORY_FROM], default 2015-01-01
  --daily-at HH:MM         daily update, Rome time [FUEL_PRICES_DAILY_AT], default 09:00
  --wait-minutes N         [FUEL_PRICES_WAIT_MINUTES], default 90
  --retry-minutes N        [FUEL_PRICES_RETRY_MINUTES], default 60
  --jobs N                 quarters prepared at once by the bootstrap [FUEL_PRICES_JOBS], default 2
  --data-dir PATH          [FUEL_PRICES_DATA_DIR], default data/
  --no-road-map            do not download the road network [FUEL_PRICES_ROAD_MAP=0]

Usage:
    python src/server_worker.py run          # bootstrap if needed, then update daily (the server)
    python src/server_worker.py bootstrap    # only the first-start load
    python src/server_worker.py update       # one update now, without waiting
    python src/server_worker.py health       # exit 0 if healthy
    FUEL_PRICES_HISTORY_FROM=2026-04-01 python src/server_worker.py run   # test run
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg import sql

import fetch_mimit
from backfill_relational import backfill
from build_fuel_db import DATA_DIR, PRICES, ROME
from build_relational_db import connect, schema_exists, schema_name
from catchup_relational import catch_up
from daily_pipeline import run_day
from ingest import DATASETS, FVG_PROVINCES

log = logging.getLogger("server_worker")

ENV = "FUEL_PRICES_"
STATUS_FILE = "server_status.json"
LOCK_NAME = "fuel_prices_worker"
FAILED_STATUSES = frozenset({"error", "invalid", "stale"})


class WorkerStopped(Exception):
    """A stop (SIGTERM, SIGINT) was requested during a wait."""


@dataclass(frozen=True)
class Settings:
    """What the worker loads and when."""

    db: str | None
    schema: str
    provinces: frozenset[str] | None
    data_dir: Path = DATA_DIR
    history_from: dt.date = dt.date(2015, 1, 1)
    daily_at: dt.time = dt.time(9, 0)
    wait_minutes: float = 90
    poll_minutes: float = 5
    retry_minutes: float = 60
    jobs: int = 2
    road_map: bool = True

    @property
    def flags_dir(self) -> Path:
        """Station flags folder: data/flags."""
        return self.data_dir / "flags"


@dataclass
class UpdateResult:
    """Outcome of one update, as written to the status file."""

    started: str
    ok: bool = True
    day: str | None = None
    steps: dict[str, str] = field(default_factory=dict)

    def fail(self, step: str, message: str) -> None:
        """Record a failed step."""
        self.ok = False
        self.steps[step] = message


def _now() -> dt.datetime:
    return dt.datetime.now(ROME)


def _stamp(when: dt.datetime | None = None) -> str:
    return (when or _now()).isoformat(timespec="seconds")


# ---------------------------------------------------------------- schedule and status


def next_run(now: dt.datetime, at: dt.time) -> dt.datetime:
    """The first `at` (Rome wall-clock time) strictly after `now`."""
    local = now.astimezone(ROME)
    candidate = dt.datetime.combine(local.date(), at, tzinfo=ROME)
    if candidate <= local:
        candidate = dt.datetime.combine(local.date() + dt.timedelta(days=1), at, tzinfo=ROME)
    return candidate


def read_status(data_dir: Path) -> dict:
    """The status file, or {} if missing."""
    path = data_dir / STATUS_FILE
    return json.loads(path.read_text()) if path.exists() else {}


def write_status(data_dir: Path, **changes: object) -> dict:
    """Merge `changes` into the status file (atomic write) and return it."""
    status = read_status(data_dir) | changes
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = data_dir / (STATUS_FILE + ".part")
    tmp.write_text(json.dumps(status, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(data_dir / STATUS_FILE)
    return status


def healthy(status: dict, now: dt.datetime, max_age: dt.timedelta) -> tuple[bool, str]:
    """(healthy, reason): busy, or an update succeeded within `max_age` (or the worker
    started or finished its bootstrap within it and has not succeeded yet)."""
    if not status:
        return False, "no status file: the worker has not started"
    phase = status.get("phase")
    if phase in ("bootstrapping", "updating"):
        return True, f"{phase} since {status.get('phase_since')}"
    since = status.get("last_success") or status.get("bootstrap_finished") or status.get("worker_started")
    if since is None:
        return False, f"phase {phase}, no update yet"
    age = now - dt.datetime.fromisoformat(since)
    if age <= max_age:
        return True, f"phase {phase}, last success {status.get('last_success') or 'none yet'}"
    last = status.get("last_update", {})
    return False, (f"no successful update since {since} ({age.total_seconds() / 3600:.0f} h); "
                   f"last update: {last.get('steps')}")


# ---------------------------------------------------------------- database


def wait_for_db(settings: Settings, minutes: float = 5, sleep=time.sleep) -> None:
    """Return once the database accepts connections; raise after `minutes`."""
    deadline = time.monotonic() + minutes * 60
    while True:
        try:
            connect(settings.db).close()
            return
        except psycopg.OperationalError as e:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"database not reachable after {minutes:.0f} minutes: {e}") from e
            log.info("database not reachable yet (%s): retrying in 5 s", str(e).strip().splitlines()[0])
            sleep(5)


def acquire_lock(settings: Settings) -> psycopg.Connection:
    """Hold the worker lock of the schema; it is released when the returned connection closes."""
    conn = connect(settings.db)
    got = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))",
                       (f"{LOCK_NAME}:{settings.schema}",)).fetchone()[0]
    if not got:
        conn.close()
        raise RuntimeError(f"another worker is already running on schema {settings.schema}")
    return conn


def day_loaded(settings: Settings, day: dt.date) -> bool:
    """True if `day` is in the schema's daily_detail."""
    with connect(settings.db) as conn:
        if not schema_exists(conn, settings.schema):
            return False
        query = sql.SQL("SELECT 1 FROM {}.daily_detail WHERE extraction_date = %s").format(
            sql.Identifier(settings.schema))
        return conn.execute(query, (day,)).fetchone() is not None


# ---------------------------------------------------------------- steps


def bootstrap(settings: Settings) -> bool:
    """Load the history into a new schema; return False if the schema already existed.

    Raise WorkerStopped if the load was stopped (it resumes on the next start).
    """
    with connect(settings.db) as conn:
        if schema_exists(conn, settings.schema):
            log.info("schema %s exists: no bootstrap", settings.schema)
            return False
    log.info("schema %s missing: loading the history from %s", settings.schema, settings.history_from)
    write_status(settings.data_dir, phase="bootstrapping", phase_since=_stamp(),
                 bootstrap_from=settings.history_from.isoformat())
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:  # the backfill installs its own handlers: a stop ends it after the current quarter
        rows = backfill(settings.provinces, settings.db, settings.schema, settings.data_dir,
                        settings.flags_dir, settings.history_from, _now().date(), settings.jobs)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    if rows is None:
        write_status(settings.data_dir, phase="stopped", phase_since=_stamp())
        raise WorkerStopped("bootstrap stopped: it resumes on the next start")
    write_status(settings.data_dir, phase="waiting", phase_since=_stamp(),
                 bootstrap_finished=_stamp(), bootstrap_rows=rows)
    return True


def fetch_live(settings: Settings, wait: bool, sleep=time.sleep) -> list[fetch_mimit.FetchResult]:
    """Fetch the live files; with `wait`, poll until yesterday's are published."""
    if wait and settings.wait_minutes > 0:
        return fetch_mimit.wait_for_new(list(DATASETS), settings.data_dir, settings.wait_minutes,
                                        settings.poll_minutes, sleep=sleep)
    return fetch_mimit.fetch_all(DATASETS, settings.data_dir, sleep=sleep)


def update(settings: Settings, wait: bool = False, sleep=time.sleep) -> UpdateResult:
    """One update: catch-up, live files, latest day. Every step runs even if one fails."""
    result = UpdateResult(started=_stamp())
    try:
        loaded = catch_up(settings.provinces, settings.db, settings.schema, settings.data_dir,
                          settings.flags_dir)
        result.steps["catch_up"] = f"loaded {', '.join(loaded)}" if loaded else "nothing to load"
    except WorkerStopped:
        raise
    except Exception as e:  # noqa: BLE001 - logged and reported; the day must still be loaded
        log.exception("catch-up failed")
        result.fail("catch_up", f"error: {e}")

    try:
        results = fetch_live(settings, wait, sleep)
    except WorkerStopped:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("fetching the live files failed")
        result.fail("fetch", f"error: {e}")
        return result
    result.steps["fetch"] = "; ".join(f"{r.dataset} {r.status} {r.extraction_date or ''}".strip()
                                      for r in results)
    prices = next(r for r in results if r.dataset == PRICES)
    if prices.path is None or prices.extraction_date is None:
        result.fail("day", f"no usable live price file ({prices.status}: {prices.detail})")
        return result
    day = dt.date.fromisoformat(prices.extraction_date)
    result.day = day.isoformat()

    if all(r.status == "unchanged" for r in results) and day_loaded(settings, day):
        result.steps["day"] = f"{day} already loaded"
    else:
        try:
            run_day(day, settings.provinces, settings.data_dir, settings.flags_dir,
                    db=settings.db, schema=settings.schema)
            result.steps["day"] = f"{day} loaded"
        except Exception as e:  # noqa: BLE001
            log.exception("loading %s failed", day)
            result.fail("day", f"{day}: error: {e}")

    yesterday = _now().date() - dt.timedelta(days=1)
    if day < yesterday:
        result.fail("fetch", result.steps["fetch"] + f"; yesterday ({yesterday}) not published yet")
    elif any(r.status in FAILED_STATUSES for r in results):
        result.fail("fetch", result.steps["fetch"])
    return result


def record(settings: Settings, result: UpdateResult) -> None:
    """Write an update's outcome to the status file and the log."""
    changes: dict[str, object] = {"phase": "waiting", "phase_since": _stamp(), "last_update": vars(result)}
    if result.ok:
        changes["last_success"] = _stamp()
    write_status(settings.data_dir, **changes)
    (log.info if result.ok else log.error)("update %s: %s", "done" if result.ok else "FAILED",
                                           "; ".join(f"{k}: {v}" for k, v in result.steps.items()))


def ensure_road_map(settings: Settings) -> bool:
    """Download the FVG road network of /api/optimal unless it is there; True if it is now.

    Never raises: the prices do not depend on it.
    """
    try:
        import optimal_station

        path = settings.data_dir / "osm" / optimal_station.GRAPH_PATH.name
        if path.exists():
            return True
        if not settings.road_map:
            return False
        if settings.provinces != frozenset(FVG_PROVINCES):
            log.info("road network: only for the FVG provinces, not downloaded")
            return False
        log.info("road network: downloading %s from OpenStreetMap (about 10 minutes)", path)
        optimal_station.download_graph(path)
        log.info("road network: %s ready; restart the api service to share it between its workers", path)
        return True
    except Exception:  # noqa: BLE001 - network, Overpass, disk: retried on the next start
        log.exception("road network: download failed, retried on the next start")
        return False


# ---------------------------------------------------------------- commands


def run(settings: Settings) -> None:
    """The server loop: bootstrap if needed, update now, then daily (retrying failures)."""
    stop = threading.Event()

    def request_stop(signum: int, frame: object) -> None:
        log.info("stop requested: leaving after the current step")
        stop.set()

    def sleep(seconds: float) -> None:  # for the waits inside an update
        if stop.wait(seconds):
            raise WorkerStopped("stopped while waiting")

    write_status(settings.data_dir, phase="starting", phase_since=_stamp(), worker_started=_stamp())
    wait_for_db(settings)
    lock = acquire_lock(settings)
    threading.Thread(target=ensure_road_map, args=(settings,), name="road-map", daemon=True).start()
    try:
        try:
            bootstrap(settings)
        except WorkerStopped as e:
            log.info("%s", e)
            return
        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        wait = False  # at start: load the latest day at once, published or not
        while not stop.is_set():
            write_status(settings.data_dir, phase="updating", phase_since=_stamp())
            try:
                result = update(settings, wait, sleep)
            except WorkerStopped:
                break
            record(settings, result)
            now = _now()
            scheduled = next_run(now, settings.daily_at)
            retry = now + dt.timedelta(minutes=settings.retry_minutes)
            upcoming = scheduled if result.ok or retry >= scheduled else retry
            wait = upcoming == scheduled  # only the scheduled update waits for the new day
            write_status(settings.data_dir, next_update=_stamp(upcoming))
            log.info("next update at %s%s", upcoming.strftime("%Y-%m-%d %H:%M %Z"),
                     "" if wait else " (retry)")
            stop.wait(max(0.0, (upcoming - _now()).total_seconds()))
    finally:
        lock.close()
        write_status(settings.data_dir, phase="stopped", phase_since=_stamp())
        log.info("worker stopped")


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(ENV + name) or default


def settings_from_args(argv: list[str] | None = None) -> tuple[str, Settings, argparse.Namespace]:
    """Parse the command line, with defaults from the FUEL_PRICES_* environment variables."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["run", "bootstrap", "update", "health"])
    parser.add_argument("--db", default=_env("DATABASE_URL"), metavar="URL")
    parser.add_argument("--schema", default=_env("SCHEMA"))
    parser.add_argument("--provinces", nargs="+", metavar="CODE",
                        default=(_env("PROVINCES") or " ".join(FVG_PROVINCES)).split(),
                        help="province codes, or ALL for the whole of Italy")
    parser.add_argument("--history-from", type=dt.date.fromisoformat,
                        default=dt.date.fromisoformat(_env("HISTORY_FROM", "2015-01-01")))
    parser.add_argument("--daily-at", type=dt.time.fromisoformat,
                        default=dt.time.fromisoformat(_env("DAILY_AT", "09:00")))
    parser.add_argument("--wait-minutes", type=float, default=float(_env("WAIT_MINUTES", "90")))
    parser.add_argument("--retry-minutes", type=float, default=float(_env("RETRY_MINUTES", "60")))
    parser.add_argument("--jobs", type=int, default=int(_env("JOBS", "2")))
    parser.add_argument("--data-dir", type=Path, default=Path(_env("DATA_DIR", str(DATA_DIR))))
    parser.add_argument("--max-age-hours", type=float, default=26,
                        help="health: longest time without a successful update")
    parser.add_argument("--wait", action="store_true", help="update: wait for yesterday's files")
    parser.add_argument("--no-road-map", dest="road_map", action="store_false",
                        default=_env("ROAD_MAP", "1") != "0",
                        help="run: do not download the road network of /api/optimal")
    args = parser.parse_args(argv)
    codes = [p.strip().upper() for p in args.provinces]
    provinces = None if codes == ["ALL"] else frozenset(codes)
    settings = Settings(args.db, args.schema or schema_name(provinces), provinces, args.data_dir,
                        args.history_from, args.daily_at, args.wait_minutes,
                        retry_minutes=args.retry_minutes, jobs=args.jobs, road_map=args.road_map)
    return args.command, settings, args


def main() -> None:
    """Command-line entry point."""
    command, settings, args = settings_from_args()
    if command == "health":
        ok, reason = healthy(read_status(settings.data_dir), _now(), dt.timedelta(hours=args.max_age_hours))
        print(("healthy: " if ok else "UNHEALTHY: ") + reason)
        sys.exit(0 if ok else 1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    try:
        if command == "run":
            run(settings)
        elif command == "bootstrap":
            wait_for_db(settings)
            with acquire_lock(settings):
                bootstrap(settings)
        else:
            with acquire_lock(settings):
                result = update(settings, wait=args.wait)
                record(settings, result)
            sys.exit(0 if result.ok else 1)
    except (RuntimeError, OSError, ValueError, psycopg.Error, WorkerStopped) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
