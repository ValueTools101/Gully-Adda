// Offline banner + service worker registration. No tracking, no third parties.
(function () {
  var banner = document.getElementById("offline");
  function update() { if (banner) banner.hidden = navigator.onLine; }
  window.addEventListener("online", update);
  window.addEventListener("offline", update);
  update();
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {});
  }
  document.querySelectorAll("form.logout").forEach(function (f) {
    f.addEventListener("submit", function () {
      if (window.caches) caches.keys().then(function (ks) { ks.forEach(function (k) { caches.delete(k); }); });
    });
  });
})();
