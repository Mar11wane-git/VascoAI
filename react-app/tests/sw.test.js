// PWA service worker (public/sw.js) and its kill switch (sw-killswitch.js), run in a fake worker scope.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const ORIGIN = 'https://vasco.example';
const SW_SOURCE = fs.readFileSync(path.join(here, '..', 'public', 'sw.js'), 'utf8');
const KILL_SOURCE = fs.readFileSync(path.join(here, '..', 'sw-killswitch.js'), 'utf8');

function spy(impl = () => undefined) {
  const fn = (...args) => { fn.calls.push(args); return impl(...args); };
  fn.calls = [];
  return fn;
}

const keyOf = (req) => new URL(typeof req === 'string' ? req : req.url, ORIGIN).href;

function fakeCaches(initial = {}) {
  const store = new Map();
  const puts = [];
  const added = [];
  const deleted = [];
  const openCache = (name) => {
    if (!store.has(name)) store.set(name, new Map());
    const entries = store.get(name);
    return {
      match: async (req) => entries.get(keyOf(req)),
      put: async (req, res) => { puts.push({ cache: name, url: keyOf(req), res }); entries.set(keyOf(req), res); },
      addAll: async (urls) => { added.push(...urls); urls.forEach((u) => entries.set(keyOf(u), { ok: true, status: 200, url: u })); },
    };
  };
  for (const [name, entries] of Object.entries(initial)) {
    store.set(name, new Map(Object.entries(entries).map(([u, r]) => [keyOf(u), r])));
  }
  return {
    puts, added, deleted, store,
    api: {
      open: async (name) => openCache(name),
      keys: async () => [...store.keys()],
      delete: async (name) => { deleted.push(name); return store.delete(name); },
      match: async (req) => {
        for (const entries of store.values()) {
          const hit = entries.get(keyOf(req));
          if (hit) return hit;
        }
        return undefined;
      },
    },
  };
}

function loadWorker(source, { caches = fakeCaches(), fetchImpl = async () => ({ ok: true, status: 200 }), clients = [] } = {}) {
  const handlers = {};
  const fetchSpy = spy(fetchImpl);
  const self = {
    addEventListener: (type, fn) => { handlers[type] = fn; },
    skipWaiting: spy(async () => undefined),
    clients: {
      claim: spy(async () => undefined),
      matchAll: spy(async () => clients),
    },
    registration: { unregister: spy(async () => true) },
    location: { origin: ORIGIN },
  };
  const context = { self, caches: caches.api, fetch: fetchSpy, URL, Promise, console };
  vm.createContext(context);
  vm.runInContext(source, context);
  return { self, handlers, caches, fetchSpy, context };
}

function fire(handlers, type, request) {
  const event = {
    request,
    respondWith(p) { this.p = p; },
    waitUntil(p) { this.w = p; },
  };
  handlers[type](event);
  return event;
}

const req = (url, extra = {}) => ({ url: new URL(url, ORIGIN).href, method: 'GET', mode: 'cors', ...extra });

test('routeFor sends each request to the right strategy', () => {
  const { self } = loadWorker(SW_SOURCE);
  const routeFor = self.vascoRouteFor;
  const cases = [
    [req('/api/agent/stream'), 'none'],
    [req('/api/auth/google/callback?code=x&state=y', { mode: 'navigate' }), 'none'],
    [req('/static/assets/a.js', { method: 'POST' }), 'none'],
    [req('/static/assets/a.js', { method: 'HEAD' }), 'none'],
    [req('/sw.js'), 'none'],
    [req('/manifest.webmanifest'), 'none'],
    [req('/', { mode: 'navigate' }), 'navigate'],
    [req('/?source=pwa', { mode: 'navigate' }), 'navigate'],
    [req('/static/assets/index-abc.js'), 'cache-first'],
    [req('/static/icons/icon-192.png'), 'swr'],
    [req('https://fonts.gstatic.com/x.woff2'), 'swr'],
    [req('https://generativelanguage.googleapis.com/ws'), 'none'],
    [req('https://accounts.google.com/'), 'none'],
  ];
  for (const [request, expected] of cases) {
    assert.equal(routeFor(request, ORIGIN), expected, `${request.method} ${request.mode} ${request.url}`);
  }
});

test('none_does_not_respond', () => {
  const { handlers } = loadWorker(SW_SOURCE);
  const event = fire(handlers, 'fetch', req('/api/x'));
  assert.equal(event.p, undefined);
});

