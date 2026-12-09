"""Download MIMIT fuel price data (prezzo_alle_8.csv, anagrafica_impianti_attivi.csv).

Source: https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti
Column definitions are in docs/fuel_prices_metadata.md.

`date` is the extraction date: the date in the file's first line
("Estrazione del YYYY-MM-DD", prices in force at 08:00 that day) and in the
archive file names (prezzo_alle_8-YYYYMMDD.csv). The file for day D is
published the next morning around 08:45 Rome time.

- latest (default): downloaded from the live "latest" URLs and named by the
  extraction date in its first line.
- a given date: extracted from the quarterly .tar.gz archive
  (https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-archivio-prezzi).
  The current quarter is only archived once it ends, so for its days only the
  one in the live file (the latest) is available.
- a whole quarter (--quarter, download_quarter()): every day of a finished
  quarter, streaming each archive once instead of once per day.

Files are saved unchanged as data/<dataset>-YYYYMMDD.csv, YYYYMMDD being the
extraction date, so live and archived files of the same day have the same name.
Note: files before 2026-02-10 use ';' as delimiter instead of '|'.

With --provinces (or --fvg for GO PN TS UD) only the rows of stations in those
provinces are kept, saved as data/<dataset>-YYYYMMDD-<PROV_PROV...>.csv. The
source only publishes national files, so the full file is still streamed, but
only the filtered rows are written. Prices have no province column: they are
filtered on the station IDs of the filtered anagrafica for the same date, which
is downloaded too if needed.

Usage:
    python src/ingest.py                      # latest published files
    python src/ingest.py --date 2026-09-24
    python src/ingest.py --date 2026-09-24 --datasets prezzo_alle_8
    python src/ingest.py --fvg                # only GO, PN, TS, UD stations
    python src/ingest.py --provinces TS UD
    python src/ingest.py --quarter 2026Q3 --fvg   # every day of a finished quarter
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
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
PREAMBLE = re.compile(rb"Estrazione del (\d{4}-\d{2}-\d{2})")


class ArchiveMissing(RuntimeError):
    """The quarterly archive for a date is not published (yet)."""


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


def province_suffix(provinces) -> tuple[set[str], str]:
    """Return (province codes, file name suffix such as '-GO_PN_TS_UD'); empty without provinces."""
    prov_set = {p.strip().upper() for p in provinces} if provinces else set()
    return prov_set, "-" + "_".join(sorted(prov_set)) if prov_set else ""


def today_rome() -> dt.date:
    return dt.datetime.now(ROME).date()


def _quarter(date: dt.date) -> tuple[int, int]:
    return date.year, (date.month - 1) // 3 + 1


def _write(dest: Path, chunks) -> None:
    with open(dest, "wb") as f:
        for chunk in chunks:
            f.write(chunk)


def extraction_date(path: Path | str) -> dt.date:
    """Return the date in a raw file's first line ("Estrazione del YYYY-MM-DD")."""
    with open(path, "rb") as f:
        first = f.readline().strip()
    m = PREAMBLE.fullmatch(first)
    if not m:
        raise RuntimeError(f"{Path(path).name}: unexpected first line {first[:80]!r}")
    return dt.date.fromisoformat(m.group(1).decode())


def _download_latest(dataset: str, dest: Path, keep=None) -> None:
    url = LATEST_URL.format(dataset=dataset)
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT) as r:
        r.raise_for_status()
        chunks = r.iter_content(chunk_size=1 << 20)
        _write(dest, chunks if keep is None else _filter_lines(chunks, keep))


def _archive_members(dataset: str, year: int, quarter: int):
    """Stream a quarterly archive once, yielding (member file name, file object)."""
    url = ARCHIVE_URL.format(dataset=dataset, year=year, quarter=quarter)
    print(f"  streaming {url} (large file, may take a while)")
    with requests.get(url, headers=HEADERS, stream=True, timeout=TIMEOUT) as r:
        if r.status_code == 404:
            raise ArchiveMissing(
                f"No archive for {year} Q{quarter} yet: quarters are archived after they end."
            )
        r.raise_for_status()
        r.raw.decode_content = True
        with tarfile.open(fileobj=r.raw, mode="r|gz") as tar:
            for member in tar:
                if member.isfile():
                    yield Path(member.name).name, tar.extractfile(member)


