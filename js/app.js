// Transit Optimizer front end. No build step: plain ES modules.
//
// State flows one way: user action -> state change -> refreshPlan() -> render().
// The backend computes every time; this file only displays and schedules.

import { api, session, GOOGLE_CLIENT_ID, ApiError } from "./api.js";
import { el, fmtTime, fmtDuration, fmtDistance, minutesUntil, toast, STATUS_TEXT } from "./format.js";
import { renderMap } from "./map.js";
import * as notify from "./notify.js";
import { localAnswer } from "./answers.js";

const $ = (id) => document.getElementById(id);

const CAMPUSES = [
  { label: "UBC Bus Loop", address: "UBC Exchange, Vancouver", lat: 49.2676, lon: -123.247 },
  { label: "SFU Burnaby", address: "SFU Transportation Centre, Burnaby", lat: 49.2781, lon: -122.9199 },
  { label: "Langara College", address: "100 W 49th Ave, Vancouver", lat: 49.2244, lon: -123.1084 },
  { label: "BCIT Burnaby", address: "3700 Willingdon Ave, Burnaby", lat: 49.2502, lon: -123.0019 },
];

const state = {
  name: null,
  places: {},            // kind -> place
  prefs: { buffer_min: 5, walk_pace: "normal", remind_before_min: 5 },
  from: null,            // place-like {label, lat, lon, kind?, board_stop?, alight_stop?}
  to: null,
  targetMode: "event",   // event | time | none
  targetTime: null,      // "HH:MM" for mode=time
  events: JSON.parse(sessionStorage.getItem("events") || "[]"),
  plan: null,
  selectedTrip: null,    // trip_id the student tapped, overrides the recommendation
  loading: false,
  error: null,
  fetchedAt: 0,
};

/* ================= Boot ================= */

if ("serviceWorker" in navigator) navigator.serviceWorker.register("./sw.js").catch(() => {});

window.addEventListener("signedout", () => {
  toast("Your session ended. Please sign in again.");
  showLanding();
});

boot();

async function boot() {
  wireStaticUi();
  initGoogle();
  if (new URLSearchParams(location.search).has("demo")) session.startDemo();
  if (session.demo) return startDemo();
  if (session.token) {
    try {
      await loadAccount();
      return showApp();
    } catch {
      session.clear();
    }
  }
  showLanding();
}

function initGoogle() {
  const init = () => {
    google.accounts.id.initialize({ client_id: GOOGLE_CLIENT_ID, callback: onGoogleCredential });
    google.accounts.id.renderButton($("google-btn"), {
      theme: matchMedia("(prefers-color-scheme: dark)").matches ? "filled_black" : "outline",
      size: "large", shape: "pill", text: "continue_with", width: 240,
    });
  };
  if (window.google?.accounts) init();
  else window.onGoogleLibraryLoad = init;
}

async function onGoogleCredential(response) {
  try {
    const data = await api.login(response.credential);
    session.setToken(data.session_token);
    await loadAccount();
    showApp();
  } catch (e) {
    toast(e instanceof ApiError ? e.message : "Sign-in failed. Please try again.");
  }
}

async function loadAccount() {
  const me = await api.me();
  state.name = me.name;
  state.prefs = me.preferences;
  state.places = Object.fromEntries(me.places.map((p) => [p.kind, p]));
  state.from = state.places.home || null;
  state.to = state.places.school || null;
}

async function startDemo() {
  session.startDemo();
  const { places } = await api.demoPlaces().catch(() => ({ places: [] }));
  state.places = Object.fromEntries(places.map((p) => [p.kind, p]));
  state.from = state.places.home;
  state.to = state.places.school;
  state.prefs = JSON.parse(localStorage.getItem("demoPrefs") || "null") || state.prefs;
  state.events = demoEvents();
  showApp();
}

/** A believable day: a lecture a bit over an hour out, then more later. */
function demoEvents() {
  const at = (minutes) => {
    const d = new Date(Date.now() + minutes * 60000);
    d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15, 0, 0);
    return d.toISOString();
  };
  return [
    { title: "CPSC 310 · Lecture", start: at(70), location: "ICICS X150" },
    { title: "Study group", start: at(190), location: "Irving K. Barber Library" },
    { title: "MATH 200 · Tutorial", start: at(290), location: "Mathematics 100" },
  ];
}

