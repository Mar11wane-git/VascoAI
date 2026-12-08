/* Vasco service worker (PWA, phones only).
 * Caches the app's static files so it opens fast, and shows /static/offline.html when a page cannot
 * load. It never touches /api/*, never caches a page (HTML), and never stores an error response.
 * BUILD_ID is replaced at build time (vite.config.js, stampServiceWorker) so each deploy gets a new cache.
 * Emergency: copy sw-killswitch.js over this file, build, deploy. */
const BUILD_ID = '__VASCO_BUILD_ID__';
const CACHE = 'vasco-static-' + BUILD_ID;
const OFFLINE_URL = '/static/offline.html';
const PRECACHE = [
  '/static/offline.html',
  '/static/favicon.svg',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/apple-touch-icon.png',
];
const FONT_HOSTS = ['fonts.googleapis.com', 'fonts.gstatic.com'];
const SWR_EXACT = ['/static/offline.html', '/static/favicon.svg'];

function routeFor(request, origin) {
  if ((request.method || 'GET') !== 'GET') return 'none';
  let url;
  try {
    url = new URL(request.url, origin);
  } catch (_) {
    return 'none';
  }
  if (url.origin === origin) {
    const p = url.pathname;
    if (p.startsWith('/api/') || p === '/sw.js' || p === '/manifest.webmanifest') return 'none';
    if (request.mode === 'navigate') return 'navigate';
    if (p.startsWith('/static/assets/')) return 'cache-first';
    if (p.startsWith('/static/icons/') || SWR_EXACT.includes(p)) return 'swr';
    return 'none';
  }
  if (FONT_HOSTS.includes(url.hostname)) return 'swr';
  return 'none';
}
self.vascoRouteFor = routeFor;

async function store(request, response) {
  if (!response || !response.ok) return;
  const cache = await caches.open(CACHE);
  await cache.put(request, response);
}

async function navigate(request) {
  try {
    return await fetch(request);
  } catch (err) {
    // Vasco's own cache only: never a page another app on this origin may have stored under the same URL.
    const offline = await (await caches.open(CACHE)).match(OFFLINE_URL);
    if (offline) return offline;
    throw err;
  }
}

async function cacheFirst(event) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(event.request);
  if (cached) return cached;
  const response = await fetch(event.request);
  if (response.ok) event.waitUntil(store(event.request, response.clone()));
  return response;
}

async function staleWhileRevalidate(event) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(event.request);
  const network = fetch(event.request).then((response) => {
    if (response.ok) return store(event.request, response.clone()).then(() => response);
    return response;
  });
  if (cached) {
    event.waitUntil(network.catch(() => undefined));
    return cached;
  }
  return network;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(PRECACHE))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(
        names.filter((n) => n.startsWith('vasco-') && n !== CACHE).map((n) => caches.delete(n)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const route = routeFor(event.request, self.location.origin);
  if (route === 'none') return;
  if (route === 'navigate') event.respondWith(navigate(event.request));
  else if (route === 'cache-first') event.respondWith(cacheFirst(event));
  else event.respondWith(staleWhileRevalidate(event));
});
