// PWA on phones only: marks <html> with is-pwa / is-mobile and is-ios / is-android, and registers the
// service worker. Desktops (touch screens included) get no class and no worker. Everything is gated by
// the server's <meta name="vasco-pwa" content="on|off">; when it is off, any worker left over is removed.

const IOS_UA = /iPhone|iPad|iPod/;
const ANDROID_UA = /Android/;

/** 'ios' | 'android' | null, from the platform, never from touch or pointer signals alone. */
export function platformOf(env = {}) {
  const ua = env.userAgent || '';
  if (IOS_UA.test(ua)) return 'ios';
  if (env.platform === 'MacIntel' && (env.maxTouchPoints || 0) > 1) return 'ios'; // iPadOS desktop mode
  if (env.userAgentData?.mobile === true || ANDROID_UA.test(ua)) return 'android';
  return null;
}

export function isStandalone(win) {
  let displayMode = false;
  try {
    displayMode = typeof win.matchMedia === 'function' && win.matchMedia('(display-mode: standalone)').matches === true;
  } catch (_) {
    displayMode = false;
  }
  return displayMode || win.navigator?.standalone === true;
}

export function deviceClasses(env, standalone) {
  const platform = platformOf(env);
  if (!platform) return [];
  return [standalone ? 'is-pwa' : 'is-mobile', 'is-' + platform];
}

export function readFlag(doc) {
  const meta = doc.querySelector('meta[name="vasco-pwa"]');
  return meta?.getAttribute('content') === 'on' ? 'on' : 'off';
}

async function removeOurWorkers(win, sw) {
  const registrations = await sw.getRegistrations();
  const origin = win.location.origin;
  await Promise.all(registrations.map((reg) => {
    const urls = [reg.active, reg.waiting, reg.installing].filter(Boolean).map((w) => w.scriptURL);
    const ours = urls.some((u) => {
      try {
        const url = new URL(u);
        return url.origin === origin && url.pathname === '/sw.js';
      } catch (_) {
        return false;
      }
    });
    return ours ? reg.unregister() : null;
  }));
}

export async function initPwa({ win = window, doc = document, prod = Boolean(import.meta.env?.PROD) } = {}) {
  const result = { flag: 'off', classes: [], registered: false };
  try {
    result.flag = readFlag(doc);
    if (result.flag === 'on') result.classes = deviceClasses(win.navigator || {}, isStandalone(win));
    if (result.classes.length) doc.documentElement.classList.add(...result.classes);

    const sw = win.navigator?.serviceWorker;
    if (!sw) return result;

    const phone = result.classes.includes('is-pwa') || result.classes.includes('is-mobile');
    // Explicit https: browsers treat http://localhost and http://127.0.0.1 as secure, a local run must not install it.
    if (prod && win.location.protocol === 'https:' && phone) {
      try {
        await sw.register('/sw.js', { scope: '/' });
        result.registered = true;
      } catch (err) {
        console.warn('[Vasco] Service worker non enregistré :', err?.message || err);
      }
      return result;
    }
    await removeOurWorkers(win, sw);
  } catch (err) {
    console.warn('[Vasco] PWA :', err?.message || err);
  }
  return result;
}
