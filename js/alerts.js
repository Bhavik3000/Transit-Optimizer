// Leave alerts: set your schedule once, then the server sends a push when it's
// time to go, with the app closed. This file is only the setup screen; the
// decisions live in alerts.py on the server.

import { api, session } from "./api.js";
import { el, fmtTime, fmtWhen, toast } from "./format.js";

const $ = (id) => document.getElementById(id);
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const OWNER = "alertsFor"; // whose account this device gets alerts for

let ctx;             // { userName(), sampleBody(), openPlace(side), openCalendars(), onScheduleChange() }
let server = null;   // { push, vapid_public_key }
let status = null;   // GET /alerts
let classes = [];
let subscribed = false;
let busy = false;

const supported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const isIos = () => /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const installed = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;

const keyBytes = (b64) => Uint8Array.from(atob(b64.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));

export function initAlerts(context) {
  ctx = context;
  $("classes-form").addEventListener("submit", addClass);
  $("class-days").replaceChildren(...DAYS.map((d, i) => el("label", { class: "seg" },
    el("input", { type: "checkbox", name: "class-day", value: String(i) }), el("span", {}, d))));
  $("classes-cal").addEventListener("click", () => { $("classes-dialog").close(); ctx.openCalendars(); });
}

/** Called when the app opens, and whenever places or calendars change. */
export async function refreshAlerts() {
  if (session.demo) return render();
  try {
    server ||= await api.features();
    if (!server.push) return render();
    [status, { classes }] = await Promise.all([api.alerts(), api.classes()]);
    await syncDevice();
  } catch { /* the card keeps its last state */ }
  render();
}

async function currentSubscription() {
  if (!supported()) return null;
  const reg = await navigator.serviceWorker.getRegistration();
  return (await reg?.pushManager.getSubscription()) || null;
}

/** Browsers can replace a subscription on their own, so tell the server about the current one. */
async function syncDevice() {
  const sub = await currentSubscription();
  subscribed = !!sub && Notification.permission === "granted" && localStorage.getItem(OWNER) === ctx.userName();
  if (subscribed) await subscribe();
}

/** This browser's push subscription, made if needed. Asks nobody: permission must already be granted. */
async function browserSubscription() {
  // "ready" waits forever if the service worker failed to install.
  const reg = await Promise.race([navigator.serviceWorker.ready,
    new Promise((_, no) => setTimeout(() => no(new Error("Notifications aren't ready on this device. Reload and try again.")), 10000))]);
  const key = keyBytes(server.vapid_public_key);
  let sub = await reg.pushManager.getSubscription();
  const old = sub?.options?.applicationServerKey && new Uint8Array(sub.options.applicationServerKey);
  if (old && (old.length !== key.length || old.some((b, i) => b !== key[i]))) {
    await sub.unsubscribe(); // the server's key changed, so this one can't receive anything
    sub = null;
  }
  sub ||= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  const { endpoint, keys } = sub.toJSON();
  return { endpoint, keys };
}

async function subscribe() {
  await api.pushSubscribe(await browserSubscription());
}

/** For "Remind me": the subscription the server should push to, or why it can't. */
export async function pushTarget() {
  if (session.demo) return { reason: "demo" };
  if (isIos() && !installed()) return { reason: "ios" };
  if (!supported()) return { reason: "unsupported" };
  if (Notification.permission !== "granted") return { reason: "blocked" };
  try {
    server = server?.push ? server : await api.features();
    if (!server.push) return { reason: "server" };
    return { subscription: await browserSubscription() };
  } catch {
    return { reason: "server" };
  }
}

export async function cancelServerReminder() {
  const sub = await currentSubscription();
  if (sub) await api.cancelReminder(sub.endpoint);
}

