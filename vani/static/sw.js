/* Vani phone service worker.
   It stores nothing: every page, script and API answer comes from the server, so neither
   call data nor the phone itself can be out of date. It exists for two things: showing
   incoming-call notifications (Android needs a worker for that), and a clear page when the
   phone is opened while the server cannot be reached. */
"use strict";

self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    // Remove anything an earlier version may have stored.
    for (const name of await caches.keys()) await caches.delete(name);
    await self.clients.claim();
  })());
});

const OFFLINE = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="5">
<title>Phone not connected</title></head>
<body style="font:18px/1.5 system-ui,sans-serif;max-width:34em;margin:12vh auto;padding:0 20px;color:#17212b;background:#fff">
<h1 style="font-size:24px">The phone cannot reach the server</h1>
<p><strong>Calls will not ring on this computer.</strong> Use the desk phone and tell your supervisor.</p>
<p lang="ne">सर्भरसँग सम्पर्क हुन सकेन। यस कम्प्युटरमा कल आउने छैन। डेस्क फोन प्रयोग गर्नुहोस् र सुपरभाइजरलाई जानकारी दिनुहोस्।</p>
<p>Trying again every 5 seconds.</p></body></html>`;

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  // Everything else is left to the browser untouched.
  if (event.request.mode !== "navigate" || url.origin !== self.location.origin) return;
  if (url.pathname !== "/phone" && url.pathname !== "/phone/") return;
  event.respondWith(fetch(event.request).catch(() => new Response(OFFLINE, {
    status: 503,
    headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
  })));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const phone = open.find((c) => /^\/phone\/?$/.test(new URL(c.url).pathname));
    // Focus only. Navigating the phone page would cut off a call.
    if (phone) return phone.focus();
    return self.clients.openWindow("/phone");
  })());
});
