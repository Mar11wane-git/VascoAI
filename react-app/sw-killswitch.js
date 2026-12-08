/* Vasco service worker KILL SWITCH. Kept outside public/ so it is never deployed by accident.
 * To use: copy over public/sw.js, build, deploy.
 * Every phone that checks for an update then deletes all of Vasco's caches, unregisters the worker and
 * reloads its open pages, which then load straight from the network as a plain website. */
self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.map((n) => caches.delete(n))))
      .then(() => self.registration.unregister())
      .then(() => self.clients.matchAll({ type: 'window' }))
      .then((clients) => Promise.all(clients.map((client) => client.navigate(client.url)))),
  );
});
