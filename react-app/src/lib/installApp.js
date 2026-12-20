// « Télécharger l'app »: which install flow a visitor gets, and the one-time install banner on phones.
// Everything follows the server flag (<meta name="vasco-pwa">): with it off, the target is always 'none'.

import { isStandalone, platformOf, readFlag } from './pwa.js';

export const BANNER_KEY = 'vasco_install_banner_dismissed';

// iOS browsers that are not Safari (Chrome, Firefox, Edge, Opera) and in-app views (Facebook, Instagram,
// the Google app, LINE, TikTok, Snapchat, LinkedIn): they get « open in Safari ». Real Safari (iPad desktop
// mode included) always has a `Safari/` token, which most in-app web views lack, so an unknown app's view
// also gets « open in Safari ».
const IOS_NOT_SAFARI = /CriOS|FxiOS|EdgiOS|OPiOS|FBAN|FBAV|Instagram|GSA\/|Line\/|musical_ly|BytedanceWebview|Snapchat|LinkedInApp/;
const SAFARI_TOKEN = /Safari\//;

/** 'none' | 'ios-safari' | 'ios-other' | 'android' | 'desktop' */
export function installTarget({ flag, env, standalone }) {
  if (flag !== 'on' || standalone) return 'none';
  const platform = platformOf(env || {});
  if (platform === 'ios') {
    const ua = env?.userAgent || '';
    return IOS_NOT_SAFARI.test(ua) || !SAFARI_TOKEN.test(ua) ? 'ios-other' : 'ios-safari';
  }
  if (platform === 'android') return 'android';
  return 'desktop';
}

/** Reads the flag, the device and the display mode of this page. Never throws: on any error → 'none'. */
export function currentInstallTarget(win = window, doc = document) {
  try {
    return installTarget({ flag: readFlag(doc), env: win.navigator || {}, standalone: isStandalone(win) });
  } catch (_) {
    return 'none';
  }
}

const PHONE_TARGETS = new Set(['ios-safari', 'ios-other', 'android']);
// When the storage refuses the write (Safari private mode, blocked storage), the banner still stays
// closed for the rest of this page's life.
let dismissedThisSession = false;

export function shouldShowBanner(target, storage) {
  if (!PHONE_TARGETS.has(target) || dismissedThisSession) return false;
  try {
    return storage?.getItem(BANNER_KEY) !== '1';
  } catch (_) {
    return true;
  }
}

export function dismissBanner(storage) {
  try {
    storage.setItem(BANNER_KEY, '1');
  } catch (_) {
    dismissedThisSession = true;
  }
}

/** The address the desktop QR code opens: the site's origin only, never a query string or a fragment. */
export function qrUrl(location) {
  return `${location.origin}/`;
}

// ------------------------------------------------------------------ Chrome's saved install prompt
// Chrome (Android) fires `beforeinstallprompt` once the site is installable. Kept here, it lets the
// « Télécharger l'app » entry install in one tap. An event can be prompted once, then it is dropped.

/** { available(), installed(), prompt() -> 'accepted' | 'dismissed' | 'unavailable', subscribe(cb) -> unsubscribe } */
export function createInstallPrompt(win) {
  let saved = null;
  let done = false;
  const listeners = new Set();
  const notify = () => listeners.forEach((cb) => {
    try {
      cb();
    } catch (_) {
      /* a listener's error must not stop the others */
    }
  });

  if (win && typeof win.addEventListener === 'function') {
    win.addEventListener('beforeinstallprompt', (event) => {
      event.preventDefault();
      saved = event;
      notify();
    });
    win.addEventListener('appinstalled', () => {
      saved = null;
      done = true;
      notify();
    });
  }

  return {
    available: () => saved !== null,
    installed: () => done,
    async prompt() {
      const event = saved;
      if (!event) return 'unavailable';
      saved = null;
      try {
        await event.prompt();
        const choice = await event.userChoice;
        return choice?.outcome === 'accepted' ? 'accepted' : 'dismissed';
      } catch (_) {
        return 'unavailable';
      } finally {
        notify();
      }
    },
    subscribe(cb) {
      listeners.add(cb);
      return () => listeners.delete(cb);
    },
  };
}

let singleton = null;

/** Called once at startup (main.jsx), before React mounts: Chrome may fire the event early. */
export function captureInstallPrompt(win = typeof window === 'undefined' ? null : window) {
  if (!singleton) singleton = createInstallPrompt(win);
  return singleton;
}

export function getInstallPrompt() {
  return singleton;
}

/**
 * Keydown listener for an open install sheet: Escape closes it and is marked as handled, so the app's
 * own Escape (which stops the answer being written) ignores it. Register it with { capture: true }.
 */
export function sheetKeyHandler(close) {
  return (e) => {
    if (e.key !== 'Escape') return;
    e.preventDefault();
    close();
  };
}

/**
 * The sheet a target opens. Every iPhone gets the iPhone steps; outside Safari the wording names the
 * browser's own Share button and there is no arrow at Safari's toolbar.
 */
export function sheetFor(target) {
  if (target === 'ios-other') return 'ios-other-steps';
  return ['ios-safari', 'android', 'desktop'].includes(target) ? target : null;
}
