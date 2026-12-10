"""Build a compact, multi-year price history for a region from MIMIT's quarterly archives.

The daily files have been archived by quarter since 2015
(https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-archivio-prezzi).
A quarter's archive is ~50 MB of prices and ~100 MB of station registries for
all of Italy. For a long history only a small part is needed, so instead of
saving every daily file (as src/ingest.py does) this script keeps, per quarter:

- data/history/stations-YYYYQN-<PROV_...>.tsv: the registry of the region's
  stations on the first day of the quarter (only the first file of the
  registry archive is read, so it is a short download);
- data/history/prices-YYYYQN-<PROV_...>.tsv.gz: every day's prices of the
  region's stations for the standard products, petrol (`Benzina`) and diesel
  (`Gasolio`), one row per day, station, fuel and service mode.

Prices are matched to the region by station ID: the IDs of every quarter's
registry are read first, so a station that opened mid-quarter is still kept
if it appears in a later quarter's registry.

The old files differ from today's: no "Estrazione del" first line before
2026, ';' as delimiter until 2026-02-10 ('|' after), other header names and
dates as DD/MM/YYYY. This script reads all of them; the day of a file is
taken from its name (prezzo_alle_8-YYYYMMDD.csv).

Simpler than src/build_fuel_db.py, which builds the team's full database: no
QC report, and MIMIT's correction files for a few days (21-23 December 2022,
11 January 2025, ...) are not applied. For long-run medians of petrol and
diesel this does not matter; for day-level work use build_fuel_db.py.

Usage:
    python src/ingest_history.py                        # FVG, 2015 Q1 to the last finished quarter
    python src/ingest_history.py --from 2015Q1 --to 2026Q3
    python src/ingest_history.py --provinces TS GO --workers 2

In a notebook:
    from ingest_history import load_history
    prices, stations = load_history()
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import re
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from ingest import ARCHIVE_URL, DATA_DIR, FVG_PROVINCES, HEADERS, TIMEOUT, _quarter, today_rome
try:
    from ingest import parse_quarter as _parse_quarter
except ImportError:  # older ingest.py, before parse_quarter was made public
    from ingest import _parse_quarter

HISTORY_DIR = DATA_DIR / "history"
FUELS = ("Benzina", "Gasolio")  # standard products, sold everywhere and every year
FIRST_QUARTER = (2015, 1)  # the archive starts in 2015
STATION_COLUMNS = ["station_id", "brand", "station_type", "station_name", "address",
                   "municipality", "province", "latitude", "longitude"]
PRICE_COLUMNS = ["day", "station_id", "fuel_name", "self_service", "price", "reported_at"]
MEMBER_DAY = re.compile(r"-(\d{8})\.csv$")


def _quarters(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    out, (y, q) = [], start
    while (y, q) <= end:
        out.append((y, q))
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def _suffix(provinces) -> str:
    return "-" + "_".join(sorted(provinces))


def _stream_members(dataset: str, year: int, quarter: int):
    """Yield (day, text lines) for each daily file of a quarterly archive, streamed once."""
    url = ARCHIVE_URL.format(dataset=dataset, year=year, quarter=quarter)
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT) as r:
        r.raise_for_status()
        r.raw.decode_content = True
        with tarfile.open(fileobj=r.raw, mode="r|gz") as tar:
            for member in tar:
                m = MEMBER_DAY.search(member.name)
                if not member.isfile() or not m:
                    continue
                day = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
                # A day is a few MB: read it whole (a streamed tar member cannot be wrapped as text)
                yield day, tar.extractfile(member).read().decode("latin-1").splitlines()


def _rows(text):
    """Split a raw daily file into rows, skipping the preamble and the header."""
    delim = None
    for line in text:
        line = line.rstrip("\r\n")
        if delim is None:
            if line.lower().replace(" ", "").startswith("idimpianto"):
                delim = "|" if "|" in line else ";"
            continue
        if line.strip():
            yield line.split(delim)


def _station_row(fields: list[str]) -> list[str] | None:
    """Registry row -> STATION_COLUMNS. Counts the last fields from the end, so a ';'
    inside a name or address only blurs the name, not the place."""
    if len(fields) < 10:
        return None
    name_address = fields[4:-4]
    address = name_address[-1] if len(name_address) > 1 else ""
    name = ";".join(name_address[:-1]) if len(name_address) > 1 else name_address[0]
    return [fields[0].strip(), fields[2].strip(), fields[3].strip(), name.strip(), address.strip(),
            fields[-4].strip(), fields[-3].strip().upper(), fields[-2].strip(), fields[-1].strip()]


def fetch_stations(year: int, quarter: int, provinces=FVG_PROVINCES, out_dir: Path = HISTORY_DIR) -> Path:
    """Save the region's registry on the quarter's first archived day (reads one file only)."""
    provinces = {p.upper() for p in provinces}
    dest = out_dir / f"stations-{year}Q{quarter}{_suffix(provinces)}.tsv"
    if dest.exists():
        return dest
    for day, text in _stream_members("anagrafica_impianti_attivi", year, quarter):
        rows = [r for r in map(_station_row, _rows(text)) if r and r[6] in provinces]
        break  # the first day is enough; closing the stream stops the download
    else:
        raise RuntimeError(f"No registry file in the {year} Q{quarter} archive")
    tmp = dest.with_suffix(".part")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["registry_day"] + STATION_COLUMNS)
        w.writerows([day.isoformat()] + r for r in rows)
    tmp.replace(dest)
    return dest


def _iso_time(value: str) -> str:
    """'21/12/2014 15:01:56' or '2026-07-01 08:00:00' -> ISO 'YYYY-MM-DD HH:MM:SS' ('' if unreadable)."""
    value = value.strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return dt.datetime.strptime(value, fmt).isoformat(sep=" ")
        except ValueError:
            pass
    return ""


def fetch_prices(year: int, quarter: int, station_ids: set[str], provinces=FVG_PROVINCES,
                 out_dir: Path = HISTORY_DIR) -> Path:
    """Stream a quarter's price archive once and keep the region's petrol and diesel prices."""
    provinces = {p.upper() for p in provinces}  # as fetch_stations: the same file names for "ts" and "TS"
    dest = out_dir / f"prices-{year}Q{quarter}{_suffix(provinces)}.tsv.gz"
    if dest.exists():
        return dest
    tmp = dest.with_suffix(".part")
    days = 0
    with gzip.open(tmp, "wt", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(PRICE_COLUMNS)
        for day, text in _stream_members("prezzo_alle_8", year, quarter):
            days += 1
            for fields in _rows(text):
                if len(fields) >= 5 and fields[0].strip() in station_ids and fields[1].strip() in FUELS:
                    w.writerow([day.isoformat(), fields[0].strip(), fields[1].strip(), fields[3].strip(),
                                fields[2].strip().replace(",", "."), _iso_time(fields[4])])
    if days == 0:
        tmp.unlink()
        raise RuntimeError(f"No price file in the {year} Q{quarter} archive")
    tmp.replace(dest)
    return dest


def _retry(fn, *args, tries: int = 3):
    for attempt in range(1, tries + 1):
        try:
            return fn(*args)
        except (requests.RequestException, tarfile.TarError, EOFError, OSError) as e:
            if attempt == tries:
                raise
            print(f"  retry {attempt} after error: {e}")
            time.sleep(10 * attempt)


def build_history(start=FIRST_QUARTER, end=None, provinces=FVG_PROVINCES,
                  out_dir: Path | str = HISTORY_DIR, workers: int = 3) -> None:
    """Download registries, then prices, for every quarter from `start` to `end`
    (default: the last finished quarter). Quarters already saved are skipped."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if end is None:
        y, q = _quarter(today_rome())
        end = (y - 1, 4) if q == 1 else (y, q - 1)
    quarters = _quarters(tuple(start), tuple(end))
    print(f"{len(quarters)} quarters, {quarters[0][0]} Q{quarters[0][1]} to {quarters[-1][0]} Q{quarters[-1][1]}")

    ids: set[str] = set()
    for y, q in quarters:
        path = _retry(fetch_stations, y, q, provinces, out_dir)
        with open(path, encoding="utf-8") as f:
            ids |= {row["station_id"] for row in csv.DictReader(f, delimiter="\t")}
        print(f"  stations {y} Q{q}: {len(ids)} station IDs so far", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(_retry, fetch_prices, y, q, ids, provinces, out_dir): (y, q) for y, q in quarters}
        for job in as_completed(jobs):
            y, q = jobs[job]
            try:
                print(f"  prices {y} Q{q}: saved {job.result().name}", flush=True)
            except Exception as e:  # keep the other quarters going; rerun to fill the gap
                print(f"  prices {y} Q{q}: FAILED ({e}); run again to retry", flush=True)


