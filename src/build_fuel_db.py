"""Build the fuel price database from every MIMIT fuel price file, past and present.

Sources (MIMIT open data, see src/ingest.py):

- quarterly archives, 2015 Q1 onward: one .tar.gz per quarter and dataset
  (https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-archivio-prezzi);
- correction files: the .zip files linked from the daily page, which replace
  the prices of specific days (21-23 December 2022, 11 January 2025, ...);
- live files: the latest day only (prezzo_alle_8.csv, anagrafica_impianti_attivi.csv),
  used for the days of the current quarter, which is archived only once it ends.
  National files already saved by src/ingest.py in data/ are used too.

Each source is processed piece by piece (one quarter at a time), so at most one
quarter of raw archives is on disk:

1. download: both archives of the quarter (deleted afterwards unless --keep-raw);
2. QC: file-level checks (preamble, header, delimiter, field count, encoding,
   duplicates, missing days), written to data/qc/<scope>/;
3. sanification: rows with extra delimiters repaired (or rejected, with the
   reason), HTML entities decoded, "| gestori.prezzibenzina.it" removed,
   whitespace and stray quotes cleaned, "NULL" and "" turned into empty values,
   types checked, dtComu written as ISO 8601; row-level issues are listed in
   `qc_flags` and values are not otherwise changed (no standardization of
   names, accents, brands or municipalities);
4. join: prices with the station registry of the same day and with
   docs/fuel_name_map.csv (fuel_class, fuel_standard_name), one part per day in
   data/sanified/<scope>/;

and finally the parts are assembled into one TSV per quarter,
data/fuel_prices_database/fuel_prices_YYYY_QN.tsv (one row per day, station,
fuel and service mode; columns in HEADER, described in
docs/data_sanification_report.md). With --single, every row is also written to
data/fuel_prices_database.tsv.

Re-running only processes what is new: quarters archived since the last run,
new correction files and the latest live file. The live file holds one day
only: run the script daily to keep every day of the current quarter before it
is archived (days missed are filled once the quarter is archived).

Usage:
    python src/build_fuel_db.py                     # FVG (GO PN TS UD), all dates
    python src/build_fuel_db.py --jobs 3            # 3 quarters at a time
    python src/build_fuel_db.py --from 2024-01-01 --to 2024-12-31
    python src/build_fuel_db.py --single            # also one file with every row
    python src/build_fuel_db.py --provinces TS UD   # -> fuel_prices_database-TS_UD/
    python src/build_fuel_db.py --national          # every station (~60 GB output)
    python src/build_fuel_db.py --concat-only       # only assemble the output files
    python src/build_fuel_db.py --write-sample 2026-09-24   # 7 days -> docs/db_sample.tsv
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import html
import io
import json
import logging
import re
import shutil
import tarfile
import threading
import time
import zipfile
import zlib
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
import requests

from curate import clean_text
from ingest import ARCHIVE_URL, FVG_PROVINCES, HEADERS, LATEST_URL, ROME

log = logging.getLogger("build_fuel_db")

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
FUEL_MAP = ROOT / "docs" / "fuel_name_map.csv"
SAMPLE = ROOT / "docs" / "db_sample.tsv"  # 7 days in the output format: the format contract
DAILY_PAGE = ("https://www.mimit.gov.it/it/open-data/elenco-dataset/"
              "carburanti-prezzi-praticati-e-anagrafica-degli-impianti")
FIRST_QUARTER = (2015, 1)
TIMEOUT = 120
RETRIES = 6  # waits 30, 60, ... 150 s between attempts: rides out ~7 min of outage
RANGE_CHUNK = 4 << 20  # bytes per range request
RANGE_WORKERS = 8  # parallel connections per download (one connection: ~2 MB/s)

STATIONS = "anagrafica_impianti_attivi"
PRICES = "prezzo_alle_8"
COLUMNS = {
    STATIONS: ["idimpianto", "Gestore", "Bandiera", "Tipo Impianto", "Nome Impianto",
               "Indirizzo", "Comune", "Provincia", "Latitudine", "Longitudine"],
    PRICES: ["idimpianto", "descCarburante", "prezzo", "isSelf", "dtComu"],
}
OUT_COLUMNS = [
    "extraction_date", "idimpianto", "descCarburante", "fuel_class", "fuel_standard_name",
    "prezzo", "isSelf", "dtComu", "Gestore", "Bandiera", "Tipo Impianto", "Nome Impianto",
    "Indirizzo", "Comune", "Provincia", "Latitudine", "Longitudine",
    "registry_date", "source_prices", "source_registry", "qc_flags",
]
HEADER = {  # names of the output columns: plain English, no spaces
    "extraction_date": "extraction_date",
    "idimpianto": "station_id",
    "descCarburante": "fuel_name",
    "fuel_class": "fuel_class",
    "fuel_standard_name": "fuel_standard_name",
    "prezzo": "price",
    "isSelf": "self_service",
    "dtComu": "price_reported_at",
    "Gestore": "operator",
    "Bandiera": "brand",
    "Tipo Impianto": "station_type",
    "Nome Impianto": "station_name",
    "Indirizzo": "address",
    "Comune": "municipality",
    "Provincia": "province",
    "Latitudine": "latitude",
    "Longitudine": "longitude",
    "registry_date": "registry_date",
    "source_prices": "source_prices",
    "source_registry": "source_registry",
    "qc_flags": "qc_flags",
}
QC_COLUMNS = [
    "unit", "extraction_date", "dataset", "source", "status", "bytes", "encoding",
    "preamble", "id_header", "delimiter", "crlf", "data_lines", "rows_parsed",
    "rows_repaired", "rows_rejected", "artifact_removed", "html_entities",
    "duplicate_lines", "orphan_rows", "rows_in_scope", "null_literals",
    "duplicates_dropped", "rows_written", "row_flags", "note",
]
QC_COUNTS = [
    "bytes", "crlf", "data_lines", "rows_parsed", "rows_repaired", "rows_rejected",
    "artifact_removed", "html_entities", "duplicate_lines", "orphan_rows", "rows_in_scope",
    "null_literals", "duplicates_dropped", "rows_written",
]
UNMAPPED_COLUMNS = ["unit", "extraction_date", "descCarburante", "idimpianto", "isSelf", "prezzo",
                    "Bandiera", "source_prices"]
REJECTED_COLUMNS =["unit", "extraction_date", "dataset", "source", "reason", "raw_line"]

PREAMBLE = re.compile(r"Estrazione del (\d{4}-\d{2}-\d{2})")
MEMBER = re.compile(rf"({PRICES}|{STATIONS})-(\d{{8}})(?:_[^/]*)?\.csv$")
ARTIFACT = re.compile(r"\s*\|+\s*gestori\.prezzibenzina\.it")
ENTITY = re.compile(r"&(?:#\d{1,6}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,9});")
NUMBER = re.compile(r"-?\d*\.?\d+")
STATION_TYPES = {"Stradale", "Autostradale", "Altro", "Strada Statale"}
PRICE_RANGE = (0.4, 5.0)  # EUR per l (kg for CNG/LNG); LPG was 0.45-0.50 in 2016
ITALY_BBOX = (35.0, 47.2, 6.5, 18.6)  # lat min, lat max, lon min, lon max
STALE = pd.Timedelta(days=365)


@dataclass
class Config:
    """Paths and options shared by every unit of work."""

    provinces: frozenset[str] | None
    data_dir: Path = DATA_DIR
    keep_raw: bool = False
    force: bool = False

    @property
    def scope(self) -> str:
        """Name of the scope: the province codes joined by '_', or ALL."""
        return "_".join(sorted(self.provinces)) if self.provinces else "ALL"

    @property
    def raw_dir(self) -> Path:
        """Downloaded files: archive/, corrections/, live/."""
        return self.data_dir / "raw"

    @property
    def parts_dir(self) -> Path:
        """Sanified daily parts and the _done/ markers of the built units."""
        return self.data_dir / "sanified" / self.scope

    @property
    def qc_dir(self) -> Path:
        """QC tables: qc_files.tsv, rejected_rows.tsv, unmapped_fuels.tsv (only if some
        fuel name is missing from the map) and their per-unit parts."""
        return self.data_dir / "qc" / self.scope


@dataclass
class RawFile:
    """A raw daily file split into rows of the expected number of fields."""

    dataset: str
    source: str
    date: dt.date
    rows: list[list[str]] = field(default_factory=list)
    repaired: set[int] = field(default_factory=set)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    qc: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """True if the file passed the file-level QC and its rows can be used."""
        return self.qc.get("status") == "ok"


@dataclass
class Registry:
    """The stations in scope for one day, cleaned, plus the national station IDs."""

    date: dt.date
    source: str
    stations: pd.DataFrame
    national_ids: pd.Index


# ---------------------------------------------------------------- download


def _get(url: str, dest: Path) -> bool:
    """Download url to dest, retrying network errors. Return False on HTTP 404."""
    for attempt in range(1, RETRIES + 1):
        try:
            return _get_once(url, dest)
        except (requests.RequestException, OSError) as e:
            if attempt == RETRIES:
                raise
            wait = 30 * attempt
            log.warning("%s: %s; retry %d/%d in %d s", url, e, attempt, RETRIES - 1, wait)
            time.sleep(wait)
    return False


_local = threading.local()


def _session() -> requests.Session:
    """Return this thread's HTTP session (sessions are not shared between threads)."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers.update(HEADERS)
    return _local.session


