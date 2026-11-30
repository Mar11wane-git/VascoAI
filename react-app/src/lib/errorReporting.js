// Sends the browser's unexpected errors to the server (POST /api/errors), where they are grouped with the
// server's own in the error monitoring (see backend/monitoring.py). Expected failures (network down,
// HTTP errors already shown to the user, a stopped request) are not reported.

const MAX_PER_PAGE = 10;
const sent = new Set();
let count = 0;

const IGNORED = [
  /ResizeObserver loop/i, // harmless browser notice
  /^Script error\.?$/i, // cross-origin script (an extension): nothing usable
  /Failed to fetch|NetworkError|Load failed/i, // the connection, not a bug
];

export function shouldReport(err) {
  if (!err) return false;
  if (err.name === 'AbortError') return false;
  if (typeof err.code === 'string' && err.status !== undefined) return false; // ApiError: shown to the user already
  const message = String(err.message ?? err);
  return !IGNORED.some((re) => re.test(message));
}

/** The JSON report for one error (exported for the tests). */
export function buildReport(err, component = '', path = '') {
  return {
    kind: String(err?.name || 'Error').slice(0, 120),
    message: String(err?.message ?? err ?? '').slice(0, 500),
    stack: String(err?.stack || '').slice(0, 3000),
    url: path,
    component: String(component || '').slice(0, 1500),
  };
}

export function reportError(err, { component = '' } = {}) {
  try {
    if (!shouldReport(err) || count >= MAX_PER_PAGE) return;
    const report = buildReport(err, component, window.location.pathname);
    const key = `${report.kind}|${report.message}`;
    if (sent.has(key)) return;
    sent.add(key);
    count += 1;
    const body = JSON.stringify(report);
    // A beacon still leaves when the page is being closed or reloaded after the crash.
    if (navigator.sendBeacon?.('/api/errors', new Blob([body], { type: 'application/json' }))) return;
    fetch('/api/errors', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
      credentials: 'same-origin',
      keepalive: true,
    }).catch(() => {});
  } catch (_) {
    /* reporting must never break the page */
  }
}

let installed = false;

export function installGlobalErrorHandlers() {
  if (installed || typeof window === 'undefined') return;
  installed = true;
  window.addEventListener('error', (e) => {
    reportError(e.error || { name: 'Error', message: e.message, stack: e.filename ? `${e.filename}:${e.lineno}:${e.colno}` : '' });
  });
  window.addEventListener('unhandledrejection', (e) => {
    const r = e.reason;
    reportError(r instanceof Error ? r : { name: 'UnhandledRejection', message: String(r) });
  });
}
