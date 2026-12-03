"""Measure how often stations update their fuel prices, from daily prezzo_alle_8 files.

Each daily file is a snapshot at 08:00 of the extraction date: for each station,
fuel and service mode (a *series*) the price in force and `dtComu`, when the
operator last reported it. Between two consecutive snapshots of a series there is:

- a report if `dtComu` changed (the operator sent its prices, maybe unchanged);
- a price change if `prezzo` changed (always comes with a report).

Limits of daily snapshots: several updates between two 08:00 snapshots count as
one, and a change undone before the next 08:00 is not seen. When a day is
missing (no file in the archive), the step between its neighbours spans 2 days.
Rates are therefore given per observed day (step), and per week of span.

A station reports or changes prices on a day if any of its series does.

Usage:
    python src/update_frequency.py --quarter 2026-Q3 --fvg
    python src/update_frequency.py --quarter 2026-Q3 --fvg --out data/update_frequency.csv
    python src/update_frequency.py data/prezzo_alle_8-202607*-GO_PN_TS_UD.csv
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

import pandas as pd
from curate import parse_name, read_raw
from ingest import DATA_DIR, FVG_PROVINCES, _province_suffix, parse_quarter

SERIES = ["idimpianto", "descCarburante", "isSelf"]
STATION_COLUMNS = ["Gestore", "Bandiera", "Tipo Impianto", "Nome Impianto", "Comune", "Provincia"]


def quarter_dates(year: int, quarter: int) -> pd.DatetimeIndex:
    """All the days of a quarter."""
    start = pd.Timestamp(year, 3 * quarter - 2, 1)
    return pd.date_range(start, start + pd.offsets.QuarterEnd(0), freq="D")


def quarter_paths(
    year: int,
    quarter: int,
    dataset: str = "prezzo_alle_8",
    data_dir: Path | str = DATA_DIR,
    provinces: tuple[str, ...] | list[str] | None = None,
) -> tuple[list[Path], list[dt.date]]:
    """Return (files present, days missing) for a quarter, as saved by
    `ingest.py --quarter` with the same provinces."""
    _, suffix = _province_suffix(provinces)
    paths, missing = [], []
    for day in quarter_dates(year, quarter):
        path = Path(data_dir) / f"{dataset}-{day:%Y%m%d}{suffix}.csv"
        if path.exists():
            paths.append(path)
        else:
            missing.append(day.date())
    return paths, missing


def load_prices(paths: list[Path]) -> pd.DataFrame:
    """Stack daily price files into one frame with a `date` column (extraction date)."""
    frames = []
    for path in paths:
        date, df, _ = read_raw(Path(path))
        frames.append(df.assign(date=pd.Timestamp(date)))
    if not frames:
        raise ValueError("no price files given")
    prices = pd.concat(frames, ignore_index=True)
    return prices.astype({"idimpianto": "int64", "isSelf": "int8", "prezzo": "float64"}).assign(
        dtComu=pd.to_datetime(prices["dtComu"], format="%d/%m/%Y %H:%M:%S"))


def registry_for(price_path: Path) -> Path:
    """The anagrafica file saved with a price file (same date and province suffix)."""
    _, date, suffix = parse_name(Path(price_path))
    return Path(price_path).with_name(f"anagrafica_impianti_attivi-{date}{suffix}.csv")


def load_stations(path: Path) -> pd.DataFrame:
    """Station registry (anagrafica) with integer `idimpianto`."""
    _, stations, _ = read_raw(Path(path))
    return stations.astype({"idimpianto": "int64"})


def series_steps(prices: pd.DataFrame) -> pd.DataFrame:
    """One row per series and snapshot that has an earlier snapshot of the same series.

    Columns: SERIES, date, days (since the previous snapshot of the series),
    report, price_change, delta (price difference, €).
    """
    df = prices.sort_values(SERIES + ["date"])
    prev = df.groupby(SERIES, sort=False)[["date", "prezzo", "dtComu"]].shift()
    has_prev = prev["date"].notna()
    return pd.DataFrame({
        **{c: df[c] for c in SERIES},
        "date": df["date"],
        "days": (df["date"] - prev["date"]).dt.days,
        "report": df["dtComu"] != prev["dtComu"],
        "price_change": df["prezzo"] != prev["prezzo"],
        "delta": (df["prezzo"] - prev["prezzo"]).round(3),
    })[has_prev].reset_index(drop=True)


def station_steps(prices: pd.DataFrame) -> pd.DataFrame:
    """One row per station and snapshot after its first: days since the station's
    previous snapshot, and whether any of its series reported / changed price."""
    dates = prices[["idimpianto", "date"]].drop_duplicates().sort_values(["idimpianto", "date"])
    dates["days"] = dates.groupby("idimpianto")["date"].diff().dt.days
    flags = (series_steps(prices).groupby(["idimpianto", "date"])
             .agg(report=("report", "any"), price_change=("price_change", "any"),
                  series_changed=("price_change", "sum")))
    out = dates.dropna(subset=["days"]).merge(flags, on=["idimpianto", "date"], how="left")
    # a snapshot whose series are all new (no earlier snapshot) shows no change
    for col in ["report", "price_change"]:
        out[col] = out[col].eq(True)
    out["series_changed"] = out["series_changed"].fillna(0).astype(int)
    return out.astype({"days": int}).reset_index(drop=True)


def _longest_without(group: pd.DataFrame, start: pd.Timestamp, flag: str) -> int:
    """Longest stretch in days without `flag` ('report' or 'price_change'), from
    `start` (the first snapshot) to the last snapshot of the station."""
    edges = [start, *group.loc[group[flag], "date"], group["date"].max()]
    return int(max((b - a).days for a, b in zip(edges, edges[1:])))


def station_summary(prices: pd.DataFrame, stations: pd.DataFrame | None = None) -> pd.DataFrame:
    """Per station: how often it reported and changed prices over the period.

    - days: observed steps (consecutive snapshots of the station);
    - report_share / change_share: share of those steps with a report / a price change;
    - reports_per_week / changes_per_week: report / price-change days per 7 days of span;
    - median_days_between_reports / _changes: between consecutive report / price-change days;
    - longest_unreported_days / longest_unchanged_days: longest stretch without a
      report / a price change;
    - last_report: the latest dtComu of the station.
    """
    st = station_steps(prices)
    first = prices.groupby("idimpianto")["date"].min()
    g = st.groupby("idimpianto")
    out = pd.DataFrame({
        "series": prices.groupby("idimpianto")[["descCarburante", "isSelf"]].value_counts()
                  .groupby("idimpianto").size(),
        "days": g.size(),
        "span_days": g["days"].sum(),
        "report_days": g["report"].sum(),
        "change_days": g["price_change"].sum(),
    })
    out["report_share"] = out["report_days"] / out["days"]
    out["change_share"] = out["change_days"] / out["days"]
    out["reports_per_week"] = out["report_days"] / out["span_days"] * 7
    out["changes_per_week"] = out["change_days"] / out["span_days"] * 7
    for flag, name in [("report", "reports"), ("price_change", "changes")]:
        out[f"median_days_between_{name}"] = (
            st[st[flag]].groupby("idimpianto")["date"].apply(lambda d: d.diff().dt.days.median()))
    out["longest_unreported_days"] = pd.Series(
        {sid: _longest_without(grp, first[sid], "report") for sid, grp in g})
    out["longest_unchanged_days"] = pd.Series(
        {sid: _longest_without(grp, first[sid], "price_change") for sid, grp in g})
    out["last_report"] = prices.groupby("idimpianto")["dtComu"].max()
    out = out.rename_axis("idimpianto").reset_index()
    if stations is not None:
        out = out.merge(stations[["idimpianto", *STATION_COLUMNS]], on="idimpianto", how="left")
    return out


def series_summary(prices: pd.DataFrame) -> pd.DataFrame:
    """Per series (station, fuel, service): share of observed steps with a report / price change."""
    out = (series_steps(prices).groupby(SERIES)
           .agg(days=("days", "size"), report_share=("report", "mean"),
                change_share=("price_change", "mean"), mean_abs_change=("delta", lambda d: d[d != 0].abs().mean())))
    return out.reset_index()


def daily_activity(prices: pd.DataFrame) -> pd.DataFrame:
    """Per snapshot date: share of stations that reported / changed a price since the previous snapshot."""
    st = station_steps(prices)
    return st.groupby("date").agg(stations=("idimpianto", "size"), days=("days", "max"),
                                  report_share=("report", "mean"), change_share=("price_change", "mean"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path, help="explicit prezzo_alle_8 files")
    parser.add_argument("--quarter", type=parse_quarter, metavar="YYYY-QN",
                        help="the files saved by ingest.py --quarter (same --provinces/--fvg)")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    prov = parser.add_mutually_exclusive_group()
    prov.add_argument("--provinces", nargs="+", metavar="CODE")
    prov.add_argument("--fvg", action="store_const", dest="provinces", const=list(FVG_PROVINCES))
    parser.add_argument("--out", type=Path, help="write the per-station summary to this CSV")
    args = parser.parse_args()

    if args.files:
        paths = sorted(args.files)
    elif args.quarter:
        paths, missing = quarter_paths(*args.quarter, data_dir=args.data_dir, provinces=args.provinces)
        if missing:
            print(f"days without a file: {', '.join(map(str, missing))}")
    else:
        parser.error("give files or --quarter")
    if not paths:
        raise SystemExit("Error: no price files found (run src/ingest.py --quarter with the same options)")

    prices = load_prices(paths)
    registry = registry_for(paths[-1])
    stations = load_stations(registry) if registry.exists() else None
    summary = station_summary(prices, stations)

    print(f"{len(paths)} snapshots {prices['date'].min():%Y-%m-%d} .. {prices['date'].max():%Y-%m-%d}, "
          f"{len(summary)} stations")
    pct = [0.1, 0.25, 0.5, 0.75, 0.9]
    for kind, cols in [("reports", ["report_share", "reports_per_week", "median_days_between_reports",
                                    "longest_unreported_days"]),
                       ("price changes", ["change_share", "changes_per_week", "median_days_between_changes",
                                          "longest_unchanged_days"])]:
        print(f"\n{kind}:")
        print(summary[cols].describe(percentiles=pct).round(2).to_string())
    print(f"\nreported every observed day: {(summary['report_share'] == 1).sum()} stations")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        summary.to_csv(args.out, index=False)
        print(f"saved {args.out}")


if __name__ == "__main__":
    main()
