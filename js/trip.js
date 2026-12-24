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
import { boardName, steps } from "./itinerary.js";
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
    return t?.steps && minutesUntil(t.option.arrive_at) > -10 ? t : null;
  } catch {
    return null;
  }
}

export function startTrip(plan, option, handlers) {
  const result = record(plan, option);
  sessionStorage.setItem(TRIP, JSON.stringify({ option, steps: steps(option, plan), board: boardName(option, plan), dest: plan.destination.label }));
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
  const start = new Date(o.leave_at).getTime();
  const end = new Date(o.arrive_at).getTime();
  // A bus is "still boarding" for a minute after its time.
  const i = t.steps.findIndex((x) => now < x.end + (x.kind === "wait" ? 60000 : 0));
  const step = t.steps[i];
  const ride = i < 0 ? null : t.steps.slice(i).find((x) => x.kind === "ride" || x.kind === "errand");
  const left = (ms) => fmtDuration(Math.ceil((ms - now) / 60000));
  const arriving = `You'll arrive about ${fmtTime(o.arrive_at)}.`;

  let stage, kicker, sub;
  if (!step) {
    stage = "You made it";
    kicker = `Arrived about ${fmtTime(o.arrive_at)}`;
    sub = o.slack_min != null && o.slack_min >= 0 ? `With about ${Math.floor(o.slack_min)} min to spare.` : "";
  } else if (step.kind === "ride") {
    stage = `On the ${step.route}`;
    kicker = `Get off at ${step.to.name}`;
    sub = `In about ${left(step.end)}. ${arriving}`;
  } else if (step.kind === "errand") {
    stage = `Coffee at ${step.from.name}`;
    kicker = `Leave by ${fmtTime(new Date(step.end).toISOString())}`;
    sub = `You have about ${left(step.end)}. ${arriving}`;
  } else if (step.kind === "wait") {
    const due = (ride.start - now) / 60000;
    stage = due > 0 ? `Your ${ride.route} is ${Math.ceil(due)} min away` : `Board the ${ride.route}`;
    kicker = `At ${step.from.name}`;
    sub = `Look for the ${ride.route} to ${ride.headsign || "your destination"}.${ride.nextAt ? ` If you miss it, the next is at ${fmtTime(ride.nextAt)}.` : ""}`;
  } else if (ride?.kind === "ride") {
    const due = (ride.start - now) / 60000;
    stage = `Walk to ${step.to.name}`;
    kicker = due >= 1 ? `The ${ride.route} is due in ${fmtDuration(Math.floor(due))}` : `The ${ride.route} is due now`;
    sub = `It leaves at ${fmtTime(new Date(ride.start).toISOString())}. ${arriving}`;
  } else {
    stage = `Walk to ${ride ? step.to.name : t.dest || "your destination"}`;
    kicker = ride ? "Coffee is next" : "Almost there";
    sub = `About ${left(step.end)} to go.`;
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
  const marks = [
    ["Leave", o.leave_at],
    ...t.steps.filter((x) => x.kind === "ride" || x.kind === "errand")
      .map((x) => [x.kind === "ride" ? `${x.route} departs` : "Coffee", new Date(x.start).toISOString()]),
    ["Arrive", o.arrive_at],
  ];
  document.getElementById("track-steps").classList.toggle("many", marks.length > 4);
  document.getElementById("track-steps").replaceChildren(...marks.map(([label, at]) =>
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
