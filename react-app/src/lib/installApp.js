// « Télécharger l'app »: which install flow a visitor gets, and the one-time install banner on phones.
// Everything follows the server flag (<meta name="vasco-pwa">): with it off, the target is always 'none'.

import { isStandalone, platformOf, readFlag } from './pwa.js';

export const BANNER_KEY = 'vasco_install_banner_dismissed';

// iOS browsers that are not Safari (Chrome, Firefox, Edge, Opera) and in-app views (Facebook, Instagram,
// the Google app, LINE): none of them can add a site to the home screen, so they get « open in Safari ».
const IOS_NOT_SAFARI = /CriOS|FxiOS|EdgiOS|OPiOS|FBAN|FBAV|Instagram|GSA\/|Line\//;

/** 'none' | 'ios-safari' | 'ios-other' | 'android' | 'desktop' */
export function installTarget({ flag, env, standalone }) {
  if (flag !== 'on' || standalone) return 'none';
  const platform = platformOf(env || {});
  if (platform === 'ios') return IOS_NOT_SAFARI.test(env?.userAgent || '') ? 'ios-other' : 'ios-safari';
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
