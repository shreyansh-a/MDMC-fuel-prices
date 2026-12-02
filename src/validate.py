"""Check MIMIT files against docs/fuel_prices_metadata.yaml.

FAIL = breaks the documented format; WARN = allowed but worth knowing.
Exit code 1 if any FAIL.

Usage:
    python src/validate.py data/curated/*.csv
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from pathlib import Path

import pandas as pd
import yaml
from curate import parse_name

SPEC = Path(__file__).resolve().parent.parent / "docs" / "fuel_prices_metadata.yaml"
FUEL_MAP = SPEC.parent / "fuel_name_map.csv"
PRICE_RANGE = (0.5, 5.0)


def validate(path: Path, spec: dict) -> list[tuple[str, str, str]]:
    """Return (status, check, detail) tuples for one file."""
    out = []

    def check(ok: bool, name: str, detail: str = "", warn: bool = False) -> None:
        out.append(("PASS" if ok else "WARN" if warn else "FAIL", name, detail))

    dataset, date, suffix = parse_name(path)
    fspec = next(f for f in spec["files"] if f["file_name"] == f"{dataset}.csv")
    cols = [c["name"] for c in fspec["columns"]]
    try:
        text = path.read_text(encoding="utf-8")
        check(True, "encoding utf-8")
    except UnicodeDecodeError as e:
        check(False, "encoding utf-8", str(e))
        return out
    lines = text.splitlines()
    m = re.fullmatch(r"Estrazione del (\d{4}-\d{2}-\d{2})", lines[0])
    check(bool(m), "preamble", lines[0])
    extracted = pd.Timestamp(m.group(1)) if m else None
    header = lines[1].split("|")
    check(header == cols, "header names", "" if header == cols else f"{header}")
    bad = sum(line.count("|") != len(cols) - 1 for line in lines[2:])
    check(not bad, "delimiter '|' field count", f"{bad} malformed rows")
    df = pd.read_csv(io.StringIO("\n".join(lines[1:])), sep="|", dtype=str,
                     keep_default_na=False, quoting=csv.QUOTE_NONE, on_bad_lines="skip")
    df.columns = cols if len(df.columns) == len(cols) else df.columns
    quoted = int(sum(df[c].str.startswith('"').sum() for c in df.columns))
    check(not quoted, "no field starts with '\"'", f"{quoted} fields; read with QUOTE_NONE", warn=True)
    for c in fspec["columns"]:
        name, s = c["name"], df[c["name"]]
        empty = s == ""
        if c.get("nullable") is False:
            check(not empty.any(), f"{name} not null", f"{int(empty.sum())} empty")
        v = s[~empty]
        dtype = c["dtype"]
        if dtype in ("int64", "int8", "float64"):
            num = pd.to_numeric(v, errors="coerce")
            bad = int(num.isna().sum())
            if dtype != "float64":
                bad += int((num.notna() & (num % 1 != 0)).sum())
            check(not bad, f"{name} is {dtype}", f"{bad} invalid")
            if "valid_range" in c:
                lo, hi = c["valid_range"]
                n = int((~num.between(lo, hi) & num.notna()).sum())
                check(not n, f"{name} in [{lo}, {hi}]", f"{n} outside")
            if "precision_decimals" in c:
                n = int((v.str.split(".").str[1].fillna("").str.len() != c["precision_decimals"]).sum())
                check(not n, f"{name} has {c['precision_decimals']} decimals", f"{n} differ")
        if "allowed_values" in c:
            allowed = {str(a["value"]) for a in c["allowed_values"]}
            extra = sorted(set(v) - allowed)
            check(not extra, f"{name} allowed values", f"{extra[:5]}")
        if dtype == "datetime":
            ts = pd.to_datetime(v, format=c["format"], errors="coerce")
            check(not ts.isna().any(), f"{name} format {c['format']}", f"{int(ts.isna().sum())} invalid")
            if extracted is not None:
                late = int((ts > extracted + pd.Timedelta(hours=8)).sum())
                old = int((ts < extracted - pd.Timedelta(days=365)).sum())
                check(not late, f"{name} <= extraction 08:00", f"{late} later", warn=True)
                check(not old, f"{name} within 1 year", f"{old} older", warn=True)
        if dtype == "string":
            ws = int((v != v.str.strip()).sum() + v.str.contains(r"\s{2,}|\t").sum())
            check(not ws, f"{name} whitespace clean", f"{ws} values", warn=True)
        if "standard_values" in c:
            std = {x["it"] for x in c["standard_values"]}
            n = int((~v.isin(std)).sum())
            check(not n, f"{name} standard values", f"{n} rows, {v[~v.isin(std)].nunique()} other names", warn=True)
            if FUEL_MAP.exists():
                mapped = set(pd.read_csv(FUEL_MAP, dtype=str)["fuel_name"])
                unmapped = sorted(set(v) - mapped)
                check(not unmapped, f"{name} in {FUEL_MAP.name}", f"unmapped: {unmapped[:5]}", warn=True)
    if dataset == "prezzo_alle_8":
        p = pd.to_numeric(df["prezzo"], errors="coerce")
        n = int((~p.between(*PRICE_RANGE)).sum())
        check(not n, f"prezzo in plausible {PRICE_RANGE}", f"{n} rows", warn=True)
    pk = fspec["keys"]["primary"]
    dup = int(df.duplicated(pk).sum())
    check(not dup, f"primary key {pk} unique", f"{dup} duplicates")
    keys = fspec["sort_order"]["keys"]
    if keys == ["idimpianto"]:
        ok = pd.to_numeric(df["idimpianto"]).is_monotonic_increasing
    else:
        k = list(zip(*(df[c].str.casefold() for c in keys)))
        ok = k == sorted(k)
    check(ok, f"sorted by {keys}")
    for fk in fspec["keys"].get("foreign", []):
        ref = path.with_name(f"{Path(fk['references']['file']).stem}-{date}{suffix}.csv")
        if ref.exists():
            ref_ids = set(pd.read_csv(ref, sep="|", skiprows=1, usecols=[0], dtype=str,
                                      quoting=csv.QUOTE_NONE).iloc[:, 0])
            n = int((~df[fk["column"]].isin(ref_ids)).sum())
            check(not n, f"FK {fk['column']} -> {ref.name}", f"{n} orphan rows")
        else:
            check(False, f"FK {fk['column']}", f"{ref.name} not found", warn=True)
    if dataset == "anagrafica_impianti_attivi" and suffix:
        wanted = set(suffix[1:].split("_"))
        extra = sorted(set(df["Provincia"]) - wanted)
        check(not extra, f"Provincia within file filter {sorted(wanted)}", f"{extra[:5]}")
    if dataset == "anagrafica_impianti_attivi":
        codes = bool(df["Provincia"].str.fullmatch(r"[A-Z]{2}").all())
        check(not codes, "Provincia is a name (per docs)", "values are 2-letter codes", warn=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    failed = False
    for path in args.files:
        print(f"\n== {path}")
        for status, name, detail in validate(path, spec):
            failed |= status == "FAIL"
            print(f"  {status}  {name}" + (f"  ({detail})" if status != "PASS" and detail else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