function showLanding() {
  $("landing").hidden = false;
  $("app").hidden = true;
  $("demo-banner").hidden = true;
  for (const id of ["calendar-btn", "settings-btn", "signout-btn", "weather-chip"]) $(id).hidden = true;
}

function showApp() {
  $("landing").hidden = true;
  $("app").hidden = false;
  $("demo-banner").hidden = !session.demo;
  $("settings-btn").hidden = false;
  $("signout-btn").hidden = false;
  $("signout-btn").textContent = session.demo ? "Exit demo" : "Sign out";
  $("calendar-btn").hidden = session.demo;
  renderTrip();
  renderDay();
  refreshPlan();
}

/* ================= Plan ================= */

function arriveBy() {
  if (state.targetMode === "event") {
    const ev = nextEvent();
    return ev ? { at: ev.start, label: ev.title } : null;
  }
  if (state.targetMode === "time" && state.targetTime) {
    const [h, m] = state.targetTime.split(":").map(Number);
    const d = new Date();
    d.setHours(h, m, 0, 0);
    if (d < new Date()) d.setDate(d.getDate() + 1); // a time already past means tomorrow
    return { at: d.toISOString(), label: null };
  }
  return null;
}

/** The first event that still starts in the future (with 5 min of grace). */
function nextEvent() {
  const soon = Date.now() + 5 * 60000;
  return state.events
    .filter((e) => new Date(e.start).getTime() > soon)
    .sort((a, b) => new Date(a.start) - new Date(b.start))[0] || null;
}

const point = (p) => ({ label: p.label || "", address: p.address || null, lat: p.lat, lon: p.lon });

