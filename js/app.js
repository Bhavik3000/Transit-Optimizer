// Transit Optimizer front end. No build step: plain ES modules.
//
// State flows one way: user action -> state change -> refreshPlan() -> render().
// The backend computes every time; this file only displays and schedules.

import { api, session, GOOGLE_CLIENT_ID, ApiError, warmUp } from "./api.js";
import { el, fmtTime, fmtWhen, dayWord, fmtDuration, fmtDistance, minutesUntil, toast, STATUS_TEXT } from "./format.js";
import { renderMap } from "./map.js";
import * as notify from "./notify.js";
import { initAlerts, refreshAlerts, forgetDevice, pushTarget, cancelServerReminder } from "./alerts.js";
import { localAnswer } from "./answers.js";
import { roll, buzz } from "./fx.js";
import { boardName, segments } from "./itinerary.js";
import { chosenWay, clearChoice, loadWays, resetWays, wayOptions, wireWays } from "./routes.js";
import { startTrip, resumeTrip, wireTrip, streak, minutesWonThisWeek } from "./trip.js";

const $ = (id) => document.getElementById(id);

const CAMPUSES = [
  { label: "UBC Bus Loop", address: "UBC Exchange, Vancouver", lat: 49.2676, lon: -123.247 },
  { label: "SFU Burnaby", address: "SFU Transportation Centre, Burnaby", lat: 49.2781, lon: -122.9199 },
  { label: "Langara College", address: "100 W 49th Ave, Vancouver", lat: 49.2244, lon: -123.1084 },
  { label: "BCIT Burnaby", address: "3700 Willingdon Ave, Burnaby", lat: 49.2502, lon: -123.0019 },
];

// Places students go between classes. Shown when adding a stop to the day.
const DAY_STOPS = [
  { label: "IKB Library", address: "Irving K. Barber Learning Centre, UBC", lat: 49.2676, lon: -123.2526 },
  { label: "Koerner Library", address: "1958 Main Mall, UBC", lat: 49.2665, lon: -123.255 },
  { label: "Woodward Library", address: "2198 Health Sciences Mall, UBC", lat: 49.2645, lon: -123.2478 },
  { label: "AMS Nest", address: "6133 University Blvd, UBC", lat: 49.2666, lon: -123.2497 },
  { label: "UBC Rec Centre", address: "6000 Student Union Blvd, UBC", lat: 49.2683, lon: -123.2475 },
];

const state = {
  name: null,
  places: {},            // kind -> place
  prefs: { buffer_min: 5, walk_pace: "normal", remind_before_min: 5 },
  from: null,            // place-like {label, lat, lon, kind?, board_stop?, alight_stop?}
  to: null,
  targetMode: "event",   // event | time | none
  targetTime: null,      // "HH:MM" for mode=time
  events: [],             // merged from every source below
  sources: {
    google: JSON.parse(sessionStorage.getItem("events") || "[]"),
    feeds: [],
    file: JSON.parse(localStorage.getItem("fileEvents") || "[]"),
  },
  feeds: [],             // subscribed calendar links (server side, URL never returned)
  exam: sessionStorage.getItem("exam") === "1",
  chain: loadChain(),    // stops after class: [{label, lat, lon, until: "HH:MM"}]
  dayLegs: null,
  dayLoading: false,
  plan: null,
  selectedTrip: null,    // trip_id the student tapped, overrides the recommendation
  loading: false,
  error: null,
  fetchedAt: 0,
};

/* ================= Day chain + calendars ================= */

function loadChain() {
  try {
    const c = JSON.parse(localStorage.getItem("chain"));
    return c && c.date === new Date().toLocaleDateString("en-CA") ? c.stops : [];
  } catch {
    return [];
  }
}

function saveChain() {
  localStorage.setItem("chain", JSON.stringify({ date: new Date().toLocaleDateString("en-CA"), stops: state.chain }));
}

/** Merge every calendar source, newest wins on duplicates (same title and start). */
function mergeEvents() {
  const seen = new Map();
  for (const e of [...state.sources.file, ...state.sources.feeds, ...state.sources.google]) {
    seen.set(`${e.title}|${new Date(e.start).getTime()}`, e);
  }
  state.events = [...seen.values()]
    .filter((e) => new Date(e.end || e.start).getTime() > Date.now() - 3600e3)
    .sort((a, b) => new Date(a.start) - new Date(b.start));
}
mergeEvents();

/* ================= Boot ================= */

if ("serviceWorker" in navigator) navigator.serviceWorker.register("./sw.js").catch(() => {});

window.addEventListener("signedout", () => {
  toast("Your session ended. Please sign in again.");
  showLanding();
});

