const GITHUB_PASSED_CARS_URL =
  "https://raw.githubusercontent.com/michaquu/ai-lot-hunter/main/passed_cars.json";

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

// True Background Web Push handler (works even when the PWA/browser is completely closed!)
self.addEventListener("push", (event) => {
  let payload = {
    title: "🚨 Nowe auto (PASS) — AI Lot Hunter",
    body: "GitHub Actions znalazł nowe auto spełniające kryteria!",
    url: "/",
    bidCarsUrl: "",
    image: "",
    tag: "lot-hunter-push",
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      payload = { ...payload, ...parsed };
    } catch {
      payload.body = event.data.text() || payload.body;
    }
  }

  const options = {
    body: payload.body,
    icon: "/icon.svg",
    badge: "/icon.svg",
    tag: payload.tag || `car-${Date.now()}`,
    renotify: true,
    vibrate: [200, 100, 200],
    data: {
      url: payload.url || "/",
      bidCarsUrl: payload.bidCarsUrl || "",
    },
    actions: [
      { action: "open", title: "Otwórz w aplikacji" },
      ...(payload.bidCarsUrl ? [{ action: "bidcars", title: "Sprawdź w Bid.Cars" }] : []),
    ],
  };

  if (payload.image) {
    options.image = payload.image;
  }

  event.waitUntil(self.registration.showNotification(payload.title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const targetUrl =
    event.action === "bidcars" && data.bidCarsUrl
      ? data.bidCarsUrl
      : data.url || "/";

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      if (event.action !== "bidcars") {
        for (const client of clientList) {
          if ("focus" in client) {
            return client.focus();
          }
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});

// Background periodic sync when supported by browser/PWA
self.addEventListener("periodicsync", (event) => {
  if (event.tag === "check-new-cars") {
    event.waitUntil(checkNewCarsInBackground());
  }
});

async function checkNewCarsInBackground() {
  try {
    const res = await fetch(`${GITHUB_PASSED_CARS_URL}?t=${Date.now()}`, {
      cache: "no-store",
    });
    if (!res.ok) return;
    const cars = await res.json();
    if (!Array.isArray(cars) || cars.length === 0) return;

    const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of clients) {
      client.postMessage({ type: "NEW_CARS_FETCHED", cars });
    }
  } catch {
    // ignore offline errors
  }
}
