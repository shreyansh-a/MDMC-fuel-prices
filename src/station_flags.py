"""Flag untrustworthy stations per quarter and check whether the flags hold from one quarter to the next.

The checks are those of visualization/station_anomalies.ipynb. Every station is
checked on every day of a quarter (prices at 08:00, `prezzo_alle_8`):

- not updated: at least one of its prices was last communicated (`dtComu`)
  more than STALE_DAYS days before 08:00 of that day;
- implausible: at least one of its prices is outside PLAUSIBLE, or more than
  FAR_FROM_PEERS from the median of its peers that day (same product, service
  mode and station type; broader groups when a group has fewer than MIN_PEERS
  prices).

Motorway stations (`Tipo Impianto` = "Autostradale") are left out of the peer
comparison, as stations and as peers: there are too few of them to form their
own peer groups, and against road stations their normal mark-up reads as
implausible. Their prices are still checked against PLAUSIBLE (placeholders).

A station is flagged **untrustworthy** when a problem shows on at least
REGULAR of the days it published prices (`flag` = "not updated",
"implausible" or "both"); otherwise "fine", or "too few days" when it
published prices on fewer than MIN_DAYS days (not classified).

Band: a problem the station was flagged for in the previous quarter is
cleared only when its share falls below CLEAR_BELOW, so stations hovering
around REGULAR do not flip in and out every quarter. `held_by_band` marks the
stations flagged only because of it. The first quarter of a run has no
previous quarter, so the band does not apply to it.

With two or more quarters, consecutive quarters are compared station by
station (`transition`):

- still flagged: untrustworthy in both quarters (`same_problem` says whether
  the problem is the same);
- cleared: untrustworthy before, fine now (below CLEAR_BELOW);
- newly flagged: fine before, untrustworthy now;
- still fine: fine in both;
- not comparable: unclassified or absent in one of the two quarters
  (closed, opened, or too few days).

The summary says how good the earlier flags were as a forecast of the later
quarter: the share of flagged stations still flagged (persistence), and the
share of the later flags that were already raised (coverage).

Location: the last column, `location_flag`, says whether the station's
registered coordinates look right (confirmed, likely ok, check, likely wrong,
corrected by hand, verified by hand). It is read from the file written by
`python src/location_audit.py --for-quarter YYYYQN` (OpenStreetMap and
registry checks, which need web requests, so they are run separately), and is
"not checked" without it. It does not change `flag` or `untrustworthy`.

Files are downloaded with ingest.download_quarter() if missing. Raw files
before 2026-02-10 use ';' and are skipped by curate.read_raw, so 2026 Q1 is
only partly covered.

Outputs (data/flags/):
    station_flags-YYYYQN[-PROV_...].csv           one row per station
    station_flag_transitions-YYYYQN_YYYYQN[-PROV_...].csv

Usage:
    python src/station_flags.py --fvg                          # last two finished quarters
    python src/station_flags.py --quarters 2026Q2 2026Q3 --fvg
    python src/station_flags.py --quarters 2026Q3 --provinces TS UD
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

import curate
import ingest

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUT_DIR = DATA_DIR / "flags"
FUEL_MAP = ROOT / "docs" / "fuel_name_map.csv"
FLAGGED = ("not updated", "implausible", "both")
NOT_CHECKED = "not checked"  # location_flag when src/location_audit.py has not checked the quarter
MOTORWAY = "Autostradale"
STATION_COLUMNS = ["Nome Impianto", "Bandiera", "Tipo Impianto", "Comune", "Provincia"]


@dataclass(frozen=True)
class Thresholds:
    """Thresholds of the checks (defaults as in station_anomalies.ipynb)."""

    stale_days: float = 7          # a price older than this at 08:00 is "not updated"
    plausible: tuple[float, float] = (0.5, 5.0)  # € per l or kg
    far_from_peers: float = 0.15   # deviation from the peer median that is "implausible"
    min_peers: int = 5             # smallest peer group whose median is used
    regular: float = 0.5           # untrustworthy: a problem on at least this share of days
    clear_below: float = 0.3       # band: a flag of the previous quarter stays until the share is below this
    min_days: int = 14             # stations with prices on fewer days are not classified


def quarter_label(year: int, quarter: int) -> str:
    """Return e.g. '2026Q3'."""
    return f"{year}Q{quarter}"


def last_finished_quarters(n: int = 2) -> list[tuple[int, int]]:
    """The last `n` finished quarters, oldest first."""
    today = ingest.today_rome()
    year, q = today.year, (today.month - 1) // 3 + 1
    out = []
    for _ in range(n):
        year, q = (year, q - 1) if q > 1 else (year - 1, 4)
        out.append((year, q))
    return out[::-1]


def quarter_days(year: int, quarter: int) -> pd.DatetimeIndex:
    """Every day of a quarter."""
    start = pd.Timestamp(year, 3 * quarter - 2, 1)
    return pd.date_range(start, start + pd.offsets.QuarterEnd(0), freq="D")


def load_quarter(
    year: int,
    quarter: int,
    provinces: tuple[str, ...] | list[str] | None = ingest.FVG_PROVINCES,
    data_dir: Path | str = DATA_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (prices, stations) of a finished quarter, downloading missing files.

    `prices` has one row per station, product and service mode per day, with the
    published name in `fuel_name` and the EN 16942 name in `descCarburante`.
    `stations` has one row per station: its latest details in the quarter.
    """
    paths = ingest.download_quarter(year, quarter, data_dir=data_dir, provinces=provinces)
    frames: dict[str, list[pd.DataFrame]] = {d: [] for d in ingest.DATASETS}
    skipped = []
    for path in paths:
        dataset, _, _ = curate.parse_name(path)
        try:
            day, df, _ = curate.read_raw(path)
        except ValueError as e:  # e.g. ';'-delimited files before 2026-02-10
            skipped.append(f"{path.name} ({e})")
            continue
        frames[dataset].append(df.assign(day=pd.Timestamp(day)))
    if skipped:
        print(f"  {len(skipped)} files skipped, e.g. {skipped[0]}")
    if not frames["prezzo_alle_8"]:
        raise RuntimeError(f"no readable price files for {quarter_label(year, quarter)}")

    fuel_map = pd.read_csv(FUEL_MAP, dtype=str).set_index("fuel_name")["fuel_standard_name"]
    prices = pd.concat(frames["prezzo_alle_8"], ignore_index=True).rename(
        columns={"descCarburante": "fuel_name"})
    prices = prices.astype({"idimpianto": "int64", "isSelf": "int8"})
    prices["prezzo"] = pd.to_numeric(prices["prezzo"], errors="coerce")
    prices["dtComu"] = pd.to_datetime(prices["dtComu"], format="%d/%m/%Y %H:%M:%S", errors="coerce")
    prices["descCarburante"] = prices["fuel_name"].map(fuel_map).fillna(prices["fuel_name"])

    stations = (pd.concat(frames["anagrafica_impianti_attivi"], ignore_index=True)
                .astype({"idimpianto": "int64"})
                .sort_values("day")
                .drop_duplicates("idimpianto", keep="last")
                .drop(columns="day")
                .reset_index(drop=True))
    return prices, stations