let inflight = 0;
async function refreshPlan({ quiet = false } = {}) {
  if (!state.from || !state.to) {
    state.plan = null;
    state.error = null;
    return render();
  }
  const target = arriveBy();
  const body = {
    origin: point(state.from),
    destination: point(state.to),
    arrive_by: target?.at || null,
    target_label: target?.label || null,
    board_stop: state.from.board_stop || null,
    alight_stop: state.to.alight_stop || null,
    buffer_min: state.prefs.buffer_min,
    walk_pace: state.prefs.walk_pace,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
  const ticket = ++inflight;
  if (!quiet) {
    state.loading = true;
    render();
  }
  try {
    const plan = await api.plan(body);
    if (ticket !== inflight) return; // a newer request won
    state.plan = plan;
    state.error = null;
    state.fetchedAt = Date.now();
    if (state.selectedTrip && !plan.options.some((o) => o.trip_id === state.selectedTrip && o.status !== "missed")) {
      state.selectedTrip = null;
    }
    notify.track(plan);
  } catch (e) {
    if (ticket !== inflight) return;
    state.error = e.message;
    if (!quiet) state.plan = null;
  } finally {
    if (ticket === inflight) {
      state.loading = false;
      render();
    }
  }
}

function currentOption() {
  const p = state.plan;
  if (!p) return null;
  return (state.selectedTrip && p.options.find((o) => o.trip_id === state.selectedTrip)) || p.recommended;
}

/* ================= Render ================= */

function render() {
  renderTrip();
  renderHero();
  renderOptions();
  renderTips();
  renderWeather();
  renderMapCard();
  renderDay();
}

function renderTrip() {
  const set = (btn, nameEl, place, fallback) => {
    $(nameEl).textContent = place ? place.label || "Selected place" : fallback;
    $(btn).classList.toggle("empty", !place);
  };
  set("from-btn", "from-name", state.from, "Where from?");
  set("to-btn", "to-name", state.to, "Where to?");
  const ev = nextEvent();
  $("target-event-label").textContent = ev ? `${ev.title.split("·")[0].trim()} · ${fmtTime(ev.start)}` : "Next class";
  $("target-time").hidden = state.targetMode !== "time";
}

function renderHero() {
  const hero = $("hero");
  const opt = currentOption();
  const p = state.plan;
  const kicker = $("hero-kicker"), count = $("countdown"), sub = $("hero-sub"), pill = $("hero-pill");
  const actions = [$("remind-btn"), $("share-btn")];
  hero.dataset.status = opt?.status || "";
  count.classList.toggle("skeleton", state.loading && !p);
  $("summary").textContent = "";

  if (!state.from || !state.to) {
    kicker.textContent = "Let's set up your commute";
    count.textContent = !state.from ? "Where from?" : "Where to?";
    count.style.fontSize = "clamp(2rem, 6vw, 3rem)";
    sub.replaceChildren("Pick a place, a campus, or use your current location. You can save Home and School for one-tap trips.");
    pill.textContent = "";
    pill.className = "pill";
    $("runway").replaceChildren();
    $("runway-legend").replaceChildren(
      el("li", {}, el("button", { class: "btn btn-primary", onclick: () => openPlace(!state.from ? "from" : "to") },
        !state.from ? "Choose a starting point" : "Choose a destination")),
    );
    actions.forEach((b) => (b.disabled = true));
    return;
  }
  count.style.fontSize = "";

  if (!p) {
    kicker.textContent = state.loading ? "Checking live buses" : "Couldn't plan this trip";
    count.textContent = state.loading ? "--" : "–";
    sub.textContent = state.loading ? "Reading departures, your calendar and the weather." : state.error || "";
    pill.textContent = "";
    pill.className = "pill";
    $("runway").replaceChildren();
    $("runway-legend").replaceChildren(
      state.loading ? "" : el("li", {}, el("button", { class: "btn btn-ghost", onclick: () => refreshPlan() }, "Try again")),
    );
    actions.forEach((b) => (b.disabled = true));
    return;
  }

  if (!opt) {
    kicker.textContent = "No buses right now";
    count.textContent = "–";
    sub.textContent = "Nothing leaves this stop in the next two hours. Try another stop, or check again later.";
    pill.className = "pill missed";
    pill.textContent = "No service";
    $("runway").replaceChildren();
    $("runway-legend").replaceChildren();
    actions.forEach((b) => (b.disabled = true));
    return;
  }
  actions.forEach((b) => (b.disabled = false));

  const left = minutesUntil(opt.leave_at);
  const picked = state.selectedTrip && state.selectedTrip !== p.recommended?.trip_id;
  kicker.textContent = picked ? "Your pick · leave in" : "Leave in";
  if (left <= 0.5) {
    count.replaceChildren("Now");
    kicker.textContent = picked ? "Your pick" : "Time to go";
  } else if (left < 60) {
    count.replaceChildren(String(Math.floor(left)), el("span", { class: "unit" }, "min"));
  } else {
    count.replaceChildren(fmtDuration(Math.floor(left)).replace(" min", ""), el("span", { class: "unit" }, "min"));
  }
  const srText = left <= 0.5 ? "Leave now" : `Leave in ${fmtDuration(Math.floor(left))}, at ${fmtTime(opt.leave_at)}`;
  if ($("countdown-sr").textContent !== srText) $("countdown-sr").textContent = srText;

  sub.replaceChildren(
    "Leave at ", el("strong", {}, fmtTime(opt.leave_at)),
    ` for the ${opt.route} at ${fmtTime(opt.depart_at)} from ${p.board_stop.name}.`,
  );

  pill.className = `pill ${opt.status}${opt.realtime ? " live" : ""}`;
  pill.textContent = opt.status === "free"
    ? (opt.realtime ? "Live" : "Scheduled")
    : `${STATUS_TEXT[opt.status]}${opt.realtime ? " · live" : ""}`;

  renderRunway(opt, p);
  $("summary").textContent = picked
    ? `You picked the ${opt.route} at ${fmtTime(opt.depart_at)}. Recommended: the ${p.recommended.route} at ${fmtTime(p.recommended.depart_at)}.`
    : p.summary;

  const r = notify.load();
  const armed = r && r.trip_id === opt.trip_id;
  const rb = $("remind-btn");
  rb.classList.toggle("on", !!armed);
  rb.querySelector("span").textContent = armed
    ? `Reminder on · ${fmtTime(new Date(new Date(r.leave_at) - r.remind_before * 60000))}`
    : "Remind me";
  rb.setAttribute("aria-pressed", armed ? "true" : "false");

  const age = Math.round((Date.now() - state.fetchedAt) / 1000);
  $("updated").textContent = state.error ? "Offline · retry" : age < 45 ? "Live" : `Updated ${Math.round(age / 60)} min ago`;
}

function renderRunway(opt, p) {
  const legs = opt.legs;
  const free = Math.max(0, Math.floor(minutesUntil(opt.leave_at)));
  const parts = [{ cls: "seg-free", min: free, label: "yours", strong: fmtDuration(free) }];
  parts.push({ cls: "seg-walk", min: legs[0].minutes + legs[1].minutes, label: "walk", strong: fmtDuration(legs[0].minutes + legs[1].minutes) });
  parts.push({ cls: "seg-ride", min: legs[2].minutes, label: `on the ${opt.route}${opt.ride_estimated ? " (est.)" : ""}`, strong: fmtDuration(legs[2].minutes) });
  parts.push({ cls: "seg-walk", min: legs[3].minutes, label: "walk", strong: fmtDuration(legs[3].minutes) });
  if (opt.slack_min != null) {
    if (opt.slack_min >= 0) parts.push({ cls: "seg-buffer", min: opt.slack_min, label: "spare", strong: fmtDuration(opt.slack_min) });
    else parts.push({ cls: "seg-late", min: -opt.slack_min, label: "late", strong: fmtDuration(-opt.slack_min) });
  }
  $("runway").replaceChildren(...parts.map((x) => el("span", { class: x.cls, style: `flex-grow:${Math.max(x.min, 0.8)}` })));

  const swatch = (cls) => el("i", { class: cls, style: `background:var(--${{ "seg-free": "free", "seg-walk": "walk", "seg-ride": "ride", "seg-buffer": "free", "seg-late": "late" }[cls]})` });
  const items = parts.map((x) => el("li", {}, swatch(x.cls), el("b", {}, x.strong), ` ${x.label}`));
  items.push(el("li", {}, "Arrive ", el("b", {}, fmtTime(opt.arrive_at)),
    p.arrive_by ? ` · ${p.target_label ? p.target_label.split("·")[0].trim() : "target"} ${fmtTime(p.arrive_by)}` : ""));
  $("runway-legend").replaceChildren(...items);
}

function renderOptions() {
  const list = $("options");
  const p = state.plan;
  if (!p) {
    list.replaceChildren(...(state.loading ? [1, 2, 3].map(() => el("li", { class: "option skeleton", style: "height:56px" })) : []));
    $("options-meta").textContent = "";
    return;
  }
  $("options-meta").textContent = `${p.board_stop.name}${p.realtime ? "" : " · schedule only"}`;
  if (!p.options.length) {
    list.replaceChildren(el("li", { class: "empty" }, el("strong", {}, "No departures found."),
      "This stop may not have service right now. Try picking another stop on the map card."));
    return;
  }
  const current = currentOption();
  const tag = (o) => (o.trip_id === p.recommended?.trip_id ? "Best" : o.trip_id === p.safer?.trip_id ? "Safer" : o.trip_id === p.if_missed?.trip_id ? "Next" : null);
  list.replaceChildren(...p.options.map((o) => {
    const detail = o.status === "missed"
      ? `Left ${fmtTime(o.depart_at)}`
      : `Leave ${fmtTime(o.leave_at)} · bus ${fmtTime(o.depart_at)}${o.delay_min > 0 ? ` (+${o.delay_min} late)` : ""} · arrive ${fmtTime(o.arrive_at)}`;
    const t = tag(o);
    return el("li", {},
      el("button", {
        class: `option ${o.status}`,
        "aria-pressed": current && o.trip_id === current.trip_id ? "true" : "false",
        disabled: o.status === "missed",
        onclick: () => {
          state.selectedTrip = o.trip_id === p.recommended?.trip_id ? null : o.trip_id;
          render();
        },
      },
      el("span", { class: "route" }, o.route),
      el("span", { class: "opt-main" },
        el("span", { class: "when" }, o.status === "missed" ? "Just missed" : minutesUntil(o.leave_at) < 1 ? "Leave now" : `Leave in ${fmtDuration(Math.floor(minutesUntil(o.leave_at)))}`, t && el("span", { class: "opt-tag" }, t)),
        el("span", { class: "detail" }, detail)),
      el("span", { class: `pill ${o.status}` }, slackText(o))));
  }));
}

function slackText(o) {
  if (o.status === "missed") return "Gone";
  if (o.slack_min == null) return o.realtime ? "Live" : "Scheduled";
  if (o.slack_min < 0) return `${Math.ceil(-o.slack_min)} min late`;
  if (o.slack_min < 1) return "Just on time";
  return `${Math.floor(o.slack_min)} min early`;
}

function renderTips() {
  const tips = state.plan?.tips || [];
  const extra = [];
  if (state.plan && !state.plan.stops_verified) {
    extra.push("We couldn't confirm that a bus from this stop reaches your destination. It may be the stop for the other direction: check “Change stop”.");
  }
  if (state.error && state.plan) extra.push(`Couldn't refresh: ${state.error} Showing the last plan.`);
  $("tips").replaceChildren(...[...extra, ...tips].map((t) => el("li", {}, t)));
}

function renderWeather() {
  const w = state.plan?.weather;
  const chip = $("weather-chip");
  if (!w || w.temp_c == null) return (chip.hidden = true);
  chip.hidden = false;
  chip.replaceChildren(el("strong", {}, `${Math.round(w.temp_c)}°`), w.summary || "");
  chip.title = w.rain_chance != null ? `${Math.round(w.rain_chance)}% chance of rain, next 3 hours` : "";
}

let lastMapKey = "";
function renderMapCard() {
  const p = state.plan;
  if (!p) return;
  const key = [p.origin.lat, p.origin.lon, p.board_stop.id, p.alight_stop.id, p.destination.lat].join();
  const walkTo = p.walk_to_stop_min, walkFrom = p.walk_from_stop_min;
  $("map-foot").textContent =
    `${fmtDuration(walkTo)} walk to ${p.board_stop.name}, then ${fmtDuration(walkFrom)} from ${p.alight_stop.name}.` +
    (state.from.board_stop ? " You pinned this stop." : " Picked automatically.");
  if (key === lastMapKey) return;
  lastMapKey = key;
  renderMap($("map"), p).then((mode) => {
    if (mode === "schematic") $("map-foot").textContent += " (Map tiles unavailable; showing a schematic.)";
  });
}

function renderDay() {
  const list = $("day");
  const target = state.targetMode === "event" ? nextEvent() : null;
  if (!state.events.length) {
    $("day-meta").textContent = "";
    list.replaceChildren(el("li", { class: "empty", style: "display:grid" },
      el("strong", {}, "No calendar connected."),
      "Connect Google Calendar and the plan will aim for your next class automatically. Or set an arrive-by time above.",
      !session.demo && el("button", { class: "btn btn-ghost", onclick: connectCalendar }, "Connect calendar (read-only)")));
    return;
  }
  $("day-meta").textContent = session.demo ? "Sample day" : "From Google Calendar";
  list.replaceChildren(...state.events.slice(0, 6).map((e) => el("li", { class: e === target ? "target" : "" },
    el("time", { datetime: e.start }, fmtTime(e.start)),
    el("span", {}, el("span", { class: "ev-title" }, e.title), e.location && el("span", { class: "ev-where" }, e.location),
      e === target && el("span", { class: "ev-where" }, "Planning for this one")))));
}

/* ================= Countdown + polling ================= */

setInterval(() => {
  if ($("app").hidden || !state.plan) return;
  notify.tick();
  renderHero();
}, 5000);

setInterval(() => {
  if ($("app").hidden || document.visibilityState !== "visible") return;
  refreshPlan({ quiet: true });
}, 30000);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !$("app").hidden && Date.now() - state.fetchedAt > 20000) {
    refreshPlan({ quiet: true });
  }
});

