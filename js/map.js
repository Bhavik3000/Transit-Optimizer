// A minimal map of the trip: you -> boarding stop -> alighting stop -> destination.
// MapLibre GL with OpenFreeMap tiles: open source, no API key, no account.
// If the library or tiles can't load, a schematic SVG takes its place so the
// card is never blank.

import { steps } from "./itinerary.js";
import { isDark } from "./theme.js";

const MAPLIBRE_JS = "https://unpkg.com/maplibre-gl@5.24.2/dist/maplibre-gl.js";
const MAPLIBRE_CSS = "https://unpkg.com/maplibre-gl@5.24.2/dist/maplibre-gl.css";
const styleUrl = () => `https://tiles.openfreemap.org/styles/${isDark() ? "dark" : "positron"}`;

let map = null;
let markers = [];
let loading = null;

// Switching theme swaps the base map; the trip is drawn again on the next refresh.
window.addEventListener("themechange", () => map?.setStyle(styleUrl()));

function loadLibrary() {
  if (window.maplibregl) return Promise.resolve(window.maplibregl);
  if (loading) return loading;
  loading = new Promise((resolve, reject) => {
    const css = document.createElement("link");
    css.rel = "stylesheet";
    css.href = MAPLIBRE_CSS;
    document.head.append(css);
    const s = document.createElement("script");
    s.src = MAPLIBRE_JS;
    s.onload = () => resolve(window.maplibregl);
    s.onerror = reject;
    document.head.append(s);
    setTimeout(() => reject(new Error("map timeout")), 8000);
  });
  return loading;
}

/** Places in order, each with how you travel on from it. */
function points(plan, option) {
  if (option) {
    const s = steps(option, plan).filter((x) => x.kind === "walk" || x.kind === "ride");
    const places = [...s.map((x) => ({ ...x.from, next: x.kind })), { ...s.at(-1).to }];
    const shops = option.legs.filter((l) => l.kind === "errand").map((l) => l.from_place.name);
    return places.map((q, i) => ({
      kind: i === 0 ? "origin" : i === places.length - 1 ? "dest" : shops.includes(q.name) ? "shop" : "stop",
      label: q.name, lat: q.lat, lon: q.lon, next: q.next,
    }));
  }
  return [
    { kind: "origin", label: plan.origin.label || "Start", lat: plan.origin.lat, lon: plan.origin.lon, next: "walk" },
    { kind: "stop", label: plan.board_stop.name, lat: plan.board_stop.lat, lon: plan.board_stop.lon, next: "ride" },
    { kind: "stop", label: plan.alight_stop.name, lat: plan.alight_stop.lat, lon: plan.alight_stop.lon, next: "walk" },
    { kind: "dest", label: plan.destination.label || "Destination", lat: plan.destination.lat, lon: plan.destination.lon },
  ];
}

function lines(p) {
  const ll = (x) => [x.lon, x.lat];
  return {
    type: "FeatureCollection",
    features: p.slice(0, -1).map((q, i) => (
      { type: "Feature", properties: { kind: q.next }, geometry: { type: "LineString", coordinates: [ll(q), ll(p[i + 1])] } })),
  };
}

function schematic(container, p) {
  // Project onto the box, keeping aspect ratio roughly right for the latitude.
  const k = Math.cos((p[0].lat * Math.PI) / 180);
  const xs = p.map((q) => q.lon * k), ys = p.map((q) => q.lat);
  const [minX, maxX, minY, maxY] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const W = 400, H = 300, pad = 40;
  const s = Math.min((W - 2 * pad) / (maxX - minX || 1), (H - 2 * pad) / (maxY - minY || 1));
  const X = (q) => pad + (q.lon * k - minX) * s + ((W - 2 * pad) - (maxX - minX) * s) / 2;
  const Y = (q) => H - pad - (q.lat - minY) * s - ((H - 2 * pad) - (maxY - minY) * s) / 2;
  const seg = (a, b, cls) => `<line x1="${X(a)}" y1="${Y(a)}" x2="${X(b)}" y2="${Y(b)}" class="${cls}"/>`;
  const colors = { origin: "var(--ok)", stop: "var(--ride)", dest: "var(--late)", shop: "var(--tight)" };
  container.innerHTML = `<svg class="schematic" viewBox="0 0 ${W} ${H}" aria-hidden="true">
    <style>.w{stroke:var(--walk);stroke-width:3;stroke-dasharray:2 7;stroke-linecap:round}.r{stroke:var(--ride);stroke-width:6;stroke-linecap:round}</style>
    ${p.slice(0, -1).map((q, i) => seg(q, p[i + 1], q.next === "ride" ? "r" : "w")).join("")}
    ${p.map((q) => `<circle cx="${X(q)}" cy="${Y(q)}" r="7" fill="${colors[q.kind]}" stroke="var(--surface)" stroke-width="3"/>`).join("")}
  </svg>`;
}

export async function renderMap(container, plan, option = null) {
  const p = points(plan, option);
  let lib;
  try {
    lib = await loadLibrary();
  } catch {
    map = null;
    schematic(container, p);
    return "schematic";
  }

  if (!map) {
    container.innerHTML = "";
    map = new lib.Map({
      container,
      style: styleUrl(),
      center: [p[1].lon, p[1].lat],
      zoom: 12,
      attributionControl: { compact: true },
      cooperativeGestures: true,
    });
    map.addControl(new lib.NavigationControl({ showCompass: false }), "top-right");
    const m = map;
    const loaded = await new Promise((resolve) => {
      m.once("load", () => resolve(true));
      m.once("error", () => resolve(false)); // style or tiles unreachable
      setTimeout(() => resolve(false), 8000);
    });
    if (!loaded) {
      map.remove();
      map = null;
      schematic(container, p);
      return "schematic";
    }
    map.addSource("trip", { type: "geojson", data: lines(p) });
    map.addLayer({
      id: "walk", type: "line", source: "trip", filter: ["==", ["get", "kind"], "walk"],
      paint: { "line-color": "#8b97ad", "line-width": 3, "line-dasharray": [0.5, 2] },
      layout: { "line-cap": "round" },
    });
    map.addLayer({
      id: "ride", type: "line", source: "trip", filter: ["==", ["get", "kind"], "ride"],
      paint: { "line-color": isDark() ? "#7aa2ff" : "#2f5bea", "line-width": 5, "line-opacity": 0.85 },
      layout: { "line-cap": "round" },
    });
  } else {
    map.getSource("trip")?.setData(lines(p));
  }

  markers.forEach((m) => m.remove());
  markers = p.map((q) => {
    const node = document.createElement("div");
    node.className = `marker ${q.kind}`;
    node.title = q.label;
    return new lib.Marker({ element: node }).setLngLat([q.lon, q.lat]).addTo(map);
  });
  const b = new lib.LngLatBounds();
  p.forEach((q) => b.extend([q.lon, q.lat]));
  map.fitBounds(b, { padding: 40, duration: 0, maxZoom: 15 });
  return "map";
}