warmUp();
boot();

/* ---------- Connection status: sleeping server, offline ---------- */

let slowCount = 0;
function setStatus() {
  const box = $("status-banner");
  if (!navigator.onLine) {
    box.textContent = "You're offline. Showing your last plan; times won't update until you reconnect.";
    box.dataset.kind = "offline";
    box.hidden = false;
  } else if (slowCount > 0) {
    box.textContent = "Waking the server up… Free hosting naps when nobody's used it for a while. This takes up to a minute, once.";
    box.dataset.kind = "waking";
    box.hidden = false;
  } else {
    box.hidden = true;
  }
}
window.addEventListener("api-slow", (e) => {
  slowCount = Math.max(0, slowCount + (e.detail ? 1 : -1));
  setStatus();
});
window.addEventListener("offline", setStatus);
window.addEventListener("online", () => {
  setStatus();
  if (!$("app").hidden) refreshPlan({ quiet: true });
});
setStatus();

/* ---------- Install as an app (Android/desktop Chrome, Edge) ---------- */

let installPrompt = null;
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  installPrompt = e;
  $("install-btn").hidden = false;
});
$("install-btn").addEventListener("click", async () => {
  if (!installPrompt) return;
  installPrompt.prompt();
  await installPrompt.userChoice.catch(() => null);
  installPrompt = null;
  $("install-btn").hidden = true;
});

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
      theme: document.documentElement.dataset.theme === "light" ? "outline" : "filled_black",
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
  loadFeeds();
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
  state.sources.google = demoEvents();
  mergeEvents();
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
    { title: "CPSC 310 · Lecture", start: at(70), end: at(150), location: "ICICS X150", source: "sample" },
    { title: "MATH 200 · Tutorial", start: at(290), end: at(340), location: "Mathematics 100", source: "sample" },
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
  $("calendar-btn").hidden = false;
  $("exam-btn").setAttribute("aria-pressed", String(state.exam));
  renderTrip();
  renderDay();
  refreshPlan();
  refreshAlerts();
  resumeTrip(tripHandlers());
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

const effectiveBuffer = () => (state.exam ? Math.max(15, state.prefs.buffer_min) : state.prefs.buffer_min);

const point = (p) => ({ label: p.label || "", address: p.address || null, lat: p.lat, lon: p.lon });

let inflight = 0;
async function refreshPlan({ quiet = false } = {}) {
  if (!state.from || !state.to) {
    state.plan = null;
    state.error = null;
    resetWays();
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
    buffer_min: effectiveBuffer(),
    walk_pace: state.prefs.walk_pace,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    exam_mode: state.exam,
  };
  loadWays(body, { quiet });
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
    notify.track({ ...plan, options: [...plan.options, ...wayOptions()] });
    refreshDay();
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
  const way = chosenWay();
  if (way) return way.option;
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
  $("target-event-label").textContent = ev ? `${ev.title.split("·")[0].trim()} · ${fmtWhen(ev.start)}` : "Next class";
  $("target-time").hidden = state.targetMode !== "time";
}