/* ================= Interactions ================= */

function wireStaticUi() {
  $("demo-btn").addEventListener("click", startDemo);
  $("demo-exit").addEventListener("click", () => { session.clear(); notify.disarm(); showLanding(); });
  $("signout-btn").addEventListener("click", () => {
    session.clear();
    sessionStorage.removeItem("events");
    state.events = [];
    notify.disarm();
    google.accounts?.id?.disableAutoSelect?.();
    showLanding();
  });

  $("from-btn").addEventListener("click", () => openPlace("from"));
  $("to-btn").addEventListener("click", () => openPlace("to"));
  $("swap-btn").addEventListener("click", () => {
    [state.from, state.to] = [state.to, state.from];
    state.selectedTrip = null;
    refreshPlan();
  });

  $("target").addEventListener("change", (e) => {
    if (e.target.name === "target") {
      state.targetMode = e.target.value;
      if (state.targetMode === "time" && !$("target-time").value) {
        const d = new Date(Date.now() + 60 * 60000);
        d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15);
        $("target-time").value = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes() % 60).padStart(2, "0")}`;
        state.targetTime = $("target-time").value;
      }
      if (state.targetMode === "event" && !nextEvent()) toast("No upcoming events. Connect your calendar or pick a time.");
      refreshPlan();
    }
  });
  $("target-time").addEventListener("change", (e) => { state.targetTime = e.target.value; refreshPlan(); });

  $("refresh-btn").addEventListener("click", () => refreshPlan());
  $("remind-btn").addEventListener("click", toggleReminder);
  $("share-btn").addEventListener("click", shareEta);
  $("change-stop-btn").addEventListener("click", openStops);
  $("calendar-btn").addEventListener("click", connectCalendar);
  $("settings-btn").addEventListener("click", openSettings);

  $("suggestions").addEventListener("click", (e) => {
    if (e.target.matches(".chip-btn")) ask(e.target.textContent);
  });
  $("ask-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("ask-input").value.trim();
    if (q) ask(q);
  });

  wirePlaceDialog();
  wireSettings();
}

async function toggleReminder() {
  const opt = currentOption();
  if (!opt) return;
  const r = notify.load();
  if (r && r.trip_id === opt.trip_id) {
    notify.disarm();
    toast("Reminder cancelled.");
    return renderHero();
  }
  const { permission } = await notify.arm(opt, state.prefs.remind_before_min);
  const when = fmtTime(new Date(new Date(opt.leave_at) - state.prefs.remind_before_min * 60000));
  toast(permission === "granted"
    ? `I'll nudge you at ${when}, and again at ${fmtTime(opt.leave_at)}. If the bus runs late, the reminder moves with it. Keep this app open.`
    : "Notifications are blocked, so the reminder will show here in the app. You can allow them in your browser settings.", 7000);
  renderHero();
}

