"""Curate raw MIMIT files from data/ into data/curated/, following docs/fuel_prices_metadata.yaml.

Raw files are never modified. Edits applied:

- anagrafica: remove the "| gestori.prezzibenzina.it" artifact that injects an
  unescaped '|' into names; strip wrapping/unbalanced '"' quotes
  (quotes inside company names are kept: read with csv.QUOTE_NONE).
- all text: tabs and repeated spaces collapsed, values stripped, '' -> null.
- `idImpianto` renamed to `idimpianto` as in the docs.
- rows sorted as declared in the docs (case-insensitive).
- output named by the extraction date in the preamble, not the publication
  date: data/curated/<dataset>-YYYYMMDD.csv (UTF-8, '|' delimiter, preamble kept).

Values are not otherwise changed (fuel names, outlier prices, stale timestamps
are reported by src/validate.py, not fixed).

Options mirror src/ingest.py, so the same flags pick the files ingest saved:
`--date` is the extraction date (raw file name; default: the latest date for
which all the datasets are in data/), `--provinces`/`--fvg` select the
filtered files (<dataset>-YYYYMMDD-<PROV_PROV...>.csv). The province suffix is
kept in the curated file name.

Usage:
    python src/curate.py                          # latest files in data/
    python src/curate.py --date 2026-09-24
    python src/curate.py --fvg                    # files from ingest.py --fvg
    python src/curate.py --provinces TS UD --datasets prezzo_alle_8
    python src/curate.py data/prezzo_alle_8-20261201.csv   # explicit files
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import re
from pathlib import Path

import pandas as pd
from ingest import DATASETS, FVG_PROVINCES

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PREAMBLE = re.compile(r"Estrazione del (\d{4}-\d{2}-\d{2})")
FILE_NAME = re.compile(r"(?P<dataset>[a-z_0-9]+?)-(?P<date>\d{8})(?P<suffix>-[A-Z_]+)?")
ARTIFACT = re.compile(r"\s*\|+\s*gestori\.prezzibenzina\.it")
SORT_KEYS = {
    "anagrafica_impianti_attivi": ["Provincia", "Comune", "Nome Impianto"],
    "prezzo_alle_8": ["idimpianto"],
}


def parse_name(path: Path) -> tuple[str, str, str]:
    """Split '<dataset>-YYYYMMDD[-PROV_...]' into (dataset, date, suffix)."""
    m = FILE_NAME.fullmatch(path.stem)
    if not m:
        raise ValueError(f"{path.name}: expected <dataset>-YYYYMMDD[-PROV_...].csv")
    return m["dataset"], m["date"], m["suffix"] or ""


def _fix_quotes(value: str) -> str:
    n = value.count('"')
    if n == 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    elif n % 2:
        value = value.strip('"')
    return value.strip()


def clean_text(s: pd.Series) -> pd.Series:
    """Collapse whitespace, fix quotes, and turn empty strings into nulls."""
    s = s.str.replace(r"\s+", " ", regex=True).str.strip().map(_fix_quotes)
    return s.replace("", pd.NA)


def read_raw(path: Path) -> tuple[str, pd.DataFrame, dict[str, int]]:
    """Return (extraction date, cleaned frame, edit counts) for a raw file."""
    text = path.read_text(encoding="utf-8")
    first, _, body = text.partition("\n")
    m = PREAMBLE.fullmatch(first.strip())
    if not m:
        raise ValueError(f"{path}: unexpected preamble {first!r}")
    if "|" not in body.partition("\n")[0]:
        raise ValueError(f"{path}: header is not '|'-delimited (older ';' files not supported)")
    stats = {"artifact_removed": len(ARTIFACT.findall(body))}
    body = ARTIFACT.sub("", body)
    df = pd.read_csv(io.StringIO(body), sep="|", dtype=str, keep_default_na=False,
                     quoting=csv.QUOTE_NONE)
    df = df.rename(columns={"idImpianto": "idimpianto"})
    for col in df.columns:
        before = df[col]
        df[col] = clean_text(before)
        stats[f"text_changed:{col}"] = int((before != df[col].fillna("")).sum())
    return m.group(1), df, {k: v for k, v in stats.items() if v}


def raw_paths(
    date: dt.date | str | None = None,
    datasets: tuple[str, ...] | list[str] = DATASETS,
    data_dir: Path | str = DATA_DIR,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    """Paths of the raw files ingest.download() saves for the same arguments.

    With no date, the latest extraction date for which all `datasets` exist.
    """
    data_dir = Path(data_dir)
    suffix = "-" + "_".join(sorted({p.strip().upper() for p in provinces})) if provinces else ""
    if date is None:
        found: dict[str, set[str]] = {}
        for path in data_dir.glob("*.csv"):
            m = FILE_NAME.fullmatch(path.stem)
            if m and (m["suffix"] or "") == suffix:
                found.setdefault(m["dataset"], set()).add(m["date"])
        common = set.intersection(*(found.get(d, set()) for d in datasets))
        if not common:
            raise FileNotFoundError(
                f"no {', '.join(datasets)} files{' with suffix ' + suffix if suffix else ''} "
                f"in {data_dir} (run src/ingest.py with the same options)")
        return [data_dir / f"{d}-{max(common)}{suffix}.csv" for d in datasets]
    if isinstance(date, str):
        date = dt.date.fromisoformat(date)
    return [data_dir / f"{d}-{date:%Y%m%d}{suffix}.csv" for d in datasets]


def curate(path: Path, out_dir: Path | None = None) -> Path:
    """Curate one raw file and return the output path."""
    dataset, _, suffix = parse_name(path)
    out_dir = Path(out_dir) if out_dir else path.parent / "curated"
    date, df, stats = read_raw(path)
    keys = SORT_KEYS[dataset]
    if dataset == "prezzo_alle_8":
        df = df.sort_values(keys, key=lambda s: s.astype(int), kind="stable")
    else:
        df = df.sort_values(keys, key=lambda s: s.fillna("").str.casefold(), kind="stable")
    if dataset == "prezzo_alle_8":
        df["prezzo"] = df["prezzo"].astype(float).map("{:.3f}".format)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{dataset}-{date.replace('-', '')}{suffix}.csv"
    lines = [f"Estrazione del {date}", "|".join(df.columns)]
    lines += ["|".join(row) for row in df.fillna("").itertuples(index=False)]
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{path.name} -> {dest} ({len(df)} rows) {stats}")
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path, help="explicit raw files (overrides the options)")
    parser.add_argument("--date", type=dt.date.fromisoformat, default=None,
                        help="extraction date YYYY-MM-DD, as in ingest.py (default: latest in data-dir)")
    parser.add_argument("--datasets", nargs="+", choices=DATASETS, default=list(DATASETS))
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--out-dir", type=Path, default=None, help="default: <data-dir>/curated")
    prov = parser.add_mutually_exclusive_group()
    prov.add_argument("--provinces", nargs="+", metavar="CODE",
                      help="curate the files saved by ingest.py --provinces CODE ...")
    prov.add_argument("--fvg", action="store_const", dest="provinces", const=list(FVG_PROVINCES),
                      help=f"shorthand for --provinces {' '.join(FVG_PROVINCES)}")
    args = parser.parse_args()
    try:
        files = args.files or raw_paths(args.date, args.datasets, args.data_dir, args.provinces)
    except FileNotFoundError as e:
        raise SystemExit(f"Error: {e}")
    missing = [p for p in files if not p.exists()]
    if missing:
        raise SystemExit(f"Error: not found: {', '.join(map(str, missing))} (run src/ingest.py with the same options)")
    try:
        for path in files:
            curate(path, args.out_dir)
    except ValueError as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
