// Service worker: offline app shell, leave alerts from the server, and notification clicks.
// API calls are never cached: stale bus times are worse than none.
const CACHE = "to-shell-v8";
const SHELL = ["./", "./index.html", "./styles.css", "./icon.svg", "./manifest.json",
  "./js/app.js", "./js/api.js", "./js/format.js", "./js/map.js", "./js/notify.js", "./js/alerts.js", "./js/answers.js",
  "./js/fx.js", "./js/theme.js", "./js/trip.js", "./js/itinerary.js", "./js/routes.js",
  "./icons/icon-192.png", "./icons/apple-touch-icon.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== self.location.origin) return;
  // Network first, so a deploy shows up at once; the cache covers offline.
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(e.request, copy));
        return res;
      })
      .catch(() => caches.match(e.request)),
  );
});

// A leave alert (see alerts.py). Every push must show a notification, or browsers revoke permission.
self.addEventListener("push", (e) => {
  let m = {};
  try {
    m = e.data.json();
  } catch { /* shown with the defaults below */ }
  e.waitUntil(self.registration.showNotification(m.title || "Check your trip", {
    body: m.body || "Open the app to see when to leave.",
    icon: "icons/icon-192.png",
    badge: "icons/icon-192.png",
    tag: m.tag || "leave",
    renotify: true,
    requireInteraction: m.kind === "go",
    vibrate: m.kind === "go" ? [200, 100, 200, 100, 200] : [150, 80, 150],
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(
    self.clients.matchAll({ type: "window" }).then((list) => {
      const open = list.find((c) => "focus" in c);
      return open ? open.focus() : self.clients.openWindow("./");
    }),
  );
});