async function shareEta() {
  const p = state.plan, opt = currentOption();
  if (!opt) return;
  const dest = p.destination.label || "there";
  const late = opt.slack_min != null && opt.slack_min < 0;
  const text = late
    ? `Running about ${Math.ceil(-opt.slack_min)} min late: taking the ${opt.route} at ${fmtTime(opt.depart_at)}, at ${dest} around ${fmtTime(opt.arrive_at)}.`
    : `On my way: the ${opt.route} at ${fmtTime(opt.depart_at)}, at ${dest} around ${fmtTime(opt.arrive_at)}.`;
  try {
    if (navigator.share) await navigator.share({ text });
    else {
      await navigator.clipboard.writeText(text);
      toast("Copied: " + text);
    }
  } catch { /* user cancelled */ }
}

async function ask(question) {
  const box = $("answer");
  box.hidden = false;
  box.className = "answer loading";
  box.textContent = "Thinking…";
  $("ask-input").value = "";
  const opt = currentOption();
  if (session.demo) {
    box.className = "answer";
    box.textContent = localAnswer(question, state.plan, opt);
    return;
  }
  try {
    const plan = state.plan && { ...state.plan, recommended: opt };
    const { reply } = await api.chat({ question, plan, events: state.events.slice(0, 5) });
    box.className = "answer";
    box.textContent = reply;
  } catch (e) {
    box.className = "answer";
    box.textContent = localAnswer(question, state.plan, opt) + (e.status === 429 ? "\n\n(You've hit the hourly question limit; this answer came from the plan.)" : "");
  }
}