def daily_checks(prices: pd.DataFrame, stations: pd.DataFrame, t: Thresholds = Thresholds()) -> pd.DataFrame:
    """Add age, peer median, deviation and the two problem flags to each price row."""
    prices = prices.merge(stations[["idimpianto", "Tipo Impianto"]], on="idimpianto", how="left")
    prices["age_days"] = (prices["day"] + pd.Timedelta(hours=8) - prices["dtComu"]) / pd.Timedelta(days=1)

    ok_range = prices["prezzo"].between(*t.plausible)
    motorway = prices["Tipo Impianto"] == MOTORWAY
    peers = prices[ok_range & ~motorway]  # placeholders and motorway mark-ups must not move the medians
    peer_levels = [
        ["day", "fuel_name", "isSelf", "Tipo Impianto"],
        ["day", "descCarburante", "isSelf", "Tipo Impianto"],
        ["day", "descCarburante", "isSelf"],
    ]
    prices["peer_median"] = np.nan
    for keys in peer_levels:
        g = peers.groupby(keys)["prezzo"]
        med = g.transform("median").where(g.transform("size") >= t.min_peers).reindex(prices.index)
        prices["peer_median"] = prices["peer_median"].fillna(med)

    prices.loc[motorway, "peer_median"] = np.nan  # motorway prices are not compared with peers
    prices["dev_from_peers"] = prices["prezzo"] / prices["peer_median"] - 1
    prices["not_updated"] = prices["age_days"] > t.stale_days
    prices["implausible"] = ~ok_range | (prices["dev_from_peers"].abs() > t.far_from_peers)
    return prices


