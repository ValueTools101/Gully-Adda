// Keeps the last copy of each page you opened, for use when offline.
// Pages: network first, cached copy if the network fails. Static files: cache first.
const VERSION = "v1";
const STATIC = "static-" + VERSION, PAGES = "pages-" + VERSION;
const PRECACHE = ["/static/style.css", "/static/app.js", "/static/icon.svg"];
const NEVER = ["/login", "/logout", "/api/", "/data/", "/sw.js"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(STATIC).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(
    ks.filter((k) => k !== STATIC && k !== PAGES).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (NEVER.some((p) => url.pathname.startsWith(p))) return;
  if (url.pathname.startsWith("/static/")) {
    e.respondWith(caches.match(req).then((hit) => hit || fetch(req).then((res) => {
      const copy = res.clone(); caches.open(STATIC).then((c) => c.put(req, copy)); return res;
    })));
    return;
  }
  if (req.mode === "navigate") {
    e.respondWith(fetch(req).then((res) => {
      if (res.ok && !res.redirected) { const copy = res.clone(); caches.open(PAGES).then((c) => c.put(req, copy)); }
      return res;
    }).catch(() => caches.match(req).then((hit) => hit || new Response(
      "<!doctype html><meta name=viewport content='width=device-width'><p style='font:16px system-ui;padding:20px'>" +
      "You're offline and this page wasn't saved on this device yet. Open it once while online.</p>",
      { headers: { "Content-Type": "text/html" } }))));
  }
});
