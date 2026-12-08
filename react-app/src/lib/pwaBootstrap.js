// Tester invite links: /#pwa-beta=<code>, /#pwa-beta=off and the installed app's /#pwa-install=<token>.
// The value lives in the URL fragment (never sent to the server or written to its logs) and is removed
// from the address bar before anything else happens; it is then sent once in a POST body.

const FRAGMENT = /^#pwa-(beta|install)=(.*)$/;

/** Returns 'none' when the page has no invite fragment, otherwise 'accepted' or 'rejected'. Never throws. */
export async function consumeBetaFragment({ win = window, fetchImpl } = {}) {
  const match = FRAGMENT.exec(win.location.hash || '');
  if (!match) return 'none';
  // Synchronously, before any await: the code must not stay in the address bar or the history.
  win.history.replaceState(null, '', win.location.pathname + win.location.search);

  const [, kind, raw] = match;
  if (!raw) return 'rejected';
  let value;
  try {
    value = decodeURIComponent(raw);
  } catch (_) {
    return 'rejected'; // malformed escape such as %E0%A4%A
  }
  if (!value) return 'rejected';

  // The installed app opens start_url (with its install token) at every launch: once the PWA is already on
  // for this browser, the token is not needed, so later launches skip the request and the extra reload.
  if (kind === 'install' && win.document?.querySelector?.('meta[name="vasco-pwa"]')?.getAttribute('content') === 'on') {
    return 'none';
  }

  let body;
  if (kind === 'install') body = { install: value };
  else if (value === 'off') body = { off: true };
  else body = { code: value };

  try {
    const doFetch = fetchImpl || win.fetch.bind(win);
    const res = await doFetch('/api/pwa/beta', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res || !res.ok) return 'rejected';
    win.location.reload();
    return 'accepted';
  } catch (_) {
    return 'rejected';
  }
}
