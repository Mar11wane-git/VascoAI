// Agent streaming client: SSE parsing, connection errors, stalled streams.
import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { createSseParser, httpErrorMessage, streamAgent } from '../src/lib/api.js';

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

test('SSE: CRLF, frames split across chunks, keep-alive comments, last frame without blank line', () => {
  const events = [];
  const p = createSseParser((e) => events.push(e));
  p.feed('data: {"type":"start"}\r\n\r\n: ping\r\n\r\ndata: {"type":"te');
  p.feed('xt","text":"sa"}\n\ndata: not json\n\n');
  p.feed('data: {"type":"done"}');
  p.end();
  assert.deepEqual(events.map((e) => e.type), ['start', 'text', 'done']);
  assert.equal(events[1].text, 'sa');
});

test('SSE: multi-line data fields are joined', () => {
  const events = [];
  const p = createSseParser((e) => events.push(e));
  p.feed('data: {"type":"text",\ndata: "text":"x"}\n\n');
  assert.equal(events[0].text, 'x');
});

test('HTTP errors have one message each', () => {
  assert.match(httpErrorMessage(401), /Session expirée/);
  assert.match(httpErrorMessage(429, 'Trop de requêtes. Réessayez dans 30 s.'), /30 s/);
  assert.match(httpErrorMessage(500), /serveur/);
  assert.match(httpErrorMessage(413), /volumineux/);
});

function streamResponse(chunks, { gapMs = 0, hang = false } = {}) {
  const enc = new TextEncoder();
  return new Response(new ReadableStream({
    async start(controller) {
      for (const c of chunks) {
        if (gapMs) await new Promise((r) => setTimeout(r, gapMs));
        controller.enqueue(enc.encode(c));
      }
      if (!hang) controller.close();
    },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

test('streamAgent delivers events and the last unterminated frame', async () => {
  globalThis.fetch = async () => streamResponse(['data: {"type":"start","run_id":"r1"}\n\n', 'data: {"type":"done"}']);
  const events = [];
  await streamAgent({}, { onEvent: (e) => events.push(e.type) });
  assert.deepEqual(events, ['start', 'done']);
});

test('a network failure becomes a clear error', async () => {
  globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
  await assert.rejects(streamAgent({}, { onEvent() {} }), (e) => e.code === 'network' && /serveur Vasco/.test(e.message));
});

test('an HTTP error carries the server detail and Retry-After', async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ detail: 'Trop de requêtes. Réessayez dans 40 s.' }),
    { status: 429, headers: { 'Content-Type': 'application/json', 'Retry-After': '40' } });
  await assert.rejects(streamAgent({}, { onEvent() {} }),
    (e) => e.status === 429 && e.retryAfter === 40 && /40 s/.test(e.message));
});

test('a silent stream is detected instead of hanging forever', async () => {
  globalThis.fetch = async () => streamResponse(['data: {"type":"start"}\n\n'], { hang: true });
  const t = Date.now();
  await assert.rejects(streamAgent({}, { onEvent() {}, stallMs: 150 }), (e) => e.code === 'stalled');
  assert.ok(Date.now() - t < 2000);
});

test('keep-alive comments keep a slow stream alive', async () => {
  globalThis.fetch = async () => streamResponse([': ping\n\n', ': ping\n\n', 'data: {"type":"done"}\n\n'], { gapMs: 100 });
  const events = [];
  await streamAgent({}, { onEvent: (e) => events.push(e.type), stallMs: 250 });
  assert.deepEqual(events, ['done']);
});
