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
- a whole quarter (--quarter YYYY-QN): every daily file of the quarter's
  archive, streamed once per dataset. Only quarters that have ended.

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
    python src/ingest.py --quarter 2026-Q3 --fvg   # every day of Jul-Sep 2026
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
MEMBER = re.compile(r"(?P<dataset>[a-z_0-9]+)-(?P<date>\d{8})\.csv")
QUARTER = re.compile(r"(\d{4})-?Q([1-4])", re.IGNORECASE)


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


def _iter_archive(dataset: str, year: int, quarter: int):
    """Yield (member date, chunks) for each daily file of a quarterly archive.

    The tarball is streamed, never saved; each member must be consumed before
    the next one is requested.
    """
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
                m = MEMBER.fullmatch(Path(member.name).name)
                if not (member.isfile() and m and m["dataset"] == dataset):
                    continue
                f = tar.extractfile(member)
                day = dt.datetime.strptime(m["date"], "%Y%m%d").date()
                yield day, iter(lambda: f.read(1 << 20), b"")


def _download_from_archive(dataset: str, date: dt.date, dest: Path, keep=None) -> None:
    year, quarter = _quarter(date)
    for day, chunks in _iter_archive(dataset, year, quarter):
        if day == date:
            _write(dest, chunks if keep is None else _filter_lines(chunks, keep))
            return
    raise RuntimeError(
        f"{dataset}-{date:%Y%m%d}.csv not found in the {year} Q{quarter} archive "
        "(no data published that day?)")


def _province_suffix(provinces) -> tuple[set[str], str]:
    """Return (province codes, file name suffix such as '-GO_PN_TS_UD')."""
    if not provinces:
        return set(), ""
    prov_set = {p.strip().upper() for p in provinces}
    return prov_set, "-" + "_".join(sorted(prov_set))


def parse_quarter(text: str) -> tuple[int, int]:
    """Parse 'YYYY-QN' (or 'YYYYQN') into (year, quarter)."""
    m = QUARTER.fullmatch(text.strip())
    if not m:
        raise ValueError(f"{text!r}: expected a quarter like 2026-Q3")
    return int(m.group(1)), int(m.group(2))


def download_quarter(
    year: int,
    quarter: int,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    overwrite: bool = False,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    """Download every daily file of a quarter's archive into `data_dir`.

    Files are named as in download(): <dataset>-YYYYMMDD[-PROV_...].csv, by the
    extraction date in their first line. If `provinces` is given, the station
    registry is downloaded too: each day's prices are filtered on that day's
    station IDs. Returns the paths of the files saved or already present.
    """
    if not 1 <= quarter <= 4:
        raise ValueError(f"quarter must be 1-4, not {quarter}")
    if (year, quarter) >= _quarter(today_rome()):
        raise ValueError(f"{year} Q{quarter} has not ended yet: quarters are archived after they end.")
    for dataset in datasets:
        if dataset not in DATASETS:
            raise ValueError(f"Unknown dataset {dataset!r}; choose from {DATASETS}")
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    prov_set, suffix = _province_suffix(provinces)

    def name(dataset: str, day: dt.date) -> Path:
        return data_dir / f"{dataset}-{day:%Y%m%d}{suffix}.csv"

    # With provinces, the registry comes first: it gives the IDs to filter prices on.
    order = [d for d in DATASETS if d in datasets]
    if prov_set:
        order = ["anagrafica_impianti_attivi"] + [d for d in order if d != "anagrafica_impianti_attivi"]
    where = f" (provinces {', '.join(sorted(prov_set))})" if prov_set else ""
    saved: list[Path] = []
    for dataset in order:
        print(f"Downloading {dataset} for {year} Q{quarter}{where}")
        n_new = n_kept = 0
        tmp = data_dir / f"{dataset}{suffix}.csv.part"
        try:
            for day, chunks in _iter_archive(dataset, year, quarter):
                if name(dataset, day).exists() and not overwrite:
                    n_kept += 1
                    saved.append(name(dataset, day))
                    continue
                keep = None
                if prov_set and dataset == "anagrafica_impianti_attivi":
                    keep = _province_filter(prov_set)
                elif prov_set:
                    registry = name("anagrafica_impianti_attivi", day)
                    if not registry.exists():
                        print(f"  {day}: no {registry.name}, prices skipped")
                        continue
                    keep = _station_filter(_read_station_ids(registry))
                _write(tmp, chunks if keep is None else _filter_lines(chunks, keep))
                got = extraction_date(tmp)
                if got != day:
                    print(f"  {dataset}-{day:%Y%m%d}.csv says 'Estrazione del {got}': saved as {got}")
                dest = name(dataset, got)
                if dest.exists() and not overwrite:
                    n_kept += 1
                else:
                    tmp.replace(dest)
                    n_new += 1
                saved.append(dest)
        finally:
            tmp.unlink(missing_ok=True)
        print(f"  {n_new} files saved, {n_kept} already present")
    return [p for p in saved if p.name.split("-", 1)[0] in datasets]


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

    prov_set, suffix = _province_suffix(provinces)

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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--date", type=dt.date.fromisoformat, default=None,
                      help="extraction date YYYY-MM-DD (default: the latest published files)")
    when.add_argument("--quarter", type=parse_quarter, default=None, metavar="YYYY-QN",
                      help="every day of an ended quarter, e.g. 2026-Q3")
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
            download_quarter(*args.quarter, args.datasets, args.data_dir, args.overwrite,
                             args.provinces)
        else:
            download(args.date, args.datasets, args.data_dir, args.overwrite, args.provinces)
    except (RuntimeError, ValueError, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