async function turnOn() {
  if (busy) return;
  // Ask first, before any waiting: iPhone only allows this directly from a tap.
  const permission = await Notification.requestPermission();
  if (permission !== "granted") return render();
  busy = true;
  render();
  try {
    await subscribe();
    localStorage.setItem(OWNER, ctx.userName());
    subscribed = true;
    status = await api.alerts();
    toast("Leave alerts are on. You can close the app.", 6000);
  } catch (e) {
    toast(e.message || "Couldn't turn on alerts. Please try again.", 7000);
  } finally {
    busy = false;
    render();
  }
}

async function turnOff() {
  const sub = await currentSubscription();
  subscribed = false;
  localStorage.removeItem(OWNER);
  render();
  if (!sub) return;
  await sub.unsubscribe().catch(() => {});
  api.pushUnsubscribe(sub.endpoint).catch(() => {}); // if this fails, the push service reports the device gone
  toast("Leave alerts are off on this device.");
}

/** Signing out stops alerts and reminders here, so a shared computer doesn't keep announcing your classes. */
export async function forgetDevice() {
  localStorage.removeItem(OWNER);
  subscribed = false;
  status = null;
  classes = [];
  await (await currentSubscription())?.unsubscribe().catch(() => {});
}

async function sendTest() {
  try {
    await api.pushTest();
  } catch (e) {
    toast(e.message, 7000);
  }
}

async function showSample() {
  if (!("Notification" in window) || (await Notification.requestPermission()) !== "granted") {
    return toast(`Leave in 5 min for class. ${ctx.sampleBody()}`, 9000);
  }
  const reg = await navigator.serviceWorker?.getRegistration();
  await reg?.showNotification("Leave in 5 min for class", { body: ctx.sampleBody(), icon: "icons/icon-192.png", tag: "leave" });
}

/* ---------- Card ---------- */

const button = (label, onclick, cls = "btn-ghost") =>
  el("button", { type: "button", class: `btn ${cls}`, onclick, disabled: busy }, label);

function render() {
  const card = $("alerts-card");
  const show = (pill, body, actions) => {
    card.hidden = false;
    $("alerts-pill").textContent = pill || "";
    $("alerts-pill").className = `pill${pill === "On" ? " comfortable" : ""}`;
    $("alerts-body").replaceChildren(...body);
    $("alerts-actions").replaceChildren(...actions);
  };
  const pitch = "Add your schedule once. You'll get a notification when it's time to go, even with the app closed.";

  if (session.demo) {
    return show("", [el("p", {}, pitch), el("p", { class: "muted small" }, "Sign in to turn it on for your own classes.")],
      [button("Show me an example", showSample)]);
  }
  if (!server?.push || !status) return void (card.hidden = true);

  const { home, school, schedule } = status.ready;
  if (subscribed) {
    const n = status.next;
    const lines = [];
    if (!home || !school) lines.push(el("p", { class: "warn" }, `Save your ${!home ? "Home" : "School"} so alerts know the trip.`));
    else if (!schedule) lines.push(el("p", { class: "warn" }, "Add your classes so alerts know when you need to be there."));
    else if (!n) lines.push(el("p", {}, "No classes in the next 7 days. Alerts start again on their own."));
    else {
      lines.push(el("p", {}, n.done ? "Sent for " : "Next: ", el("b", {}, n.title), `, ${fmtWhen(n.start)}.`,
        n.leave_at && !n.done ? ` Leave around ${fmtTime(n.leave_at)} for the ${n.route}.` : ""));
      lines.push(n.problem
        ? el("p", { class: "warn" }, n.problem)
        : el("p", { class: "muted small" }, "Live buses are checked from 3 hours before. Alerts cover the trip from Home to your first class of the day."));
    }
    const fix = !home ? button("Save Home", () => ctx.openPlace("from"), "btn-primary")
      : !school ? button("Save School", () => ctx.openPlace("to"), "btn-primary") : null;
    return show("On", lines, [fix, button(schedule ? "Edit classes" : "Add classes", openClasses, fix || schedule ? "btn-ghost" : "btn-primary"),
      button("Send a test", sendTest), button("Turn off", turnOff)].filter(Boolean));
  }

  const step = (done, label, action) => el("li", { class: done ? "done" : "" },
    el("span", { class: "tick", "aria-hidden": "true" }, done ? "✓" : ""),
    el("span", {}, label, done && el("span", { class: "sr-only" }, " (done)")), !done && action);
  const steps = el("ol", { class: "alert-steps" },
    step(home, "Save your Home", el("button", { class: "link-btn", onclick: () => ctx.openPlace("from") }, "Choose")),
    step(school, "Save your School", el("button", { class: "link-btn", onclick: () => ctx.openPlace("to") }, "Choose")),
    step(schedule, "Add your classes", el("button", { class: "link-btn", onclick: openClasses }, "Add")));
  const body = [el("p", {}, pitch)];
  if (!(home && school && schedule)) body.push(steps);

  if (isIos() && !installed()) {
    body.push(el("p", { class: "warn" }, "On iPhone and iPad, first install the app: tap Share, then Add to Home Screen, and open it from there."));
    return show("Off", body, schedule ? [button("Edit classes", openClasses)] : []);
  }
  if (!supported()) {
    body.push(el("p", { class: "warn" }, "This browser can't receive notifications in the background. Try Chrome, Edge, Firefox or Safari."));
    return show("Off", body, []);
  }
  if (Notification.permission === "denied") {
    body.push(el("p", { class: "warn" }, "Notifications are blocked for this site. Allow them in your browser's site settings, then reload."));
    return show("Off", body, []);
  }
  const on = button(busy ? "Turning on…" : "Turn on alerts", turnOn, "btn-primary");
  on.disabled = busy || !(home && school && schedule);
  show("Off", body, [on, schedule && button("Edit classes", openClasses)].filter(Boolean));
}

