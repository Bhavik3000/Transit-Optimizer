// Leave reminders.
//
// Instead of firing a fixed timer, the reminder follows one bus (its trip id).
// The plan refreshes every 30 s, so each refresh re-reads that bus's leave
// time: if the bus is running late, the reminder moves with it, and the
// student is told. This is what a static alarm can't do.
//
// Phones pause pages once the screen locks, so when this device can receive
// push the server does the reminding (reminders.py) and this file only shows
// its state. Otherwise the reminder works while the app is open, and app.js
// tells the student so.

import { fmtTime, minutesUntil, toast } from "./format.js";

const KEY = "reminder";

export function load() {
  try {
    return JSON.parse(localStorage.getItem(KEY));
  } catch {
    return null;
  }
}

function save(r) {
  if (r) localStorage.setItem(KEY, JSON.stringify(r));
  else localStorage.removeItem(KEY);
}

export function permission() {
  return "Notification" in window ? Notification.permission : "unsupported";
}

async function show(title, body) {
  if (permission() !== "granted") {
    // Blocked or unsupported: say it inside the app instead.
    toast(`${title}. ${body}`, 12000);
    navigator.vibrate?.([120, 80, 120]);
    return false;
  }
  const options = { body, icon: "icon.svg", badge: "icon.svg", tag: "leave", renotify: true };
  try {
    const reg = await navigator.serviceWorker?.getRegistration();
    if (reg) {
      await reg.showNotification(title, options);
      return true;
    }
  } catch {
    /* fall through to the page API */
  }
  new Notification(title, options);
  return true;
}

/**
 * Ask to show notifications. Chrome on Android can hide the question behind a
 * small icon and leave the promise waiting forever, so stop waiting after a
 * while instead of leaving the tap unanswered.
 */
export async function askPermission(waitMs = 15000) {
  if (permission() === "default") {
    await Promise.race([Notification.requestPermission(), new Promise((r) => setTimeout(r, waitMs))]);
  }
  return permission();
}

/** onServer: the server sends the notifications, so this page must not repeat them. */
export function arm(option, remindBefore, onServer) {
  const r = {
    on_server: onServer,
    trip_id: option.trip_id,
    route: option.route,
    leave_at: option.leave_at,
    depart_at: option.depart_at,
    remind_before: remindBefore,
    sent_heads_up: false,
    sent_go: false,
  };
  save(r);
}

export function disarm() {
  save(null);
}

/** Called after every plan refresh: follow the bus if its time moved. */
export function track(plan) {
  const r = load();
  if (!r || !plan) return r;
  const same = plan.options.find((o) => o.trip_id === r.trip_id);
  if (!same || same.status === "missed") {
    if (minutesUntil(r.leave_at) < -5) save(null); // it's over
    return load();
  }
  const moved = (new Date(same.leave_at) - new Date(r.leave_at)) / 60000;
  if (Math.abs(moved) >= 2 && !r.on_server) {
    show(
      moved > 0 ? `Your ${r.route} is running late` : `Your ${r.route} is early`,
      `Leave at ${fmtTime(same.leave_at)} instead of ${fmtTime(r.leave_at)}.`,
    );
    r.sent_heads_up = minutesUntil(same.leave_at) <= r.remind_before && r.sent_heads_up;
  }
  r.leave_at = same.leave_at;
  r.depart_at = same.depart_at;
  save(r);
  return r;
}

/** Called every few seconds by the countdown. */
export function tick() {
  const r = load();
  if (!r) return null;
  const left = minutesUntil(r.leave_at);
  if (r.on_server) {
    if (left < -5) save(null); // it's over
    return r;
  }
  if (!r.sent_heads_up && r.remind_before > 0 && left <= r.remind_before && left > 0.5) {
    show(`Leave in ${Math.round(left)} min`, `Catch the ${r.route} at ${fmtTime(r.depart_at)}. Time to get ready.`);
    r.sent_heads_up = true;
    save(r);
  }
  if (!r.sent_go && left <= 0.5) {
    show("Time to go", `Head out now for the ${r.route} at ${fmtTime(r.depart_at)}.`);
    r.sent_go = true;
    save(r);
  }
  return r;
}
