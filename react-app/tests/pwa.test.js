// PWA client: invite-link bootstrap (pwaBootstrap.js) and phone detection / worker registration (pwa.js).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { consumeBetaFragment } from '../src/lib/pwaBootstrap.js';
import { deviceClasses, initPwa, isStandalone, platformOf, readFlag } from '../src/lib/pwa.js';

const UA = {
  win: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
  cros: 'Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
  linux: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
  mac: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15',
  iphone: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1',
  ipad: 'Mozilla/5.0 (iPad; CPU OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1',
  android: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36',
  androidTab: 'Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
};

const env = (userAgent, platform, maxTouchPoints = 0, mobile) => ({
  userAgent,
  platform,
  maxTouchPoints,
  userAgentData: mobile === undefined ? undefined : { mobile },
});

const ENVS = {
  windowsMouse: env(UA.win, 'Win32', 0, false),
  windowsTouchLaptop: env(UA.win, 'Win32', 10, false),
  windowsAllInOne: env(UA.win, 'Win32', 10),
  chromebookTouch: env(UA.cros, 'Linux x86_64', 10, false),
  linuxTouch: env(UA.linux, 'Linux x86_64', 10),
  macos: env(UA.mac, 'MacIntel', 0),
  iphone: env(UA.iphone, 'iPhone', 5),
  ipad: env(UA.ipad, 'iPad', 5),
  ipadDesktopMode: env(UA.mac, 'MacIntel', 5),
  androidChrome: env(UA.android, 'Linux armv8l', 5, true),
  androidTablet: env(UA.androidTab, 'Linux armv8l', 5, false),
};

test('detection table: only phones and tablets get classes, never desktops', () => {
  const rows = [
    ['windowsMouse', false, []],
    ['windowsTouchLaptop', false, []],
    ['windowsAllInOne', false, []],
    ['chromebookTouch', false, []],
    ['linuxTouch', false, []],
    ['macos', false, []],
    ['windowsMouse', true, []], // installed desktop window
    ['iphone', false, ['is-mobile', 'is-ios']],
    ['ipad', false, ['is-mobile', 'is-ios']],
    ['ipadDesktopMode', false, ['is-mobile', 'is-ios']],
    ['iphone', true, ['is-pwa', 'is-ios']],
    ['androidChrome', false, ['is-mobile', 'is-android']],
    ['androidTablet', false, ['is-mobile', 'is-android']],
    ['androidChrome', true, ['is-pwa', 'is-android']],
  ];
  for (const [name, standalone, expected] of rows) {
    assert.deepEqual(deviceClasses(ENVS[name], standalone), expected, `${name} standalone=${standalone}`);
  }
  assert.equal(platformOf(ENVS.ipadDesktopMode), 'ios');
  assert.equal(platformOf(ENVS.windowsTouchLaptop), null);
});

test('isStandalone reads display-mode or navigator.standalone, false without matchMedia', () => {
  const mm = (matches) => () => ({ matches });
  assert.equal(isStandalone({ matchMedia: mm(true), navigator: {} }), true);
  assert.equal(isStandalone({ matchMedia: mm(false), navigator: { standalone: true } }), true);
  assert.equal(isStandalone({ matchMedia: mm(false), navigator: {} }), false);
  assert.equal(isStandalone({ navigator: {} }), false);
});

function docWith(flag) {
  const meta = flag === undefined ? '' : `<meta name="vasco-pwa" content="${flag}">`;
  return new JSDOM(`<!DOCTYPE html><html><head>${meta}</head><body></body></html>`, { url: 'https://vasco.example/' })
    .window.document;
}

test('readFlag', () => {
  assert.equal(readFlag(docWith('on')), 'on');
  assert.equal(readFlag(docWith('off')), 'off');
  assert.equal(readFlag(docWith(undefined)), 'off');
});

function fakeWin({ envName = 'iphone', standalone = false, href = 'https://vasco.example/', registrations = [], serviceWorker = true, registerImpl } = {}) {
  const location = new URL(href);
  const sw = {
    register: (...args) => { sw.registerCalls.push(args); return registerImpl ? registerImpl(...args) : Promise.resolve({}); },
    registerCalls: [],
    getRegistrations: async () => registrations,
  };
  const navigator = { ...ENVS[envName], standalone: standalone || undefined };
  if (serviceWorker) navigator.serviceWorker = sw;
  return { navigator, location, matchMedia: () => ({ matches: false }), sw };
}