def score_stations(
    prices: pd.DataFrame,
    stations: pd.DataFrame,
    t: Thresholds = Thresholds(),
    previous: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """One row per station with prices: problem shares, `flag` and `untrustworthy`.

    `prices` must come from daily_checks(). With `previous` (the scores of the
    previous quarter), a problem flagged then stays flagged while its share is
    at least `t.clear_below` (band); `held_by_band` marks the stations flagged
    only because of it.
    """
    station_day = prices.groupby(["idimpianto", "day"])[["not_updated", "implausible"]].any()
    scores = station_day.groupby("idimpianto").agg(
        days=("not_updated", "size"),
        not_updated_share=("not_updated", "mean"),
        implausible_share=("implausible", "mean"),
    )
    scores["median_age_days"] = prices.groupby("idimpianto")["age_days"].median()

    def flags(stale: pd.Series, wrong: pd.Series) -> np.ndarray:
        return np.select(
            [scores["days"] < t.min_days, stale & wrong, stale, wrong],
            ["too few days", "both", "not updated", "implausible"],
            default="fine",
        )

    stale = scores["not_updated_share"] >= t.regular
    wrong = scores["implausible_share"] >= t.regular
    plain = flags(stale, wrong)
    if previous is not None:
        before = previous["flag"].reindex(scores.index)
        stale |= before.isin(["not updated", "both"]) & (scores["not_updated_share"] >= t.clear_below)
        wrong |= before.isin(["implausible", "both"]) & (scores["implausible_share"] >= t.clear_below)
    scores["flag"] = flags(stale, wrong)
    scores["untrustworthy"] = scores["flag"].isin(FLAGGED)
    scores["held_by_band"] = scores["flag"] != plain
    return scores.join(stations.set_index("idimpianto")[STATION_COLUMNS])


def add_location_flags(
    scores: pd.DataFrame,
    year: int,
    quarter: int,
    provinces: tuple[str, ...] | list[str] | None = ingest.FVG_PROVINCES,
    locations_dir: Path | str = OUT_DIR,
) -> pd.DataFrame:
    """Add `location_flag`: whether the station's registered coordinates look right.

    Read from data/flags/station_locations-YYYYQN-<PROV_...>.csv, written by
    `python src/location_audit.py --for-quarter YYYYQN` (which checks the
    coordinates against OpenStreetMap, the town at the point, the quarter's
    registry records and the hand-checked corrections in
    docs/station_corrections.csv). Values: confirmed, likely ok, check, likely
    wrong, corrected by hand, verified by hand; "not checked" when the file or
    the station is missing. Independent of `flag` and `untrustworthy`: a
    station with wrong coordinates can still publish trustworthy prices.
    """
    path = Path(locations_dir) / f"station_locations-{quarter_label(year, quarter)}{_suffix(provinces)}.csv"
    scores = scores.copy()
    if path.exists():
        found = pd.read_csv(path, index_col="idimpianto")["location_flag"]
        scores["location_flag"] = found.reindex(scores.index).fillna(NOT_CHECKED)
    else:
        scores["location_flag"] = NOT_CHECKED
    return scores


def flag_quarter(
    year: int,
    quarter: int,
    provinces: tuple[str, ...] | list[str] | None = ingest.FVG_PROVINCES,
    t: Thresholds = Thresholds(),
    data_dir: Path | str = DATA_DIR,
    previous: pd.DataFrame | None = None,
    locations_dir: Path | str = OUT_DIR,
) -> pd.DataFrame:
    """Load a quarter and return its station flags (see score_stations).

    `previous` is the result for the previous quarter, for the band. The last
    column, `location_flag`, comes from the location audit's file in
    `locations_dir` (see add_location_flags).
    """
    prices, stations = load_quarter(year, quarter, provinces, data_dir)
    scores = score_stations(daily_checks(prices, stations, t), stations, t, previous)
    scores.insert(0, "quarter", quarter_label(year, quarter))
    return add_location_flags(scores, year, quarter, provinces, locations_dir)


def compare_flags(before: pd.DataFrame, after: pd.DataFrame) -> pd.DataFrame:
    """Station by station, the flag in two quarters and the `transition` between them.

    Covers every station present in either quarter.
    """
    cols = ["flag", "days", "not_updated_share", "implausible_share"]
    both = before[cols].add_suffix("_before").join(after[cols].add_suffix("_after"), how="outer")
    flag_b = both["flag_before"].fillna("absent")
    flag_a = both["flag_after"].fillna("absent")
    was, now = flag_b.isin(FLAGGED), flag_a.isin(FLAGGED)
    was_fine, now_fine = flag_b == "fine", flag_a == "fine"
    both["flag_before"], both["flag_after"] = flag_b, flag_a
    both["transition"] = np.select(
        [was & now, was & now_fine, was_fine & now, was_fine & now_fine],
        ["still flagged", "cleared", "newly flagged", "still fine"],
        default="not comparable",
    )
    both["same_problem"] = (flag_b == flag_a).where(was & now)
    info = after[STATION_COLUMNS].combine_first(before[STATION_COLUMNS])
    return both.join(info).rename_axis("idimpianto")


def summarize_transition(trans: pd.DataFrame) -> dict[str, float | int]:
    """How well the earlier quarter's flags describe the later one.

    - persistence: of the stations flagged before and classified after, the
      share still flagged;
    - coverage: of the stations flagged after and classified before, the share
      already flagged;
    - same_problem: of the stations still flagged, the share with the same problem.
    """
    counts = trans["transition"].value_counts()
    still, cleared, new = (int(counts.get(k, 0)) for k in ("still flagged", "cleared", "newly flagged"))
    return {
        "flagged_before": int(trans["flag_before"].isin(FLAGGED).sum()),
        "flagged_after": int(trans["flag_after"].isin(FLAGGED).sum()),
        "still_flagged": still,
        "cleared": cleared,
        "newly_flagged": new,
        "still_fine": int(counts.get("still fine", 0)),
        "not_comparable": int(counts.get("not comparable", 0)),
        "persistence": still / (still + cleared) if still + cleared else np.nan,
        "coverage": still / (still + new) if still + new else np.nan,
        "same_problem": float(trans["same_problem"].mean()) if still else np.nan,
    }


def _suffix(provinces) -> str:
    return "-" + "_".join(sorted({p.upper() for p in provinces})) if provinces else ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--quarters", nargs="+", type=ingest.parse_quarter, metavar="YYYYQN",
                        help="finished quarters to flag and compare in order "
                             "(default: the last two finished quarters)")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    prov = parser.add_mutually_exclusive_group()
    prov.add_argument("--provinces", nargs="+", metavar="CODE",
                      help="only stations in these provinces (two-letter codes, e.g. TS UD)")
    prov.add_argument("--fvg", action="store_const", dest="provinces", const=list(ingest.FVG_PROVINCES),
                      help=f"shorthand for --provinces {' '.join(ingest.FVG_PROVINCES)}")
    t_default = Thresholds()
    parser.add_argument("--stale-days", type=float, default=t_default.stale_days)
    parser.add_argument("--far-from-peers", type=float, default=t_default.far_from_peers)
    parser.add_argument("--regular", type=float, default=t_default.regular)
    parser.add_argument("--clear-below", type=float, default=t_default.clear_below,
                        help="band: a flag of the previous quarter is cleared only below this share")
    parser.add_argument("--min-days", type=int, default=t_default.min_days)
    args = parser.parse_args()

    quarters = args.quarters or last_finished_quarters(2)
    t = Thresholds(stale_days=args.stale_days, far_from_peers=args.far_from_peers,
                   regular=args.regular, clear_below=args.clear_below, min_days=args.min_days)
    if not 0 <= t.clear_below <= t.regular:
        parser.error("--clear-below must be between 0 and --regular")
    suffix = _suffix(args.provinces)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    flags: dict[str, pd.DataFrame] = {}
    previous = None
    for year, q in quarters:
        label = quarter_label(year, q)
        print(f"== {label}")
        try:
            flags[label] = previous = flag_quarter(year, q, args.provinces, t, args.data_dir, previous)
        except (RuntimeError, ValueError) as e:
            raise SystemExit(f"Error: {e}")
        dest = args.out_dir / f"station_flags-{label}{suffix}.csv"
        flags[label].to_csv(dest)
        counts = flags[label]["flag"].value_counts()
        print(f"  {len(flags[label])} stations: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
        print(f"  untrustworthy: {int(flags[label]['untrustworthy'].sum())} "
              f"({int(flags[label]['held_by_band'].sum())} held by the band); saved {dest}")
        loc = flags[label]["location_flag"].value_counts()
        if set(loc.index) == {NOT_CHECKED}:
            print(f"  location_flag: not checked (run python src/location_audit.py --for-quarter {label})")
        else:
            print("  location_flag: " + ", ".join(f"{k} {v}" for k, v in loc.items()))

    labels = list(flags)
    for before, after in zip(labels, labels[1:]):
        trans = compare_flags(flags[before], flags[after])
        dest = args.out_dir / f"station_flag_transitions-{before}_{after}{suffix}.csv"
        trans.to_csv(dest)
        s = summarize_transition(trans)
        print(f"\n== {before} -> {after} (saved {dest})")
        print(pd.crosstab(trans["flag_before"], trans["flag_after"], margins=True).to_string())
        print(f"\n  flagged {before}: {s['flagged_before']}, flagged {after}: {s['flagged_after']}")
        print(f"  still flagged {s['still_flagged']}, cleared {s['cleared']}, "
              f"newly flagged {s['newly_flagged']}, not comparable {s['not_comparable']}")
        print(f"  persistence {s['persistence']:.0%} (flags of {before} still true in {after})")
        print(f"  coverage    {s['coverage']:.0%} (flags of {after} already raised in {before})")
        print(f"  same problem {s['same_problem']:.0%} of the stations still flagged")


if __name__ == "__main__":
    main()
