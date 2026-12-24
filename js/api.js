// Thin client for the FastAPI backend. In demo mode the same calls go to the
// /demo endpoints (real planner, no account) and need no sign-in.

const params = new URLSearchParams(location.search);
const LOCAL = ["localhost", "127.0.0.1"].includes(location.hostname);

// Where the API lives: ?api= for testing, then <meta name="api-base"> in index.html,
// then localhost during development.
const META = document.querySelector('meta[name="api-base"]')?.content;
export const API_BASE = params.get("api") || (LOCAL ? "http://localhost:8000" : META);
export const GOOGLE_CLIENT_ID = "587589370747-hhhn90kv03r8vno3hkn2olcobaahi5an.apps.googleusercontent.com";

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export const session = {
  token: sessionStorage.getItem("sessionToken"),
  demo: sessionStorage.getItem("demo") === "1",
  setToken(t) {
    this.token = t;
    this.demo = false;
    sessionStorage.setItem("sessionToken", t);
    sessionStorage.removeItem("demo");
  },
  startDemo() {
    this.demo = true;
    sessionStorage.setItem("demo", "1");
  },
  clear() {
    this.token = null;
    this.demo = false;
    sessionStorage.removeItem("sessionToken");
    sessionStorage.removeItem("demo");
  },
};

async function request(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  if (session.token && !session.demo) headers.Authorization = `Bearer ${session.token}`;
  let res;
  // Free hosting sleeps when idle and the first request can take ~30-60 s.
  // Tell the UI when a request is slow, so it can explain instead of looking frozen.
  let wasSlow = false;
  const slow = setTimeout(() => {
    wasSlow = true;
    window.dispatchEvent(new CustomEvent("api-slow", { detail: true }));
  }, 4000);
  const ctrl = new AbortController();
  const limit = setTimeout(() => ctrl.abort(), 75000);
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: ctrl.signal,
    });
  } catch {
    throw new ApiError(0, navigator.onLine
      ? "Can't reach the server. If it was asleep, it should wake within a minute: try again."
      : "You're offline.");
  } finally {
    clearTimeout(slow);
    clearTimeout(limit);
    if (wasSlow) window.dispatchEvent(new CustomEvent("api-slow", { detail: false }));
  }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !session.demo) {
    session.clear();
    window.dispatchEvent(new Event("signedout"));
  }
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "Something went wrong.";
    throw new ApiError(res.status, detail);
  }
  return data;
}

const demo = () => session.demo;

/** Fire-and-forget ping so a sleeping server starts waking while the user reads the landing page. */
export function warmUp() {
  fetch(`${API_BASE}/health`, { mode: "cors" }).catch(() => {});
}

export const api = {
  login: (credential) => request("POST", "/login", { credential }),
  me: () => request("GET", "/me"),
  demoPlaces: () => request("GET", "/demo/places"),
  savePlace: (kind, place) => request("PUT", `/places/${encodeURIComponent(kind)}`, place),
  savePrefs: (prefs) => request("PUT", "/preferences", prefs),
  geocode: (q) => request("GET", `/geocode?q=${encodeURIComponent(q)}`),
  nearbyStops: (lat, lon) =>
    request("GET", `${demo() ? "/demo" : ""}/stops/nearby?lat=${lat}&lon=${lon}`),
  plan: (body) => request("POST", demo() ? "/demo/plan" : "/plan", body),
  routes: (body) => request("POST", demo() ? "/demo/routes" : "/routes", body),
  chat: (body) => request("POST", "/chat", body),
  syncCalendar: (accessToken) => request("POST", "/sync-calendar", { access_token: accessToken }),
  planDay: (body) => request("POST", demo() ? "/demo/plan/day" : "/plan/day", body),
  feeds: () => request("GET", "/calendar/feeds"),
  addFeed: (url) => request("POST", "/calendar/feeds", { url }),
  removeFeed: (id) => request("DELETE", `/calendar/feeds/${id}`),
  features: () => request("GET", "/features"),
  alerts: () => request("GET", "/alerts"),
  classes: () => request("GET", "/classes"),
  addClass: (body) => request("POST", "/classes", body),
  removeClass: (id) => request("DELETE", `/classes/${id}`),
  pushSubscribe: (body) => request("POST", "/push/subscribe", body),
  pushUnsubscribe: (endpoint) => request("POST", "/push/unsubscribe", { endpoint }),
  setReminder: (body) => request("POST", "/reminders", body),
  cancelReminder: (endpoint) => request("POST", "/reminders/cancel", { endpoint }),
  pushTest: () => request("POST", "/push/test"),
  feedEvents: () => request("GET", "/calendar/events"),
  parseIcs: (ics) => request("POST", "/calendar/parse", { ics, tz: Intl.DateTimeFormat().resolvedOptions().timeZone }),
};
