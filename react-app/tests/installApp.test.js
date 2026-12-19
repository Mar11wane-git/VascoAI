// « Télécharger l'app »: which install flow a visitor gets, the one-time banner, Chrome's saved prompt.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import {
  BANNER_KEY,
  currentInstallTarget,
  dismissBanner,
  installTarget,
  qrUrl,
  shouldShowBanner,
} from '../src/lib/installApp.js';

const UA = {
  win: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
  cros: 'Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36',
  mac: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15',
  iphone: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1',
  iphoneChrome: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/124.0.6367.111 Mobile/15E148 Safari/604.1',
  iphoneFirefox: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) FxiOS/125.0 Mobile/15E148 Safari/605.1.15',
  iphoneEdge: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 EdgiOS/124.2478.71 Mobile/15E148 Safari/605.1.15',
  iphoneFacebook: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/460.0.0.36.106;FBBV/577777777]',
  iphoneInstagram: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Instagram 330.0.3.31.104 (iPhone14,5; iOS 17_4; fr_FR; fr; scale=3.00; 1170x2532; 600000000)',
  iphoneGoogleApp: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) GSA/312.0.623188107 Mobile/15E148 Safari/604.1',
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
  chromebookTouch: env(UA.cros, 'Linux x86_64', 10, false),
  macos: env(UA.mac, 'MacIntel', 0),
  iphone: env(UA.iphone, 'iPhone', 5),
  ipadDesktopMode: env(UA.mac, 'MacIntel', 5),
  androidChrome: env(UA.android, 'Linux armv8l', 5, true),
  androidTablet: env(UA.androidTab, 'Linux armv8l', 5, false),
};

const target = (e, { flag = 'on', standalone = false } = {}) => installTarget({ flag, env: e, standalone });

function memoryStorage() {
  const data = new Map();
  return {
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => data.set(k, String(v)),
  };
}

test('flag off → none on every platform', () => {
  for (const e of [ENVS.iphone, ENVS.androidChrome, ENVS.windowsMouse]) assert.equal(target(e, { flag: 'off' }), 'none');
});

test('installed app → none', () => {
  assert.equal(target(ENVS.iphone, { standalone: true }), 'none');
  assert.equal(target(ENVS.androidChrome, { standalone: true }), 'none');
  assert.equal(target(ENVS.windowsMouse, { standalone: true }), 'none');
});

test('iPhone Safari and iPad desktop mode → ios-safari', () => {
  assert.equal(target(ENVS.iphone), 'ios-safari');
  assert.equal(target(ENVS.ipadDesktopMode), 'ios-safari');
});

test('iOS Chrome / Firefox / Edge and in-app browsers → ios-other', () => {
  for (const ua of ['iphoneChrome', 'iphoneFirefox', 'iphoneEdge', 'iphoneFacebook', 'iphoneInstagram', 'iphoneGoogleApp']) {
    assert.equal(target(env(UA[ua], 'iPhone', 5)), 'ios-other', ua);
  }
});

test('Android phone and tablet → android', () => {
  assert.equal(target(ENVS.androidChrome), 'android');
  assert.equal(target(ENVS.androidTablet), 'android');
});

test('Windows, touch laptop, Mac, Chromebook → desktop', () => {
  for (const name of ['windowsMouse', 'windowsTouchLaptop', 'macos', 'chromebookTouch']) {
    assert.equal(target(ENVS[name]), 'desktop', name);
  }
});

test('banner: phones only, and not once dismissed', () => {
  const s = memoryStorage();
  assert.equal(shouldShowBanner('ios-safari', s), true);
  assert.equal(shouldShowBanner('ios-other', s), true);
  assert.equal(shouldShowBanner('android', s), true);
  assert.equal(shouldShowBanner('desktop', s), false);
  assert.equal(shouldShowBanner('none', s), false);
  dismissBanner(s);
  assert.equal(s.getItem(BANNER_KEY), '1');
  assert.equal(shouldShowBanner('android', s), false);
});

test('banner: a storage that throws → shown, dismiss does not throw and hides it for the session', () => {
  const bad = {
    getItem() { throw new Error('denied'); },
    setItem() { throw new Error('denied'); },
  };
  assert.equal(shouldShowBanner('ios-safari', bad), true);
  assert.doesNotThrow(() => dismissBanner(bad));
  assert.equal(shouldShowBanner('ios-safari', bad), false);
});

test('qrUrl is the bare origin, never a query string or a fragment', () => {
  assert.equal(qrUrl(new URL('https://vasco-omega.vercel.app/?source=pwa#pwa-install=1.a.b')), 'https://vasco-omega.vercel.app/');
  assert.equal(qrUrl(new URL('https://vasco-omega.vercel.app/chat?x=1#pwa-beta=secret')), 'https://vasco-omega.vercel.app/');
  assert.equal(qrUrl(new URL('http://127.0.0.1:8000/')), 'http://127.0.0.1:8000/');
});

test('currentInstallTarget reads the page and never throws', () => {
  const on = new JSDOM('<head><meta name="vasco-pwa" content="on"></head>', { url: 'https://vasco-omega.vercel.app/' });
  Object.defineProperty(on.window.navigator, 'userAgent', { value: UA.iphone });
  Object.defineProperty(on.window.navigator, 'platform', { value: 'iPhone' });
  on.window.matchMedia = () => ({ matches: false });
  assert.equal(currentInstallTarget(on.window, on.window.document), 'ios-safari');

  const off = new JSDOM('<head></head>', { url: 'https://vasco-omega.vercel.app/' });
  assert.equal(currentInstallTarget(off.window, off.window.document), 'none');

  const broken = new JSDOM('<head><meta name="vasco-pwa" content="on"></head>');
  broken.window.matchMedia = () => { throw new Error('boom'); };
  assert.doesNotThrow(() => currentInstallTarget(broken.window, broken.window.document));
  assert.doesNotThrow(() => currentInstallTarget(null, null));
  assert.equal(currentInstallTarget(null, null), 'none');
});