/* ---------- Calendar ---------- */

let tokenClient = null;
function connectCalendar() {
  if (!window.google?.accounts?.oauth2) return toast("Google is still loading, try again in a second.");
  tokenClient ||= google.accounts.oauth2.initTokenClient({
    client_id: GOOGLE_CLIENT_ID,
    scope: "https://www.googleapis.com/auth/calendar.readonly",
    callback: async (resp) => {
      if (!resp?.access_token) return;
      try {
        const data = await api.syncCalendar(resp.access_token);
        state.events = data.events || [];
        sessionStorage.setItem("events", JSON.stringify(state.events));
        $("calendar-btn").classList.add("connected");
        toast(state.events.length ? `Found ${state.events.length} upcoming events.` : "No timed events in the next 24 hours.");
        state.targetMode = "event";
        document.querySelector('input[name="target"][value="event"]').checked = true;
        refreshPlan();
      } catch (e) {
        toast(e.message);
      }
    },
  });
  tokenClient.requestAccessToken();
}

/* ---------- Place dialog ---------- */

let placeSide = "from";
let pendingPlace = null;

function openPlace(side) {
  placeSide = side;
  pendingPlace = null;
  $("place-title").textContent = side === "from" ? "Where are you starting?" : "Where are you going?";
  $("place-search").value = "";
  $("place-results").replaceChildren();
  $("save-as").hidden = true;
  $("locate-btn").hidden = side !== "from";

  const saved = Object.values(state.places);
  $("saved-places").replaceChildren(...saved.map((p) =>
    el("button", { type: "button", onclick: () => choosePlace({ ...p }, false) }, p.kind === "home" ? "⌂" : p.kind === "school" ? "✎" : "•", p.label)));
  $("presets").replaceChildren(...(side === "to" || !saved.length ? CAMPUSES : []).map((c) =>
    el("button", { type: "button", class: "chip-btn", onclick: () => offerSave({ ...c }) }, c.label)));
  $("place-dialog").showModal();
  $("place-search").focus();
}

