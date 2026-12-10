/* Price trends page (insights.html): the monthly prices by province of /api/insights, as the
   Shiny app of deploy/price_trend_plots (app.R). Plain script, no build step. */
(() => {
  "use strict";

  const API = "/api/";
  const CLASSES = [["diesel", "Diesel"], ["petrol", "Petrol"], ["lpg", "LPG"], ["natural_gas", "Natural gas"]];
  const STANDARDS = ["B7", "E5", "LPG", "CNG", "LNG", "XTL"].map((code) => [code, code]);
  const COLOURS = {GO: "#A61C00", PN: "#6AA84F", TS: "#3C78D8", UD: "#E69138"};  // as app.R
  const NAMES = {GO: "Gorizia", PN: "Pordenone", TS: "Trieste", UD: "Udine"};
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const RETRY_MS = 10000;  // while the API prepares the monthly prices (503)
  const W = 900, H = 420, L0 = 56, R0 = 12, T0 = 12, B0 = 28;  // chart size and margins (SVG units)
  const BADGE = 8;  // radius of an event's numbered badge

  const $ = (id) => document.getElementById(id);
  let data = null, seq = 0, retryTimer = null;
  const range = {from: null, to: null};  // the months chosen; null: the first or last one
  const hiddenEvents = new Set();  // numbers of the events unticked in the list

  // ------------------------------------------------------------------ helpers

  /** An element with attributes and children; strings become text nodes (never HTML). */
  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null || value === false) continue;
      if (key === "class") node.className = value;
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

  async function getJSON(path, params) {
    const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v));
    const response = await fetch(`${API}${path}?${query}`, {headers: {Accept: "application/json"}});
    let body = null;
    try { body = await response.json(); } catch { /* not JSON */ }
    if (!response.ok) {
      const error = new Error((body && body.error) || `${response.status} ${response.statusText}`);
      error.status = response.status;
      throw error;
    }
    return body;
  }

  function message(text, kind = "") {
    $("message").textContent = text;
    $("message").className = kind;
  }

  const monthIndex = (month) => Number(month.slice(0, 4)) * 12 + Number(month.slice(5, 7)) - 1;
  const monthText = (month) => `${MONTHS[Number(month.slice(5, 7)) - 1]} ${month.slice(0, 4)}`;
  const unitText = (unit) => (unit === "EUR/kg" ? "€ / kg" : "€ / litre");

  /** A round step for about `count` ticks between lo and hi. */
  function tickStep(lo, hi, count) {
    const raw = (hi - lo) / count, power = 10 ** Math.floor(Math.log10(raw));
    return [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw);
  }

  // ------------------------------------------------------------------ data

  function fillFuels() {
    const options = $("level").value === "class" ? CLASSES : STANDARDS;
    $("fuel").replaceChildren(...options.map(([value, text]) => el("option", {value}, text)));
  }

  function fillStationTypes(types) {
    const chosen = $("station-type").value;
    $("station-type").replaceChildren(el("option", {value: ""}, "All"),
      ...types.map((t) => el("option", {value: t, selected: t === chosen}, t)));
  }

  function fillMonths() {
    const months = [...new Set(Object.values(data.provinces).flat().map((r) => r.month))].sort();
    for (const [id, edge] of [["from", months[0]], ["to", months[months.length - 1]]]) {
      const wanted = range[id] && months.includes(range[id]) ? range[id] : edge;
      $(id).replaceChildren(...months.map((m) => el("option", {value: m, selected: m === wanted}, monthText(m))));
      $(id).disabled = !months.length;
    }
  }

  async function load() {
    clearTimeout(retryTimer);
    const mine = ++seq;
    message("Loading…");
    try {
      const answer = await getJSON("insights", {
        level: $("level").value, fuel: $("fuel").value, service: $("service").value,
        station_type: $("station-type").value});
      if (mine !== seq) return;
      data = answer;
      fillStationTypes(data.station_types);
      fillMonths();
      message("");
      draw();
    } catch (error) {
      if (mine !== seq) return;
      if (error.status === 503) {
        message("Preparing the monthly prices since 2015 (about a minute)…");
        retryTimer = setTimeout(load, RETRY_MS);
      } else {
        message(`The prices are not available: ${error.message}`, "error");
      }
    }
  }

  // ------------------------------------------------------------------ chart

  function draw() {
    const from = $("from").value, to = $("to").value;
    const series = Object.entries(data.provinces)
      .map(([province, rows]) => [province, rows.filter((r) => r.month >= from && r.month <= to)])
      .filter(([, rows]) => rows.length);
    if (!series.length) {
      $("plot").replaceChildren(el("p", {class: "muted"}, "No prices for this choice."));
      return;
    }
    const all = series.flatMap(([, rows]) => rows);
    let lo = Math.min(...all.map((r) => Math.min(r.q25, r.mean)));
    let hi = Math.max(...all.map((r) => Math.max(r.q75, r.mean)));
    const pad = Math.max((hi - lo) * 0.04, 0.005);
    lo -= pad; hi += pad;
    const first = monthIndex(from), span = Math.max(1, monthIndex(to) - first);
    const xAt = (index) => L0 + (W - L0 - R0) * (index - first) / span;
    const x = (month) => xAt(monthIndex(month));
    // events in the range, numbered as in data.events; those ticked in the list get a badge over
    // their dashed line, a row higher when it would touch the one before
    const inRange = [], events = [];
    data.events.forEach((e, i) => {
      const month = e.date.slice(0, 7), day = Number(e.date.slice(8, 10));
      if (month < from || month > to) return;
      const days = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)), 0)).getUTCDate();
      const event = {...e, number: i + 1, ex: xAt(monthIndex(month) + (day - 1) / days), level: 0,
                     text: `${day} ${monthText(month)}`};
      inRange.push(event);
      if (hiddenEvents.has(event.number)) return;
      const before = events[events.length - 1];
      if (before && event.ex - before.ex < 2 * BADGE + 2) event.level = (before.level + 1) % 3;
      events.push(event);
    });
    const levels = events.length ? Math.max(...events.map((e) => e.level)) + 1 : 0;
    const top = T0 + levels * (2 * BADGE + 2);
    const y = (v) => top + (H - top - B0) * (hi - v) / (hi - lo);

    const plot = svg("svg", {viewBox: `0 0 ${W} ${H}`, role: "img",
                             "aria-label": `Monthly mean price by province, ${monthText(from)} to ${monthText(to)}`});
    // y grid and labels
    const step = tickStep(lo, hi, 6);
    for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
      plot.append(svg("line", {class: "grid", x1: L0, x2: W - R0, y1: y(v), y2: y(v)}),
                  svg("text", {class: "axis", x: L0 - 6, y: y(v) + 4, "text-anchor": "end"}, v.toFixed(2)));
    }
    plot.append(svg("text", {class: "axis", transform: `translate(14 ${(top + H - B0) / 2}) rotate(-90)`,
                             "text-anchor": "middle"}, `Mean price (${unitText(data.unit)})`));
    // x labels: every January (every month of a short range), as app.R's yearly breaks
    const years = monthIndex(to) - first >= 24;
    for (let i = first; i <= first + span; i++) {
      if (years ? i % 12 === 0 : true) {
        const label = years ? String(Math.floor(i / 12)) : MONTHS[i % 12];
        plot.append(svg("line", {class: "grid", x1: xAt(i), x2: xAt(i), y1: H - B0, y2: H - B0 + 4}),
                    svg("text", {class: "axis", x: xAt(i), y: H - 8, "text-anchor": "middle"}, label));
      }
    }
    // bands, then lines, one segment per run of consecutive months
    const segments = (rows) => rows.reduce((runs, r) => {
      const run = runs[runs.length - 1];
      if (run && monthIndex(r.month) === monthIndex(run[run.length - 1].month) + 1) run.push(r);
      else runs.push([r]);
      return runs;
    }, []);
    for (const [province, rows] of series) {
      for (const run of segments(rows)) {
        const points = [...run.map((r) => [x(r.month), y(r.q75)]), ...run.reverse().map((r) => [x(r.month), y(r.q25)])];
        plot.append(svg("polygon", {class: "band", fill: COLOURS[province] || "#777",
                                    points: points.map((p) => p.join(",")).join(" ")}));
      }
    }
    for (const [province, rows] of series) {
      for (const run of segments(rows)) {
        const colour = COLOURS[province] || "#777";
        plot.append(run.length === 1
          ? svg("circle", {cx: x(run[0].month), cy: y(run[0].mean), r: 2.5, fill: colour})
          : svg("polyline", {class: "series", stroke: colour,
                             points: run.map((r) => `${x(r.month)},${y(r.mean)}`).join(" ")}));
      }
    }
    // hover: the month under the pointer, every province
    const guide = svg("line", {class: "guide", y1: top, y2: H - B0, visibility: "hidden"});
    const overlay = svg("rect", {class: "overlay", x: L0, y: top, width: W - L0 - R0, height: H - top - B0});
    plot.append(guide, overlay);
    // events, on top so that they can be pointed at; each one with its row in the list below
    const list = el("ol", {class: "events"});
    for (const e of inRange) {
      const box = el("input", {type: "checkbox", checked: !hiddenEvents.has(e.number),
                               "aria-label": `Show ${e.event} on the chart`});
      box.addEventListener("change", () => {
        if (box.checked) hiddenEvents.delete(e.number); else hiddenEvents.add(e.number);
        draw();
      });
      const item = el("li", {}, el("label", {}, box, el("span", {class: "badge-number"}, String(e.number)),
                                   el("span", {class: "muted"}, e.text), ` ${e.event}`));
      list.append(item);
      if (hiddenEvents.has(e.number)) continue;
      const by = T0 + BADGE + e.level * (2 * BADGE + 2);
      const mark = svg("g", {class: "event"},
        svg("title", {}, `${e.text}: ${e.event}`),
        svg("line", {x1: e.ex, x2: e.ex, y1: by + BADGE, y2: H - B0}),
        svg("line", {class: "hit", x1: e.ex, x2: e.ex, y1: by + BADGE, y2: H - B0}),
        svg("circle", {cx: e.ex, cy: by, r: BADGE}),
        svg("text", {x: e.ex, y: by + 4, "text-anchor": "middle"}, String(e.number)));
      for (const node of [mark, item]) {
        node.addEventListener("pointerenter", () => { mark.classList.add("on"); item.classList.add("on"); });
        node.addEventListener("pointerleave", () => { mark.classList.remove("on"); item.classList.remove("on"); });
      }
      plot.append(mark);
    }

    const tip = el("div", {class: "tip", hidden: true});
    const byMonth = new Map(series.map(([province, rows]) => [province, new Map(rows.map((r) => [r.month, r]))]));
    overlay.addEventListener("pointermove", (event) => {
      const box = plot.getBoundingClientRect();
      const sx = (event.clientX - box.left) * W / box.width;
      const index = Math.min(first + span, Math.max(first, Math.round(first + (sx - L0) / (W - L0 - R0) * span)));
      const month = `${Math.floor(index / 12)}-${String(index % 12 + 1).padStart(2, "0")}`;
      const lines = series.map(([province]) => [province, byMonth.get(province).get(month)]).filter(([, r]) => r);
      if (!lines.length) { tip.hidden = true; guide.setAttribute("visibility", "hidden"); return; }
      guide.setAttribute("x1", xAt(index)); guide.setAttribute("x2", xAt(index));
      guide.setAttribute("visibility", "visible");
      tip.replaceChildren(el("strong", {}, monthText(month)), ...lines.map(([province, r]) => {
        const swatch = el("span", {class: "swatch"});
        swatch.style.background = COLOURS[province] || "#777";
        return el("div", {}, swatch, `${NAMES[province] || province}: ${r.mean.toFixed(3)} `,
                  el("span", {class: "muted"}, `(IQR ${r.q25.toFixed(3)}–${r.q75.toFixed(3)}, ${r.stations} stations)`));
      }));
      tip.hidden = false;
      const left = (xAt(index) / W) * box.width;
      tip.style.left = `${left > box.width / 2 ? left - tip.offsetWidth - 12 : left + 12}px`;
      tip.style.top = `${(event.clientY - box.top) - tip.offsetHeight / 2}px`;
    });
    overlay.addEventListener("pointerleave", () => { tip.hidden = true; guide.setAttribute("visibility", "hidden"); });

    const legend = el("ul", {class: "legend-row"}, series.map(([province]) => {
      const swatch = el("span", {class: "swatch"});
      swatch.style.background = COLOURS[province] || "#777";
      return el("li", {}, swatch, `${NAMES[province] || province} (${province})`);
    }));
    $("plot").replaceChildren(plot, tip, legend, inRange.length ? list : "");
  }

  // ------------------------------------------------------------------ start

  function start() {
    fillFuels();
    $("level").addEventListener("change", () => { fillFuels(); load(); });
    for (const id of ["fuel", "service", "station-type"]) $(id).addEventListener("change", load);
    for (const id of ["from", "to"]) {
      $(id).addEventListener("change", () => {
        if ($("from").value > $("to").value) $(id === "from" ? "to" : "from").value = $(id).value;
        const options = [...$(id).options].map((o) => o.value);
        range.from = $("from").value === options[0] ? null : $("from").value;
        range.to = $("to").value === options[options.length - 1] ? null : $("to").value;
        draw();
      });
    }
    load();
  }

  start();
})();