def load_history(provinces=FVG_PROVINCES, out_dir: Path | str = HISTORY_DIR):
    """Load every saved quarter. Returns (prices, stations) DataFrames.

    prices: day, station_id, fuel_name, self_service, price, reported_at (one row per
    day, station, fuel, mode). stations: the latest registry entry of each station
    (with first_seen / last_seen registry days).
    """
    import pandas as pd

    provinces = {p.upper() for p in provinces}  # the files are named with upper-case codes
    out_dir, sfx = Path(out_dir), _suffix(provinces)
    price_files = sorted(out_dir.glob(f"prices-*{sfx}.tsv.gz"))
    station_files = sorted(out_dir.glob(f"stations-*{sfx}.tsv"))
    if not price_files:
        raise FileNotFoundError(f"No history in {out_dir}: run python src/ingest_history.py")
    prices = pd.concat(
        (pd.read_csv(f, sep="\t", dtype={"station_id": "int32", "self_service": "int8", "price": "float32",
                                         "fuel_name": "category", "day": str, "reported_at": str})
         for f in price_files), ignore_index=True)
    prices["day"] = pd.to_datetime(prices["day"])
    prices["reported_at"] = pd.to_datetime(prices["reported_at"], errors="coerce")
    # A day can be listed twice (a stub, then a full copy) and a key twice in a day: keep the
    # most recently reported price, as src/build_fuel_db.py does
    prices = (prices.sort_values("reported_at", kind="stable", na_position="first")
              .drop_duplicates(["day", "station_id", "fuel_name", "self_service"], keep="last")
              .sort_values(["day", "station_id"], kind="stable", ignore_index=True))

    reg = pd.concat((pd.read_csv(f, sep="\t", dtype=str, keep_default_na=False) for f in station_files),
                    ignore_index=True)
    reg["station_id"] = reg["station_id"].astype("int32")
    reg["latitude"] = pd.to_numeric(reg["latitude"].str.replace(",", "."), errors="coerce")
    reg["longitude"] = pd.to_numeric(reg["longitude"].str.replace(",", "."), errors="coerce")
    reg = reg.sort_values("registry_day")
    seen = reg.groupby("station_id")["registry_day"].agg(first_seen="min", last_seen="max")
    stations = reg.drop_duplicates("station_id", keep="last").set_index("station_id").join(seen)
    return prices, stations


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="start", type=_parse_quarter, default=FIRST_QUARTER, metavar="YYYYQN",
                        help="first quarter (default 2015Q1, the start of the archive)")
    parser.add_argument("--to", dest="end", type=_parse_quarter, default=None, metavar="YYYYQN",
                        help="last quarter (default: the last finished one)")
    parser.add_argument("--provinces", nargs="+", default=list(FVG_PROVINCES), metavar="CODE",
                        help=f"province codes (default FVG: {' '.join(FVG_PROVINCES)})")
    parser.add_argument("--out-dir", type=Path, default=HISTORY_DIR)
    parser.add_argument("--workers", type=int, default=3, help="quarters downloaded at the same time")
    args = parser.parse_args()
    build_history(args.start, args.end, args.provinces, args.out_dir, args.workers)


if __name__ == "__main__":
    main()