def _fetch_range(url: str, start: int, end: int) -> bytes:
    """Return bytes start..end (inclusive) of url, retrying network errors."""
    for attempt in range(1, RETRIES + 1):
        try:
            r = _session().get(url, headers={"Range": f"bytes={start}-{end}"}, timeout=TIMEOUT)
            r.raise_for_status()
            if r.status_code != 206 or len(r.content) != end - start + 1:
                raise OSError(f"{url}: bad range reply {r.status_code}, {len(r.content)} bytes")
            return r.content
        except (requests.RequestException, OSError) as e:
            if attempt == RETRIES:
                raise
            log.warning("%s bytes %d-%d: %s; retry %d/%d", url, start, end, e, attempt, RETRIES - 1)
            time.sleep(10 * attempt)
    raise AssertionError("unreachable")


class RangeReader(io.RawIOBase):
    """Read a remote file from the start, fetching byte ranges on several connections.

    One connection to the MIMIT server gives ~2 MB/s; ranges fetched in
    parallel (RANGE_WORKERS, a few chunks ahead of the reader) are faster.
    Closing the reader stops fetching: reading only the start of a file
    downloads only (about) that start.
    """

    def __init__(self, url: str, size: int, workers: int = RANGE_WORKERS, chunk: int = RANGE_CHUNK):
        super().__init__()
        self.url, self.size, self.chunk = url, size, chunk
        self._pool = ThreadPoolExecutor(workers)
        self._starts = iter(range(0, size, chunk))
        self._ahead: deque[Future[bytes]] = deque()
        self._buf = memoryview(b"")
        for _ in range(2 * workers):
            self._submit()

    def _submit(self) -> None:
        start = next(self._starts, None)
        if start is not None:
            end = min(start + self.chunk, self.size) - 1
            self._ahead.append(self._pool.submit(_fetch_range, self.url, start, end))

    def readable(self) -> bool:
        """Return True: the reader can be read."""
        return True

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill b with the next bytes of the file; return how many (0 at the end)."""
        if not self._buf:
            if not self._ahead:
                return 0
            self._buf = memoryview(self._ahead.popleft().result())
            self._submit()
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n

    def close(self) -> None:
        """Stop fetching and release the connections."""
        for future in self._ahead:
            future.cancel()
        self._ahead.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
        super().close()


def open_remote(url: str) -> io.BufferedReader | None:
    """Open url for reading from the start (ranges in parallel if the server allows).

    Return None on HTTP 404.
    """
    head = _session().head(url, timeout=TIMEOUT, allow_redirects=True)
    if head.status_code == 404:
        return None
    head.raise_for_status()
    size = int(head.headers.get("Content-Length", 0))
    if size and head.headers.get("Accept-Ranges", "").lower() == "bytes":
        return io.BufferedReader(RangeReader(url, size), buffer_size=1 << 20)
    r = _session().get(url, stream=True, timeout=TIMEOUT)
    r.raise_for_status()
    r.raw.decode_content = True
    return io.BufferedReader(r.raw, buffer_size=1 << 20)


def _get_once(url: str, dest: Path) -> bool:
    """Download url to dest (via a .part file). Return False on HTTP 404."""
    tmp = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = open_remote(url)
    if src is None:
        return False
    with src, open(tmp, "wb") as f:
        shutil.copyfileobj(src, f, 1 << 20)
    expected = src.raw.size if isinstance(src.raw, RangeReader) else 0
    if expected and tmp.stat().st_size != expected:
        tmp.unlink()
        raise OSError(f"{url}: got {tmp.stat().st_size} of {expected} bytes")
    tmp.replace(dest)
    return True


def archive_path(cfg: Config, dataset: str, year: int, quarter: int) -> Path:
    """Local path of a quarterly archive."""
    return cfg.raw_dir / "archive" / dataset / f"{year}_{quarter}_tr.tar.gz"


def download_archive(cfg: Config, dataset: str, year: int, quarter: int) -> Path | None:
    """Return the local path of a quarterly archive, or None if not published (yet)."""
    dest = archive_path(cfg, dataset, year, quarter)
    if dest.exists():
        return dest
    url = ARCHIVE_URL.format(dataset=dataset, year=year, quarter=quarter)
    log.info("downloading %s", url)
    return dest if _get(url, dest) else None


def download_corrections(cfg: Config) -> list[Path]:
    """Download the correction .zip files linked from the daily page."""
    folder = cfg.raw_dir / "corrections"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        page = requests.get(DAILY_PAGE, headers=HEADERS, timeout=TIMEOUT)
        page.raise_for_status()
        for href in sorted(set(re.findall(r'href="([^"]+\.zip)"', page.text))):
            dest = folder / Path(href).name
            if not dest.exists():
                log.info("downloading correction %s", href)
                _get(urljoin(DAILY_PAGE, href), dest)
    except requests.RequestException as e:
        log.warning("daily page not reachable (%s): using cached corrections only", e)
    return sorted(folder.glob("*.zip"))


def download_live(cfg: Config) -> None:
    """Save the latest live files as data/raw/live/<dataset>-YYYYMMDD.csv."""
    folder = cfg.raw_dir / "live"
    folder.mkdir(parents=True, exist_ok=True)
    for dataset in (STATIONS, PRICES):
        url = LATEST_URL.format(dataset=dataset)
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as e:
            log.warning("live %s not reachable: %s", dataset, e)
            continue
        day = _preamble_date(r.content)
        if day is None:
            log.warning("live %s: no 'Estrazione del' line, not saved", dataset)
            continue
        dest = folder / f"{dataset}-{day:%Y%m%d}.csv"
        if not dest.exists():
            dest.write_bytes(r.content)
            log.info("saved %s", dest)


# ---------------------------------------------------------------- QC + parsing


def _preamble_date(data: bytes) -> dt.date | None:
    """Return the date in the first line ("Estrazione del YYYY-MM-DD"), if any."""
    first = data[:60].decode("latin-1").lstrip("\ufeff\xef\xbb\xbf")
    m = PREAMBLE.match(first)
    return dt.date.fromisoformat(m.group(1)) if m else None


def _id_key(value: str) -> str:
    """Station ID as compared across files: no spaces, no leading zeros."""
    return value.strip().lstrip("0") or "0"


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


def _unescape(line: str, delim: str) -> tuple[str, int]:
    """Decode HTML entities such as &#039; (their ';' splits ';'-delimited rows)."""
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        char = html.unescape(m.group(0))
        if char == m.group(0) or char in (delim, "\t", "\r", "\n"):
            return m.group(0)
        count += 1
        return char

    return ENTITY.sub(repl, line), count


