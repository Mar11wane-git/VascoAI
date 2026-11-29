// AI reel timing and sound mixing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  captionsByLength, captionsFromWords, mixTrack, musicGainAt, resolveMood, transitionFor, TRANSITIONS,
} from '../src/lib/reelAudio.js';
import { reelFileName } from '../src/lib/reelExport.js';

const words = [
  { w: 'Salam', start: 0.1, end: 0.5 }, { w: 'ana', start: 0.6, end: 0.8 }, { w: 'Amine,', start: 0.9, end: 1.3 },
  { w: 'w', start: 1.5, end: 1.6 }, { w: 'ghadi', start: 1.7, end: 2.0 }, { w: 'nsafer', start: 2.1, end: 2.6 },
];

test('captions follow the spoken words and break at punctuation', () => {
  const lines = captionsFromWords(words, 0.4);
  assert.deepEqual(lines.map((l) => l.text), ['Salam ana Amine,', 'w ghadi nsafer']);
  assert.equal(lines[0].start, 0.5); // first word + lead
  assert.equal(lines[0].end, lines[1].start); // stays until the next line starts
  assert.ok(Math.abs(lines[1].end - (2.6 + 0.4 + 0.3)) < 1e-9);
  assert.equal(lines[1].words[0].start, 1.9);
});

test('length-based captions cover the whole narration', () => {
  const lines = captionsByLength('un deux trois quatre cinq six', 6, 0);
  assert.equal(lines.length, 2);
  assert.equal(lines[0].start, 0);
  assert.ok(Math.abs(lines[lines.length - 1].end - 6) < 1e-9);
});

test('music is ducked under the voice and faded in/out', () => {
  const ranges = [[2, 4]];
  assert.ok(musicGainAt(3, ranges, 10) < 0.2); // while speaking
  assert.ok(musicGainAt(6, ranges, 10) > 0.45); // between narrations
  assert.equal(musicGainAt(0, ranges, 10), 0); // fade in
  assert.ok(musicGainAt(9.9, ranges, 10) < 0.05); // fade out
});

test('the soundtrack puts each voice at its time, over the music, without clipping', () => {
  const sr = 1000;
  const voice = new Float32Array(500).fill(0.9);
  const music = new Float32Array(3000).fill(0.9);
  const out = mixTrack({ voices: [{ data: voice, start: 1 }], music, total: 3, sampleRate: sr });
  assert.equal(out.length, 3000);
  assert.ok(out[1200] > 0.9 && out[1200] <= 1); // voice + ducked music, soft-limited
  assert.ok(out[2500] < 0.6 && out[2500] > 0); // music alone (fading out)
  assert.ok(out.every((x) => Math.abs(x) <= 1));
});

test('the limiter is continuous (no jump in level where it starts)', () => {
  const sr = 1000;
  const ramp = Float32Array.from({ length: 2000 }, (_, i) => i / 1000); // 0 -> 2
  const out = mixTrack({ voices: [{ data: ramp, start: 0 }], music: null, total: 2, sampleRate: sr });
  for (let i = 1; i < out.length; i++) assert.ok(out[i] >= out[i - 1] && out[i] - out[i - 1] < 0.002);
  assert.ok(out[1999] < 1 && out[1999] > 0.95);
});

test('moods and transitions', () => {
  assert.equal(resolveMood('auto'), 'upbeat');
  assert.equal(resolveMood('none'), 'none');
  assert.equal(resolveMood('epic'), 'epic');
  assert.equal(transitionFor('wipe', 3), 'wipe');
  assert.deepEqual([1, 2, 3, 4, 5, 6].map((i) => transitionFor('auto', i)), [...TRANSITIONS, TRANSITIONS[0]]);
});

test('file names are safe', () => {
  assert.equal(reelFileName('Rihla l Sahara !'), 'Rihla-l-Sahara.mp4');
  assert.equal(reelFileName('رحلة'), 'رحلة.mp4');
  assert.equal(reelFileName(''), 'vasco-video.mp4');
});