test('navigation_falls_back_to_offline_and_never_caches', async () => {
  const offline = { ok: true, status: 200, body: 'offline' };
  const foreign = { ok: true, status: 200, body: 'another app on this origin' };
  const current = vm.runInContext('CACHE', loadWorker(SW_SOURCE).context);
  // Another app's cache is listed first: the worker must still answer with Vasco's own copy.
  const caches = fakeCaches({ other: { '/static/offline.html': foreign }, [current]: { '/static/offline.html': offline } });
  const failing = loadWorker(SW_SOURCE, { caches, fetchImpl: async () => { throw new TypeError('offline'); } });
  const ev1 = fire(failing.handlers, 'fetch', req('/', { mode: 'navigate' }));
  assert.equal(await ev1.p, offline);

  // Only a foreign copy exists: it is never served; the network error goes to the browser.
  const onlyForeign = fakeCaches({ other: { '/static/offline.html': foreign } });
  const w = loadWorker(SW_SOURCE, { caches: onlyForeign, fetchImpl: async () => { throw new TypeError('offline'); } });
  const ev0 = fire(w.handlers, 'fetch', req('/', { mode: 'navigate' }));
  await assert.rejects(ev0.p, TypeError);

  const page = { ok: true, status: 200, body: 'page' };
  const online = loadWorker(SW_SOURCE, { caches, fetchImpl: async () => page });
  const ev2 = fire(online.handlers, 'fetch', req('/', { mode: 'navigate' }));
  assert.equal(await ev2.p, page);
  assert.ok(!caches.puts.some((p) => p.url === `${ORIGIN}/`), 'a navigation must never be cached');
});

test('cache_first_does_not_store_errors', async () => {
  const caches = fakeCaches();
  const notFound = { ok: false, status: 404 };
  const w1 = loadWorker(SW_SOURCE, { caches, fetchImpl: async () => notFound });
  const ev1 = fire(w1.handlers, 'fetch', req('/static/assets/index-abc.js'));
  assert.equal(await ev1.p, notFound);
  assert.equal(caches.puts.length, 0);

  const good = { ok: true, status: 200, clone() { return this; } };
  const w2 = loadWorker(SW_SOURCE, { caches, fetchImpl: async () => good });
  const ev2 = fire(w2.handlers, 'fetch', req('/static/assets/index-abc.js'));
  assert.equal(await ev2.p, good);
  await ev2.w;
  assert.equal(caches.puts.length, 1);

  const w3 = loadWorker(SW_SOURCE, { caches });
  const ev3 = fire(w3.handlers, 'fetch', req('/static/assets/index-abc.js'));
  assert.equal(await ev3.p, good);
  assert.equal(w3.fetchSpy.calls.length, 0);
});

test('swr serves the cached copy and refreshes it in the background', async () => {
  const old = { ok: true, status: 200, body: 'old' };
  const fresh = { ok: true, status: 200, body: 'fresh', clone() { return this; } };
  const w = loadWorker(SW_SOURCE);
  const name = vm.runInContext('CACHE', w.context);
  const caches = fakeCaches({ [name]: { '/static/icons/icon-192.png': old } });
  const w2 = loadWorker(SW_SOURCE, { caches, fetchImpl: async () => fresh });
  const ev = fire(w2.handlers, 'fetch', req('/static/icons/icon-192.png'));
  assert.equal(await ev.p, old);
  await ev.w;
  assert.equal(caches.puts.at(-1).res, fresh);

  const empty = fakeCaches();
  const w3 = loadWorker(SW_SOURCE, { caches: empty, fetchImpl: async () => fresh });
  const ev3 = fire(w3.handlers, 'fetch', req('/static/icons/icon-512.png'));
  assert.equal(await ev3.p, fresh);
});

test('activate_deletes_old_caches_only', async () => {
  const probe = loadWorker(SW_SOURCE);
  const current = vm.runInContext('CACHE', probe.context);
  const caches = fakeCaches({ 'vasco-static-old': {}, [current]: {}, other: {} });
  const w = loadWorker(SW_SOURCE, { caches });
  const ev = fire(w.handlers, 'activate');
  await ev.w;
  assert.deepEqual(caches.deleted, ['vasco-static-old']);
  assert.equal(w.self.clients.claim.calls.length, 1);
});

test('install_precaches_and_skips_waiting', async () => {
  const caches = fakeCaches();
  const w = loadWorker(SW_SOURCE, { caches });
  const ev = fire(w.handlers, 'install');
  await ev.w;
  assert.deepEqual(caches.added, [
    '/static/offline.html', '/static/favicon.svg', '/static/icons/icon-192.png',
    '/static/icons/icon-512.png', '/static/icons/apple-touch-icon.png',
  ]);
  assert.equal(w.self.skipWaiting.calls.length, 1);
});

test('killswitch_clears_only_vasco_caches', async () => {
  const caches = fakeCaches({ 'vasco-static-a': {}, 'vasco-static-b': {}, other: {} });
  const navigated = [];
  const clients = [
    { url: `${ORIGIN}/`, navigate: async (u) => navigated.push(u) },
    { url: `${ORIGIN}/?x=1`, navigate: async (u) => navigated.push(u) },
  ];
  const w = loadWorker(KILL_SOURCE, { caches, clients });
  assert.equal(w.handlers.fetch, undefined);
  const inst = fire(w.handlers, 'install');
  await inst.w;
  assert.equal(w.self.skipWaiting.calls.length, 1);
  const ev = fire(w.handlers, 'activate');
  await ev.w;
  assert.deepEqual(caches.deleted.sort(), ['vasco-static-a', 'vasco-static-b']);
  assert.ok(caches.store.has('other'), "another app's cache on the same origin is left alone");
  assert.equal(w.self.registration.unregister.calls.length, 1);
  assert.deepEqual(navigated, [`${ORIGIN}/`, `${ORIGIN}/?x=1`]);
});