def _is_number(value: str) -> bool:
    value = value.strip()
    return value in ("", "NULL") or bool(NUMBER.fullmatch(value))


def _repair_station(fields: list[str], delim: str) -> list[str] | None:
    """Rebuild a registry row with extra delimiters inside a text value.

    The last four fields (Comune, Provincia, Latitudine, Longitudine) and the
    first (idimpianto) are anchored; `Tipo Impianto` has a closed set of values
    and splits the rest: what is before it is Gestore + Bandiera, what is after
    it is Nome Impianto + Indirizzo. Extra pieces are joined back (with the
    delimiter, as published) into Gestore and Indirizzo.
    """
    if len(fields) <= len(COLUMNS[STATIONS]):
        return None
    head, mid, tail = fields[0], fields[1:-4], fields[-4:]
    if not (re.fullmatch(r"\s*([A-Za-z]{2}|NULL)?\s*", tail[1])
            and _is_number(tail[2]) and _is_number(tail[3])):
        return None
    spots = [i for i in range(2, len(mid) - 2) if mid[i].strip() in STATION_TYPES]
    if len(spots) != 1:
        return None
    i = spots[0]
    return [head, delim.join(mid[:i - 1]), mid[i - 1], mid[i], mid[i + 1],
            delim.join(mid[i + 2:]), *tail]


def _repair_price(fields: list[str], delim: str) -> list[str] | None:
    """Rebuild a price row whose fuel name holds the delimiter."""
    if len(fields) <= len(COLUMNS[PRICES]):
        return None
    if not (_is_number(fields[-3]) and fields[-2].strip() in ("0", "1")):
        return None
    return [fields[0], delim.join(fields[1:-3]), *fields[-3:]]


def parse_raw(data: bytes, dataset: str, source: str, name_date: dt.date) -> RawFile:
    """File-level QC and split of one raw daily file into rows."""
    raw = RawFile(dataset, source, name_date)
    qc = raw.qc
    qc.update(dataset=dataset, source=source, bytes=len(data), status="ok")
    if not data.strip():
        qc["status"] = "empty_file"
        return raw
    try:
        text = data.decode("utf-8")
        qc["encoding"] = "utf-8"
    except UnicodeDecodeError:
        text = data.decode("latin-1")
        qc["encoding"] = "latin-1"
    text = text.lstrip("﻿")
    qc["crlf"] = int("\r\n" in text)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    m = PREAMBLE.fullmatch(lines[0].strip())
    if m:
        raw.date = dt.date.fromisoformat(m.group(1))
        qc["preamble"] = "ok" if raw.date == name_date else f"differs_from_name:{name_date}"
        start = 1
    else:
        qc["preamble"] = "missing"
        start = 0
    repeated = 0
    while start < len(lines) and (PREAMBLE.fullmatch(lines[start].strip()) or not lines[start].strip()):
        repeated += bool(lines[start].strip())
        start += 1
    if repeated:
        qc["note"] = f"{repeated} repeated 'Estrazione del' lines before the header"
    if start == len(lines):
        qc["status"] = "preamble_only"
        return raw
    header_at = next((i for i in range(start, min(start + 3, len(lines)))
                      if _norm(lines[i]).startswith("idimpianto")), None)
    if header_at is None:
        qc["status"] = "no_header"
        return raw
    header = lines[header_at]
    delim = "|" if "|" in header else ";"
    names = header.split(delim)
    qc.update(id_header=names[0].strip(), delimiter=delim)
    if [_norm(n) for n in names] != [_norm(c) for c in COLUMNS[dataset]]:
        qc.update(status="unexpected_header", note=header[:200])
        return raw

    n_fields = len(COLUMNS[dataset])
    repair = _repair_station if dataset == STATIONS else _repair_price
    seen: set[str] = set()
    counts = dict(data_lines=0, artifact_removed=0, html_entities=0, duplicate_lines=0)
    for line in lines[header_at + 1:]:
        if not line.strip():
            continue
        counts["data_lines"] += 1
        if line in seen:
            counts["duplicate_lines"] += 1
        seen.add(line)
        fixed = line
        if "&" in fixed:
            fixed, k = _unescape(fixed, delim)
            counts["html_entities"] += k
        if delim == "|" and "gestori.prezzibenzina.it" in fixed:
            fixed, k = ARTIFACT.subn("", fixed)
            counts["artifact_removed"] += k
        fields = fixed.split(delim)
        if len(fields) != n_fields:
            fields = repair(fields, delim)
            if fields is None:
                raw.rejected.append(("field_count", line))
                continue
            raw.repaired.add(len(raw.rows))
        raw.rows.append(fields)
    qc.update(counts, rows_parsed=len(raw.rows), rows_repaired=len(raw.repaired),
              rows_rejected=len(raw.rejected))
    return raw


