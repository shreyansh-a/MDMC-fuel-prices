"""Fetch the live MIMIT files reliably: retries, freshness check, idempotent save, manifest.

First step of the ingestion: it only gets the national live files
(prezzo_alle_8.csv, anagrafica_impianti_attivi.csv) onto disk, unchanged, and
says what happened. Sanification and loading are done by the other scripts.

For every dataset it:

1. downloads the live URL, retrying connection errors, timeouts, HTTP 429 and
   5xx with exponential backoff (honouring Retry-After);
2. checks the file: "Estrazione del YYYY-MM-DD" first line, a header, some rows;
3. saves it as data/raw/live/<dataset>-YYYYMMDD.csv (the name src/build_fuel_db.py
   reads), YYYYMMDD being the extraction date. A day already on disk is not
   rewritten: if MIMIT republished it with different bytes, the new copy is
   kept next to it as <dataset>-YYYYMMDD.<sha256[:8]>.csv and a warning is logged;
4. appends one line per attempt to data/raw/live/manifest.jsonl (time, url,
   extraction date, bytes, rows, sha256, status).

Statuses: new, unchanged, revised (same day, different bytes), stale (the file
is more than --max-lag-days old), invalid (not saved), error (not reachable).

With --wait, the script polls every --poll-minutes, up to --wait minutes, until
every dataset has yesterday's extraction date: run it from cron shortly before the
usual publication time (~08:45 Rome time).

Exit code: 0 if every dataset is new or unchanged, 1 otherwise (cron can alert).

Usage (the output is a short plain-language summary; --verbose adds the technical log):
    python src/fetch_mimit.py                        # fetch both files now
    python src/fetch_mimit.py --wait 90              # wait up to 90 minutes for the new day
    python src/fetch_mimit.py --datasets prezzo_alle_8
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import requests

from ingest import DATA_DIR, DATASETS, HEADERS, LATEST_URL, PREAMBLE, ROME

log = logging.getLogger("fetch_mimit")

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 120
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MIN_ROWS = 100  # a national file has tens of thousands; fewer means a truncated download
OK_STATUSES = frozenset({"new", "unchanged"})
NAMES = {"prezzo_alle_8": "Prices", "anagrafica_impianti_attivi": "Station registry"}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")


class FetchError(RuntimeError):
    """A file could not be downloaded after the retries."""


@dataclass
class FetchResult:
    """What happened to one dataset in one attempt (one line of manifest.jsonl)."""

    dataset: str
    status: str
    fetched_at: str
    url: str
    extraction_date: str | None = None
    bytes: int | None = None
    rows: int | None = None
    sha256: str | None = None
    path: str | None = None
    detail: str | None = None


def live_dir(data_dir: Path) -> Path:
    """Folder of the live files and of the manifest."""
    return data_dir / "raw" / "live"


def _reason(error: Exception | None) -> str:
    """Short, plain description of a download failure."""
    if isinstance(error, requests.Timeout):
        return "timed out"
    if isinstance(error, requests.ConnectionError):
        return "connection dropped"
    return str(error)


def long_date(day: dt.date) -> str:
    """Date as '3 December 2026'."""
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def describe(r: FetchResult) -> str:
    """One plain-language line about the outcome of one dataset."""
    name = NAMES.get(r.dataset, r.dataset)
    day = long_date(dt.date.fromisoformat(r.extraction_date)) if r.extraction_date else ""
    rows = f" ({r.rows:,} rows)" if r.rows else ""
    return {
        "new": f"{name} of {day}: downloaded{rows}",
        "unchanged": f"{name} of {day}: already on disk, nothing to download",
        "revised": f"{name} of {day}: MIMIT republished them with different data; "
                   "the new copy was kept next to the first one",
        "stale": f"{name} of {day}: WARNING, old data ({r.detail})",
        "invalid": f"{name}: the downloaded file is not valid and was not saved ({r.detail})",
        "error": f"{name}: MIMIT cannot be reached, try again later ({r.detail})",
    }[r.status]


def summary(results: list[FetchResult]) -> str:
    """Plain-language report of a whole run."""
    lines = [describe(r) for r in results]
    days = {r.extraction_date for r in results if r.extraction_date}
    if len(days) > 1:
        lines.append("WARNING: the two files are of different days, wait and try again.")
    lines.append("All good." if all(r.status in OK_STATUSES for r in results)
                 else "Something needs checking (see above).")
    return "\n".join(lines)


def download(url: str, session: requests.Session | None = None, retries: int = 4,
             backoff: float = 2.0, sleep=time.sleep) -> bytes:
    """GET `url` and return the body, retrying transient failures.

    Retried: connection errors, timeouts, HTTP 429 and 5xx, truncated bodies.
    Other HTTP errors (404, 403...) are raised at once. Waits backoff * 2**n
    seconds between attempts, or the Retry-After of the server if it is longer.
    """
    session = session or requests.Session()
    last: Exception | None = None
    for attempt in range(retries + 1):
        wait = backoff * 2 ** attempt
        try:
            r = session.get(url, headers=HEADERS, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
            if r.status_code in RETRY_STATUS:
                retry_after = r.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = max(wait, float(retry_after))
                last = FetchError(f"HTTP {r.status_code}")
            else:
                r.raise_for_status()
                expected = r.headers.get("Content-Length")
                if expected and expected.isdigit() and len(r.content) != int(expected):
                    last = FetchError(f"truncated: {len(r.content)} of {expected} bytes")
                else:
                    return r.content
        except (requests.ConnectionError, requests.Timeout) as e:
            last = e
        if attempt < retries:
            log.warning("MIMIT is not answering (%s): retrying in %.0f seconds (%d of %d)",
                        _reason(last), wait, attempt + 1, retries)
            log.debug("%s: %r", url, last)
            sleep(wait)
    raise FetchError(f"{url}: {last} after {retries + 1} attempts")


def check(data: bytes) -> tuple[dt.date, int]:
    """Return (extraction date, data rows) of a live file, or raise ValueError."""
    lines = data.splitlines()
    m = PREAMBLE.fullmatch(lines[0].strip()) if lines else None
    if not m:
        raise ValueError(f"first line is not 'Estrazione del YYYY-MM-DD': {lines[:1]!r}")
    rows = len(lines) - 2  # preamble and header
    if rows < MIN_ROWS:
        raise ValueError(f"only {rows} data rows")
    return dt.date.fromisoformat(m.group(1).decode()), rows


def fetch_dataset(dataset: str, data_dir: Path, session: requests.Session | None = None,
                  max_lag_days: int = 2, retries: int = 4, sleep=time.sleep) -> FetchResult:
    """Download, check and save the live file of one dataset."""
    url = LATEST_URL.format(dataset=dataset)
    now = dt.datetime.now(ROME)
    result = FetchResult(dataset, "error", now.isoformat(timespec="seconds"), url)
    try:
        data = download(url, session, retries=retries, sleep=sleep)
    except (FetchError, requests.RequestException) as e:
        result.detail = str(e)
        return result
    result.bytes, result.sha256 = len(data), hashlib.sha256(data).hexdigest()
    try:
        day, result.rows = check(data)
    except ValueError as e:
        result.status, result.detail = "invalid", str(e)
        return result
    result.extraction_date = day.isoformat()

    folder = live_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{dataset}-{day:%Y%m%d}.csv"
    if not dest.exists():
        result.status = "new"
    elif hashlib.sha256(dest.read_bytes()).hexdigest() == result.sha256:
        result.status = "unchanged"
    else:
        result.status = "revised"
        dest = folder / f"{dataset}-{day:%Y%m%d}.{result.sha256[:8]}.csv"
        result.detail = "MIMIT republished the day with different bytes; kept next to the first copy"
    if result.status != "unchanged":
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(dest)  # atomic: a crash never leaves a half file under the final name
    result.path = str(dest.relative_to(data_dir))
    lag = (now.date() - day).days
    if lag > max_lag_days and result.status in OK_STATUSES:
        result.status = "stale"
        result.detail = f"extraction date is {lag} days old (max {max_lag_days})"
    return result


def append_manifest(data_dir: Path, results: list[FetchResult]) -> None:
    """Append the results to data/raw/live/manifest.jsonl."""
    folder = live_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "manifest.jsonl", "a", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")


def fetch_all(datasets: tuple[str, ...] | list[str], data_dir: Path, **kwargs) -> list[FetchResult]:
    """Fetch every dataset, log the outcome of each, record them in the manifest."""
    session = requests.Session()
    results = [fetch_dataset(ds, data_dir, session, **kwargs) for ds in datasets]
    append_manifest(data_dir, results)
    for r in results:
        log.debug("%s", r)
    return results


def wait_for_new(datasets: list[str], data_dir: Path, wait_minutes: float,
                 poll_minutes: float, sleep=time.sleep, **kwargs) -> list[FetchResult]:
    """Fetch every `poll_minutes` until every file is of yesterday, or `wait_minutes` pass.

    The file of day D is published the next morning, so after ~08:45 the latest
    extraction date is yesterday's.
    """
    deadline = time.monotonic() + wait_minutes * 60
    while True:
        expected = (dt.datetime.now(ROME).date() - dt.timedelta(days=1)).isoformat()
        results = fetch_all(datasets, data_dir, sleep=sleep, **kwargs)
        if all(r.extraction_date and r.extraction_date >= expected for r in results):
            return results
        if time.monotonic() >= deadline:
            log.warning("Yesterday's file is still not published: giving up after %.0f minutes",
                        wait_minutes)
            return results
        log.info("Yesterday's file is not published yet: trying again in %.0f minutes", poll_minutes)
        sleep(poll_minutes * 60)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, default=list(DATASETS))
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--max-lag-days", type=int, default=2,
                        help="days after which the extraction date is reported as stale")
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--wait", type=float, default=0, metavar="MINUTES",
                        help="keep polling up to this long until a new day is published")
    parser.add_argument("--poll-minutes", type=float, default=5)
    parser.add_argument("--verbose", action="store_true", help="show the technical log")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s" if args.verbose else "%(message)s")

    kwargs = dict(max_lag_days=args.max_lag_days, retries=args.retries)
    if args.wait > 0:
        results = wait_for_new(args.datasets, args.data_dir, args.wait, args.poll_minutes, **kwargs)
    else:
        results = fetch_all(args.datasets, args.data_dir, **kwargs)
    print(summary(results))
    sys.exit(0 if all(r.status in OK_STATUSES for r in results) else 1)


if __name__ == "__main__":
    main()
