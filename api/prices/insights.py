"""Monthly fuel prices by province for /api/insights: the Shiny app of deploy/price_trend_plots
(app.R, with its data preparation fuel_trends_data_prep.Rmd) on the database.

As in the R preparation, a price counts once per report (station, fuel name, service and
price_reported_at, kept from its last extraction), in the month it was reported, and only
without quality flags (none of the view price_qc_flag_all). Stations whose town or province
changed are left out. The station table has one row per station, month, fuel standard and
service: the sum, count, min and max of its prices, and its station type (the types other
than "Altro", joined; else "Altro").

As in app.R (get_province_monthly), a station's price in a month is the mean of its reports
of the fuels and services chosen. A province's price is the mean over its stations, each
counting once, with quartiles (R's default, type 7), min, max and the number of stations.

Reading the station table takes about a minute (8.6 million prices). Each process reads it
in the background at the first request, and again when a new day is loaded. Until the first
read ends the endpoint answers 503; during later reads it uses the previous table.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading

import pandas as pd
from django.db import connection

from . import queries

log = logging.getLogger(__name__)

PROVINCES = ["GO", "PN", "TS", "UD"]
OTHER_TYPE = "Altro"  # MIMIT's "other" station type, joined to no other type (R: "altro")
STALE_DAYS = 365  # dtcomu_older_than_1y, as build_fuel_db.STALE
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 35.0, 47.2, 6.5, 18.6  # coords_outside_italy: build_fuel_db.ITALY_BBOX

# events that moved fuel prices, as in app.R
EVENTS = [
    ("2014-11-27", "OPEC decision not to reduce production"),
    ("2020-03-11", "COVID-19 pandemic"),
    ("2022-02-24", "Russian invasion of Ukraine"),
    ("2022-03-22", "Italian excise reduction"),
    ("2022-04-01", "FVG increased fuel subsidies"),
    ("2023-01-01", "Restoration of Italian fuel excise duties"),
    ("2023-10-07", "Israel–Hamas war"),
    ("2023-12-18", "Red Sea shipping disruption"),
    ("2025-05-14", "Italian petrol/diesel excise reform"),
    ("2026-02-28", "Iran conflict"),
    ("2026-03-19", "Italian emergency excise reduction"),
]

# Every flag of price_qc_flag_all (src/build_relational_db.py) leaves a price out; the
# derived ones are written out here, since the view would scan the prices once per flag.
STATION_MONTHS = f"""
WITH report AS (
    SELECT DISTINCT ON (fp.station_id, fp.fuel_name, fp.self_service, fp.price_reported_at)
        fp.extraction_date, fp.station_id, fp.fuel_name, fp.self_service, fp.price, fp.price_reported_at
    FROM fuel_price fp
    WHERE fp.price_reported_at IS NOT NULL
    ORDER BY fp.station_id, fp.fuel_name, fp.self_service, fp.price_reported_at, fp.extraction_date DESC
), moved AS (
    SELECT station_id FROM station_version
    GROUP BY station_id HAVING count(DISTINCT (upper(municipality), province)) > 1
)
SELECT r.station_id, to_char(r.price_reported_at, 'YYYY-MM') AS month, sv.province,
    fs.fuel_class, fs.fuel_standard_name, r.self_service,
    coalesce(string_agg(DISTINCT sv.station_type COLLATE "C", '; ' ORDER BY sv.station_type COLLATE "C")
             FILTER (WHERE lower(sv.station_type) <> lower('{OTHER_TYPE}')), '{OTHER_TYPE}') AS station_type,
    sum(r.price)::float AS total, count(*) AS n, min(r.price)::float AS min_price,
    max(r.price)::float AS max_price
FROM report r
    JOIN station_day sd ON sd.extraction_date = r.extraction_date AND sd.station_id = r.station_id
    JOIN station_version sv ON sv.station_version_id = sd.station_version_id
    JOIN fuel_name fn ON fn.fuel_name = r.fuel_name
    JOIN fuel_standard fs ON fs.fuel_standard_name = fn.fuel_standard_name