const registration = (scriptURL) => {
  const r = { active: { scriptURL }, unregistered: false, unregister: async () => { r.unregistered = true; return true; } };
  return r;
};

const classesOf = (doc) => [...doc.documentElement.classList];

test('initPwa_flag_off_unregisters', async () => {
  const ours = registration('https://vasco.example/sw.js');
  const other = registration('https://vasco.example/other.js');
  const win = fakeWin({ registrations: [ours, other] });
  const doc = docWith('off');
  const result = await initPwa({ win, doc, prod: true });
  assert.equal(result.flag, 'off');
  assert.deepEqual(classesOf(doc), []);
  assert.equal(ours.unregistered, true);
  assert.equal(other.unregistered, false);
  assert.equal(win.sw.registerCalls.length, 0);
});

test('initPwa_desktop_on_never_registers', async () => {
  const win = fakeWin({ envName: 'windowsTouchLaptop' });
  const doc = docWith('on');
  const result = await initPwa({ win, doc, prod: true });
  assert.deepEqual(classesOf(doc), []);
  assert.equal(result.registered, false);
  assert.equal(win.sw.registerCalls.length, 0);
});

test('initPwa_phone_registers_in_prod_over_https_only', async () => {
  const prodWin = fakeWin();
  const prodDoc = docWith('on');
  const prod = await initPwa({ win: prodWin, doc: prodDoc, prod: true });
  assert.deepEqual(prodWin.sw.registerCalls, [['/sw.js', { scope: '/' }]]);
  assert.equal(prod.registered, true);
  assert.deepEqual(classesOf(prodDoc), ['is-mobile', 'is-ios']);

  const devWin = fakeWin();
  await initPwa({ win: devWin, doc: docWith('on'), prod: false });
  assert.equal(devWin.sw.registerCalls.length, 0);

  for (const href of ['http://127.0.0.1:8000/', 'http://localhost:8000/']) {
    const origin = new URL(href).origin;
    const leftover = registration(`${origin}/sw.js`);
    const win = fakeWin({ href, registrations: [leftover] });
    const doc = docWith('on');
    const result = await initPwa({ win, doc, prod: true });
    assert.equal(win.sw.registerCalls.length, 0, href);
    assert.equal(result.registered, false, href);
    assert.deepEqual(classesOf(doc), ['is-mobile', 'is-ios'], href);
    assert.equal(leftover.unregistered, true, href);
  }
});

test('initPwa_register_failure_is_not_thrown', async () => {
  const win = fakeWin({ registerImpl: () => Promise.reject(new Error('blocked')) });
  const warn = console.warn;
  const warned = [];
  console.warn = (...a) => warned.push(a);
  try {
    const result = await initPwa({ win, doc: docWith('on'), prod: true });
    assert.equal(result.registered, false);
    assert.equal(warned.length, 1);
  } finally {
    console.warn = warn;
  }
});

test('initPwa_without_service_worker', async () => {
  const win = fakeWin({ serviceWorker: false });
  const doc = docWith('on');
  const result = await initPwa({ win, doc, prod: true });
  assert.deepEqual(classesOf(doc), ['is-mobile', 'is-ios']);
  assert.equal(result.registered, false);
});

// --- invite-link bootstrap ---------------------------------------------------------------------

function bootWin(hash, response = { ok: true }) {
  const order = [];
  const location = {
    pathname: '/',
    search: '?a=1',
    hash,
    reloads: 0,
    reload() { order.push('reload'); this.reloads += 1; },
  };
  const history = {
    calls: [],
    replaceState(...args) { order.push('replaceState'); this.calls.push(args); location.hash = ''; },
  };
  const fetchCalls = [];
  const fetchImpl = async (url, opts) => {
    order.push('fetch');
    fetchCalls.push({ url, opts, body: JSON.parse(opts.body), hashAtCall: location.hash });
    if (response instanceof Error) throw response;
    return response;
  };
  return { win: { location, history }, fetchImpl, fetchCalls, order };
}