/* ---------- Weekly classes ---------- */

function openClasses() {
  renderClasses();
  $("classes-dialog").showModal();
}

function renderClasses() {
  const when = (c) => `${c.days.map((d) => DAYS[d]).join(", ")} · ${fmtClock(c.start)}–${fmtClock(c.end)}${c.until ? ` · until ${c.until}` : ""}`;
  $("classes-list").replaceChildren(...classes.map((c) => el("li", {},
    el("span", {}, el("b", {}, c.title), el("span", { class: "sub" }, when(c))),
    el("button", { type: "button", class: "link-btn", "aria-label": `Remove ${c.title}`, onclick: () => removeClass(c.id) }, "Remove"))));
}

function fmtClock(hhmm) {
  const [h, m] = hhmm.split(":").map(Number);
  return fmtTime(new Date(2000, 0, 1, h, m));
}

async function addClass(e) {
  e.preventDefault();
  const days = [...document.querySelectorAll('input[name="class-day"]:checked')].map((i) => Number(i.value));
  const body = {
    title: $("class-title").value.trim(), days, start: $("class-start").value, end: $("class-end").value,
    until: $("class-until").value || null,
  };
  const problem = !body.title ? "Give the class a name." : !days.length ? "Pick at least one day."
    : !body.start || !body.end ? "Add a start and end time." : body.end <= body.start ? "The class must end after it starts." : "";
  $("class-error").textContent = problem;
  if (problem) return;
  $("class-add").disabled = true;
  try {
    classes.push(await api.addClass(body));
    classes.sort((a, b) => a.start.localeCompare(b.start));
    $("class-title").value = ""; // keep the days and times: the next class is often similar
    $("class-title").focus();
    renderClasses();
    changed();
  } catch (err) {
    $("class-error").textContent = err.message;
  } finally {
    $("class-add").disabled = false;
  }
}

async function removeClass(id) {
  try {
    await api.removeClass(id);
    classes = classes.filter((c) => c.id !== id);
    renderClasses();
    changed();
  } catch (err) {
    toast(err.message);
  }
}

function changed() {
  ctx.onScheduleChange();
  refreshAlerts();
}
