# Station flags

[`src/station_flags.py`](../src/station_flags.py) flags the stations whose
published prices cannot be trusted over a quarter. It also checks whether the
flags hold from one quarter to the next. It uses the daily `prezzo_alle_8`
files (prices in force at 08:00) and `anagrafica_impianti_attivi` files of
each quarter, downloaded by `src/ingest.py`.

```
python src/station_flags.py --fvg                          # last two finished quarters
python src/station_flags.py --quarters 2026Q2 2026Q3 --fvg
```

## Daily checks

Every station is checked on every day of the quarter. A station-day has a
problem when **at least one** of its prices (any product, self or attended)
fails a check.

| Problem | A price fails when |
|---|---|
| not updated | it was last communicated (`dtComu`) more than **7 days** before 08:00 of that day. The price may no longer be true. |
| implausible | it is outside **0.50–5.00 €** (placeholders such as 0.100 or 8.888), or more than **15%** above or below the median of its peers that day. |

**Peers** are the other prices of the same day and service mode (`isSelf`),
in the 0.50–5.00 € range. The most specific group with at least **5** prices
is used:

1. same published product (`descCarburante`) and station type (`Tipo Impianto`);
2. same EN 16942 standard fuel ([`fuel_name_map.csv`](fuel_name_map.csv)) and station type;
3. same standard fuel, all station types.

A price with no group of at least 5 prices is not compared with peers.

**Motorway stations** (`Tipo Impianto` = `Autostradale`) are left out of the
peer comparison. Their prices are not compared with peers, and they are not
used as peers for other stations. There are too few of them to form their own
peer groups (in FVG, motorway LPG had fewer than 5 prices). Against road
stations, their normal motorway mark-up reads as implausible. Their prices are
still checked against the 0.50–5.00 € range.

## Station flag

For each station and problem, the **share** is the share of the station's days
with prices on which the problem shows. One bad day is noise; a problem on
most days is a habit of the station.

| `flag` | Meaning |
|---|---|
| `not updated` | not-updated share ≥ **50%** |
| `implausible` | implausible share ≥ **50%** |
| `both` | both shares ≥ 50% |
| `fine` | neither share reaches the threshold |
| `too few days` | prices on fewer than **14** days: not classified |

`untrustworthy` is true for `not updated`, `implausible` and `both`.

### Band

A station whose share hovers around 50% would flip between flagged and fine
every quarter. To avoid this, a problem the station was flagged for in the
**previous quarter** stays flagged until its share falls **below 30%**. A
station not flagged before still needs 50%. `held_by_band` marks the stations
flagged only because of the band.

The band needs the previous quarter. It applies only when quarters are run
together (`--quarters 2026Q2 2026Q3`), and never to the first quarter of a
run. The flags of a quarter can therefore depend on which quarters were run
with it.

## Quarter to quarter

With two or more quarters, each pair of consecutive quarters is compared
station by station:

| `transition` | Before | After |
|---|---|---|
| `still flagged` | untrustworthy | untrustworthy (`same_problem`: same flag or not) |
| `cleared` | untrustworthy | `fine` (below 30% because of the band) |
| `newly flagged` | `fine` | untrustworthy |
| `still fine` | `fine` | `fine` |
| `not comparable` | absent or `too few days` in either quarter (closed, opened, or too few days) | |

The summary measures how well the earlier flags describe the later quarter:

- **persistence**: of the stations untrustworthy before and classified after,
  the share still untrustworthy;
- **coverage**: of the stations untrustworthy after and classified before,
  the share already untrustworthy before;
- **same problem**: of the stations still flagged, the share with the same flag.

## Outputs

Written to `data/flags/` (gitignored), with the province suffix of the input
files (e.g. `-GO_PN_TS_UD`):