WHERE r.station_id NOT IN (SELECT station_id FROM moved)
    AND r.price BETWEEN %(price_min)s AND %(price_max)s
    AND r.price_reported_at <= r.extraction_date + TIME '08:00'
    AND r.price_reported_at >= r.extraction_date - {STALE_DAYS}
    AND sv.latitude BETWEEN {LAT_MIN} AND {LAT_MAX} AND sv.longitude BETWEEN {LON_MIN} AND {LON_MAX}
    AND (sd.registry_date IS NULL OR sd.registry_date = sd.extraction_date)
    AND NOT EXISTS (SELECT 1 FROM fuel_price_qc_flag q
        WHERE q.extraction_date = r.extraction_date AND q.station_id = r.station_id
        AND q.fuel_name = r.fuel_name AND q.self_service = r.self_service)
    AND NOT EXISTS (SELECT 1 FROM station_day_qc_flag q
        WHERE q.extraction_date = r.extraction_date AND q.station_id = r.station_id)
GROUP BY r.station_id, month, sv.province, fs.fuel_class, fs.fuel_standard_name, r.self_service
"""


class NotReady(RuntimeError):
    """The station table is being read for the first time (HTTP 503)."""


_lock = threading.Lock()
_table: pd.DataFrame | None = None
_table_day: dt.date | None = None
_reading = False


def read_station_months() -> pd.DataFrame:
    """The station table (see the module docstring), from the database."""
    lo, hi = queries.PRICE_RANGE
    return pd.DataFrame(queries._rows(STATION_MONTHS, {"price_min": lo, "price_max": hi}),
                        columns=["station_id", "month", "province", "fuel_class", "fuel_standard_name",
                                 "self_service", "station_type", "total", "n", "min_price", "max_price"])


def _read(day: dt.date) -> None:
    global _table, _table_day, _reading
    try:
        log.info("insights: reading the monthly prices up to %s", day)
        table = read_station_months()
        with _lock:
            _table, _table_day = table, day
        log.info("insights: %d station months read", len(table))
    except Exception:
        log.exception("insights: cannot read the monthly prices; tried again at the next request")
    finally:
        connection.close()  # this thread's own connection
        with _lock:
            _reading = False


def station_months(latest_day: dt.date) -> pd.DataFrame:
    """The station table up to `latest_day`. A read starts in the background if it is not
    there yet or older; NotReady until the first read ends."""
    global _reading
    with _lock:
        if _table_day != latest_day and not _reading:
            _reading = True
            threading.Thread(target=_read, args=(latest_day,), name="insights", daemon=True).start()
        if _table is None:
            raise NotReady("the monthly prices are being prepared (about a minute): try again shortly")
        return _table


def province_months(table: pd.DataFrame, level: str, fuel: str, self_service: int | None,
                    station_type: str | None) -> dict[str, list[dict]]:
    """app.R's get_province_monthly: by province, one row per month (see the module docstring)."""
    d = table[table["fuel_class" if level == "class" else "fuel_standard_name"] == fuel]
    if self_service is not None:
        d = d[d["self_service"] == self_service]
    if station_type:
        d = d[d["station_type"] == station_type]
    stations = (d.groupby(["station_id", "month", "province"])
                .agg(total=("total", "sum"), n=("n", "sum"), min_price=("min_price", "min"),
                     max_price=("max_price", "max")).reset_index())
    stations["price"] = stations["total"] / stations["n"]
    out: dict[str, list[dict]] = {}
    for (province, month), g in stations.groupby(["province", "month"], sort=True):
        q25, median, q75 = g["price"].quantile([0.25, 0.5, 0.75])
        out.setdefault(province, []).append({
            "month": month, "mean": round(g["price"].mean(), 4), "q25": round(q25, 4),
            "median": round(median, 4), "q75": round(q75, 4), "min": g["min_price"].min(),
            "max": g["max_price"].max(), "stations": len(g)})
    return {p: out[p] for p in sorted(out, key=lambda p: (p not in PROVINCES, p))}