def _clean_frame(raw: RawFile, keep: list[int]) -> tuple[pd.DataFrame, int]:
    """Clean the text of the kept rows; return the frame and the 'NULL' count."""
    df = pd.DataFrame([raw.rows[i] for i in keep], columns=COLUMNS[raw.dataset],
                      index=keep, dtype=object)
    nulls = 0
    for col in df.columns:
        s = clean_text(df[col].astype(str))
        is_null = s == "NULL"
        nulls += int(is_null.sum())
        df[col] = s.mask(is_null)
    return df, nulls


def _flags(index: pd.Index, checks: list[tuple[str, pd.Series]]) -> pd.Series:
    out = pd.Series("", index=index, dtype=object)
    for name, mask in checks:
        mask = mask.reindex(index, fill_value=False).fillna(False).astype(bool)
        out = out.mask(mask, out + name + ",")
    return out.str.rstrip(",")


def _join_flags(*parts: pd.Series) -> pd.Series:
    """Join comma-separated flag lists, skipping empty ones."""
    out = parts[0].fillna("").astype(str)
    for part in parts[1:]:
        out = out + "," + part.fillna("").astype(str)
    return out.str.replace(r",+", ",", regex=True).str.strip(",")


def _reject(raw: RawFile, df: pd.DataFrame, mask: pd.Series, reason: str) -> pd.DataFrame:
    for i in df.index[mask]:
        raw.rejected.append((reason, str(raw.qc.get("delimiter", "|")).join(
            str(v) for v in raw.rows[i])))
    return df[~mask]


def sanify_registry(raw: RawFile, provinces: frozenset[str] | None) -> Registry:
    """Clean the in-scope stations of one registry file."""
    national = pd.Index(pd.to_numeric(pd.Series([r[0].strip() for r in raw.rows]),
                                      errors="coerce").dropna().astype("int64").unique())
    keep = [i for i, r in enumerate(raw.rows)
            if provinces is None or r[7].strip().upper() in provinces]
    df, nulls = _clean_frame(raw, keep)
    df = _reject(raw, df, ~df["idimpianto"].fillna("").str.fullmatch(r"\d+"), "bad_idimpianto")
    before = len(df)
    df = df.drop_duplicates()
    dup = df["idimpianto"].duplicated()
    df = _reject(raw, df, dup, "duplicate_idimpianto")
    lat = pd.to_numeric(df["Latitudine"], errors="coerce")
    lon = pd.to_numeric(df["Longitudine"], errors="coerce")
    invalid = (df["Latitudine"].notna() & lat.isna()) | (df["Longitudine"].notna() & lon.isna())
    lat_min, lat_max, lon_min, lon_max = ITALY_BBOX
    df = df.assign(_flags=_flags(df.index, [
        ("station_row_repaired", pd.Series(df.index.isin(list(raw.repaired)), index=df.index)),
        ("coords_missing", df["Latitudine"].isna() | df["Longitudine"].isna()),
        ("coords_invalid", invalid),
        ("coords_outside_italy", lat.notna() & lon.notna()
         & ~(lat.between(lat_min, lat_max) & lon.between(lon_min, lon_max))),
    ]))
    df.loc[invalid, ["Latitudine", "Longitudine"]] = None
    df["idimpianto"] = df["idimpianto"].astype(int)
    raw.qc.update(rows_in_scope=len(keep), null_literals=nulls,
                  duplicates_dropped=before - len(df),
                  rows_rejected=len(raw.rejected), rows_written=len(df))
    return Registry(raw.date, raw.source, df.set_index("idimpianto"), national)


def sanify_prices(raw: RawFile, stations: pd.DataFrame | None, national_ids: pd.Index | None,
                  provinces: frozenset[str] | None, fuel_map: pd.DataFrame) -> pd.DataFrame:
    """Clean the in-scope prices of one day and join them to the stations and fuel map.

    `stations` is indexed by station ID and holds the registry columns plus
    `_flags`, `registry_date` and `source_registry` (see process_days).
    """
    ids = {str(i) for i in stations.index} if stations is not None else set()
    if national_ids is not None:
        ids_all = pd.to_numeric(pd.Series([r[0].strip() for r in raw.rows]), errors="coerce")
        raw.qc["orphan_rows"] = int((~ids_all.isin(national_ids)).sum())
    keep = [i for i, r in enumerate(raw.rows)
            if provinces is None or _id_key(r[0]) in ids]
    df, nulls = _clean_frame(raw, keep)
    df = _reject(raw, df, ~df["idimpianto"].fillna("").str.fullmatch(r"\d+"), "bad_idimpianto")
    price = pd.to_numeric(df["prezzo"], errors="coerce")
    df = _reject(raw, df, price.isna(), "bad_prezzo")
    df = _reject(raw, df, ~df["isSelf"].isin(["0", "1"]), "bad_isSelf")
    price = pd.to_numeric(df["prezzo"])
    full = pd.to_datetime(df["dtComu"], format="%d/%m/%Y %H:%M:%S", errors="coerce").fillna(
        pd.to_datetime(df["dtComu"], format="%Y-%m-%d %H:%M:%S", errors="coerce"))  # Dec 2022 fixes
    date_only = pd.to_datetime(df["dtComu"], format="%d/%m/%Y", errors="coerce")
    ts = full.fillna(date_only)
    before = len(df)
    df = df.assign(_ts=ts, _price=price).drop_duplicates(subset=COLUMNS[PRICES])
    df = df.sort_values("_ts", ascending=False, kind="stable")
    dup = df.duplicated(["idimpianto", "descCarburante", "isSelf"])
    df = _reject(raw, df, dup, "duplicate_key_older_dtComu").sort_index()
    dropped = before - len(df)

    extraction = pd.Timestamp(raw.date)
    raw_price = df["prezzo"]
    placeholder = (df["_price"] <= 0.01) | (
        (df["_price"] >= PRICE_RANGE[1]) & raw_price.str.fullmatch(r"(\d)\1*\.\1+"))
    out = pd.DataFrame({
        "extraction_date": raw.date.isoformat(),
        "idimpianto": df["idimpianto"].astype(int),
        "descCarburante": df["descCarburante"],
        "prezzo": df["_price"].map("{:.3f}".format),
        "isSelf": df["isSelf"],
        "dtComu": df["_ts"].dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "source_prices": raw.source,
    }, index=df.index)
    price_flags = _flags(df.index, [
        ("price_row_repaired", pd.Series(df.index.isin(list(raw.repaired)), index=df.index)),
        ("price_placeholder", placeholder),
        ("price_out_of_range", ~placeholder & ~df["_price"].between(*PRICE_RANGE)),
        ("dtcomu_invalid", df["_ts"].isna()),
        ("dtcomu_date_only", full.reindex(df.index).isna() & df["_ts"].notna()),
        ("dtcomu_after_extraction_8am", df["_ts"] > extraction + pd.Timedelta(hours=8)),
        ("dtcomu_older_than_1y", df["_ts"] < extraction - STALE),
        ("fuel_unmapped", ~df["descCarburante"].isin(fuel_map["fuel_name"])),
    ])
    out = out.merge(fuel_map, how="left", left_on="descCarburante", right_on="fuel_name")
    out["_pflags"] = price_flags.to_numpy()
    if stations is not None:
        out = out.merge(stations.rename(columns={"_flags": "_sflags"}), how="left",
                        left_on="idimpianto", right_index=True)
        other_day = out["registry_date"].notna() & (out["registry_date"] != raw.date.isoformat())
        out["_sflags"] = _join_flags(
            out["_sflags"], pd.Series("registry_from_other_day", index=out.index).where(other_day))
    for col in OUT_COLUMNS + ["_sflags"]:
        if col not in out.columns:
            out[col] = None
    out["_sflags"] = out["_sflags"].fillna("").astype(object)
    out.loc[out["registry_date"].isna(), "_sflags"] = "station_missing"
    out["qc_flags"] = _join_flags(out["_pflags"], out["_sflags"])
    out = out.sort_values(["idimpianto", "descCarburante", "isSelf"], kind="stable")
    flags = out["qc_flags"].astype(str).str.split(",").explode()
    counts = flags[flags != ""].value_counts()
    raw.qc.update(rows_in_scope=len(keep), null_literals=nulls, duplicates_dropped=dropped,
                  rows_rejected=len(raw.rejected), rows_written=len(out),
                  row_flags=";".join(f"{k}={v}" for k, v in counts.items()))
    return out[OUT_COLUMNS]


