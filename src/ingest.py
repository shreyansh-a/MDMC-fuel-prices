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

Usage:
    python src/ingest.py                      # today
    python src/ingest.py --date 2026-09-24
    python src/ingest.py --date 2026-09-24 --datasets prezzo_alle_8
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


def today_rome() -> dt.date:
    return dt.datetime.now(ROME).date()


def _write_atomic(dest: Path, chunks) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as f:
        for chunk in chunks:
            f.write(chunk)
    tmp.replace(dest)


def _download_latest(dataset: str, date: dt.date, dest: Path) -> None:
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
        _write_atomic(dest, r.iter_content(chunk_size=1 << 20))


def _download_from_archive(dataset: str, date: dt.date, dest: Path) -> None:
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
                    _write_atomic(dest, iter(lambda: f.read(1 << 20), b""))
                    return
    raise RuntimeError(f"{member_name} not found in {url} (no data published that day?)")


def download(
    date: dt.date | str | None = None,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    overwrite: bool = False,
) -> list[Path]:
    """Download the given datasets for `date` (default: today) into `data_dir`.

    Returns the paths of the saved files.
    """
    if date is None:
        date = today_rome()
    elif isinstance(date, str):
        date = dt.date.fromisoformat(date)
    if date > today_rome():
        raise ValueError(f"{date} is in the future.")

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    saved = []
    for dataset in datasets:
        if dataset not in DATASETS:
            raise ValueError(f"Unknown dataset {dataset!r}; choose from {DATASETS}")
        dest = data_dir / f"{dataset}-{date:%Y%m%d}.csv"
        if dest.exists() and not overwrite:
            print(f"{dest} already exists, skipping")
        else:
            print(f"Downloading {dataset} for {date}")
            if date == today_rome():
                _download_latest(dataset, date, dest)
            else:
                _download_from_archive(dataset, date, dest)
            print(f"  saved {dest}")
        saved.append(dest)
    return saved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="publication date YYYY-MM-DD (default: today, Rome time)")
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, default=list(DATASETS))
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--overwrite", action="store_true", help="re-download existing files")
    args = parser.parse_args()
    try:
        download(args.date, args.datasets, args.data_dir, args.overwrite)
    except (RuntimeError, ValueError, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