function wirePlaceDialog() {
  let timer;
  $("place-search").addEventListener("input", (e) => {
    clearTimeout(timer);
    const q = e.target.value.trim();
    if (q.length < 3) return $("place-results").replaceChildren();
    timer = setTimeout(() => searchPlaces(q), 450); // Nominatim asks for ≤1 req/s
  });
  $("locate-btn").addEventListener("click", () => {
    if (!navigator.geolocation) return toast("Location isn't available in this browser.");
    $("locate-btn").textContent = "Locating…";
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        $("locate-btn").textContent = "Use my location";
        choosePlace({ label: "Current location", lat: pos.coords.latitude, lon: pos.coords.longitude }, false);
      },
      () => {
        $("locate-btn").textContent = "Use my location";
        toast("Couldn't get your location. Search for it instead.");
      },
      { enableHighAccuracy: true, timeout: 8000 },
    );
  });
  $("save-as").addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-kind]");
    if (!b || !pendingPlace) return;
    const kind = b.dataset.kind;
    if (kind && !session.demo) {
      try {
        const saved = await api.savePlace(kind, { ...point(pendingPlace), label: kind === "home" ? "Home" : pendingPlace.label });
        state.places[kind] = saved;
        pendingPlace = saved;
      } catch (err) {
        toast(err.message);
      }
    }
    choosePlace(pendingPlace, false);
  });
}

async function searchPlaces(q) {
  const list = $("place-results");
  let results = [];
  if (session.demo) {
    results = [...Object.values(state.places), ...CAMPUSES].filter((p) => (p.label + (p.address || "")).toLowerCase().includes(q.toLowerCase()));
  } else {
    list.replaceChildren(el("li", { class: "muted small" }, "Searching…"));
    try {
      ({ results } = await api.geocode(q));
    } catch (e) {
      return list.replaceChildren(el("li", { class: "muted small" }, e.message));
    }
  }
  if (!results.length) return list.replaceChildren(el("li", { class: "muted small" }, session.demo ? "In the demo, try “UBC” or “Home”." : "No matches. Try adding the city."));
  list.replaceChildren(...results.map((r) => el("li", { role: "option" },
    el("button", { type: "button", onclick: () => offerSave(r) }, el("span", {}, r.label), el("span", { class: "sub" }, r.address || "")))));
}

