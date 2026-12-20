// QR code drawing for the desktop « Télécharger l'app » sheet.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { qrPath } from '../src/lib/qr.js';

const URL_ = 'https://vasco-omega.vercel.app/';

test('qr_size_is_a_valid_qr_size', () => {
  const { size } = qrPath(URL_);
  assert.ok(size >= 21, `size ${size}`);
  assert.equal((size - 17) % 4, 0);
});

test('qr_is_deterministic', () => {
  assert.equal(qrPath(URL_).d, qrPath(URL_).d);
});

test('qr_differs_by_text', () => {
  assert.notEqual(qrPath(URL_).d, qrPath('https://example.com/').d);
});

test('qr_path_has_only_module_commands', () => {
  const { d } = qrPath(URL_);
  assert.match(d, /^(M\d+ \d+h1v1h-1z)+$/);
});

test('qr_finder_pattern_corner_is_dark', () => {
  // Every QR code has a finder square in its top-left corner: module (0, 0) is dark.
  assert.ok(qrPath(URL_).d.startsWith('M0 0h1v1h-1z'));
});
