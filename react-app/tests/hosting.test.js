// Phase 6: requests that fit the host's limits, incremental sync, error reporting.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { attachmentsTooBig, planUploads } from '../src/lib/uploads.js';
import { MAX_SYNC_BODY, mergeConversations, syncBody } from '../src/lib/convSync.js';
import { buildReport, shouldReport } from '../src/lib/errorReporting.js';
import { ApiError } from '../src/lib/api.js';

const VERCEL = { max_files: 10, max_file_bytes: 4_436_000, max_request_bytes: 4_436_000 };
const file = (name, size) => ({ name, size });

test('files over the host limit or past the count are refused before sending', () => {
  const files = [file('a.pdf', 1_000), file('big.pdf', 6_000_000), ...Array.from({ length: 10 }, (_, i) => file(`f${i}`, 10))];
  const { ok, rejected } = planUploads(files, VERCEL);
  assert.equal(ok.length, 9); // index 0 and 2..9: the 11th and 12th files are past the limit of 10
  assert.equal(rejected.length, 3);
  assert.match(rejected.find((r) => r.filename === 'big.pdf').error, /trop volumineux.*maximum 4\.2 Mo/);
  assert.match(rejected.at(-1).error, /10 fichiers maximum/);
});

test('a message whose photos would exceed the request limit is stopped', () => {
  const photo = { category: 'image', data_url: 'data:image/jpeg;base64,' + 'A'.repeat(1_200_000) };
  assert.equal(attachmentsTooBig([photo, photo], VERCEL), null);
  assert.match(attachmentsTooBig([photo, photo, photo, photo], VERCEL), /trop lourdes/);
  const doc = { category: 'pdf', extracted_text: 'x'.repeat(60_000) };
  assert.equal(attachmentsTooBig([doc, doc, doc], VERCEL), null);
});

test('sync body leaves photos out when too big, and gives up past the limit', () => {
  const small = { id: 'a', title: 't', messages: [{ role: 'user', content: 'salam' }] };
  assert.equal(JSON.parse(syncBody(small)).messages[0].content, 'salam');

  const withPhotos = {
    id: 'b', title: 't',
    messages: Array.from({ length: 40 }, () => ({
      role: 'user', content: 'x', attachments: [{ filename: 'p.jpg', data_url: 'data:image/jpeg;base64,' + 'A'.repeat(140_000) }],
    })),
  };
  const body = syncBody(withPhotos);
  assert.ok(body && body.length < MAX_SYNC_BODY);
  assert.equal(JSON.parse(body).messages[0].attachments[0].filename, 'p.jpg');
  assert.equal(JSON.parse(body).messages[0].attachments[0].data_url, undefined);

  const huge = { id: 'c', title: 't', messages: [{ role: 'assistant', content: 'é'.repeat(2_100_000) }] };
  assert.equal(syncBody(huge), null);
});

test('a partial (since) fetch keeps local conversations the server did not send', () => {
  const local = [{ id: 'a', title: 'a', createdAt: 1, updatedAt: 5, messages: [{ role: 'user', content: 'x' }] }];
  const synced = {};
  const { merged } = mergeConversations(local, { conversations: [], deleted: [], now: 10 }, synced);
  assert.deepEqual(merged.map((c) => c.id), ['a']);
});

test('only unexpected errors are reported', () => {
  assert.equal(shouldReport(new TypeError('x.map is not a function')), true);
  assert.equal(shouldReport(new ApiError('Session expirée', { code: 'http_401', status: 401 })), false);
  assert.equal(shouldReport(Object.assign(new Error('stop'), { name: 'AbortError' })), false);
  assert.equal(shouldReport(new TypeError('Failed to fetch')), false);
  assert.equal(shouldReport(new Error('ResizeObserver loop completed with undelivered notifications.')), false);
  const r = buildReport(new RangeError('bad'), 'in ReelPlayer', '/');
  assert.equal(r.kind, 'RangeError');
  assert.equal(r.component, 'in ReelPlayer');
});
