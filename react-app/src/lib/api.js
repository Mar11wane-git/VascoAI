// Authenticated API helpers for the Vasco backend.
// The session is an HttpOnly cookie set by the server: page scripts never see the token,
// and same-origin requests carry it automatically.

export function apiFetch(url, options = {}) {
  return fetch(url, { credentials: 'same-origin', ...options });
}

/** An Error carrying what the UI needs: code ('network', 'offline', 'stalled', 'http_429', …) and status. */
export class ApiError extends Error {
  constructor(message, { code = 'unknown', status = 0, retryAfter = null } = {}) {
    super(message);
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

export function networkError() {
  const offline = typeof navigator !== 'undefined' && navigator.onLine === false;
  return new ApiError(
    offline ? 'Vous êtes hors ligne. Vérifiez votre connexion Internet puis réessayez.'
            : 'Impossible de joindre le serveur Vasco. Vérifiez votre connexion puis réessayez.',
    { code: offline ? 'offline' : 'network' }
  );
}

/** One message per HTTP failure, whatever the endpoint. `detail` is the server's own message, if any. */
export function httpErrorMessage(status, detail = '') {
  if (status === 401) return 'Session expirée : reconnectez-vous.';
  if (status === 403) return detail || 'Action non autorisée.';
  if (status === 413) return 'Message ou fichiers trop volumineux.';
  if (status === 429) return detail || 'Trop de requêtes. Patientez un instant puis réessayez.';
  if (status === 503) return detail || 'Service momentanément indisponible. Réessayez dans un instant.';
  if (status === 504) return detail || 'Le serveur a mis trop de temps à répondre. Réessayez dans un instant.';
  if (status >= 500) return 'Le serveur a rencontré une erreur. Réessayez dans un instant.';
  return detail || `Erreur ${status}.`;
}

async function errorFromResponse(res) {
  let detail = '';
  try {
    const data = await res.json();
    detail = typeof data.detail === 'string' ? data.detail : '';
  } catch (_) {}
  const retryAfter = Number(res.headers.get('retry-after')) || null;
  return new ApiError(httpErrorMessage(res.status, detail), { code: `http_${res.status}`, status: res.status, retryAfter });
}

/**
 * Incremental Server-Sent Events parser: feed() it text as it arrives, end() when the stream closes.
 * Handles \r\n line endings, frames split across chunks, multi-line data, comments (": ping" keep-alives)
 * and a last frame that isn't followed by a blank line. Malformed JSON frames are skipped.
 */
export function createSseParser(onEvent) {
  let buffer = '';
  const dispatch = (frame) => {
    const data = frame
      .split('\n')
      .filter((l) => l.startsWith('data:'))
      .map((l) => l.slice(5).replace(/^ /, ''))
      .join('\n');
    if (!data) return; // comment-only frame (keep-alive)
    try {
      onEvent(JSON.parse(data));
    } catch (_) {
      /* ignore malformed frame */
    }
  };
  return {
    feed(text) {
      buffer += text.replace(/\r\n?/g, '\n');
      let sep;
      while ((sep = buffer.indexOf('\n\n')) >= 0) {
        dispatch(buffer.slice(0, sep));
        buffer = buffer.slice(sep + 2);
      }
    },
    end() {
      if (buffer.trim()) dispatch(buffer);
      buffer = '';
    },
  };
}

const STALL_MS = 60_000; // the server sends a keep-alive every 15 s: a minute of silence means the link died

/**
 * Streams an agent run from POST /api/agent/stream (Server-Sent Events).
 * Calls onEvent(event) for every event; resolves when the stream ends.
 * Throws ApiError (network, HTTP status, stalled stream) or the AbortError of `signal`.
 */
export async function streamAgent(body, { signal, onEvent, stallMs = STALL_MS }) {
  let res;
  try {
    res = await apiFetch('/api/agent/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
  } catch (err) {
    if (err?.name === 'AbortError') throw err;
    throw networkError();
  }
  if (!res.ok || !res.body) throw await errorFromResponse(res);

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  const parser = createSseParser(onEvent);
  let stalled = false;
  let watchdog = null;
  const arm = () => {
    clearTimeout(watchdog);
    watchdog = setTimeout(() => {
      stalled = true;
      reader.cancel().catch(() => {});
    }, stallMs);
  };
  try {
    arm();
    for (;;) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (err) {
        if (err?.name === 'AbortError' || signal?.aborted) throw err;
        throw networkError();
      }
      if (chunk.done) break;
      arm();
      parser.feed(decoder.decode(chunk.value, { stream: true }));
    }
    parser.feed(decoder.decode());
    parser.end();
  } finally {
    clearTimeout(watchdog);
  }
  if (stalled) {
    throw new ApiError('La connexion ne répond plus : la réponse a été interrompue. Réessayez.', { code: 'stalled' });
  }
}
