"""Build the clean fuel price table of one day, fetching only that day's files.

Same QC, sanification and joins as src/build_fuel_db.py (imported from it, not
copied), applied to the two raw files of a single extraction date:
anagrafica_impianti_attivi (station registry) and prezzo_alle_8 (prices).
Each file is taken from the first source that has it:

1. a correction file (.zip linked from the MIMIT daily page);
2. a quarterly archive already on disk (data/raw/archive/);
3. the quarterly archive online, read as a stream up to that day's file only
   (to its end if that file is an unusable stub): nothing else is kept;
4. a live file already saved (data/raw/live/ or data/ from src/ingest.py);
5. the live file online, if it is for that day (the latest published day).

The current quarter is not archived yet, so its days are only available while
they are the latest day (or if a live file of that day was saved).

Output, in the format of docs/db_sample.tsv:
data/fuel_prices_days/fuel_prices-YYYYMMDD[-<scope>].tsv, plus
fuel_prices-YYYYMMDD[-<scope>].qc.tsv with the file-level QC of the two raw
files and, if any row was rejected, fuel_prices-YYYYMMDD[-<scope>].rejected.tsv and, if a fuel name is missing
from docs/fuel_name_map.csv, fuel_prices-YYYYMMDD[-<scope>].unmapped.tsv (with a warning).
A station missing from the day's registry cannot be placed in a province, so
with a province scope its prices are left out (the full build can take its
registry row from another day of the quarter).

Usage:
    python src/build_fuel_day.py                       # latest published day, FVG
    python src/build_fuel_day.py --date 2015-01-20
    python src/build_fuel_day.py --date 2022-12-21 --provinces TS
    python src/build_fuel_day.py --date 2024-05-02 --national
    python src/build_fuel_day.py --date 2024-05-02 --output - | head   # to stdout
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests

from build_fuel_db import (
    ARCHIVE_URL,
    DATA_DIR,
    MEMBER,
    PRICES,
    QC_COLUMNS,
    REJECTED_COLUMNS,
    ROME,
    STATIONS,
    Config,
    RawFile,
    _quarter_of,
    archive_path,
    check_format,
    download_corrections,
    index_corrections,
    live_files,
    load_fuel_map,
    unmapped_fuel_rows,
    warn_unmapped,
    open_remote,
    parse_raw,
    sanify_day,
    write_table,
)
import fetch_mimit
from ingest import FVG_PROVINCES

log = logging.getLogger("build_fuel_day")
CORRECTIONS_MAX_AGE = 24 * 3600  # s between checks of the daily page


def _member_of_day(tar: tarfile.TarFile, dataset: str, day: dt.date) -> tuple[str, bytes] | None:
    """Return (member name, bytes) of the day's file in an open archive, or None.

    Reading stops at the day's file if it is usable. Some archives hold an
    unusable stub (only 'Estrazione del' lines) and, a few members later, a
    usable copy of the same day: then reading goes on to find it, as the full
    build uses the later usable copy.
    """
    found = None
    for member in tar:
        m = MEMBER.search(member.name)
        if member.isfile() and m and m.group(1) == dataset and m.group(2) == f"{day:%Y%m%d}":
            found = Path(member.name).name, tar.extractfile(member).read()
            if parse_raw(found[1], dataset, "archive", day).ok:
                return found
    return found


def fetch_archive(cfg: Config, dataset: str, day: dt.date) -> tuple[str, bytes] | None:
    """Return (source, bytes) of the day's file from its quarterly archive, or None.

    A local copy of the archive is used if present; otherwise the archive is
    streamed and the download stops at the day's file.
    """
    year, quarter = _quarter_of(day)
    prefix = f"archive:{dataset}/{year}_{quarter}_tr.tar.gz"
    local = archive_path(cfg, dataset, year, quarter)
    if local.exists():
        with tarfile.open(local, "r:gz") as tar:
            found = _member_of_day(tar, dataset, day)
    else:
        url = ARCHIVE_URL.format(dataset=dataset, year=year, quarter=quarter)
        log.info("streaming %s up to %s", url, day)
        src = open_remote(url)
        if src is None:
            return None
        with src, tarfile.open(fileobj=src, mode="r|gz") as tar:
            found = _member_of_day(tar, dataset, day)
    return (f"{prefix}:{found[0]}", found[1]) if found else None


def fetch_live(cfg: Config, dataset: str, day: dt.date) -> tuple[str, bytes] | None:
    """Return (source, bytes) of the day's live file, saved or online, or None.

    A file not on disk is fetched with src/fetch_mimit.py: retries, validation,
    saved under data/raw/live/ and recorded in its manifest.
    """
    saved = live_files(cfg).get((dataset, day))
    if saved is not None:
        return f"live:{saved.relative_to(cfg.data_dir)}", saved.read_bytes()
    result = fetch_mimit.fetch_dataset(dataset, cfg.data_dir)
    fetch_mimit.append_manifest(cfg.data_dir, [result])
    if result.path is None or result.extraction_date != day.isoformat():
        log.info("live %s is not for %s (%s: %s)", dataset, day, result.status,
                 result.detail or result.extraction_date)
        return None
    path = cfg.data_dir / result.path
    return f"live:{path.relative_to(cfg.data_dir)}", path.read_bytes()


def fetch_day(cfg: Config, dataset: str, day: dt.date,
              corrections: dict[tuple[str, dt.date], tuple[str, bytes]]) -> RawFile | None:
    """Fetch and parse (file-level QC) one dataset of one day from the first source that has it."""
    found = corrections.get((dataset, day))
    if found is None and _quarter_of(day) < _quarter_of(dt.datetime.now(ROME).date()):
        found = fetch_archive(cfg, dataset, day)
    if found is None:
        found = fetch_live(cfg, dataset, day)
    if found is None:
        return None
    source, data = found
    log.info("%s %s: %s", dataset, day, source)
    return parse_raw(data, dataset, source, day)


def _corrections(cfg: Config) -> list[Path]:
    """Return the correction .zip files, checking the MIMIT daily page at most once a day."""
    folder = cfg.raw_dir / "corrections"
    stamp = folder / ".checked"
    if stamp.exists() and time.time() - stamp.stat().st_mtime < CORRECTIONS_MAX_AGE:
        return sorted(folder.glob("*.zip"))
    paths = download_corrections(cfg)
    stamp.touch()
    return paths


def latest_day(data_dir: Path = DATA_DIR) -> dt.date:
    """Return the extraction date of the latest live price file.

    The file is fetched with src/fetch_mimit.py and saved in data/raw/live/, so
    building the day afterwards does not download it again.
    """
    result = fetch_mimit.fetch_dataset(PRICES, data_dir)
    fetch_mimit.append_manifest(data_dir, [result])
    if result.extraction_date is None:
        raise RuntimeError(f"the live price file cannot be used ({result.status}): {result.detail}")
    return dt.date.fromisoformat(result.extraction_date)


def build_day(cfg: Config, day: dt.date, output: Path | None) -> int:
    """Fetch, QC, sanify and join one day; write it (and its QC) and return the rows."""
    check_format()
    corrections = index_corrections(_corrections(cfg))
    with ThreadPoolExecutor(2) as pool:  # both files at once
        stations, prices = pool.map(lambda ds: fetch_day(cfg, ds, day, corrections), (STATIONS, PRICES))
    if prices is None or not prices.ok:
        status = "no file" if prices is None else prices.qc.get("status")
        raise RuntimeError(f"{day}: no usable price file ({status})")
    if stations is None or not stations.ok:
        log.warning("%s: no usable registry file: %s", day,
                    "prices only kept with --national" if cfg.provinces else "station columns empty")
    df = sanify_day(stations, prices, cfg.provinces, load_fuel_map())

    if output is not None and str(output) == "-":
        write_table(df, Path("/dev/stdout"))
        return len(df)
    suffix = "" if cfg.provinces == frozenset(FVG_PROVINCES) else f"-{cfg.scope}"
    dest = output or cfg.data_dir / "fuel_prices_days" / f"fuel_prices-{day:%Y%m%d}{suffix}.tsv"
    dest.parent.mkdir(parents=True, exist_ok=True)
    rows = write_table(df, dest)
    qc_rows, rejected = [], []
    for dataset, raw in ((STATIONS, stations), (PRICES, prices)):
        if raw is None:
            qc_rows.append(dict(extraction_date=day.isoformat(), dataset=dataset, status="missing_file"))
            continue
        qc_rows.append(dict(raw.qc, extraction_date=day.isoformat()))
        rejected += [dict(extraction_date=day.isoformat(), dataset=dataset, source=raw.source,
                          reason=reason, raw_line=line) for reason, line in raw.rejected]
    columns = [c for c in QC_COLUMNS if c != "unit"]
    pd.DataFrame(qc_rows, columns=columns).to_csv(dest.with_suffix(".qc.tsv"), sep="\t", index=False)
    if rejected:
        pd.DataFrame(rejected, columns=[c for c in REJECTED_COLUMNS if c != "unit"]).to_csv(
            dest.with_suffix(".rejected.tsv"), sep="\t", index=False)
    unmapped = unmapped_fuel_rows(df)
    if unmapped.empty:
        dest.with_suffix(".unmapped.tsv").unlink(missing_ok=True)
    else:
        unmapped.drop(columns="unit").to_csv(dest.with_suffix(".unmapped.tsv"), sep="\t", index=False)
        warn_unmapped(unmapped, str(dest))
    log.info("%s: %d rows (%d rejected)", dest, rows, len(rejected))
    return rows


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="extraction date YYYY-MM-DD (default: the latest published day)")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--output", type=Path, default=None,
                        help="output TSV, '-' for stdout (default: "
                             "<data-dir>/fuel_prices_days/fuel_prices-YYYYMMDD[-<scope>].tsv)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    cfg = Config(provinces, args.data_dir)
    try:
        day = args.date or latest_day(args.data_dir)
        build_day(cfg, day, args.output)
    except (RuntimeError, OSError, requests.RequestException) as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