test('bootstrap: an installed app that is already on drops its install token without posting', async () => {
  const b = bootWin('#pwa-install=a.b.c');
  b.win.document = docWith('on');
  const result = await consumeBetaFragment({ win: b.win, fetchImpl: b.fetchImpl });
  assert.equal(result, 'none');
  assert.equal(b.win.history.calls.length, 1, 'the token still leaves the address bar');
  assert.equal(b.fetchCalls.length, 0);
  assert.equal(b.win.location.reloads, 0);

  const first = bootWin('#pwa-install=a.b.c');
  first.win.document = docWith('off');
  assert.equal(await consumeBetaFragment({ win: first.win, fetchImpl: first.fetchImpl }), 'accepted');
  assert.deepEqual(first.fetchCalls[0].body, { install: 'a.b.c' });
});

test('bootstrap: beta code is posted after the hash is removed, then the page reloads', async () => {
  const b = bootWin('#pwa-beta=CODE');
  const result = await consumeBetaFragment({ win: b.win, fetchImpl: b.fetchImpl });
  assert.equal(result, 'accepted');
  assert.deepEqual(b.order, ['replaceState', 'fetch', 'reload']);
  assert.deepEqual(b.win.history.calls[0], [null, '', '/?a=1']);
  assert.ok(!b.win.history.calls[0][2].includes('#'));
  assert.equal(b.fetchCalls[0].url, '/api/pwa/beta');
  assert.equal(b.fetchCalls[0].opts.method, 'POST');
  assert.equal(b.fetchCalls[0].opts.credentials, 'same-origin');
  assert.deepEqual(b.fetchCalls[0].body, { code: 'CODE' });
  assert.equal(b.fetchCalls[0].hashAtCall, '');
});

test('bootstrap: off and install payloads', async () => {
  const off = bootWin('#pwa-beta=off');
  await consumeBetaFragment({ win: off.win, fetchImpl: off.fetchImpl });
  assert.deepEqual(off.fetchCalls[0].body, { off: true });

  const inst = bootWin('#pwa-install=a.b.c');
  await consumeBetaFragment({ win: inst.win, fetchImpl: inst.fetchImpl });
  assert.deepEqual(inst.fetchCalls[0].body, { install: 'a.b.c' });
});

test('bootstrap: refused or failed requests are rejected without reload or throw', async () => {
  const bad = bootWin('#pwa-beta=WRONG', { ok: false, status: 400 });
  assert.equal(await consumeBetaFragment({ win: bad.win, fetchImpl: bad.fetchImpl }), 'rejected');
  assert.equal(bad.win.location.reloads, 0);

  const down = bootWin('#pwa-beta=CODE', new TypeError('network'));
  assert.equal(await consumeBetaFragment({ win: down.win, fetchImpl: down.fetchImpl }), 'rejected');
  assert.equal(down.win.location.reloads, 0);
});

test('bootstrap: unrelated or empty fragments', async () => {
  const top = bootWin('#top');
  assert.equal(await consumeBetaFragment({ win: top.win, fetchImpl: top.fetchImpl }), 'none');
  assert.equal(top.win.history.calls.length, 0);
  assert.equal(top.fetchCalls.length, 0);

  const empty = bootWin('#pwa-beta=');
  assert.equal(await consumeBetaFragment({ win: empty.win, fetchImpl: empty.fetchImpl }), 'rejected');
  assert.equal(empty.win.history.calls.length, 1);
  assert.equal(empty.fetchCalls.length, 0);

  const none = bootWin('');
  assert.equal(await consumeBetaFragment({ win: none.win, fetchImpl: none.fetchImpl }), 'none');
  assert.equal(none.win.history.calls.length, 0);
});

test('bootstrap: malformed escapes are rejected, never thrown', async () => {
  for (const hash of ['#pwa-beta=%E0%A4%A', '#pwa-install=%ZZ']) {
    const b = bootWin(hash);
    const result = await consumeBetaFragment({ win: b.win, fetchImpl: b.fetchImpl });
    assert.equal(result, 'rejected', hash);
    assert.equal(b.win.history.calls.length, 1, hash);
    assert.equal(b.fetchCalls.length, 0, hash);
    assert.equal(b.win.location.reloads, 0, hash);
  }
});