def sanify_day(stations: RawFile | None, prices: RawFile,
               provinces: frozenset[str] | None, fuel_map: pd.DataFrame) -> pd.DataFrame:
    """Sanify and join one day from its own two raw files (no other day is used)."""
    registry = (sanify_registry(stations, provinces)
                if stations is not None and stations.ok else None)
    lookup = (registry.stations.assign(registry_date=registry.date.isoformat(),
                                       source_registry=registry.source)
              if registry is not None else None)
    return sanify_prices(prices, lookup, registry.national_ids if registry else None,
                         provinces, fuel_map)


def write_table(df: pd.DataFrame, dest: Path) -> int:
    """Write sanified rows to dest in the output format (header, short sources)."""
    out = df[OUT_COLUMNS].fillna("").astype(str)
    for col in ("source_prices", "source_registry"):
        out[col] = out[col].map(short_source)
    tmp = dest.with_name(dest.name + ".part")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(HEADER[c] for c in OUT_COLUMNS) + "\n")
        f.writelines("\t".join(row) + "\n" for row in out.itertuples(index=False))
    tmp.replace(dest)
    return len(out)


# ---------------------------------------------------------------- units of work


def load_fuel_map() -> pd.DataFrame:
    """Read docs/fuel_name_map.csv (fuel_name, fuel_class, fuel_standard_name)."""
    return pd.read_csv(FUEL_MAP, dtype=str, keep_default_na=False)


def _iter_tar(path: Path, dataset: str):
    """Yield (name date, member name, bytes) for the daily files of an archive."""
    with tarfile.open(path, "r:gz") as tar:
        for member in tar:
            m = MEMBER.search(member.name)
            if member.isfile() and m and m.group(1) == dataset:
                data = tar.extractfile(member).read()
                yield dt.datetime.strptime(m.group(2), "%Y%m%d").date(), member.name, data


def index_corrections(paths: list[Path]) -> dict[tuple[str, dt.date], tuple[str, bytes]]:
    """Map (dataset, extraction date) to (source, bytes) for every correction file."""
    found: dict[tuple[str, dt.date], tuple[str, bytes]] = {}
    for path in paths:
        try:
            with zipfile.ZipFile(path) as z:
                for name in sorted(z.namelist()):
                    m = MEMBER.search(name)
                    if not m:
                        continue
                    data = z.read(name)
                    day = (_preamble_date(data)
                           or dt.datetime.strptime(m.group(2), "%Y%m%d").date())
                    found[(m.group(1), day)] = (f"correction:{path.name}/{name}", data)
        except (zipfile.BadZipFile, OSError) as e:
            log.warning("correction %s unreadable, skipped: %s", path, e)
    return found


def _quarter_of(day: dt.date) -> tuple[int, int]:
    return day.year, (day.month - 1) // 3 + 1


def _quarter_days(year: int, quarter: int) -> list[dt.date]:
    start = dt.date(year, 3 * quarter - 2, 1)
    end = dt.date(year + (quarter == 4), 1 if quarter == 4 else 3 * quarter + 1, 1)
    return [start + dt.timedelta(n) for n in range((end - start).days)]


def _part_path(cfg: Config, day: dt.date) -> Path:
    return cfg.parts_dir / f"{day.year}" / f"fuel_prices-{day:%Y%m%d}.tsv.gz"


def _write_part(cfg: Config, day: dt.date, df: pd.DataFrame) -> None:
    path = _part_path(cfg, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join("\t".join(row) + "\n" for row in df.fillna("").astype(str).itertuples(index=False))
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=5) as f:
        f.write(body)


def unmapped_fuel_rows(df: pd.DataFrame, unit: str = "") -> pd.DataFrame:
    """Rows of a sanified table whose fuel name is not in docs/fuel_name_map.csv."""
    hit = df[df["qc_flags"].fillna("").str.contains("fuel_unmapped")]
    return hit.assign(unit=unit)[UNMAPPED_COLUMNS]


def warn_unmapped(unmapped: pd.DataFrame, where: str) -> None:
    """Log a warning naming the fuels missing from docs/fuel_name_map.csv."""
    if unmapped.empty:
        return
    names = unmapped["descCarburante"].value_counts()
    log.warning("%s: %d rows with %d fuel names missing from %s: %s", where, len(unmapped),
                len(names), FUEL_MAP.name, ", ".join(f"{n!r} ({c})" for n, c in names.items()))


def _write_qc(cfg: Config, unit: str, qc_rows: list[dict], rejected: list[dict],
              unmapped: pd.DataFrame) -> None:
    folder = cfg.qc_dir / "parts"
    folder.mkdir(parents=True, exist_ok=True)
    qc = pd.DataFrame(qc_rows, columns=QC_COLUMNS)
    for col in QC_COUNTS:
        qc[col] = pd.to_numeric(qc[col]).astype("Int64")
    qc.to_csv(folder / f"{unit}.files.tsv", sep="\t", index=False)
    pd.DataFrame(rejected, columns=REJECTED_COLUMNS).to_csv(
        folder / f"{unit}.rejected.tsv", sep="\t", index=False)
    unmapped.to_csv(folder / f"{unit}.unmapped.tsv", sep="\t", index=False)


