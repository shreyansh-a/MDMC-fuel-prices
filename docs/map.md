# Map: search prices by day and place

A web page on top of the [API](api.md): pick a day, a fuel and an area, and see
the stations on a map, coloured by price, with a list sorted from the cheapest.
Click a station for its details, all its prices that day, its rating, and its
price over the last 90 days.

On the server it is served by the `api` service at **http://127.0.0.1:8000/**
([server.md](server.md)). Code in [`api/prices/ui/`](../api/prices/ui/).

## Using it

| Control | |
|---|---|
| **Day** | any loaded day; ‹ and › jump to the previous or next day with prices, skipping the gaps. A day that is not loaded shows the nearest loaded days |
| **Fuel** | a fuel standard (E5, B7, XTL, LPG, CNG, LNG) or a class (petrol, diesel, LPG, natural gas), as `fuel` in [`/api/prices`](api.md#get-apiprices) |
| **Service** | self-service, attended or both |
| **Address** | type where you are: places are suggested as you type (arrows and Enter, or a click, to choose); Enter without a suggestion searches the address. The search then runs around it, as **Around a point** ([`/api/geocode`](api.md#get-apigeocode)) |
| **Area: Map view** | at first, every station of the database, and the map fits them; after moving the map, **Search this area** searches what is on screen |
| **Area: Around a point** | click the map (or **Use my location**) to search a circle of the chosen radius; the list then shows each station's distance |
| **Use my location** | follows the browser's location: the search moves with you, again every time you have moved 200 m. **Stop following**, a click on the map or **Map view** ends it |
| **Best station** | around a point, what the [best stations](#best-by-price-and-distance) favour: the cheapest, the closest, or a balance of the two |
| **Only reliable stations** | leaves out the stations rated untrustworthy |
| **Include suspect prices** | shows prices outside 0.40–5.00 € and placeholders (8.888...), normally hidden |

**On the map** each station is a dot coloured by its lowest price for the
fuel and service chosen: blue is cheap, grey around the typical price, red
expensive. No colour of the scale is pale, so every dot stands out on the map. The scale runs from the
5th to the 95th percentile of the stations shown, so a few extreme prices do
not flatten it; the legend gives its ends. A **dashed outline** marks a station
rated untrustworthy in the quarter before ([ratings](api.md#ratings-and-quality-flags)).
Hollow dots (a grey outline only) have only suspect prices. A **📍?** after a name marks a station whose
location on the map is likely wrong, with the reason in the list and when the
mouse is over its dot ([station locations](#station-locations)).

**The list** shows the 100 cheapest stations of the search; click one to see it.

### Best by price and distance

Around a point, every time the centre changes (an address, a click on the map,
a link, the radius, or your location as it moves) and every time the fuel, service, day or
reliable filter changes, the page asks [`/api/optimal`](api.md#get-apioptimal)
for the stations worth driving to, and shows above the list the five best by
a trade-off of price and driving distance, with the distance and time by road.

**On the map** the route to the best station is drawn in purple, highlighted
with a white edge, on top of the faint routes to the other four; the black dot
is the start. Click one of the five (in the box or on the map) to see its route
highlighted instead; its details open below. Closing the station goes back to
the best route. Routes are found within 25 km: with a larger radius the box
asks for a smaller one. A ⚠ marks a station rated untrustworthy: tick
**Only reliable stations** to leave them out. A **📍?** marks a station whose
location is likely wrong, with the reason: it is ranked as the others, but its
distance and route may be wrong.

**A station** shows:

- its details valid on the day (address, operator, type, name, MIMIT id) and
  the first and last day it had prices;
- its rating, with the reason when untrustworthy;
- its location check, with the reason ([station locations](#station-locations));
- every price of the day, all fuels, with when it was reported: in red when
  older than 7 days, and with its [quality flags](fuel_prices_relational_metadata_english_only.md#qc_flag);
  the rows of the fuel and service chosen are in bold;
- a chart of the last 90 days for the fuel and service chosen, one line per
  fuel name and service (a station can sell several E5 products); a line breaks
  on days without data, and the dashed line marks the day shown.

### Station locations

Some stations are registered at the wrong point: the Q8 of Via Aquileia in
Pordenone, for example, sits in Udine on the map. Each quarter the registered
coordinates are checked against OpenStreetMap and the registry
([station_flags.md](station_flags.md#location-flag)), and the map shows the result:

| Location check | On the map |
|---|---|
| likely wrong, corrected by hand | **📍?** after the name and "Location likely wrong: <reason>" in the lists, the best stations and the dot's tooltip; a red note in the station's details |
| check | a note in the station's details, with the reason |
| confirmed, likely ok, verified by hand | a note in the station's details |
| not checked | nothing |

No station is left out for its location: a station marked 📍? is ranked as the
others among the best stations, but its distance and route may be wrong.

The dot stays where the station is registered: for the stations corrected by
hand, the right point is in `docs/station_corrections.csv` but is not applied to
the database yet.

**Links.** The address bar keeps the search, so a view can be bookmarked or
sent:

```
http://127.0.0.1:8000/#date=2026-07-15&fuel=diesel&service=self&at=45.6495,13.7768,5&station=46821
```

| In the link | |
|---|---|
| `date`, `fuel`, `service` | as in the controls (`service=` empty for both) |
| `reliable=1`, `suspect=1` | the two checkboxes |
| `bbox=min_lon,min_lat,max_lon,max_lat` | a map-view search |
| `at=lat,lon,km` | a search around a point |
| `station` | the station open |
| `prefer` | the **Best station** choice: `0.8` cheapest, `0.2` closest (absent: balanced) |

## How it is built

| File | |
|---|---|
| [`api/prices/ui/index.html`](../api/prices/ui/index.html) | the page |
| [`api/prices/ui/app.js`](../api/prices/ui/app.js) | everything it does, in plain JavaScript |
| [`api/prices/ui/app.css`](../api/prices/ui/app.css) | its style; on narrow screens the map goes above the controls |
| [`api/prices/ui/vendor/leaflet/`](../api/prices/ui/vendor/leaflet/) | [Leaflet](https://leafletjs.com) 1.9.4 (BSD-2-Clause), the map library |
| [`api/prices/ui.py`](../api/prices/ui.py) | the view of `/`, with the tile settings and the Content-Security-Policy |

- **No build step and nothing from other sites but the map tiles.** Leaflet is
  copied into the repository (from the npm package, its checksum checked), so the
  page works without a CDN. Django serves the few files of `api/prices/ui/` under
  `/ui/` itself; no `collectstatic` or web server is needed.
- **Only the API.** The page reads [`/api/dates`](api.md#get-apidates),
  [`/api/fuels`](api.md#get-apifuels), [`/api/prices`](api.md#get-apiprices),
  [`/api/optimal`](api.md#get-apioptimal), [`/api/geocode`](api.md#get-apigeocode) and the two
  [station](api.md#get-apistationsid) endpoints, and nothing else. The routes come
  from the API, so no routing or address service is called from the browser.
- **Many stations.** The dots are drawn on a canvas, which copes with many
  thousands of points better than one element per station. Tested with the FVG
  test run (about 400 stations a search); with all of Italy (`ALL`), the first
  view loads every station of the day at once, so search smaller areas.
- **Safety.** Text from the data is always inserted as text, never as HTML. The
  Content-Security-Policy lets the page load only its own scripts and styles,
  call only its own API, and show images only from itself and the tile server.

### Map tiles

The background map comes from OpenStreetMap's tile server by default. Its
[usage policy](https://operations.osmfoundation.org/policies/tiles/) allows
light use with the attribution shown, and requires the page's address in the
`Referer` of tile requests, which the API sends
(`Referrer-Policy: strict-origin-when-cross-origin`). For heavier public use,
use a tile provider of your own:

| Variable | Default | |
|---|---|---|
| `FUEL_PRICES_UI_TILE_URL` | `https://tile.openstreetmap.org/{z}/{x}/{y}.png` | Leaflet URL template (`{s}`, `{z}`, `{x}`, `{y}`); its host is allowed in the Content-Security-Policy |
| `FUEL_PRICES_UI_TILE_ATTRIBUTION` | OpenStreetMap's credit | credit shown on the map (HTML) |

## Tests

[`tests/test_api.py`](../tests/test_api.py) checks that the page is served with
the tile settings filled in and escaped, its Content-Security-Policy and
Referrer-Policy, that every file it links is served, and that nothing outside
`api/prices/ui/` is. The page itself was checked in headless Chromium against
the test run: the default view, a circle search, a station from a link, a day
that is not loaded, the day buttons, a click on the map, **Search this area**,
and a phone-sized screen, with no errors in the browser console. The best
stations were checked the same way against the FVG database and road network:
from a link, choosing another of the five, a click on the map, a followed
location moving 1 km (a new search) and 45 m (none), a radius over 25 km, and
back to **Map view**.
