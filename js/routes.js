// "Ways to get there": different routes side by side, and what a coffee stop costs.
//
// Tapping a way makes it the trip: the countdown, the map and trip mode follow
// it. The recommended bus stays one tap away.

import { api } from "./api.js";
import { el, fmtTime, fmtDuration, minutesUntil } from "./format.js";

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 2 * 60000;

const state = {
  data: null,        // last response
  chosen: null,      // key of the way the student tapped
  coffee: null,      // null | "starbucks" | "tim hortons" | "coffee"
  stay: 10,
  loading: false,
  error: null,
  fetchedAt: 0,
};
let request = null;  // the plan request the ways belong to
let onChange = () => {};
let ticket = 0;

const keyOf = (o, shop) => [o.trip_id, o.via, shop ? `${shop.name}@${shop.lat}` : ""].join("|");
const all = () => [
  ...(state.data?.routes || []).map((o) => ({ option: o, key: keyOf(o) })),
  ...(state.data?.coffee || []).map((c) => ({ option: c.option, shop: c.shop, key: keyOf(c.option, c.shop) })),
];

export const chosenWay = () => all().find((w) => w.key === state.chosen) || null;
export const wayOptions = () => all().map((w) => w.option);

export function clearChoice() {
  state.chosen = null;
}

/** Called with every plan request. A changed trip starts over; a quiet refresh reuses recent answers. */
export async function loadWays(body, { quiet }) {
  request = body;
  if (quiet && Date.now() - state.fetchedAt < REFRESH_MS) return;
  if (!quiet) {
    state.data = null;
    state.chosen = null;
  }
  await fetchWays();
}

export function resetWays() {
  Object.assign(state, { data: null, chosen: null, error: null, loading: false });
  ticket++;
  request = null;
  render();
}

async function fetchWays() {
  if (!request) return;
  const mine = ++ticket;
  state.loading = true;
  render();
  try {
    const { board_stop, alight_stop, ...trip } = request; // compare every stop, not only the pinned ones
    const data = await api.routes({ ...trip, coffee: state.coffee, coffee_min: state.stay });
    if (mine !== ticket) return;
    state.data = data;
    state.error = null;
    state.fetchedAt = Date.now();
    if (state.chosen && !chosenWay()) state.chosen = null;
  } catch (e) {
    if (mine !== ticket) return;
    state.error = e.message;
  } finally {
    if (mine === ticket) {
      state.loading = false;
      render();
      onChange();
    }
  }
}

function lines(option) {
  const names = option.via.split(" → ");
  return el("span", { class: "via" }, ...names.flatMap((n, i) => [
    i ? el("span", { class: "then", "aria-hidden": "true" }, "›") : "",
    i ? el("span", { class: "sr-only" }, "then") : "",
    el("span", { class: "route" }, n)]));
}

function verdict(o) {
  if (o.slack_min == null) return o.realtime ? "Live" : "Scheduled";
  if (o.slack_min < 0) return `${Math.ceil(-o.slack_min)} min late`;
  return o.slack_min < 1 ? "Just on time" : `${Math.floor(o.slack_min)} min early`;
}

function row(way, title, detail, tag) {
  const o = way.option;
  return el("li", {}, el("button", {
    type: "button", class: `option way ${o.status}`, "aria-pressed": way.key === state.chosen ? "true" : "false",
    onclick: () => {
      state.chosen = way.key === state.chosen ? null : way.key;
      render();
      onChange();
      // On a phone the countdown is above the list: show what the tap changed.
      if (state.chosen && innerWidth < 900) $("hero").scrollIntoView({ behavior: "smooth", block: "start" });
    },
  },
  lines(o),
  el("span", { class: "opt-main" },
    el("span", { class: "when" }, title, tag && el("span", { class: "opt-tag" }, tag)),
    el("span", { class: "detail" }, detail)),
  el("span", { class: `pill ${o.status}` }, verdict(o))));
}

const total = (o) => fmtDuration((Date.parse(o.arrive_at) - Date.parse(o.leave_at)) / 60000);
const WHERE = {
  near_destination: () => `Near ${request.destination.label || "your destination"}`,
  on_the_way: () => "On the way",
  near_start: () => `Near ${request.origin.label || "your start"}`,
};

/** One word on what each way is best at, only where it differs from the others. */
function tagsFor(routes) {
  if (routes.length < 2) return new Map();
  const tags = new Map([[routes[0], "Best"]]);
  const best = (score, label) => {
    const sorted = [...routes].sort((a, b) => score(a) - score(b));
    if (score(sorted[0]) < score(sorted[1]) && !tags.has(sorted[0])) tags.set(sorted[0], label);
  };
  best((o) => o.transfers, "No transfer");
  best((o) => Math.round(o.walk_min), "Least walking");
  return tags;
}

function render() {
  const card = $("ways-card");
  const { data } = state;
  card.hidden = !request || (!!data && !data.available);
  if (card.hidden) return;

  const routes = all().filter((w) => !w.shop);
  const tags = tagsFor(routes.map((w) => w.option));
  $("ways-meta").textContent = state.loading ? "Comparing…" : routes.length ? "Tap one to use it" : "";
  $("ways").replaceChildren(...(!data && state.loading
    ? [1, 2].map(() => el("li", { class: "option skeleton", style: "height:56px" }))
    : routes.length ? routes.map((w) => {
      const o = w.option;
      const change = o.transfers ? ` · ${o.transfers} transfer${o.transfers > 1 ? "s" : ""}` : "";
      return row(w, minutesUntil(o.leave_at) < 1 ? "Leave now" : `Leave ${fmtTime(o.leave_at)}`,
        `Arrive ${fmtTime(o.arrive_at)} · ${total(o)}${change} · ${fmtDuration(o.walk_min)} walking`, tags.get(o));
    }) : [el("li", { class: "muted small" }, state.error || "No routes found for this time.")]));

  for (const b of document.querySelectorAll("#coffee-chips button")) {
    b.setAttribute("aria-pressed", String((b.dataset.coffee || null) === state.coffee));
  }
  $("coffee-stay-row").hidden = !state.coffee;
  const stops = all().filter((w) => w.shop);
  const places = data?.coffee || [];
  $("coffee").hidden = !state.coffee;
  $("coffee").replaceChildren(...(state.loading && !stops.length
    ? [el("li", { class: "option skeleton", style: "height:56px" })]
    : stops.length ? stops.map((w, i) => {
      const { extra_min: extra, where } = places[i];
      const cost = !extra ? "no extra time" : request.arrive_by && w.option.status !== "late" ? `leave ${extra} min earlier` : `arrive ${extra} min later`;
      return row(w, `${WHERE[where]()}: ${cost}`,
        `${w.shop.name}${w.shop.street ? `, ${w.shop.street}` : ""} · leave ${fmtTime(w.option.leave_at)}, arrive ${fmtTime(w.option.arrive_at)}`);
    }) : state.loading ? [] : [el("li", { class: "muted small" }, "No shop fits this trip. Try “Any coffee”.")]));
  $("coffee-note").hidden = !stops.length;
}

export function wireWays(changed) {
  onChange = changed;
  $("coffee-chips").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    state.coffee = b.dataset.coffee || null;
    if (state.data) state.data.coffee = null;
    if (state.chosen && !chosenWay()) state.chosen = null;
    if (state.coffee) fetchWays();
    else render();
    onChange();
  });
  $("coffee-stay").addEventListener("change", (e) => {
    state.stay = Number(e.target.value);
    fetchWays();
  });
}
