// Small, pure formatting helpers. Times come from the API as ISO 8601 and are
// shown in the device's local time zone.

const timeFmt = new Intl.DateTimeFormat([], { hour: "numeric", minute: "2-digit" });

export const toDate = (iso) => (iso instanceof Date ? iso : new Date(iso));
export const fmtTime = (iso) => (iso ? timeFmt.format(toDate(iso)) : "--");

const dayFmt = new Intl.DateTimeFormat([], { weekday: "long" });
/** "Tomorrow" / "Wednesday" for a time on another day, "" for today. */
export function dayWord(iso) {
  const d = toDate(iso), now = new Date();
  const days = Math.round((new Date(d.toDateString()) - new Date(now.toDateString())) / 864e5);
  if (days === 0) return "";
  if (days === 1) return "Tomorrow";
  return dayFmt.format(d);
}
/** "8:12 AM", or "Tomorrow 8:12 AM" when it isn't today. */
export const fmtWhen = (iso) => (iso ? [dayWord(iso), fmtTime(iso)].filter(Boolean).join(" ") : "--");

export function minutesUntil(iso, now = Date.now()) {
  return (toDate(iso).getTime() - now) / 60000;
}

/** "6 min", "1 h 05 min". Rounds to whole minutes. */
export function fmtDuration(min) {
  const m = Math.max(0, Math.round(min));
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  return `${h} h ${String(m % 60).padStart(2, "0")} min`;
}

export function fmtDistance(m) {
  return m < 1000 ? `${Math.round(m / 10) * 10} m` : `${(m / 1000).toFixed(1)} km`;
}

export const STATUS_TEXT = {
  comfortable: "On time",
  tight: "Cutting it close",
  late: "Will be late",
  missed: "Gone",
  free: "Next bus",
};

/** Escape-free element builder: text is always set as text, never HTML. */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "style") node.style.cssText = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

export function toast(message, ms = 4000) {
  const box = document.getElementById("toasts");
  const t = el("div", { class: "toast", role: "status" }, message);
  box.append(t);
  setTimeout(() => t.remove(), ms);
}