function offerSave(place) {
  if (session.demo) return choosePlace(place, false);
  pendingPlace = place;
  $("save-as").hidden = false;
  $("save-as").querySelector("button").focus();
}

function choosePlace(place, keepOpen) {
  state[placeSide] = place;
  state.selectedTrip = null;
  if (!keepOpen) $("place-dialog").close();
  refreshPlan();
}

/* ---------- Stop picker ---------- */

async function openStops() {
  if (!state.from) return;
  const list = $("stop-list");
  list.replaceChildren(el("li", { class: "muted small" }, "Finding stops near you…"));
  $("stop-dialog").showModal();
  let stops = [];
  try {
    ({ stops } = await api.nearbyStops(state.from.lat, state.from.lon));
  } catch (e) {
    return list.replaceChildren(el("li", { class: "muted small" }, e.message));
  }
  const current = state.plan?.board_stop?.id;
  const pace = { relaxed: 70, normal: 80, brisk: 95 }[state.prefs.walk_pace] || 80;
  if (!stops.length) return list.replaceChildren(el("li", { class: "muted small" }, "No stops within 800 m."));
  list.replaceChildren(...stops.slice(0, 10).map((s) => el("li", {},
    el("button", {
      type: "button", role: "option", "aria-selected": s.id === current ? "true" : "false",
      onclick: () => pinStop(s),
    },
    el("span", {}, s.name),
    el("span", { class: "sub" }, `${fmtDistance(s.distance_m)} · about ${Math.max(1, Math.round((s.distance_m * 1.3) / pace))} min walk${s.id === current ? " · in use" : ""}`),
    el("span", { class: "routes" }, ...s.routes.slice(0, 6).map((r) => el("span", {}, r)))))));
}

async function pinStop(stop) {
  const { distance_m, ...clean } = stop;
  state.from = { ...state.from, board_stop: clean };
  await persistFrom();
  $("stop-dialog").close();
  refreshPlan();
}

$("stop-auto")?.addEventListener("click", async () => {
  state.from = { ...state.from, board_stop: null };
  await persistFrom();
  refreshPlan();
});

async function persistFrom() {
  const kind = state.from.kind;
  if (!kind || session.demo) return;
  try {
    const saved = await api.savePlace(kind, { ...point(state.from), board_stop: state.from.board_stop, alight_stop: state.from.alight_stop || null });
    state.places[kind] = saved;
  } catch (e) {
    toast(e.message);
  }
}

/* ---------- Settings ---------- */

function openSettings() {
  $("buffer").value = $("buffer-out").value = state.prefs.buffer_min;
  $("remind").value = $("remind-out").value = state.prefs.remind_before_min;
  document.querySelector(`input[name="pace"][value="${state.prefs.walk_pace}"]`).checked = true;
  const perm = notify.permission();
  $("notif-state").textContent = {
    granted: "Notifications are on. Reminders fire while the app is open in a tab or installed.",
    denied: "Notifications are blocked in your browser, so reminders show inside the app only.",
    default: "You'll be asked to allow notifications the first time you set a reminder.",
    unsupported: "This browser doesn't support notifications.",
  }[perm];
  $("settings-dialog").showModal();
}

function wireSettings() {
  $("buffer").addEventListener("input", (e) => ($("buffer-out").value = e.target.value));
  $("remind").addEventListener("input", (e) => ($("remind-out").value = e.target.value));
  $("settings-dialog").addEventListener("close", async () => {
    if ($("settings-dialog").returnValue !== "save") return;
    state.prefs = {
      buffer_min: Number($("buffer").value),
      walk_pace: document.querySelector('input[name="pace"]:checked').value,
      remind_before_min: Number($("remind").value),
    };
    if (session.demo) localStorage.setItem("demoPrefs", JSON.stringify(state.prefs));
    else {
      try {
        state.prefs = await api.savePrefs(state.prefs);
      } catch (e) {
        toast(e.message);
      }
    }
    refreshPlan();
  });
}