def _marker(cfg: Config, unit: str) -> Path:
    return cfg.parts_dir / "_done" / f"{unit}.json"


def _pick_registry(registries: dict[dt.date, Registry], day: dt.date) -> Registry | None:
    """Return the registry of `day`, else the closest earlier one, else the closest later."""
    if day in registries:
        return registries[day]
    earlier = [d for d in registries if d < day]
    later = [d for d in registries if d > day]
    return registries[max(earlier)] if earlier else registries[min(later)] if later else None


def process_days(cfg: Config, unit: str, days: list[dt.date], stations: Iterable[RawFile],
                 prices: Iterable[RawFile], fuel_map: pd.DataFrame,
                 replace_live: bool = False) -> tuple[int, set[dt.date]]:
    """QC, sanify and join the days of one unit, one file at a time.

    `stations` and `prices` yield the parsed raw files (they may be generators
    that read an archive lazily): every registry is sanified first, then each
    price file is joined to the registry of its day and written as a part, so
    only one raw file is in memory at a time.

    A day without a usable registry uses the closest one of the unit. With a
    province scope, a station missing from its day's registry but listed on
    another day of the unit is taken from that day (flag registry_from_other_day),
    since without a registry row its province is unknown.

    When a unit holds two files for the same day (archives have duplicate
    members), the later usable file is used, as tar extraction would leave it;
    the file it replaces gets status 'superseded'. An unusable later file
    never displaces a usable one.

    Return the rows written and the days whose part was written. A day whose
    price file is unusable loses its old part, unless it comes from a live file
    and `replace_live` is False.
    """
    qc_rows: list[dict] = []
    rejected: list[dict] = []
    unmapped: dict[dt.date, pd.DataFrame] = {}  # last version of each day (days can be redone)
    seen: dict[str, set[dt.date]] = {STATIONS: set(), PRICES: set()}

    in_use: dict[tuple[str, dt.date], dict] = {}  # QC row of the file used for each day

    def record(raw: RawFile) -> dict:
        day = raw.date.isoformat()
        row = dict(raw.qc, unit=unit, extraction_date=day)
        qc_rows.append(row)
        rejected.extend(dict(unit=unit, extraction_date=day, dataset=raw.dataset,
                             source=raw.source, reason=reason, raw_line=line)
                        for reason, line in raw.rejected)
        raw.rows.clear()
        return row

    def note(raw: RawFile, text: str) -> None:
        raw.qc["note"] = "; ".join(filter(None, [raw.qc.get("note"), text]))
        log.warning("%s: %s %s", unit, raw.source, text)

    def to_use(raw: RawFile) -> bool:
        """Say whether `raw` is the file to use for its day (so far)."""
        if raw.date not in days:
            raw.qc["status"] = "outside_unit"
            note(raw, f"{raw.date} is not in {unit}")
            return False
        seen[raw.dataset].add(raw.date)
        prev = in_use.get((raw.dataset, raw.date))
        if prev is None:
            return raw.ok
        if not raw.ok:
            note(raw, f"another file for {raw.date} is used: {prev['source']}")
            return False
        prev.update(status="superseded",
                    note="; ".join(filter(None, [prev.get("note"), f"replaced by {raw.source}"])))
        note(raw, f"replaces an earlier file for {raw.date}: {prev['source']}")
        return True

    registries: dict[dt.date, Registry] = {}
    for raw in stations:
        use = to_use(raw)
        if use:
            registries[raw.date] = sanify_registry(raw, cfg.provinces)
        row = record(raw)
        if use:
            in_use[(STATIONS, raw.date)] = row

    def table(reg: Registry) -> pd.DataFrame:
        return reg.stations.assign(registry_date=reg.date.isoformat(), source_registry=reg.source)

    known = None
    if cfg.provinces is not None and registries:
        known = pd.concat([table(registries[d]) for d in sorted(registries)])
        known = known[~known.index.duplicated(keep="last")]
    rows = 0
    written: dict[dt.date, int] = {}
    for raw in prices:
        use = to_use(raw)
        if use:
            reg = _pick_registry(registries, raw.date)
            lookup = None
            if reg is not None:
                lookup = table(reg)
                if known is not None:
                    lookup = pd.concat([lookup, known[~known.index.isin(lookup.index)]])
            national = reg.national_ids if reg is not None and reg.date == raw.date else None
            df = sanify_prices(raw, lookup, national, cfg.provinces, fuel_map)
            _write_part(cfg, raw.date, df)
            unmapped[raw.date] = unmapped_fuel_rows(df, unit)
            rows += len(df) - written.get(raw.date, 0)
            written[raw.date] = len(df)
        elif (raw.date in days and raw.date not in written
              and (replace_live or not _marker(cfg, f"live-{raw.date:%Y%m%d}").exists())):
            _part_path(cfg, raw.date).unlink(missing_ok=True)
        row = record(raw)
        if use:
            in_use[(PRICES, raw.date)] = row
    for day in days:
        for dataset in (STATIONS, PRICES):
            if day not in seen[dataset]:
                qc_rows.append(dict(unit=unit, extraction_date=day.isoformat(),
                                    dataset=dataset, status="missing_file"))
    qc_rows.sort(key=lambda r: (r["extraction_date"], r.get("dataset", "")))
    all_unmapped = pd.concat([unmapped[d] for d in sorted(unmapped)] or
                             [pd.DataFrame(columns=UNMAPPED_COLUMNS)], ignore_index=True)
    warn_unmapped(all_unmapped, unit)
    _write_qc(cfg, unit, qc_rows, rejected, all_unmapped)
    return rows, set(written)


def _check_archive(cfg: Config, dataset: str, year: int, quarter: int) -> Path | None:
    """Download an archive and read it through once; download again if it is corrupt."""
    for attempt in (1, 2):
        path = download_archive(cfg, dataset, year, quarter)
        if path is None:
            return None
        try:
            with tarfile.open(path, "r:gz") as tar:
                for _ in tar:
                    pass
            return path
        except (tarfile.TarError, EOFError, OSError, zlib.error) as e:
            log.warning("%s: corrupt archive (%s)%s", path, e,
                        ", downloading it again" if attempt == 1 else "")
            path.unlink()
    raise OSError(f"{dataset} {year} Q{quarter}: archive corrupt twice")


