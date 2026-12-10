/* Map page of the fuel prices API: the prices of a day by fuel and area, on a map
 * and in a list sorted by price, with each station's details and price history.
 * Reads only the JSON API (docs/api.md). The state is kept in the URL fragment, e.g.
 *   /#date=2026-07-15&fuel=B7&service=self&at=45.6495,13.7768,5&station=46821
 * so that a view can be bookmarked or shared; `date` is left out on the default day, today
 * (Rome time). MIMIT publishes a day's prices the next morning, so until then today shows
 * the latest prices loaded, labelled as such. No build step: plain JavaScript and Leaflet.
 * Around a point, every new position (a double click, an address, the browser's location)
 * also asks /api/optimal for the best stations by price and driving distance, and the
 * route to the best one (or to the station selected) is drawn on the map. A double click on
 * the map searches around that point; a single click or a drag never moves the centre. In
 * that mode the address bar suggests places as you type (/api/geocode) and searches around
 * the one chosen.
 */
"use strict";

(() => {
  const API = "/api/";
  const LIST_LIMIT = 100;            // rows of the list; the map shows every station
  const HISTORY_DAYS = 90;
  const STALE_DAYS = 7;              // as the station ratings (docs/station_flags.md)
  const OPTIMAL_LIMIT = 5;           // best stations listed, and their routes drawn
  const MAX_OPTIMAL_KM = 25;         // as MAX_OPTIMAL_RADIUS_KM of the API
  const FOLLOW_MIN_KM = 0.2;         // a followed location searches again after moving this far
  const SUGGEST_DELAY_MS = 300;      // pause in the typing before asking for suggestions
  const SUGGEST_MIN_CHARS = 3;
  const SUGGEST_LIMIT = 6;
  const DEFAULT_PREFER = 0.85;       // "cheapest": price weights tuned on real data (docs/api.md)
  const MAX_RADIUS_KM = 200;         // as MAX_RADIUS_KM of the API
  const SERVICES = ["self", "attended", ""];
  const ROUTE_COLOUR = "#7b2cbf";    // apart from the price colours, blue to red
  // colour scale, cheap to expensive; the same stops as .legend .bar in app.css. Blue - grey - red,
  // no pale step: every stop keeps at least 2.3:1 contrast on the map's land, woods and sea
  // (#0e4a96, #3b82d6, #7d7d7d, #e0583a, #a50f15)
  const RAMP = [[14, 74, 150], [59, 130, 214], [125, 125, 125], [224, 88, 58], [165, 15, 21]];
  const NO_PRICE = "#555";           // outline of a hollow dot: a station with only suspect prices
  const SERIES_COLOURS = ["#1f5fa8", "#d7191c", "#2b8a3e", "#7b3fa0", "#e8590c", "#5c4033"];
  const RATING_TEXT = {
    "fine": "rated reliable",
    "not updated": "rated untrustworthy: prices often not updated for more than 7 days",
    "implausible": "rated untrustworthy: prices often implausible or far from those of similar stations",
    "both": "rated untrustworthy: prices often not updated and implausible",
    "too few days": "not rated: too few days with prices",
    "absent": "not rated: no prices in that quarter",
  };
  // location check of the registered point (docs/station_flags.md#location-flag): the stations
  // whose point is likely wrong are shown and ranked as the others, marked with PLACE_MARK
  const LOCATION_WRONG = new Set(["likely wrong"]);
  const LOCATION_TEXT = {
    "confirmed": "location confirmed on OpenStreetMap",
    "likely ok": "location likely right: a station of the same brand is mapped there",
    "check": "location not confirmed: check it on a map",
    "likely wrong": "the location on the map is likely wrong, so its distance and route may be too",
  };
  const PLACE_MARK = " 📍?";         // after the name of a station whose location is likely wrong

  const $ = (id) => document.getElementById(id);
  const state = {
    days: [], fuels: [], date: null, fuel: "E5", service: "",
    reliable: false, suspect: false, mode: "view", radius: 5, prefer: DEFAULT_PREFER,
    area: null,        // null (everywhere), {bbox: [minLon, minLat, maxLon, maxLat]} or {at: [lat, lon, km]}
    station: null,
    lastLoaded: null,  // the latest day with prices in the database
    pendingToday: null,  // today, while its prices are not published yet: it shows lastLoaded's
  };
  let map, markers, circle, ring, searchHere, routes;
  let data = null, rows = [], scale = null;
  let optimal = null, routeStation = null, watchId = null;
  let pricesSeq = 0, stationSeq = 0, optimalSeq = 0;
  let calendarMonth = null;  // "YYYY-MM" shown by the calendar
  let suggestions = [], activeSuggestion = -1, suggestTimer = null, suggestSeq = 0;

  // ------------------------------------------------------------------ helpers

  /** An element with attributes and children; strings become text nodes (never HTML). */
  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    node.append(...children.flat().filter((c) => c != null && c !== false));
    return node;
  }

  function svg(tag, attrs = {}, ...children) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    node.append(...children);
    return node;
  }

  async function getJSON(path, params = {}) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== null && value !== undefined && value !== "") query.set(key, value);
    }
    const text = query.toString();
    const url = API + path + (text ? "?" + text : "");
    const response = await fetch(url, {headers: {Accept: "application/json"}});
    let body = null;
    try { body = await response.json(); } catch { /* not JSON */ }
    if (!response.ok) {
      const error = new Error((body && body.error) || `${response.status} ${response.statusText}`);
      error.status = response.status;
      error.body = body;
      throw error;
    }
    return body;
  }

  function addDays(day, n) {
    const d = new Date(day + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }

  function daysBetween(a, b) {
    return Math.round((new Date(b + "T00:00:00Z") - new Date(a + "T00:00:00Z")) / 86400000);
  }

  const unitLabel = (unit) => (unit || "").replace("EUR/", "€/");
  const formatPrice = (v) => (v == null ? "–" : v.toFixed(3));
  const formatTime = (t) => (t ? t.replace("T", " ").slice(0, 16) : "unknown");

  function numbers(text, count) {
    if (!text) return null;
    const values = text.split(",").map(Number);
    return values.length === count && values.every(Number.isFinite) ? values : null;
  }

  /** Great-circle distance in km. */
  function distanceKm(lat1, lon1, lat2, lon2) {
    const rad = Math.PI / 180;
    const a = Math.sin((lat2 - lat1) * rad / 2) ** 2 +
      Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin((lon2 - lon1) * rad / 2) ** 2;
    return 2 * 6371.0088 * Math.asin(Math.sqrt(a));
  }

  function stationTitle(p) {
    const name = p.station_name && !/^\d+$/.test(p.station_name) ? p.station_name : null;
    return [p.brand, name].filter(Boolean).join(" · ") || `Station ${p.station_id}`;
  }

  function message(text, kind = "", ...extra) {
    const box = $("message");
    box.className = kind;
    box.replaceChildren(...(text ? [el("div", {}, text), ...extra] : []));
  }

  function busy(on) { document.body.classList.toggle("busy", on); }

  const latestDay = () => state.days[state.days.length - 1] || null;
  const romeToday = () => new Intl.DateTimeFormat("en-CA", {timeZone: "Europe/Rome"}).format(new Date());
  /** The day whose prices are shown for `day`: today, before MIMIT publishes it, the latest loaded. */
  const dataDay = (day) => (day === state.pendingToday ? state.lastLoaded : day);

  /** The unit of the fuel chosen, e.g. "€/l". */
  const fuelUnit = () => unitLabel((state.fuels.find((f) => f.code === state.fuel) ||
                                    state.fuels.find((f) => f.class === state.fuel) || {}).unit);

  /** A price against the average of the radius, in cents, e.g. "−2.4 c/l" (green) or "+1.0 c/l" (red). */
  function vsAverage(price, average) {
    const cents = Math.round((price - average) * 1000) / 10;
    const text = `${cents < 0 ? "−" : cents > 0 ? "+" : "±"}${Math.abs(cents).toFixed(1)} ${fuelUnit().replace("€", "c")}`;
    return el("span", {class: cents < 0 ? "cheaper" : cents > 0 ? "dearer" : null}, text);
  }

  /** The label of a "Best station" choice (index.html), undefined for an unknown value. */
  const preferText = (value) => [...$("prefer").options].find((o) => o.value === value)?.textContent;

  // ---------------------------------------------------------- URL fragment

  function readHash() {
    const p = new URLSearchParams(location.hash.slice(1));
    if (/^\d{4}-\d{2}-\d{2}$/.test(p.get("date") || "")) state.date = p.get("date");
    if (p.has("fuel")) state.fuel = p.get("fuel");
    if (SERVICES.includes(p.get("service"))) state.service = p.get("service");
    state.reliable = p.get("reliable") === "1";
    state.suspect = p.get("suspect") === "1";
    const bbox = numbers(p.get("bbox"), 4);
    let at = numbers(p.get("at"), 3);
    if (at && !(Math.abs(at[0]) <= 90 && Math.abs(at[1]) <= 180 && at[2] > 0 && at[2] <= MAX_RADIUS_KM)) at = null;
    state.area = bbox ? {bbox} : at ? {at} : null;
    if (at) { state.mode = "point"; state.radius = at[2]; }
    state.station = Number(p.get("station")) || null;
    if (preferText(p.get("prefer"))) state.prefer = Number(p.get("prefer"));
  }

  function writeHash() {
    const p = new URLSearchParams();
    // the latest day (today) is the default: left out, a reload or a bookmark shows the newest day
    if (state.date && state.date !== latestDay()) p.set("date", state.date);
    p.set("fuel", state.fuel);
    p.set("service", state.service);
    if (state.reliable) p.set("reliable", "1");
    if (state.suspect) p.set("suspect", "1");
    if (state.area && state.area.bbox) p.set("bbox", state.area.bbox.map((v) => v.toFixed(4)).join(","));
    if (state.area && state.area.at) {
      const [lat, lon, km] = state.area.at;
      p.set("at", [lat.toFixed(5), lon.toFixed(5), km].join(","));
    }
    if (state.station) p.set("station", state.station);
    if (state.prefer !== DEFAULT_PREFER) p.set("prefer", state.prefer);
    history.replaceState(null, "", "#" + p.toString().replaceAll("%2C", ","));
  }

  // ------------------------------------------------------------------- form

  function fillForm() {
    const fuel = $("fuel");
    const classes = el("optgroup", {label: "Fuel classes"});
    const standards = el("optgroup", {label: "Fuels (EN 16942)"});
    const classNames = {petrol: "Petrol (all)", diesel: "Diesel (all, incl. HVO)", lpg: "LPG"};
    for (const c of state.classes) classes.append(el("option", {value: c}, classNames[c] || c));
    for (const f of state.fuels) {
      standards.append(el("option", {value: f.code}, `${f.code} – ${f.name} (${unitLabel(f.unit)})`));
    }
    fuel.replaceChildren(standards, classes);
    const known = [...state.classes, ...state.fuels.map((f) => f.code)];
    if (!known.includes(state.fuel)) state.fuel = known.includes("E5") ? "E5" : known[0];
    fuel.value = state.fuel;

    document.querySelector(`input[name=service][value="${CSS.escape(state.service)}"]`).checked = true;
    document.querySelector(`input[name=mode][value="${state.mode}"]`).checked = true;
    $("radius").value = String(state.radius);
    if ($("radius").value !== String(state.radius)) {
      $("radius").append(el("option", {value: state.radius}, `${state.radius} km`));
      $("radius").value = String(state.radius);
    }
    $("reliable").checked = state.reliable;
    $("suspect").checked = state.suspect;
    $("prefer").value = String(state.prefer);
    showMode();
    updateDayButtons();
  }

  function showMode() {
    const point = state.mode === "point";
    $("point-options").hidden = !point;
    $("prefer-options").hidden = !point;
    $("address-field").hidden = !point;
    if (point) searchHere.getContainer().hidden = true;  // "Search this area" is for the map view
    $("area-hint").textContent = point
      ? "Search an address, use your location or double-click the map to choose the centre."
      : "Move the map, then press “Search this area”; double-click the map to search around a point.";
  }

  function updateDayButtons() {
    $("date").textContent = longDay(state.date);
    $("prev-day").disabled = !state.days.some((d) => d < state.date);
    $("next-day").disabled = !state.days.some((d) => d > state.date);
    $("date-hint").textContent = state.date === state.pendingToday
      ? `Today: the latest prices available, as at 08:00 on ${state.lastLoaded}. ` +
        "MIMIT publishes each day's prices the following morning."
      : state.date === latestDay() ? "The latest day loaded." : `Today is ${romeToday()}.`;
  }

  function setDate(day) {
    if (!day) return;
    state.date = day;
    updateDayButtons();
    search();
    if (state.station) showStation(state.station, false);
  }

  function bindForm() {
    $("filters").addEventListener("submit", (e) => e.preventDefault());
    $("date").addEventListener("click", () => ($("calendar").hidden ? openCalendar() : closeCalendar()));
    $("calendar").addEventListener("keydown", (e) => {
      if (e.key === "Escape") { closeCalendar(); $("date").focus(); }
    });
    // pointerdown: the target is still in the page (a month change replaces the calendar's buttons)
    document.addEventListener("pointerdown", (e) => {
      if (!$("calendar").hidden && !e.target.closest("#calendar, #date")) closeCalendar();
    });
    $("prev-day").addEventListener("click", () => setDate(state.days.filter((d) => d < state.date).pop()));
    $("next-day").addEventListener("click", () => setDate(state.days.find((d) => d > state.date)));
    $("fuel").addEventListener("change", () => { state.fuel = $("fuel").value; refresh(); });
    for (const input of document.querySelectorAll("input[name=service]")) {
      input.addEventListener("change", () => { state.service = input.value; refresh(); });
    }
    $("reliable").addEventListener("change", () => { state.reliable = $("reliable").checked; search(); });
    // suspect prices are never ranked by /api/optimal: no new route search
    $("suspect").addEventListener("change", () => {
      state.suspect = $("suspect").checked;
      search({withRoutes: false});
      if (state.station) showStation(state.station, false);
    });
    for (const input of document.querySelectorAll("input[name=mode]")) {
      input.addEventListener("change", () => {
        state.mode = input.value;
        showMode();
        if (state.mode === "view") {
          stopFollowing();
          clearCircle();
          $("address").value = "";
          searchArea();
        } else if (!(state.area && state.area.at)) {
          message("Search an address, use your location or double-click the map.");
        }
      });
    }
    $("radius").addEventListener("change", () => {
      state.radius = Number($("radius").value);
      if (state.area && state.area.at) setPoint(state.area.at[0], state.area.at[1]);
    });
    $("locate").addEventListener("click", () => (watchId === null ? follow() : stopFollowing()));
    $("prefer").addEventListener("change", () => {
      state.prefer = Number($("prefer").value);
      if (state.station) closeStation();  // the route then goes to the new best station
      writeHash();
      if (state.area && state.area.at) findOptimal();
    });
  }

  // --------------------------------------------------------------- calendar

  const longDay = (day) => new Date(day + "T00:00:00Z").toLocaleDateString(
    "en-GB", {weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC"});

  function openCalendar() {
    calendarMonth = state.date.slice(0, 7);
    renderCalendar();
    $("calendar").hidden = false;
    $("date").setAttribute("aria-expanded", "true");
    $("calendar").querySelector(".selected, .grid button:not(:disabled)").focus();
  }

  function closeCalendar() {
    $("calendar").hidden = true;
    $("date").setAttribute("aria-expanded", "false");
  }

  /** A month, Monday first: days with prices highlighted, the others plain (they offer the
   * nearest days with prices), days after today disabled. */
  function renderCalendar() {
    const [y, m] = calendarMonth.split("-").map(Number);
    const today = romeToday();
    const available = new Set(state.days);
    const month = (n) => new Date(Date.UTC(y, m - 1 + n, 1)).toISOString().slice(0, 7);
    const show = (n) => { calendarMonth = month(n); renderCalendar(); };
    const offset = (new Date(Date.UTC(y, m - 1, 1)).getUTCDay() + 6) % 7;
    const length = new Date(Date.UTC(y, m, 0)).getUTCDate();
    const cells = Array.from({length: offset}, () => el("span"));
    for (let i = 1; i <= length; i++) {
      const day = `${calendarMonth}-${String(i).padStart(2, "0")}`;
      const classes = [available.has(day) && "has-data", day === today && "today", day === state.date && "selected"];
      cells.push(el("button", {
        type: "button", class: classes.filter(Boolean).join(" ") || null, disabled: day > today,
        "aria-label": `${longDay(day)}${available.has(day) ? ", prices available" : ""}`,
        onclick: () => { closeCalendar(); setDate(day); },
      }, String(i)));
    }
    const title = new Date(Date.UTC(y, m - 1, 1)).toLocaleDateString(
      "en-GB", {month: "long", year: "numeric", timeZone: "UTC"});
    $("calendar").replaceChildren(
      el("div", {class: "head"},
        el("button", {type: "button", "aria-label": "Previous month",
                      disabled: calendarMonth <= state.days[0].slice(0, 7), onclick: () => show(-1)}, "‹"),
        el("span", {}, title),
        el("button", {type: "button", "aria-label": "Next month",
                      disabled: calendarMonth >= today.slice(0, 7), onclick: () => show(1)}, "›")),
      el("div", {class: "grid"}, ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"].map((d) => el("span", {class: "dow"}, d)),
         cells),
      el("p", {class: "hint"}, el("span", {class: "has-data-key"}), " days with prices"));
  }

  /** Filters that change the prices shown: the list, the map and the station's chart. */
  function refresh() {
    search();
    if (state.station) showStation(state.station, false);
  }

  // -------------------------------------------------------------------- map

  function initMap() {
    const tiles = document.body.dataset;
    // a double click chooses the centre of a search instead of zooming in (see dblclick below)
    map = L.map("map", {preferCanvas: true, doubleClickZoom: false}).setView([42.5, 12.5], 6);
    L.tileLayer(tiles.tileUrl, {maxZoom: 19, attribution: tiles.tileAttribution}).addTo(map);
    // routes under the station dots: their own pane, so their own canvas
    map.createPane("routes").style.zIndex = 390;
    routes = L.layerGroup().addTo(map);
    markers = L.layerGroup().addTo(map);

    const SearchHere = L.Control.extend({
      options: {position: "topright"},
      onAdd() {
        const button = el("button", {type: "button", class: "search-here", hidden: true}, "Search this area");
        L.DomEvent.disableClickPropagation(button);
        button.addEventListener("click", searchArea);
        return button;
      },
    });
    searchHere = new SearchHere().addTo(map);

    map.on("moveend", () => {
      if (!moving && state.mode === "view") searchHere.getContainer().hidden = false;
    });
    map.on("dblclick", (e) => {
      stopFollowing();  // a place chosen by hand replaces the followed location
      $("address").value = "";
      setPoint(e.latlng.lat, e.latlng.lng);
    });
  }

  let moving = false;
  /** Move the map without offering "Search this area". */
  function moveMap(move) {
    moving = true;
    try { move(); } finally { moving = false; }
  }

  function searchArea() {
    const b = map.getBounds();
    state.area = {bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]
      .map((v, i) => Math.max(i % 2 ? -90 : -180, Math.min(i % 2 ? 90 : 180, v)))};
    searchHere.getContainer().hidden = true;
    search();
  }

  /** A new centre for the search: the prices around it and the best stations by road. */
  function setPoint(lat, lon, {fit = true} = {}) {
    state.mode = "point";
    document.querySelector("input[name=mode][value=point]").checked = true;
    showMode();
    state.area = {at: [lat, lon, state.radius]};
    drawCircle();
    if (fit) moveMap(() => map.fitBounds(circle.getBounds(), {animate: false, padding: [20, 20]}));
    else if (!map.getBounds().contains([lat, lon])) moveMap(() => map.panTo([lat, lon], {animate: false}));
    search();
  }

  function drawCircle() {
    clearCircle();
    const [lat, lon, km] = state.area.at;
    circle = L.circle([lat, lon], {radius: km * 1000, color: "#1f5fa8", weight: 1.5,
                                   fillOpacity: 0.05, interactive: false}).addTo(map);
  }

  function clearCircle() {
    if (circle) circle.remove();
    circle = null;
  }

  /** Follow the browser's location: search around it, again whenever it moves FOLLOW_MIN_KM. */
  function follow() {
    if (!navigator.geolocation) {
      message("This browser cannot share its location.", "error");
      return;
    }
    message("Finding your location…");
    $("address").value = "";
    let first = true;
    watchId = navigator.geolocation.watchPosition(
      (pos) => {
        const {latitude: lat, longitude: lon} = pos.coords;
        const at = state.area && state.area.at;
        if (!first && at && distanceKm(at[0], at[1], lat, lon) < FOLLOW_MIN_KM) return;
        if (first) message("");
        setPoint(lat, lon, {fit: first});
        first = false;
      },
      (err) => {  // only a refusal ends the following; a slow or lost fix may come back
        if (err.code === err.PERMISSION_DENIED) {
          stopFollowing();
          message(`Location not available: ${err.message || "permission denied"}`, "error");
        } else if (first) {
          message("Still looking for your location…");
        }
      },
      {enableHighAccuracy: true, maximumAge: 30000});
    $("locate").textContent = "Stop following";
    $("locate").setAttribute("aria-pressed", "true");
  }

  function stopFollowing() {
    if (watchId !== null) navigator.geolocation.clearWatch(watchId);
    watchId = null;
    $("locate").textContent = "Use my location";
    $("locate").setAttribute("aria-pressed", "false");
  }

  // ------------------------------------------------------------ address bar

  /** Suggestions while typing (after a pause), arrows and Enter to choose, Escape to close. */
  function bindSearch() {
    const input = $("address");
    input.addEventListener("input", () => {
      clearTimeout(suggestTimer);
      const query = input.value.trim();
      if (query.length < SUGGEST_MIN_CHARS) {
        suggestSeq++;
        showSuggestions([]);
        return;
      }
      suggestTimer = setTimeout(() => suggest(query), SUGGEST_DELAY_MS);
    });
    input.addEventListener("keydown", (e) => {
      const query = input.value.trim();
      if ((e.key === "ArrowDown" || e.key === "ArrowUp") && suggestions.length) {
        e.preventDefault();
        const step = e.key === "ArrowDown" ? 1 : -1;
        setActiveSuggestion((activeSuggestion + step + suggestions.length) % suggestions.length);
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (suggestions.length) chooseSuggestion(suggestions[Math.max(activeSuggestion, 0)]);
        else if (query.length >= SUGGEST_MIN_CHARS) {
          clearTimeout(suggestTimer);
          suggest(query, true);  // Enter before the suggestions came: one search, take the first
        }
      } else if (e.key === "Escape") {
        showSuggestions([]);
      }
    });
    input.addEventListener("blur", () => showSuggestions([]));
  }

  /** Suggestions while typing; with `final` (Enter), one search whose first place is taken. */
  async function suggest(query, final = false) {
    const seq = ++suggestSeq;
    const centre = map.getCenter();  // nearer places first
    if (final) showSuggestions([], "Searching…");
    try {
      const result = await getJSON("geocode", {q: query, limit: SUGGEST_LIMIT, final: final ? "true" : "",
                                               lat: centre.lat.toFixed(3), lon: centre.lng.toFixed(3)});
      if (seq !== suggestSeq) return;
      if (final && result.results.length) chooseSuggestion(result.results[0]);
      else showSuggestions(result.results, "No place found in Italy.");
    } catch (error) {
      if (seq !== suggestSeq) return;
      showSuggestions([], final ? error.message : "No suggestions right now: press Enter to search.");
    }
  }

  /** The suggestions list; `empty` is shown when there are none (nothing shown without it). */
  function showSuggestions(results, empty = "") {
    suggestions = results;
    activeSuggestion = -1;
    const items = results.map((r, i) => el("li", {
      id: `suggestion-${i}`, role: "option", "aria-selected": "false",
      // mousedown, not click: it comes before the input's blur, which closes the list
      onmousedown: (e) => { e.preventDefault(); chooseSuggestion(r); },
    }, el("span", {class: "name"}, r.name), r.detail ? el("span", {class: "sub"}, r.detail) : null));
    if (!results.length && empty) items.push(el("li", {class: "empty", role: "presentation"}, empty));
    const list = $("suggestions");
    list.replaceChildren(...items);
    list.hidden = !items.length;
    $("address").setAttribute("aria-expanded", String(Boolean(results.length)));
    $("address").removeAttribute("aria-activedescendant");
  }

  function setActiveSuggestion(i) {
    activeSuggestion = i;
    [...$("suggestions").children].forEach((li, k) => {
      li.classList.toggle("active", k === i);
      li.setAttribute("aria-selected", String(k === i));
    });
    $("address").setAttribute("aria-activedescendant", `suggestion-${i}`);
    $(`suggestion-${i}`).scrollIntoView({block: "nearest"});
  }

  /** Search around the place chosen: the prices, the best stations and their routes. */
  function chooseSuggestion(place) {
    clearTimeout(suggestTimer);
    suggestSeq++;
    $("address").value = place.label;
    showSuggestions([]);
    stopFollowing();
    setPoint(place.lat, place.lon);
  }

  // ------------------------------------------------------- optimal stations

  /** The best stations around the point by price and driving distance (/api/optimal). */
  async function findOptimal() {
    const [lat, lon, km] = state.area.at;
    const seq = ++optimalSeq;
    const box = $("optimal");
    const head = el("h2", {}, "Best stations nearby");
    box.hidden = false;
    if (km > MAX_OPTIMAL_KM) {
      optimal = null;
      drawRoutes();
      box.replaceChildren(head, el("p", {class: "muted"},
        `Routes are only computed within ${MAX_OPTIMAL_KM} km: choose a smaller radius.`));
      return;
    }
    box.replaceChildren(head, el("p", {class: "muted"}, "Finding the routes…"));
    try {
      const result = await getJSON("optimal", {
        lat, lon, radius_km: km, date: dataDay(state.date), fuel: state.fuel, service: state.service,
        reliable: state.reliable ? "true" : "", price_weight: state.prefer, routes: OPTIMAL_LIMIT});
      if (seq !== optimalSeq) return;
      optimal = result;
      routeStation = hasRoute(state.station) ? state.station : result.best;
      renderOptimal();
      drawRoutes();
    } catch (error) {
      if (seq !== optimalSeq) return;
      optimal = null;
      drawRoutes();
      box.replaceChildren(head, el("p", {class: "flag"}, `Routes not available: ${error.message}`));
    }
  }

  function clearOptimal() {
    optimalSeq++;
    optimal = null;
    routeStation = null;
    drawRoutes();
    $("optimal").hidden = true;
  }

  /** Whether station `id` is among the best listed, which come with their route. */
  function hasRoute(id) {
    return Boolean(optimal && optimal.stations.slice(0, OPTIMAL_LIMIT)
      .some((s) => s.station_id === id && s.route));
  }

  /** Show the route to station `id` if it is among the best, else the route to the best one. */
  function selectRoute(id) {
    if (!optimal) return;
    const next = hasRoute(id) ? id : optimal.best;
    if (next === routeStation) return;
    routeStation = next;
    renderOptimal();
    drawRoutes();
  }

  /** Mean price of every station reachable within the radius (the same fuel and service). */
  const optimalAverage = () => optimal.stations.reduce((sum, s) => sum + s.price, 0) / optimal.stations.length;

  function renderOptimal() {
    const shown = optimal.stations.slice(0, OPTIMAL_LIMIT);
    const parts = [
      el("h2", {}, "Best stations nearby"),
      el("p", {class: "muted"}, optimal.count
        ? `${optimal.count} stations reachable by road within ${optimal.radius_km} km, ranked: ` +
          `${preferText(String(optimal.price_weight)) || `price weight ${optimal.price_weight}`}.`
        : `No station reachable by road within ${optimal.radius_km} km for this fuel.`),
    ];

    if (shown.length) {
      parts.push(el("ol", {class: "optimal-list"}, shown.map((s, i) => el("li",
        {"data-id": s.station_id, class: s.station_id === routeStation ? "selected" : null},
        el("button", {type: "button", onclick: () => showStation(s.station_id, false),
                      title: "Show the route and the station"},
          el("span", {class: "price"}, formatPrice(s.price)),
          el("span", {}, stationTitle(s), s.rating && s.rating.untrustworthy ? " ⚠" : "", placeMark(s.rating),
             i === 0 ? el("span", {class: "badge"}, "best") : null),
          el("span", {class: "sub"},
             `${s.drive_km.toFixed(1)} km, ${Math.max(1, Math.round(s.drive_min))} min by road · ` +
             `${s.fuel}${s.self_service ? " self" : " attended"}`),
          placeMark(s.rating) ? el("span", {class: "sub place"}, placeNote(s.rating)) : null)))));
    }
    $("optimal").replaceChildren(...parts);
  }

  /** The routes of the stations listed, faint, and the route chosen on top, highlighted. */
  function drawRoutes() {
    routes.clearLayers();
    if (!optimal || !optimal.stations.length) return;
    const latlngs = (s) => s.route.coordinates.map(([x, y]) => [y, x]);
    const shown = optimal.stations.slice(0, OPTIMAL_LIMIT);
    for (const s of shown) {
      if (s.station_id === routeStation || !s.route) continue;
      L.polyline(latlngs(s), {pane: "routes", color: ROUTE_COLOUR, weight: 3, opacity: 0.25,
                              interactive: false}).addTo(routes);
    }
    const chosen = shown.find((s) => s.station_id === routeStation && s.route);
    if (chosen) {
      const line = latlngs(chosen);
      L.polyline(line, {pane: "routes", color: "#fff", weight: 9, opacity: 0.9, interactive: false})
        .addTo(routes);
      L.polyline(line, {pane: "routes", color: ROUTE_COLOUR, weight: 5, opacity: 0.95,
                        bubblingMouseEvents: false})
        .bindTooltip(el("span", {}, `${chosen.drive_km.toFixed(1)} km, ` +
          `${Math.max(1, Math.round(chosen.drive_min))} min by road to ${stationTitle(chosen)}`), {sticky: true})
        .addTo(routes);
    }
    const [lon, lat] = optimal.origin.coordinates;
    L.circleMarker([lat, lon], {pane: "routes", radius: 6, color: "#fff", weight: 2, fillColor: "#111",
                                fillOpacity: 1, interactive: false}).addTo(routes);
    // the average of the radius, joined to the circle's edge (north-east), and the chosen station against it
    const average = optimalAverage();
    const label = (latlng, direction, content) => L.tooltip({permanent: true, direction, className: "map-label"})
      .setLatLng(latlng).setContent(content).addTo(routes);
    const edge = (km) => [lat + km / 111.32 * Math.SQRT1_2,
                          lon + km / (111.32 * Math.cos(lat * Math.PI / 180)) * Math.SQRT1_2];
    const km = optimal.radius_km;
    L.polyline([edge(km), edge(km * 1.25)], {pane: "routes", color: "#1f5fa8", weight: 2,
                                              interactive: false}).addTo(routes);
    label(edge(km * 1.25), "right", el("span", {}, `avg ${formatPrice(average)} ${fuelUnit()}`));
    if (chosen) {
      const [x, y] = chosen.geometry.coordinates;
      label([y, x], "top", vsAverage(chosen.price, average));
    }
  }

  // ----------------------------------------------------------------- prices

  async function search({fit = false, withRoutes = true} = {}) {
    const params = {date: dataDay(state.date), fuel: state.fuel, service: state.service,
                    reliable: state.reliable ? "true" : "", suspect: state.suspect ? "true" : ""};
    if (state.area && state.area.bbox) params.bbox = state.area.bbox.join(",");
    if (state.area && state.area.at) [params.lat, params.lon, params.radius_km] = state.area.at;
    const seq = ++pricesSeq;
    writeHash();
    if (!(state.area && state.area.at)) clearOptimal();
    else if (withRoutes) findOptimal();
    busy(true);
    try {
      const result = await getJSON("prices", params);
      if (seq !== pricesSeq) return;
      data = result;
      message("");
      render(fit);
    } catch (error) {
      if (seq !== pricesSeq) return;
      data = null;
      rows = [];
      markers.clearLayers();
      $("summary").replaceChildren();
      $("list").replaceChildren();
      $("list-title").hidden = true;
      if (error.status === 404 && error.body && ("previous" in error.body || "next" in error.body)) {
        const {previous, next} = error.body;
        message(`No prices for ${state.date}: that day is not in the database.`, "error",
                previous && el("button", {type: "button", onclick: () => setDate(previous)}, `‹ ${previous}`),
                next && el("button", {type: "button", onclick: () => setDate(next)}, `${next} ›`));
      } else {
        message(error.message, "error");
      }
    } finally {
      if (seq === pricesSeq) busy(false);
    }
  }

  /** The station's lowest price among those returned (suspect prices left out). */
  function stationPrice(feature) {
    const prices = feature.properties.prices.filter((p) => !p.suspect).map((p) => p.price);
    return prices.length ? Math.min(...prices) : null;
  }

  function makeScale(sorted) {
    if (!sorted.length) return null;
    const q = (p) => sorted[Math.round(p * (sorted.length - 1))];
    let lo = q(0.05), hi = q(0.95);
    if (hi - lo < 0.01) { lo -= 0.005; hi += 0.005; }
    const colour = (v) => {
      const t = Math.min(1, Math.max(0, (v - lo) / (hi - lo))) * (RAMP.length - 1);
      const i = Math.min(RAMP.length - 2, Math.floor(t));
      const u = t - i;
      return `rgb(${RAMP[i].map((c, k) => Math.round(c + (RAMP[i + 1][k] - c) * u)).join(",")})`;
    };
    return {lo, hi, colour};
  }

  /** PLACE_MARK if the station's registered location is likely wrong, else "". */
  function placeMark(rating) {
    return rating && LOCATION_WRONG.has(rating.location) ? PLACE_MARK : "";
  }

  /** "Location likely wrong: <reason>" for a station marked by placeMark. */
  function placeNote(rating) {
    return `${PLACE_MARK.trim()} Location likely wrong` +
           (rating.location_reasons ? `: ${rating.location_reasons}` : "");
  }

  function render(fit) {
    markers.clearLayers();
    rows = data.features.map((feature) => ({feature, price: stationPrice(feature)}));
    scale = makeScale(rows.map((r) => r.price).filter((v) => v != null).sort((a, b) => a - b));
    for (const row of rows) {
      const p = row.feature.properties;
      const [lon, lat] = row.feature.geometry.coordinates;
      const untrustworthy = p.rating && p.rating.untrustworthy;
      const hollow = row.price == null || !scale;  // only suspect prices: no colour to give
      row.marker = L.circleMarker([lat, lon], {
        radius: 7,
        weight: untrustworthy || hollow ? 2 : 1,
        color: untrustworthy ? "#222" : hollow ? NO_PRICE : "#fff",
        dashArray: untrustworthy ? "2 3" : null,
        fillColor: hollow ? "#fff" : scale.colour(row.price),
        fillOpacity: hollow ? 0 : untrustworthy ? 0.55 : 0.9,
        bubblingMouseEvents: false,
      });
      row.marker.bindTooltip(el("span", {}, `${formatPrice(row.price)} · ${stationTitle(p)}`,
        placeMark(p.rating) ? [el("br"), placeNote(p.rating)] : null));
      row.marker.on("click", () => showStation(p.station_id, false));
      row.marker.addTo(markers);
    }
    rows.sort((a, b) => (a.price ?? Infinity) - (b.price ?? Infinity) || a.feature.id - b.feature.id);
    if (fit && rows.length) {
      moveMap(() => map.fitBounds(L.featureGroup(rows.map((r) => r.marker)).getBounds(),
                                  {animate: false, padding: [20, 20], maxZoom: 15}));
    }
    renderSummary();
    renderList();
    highlight(state.station, false);
  }

  function renderSummary() {
    const s = data.stats;
    const unit = fuelUnit();
    const parts = [
      el("h2", {}, `${data.date === state.date ? data.date : `Today, ${state.date} (latest prices: ${data.date})`}` +
         ` · ${$("fuel").selectedOptions[0].textContent.split(" – ")[0]}`),
      el("p", {class: "stats"}, `${s.stations} stations, ${s.prices} prices` +
         (s.without_location ? ` (${s.without_location} stations without coordinates not shown)` : "")),
    ];
    for (const [code, f] of Object.entries(s.by_fuel)) {
      parts.push(el("p", {class: "stats muted"},
        `${code}: lowest ${formatPrice(f.min)}, median ${formatPrice(f.median)}, highest ${formatPrice(f.max)} ${unit}`));
    }
    if (scale) {
      parts.push(el("div", {class: "legend"},
        el("div", {class: "bar"}),
        el("div", {class: "ticks"},
           el("span", {}, `≤ ${formatPrice(scale.lo)}`), el("span", {}, formatPrice((scale.lo + scale.hi) / 2)),
           el("span", {}, `≥ ${formatPrice(scale.hi)} ${unit}`)),
        el("div", {class: "key"}, "Colour: the station's lowest price. ", el("span", {class: "dashed-dot"}),
           ` rated untrustworthy${data.rating_quarter ? ` in ${data.rating_quarter}` : ""}.`),
        rows.some((r) => r.price == null)
          ? el("div", {class: "key"}, el("span", {class: "swatch hollow"}), " only suspect prices.") : null,
        data.features.some((f) => placeMark(f.properties.rating))
          ? el("div", {class: "key"}, `${PLACE_MARK.trim()} location on the map likely wrong.`) : null));
    }
    if (!s.stations) parts.push(el("p", {}, "No station matches. Try another area, fuel or day."));
    $("summary").replaceChildren(...parts);
  }

  function renderList() {
    const shown = rows.slice(0, LIST_LIMIT);
    $("list-title").hidden = !rows.length;
    $("list-title").textContent = rows.length > LIST_LIMIT
      ? `Cheapest ${LIST_LIMIT} of ${rows.length} stations` : "Stations, cheapest first";
    $("list").replaceChildren(...shown.map((row) => {
      const p = row.feature.properties;
      const where = [p.address, p.municipality && `${p.municipality} (${p.province})`]
        .filter(Boolean).join(", ");
      const hollow = row.marker.options.fillOpacity === 0;
      const swatch = el("span", {class: hollow ? "swatch hollow" : "swatch"});
      if (!hollow) swatch.style.background = row.marker.options.fillColor;
      return el("li", {"data-id": p.station_id, class: p.station_id === state.station ? "selected" : null},
        el("button", {type: "button", onclick: () => showStation(p.station_id, true)},
          el("span", {class: "price"}, swatch, formatPrice(row.price)),
          el("span", {}, stationTitle(p), p.rating && p.rating.untrustworthy ? " ⚠" : "", placeMark(p.rating)),
          el("span", {class: "sub"}, where,
             p.distance_km != null ? ` · ${p.distance_km.toFixed(1)} km` : ""),
          placeMark(p.rating) ? el("span", {class: "sub place"}, placeNote(p.rating)) : null));
    }));
  }

  // ---------------------------------------------------------------- station

  function highlight(id, pan, fallback) {
    if (ring) ring.remove();
    ring = null;
    selectRoute(id);
    for (const li of $("list").children) li.classList.toggle("selected", Number(li.dataset.id) === id);
    if (!id) return;
    const row = rows.find((r) => r.feature.id === id);
    const latlng = row ? row.marker.getLatLng() : fallback;
    if (!latlng) return;
    ring = L.circleMarker(latlng, {radius: 12, color: "#111", weight: 3, fill: false,
                                   interactive: false}).addTo(map);
    if (pan) moveMap(() => map.setView(latlng, Math.max(map.getZoom(), 14), {animate: false}));
  }

  async function showStation(id, pan) {
    state.station = id;
    writeHash();
    highlight(id, pan);
    const box = $("station");
    box.hidden = false;
    box.replaceChildren(el("p", {class: "muted"}, "Loading the station…"));
    const seq = ++stationSeq;
    try {
      const [station, history] = await Promise.all([
        getJSON(`stations/${id}`, {date: dataDay(state.date)}),
        getJSON(`stations/${id}/prices`, {from: addDays(dataDay(state.date), 1 - HISTORY_DAYS),
                                         to: dataDay(state.date),
                                         fuel: state.fuel, service: state.service}),
      ]);
      if (seq !== stationSeq) return;
      renderStation(station, history);
      const d = station.details;
      if (!ring && d && d.latitude != null) highlight(id, pan, L.latLng(d.latitude, d.longitude));
    } catch (error) {
      if (seq !== stationSeq) return;
      box.replaceChildren(stationHead(`Station ${id}`), el("p", {class: "flag"}, error.message));
    }
    if (pan) box.scrollIntoView({block: "nearest", behavior: "smooth"});
  }

  function closeStation() {
    state.station = null;
    stationSeq++;
    $("station").hidden = true;
    highlight(null);
    writeHash();
  }

  function stationHead(title) {
    return el("div", {class: "head"}, el("h2", {}, title),
              el("button", {type: "button", "aria-label": "Close", onclick: closeStation}, "×"));
  }

  function renderStation(st, history) {
    const d = st.details || {};
    const item = (label, value) => (value ? [el("dt", {}, label), el("dd", {}, value)] : []);
    const rating = st.rating;
    let ratingNode = null;
    if (rating) {
      ratingNode = el("div", {class: rating.untrustworthy ? "rating bad" : "rating"},
        `${rating.untrustworthy ? "⚠ " : ""}${rating.quarter}: ${RATING_TEXT[rating.flag] || rating.flag}.`);
    }
    let locationNode = null;
    if (rating && rating.location) {
      const wrong = LOCATION_WRONG.has(rating.location);
      const text = LOCATION_TEXT[rating.location] || rating.location;
      locationNode = el("div", {class: wrong ? "rating bad" : "rating"},
        `${wrong ? PLACE_MARK.trim() + " " : ""}${rating.quarter}: ${text}.`,
        rating.location_reasons && rating.location !== "confirmed"
          ? el("span", {}, ` Why: ${rating.location_reasons}.`) : null);
    }
    $("station").replaceChildren(
      stationHead(stationTitle({...d, station_id: st.station_id})),
      el("dl", {},
        item("Address", [d.address, d.municipality && `${d.municipality} (${d.province})`].filter(Boolean).join(", ")),
        item("Operator", d.operator),
        item("Type", d.station_type),
        item("Name", d.station_name),
        item("Station ID", String(st.station_id)),
        item("Seen", st.first_seen && `${st.first_seen} to ${st.last_seen}`)),
      ratingNode,
      locationNode,
      el("h3", {}, `Prices on ${st.date}`),
      pricesTable(st),
      el("h3", {}, `Last ${HISTORY_DAYS} days`),
      chart(history, st.date));
  }

  function pricesTable(st) {
    if (!st.prices.length) return el("p", {class: "muted"}, "No prices that day.");
    const selected = new Set(state.fuels.filter((f) => f.code === state.fuel || f.class === state.fuel)
                                        .map((f) => f.code));
    const cutoff = addDays(st.date, -STALE_DAYS) + "T08:00:00";
    return el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Fuel"), el("th", {}, "Service"),
                         el("th", {}, "Price"), el("th", {}, "Reported"))),
      el("tbody", {}, st.prices.map((p) => {
        const old = p.reported_at && p.reported_at < cutoff;
        const match = selected.has(p.standard) &&
          (state.service === "" || p.self_service === (state.service === "self"));
        return el("tr", {class: match ? "match" : null},
          el("td", {}, p.fuel, p.standard && p.standard !== p.fuel ? el("span", {class: "muted"}, ` ${p.standard}`) : null,
             p.qc_flags.length ? el("div", {class: "flag"}, p.qc_flags.join(", ")) : null),
          el("td", {}, p.self_service ? "self" : "attended"),
          el("td", {class: "num"}, formatPrice(p.price)),
          el("td", {class: old ? "old" : null,
                    title: old ? `not updated for ${daysBetween(p.reported_at.slice(0, 10), st.date)} days` : null},
             formatTime(p.reported_at)));
      })));
  }

  /** A line per fuel name and service mode; gaps (days without data) break the line. */
  function chart(history, day) {
    const prices = history.prices;
    if (!prices.length) return el("p", {class: "muted"}, "No prices for this fuel and service in the period.");
    const W = 340, H = 150, L0 = 40, R0 = 8, T0 = 8, B0 = 20;
    const span = Math.max(1, daysBetween(history.from, history.to));
    const values = prices.map((p) => p.price);
    let lo = Math.min(...values), hi = Math.max(...values);
    if (hi - lo < 0.02) { lo -= 0.01; hi += 0.01; }
    const x = (date) => L0 + (W - L0 - R0) * daysBetween(history.from, date) / span;
    const y = (v) => T0 + (H - T0 - B0) * (hi - v) / (hi - lo);

    const series = new Map();
    for (const p of prices) {
      const key = `${p.fuel}, ${p.self_service ? "self" : "attended"}`;
      if (!series.has(key)) series.set(key, []);
      series.get(key).push(p);
    }
    const plot = svg("svg", {viewBox: `0 0 ${W} ${H}`, role: "img",
                             "aria-label": `Price history from ${history.from} to ${history.to}`});
    for (const v of [lo, (lo + hi) / 2, hi]) {
      plot.append(svg("line", {class: "grid", x1: L0, x2: W - R0, y1: y(v), y2: y(v)}),
                  svg("text", {class: "axis", x: L0 - 4, y: y(v) + 3, "text-anchor": "end"}, v.toFixed(3)));
    }
    plot.append(svg("line", {class: "today", x1: x(day), x2: x(day), y1: T0, y2: H - B0}),
                svg("text", {class: "axis", x: L0, y: H - 6}, history.from),
                svg("text", {class: "axis", x: W - R0, y: H - 6, "text-anchor": "end"}, history.to));
    const legend = el("ul");
    [...series.entries()].forEach(([key, points], i) => {
      const colour = SERIES_COLOURS[i % SERIES_COLOURS.length];
      let segment = [];
      const flush = () => {
        if (segment.length === 1) {
          plot.append(svg("circle", {cx: segment[0][0], cy: segment[0][1], r: 1.8, fill: colour}));
        } else if (segment.length) {
          plot.append(svg("polyline", {class: "series", stroke: colour,
                                       points: segment.map((pt) => pt.join(",")).join(" ")}));
        }
        segment = [];
      };
      let previous = null;
      for (const p of points) {
        if (previous && daysBetween(previous, p.date) > 1) flush();
        // a step line: the price holds until the next day's
        if (segment.length) segment.push([x(p.date), segment[segment.length - 1][1]]);
        segment.push([x(p.date), y(p.price)]);
        previous = p.date;
      }
      flush();
      const last = points[points.length - 1];
      const swatch = el("span", {class: "swatch"});
      swatch.style.background = colour;
      legend.append(el("li", {}, swatch, `${key}: ${formatPrice(last.price)} on ${last.date}`));
    });
    return el("div", {class: "chart"}, plot, legend);
  }

  // ------------------------------------------------------------------- start

  async function start() {
    initMap();
    bindForm();
    bindSearch();
    readHash();
    busy(true);
    let dates, fuels;
    try {
      [dates, fuels] = await Promise.all([getJSON("dates"), getJSON("fuels")]);
    } catch (error) {
      message(`The API is not available: ${error.message}`, "error");
      busy(false);
      return;
    }
    busy(false);
    state.days = dates.days;
    state.fuels = fuels.fuels;
    // no "natural gas" class: CNG (cars) and LNG (trucks) are not interchangeable, so not compared
    state.classes = fuels.classes.filter((c) => c !== "natural_gas");
    if (!state.days.length) {
      message("The database has no prices yet: the server is still loading them.");
      return;
    }
    state.lastLoaded = dates.last;
    const today = romeToday();
    if (today > dates.last) {  // today, before its prices are published
      state.pendingToday = today;
      state.days.push(today);
    }
    if (!state.date) state.date = latestDay();
    fillForm();

    const area = state.area;
    if (area && area.bbox) {
      const [w, s, e, n] = area.bbox;
      moveMap(() => map.fitBounds([[s, w], [n, e]], {animate: false}));
    } else if (area && area.at) {
      drawCircle();
      moveMap(() => map.fitBounds(circle.getBounds(), {animate: false, padding: [20, 20]}));
    }
    await search({fit: !area});
    if (state.station) showStation(state.station, false);
  }

  document.addEventListener("DOMContentLoaded", start);
})();