function renderHero() {
  const hero = $("hero");
  const opt = currentOption();
  const p = state.plan;
  const kicker = $("hero-kicker"), count = $("countdown"), sub = $("hero-sub"), pill = $("hero-pill");
  const actions = [$("remind-btn"), $("share-btn"), $("go-btn")];
  hero.dataset.status = opt?.status || "";
  count.classList.toggle("skeleton", state.loading && !p);
  $("summary").textContent = "";

  if (!state.from || !state.to) {
    kicker.textContent = "Let's set up your commute";
    delete count.dataset.value;
    count.textContent = !state.from ? "Where from?" : "Where to?";
    $("countdown-sr").textContent = kicker.textContent + (count.textContent.length > 2 ? `: ${count.textContent}` : "");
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
    delete count.dataset.value;
    count.textContent = state.loading ? "--" : "–";
    $("countdown-sr").textContent = kicker.textContent + (count.textContent.length > 2 ? `: ${count.textContent}` : "");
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
    delete count.dataset.value;
    count.textContent = "–";
    $("countdown-sr").textContent = kicker.textContent + (count.textContent.length > 2 ? `: ${count.textContent}` : "");
    sub.textContent = "Nothing leaves this stop in the next two hours. Try another stop, or check again later.";
    pill.className = "pill missed";
    pill.textContent = "No service";
    $("runway").replaceChildren();
    $("runway-legend").replaceChildren();
    actions.forEach((b) => (b.disabled = true));
    return;
  }
  if (p.stop_choices?.length && !state.from.board_stop) {
    // We couldn't confirm which side of the street goes the right way. Ask
    // instead of counting down to a bus that might be heading the other way.
    kicker.textContent = "Which way is your bus?";
    delete count.dataset.value;
    count.textContent = "Pick your stop";
    count.style.fontSize = "clamp(2rem, 6vw, 3rem)";
    $("countdown-sr").textContent = "Pick your stop: we couldn't confirm which direction goes to your destination";
    sub.textContent = "Live data couldn't confirm which stop's buses reach your destination. Tap the one heading your way; we'll remember it.";
    pill.className = "pill check";
    pill.textContent = "Check direction";
    hero.classList.remove("urgent");
    $("runway").replaceChildren();
    $("runway-legend").replaceChildren(el("li", { style: "width:100%" }, el("ul", { class: "stop-choices" },
      ...p.stop_choices.map((c) => el("li", {}, el("button", { type: "button", onclick: () => pinStop({ ...c.stop }) },
        el("span", { class: "head" }, c.heading.length ? c.heading.join(" · ") : (c.stop.routes || []).join(", ")),
        el("span", { class: "where" }, `${c.stop.name} · ${fmtDistance(c.distance_m)}`)))))));
    actions.forEach((b) => (b.disabled = true));
    return;
  }
  actions.forEach((b) => (b.disabled = false));

  const left = minutesUntil(opt.leave_at);
  const way = chosenWay();
  const picked = way || state.selectedTrip && state.selectedTrip !== p.recommended?.trip_id;
  kicker.textContent = picked ? "Your pick · leave in" : "Leave in";
  if (left > 180) {
    // Hours away (planning tonight for tomorrow): a clock time reads better than "11 h 20 min".
    const [clock, ampm] = fmtTime(opt.leave_at).split(" ");
    roll(count, clock, ampm || "");
    kicker.textContent = `${dayWord(opt.leave_at) || "Later today"}, leave at`;
  } else if (left <= 0.5) {
    roll(count, "Now");
    kicker.textContent = picked ? "Your pick" : "Time to go";
  } else if (left < 60) {
    roll(count, String(Math.floor(left)), "min");
  } else {
    roll(count, fmtDuration(Math.floor(left)).replace(" min", ""), "min");
  }
  const urgent = left <= 2 && opt.status !== "missed";
  if (urgent && !hero.classList.contains("urgent")) buzz();
  hero.classList.toggle("urgent", urgent);
  const srText = left <= 0.5 ? "Leave now" : `Leave in ${fmtDuration(Math.floor(left))}, at ${fmtTime(opt.leave_at)}`;
  if ($("countdown-sr").textContent !== srText) $("countdown-sr").textContent = srText;

  const day = dayWord(opt.leave_at);
  sub.replaceChildren(
    day ? `Leave ${day === "Tomorrow" ? "tomorrow" : `on ${day}`} at ` : "Leave at ", el("strong", {}, fmtTime(opt.leave_at)),
    ` for the ${opt.route}${opt.headsign ? ` toward ${opt.headsign}` : ""} at ${fmtTime(opt.depart_at)} from ${boardName(opt, p)}.`,
  );

  const unsure = !p.stops_verified && !way; // ways come from the timetable, so their direction is known
  pill.className = unsure ? "pill check" : `pill ${opt.status}${opt.realtime ? " live" : ""}`;
  pill.textContent = unsure ? "Direction unconfirmed" : opt.status === "free"
    ? (opt.realtime ? "Live" : "Scheduled")
    : `${STATUS_TEXT[opt.status]}${opt.realtime ? " · live" : ""}`;

  renderRunway(opt, p);
  $("summary").textContent = picked
    ? `You picked ${opt.via === "Walk" ? "walking" : `the ${opt.via || opt.route}`} at ${fmtTime(opt.depart_at)}${way?.shop ? `, with coffee at ${way.shop.name}` : ""}. Recommended: the ${p.recommended.via || p.recommended.route} at ${fmtTime(p.recommended.depart_at)}.`
    : p.summary;

  const r = notify.load();
  const armed = r && r.trip_id === opt.trip_id;
  const rb = $("remind-btn");
  rb.classList.toggle("on", !!armed);
  rb.querySelector("span").textContent = armed
    ? `Reminder on · ${fmtTime(minutesUntil(r.leave_at) > r.remind_before ? new Date(new Date(r.leave_at) - r.remind_before * 60000) : r.leave_at)}`
    : "Remind me";
  rb.setAttribute("aria-pressed", armed ? "true" : "false");

  const s = streak(), won = minutesWonThisWeek();
  $("stats").hidden = !s && !won;
  $("stats").replaceChildren(
    s ? el("span", { class: "streak" }, el("b", {}, String(s)), ` day${s === 1 ? "" : "s"} leaving on time`) : "",
    won ? el("span", {}, el("b", {}, fmtDuration(won)), " won back this week") : "",
  );
  if (state.exam) $("hero-kicker").textContent += " · exam mode";

  const age = Math.round((Date.now() - state.fetchedAt) / 1000);
  $("updated").textContent = state.error ? "Offline · retry" : age < 45 ? "Live" : `Updated ${Math.round(age / 60)} min ago`;
}