def _archive_files(path: Path, dataset: str, days: list[dt.date],
                   corrections: dict[tuple[str, dt.date], tuple[str, bytes]]) -> Iterator[RawFile]:
    """Yield the parsed daily files of an archive, with the corrections applied."""
    fixes = {d: v for (ds, d), v in corrections.items() if ds == dataset and d in days}
    prefix = f"archive:{dataset}/{path.name}"
    for name_date, member, data in _iter_tar(path, dataset):
        raw = parse_raw(data, dataset, f"{prefix}:{Path(member).name}", name_date)
        if raw.date in fixes:
            source, fixed = fixes.pop(raw.date)
            new = parse_raw(fixed, dataset, source, raw.date)
            same = " (identical rows)" if new.rows == raw.rows else " (rows differ)"
            new.qc["note"] = f"replaces {raw.source}{same}"
            raw = new
        yield raw
    for day, (source, fixed) in sorted(fixes.items()):
        raw = parse_raw(fixed, dataset, source, day)
        raw.qc["note"] = "replaces a day missing from the archive"
        yield raw


def build_quarter(cfg: Config, year: int, quarter: int,
                  corrections: dict[tuple[str, dt.date], tuple[str, bytes]]) -> str:
    """Download, QC, sanify and join one archived quarter. Return a status line."""
    unit = f"{year}_{quarter}"
    days = _quarter_days(year, quarter)
    fixes = sorted(src for (_, d), (src, _) in corrections.items() if d in days)
    marker = _marker(cfg, unit)
    if marker.exists() and not cfg.force:
        if json.loads(marker.read_text()).get("corrections") == fixes:
            return f"{unit}: already built"
    t0 = time.time()
    paths = {}
    for dataset in (STATIONS, PRICES):
        paths[dataset] = _check_archive(cfg, dataset, year, quarter)
        if paths[dataset] is None:
            return f"{unit}: not archived yet"
    rows, covered = process_days(
        cfg, unit, days,
        _archive_files(paths[STATIONS], STATIONS, days, corrections),
        _archive_files(paths[PRICES], PRICES, days, corrections),
        load_fuel_map())
    for day in covered:  # archived days supersede the live files of the same day
        _marker(cfg, f"live-{day:%Y%m%d}").unlink(missing_ok=True)
        for kind in ("files", "rejected", "unmapped"):
            (cfg.qc_dir / "parts" / f"live-{day:%Y%m%d}.{kind}.tsv").unlink(missing_ok=True)
        for dataset in (STATIONS, PRICES):
            (cfg.raw_dir / "live" / f"{dataset}-{day:%Y%m%d}.csv").unlink(missing_ok=True)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(dict(unit=unit, corrections=fixes, rows=rows,
                                      sources=[str(p.name) for p in paths.values()],
                                      built=dt.datetime.now(ROME).isoformat(timespec="seconds"))))
    if not cfg.keep_raw:
        for path in paths.values():
            path.unlink(missing_ok=True)
    return f"{unit}: {rows} rows in {time.time() - t0:.0f} s"


def live_files(cfg: Config) -> dict[tuple[str, dt.date], Path]:
    """Live national files in data/raw/live/ and in data/ (saved by src/ingest.py)."""
    found: dict[tuple[str, dt.date], Path] = {}
    pattern = re.compile(rf"({PRICES}|{STATIONS})-\d{{8}}")
    for folder in (cfg.raw_dir / "live", cfg.data_dir):
        for path in sorted(folder.glob("*.csv")):
            m = pattern.fullmatch(path.stem)
            if not m:
                continue
            with open(path, "rb") as f:
                day = _preamble_date(f.read(60))
            if day is not None:
                found.setdefault((m.group(1), day), path)
    return found


def build_live(cfg: Config, corrections: dict[tuple[str, dt.date], tuple[str, bytes]],
               start: dt.date, end: dt.date, pending: set[tuple[int, int]]) -> list[str]:
    """Build the days of the `pending` (not archived) quarters, from live files and corrections."""
    files = live_files(cfg)
    days = sorted({d for (_, d) in [*files, *corrections]
                   if start <= d <= end and _quarter_of(d) in pending})
    out = []
    fuel_map = load_fuel_map()
    for day in days:
        unit = f"live-{day:%Y%m%d}"
        sources = sorted([str(p) for (_, d), p in files.items() if d == day]
                         + [src for (_, d), (src, _) in corrections.items() if d == day])
        marker = _marker(cfg, unit)
        if marker.exists() and json.loads(marker.read_text()).get("sources") == sources and not cfg.force:
            continue
        raws: dict[str, list[RawFile]] = {STATIONS: [], PRICES: []}
        for dataset in (STATIONS, PRICES):
            if (dataset, day) in corrections:
                source, data = corrections[(dataset, day)]
            elif (dataset, day) in files:
                path = files[(dataset, day)]
                source, data = f"live:{path.relative_to(cfg.data_dir)}", path.read_bytes()
            else:
                continue
            raws[dataset].append(parse_raw(data, dataset, source, day))
        rows, _ = process_days(cfg, unit, [day], raws[STATIONS], raws[PRICES], fuel_map,
                               replace_live=True)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(dict(unit=unit, sources=sources, rows=rows)))
        out.append(f"{unit}: {rows} rows")
    return out


# ---------------------------------------------------------------- concatenation


def short_source(source: str) -> str:
    """Shorten a source for the output tables, e.g. 'archive:2017_4'.

    The parts and the QC tables keep the full form, e.g.
    'archive:prezzo_alle_8/2017_4_tr.tar.gz:prezzo_alle_8-20171001.csv'.
    """
    kind, _, rest = source.partition(":")
    if kind == "archive":
        m = re.search(r"(\d{4}_\d)_tr\.tar\.gz", rest)
        return f"archive:{m.group(1)}" if m else source
    if kind == "correction":
        return f"correction:{rest.split('/')[0]}"
    if kind == "live":
        return f"live:{Path(rest).name}"
    return source


def _assemble(parts: list[Path], dest: Path) -> int:
    """Write the header and the rows of `parts` to dest, with short sources."""
    sources = [OUT_COLUMNS.index("source_prices"), OUT_COLUMNS.index("source_registry")]
    tmp = dest.with_name(dest.name + ".part")
    rows = 0
    with open(tmp, "w", encoding="utf-8", newline="\n") as out:
        out.write("\t".join(HEADER[c] for c in OUT_COLUMNS) + "\n")
        for part in parts:
            with gzip.open(part, "rt", encoding="utf-8") as f:
                for line in f:
                    values = line.rstrip("\n").split("\t")
                    for i in sources:
                        values[i] = short_source(values[i])
                    out.write("\t".join(values) + "\n")
                    rows += 1
    tmp.replace(dest)
    return rows


def check_format(sample: Path = SAMPLE) -> None:
    """Fail if the output columns differ from the header of docs/db_sample.tsv."""
    if not sample.exists():
        log.warning("%s not found: output format not checked", sample)
        return
    with open(sample, encoding="utf-8") as f:
        expected = f.readline().rstrip("\n").split("\t")
    actual = [HEADER[c] for c in OUT_COLUMNS]
    if actual != expected:
        raise RuntimeError(f"output columns {actual} differ from {sample.name} {expected}: "
                           "update the sample (--write-sample) only if the change is intended")


