"""Apply hand-checked corrections of station details on top of MIMIT's registry.

The raw MIMIT files are never modified. Corrections found by checking stations
by hand (Google Maps, the brand's station finder, OpenStreetMap) are recorded
in docs/station_corrections.csv, one row per station and field:

    station_id, field, registry_value, corrected_value, source, checked_on, note

- field: address, municipality, latitude, longitude, or `verified` (a station
  checked by eye that needs no change; corrected_value says what was found);
- registry_value: the value the correction replaces. If the registry changes
  (MIMIT fixed it, or the station moved), the correction no longer matches and
  is skipped, so an old correction never overwrites newer data;
- corrected_value: empty while pending (e.g. coordinates still to be copied
  from Google Maps); pending rows are listed but not applied.

Usage (in a notebook):
    from station_corrections import apply_corrections, load_corrections
    p = apply_corrections(p, columns={"lat": "latitude", "lon": "longitude"})

From the command line, list the corrections and their status:
    python src/station_corrections.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

CORRECTIONS = Path(__file__).resolve().parent.parent / "docs" / "station_corrections.csv"
FIELDS = ("address", "municipality", "latitude", "longitude")
NUMERIC = ("latitude", "longitude")


def load_corrections(path: Path | str = CORRECTIONS) -> pd.DataFrame:
    """The corrections table, with a status column: applied-ready, pending or verified."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    df["station_id"] = df["station_id"].astype(int)
    df["status"] = [
        "verified" if f == "verified" else "pending" if not v.strip() else "ready"
        for f, v in zip(df["field"], df["corrected_value"])
    ]
    return df


def _same(a, b, field: str) -> bool:
    if field in NUMERIC:
        try:
            return abs(float(a) - float(b)) < 1e-5
        except (TypeError, ValueError):
            return False
    return " ".join(str(a).upper().split()) == " ".join(str(b).upper().split())


def apply_corrections(df: pd.DataFrame, columns: dict[str, str] | None = None, id_col: str = "station_id",
                      path: Path | str = CORRECTIONS, verbose: bool = True) -> pd.DataFrame:
    """Return a copy of df with the ready corrections applied.

    df has one row per price or per station; `id_col` is the station ID, as a
    column or as the index. `columns` maps df's column names to the correction
    fields when they differ (e.g. {"lat": "latitude", "lon": "longitude"}).
    A correction is applied only where df still holds its registry_value.
    """
    to_field = {c: c for c in FIELDS} | (columns or {})
    by_field = {f: c for c, f in to_field.items() if c in df.columns}
    out = df.copy()
    ids = out.index if id_col not in out.columns else out[id_col]
    ids = pd.Series(ids, index=out.index).astype(int)
    fixes = load_corrections(path)
    for _, fix in fixes[fixes["status"] == "ready"].iterrows():
        col = by_field.get(fix["field"])
        if col is None:
            continue
        rows = ids == fix["station_id"]
        match = rows.copy()  # compare only the station's own rows
        match[rows] = out.loc[rows, col].map(lambda v: _same(v, fix["registry_value"], fix["field"]))
        value = float(fix["corrected_value"]) if fix["field"] in NUMERIC else fix["corrected_value"]
        out.loc[match, col] = value
        if verbose and rows.any():
            state = "applied" if match.any() else "skipped (registry value has changed)"
            print(f"station {fix['station_id']} {fix['field']}: {state}")
    if verbose:
        pending = fixes[(fixes["status"] == "pending") & fixes["station_id"].isin(set(ids))]
        for _, fix in pending.iterrows():
            print(f"station {fix['station_id']} {fix['field']}: pending ({fix['source']})")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--path", type=Path, default=CORRECTIONS)
    args = parser.parse_args()
    with pd.option_context("display.max_colwidth", 60, "display.width", 200):
        print(load_corrections(args.path)[["station_id", "field", "registry_value", "corrected_value", "status"]])


if __name__ == "__main__":
    main()
