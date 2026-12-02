"""Download MIMIT fuel price data (prezzo_alle_8.csv, anagrafica_impianti_attivi.csv).

Source: https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti
Column definitions are in docs/fuel_prices_metadata.md.

`date` is the publication date of the daily files, i.e. the date in the archive
file names (prezzo_alle_8-YYYYMMDD.csv). Files are published every morning
around 08:45 Rome time.

- today (default): downloaded from the live "latest" URLs.
- past dates: extracted from the quarterly .tar.gz archive
  (https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-archivio-prezzi).
  The current quarter is only archived once it ends, so earlier days of the
  current quarter are not available.

Files are saved unchanged as data/<dataset>-YYYYMMDD.csv.
Note: files before 2026-02-10 use ';' as delimiter instead of '|'.

With --provinces (or --fvg for GO PN TS UD) only the rows of stations in those
provinces are kept, saved as data/<dataset>-YYYYMMDD-<PROV_PROV...>.csv. The
source only publishes national files, so the full file is still streamed, but
only the filtered rows are written. Prices have no province column: they are
filtered on the station IDs of the filtered anagrafica for the same date, which
is downloaded too if needed.

Usage:
    python src/ingest.py                      # today
    python src/ingest.py --date 2026-09-24
    python src/ingest.py --date 2026-09-24 --datasets prezzo_alle_8
    python src/ingest.py --fvg                # only GO, PN, TS, UD stations
    python src/ingest.py --provinces TS UD
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import tarfile
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

DATASETS = ("prezzo_alle_8", "anagrafica_impianti_attivi")
LATEST_URL = "https://www.mimit.gov.it/images/exportCSV/{dataset}.csv"
ARCHIVE_URL = "https://opendatacarburanti.mise.gov.it/categorized/{dataset}/{year}/{year}_{quarter}_tr.tar.gz"
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
ROME = ZoneInfo("Europe/Rome")
HEADERS = {"User-Agent": "Mozilla/5.0 (fuel-prices-ingest)"}
TIMEOUT = 60
FVG_PROVINCES = ("GO", "PN", "TS", "UD")


def _filter_lines(chunks, keep):
    """Yield the preamble and header lines unchanged, then only the data lines
    for which keep(fields) is true. Works on bytes so the output is unchanged."""
    buf = b""
    header_seen = False
    delim = None

    def handle(line: bytes):
        nonlocal header_seen, delim
        text = line.rstrip(b"\r\n").decode("latin-1")
        if not header_seen:
            if text.lower().startswith("idimpianto"):
                header_seen = True
                delim = "|" if "|" in text else ";"
            return line
        if text and keep(text.split(delim)):
            return line
        return None

    for chunk in chunks:
        buf += chunk
        *lines, buf = buf.split(b"\n")
        for line in lines:
            out = handle(line + b"\n")
            if out is not None:
                yield out
    if buf:
        out = handle(buf)
        if out is not None:
            yield out


def _province_filter(provinces: set[str]):
    # Provincia is 3rd from last (before Latitudine, Longitudine): counting from
    # the end stays correct even if a name or address contains the delimiter.
    return lambda fields: len(fields) >= 3 and fields[-3].strip().upper() in provinces


def _station_filter(station_ids: set[str]):
    return lambda fields: fields[0].strip() in station_ids


def _read_station_ids(anagrafica: Path) -> set[str]:
    ids = set()
    lines = iter(anagrafica.read_bytes().decode("latin-1").splitlines())
    for line in lines:
        if line.lower().startswith("idimpianto"):
            delim = "|" if "|" in line else ";"
            break
    for line in lines:
        if line.strip():
            ids.add(line.split(delim, 1)[0].strip())
    return ids


def today_rome() -> dt.date:
    return dt.datetime.now(ROME).date()


def _write_atomic(dest: Path, chunks) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as f:
        for chunk in chunks:
            f.write(chunk)
    tmp.replace(dest)


def _download_latest(dataset: str, date: dt.date, dest: Path, keep=None) -> None:
    url = LATEST_URL.format(dataset=dataset)
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT) as r:
        r.raise_for_status()
        last_modified = r.headers.get("Last-Modified")
        if last_modified:
            published = email.utils.parsedate_to_datetime(last_modified).astimezone(ROME).date()
            if published != date:
                raise RuntimeError(
                    f"Latest {dataset}.csv was published on {published}, not {date} "
                    "(today's file appears around 08:45 Rome time)."
                )
        chunks = r.iter_content(chunk_size=1 << 20)
        _write_atomic(dest, chunks if keep is None else _filter_lines(chunks, keep))


def _download_from_archive(dataset: str, date: dt.date, dest: Path, keep=None) -> None:
    quarter = (date.month - 1) // 3 + 1
    url = ARCHIVE_URL.format(dataset=dataset, year=date.year, quarter=quarter)
    member_name = f"{dataset}-{date:%Y%m%d}.csv"
    print(f"  streaming {url} (large file, may take a while)")
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT) as r:
        if r.status_code == 404:
            raise RuntimeError(
                f"No archive for {date.year} Q{quarter} yet: quarters are archived after they end."
            )
        r.raise_for_status()
        r.raw.decode_content = True
        # Stream through the tarball and stop at the wanted member; no need to save it.
        with tarfile.open(fileobj=r.raw, mode="r|gz") as tar:
            for member in tar:
                if Path(member.name).name == member_name:
                    f = tar.extractfile(member)
                    chunks = iter(lambda: f.read(1 << 20), b"")
                    _write_atomic(dest, chunks if keep is None else _filter_lines(chunks, keep))
                    return
    raise RuntimeError(f"{member_name} not found in {url} (no data published that day?)")


def download(
    date: dt.date | str | None = None,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    overwrite: bool = False,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    """Download the given datasets for `date` (default: today) into `data_dir`.

    If `provinces` is given (e.g. FVG_PROVINCES), keep only the stations in
    those provinces. Returns the paths of the saved files.
    """
    if date is None:
        date = today_rome()
    elif isinstance(date, str):
        date = dt.date.fromisoformat(date)
    if date > today_rome():
        raise ValueError(f"{date} is in the future.")

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    for dataset in datasets:
        if dataset not in DATASETS:
            raise ValueError(f"Unknown dataset {dataset!r}; choose from {DATASETS}")

    suffix = ""
    prov_set: set[str] = set()
    if provinces:
        prov_set = {p.strip().upper() for p in provinces}
        suffix = "-" + "_".join(sorted(prov_set))

    def fetch(dataset: str, keep=None) -> Path:
        dest = data_dir / f"{dataset}-{date:%Y%m%d}{suffix}.csv"
        if dest.exists() and not overwrite:
            print(f"{dest} already exists, skipping")
        else:
            where = f" (provinces {', '.join(sorted(prov_set))})" if prov_set else ""
            print(f"Downloading {dataset} for {date}{where}")
            if date == today_rome():
                _download_latest(dataset, date, dest, keep)
            else:
                _download_from_archive(dataset, date, dest, keep)
            print(f"  saved {dest}")
        return dest

    paths: dict[str, Path] = {}
    if prov_set:
        # The registry is needed first: it gives the station IDs used to filter prices.
        paths["anagrafica_impianti_attivi"] = fetch(
            "anagrafica_impianti_attivi", _province_filter(prov_set))
        if "prezzo_alle_8" in datasets:
            ids = _read_station_ids(paths["anagrafica_impianti_attivi"])
            print(f"  {len(ids)} stations in {', '.join(sorted(prov_set))}")
            paths["prezzo_alle_8"] = fetch("prezzo_alle_8", _station_filter(ids))
    else:
        for dataset in datasets:
            paths[dataset] = fetch(dataset)
    return [paths[d] for d in datasets]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="publication date YYYY-MM-DD (default: today, Rome time)")
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, default=list(DATASETS))
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--overwrite", action="store_true", help="re-download existing files")
    prov = parser.add_mutually_exclusive_group()
    prov.add_argument("--provinces", nargs="+", metavar="CODE",
                      help="keep only stations in these provinces (two-letter codes, e.g. TS UD)")
    prov.add_argument("--fvg", action="store_const", dest="provinces", const=list(FVG_PROVINCES),
                      help=f"shorthand for --provinces {' '.join(FVG_PROVINCES)}")
    args = parser.parse_args()
    try:
        download(args.date, args.datasets, args.data_dir, args.overwrite, args.provinces)
    except (RuntimeError, ValueError, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
