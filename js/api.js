// Thin client for the FastAPI backend. In demo mode the same calls go to the
// /demo endpoints (real planner, simulated buses) and need no sign-in.

const params = new URLSearchParams(location.search);
const LOCAL = ["localhost", "127.0.0.1"].includes(location.hostname);

export const API_BASE =
  params.get("api") || (LOCAL ? "http://localhost:8000" : "https://transit-optimizer-ai-backend.onrender.com");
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
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Can't reach the server. If it was asleep, it should wake within a minute.");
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
  chat: (body) => request("POST", "/chat", body),
  syncCalendar: (accessToken) => request("POST", "/sync-calendar", { access_token: accessToken }),
  planDay: (body) => request("POST", demo() ? "/demo/plan/day" : "/plan/day", body),
  feeds: () => request("GET", "/calendar/feeds"),
  addFeed: (url) => request("POST", "/calendar/feeds", { url }),
  removeFeed: (id) => request("DELETE", `/calendar/feeds/${id}`),
  feedEvents: () => request("GET", "/calendar/events"),
  parseIcs: (ics) => request("POST", "/calendar/parse", { ics, tz: Intl.DateTimeFormat().resolvedOptions().timeZone }),
};