def _download_from_archive(dataset: str, date: dt.date, dest: Path, keep=None) -> None:
    year, quarter = _quarter(date)
    member_name = f"{dataset}-{date:%Y%m%d}.csv"
    # Stop at the wanted member; no need to save the archive.
    for name, f in _archive_members(dataset, year, quarter):
        if name == member_name:
            chunks = iter(lambda: f.read(1 << 20), b"")
            _write(dest, chunks if keep is None else _filter_lines(chunks, keep))
            return
    url = ARCHIVE_URL.format(dataset=dataset, year=year, quarter=quarter)
    raise RuntimeError(f"{member_name} not found in {url} (no data published that day?)")


def download(
    date: dt.date | str | None = None,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    overwrite: bool = False,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    """Download the given datasets for extraction `date` into `data_dir`.

    `date` defaults to the latest published files (the live URLs). A given date
    comes from its quarter's archive, or from the live files if the quarter is
    not archived yet. If `provinces` is given (e.g. FVG_PROVINCES), keep only
    the stations in those provinces. Returns the paths of the saved files.
    """
    if isinstance(date, str):
        date = dt.date.fromisoformat(date)
    if date is not None and date >= today_rome():
        raise ValueError(f"No data for {date} yet: the file for a day is published the next morning.")

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    for dataset in datasets:
        if dataset not in DATASETS:
            raise ValueError(f"Unknown dataset {dataset!r}; choose from {DATASETS}")

    prov_set, suffix = province_suffix(provinces)

    def name(dataset: str, day: dt.date) -> Path:
        return data_dir / f"{dataset}-{day:%Y%m%d}{suffix}.csv"

    def fetch_into(dataset: str, tmp: Path, keep) -> None:
        """Write `date`'s file (latest if None) to tmp, from the archive if possible."""
        if date is not None and _quarter(date) < _quarter(today_rome()):
            try:
                return _download_from_archive(dataset, date, tmp, keep)
            except ArchiveMissing:
                print("  quarter not archived yet, trying the live file")
        _download_latest(dataset, tmp, keep)
        got = extraction_date(tmp)
        if date is not None and got < date:
            raise RuntimeError(
                f"The live {dataset}.csv is for {got}: {date} is not published yet "
                "(around 08:45 Rome time the next day)."
            )
        if date is not None and got > date:
            raise RuntimeError(
                f"The live {dataset}.csv is for {got}, not {date}; "
                f"{date} is only available from the archive once its quarter ends."
            )

    def fetch(dataset: str, keep=None) -> Path:
        nonlocal date
        if date is not None and name(dataset, date).exists() and not overwrite:
            print(f"{name(dataset, date)} already exists, skipping")
            return name(dataset, date)
        where = f" (provinces {', '.join(sorted(prov_set))})" if prov_set else ""
        print(f"Downloading {dataset} for {date or 'the latest date'}{where}")
        tmp = data_dir / f"{dataset}{suffix}.csv.part"
        try:
            fetch_into(dataset, tmp, keep)
            got = extraction_date(tmp)
            if date is not None and got != date:
                raise RuntimeError(f"{dataset} for {date}: the file says 'Estrazione del {got}'")
            # The live files of both datasets must be for the same day: fix it for the next one.
            date = got
            dest = name(dataset, date)
            if dest.exists() and not overwrite:
                print(f"  {dest} already exists, keeping it")
            else:
                tmp.replace(dest)
                print(f"  saved {dest}")
        finally:
            tmp.unlink(missing_ok=True)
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


def download_quarter(
    year: int,
    quarter: int,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    overwrite: bool = False,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    """Download every day of a finished quarter, streaming each archive only once.

    Saves the same files as download() for each day of the quarter
    (data/<dataset>-YYYYMMDD[-PROV_...].csv). Days missing from the archive are
    skipped. With `provinces`, prices of a day are filtered on the stations of
    that day's anagrafica, so the anagrafica archive is read too. A full pass
    leaves data/<dataset>-YYYYQN[-PROV_...].done; with it (or with every day's
    file) in `data_dir`, the archive is not downloaded again.
    Returns the paths of the files of the quarter, sorted.
    """
    if (year, quarter) >= _quarter(today_rome()):
        raise ValueError(f"{year} Q{quarter} is not archived yet: quarters are archived after they end.")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    datasets = list(datasets)
    for dataset in datasets:
        if dataset not in DATASETS:
            raise ValueError(f"Unknown dataset {dataset!r}; choose from {DATASETS}")
    prov_set, suffix = province_suffix(provinces)
    start = dt.date(year, 3 * quarter - 2, 1)
    end = dt.date(year + quarter // 4, 3 * quarter % 12 + 1, 1)
    days = [start + dt.timedelta(n) for n in range((end - start).days)]
    if prov_set and "anagrafica_impianti_attivi" not in datasets:
        datasets.insert(0, "anagrafica_impianti_attivi")  # gives the station IDs to filter prices
    datasets.sort(key=lambda d: d != "anagrafica_impianti_attivi")

    def name(dataset: str, day: dt.date) -> Path:
        return data_dir / f"{dataset}-{day:%Y%m%d}{suffix}.csv"

    saved = []
    for dataset in datasets:
        existing = [name(dataset, d) for d in days if name(dataset, d).exists()]
        done = data_dir / f"{dataset}-{year}Q{quarter}{suffix}.done"  # written after a full pass
        if (done.exists() or len(existing) == len(days)) and not overwrite:
            print(f"{dataset} {year} Q{quarter}: {len(existing)} files already in {data_dir}, skipping")
            saved += existing
            continue
        print(f"Downloading {dataset} for {year} Q{quarter}"
              + (f" (provinces {', '.join(sorted(prov_set))})" if prov_set else ""))
        prefix = f"{dataset}-"
        for member, f in _archive_members(dataset, year, quarter):
            if not (member.startswith(prefix) and member.endswith(".csv")):
                continue
            day = dt.datetime.strptime(member[len(prefix):-4], "%Y%m%d").date()
            dest = name(dataset, day)
            if dest.exists() and not overwrite:
                saved.append(dest)
                continue
            keep = None
            if prov_set and dataset == "anagrafica_impianti_attivi":
                keep = _province_filter(prov_set)
            elif prov_set:
                stations = name("anagrafica_impianti_attivi", day)
                if not stations.exists():
                    print(f"  {member}: no anagrafica for {day} to filter on, skipping")
                    continue
                keep = _station_filter(_read_station_ids(stations))
            tmp = data_dir / f"{dataset}{suffix}.csv.part"
            try:
                chunks = iter(lambda: f.read(1 << 20), b"")
                _write(tmp, chunks if keep is None else _filter_lines(chunks, keep))
                got = extraction_date(tmp)
                if got != day:
                    raise RuntimeError(f"{member}: the file says 'Estrazione del {got}'")
                tmp.replace(dest)
                saved.append(dest)
            finally:
                tmp.unlink(missing_ok=True)
        got = {p for p in saved if p.name.startswith(prefix)}
        missing = [d.isoformat() for d in days if name(dataset, d) not in got]
        done.write_text("not in the archive: " + " ".join(missing) + "\n")
        print(f"  {len(got)} files saved or found" + (f"; not in the archive: {', '.join(missing)}" if missing else ""))
    return sorted(saved)


def parse_quarter(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-?Q([1-4])", text.strip().upper())
    if not m:
        raise argparse.ArgumentTypeError(f"expected YYYYQN, e.g. 2026Q3, not {text!r}")
    return int(m.group(1)), int(m.group(2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--date", type=dt.date.fromisoformat, default=None,
                      help="extraction date YYYY-MM-DD (default: the latest published files)")
    when.add_argument("--quarter", type=parse_quarter, default=None, metavar="YYYYQN",
                      help="every day of a finished quarter, e.g. 2026Q3 (one pass per archive)")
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
        if args.quarter:
            download_quarter(*args.quarter, args.datasets, args.data_dir, args.overwrite, args.provinces)
        else:
            download(args.date, args.datasets, args.data_dir, args.overwrite, args.provinces)
    except (RuntimeError, ValueError, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