| File | One row per | Columns |
|---|---|---|
| `station_flags-YYYYQN.csv` | station with prices in the quarter | `idimpianto`, `quarter`, `days`, `not_updated_share`, `implausible_share`, `median_age_days`, `flag`, `untrustworthy`, `held_by_band`, station details (`Nome Impianto`, `Bandiera`, `Tipo Impianto`, `Comune`, `Provincia`), `location_flag` (last; see [Location flag](#location-flag)) |
| `station_flag_transitions-YYYYQN_YYYYQN.csv` | station present in either quarter | `flag`, `days` and shares with `_before` / `_after`, `transition`, `same_problem`, station details |
| `station_locations-YYYYQN-<provinces>.csv` | station of the quarter | `idimpianto`, `location_flag`, `location_reasons`, `quarter`. Written by `src/location_audit.py --for-quarter`, read by this script |

## Thresholds

All thresholds are fields of `Thresholds` in the script. Most are also CLI
options.

| Threshold | Default | CLI |
|---|---|---|
| days before a price is not updated | 7 | `--stale-days` |
| plausible price range (€ per l or kg) | 0.50–5.00 | |
| deviation from peers that is implausible | 15% | `--far-from-peers` |
| smallest peer group | 5 prices | |
| share of days to flag a station | 50% | `--regular` |
| band: share below which a previous flag is cleared | 30% | `--clear-below` |
| fewest days with prices to classify a station | 14 | `--min-days` |

## Example: FVG, 2026 Q2 → Q3

| | |
|---|---|
| untrustworthy in Q2 / Q3 | 18 / 18 (3 in Q3 held by the band) |
| still flagged / cleared / newly flagged | 14 / 1 / 3 |
| not comparable | 22 |
| persistence | 93% |
| coverage | 82% |
| same problem | 100% |

## Location flag

The last column of the flags file, `location_flag`, says whether the
station's **registered coordinates** look right. It is computed separately,
because its checks need web requests:

```
python src/location_audit.py --for-quarter 2026Q3      # writes data/flags/station_locations-2026Q3-GO_PN_TS_UD.csv
python src/station_flags.py --quarters 2026Q3 --fvg    # reads it into location_flag
```

[`src/location_audit.py`](../src/location_audit.py) checks each station of the
quarter: the coordinates alone (missing, swapped, outside FVG, the same point
as another station), the quarter's registry records (coordinates that moved, a
former station ID at the same address), OpenStreetMap (the station mapped
under its MIMIT ID, a station of the same brand at the point) and the town at
the point. Nothing is corrected by hand: a station whose point is likely
wrong stays `likely wrong`, with the reasons (e.g. "point is in Udine, not
Pordenone") in `location_reasons`.

| `location_flag` | Meaning |
|---|---|
| confirmed | on OpenStreetMap under its MIMIT ID (or a former ID) within 150 m |
| likely ok | a station of the same brand is mapped within 150 m, in the registered town |
| check | not enough evidence either way (e.g. not on OpenStreetMap) |
| likely wrong | strong evidence the point is wrong (another town, the station mapped far away, ...) |
| not checked | no location file for the quarter, or the station is not in it |

It is **independent of `flag` and `untrustworthy`**: a station with wrong
coordinates can still publish trustworthy prices, and the other way round.
The daily pipeline (`src/daily_pipeline.py`) does not carry it into the daily
table yet.

The relational database stores it in `station_performance.location_flag` and
`location_reasons`, read straight from the `station_locations-YYYYQN-<provinces>.csv` file.

**Updated quarterly, automatically**, like the station flags: when the daily
load ([`daily_relational_db.py`](../src/daily_relational_db.py), run by the
server worker) links a day to a quarter's run and `data/flags/` has no
`station_locations` file for that quarter, it runs the location check itself:
the quarter's stations, with the addresses and coordinates the database kept
for them, against OpenStreetMap (about 10 minutes the first time, one request a
second; answers cached in `data/location_audit/`). In practice this happens on
the first load of each quarter, for the quarter just finished. The file is then
copied into the database at every load, so writing it again (for example with
`location_audit.py --for-quarter`) updates the map the next day. A failed check
(OpenStreetMap unreachable) is logged and tried again at the next load; the
prices are loaded either way. `--refresh-flags` redoes the check. FVG only.

The map marks the stations whose point is likely wrong, with the reason, and
leaves none out ([`map.md`](map.md#station-locations)).

## Limitations

- Files before 2026-02-10 use `;` as delimiter and are skipped by
  `curate.read_raw`. 2026 Q1 is only covered from 10 February.
- The checks match `visualization/station_anomalies.ipynb` except for the
  motorway rule and the band, which the notebook does not have.
- A price far from its peers is flagged even if it is correct (e.g. a station
  much cheaper or more expensive than its neighbours). The flag says the price
  is unusual, not that it is wrong.