def write_sample(cfg: Config, first: dt.date, n_days: int = 7, dest: Path = SAMPLE) -> int:
    """Write `n_days` built days from `first` to docs/db_sample.tsv, in the output format."""
    days = [first + dt.timedelta(n) for n in range(n_days)]
    parts = [_part_path(cfg, d) for d in days]
    missing = [d.isoformat() for d, p in zip(days, parts, strict=True) if not p.exists()]
    if missing:
        raise FileNotFoundError(f"days not built yet: {', '.join(missing)}")
    rows = _assemble(parts, dest)
    log.info("%s: %d rows, %s to %s", dest, rows, days[0], days[-1])
    return rows


def concatenate(cfg: Config, output: Path, single: bool = False) -> int:
    """Assemble the daily parts into one TSV per quarter, and the QC parts into data/qc/.

    The quarter files are output/fuel_prices_YYYY_QN.tsv; only those whose
    parts changed since they were written are rewritten. With `single`, all
    the parts are also written to one file, output.tsv.
    """
    check_format()
    parts = sorted(cfg.parts_dir.glob("*/fuel_prices-*.tsv.gz"))
    if not parts:
        log.error("no daily parts in %s: %s left unchanged", cfg.parts_dir, output)
        return 0
    by_quarter: dict[tuple[int, int], list[Path]] = {}
    for part in parts:
        day = dt.datetime.strptime(part.name[12:20], "%Y%m%d").date()
        by_quarter.setdefault(_quarter_of(day), []).append(part)
    output.mkdir(parents=True, exist_ok=True)
    rows = written = 0
    expected = set()
    for (year, q), quarter_parts in sorted(by_quarter.items()):
        dest = output / f"fuel_prices_{year}_Q{q}.tsv"
        expected.add(dest.name)
        newest = max(p.stat().st_mtime for p in quarter_parts)
        if dest.exists() and dest.stat().st_mtime >= newest and not cfg.force:
            rows += sum(1 for _ in open(dest, encoding="utf-8")) - 1
            continue
        rows += _assemble(quarter_parts, dest)
        written += 1
    for stale in output.glob("fuel_prices_*.tsv"):
        if stale.name not in expected:
            stale.unlink()
    log.info("%s: %d rows in %d quarter files (%d rewritten)", output, rows, len(by_quarter), written)
    if single:
        single_path = output.with_suffix(".tsv")
        log.info("%s: %d rows", single_path, _assemble(parts, single_path))
    for kind in ("files", "rejected", "unmapped"):
        frames = [pd.read_csv(p, sep="\t", dtype=str, keep_default_na=False)
                  for p in sorted((cfg.qc_dir / "parts").glob(f"*.{kind}.tsv"))]
        if frames:
            # the unmapped-fuels report has no `dataset` column
            order = ["extraction_date", "descCarburante" if kind == "unmapped" else "dataset"]
            qc = pd.concat(frames, ignore_index=True).sort_values(order, kind="stable")
            name = {"files": "qc_files.tsv", "rejected": "rejected_rows.tsv",
                    "unmapped": "unmapped_fuels.tsv"}[kind]
            if kind == "unmapped":
                if qc.empty:
                    (cfg.qc_dir / name).unlink(missing_ok=True)
                    continue
                warn_unmapped(qc, f"{cfg.qc_dir / name}")
            qc.to_csv(cfg.qc_dir / name, sep="\t", index=False)
    return rows


# ---------------------------------------------------------------- main


def quarters(start: dt.date, end: dt.date) -> list[tuple[int, int]]:
    """Archive quarters overlapping [start, end], up to the last finished quarter."""
    last = _quarter_of(dt.datetime.now(ROME).date())
    out = []
    year, q = max(FIRST_QUARTER, _quarter_of(start))
    while (year, q) < last and (year, q) <= _quarter_of(end):
        out.append((year, q))
        year, q = (year + 1, 1) if q == 4 else (year, q + 1)
    return out


def build(cfg: Config, output: Path, start: dt.date, end: dt.date, jobs: int = 1,
          concat_only: bool = False, single: bool = False) -> list[str]:
    """Run the whole pipeline: every source, then the concatenation.

    Return the units that failed (they are retried on the next run).
    """
    failed: list[str] = []
    if not concat_only:
        corrections = index_corrections(download_corrections(cfg))
        download_live(cfg)
        todo = quarters(start, end)
        pending = {_quarter_of(dt.datetime.now(ROME).date())}
        log.info("scope %s: %d quarters to check", cfg.scope, len(todo))
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(build_quarter, cfg, y, q, corrections): (y, q) for y, q in todo}
            for future in as_completed(futures):
                try:
                    result = future.result()
                    log.info(result)
                    if result.endswith("not archived yet"):
                        pending.add(futures[future])
                except Exception:  # keep going: the quarter is retried on the next run
                    log.exception("%s_%s failed", *futures[future])
                    failed.append("{}_{}".format(*futures[future]))
        for line in build_live(cfg, corrections, start, end, pending):
            log.info(line)
    concatenate(cfg, output, single)
    if failed:
        log.error("failed units (re-run to retry): %s", ", ".join(sorted(failed)))
    return failed


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--provinces", nargs="+", metavar="CODE",
                       help=f"stations in these provinces (default: FVG, {' '.join(FVG_PROVINCES)})")
    scope.add_argument("--national", action="store_true", help="every station in Italy")
    parser.add_argument("--from", dest="start", type=dt.date.fromisoformat,
                        default=dt.date(2015, 1, 1), help="first extraction date to process")
    parser.add_argument("--to", dest="end", type=dt.date.fromisoformat,
                        default=dt.date(2100, 1, 1), help="last extraction date to process")
    parser.add_argument("--jobs", type=int, default=1, help="quarters processed in parallel")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--output", type=Path, default=None,
                        help="folder of the quarter files (default: "
                             "<data-dir>/fuel_prices_database[-<scope>])")
    parser.add_argument("--single", action="store_true",
                        help="also write every row to one file, <output>.tsv")
    parser.add_argument("--keep-raw", action="store_true", help="keep the quarterly archives")
    parser.add_argument("--force", action="store_true", help="rebuild units already built")
    parser.add_argument("--concat-only", action="store_true", help="only assemble the output files")
    parser.add_argument("--write-sample", type=dt.date.fromisoformat, metavar="FIRST_DAY",
                        help="only write 7 built days from FIRST_DAY to docs/db_sample.tsv")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    provinces = (None if args.national else
                 frozenset(p.strip().upper() for p in (args.provinces or FVG_PROVINCES)))
    cfg = Config(provinces, args.data_dir, args.keep_raw, args.force)
    suffix = "" if provinces == frozenset(FVG_PROVINCES) else f"-{cfg.scope}"
    output = args.output or cfg.data_dir / f"fuel_prices_database{suffix}"
    if args.write_sample:
        write_sample(cfg, args.write_sample)
        return
    if build(cfg, output, args.start, args.end, args.jobs, args.concat_only, args.single):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