function renderRunway(opt, p) {
  const free = Math.max(0, Math.floor(minutesUntil(opt.leave_at)));
  // Hours away (planned the night before), free time would swamp the bar: show only the trip.
  const parts = free > 180 ? [] : [{ cls: "seg-free", min: free, label: "yours", strong: fmtDuration(free) }];
  parts.push(...segments(opt));
  if (opt.slack_min != null) {
    if (opt.slack_min >= 0) parts.push({ cls: "seg-buffer", min: opt.slack_min, label: "spare", strong: fmtDuration(opt.slack_min) });
    else parts.push({ cls: "seg-late", min: -opt.slack_min, label: "late", strong: fmtDuration(-opt.slack_min) });
  }
  $("runway").replaceChildren(...parts.map((x) => el("span", { class: x.cls, style: `flex-grow:${Math.max(x.min, 0.8)}` })));

  const swatch = (cls) => el("i", { class: cls, style: `background:var(--${{ "seg-free": "free", "seg-walk": "walk", "seg-ride": "ride", "seg-errand": "tight", "seg-buffer": "free", "seg-late": "late" }[cls]})` });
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
  const current = chosenWay() ? null : currentOption();
  const tag = (o) => (o.trip_id === p.recommended?.trip_id ? "Best" : o.trip_id === p.safer?.trip_id ? "Safer" : o.trip_id === p.if_missed?.trip_id ? "Next" : null);
  list.replaceChildren(...p.options.map((o) => {
    const detail = o.status === "missed"
      ? `Left ${fmtTime(o.depart_at)}`
      : `Leave ${fmtTime(o.leave_at)} · ${o.transfers ? `${o.via}, ` : "bus "}${fmtTime(o.depart_at)}${o.delay_min > 0 ? ` (+${o.delay_min} late)` : ""} · arrive ${fmtTime(o.arrive_at)}`;
    const t = tag(o);
    return el("li", {},
      el("button", {
        class: `option ${o.status}`,
        "aria-pressed": current && o.trip_id === current.trip_id ? "true" : "false",
        disabled: o.status === "missed",
        onclick: () => {
          clearChoice();
          state.selectedTrip = o.trip_id === p.recommended?.trip_id ? null : o.trip_id;
          render();
        },
      },
      el("span", { class: "route" }, o.route),
      el("span", { class: "opt-main" },
        el("span", { class: "when" }, o.status === "missed" ? "Just missed" : minutesUntil(o.leave_at) < 1 ? "Leave now" : minutesUntil(o.leave_at) > 180 ? `Leave ${fmtWhen(o.leave_at).replace("Tomorrow", "tomorrow")}` : `Leave in ${fmtDuration(Math.floor(minutesUntil(o.leave_at)))}`, t && el("span", { class: "opt-tag" }, t)),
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
  if (state.plan && !state.plan.stops_verified && !(state.plan.stop_choices?.length && !state.from?.board_stop)) {
    extra.push("We couldn't confirm that a bus from this stop reaches your destination. It may be the stop for the other direction: check “Change stop”.");
  }
  if (state.error && state.plan) extra.push(`Couldn't refresh: ${state.error} Showing the last plan.`);
  if (state.plan?.ahead) extra.push("Planned from the timetable. Live bus times kick in about two hours before, so check again in the morning.");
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
  const opt = currentOption();
  // Trips from the timetable carry their own stops; direct buses all share the plan's.
  const own = opt?.legs[0].start_at ? opt : null;
  const key = [p.origin.lat, p.origin.lon, p.board_stop.id, p.alight_stop.id, p.destination.lat, own?.trip_id, own?.via, chosenWay()?.key].join();
  const walkTo = p.walk_to_stop_min, walkFrom = p.walk_from_stop_min;
  $("map-foot").textContent = own ? `${opt.via}. ${fmtDuration(opt.walk_min)} of walking in total, starting to ${boardName(opt, p)}.` :
    `${fmtDuration(walkTo)} walk to ${p.board_stop.name}, then ${fmtDuration(walkFrom)} from ${p.alight_stop.name}.` +
    (state.from.board_stop ? " You pinned this stop."
      : p.stop_choices?.length ? " Direction not confirmed yet: pick your stop." : " Picked automatically.");
  if (key === lastMapKey) return;
  lastMapKey = key;
  renderMap($("map"), p, own).then((mode) => {
    if (mode === "schematic") $("map-foot").textContent += " (Map tiles unavailable; showing a schematic.)";
  });
}

function homePlace() {
  return state.places.home || (state.from?.kind === "home" ? state.from : null) || state.from;
}

/** When the main trip's target ends: the class end, or 50 min after it starts. */
function targetEnd() {
  const ev = state.targetMode === "event" ? nextEvent() : null;
  if (ev) return new Date(ev.end || new Date(ev.start).getTime() + 50 * 60000);
  const rec = state.plan?.recommended;
  return rec ? new Date(rec.arrive_at) : null;
}

function untilDate(hhmm) {
  const [h, m] = hhmm.split(":").map(Number);
  const d = new Date();
  d.setHours(h, m, 0, 0);
  return d;
}

let dayTicket = 0;
async function refreshDay() {
  const home = homePlace();
  const end = targetEnd();
  if (!state.to || !home || !end || (state.to.kind === "home") || (!state.chain.length && !nextEvent())) {
    state.dayLegs = null;
    return renderDay();
  }
  const points = [state.to, ...state.chain, home];
  const legs = [];
  for (let i = 0; i < points.length - 1; i++) {
    const after = i === 0 ? end : untilDate(state.chain[i - 1].until);
    legs.push({ origin: point(points[i]), destination: point(points[i + 1]), depart_after: after.toISOString(), label: points[i + 1].label });
  }
  const ticket = ++dayTicket;
  state.dayLoading = true;
  renderDay();
  try {
    const { legs: out } = await api.planDay({
      legs, buffer_min: effectiveBuffer(), walk_pace: state.prefs.walk_pace,
      tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });
    if (ticket === dayTicket) state.dayLegs = out;
  } catch (e) {
    if (ticket === dayTicket) state.dayLegs = legs.map((l) => ({ ...l, mode: "error", message: e.message }));
  } finally {
    if (ticket === dayTicket) {
      state.dayLoading = false;
      renderDay();
    }
  }
}

function legNode(leg) {
  const icon = (name) => el("span", { class: `leg-icon ${name}`, "aria-hidden": "true" });
  if (leg.mode === "walk") {
    return el("li", { class: "leg" }, icon("walk"),
      el("span", {}, el("b", {}, `Walk ${fmtDuration(leg.walk_min)}`), ` · leave ${fmtTime(leg.leave_at)}, there by ${fmtTime(leg.arrive_at)}`));
  }
  if (leg.mode === "bus") {
    const r = leg.plan.recommended;
    if (!r) return el("li", { class: "leg" }, icon("none"), el("span", { class: "muted" }, "No bus found for this leg in the next few hours."));
    return el("li", { class: "leg" }, icon("bus"),
      el("span", {},
        el("b", {}, `Leave ${fmtTime(r.leave_at)}`), ` · ${r.via || r.route} at ${fmtTime(r.depart_at)} from ${leg.plan.board_stop.name}`,
        el("span", { class: "sub" }, `Arrive about ${fmtTime(r.arrive_at)}${leg.plan.if_missed ? ` · next ${leg.plan.if_missed.route} at ${fmtTime(leg.plan.if_missed.depart_at)}` : ""}`)));
  }
  return el("li", { class: "leg" }, icon("none"), el("span", { class: "muted" }, leg.message || "Couldn't plan this leg."));
}

function renderDay() {
  const list = $("day");
  const ev = state.targetMode === "event" ? nextEvent() : null;
  const sources = [state.sources.google.length && (session.demo ? "sample day" : "Google"),
    state.feeds.length && state.feeds.map((f) => f.label).join(", "),
    state.sources.file.length && "uploaded file"].filter(Boolean);
  $("day-meta").textContent = sources.length ? `From ${sources.join(" · ")}` : "";

  if (!state.to) return list.replaceChildren();
  if (!state.events.length && !state.chain.length) {
    return list.replaceChildren(el("li", { class: "empty" },
      el("strong", {}, "Plan your whole day, not just one trip."),
      "Connect a calendar (Google, Apple, Outlook or Canvas) so the plan aims for your class, then add stops like the library. You'll get a leave time for every leg, including the bus home.",
      el("span", { class: "row" },
        el("button", { class: "btn btn-ghost", onclick: openCalendars }, "Connect a calendar"),
        el("button", { class: "btn btn-ghost", onclick: () => openPlace("chain") }, "Add a stop"))));
  }

  const nodes = [];
  const node = (title, sub, extra, cls = "") => el("li", { class: `stop ${cls}` }, el("span", { class: "dot", "aria-hidden": "true" }),
    el("span", {}, el("b", {}, title), sub && el("span", { class: "sub" }, sub)), extra);

  nodes.push(node(ev ? ev.title : state.to.label,
    ev ? `${fmtTime(ev.start)}${ev.end ? `–${fmtTime(ev.end)}` : ""}${ev.location ? ` · ${ev.location}` : ""}` : `Arrive ${state.plan?.recommended ? fmtTime(state.plan.recommended.arrive_at) : ""}`,
    null, "first"));

  const legs = state.dayLegs || [];
  state.chain.forEach((s, i) => {
    nodes.push(legs[i] ? legNode(legs[i]) : el("li", { class: "leg" }, el("span", { class: "leg-icon", "aria-hidden": "true" }), el("span", { class: "muted skeleton-text" }, state.dayLoading ? "Planning…" : "")));
    nodes.push(node(s.label, `Until ${fmtTime(untilDate(s.until))}`,
      el("button", { class: "icon-btn small", "aria-label": `Remove ${s.label}`, onclick: () => { state.chain.splice(i, 1); saveChain(); refreshDay(); } }, "✕")));
  });
  const home = homePlace();
  if (home && state.to.kind !== "home" && (state.chain.length || ev)) {
    const last = legs[state.chain.length];
    nodes.push(last ? legNode(last) : el("li", { class: "leg" }, el("span", { class: "leg-icon", "aria-hidden": "true" }), el("span", { class: "muted" }, state.dayLoading ? "Planning…" : "")));
    nodes.push(node(home.label || "Home", "End of the day", null, "last"));
  }
  const later = state.events.filter((e) => e !== ev && new Date(e.start) > new Date());
  if (later.length) {
    nodes.push(el("li", { class: "later" }, el("span", { class: "muted small" }, "Also today: ",
      later.slice(0, 3).map((e) => `${e.title.split("·")[0].trim()} ${fmtTime(e.start)}`).join(" · "))));
  }
  list.replaceChildren(...nodes);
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

setInterval(() => {
  if (!$("app").hidden && document.visibilityState === "visible") {
    if (!session.demo) loadFeedEvents();
  }
}, 15 * 60000);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !$("app").hidden && Date.now() - state.fetchedAt > 20000) {
    refreshPlan({ quiet: true });
  }
});

/* ================= Interactions ================= */

function wireStaticUi() {
  $("demo-btn").addEventListener("click", startDemo);
  $("demo-exit").addEventListener("click", () => {
    session.clear();
    notify.disarm();
    state.sources.google = [];
    mergeEvents();
    showLanding();
  });
  $("signout-btn").addEventListener("click", () => {
    forgetDevice();
    session.clear();
    sessionStorage.removeItem("events");
    state.sources = { google: [], feeds: [], file: [] };
    state.feeds = [];
    mergeEvents();
    notify.disarm();
    window.google?.accounts?.id?.disableAutoSelect?.();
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
  $("calendar-btn").addEventListener("click", openCalendars);
  $("add-stop-btn").addEventListener("click", () => openPlace("chain"));
  $("exam-btn").addEventListener("click", () => {
    state.exam = !state.exam;
    sessionStorage.setItem("exam", state.exam ? "1" : "0");
    $("exam-btn").setAttribute("aria-pressed", String(state.exam));
    toast(state.exam
      ? `Exam mode on: at least ${Math.max(15, state.prefs.buffer_min)} min early, and a bus with an on-time bus right behind it.`
      : "Exam mode off.");
    refreshPlan();
  });
  $("go-btn").addEventListener("click", () => {
    const opt = currentOption();
    if (!opt || !state.plan) return;
    startTrip(state.plan, opt, tripHandlers());
    renderHero();
  });
  wireTrip();
  wireWays(render);
  wireCalendars();
  initAlerts({
    userName: () => state.name,
    openPlace,
    openCalendars,
    onScheduleChange: loadFeedEvents,
    sampleBody: () => {
      const r = state.plan?.recommended;
      return r ? `Catch the ${r.route} at ${fmtTime(r.depart_at)} from ${state.plan.board_stop.name}. You'll arrive about ${fmtTime(r.arrive_at)}.`
        : "Catch the 49 at 8:20 from your stop.";
    },
  });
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
  const current = notify.load();
  if (current && current.trip_id === opt.trip_id) {
    notify.disarm();
    if (current.on_server) cancelServerReminder().catch(() => toast("Couldn't reach the server, so this reminder may still arrive."));
    toast("Reminder cancelled.");
    return renderHero();
  }

  // Turn it on right away, so the tap always gets a visible answer. Permission
  // and the server come after, and can take a while on a phone.
  const lead = state.prefs.remind_before_min;
  const boardStop = opt.legs[0].start_at ? null : state.plan.board_stop.id;
  const board = boardName(opt, state.plan);
  notify.arm(opt, lead, false);
  renderHero();
  if (notify.permission() === "default") toast("Allow notifications when your phone or browser asks.", 6000);
  await notify.askPermission();

  let { subscription, reason } = await pushTarget();
  if (subscription) {
    try {
      await api.setReminder({
        subscription, trip_id: opt.trip_id, stop_id: boardStop, route: opt.route, board_name: board,
        leave_at: opt.leave_at, depart_at: opt.depart_at,
      });
    } catch {
      reason = "server";
    }
  }
  const now = notify.load();
  if (now?.trip_id !== opt.trip_id) { // cancelled, or moved to another bus, while we waited
    if (!reason && !now) cancelServerReminder().catch(() => {});
    return;
  }
  if (!reason) notify.arm(opt, lead, true);
  const when = lead && minutesUntil(opt.leave_at) > lead
    ? `at ${fmtTime(new Date(new Date(opt.leave_at) - lead * 60000))} and again at ${fmtTime(opt.leave_at)}`
    : `at ${fmtTime(opt.leave_at)}`;
  toast({
    demo: `I'll remind you ${when}. In the demo, keep this page open.`,
    ios: `I'll remind you ${when}, but only while this page is open. To get reminders with your phone locked, tap Share, then Add to Home Screen, and set it from there.`,
    unsupported: `I'll remind you ${when}, but only while this page is open: this browser can't get notifications in the background.`,
    blocked: `Notifications aren't allowed yet, so I'll remind you ${when} inside the app only. To fix it, allow notifications for this app in your phone or browser settings, then set the reminder again.`,
    server: `I'll remind you ${when}, but only while this page stays open and the screen is on.`,
  }[reason] || `I'll notify you ${when}. You can lock your phone.`, 9000);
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
    // No reply means Gemini failed. The plan can still answer the common questions.
    box.textContent = reply || `${localAnswer(question, state.plan, opt)}\n\n(The AI assistant isn't responding, so this answer comes straight from your plan.)`;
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
        state.sources.google = (data.events || []).map((e) => ({ ...e, source: "google" }));
        sessionStorage.setItem("events", JSON.stringify(state.sources.google));
        mergeEvents();
        $("calendar-btn").classList.add("connected");
        $("calendar-dialog").close();
        toast(data.events?.length ? `Found ${data.events.length} upcoming events in Google Calendar.` : "No timed events in the next 24 hours.");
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
  $("place-title").textContent = side === "from" ? "Where are you starting?" : side === "to" ? "Where are you going?" : "Add a stop after class";
  $("until-row").hidden = side !== "chain";
  if (side === "chain" && !$("until-time").value) {
    const base = state.chain.length ? untilDate(state.chain.at(-1).until) : targetEnd() || new Date();
    const d = new Date(base.getTime() + 90 * 60000);
    d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15);
    $("until-time").value = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes() % 60).padStart(2, "0")}`;
  }
  $("place-search").value = "";
  $("place-results").replaceChildren();
  $("save-as").hidden = true;
  $("locate-btn").hidden = side !== "from";
  const presets = side === "chain" ? DAY_STOPS : (side === "to" || !Object.keys(state.places).length ? CAMPUSES : []);

  const saved = Object.values(state.places);
  $("saved-places").replaceChildren(...saved.map((p) =>
    el("button", { type: "button", onclick: () => choosePlace({ ...p }, false) }, p.kind === "home" ? "⌂" : p.kind === "school" ? "✎" : "•", p.label)));
  $("presets").replaceChildren(...presets.map((c) =>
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
        offerSave({ label: "Current location", lat: pos.coords.latitude, lon: pos.coords.longitude });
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
        refreshAlerts();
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
    results = [...Object.values(state.places), ...CAMPUSES, ...DAY_STOPS].filter((p) => (p.label + (p.address || "")).toLowerCase().includes(q.toLowerCase()));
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
  if (session.demo || placeSide === "chain") return choosePlace(place, false);
  pendingPlace = place;
  $("save-as").hidden = false;
  $("save-as").querySelector("button").focus();
}

function choosePlace(place, keepOpen) {
  if (placeSide === "chain") {
    const until = $("until-time").value || "18:00";
    state.chain.push({ label: place.label, address: place.address || null, lat: place.lat, lon: place.lon, until });
    state.chain.sort((x, y) => x.until.localeCompare(y.until));
    saveChain();
    $("place-dialog").close();
    toast(`Added ${place.label} until ${fmtTime(untilDate(until))}. Your day plan is updating.`);
    return refreshDay();
  }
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
    granted: "Notifications are on. This also sets the heads-up time for leave alerts.",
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


/* ---------- Trip mode ---------- */

function tripHandlers() {
  return {
    toast,
    onShare: shareEta,
    onMissed: () => {
      clearChoice();
      const next = state.plan?.if_missed;
      if (next) {
        state.selectedTrip = next.trip_id;
        render();
        toast(`Next up: the ${next.route} at ${fmtTime(next.depart_at)}, arriving about ${fmtTime(next.arrive_at)}.`, 6000);
      } else {
        refreshPlan();
      }
    },
  };
}

/* ---------- Calendars ---------- */

function openCalendars() {
  $("cal-google").hidden = session.demo;
  $("cal-google").closest(".cal-source").hidden = session.demo;
  $("cal-url").disabled = $("cal-add").disabled = session.demo;
  $("cal-demo-note").hidden = !session.demo;
  renderFeeds();
  $("calendar-dialog").showModal();
}

function renderFeeds() {
  const items = [
    ...state.feeds.map((f) => el("li", {}, el("span", {}, el("b", {}, f.label), el("span", { class: "sub" }, f.host)),
      el("button", { type: "button", class: "link-btn", onclick: () => removeFeed(f.id) }, "Remove"))),
  ];
  if (state.sources.google.length && !session.demo) items.push(el("li", {}, el("span", {}, el("b", {}, "Google Calendar"), el("span", { class: "sub" }, "Connected for this session. For leave alerts, subscribe with its secret iCal link instead."))));
  if (state.sources.file.length) {
    items.push(el("li", {}, el("span", {}, el("b", {}, "Uploaded file"), el("span", { class: "sub" }, `${state.sources.file.length} events`)),
      el("button", { type: "button", class: "link-btn", onclick: () => { state.sources.file = []; localStorage.removeItem("fileEvents"); mergeEvents(); renderFeeds(); refreshPlan(); } }, "Remove")));
  }
  $("cal-feeds").replaceChildren(...items);
}

async function loadFeeds() {
  try {
    state.feeds = (await api.feeds()).feeds;
    await loadFeedEvents(); // weekly classes count too, so load even with no feeds
  } catch { /* calendars are optional */ }
}

async function loadFeedEvents() {
  try {
    const { events, problems } = await api.feedEvents();
    const before = arriveBy()?.at;
    state.sources.feeds = events;
    mergeEvents();
    // The first plan often runs before the schedule has loaded: aim it at the class now.
    if (!$("app").hidden && arriveBy()?.at !== before) refreshPlan({ quiet: true });
    problems.forEach((p) => toast(`${p.label}: ${p.error}`));
    renderTrip();
    renderDay();
  } catch { /* keep the last events */ }
}

async function removeFeed(id) {
  try {
    await api.removeFeed(id);
    state.feeds = state.feeds.filter((f) => f.id !== id);
    await loadFeedEvents();
    renderFeeds();
    refreshPlan();
    refreshAlerts();
  } catch (e) {
    toast(e.message);
  }
}

function wireCalendars() {
  $("cal-google").addEventListener("click", connectCalendar);
  $("cal-add").addEventListener("click", async () => {
    const url = $("cal-url").value.trim();
    if (!url) return $("cal-url").focus();
    $("cal-add").disabled = true;
    $("cal-add").textContent = "Checking…";
    try {
      const feed = await api.addFeed(url);
      state.feeds.push(feed);
      $("cal-url").value = "";
      toast(`${feed.label} connected: ${feed.events_found} upcoming events.`);
      await loadFeedEvents();
      renderFeeds();
      refreshPlan();
      refreshAlerts();
    } catch (e) {
      toast(e.message, 7000);
    } finally {
      $("cal-add").disabled = false;
      $("cal-add").textContent = "Subscribe";
    }
  });
  $("cal-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    if (file.size > 2_000_000) return toast("That file is over 2 MB.");
    try {
      const { events } = await api.parseIcs(await file.text());
      state.sources.file = events;
      localStorage.setItem("fileEvents", JSON.stringify(events));
      mergeEvents();
      renderFeeds();
      toast(events.length ? `Imported ${events.length} upcoming events.` : "No timed events in the next day and a half in that file.");
      refreshPlan();
    } catch (err) {
      toast(err.message);
    }
  });
}
