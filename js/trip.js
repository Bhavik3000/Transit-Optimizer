// "I'm leaving" trip mode and the on-time streak.
//
// Trip mode keeps the app useful after you walk out: it shows which stage you
// are in (walk, wait, ride, walk), counts down to the bus, and offers Share
// ETA and "I missed it". Stages come from the plan's times, so it works with
// no GPS permission.
//
// Stats are stored only on this device. They exist to reward the habit the
// app is built for: leaving on time, not early "just in case".

import { el, fmtTime, fmtDuration, minutesUntil } from "./format.js";
import { buzz, confetti } from "./fx.js";

const STATS = "stats";
const TRIP = "trip";

const today = (d = new Date()) => d.toLocaleDateString("en-CA"); // YYYY-MM-DD, local

export function loadStats() {
  try {
    return JSON.parse(localStorage.getItem(STATS)) || { days: {} };
  } catch {
    return { days: {} };
  }
}

/** Consecutive days, ending today (or yesterday), with an on-time departure. */
export function streak(stats = loadStats()) {
  let n = 0;
  const d = new Date();
  if (!stats.days[today(d)]?.onTime) d.setDate(d.getDate() - 1);
  while (stats.days[today(d)]?.onTime) {
    n++;
    d.setDate(d.getDate() - 1);
  }
  return n;
}

export function minutesWonThisWeek(stats = loadStats()) {
  const weekAgo = new Date(Date.now() - 7 * 864e5).toLocaleDateString("en-CA");
  return Object.entries(stats.days)
    .filter(([day]) => day > weekAgo)
    .reduce((sum, [, v]) => sum + (v.won || 0), 0);
}

/**
 * Minutes the plan gave back: how much later you could leave than the first
 * bus that would also have got you there on time.
 */
function minutesWon(plan, option) {
  const first = plan.options.find((o) => o.status === "comfortable" || o.status === "tight");
  if (!first || !option) return 0;
  return Math.max(0, Math.round((new Date(option.leave_at) - new Date(first.leave_at)) / 60000));
}

function record(plan, option) {
  const stats = loadStats();
  const late = minutesUntil(option.leave_at) < -2; // left more than 2 min after the leave time
  const before = streak(stats);
  const day = stats.days[today()] || {};
  stats.days[today()] = {
    onTime: day.onTime || !late,
    won: Math.max(day.won || 0, late ? 0 : minutesWon(plan, option)),
  };
  localStorage.setItem(STATS, JSON.stringify(stats));
  const after = streak(stats);
  return { late, streak: after, milestone: after > before && [1, 3, 5, 10, 20, 30].includes(after) };
}

/* ---------- Trip overlay ---------- */

let timer = null;
let ctx = null; // { plan, option, onMissed, onShare }

export function activeTrip() {
  try {
    const t = JSON.parse(sessionStorage.getItem(TRIP));
    return t && minutesUntil(t.option.arrive_at) > -10 ? t : null;
  } catch {
    return null;
  }
}

export function startTrip(plan, option, handlers) {
  const result = record(plan, option);
  sessionStorage.setItem(TRIP, JSON.stringify({ option, board: plan.board_stop.name, alight: plan.alight_stop.name, dest: plan.destination.label }));
  ctx = { ...handlers };
  open();
  if (result.milestone) {
    confetti();
    handlers.toast?.(result.streak === 1 ? "First on-time departure. Nice." : `${result.streak} days in a row leaving on time!`);
  } else if (result.late) {
    handlers.toast?.("Running behind? The overlay shows your options.");
  }
  return result;
}

export function resumeTrip(handlers) {
  if (!activeTrip()) return false;
  ctx = { ...handlers };
  open();
  return true;
}

function open() {
  const trip = document.getElementById("trip");
  trip.hidden = false;
  document.body.classList.add("trip-open");
  document.getElementById("trip-close").focus();
  tick();
  clearInterval(timer);
  timer = setInterval(tick, 1000);
}

export function endTrip() {
  clearInterval(timer);
  sessionStorage.removeItem(TRIP);
  document.getElementById("trip").hidden = true;
  document.body.classList.remove("trip-open");
}

let lastStage = null;
function tick() {
  const t = activeTrip();
  if (!t) return endTrip();
  const o = t.option;
  const now = Date.now();
  const legs = o.legs;
  const walkEnd = new Date(o.depart_at).getTime() - legs[1].minutes * 60000;
  const rideEnd = new Date(o.depart_at).getTime() + legs[2].minutes * 60000;
  const start = new Date(o.leave_at).getTime();
  const end = new Date(o.arrive_at).getTime();

  let stage, kicker, sub;
  const toBus = minutesUntil(o.depart_at, now);
  if (now < walkEnd) {
    stage = `Walk to ${t.board}`;
    kicker = toBus >= 1 ? `The ${o.route} is due in ${fmtDuration(Math.floor(toBus))}` : `The ${o.route} is due now`;
    sub = `Bus at ${fmtTime(o.depart_at)}${o.realtime ? " (live)" : ""}. You'll arrive about ${fmtTime(o.arrive_at)}.`;
  } else if (now < new Date(o.depart_at).getTime() + 60000) {
    stage = toBus > 0 ? `Your bus is ${Math.ceil(toBus)} min away` : `Board the ${o.route}`;
    kicker = `At ${t.board}`;
    sub = `Look for the ${o.route} to ${o.headsign || "your destination"}.`;
  } else if (now < rideEnd) {
    stage = `On the ${o.route}`;
    kicker = `Get off at ${t.alight}`;
    sub = `In about ${fmtDuration(Math.ceil((rideEnd - now) / 60000))}. Arriving ${fmtTime(o.arrive_at)}.`;
  } else if (now < end) {
    stage = `Walk to ${t.dest || "your destination"}`;
    kicker = "Almost there";
    sub = `About ${fmtDuration(Math.ceil((end - now) / 60000))} to go.`;
  } else {
    stage = "You made it";
    kicker = `Arrived about ${fmtTime(o.arrive_at)}`;
    sub = o.slack_min != null && o.slack_min >= 0 ? `With about ${Math.floor(o.slack_min)} min to spare.` : "";
  }
  if (stage !== lastStage) {
    if (lastStage) buzz([40]);
    lastStage = stage;
  }
  document.getElementById("trip-stage").textContent = stage;
  document.getElementById("trip-kicker").textContent = kicker;
  document.getElementById("trip-sub").textContent = sub;

  const frac = Math.min(1, Math.max(0, (now - start) / (end - start)));
  document.getElementById("track-fill").style.width = `${frac * 100}%`;
  document.getElementById("track-bus").style.left = `${frac * 100}%`;
  const steps = [
    ["Leave", o.leave_at], [`${o.route} departs`, o.depart_at],
    ["Get off", new Date(rideEnd).toISOString()], ["Arrive", o.arrive_at],
  ];
  document.getElementById("track-steps").replaceChildren(...steps.map(([label, at]) =>
    el("li", { class: new Date(at).getTime() <= now ? "done" : "" }, el("b", {}, fmtTime(at)), label)));
}

export function wireTrip() {
  document.getElementById("trip-close").addEventListener("click", endTrip);
  document.getElementById("trip-share").addEventListener("click", () => ctx?.onShare?.());
  document.getElementById("trip-missed").addEventListener("click", () => {
    endTrip();
    ctx?.onMissed?.();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !document.getElementById("trip").hidden) endTrip();
  });
}
