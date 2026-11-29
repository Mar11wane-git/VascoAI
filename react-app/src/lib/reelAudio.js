/**
 * Sound and timing of the AI reels:
 *  - background music generated in the browser (Web Audio): royalty-free by construction, four moods;
 *  - mixing: voice on top, music lowered ("ducked") while someone speaks, faded in and out;
 *  - captions timed on the words actually spoken (word timings from the TTS), with a length-based fallback;
 *  - the transition used between two scenes.
 */

export const MOODS = ['calm', 'upbeat', 'epic', 'mystery'];
export const MOOD_LABELS = { none: 'Sans musique', calm: 'Calme', upbeat: 'Entraînante', epic: 'Épique', mystery: 'Mystère' };
export const TRANSITIONS = ['fade', 'slide', 'zoom', 'wipe', 'dip'];

/** 'auto' and unknown values become a concrete mood ('none' stays 'none'). */
export function resolveMood(mood) {
  if (mood === 'none') return 'none';
  return MOODS.includes(mood) ? mood : 'upbeat';
}

/** Transition into scene `idx` (1-based boundary): a fixed kind, or a varied sequence for 'auto'. */
export function transitionFor(kind, idx) {
  if (TRANSITIONS.includes(kind)) return kind;
  return TRANSITIONS[Math.max(0, idx - 1) % TRANSITIONS.length];
}

// ----------------------------- Captions -----------------------------
const BREAK = /[.!?؟،,;:]$/;

/** Groups spoken words into short caption lines, each shown from its first word to the next line. */
export function captionsFromWords(words, lead = 0) {
  const clean = (words || []).filter((w) => w && String(w.w || '').trim());
  const chunks = [];
  let cur = [];
  const push = () => {
    if (!cur.length) return;
    chunks.push({ text: cur.map((w) => w.w).join(' '), start: cur[0].start + lead, end: cur[cur.length - 1].end + lead,
                  words: cur.map((w) => ({ w: w.w, start: w.start + lead, end: w.end + lead })) });
    cur = [];
  };
  for (const w of clean) {
    cur.push(w);
    const text = cur.map((x) => x.w).join(' ');
    if (cur.length >= 4 || text.length > 24 || BREAK.test(w.w)) push();
  }
  push();
  // Each line stays until the next one starts (no flicker between words), the last a bit after its word.
  for (let i = 0; i < chunks.length; i++) {
    chunks[i].end = i + 1 < chunks.length ? Math.max(chunks[i].end, chunks[i + 1].start) : chunks[i].end + 0.3;
  }
  return chunks;
}

/** Fallback when no word timings: lines timed in proportion to their length. */
export function captionsByLength(text, duration, lead = 0) {
  const words = String(text || '').split(/\s+/).filter(Boolean);
  const lines = [];
  let cur = [];
  for (const w of words) {
    cur.push(w);
    if (cur.length >= 4 || cur.join(' ').length > 24 || BREAK.test(w)) {
      lines.push(cur.join(' '));
      cur = [];
    }
  }
  if (cur.length) lines.push(cur.join(' '));
  const total = lines.reduce((a, c) => a + c.length, 0) || 1;
  let t = lead;
  return lines.map((c) => {
    const d = (c.length / total) * duration;
    const chunk = { text: c, start: t, end: t + d, words: [] };
    t += d;
    return chunk;
  });
}

// ----------------------------- Mixing -----------------------------
/** Music level at time t: lower while a voice range is active (with smooth ramps), faded in and out. */
export function musicGainAt(t, voiceRanges, total, { base = 0.5, ducked = 0.14, ramp = 0.3, fadeIn = 1, fadeOut = 1.5 } = {}) {
  let dist = Infinity;
  for (const [a, b] of voiceRanges) {
    const d = t < a ? a - t : t > b ? t - b : 0;
    if (d < dist) dist = d;
    if (d === 0) break;
  }
  const duck = dist >= ramp ? 0 : 1 - dist / ramp;
  let g = base - (base - ducked) * duck;
  if (t < fadeIn) g *= Math.max(0, t / fadeIn);
  if (t > total - fadeOut) g *= Math.max(0, (total - t) / fadeOut);
  return g;
}

/**
 * The soundtrack: every voice clip at its start time, plus the music under it.
 * voices: [{ data: Float32Array, start: seconds }]; music: Float32Array or null. Returns a Float32Array.
 */
export function mixTrack({ voices, music, total, sampleRate, musicVolume = 1 }) {
  const n = Math.ceil(total * sampleRate);
  const out = new Float32Array(n);
  const ranges = [];
  for (const v of voices) {
    if (!v?.data) continue;
    const off = Math.round(v.start * sampleRate);
    const len = Math.max(0, Math.min(v.data.length, n - off));
    for (let i = 0; i < len; i++) out[off + i] += v.data[i];
    ranges.push([v.start, v.start + v.data.length / sampleRate]);
  }
  if (music && musicVolume > 0) {
    const step = Math.max(1, Math.round(sampleRate / 100)); // gain computed every 10 ms, linear in between
    let g0 = musicGainAt(0, ranges, total) * musicVolume;
    for (let s = 0; s < n; s += step) {
      const g1 = musicGainAt((s + step) / sampleRate, ranges, total) * musicVolume;
      const end = Math.min(n, s + step);
      for (let i = s; i < end; i++) {
        const g = g0 + ((g1 - g0) * (i - s)) / step;
        out[i] += (music[i % music.length] || 0) * g;
      }
      g0 = g1;
    }
  }
  // Soft limiter (continuous "knee"): untouched below KNEE, then smoothly bent towards ±1, so voice + music
  // never clip harshly and there is no jump in level where the limiter starts.
  const KNEE = 0.8;
  for (let i = 0; i < n; i++) {
    const x = out[i];
    const a = Math.abs(x);
    if (a > KNEE) out[i] = Math.sign(x) * (KNEE + (1 - KNEE) * Math.tanh((a - KNEE) / (1 - KNEE)));
  }
  return out;
}

// ----------------------------- Music -----------------------------
const hz = (midi) => 440 * 2 ** ((midi - 69) / 12);
const SONGS = {
  // chords as MIDI notes; Am F C G / C G Am F / Dm Bb F C / Am Dm E Am
  calm: { bpm: 72, wave: 'sine', chords: [[57, 60, 64], [53, 57, 60], [48, 52, 55], [55, 59, 62]], drums: false, arp: false, cutoff: 1400 },
  upbeat: { bpm: 112, wave: 'triangle', chords: [[48, 52, 55], [55, 59, 62], [57, 60, 64], [53, 57, 60]], drums: true, arp: true, cutoff: 2600 },
  epic: { bpm: 88, wave: 'sawtooth', chords: [[50, 53, 57], [46, 50, 53], [53, 57, 60], [48, 52, 55]], drums: true, arp: false, cutoff: 1800 },
  mystery: { bpm: 76, wave: 'triangle', chords: [[57, 60, 64], [50, 53, 57], [52, 56, 59], [57, 60, 64]], drums: false, arp: true, cutoff: 1500 },
};

function tone(ctx, dest, freq, start, dur, wave, level, attack = 0.02, release = 0.25) {
  const osc = ctx.createOscillator();
  const g = ctx.createGain();
  osc.type = wave;
  osc.frequency.value = freq;
  g.gain.setValueAtTime(0, start);
  g.gain.linearRampToValueAtTime(level, start + attack);
  g.gain.setValueAtTime(level, Math.max(start + attack, start + dur - release));
  g.gain.linearRampToValueAtTime(0.0001, start + dur);
  osc.connect(g).connect(dest);
  osc.start(start);
  osc.stop(start + dur + 0.05);
}

function kick(ctx, dest, start, level) {
  const osc = ctx.createOscillator();
  const g = ctx.createGain();
  osc.frequency.setValueAtTime(130, start);
  osc.frequency.exponentialRampToValueAtTime(42, start + 0.16);
  g.gain.setValueAtTime(level, start);
  g.gain.exponentialRampToValueAtTime(0.001, start + 0.35);
  osc.connect(g).connect(dest);
  osc.start(start);
  osc.stop(start + 0.4);
}

function hat(ctx, dest, noise, start, level) {
  const src = ctx.createBufferSource();
  src.buffer = noise;
  const hp = ctx.createBiquadFilter();
  hp.type = 'highpass';
  hp.frequency.value = 7000;
  const g = ctx.createGain();
  g.gain.setValueAtTime(level, start);
  g.gain.exponentialRampToValueAtTime(0.001, start + 0.06);
  src.connect(hp).connect(g).connect(dest);
  src.start(start);
  src.stop(start + 0.08);
}

/** Renders `duration` seconds of music in the given mood (mono Float32Array), or null for 'none'. */
export async function renderMusic(mood, duration, sampleRate) {
  const song = SONGS[resolveMood(mood)];
  if (!song || typeof OfflineAudioContext === 'undefined') return null;
  const ctx = new OfflineAudioContext(1, Math.ceil(duration * sampleRate), sampleRate);
  const master = ctx.createGain();
  master.gain.value = 0.8;
  master.connect(ctx.destination);
  const tonal = ctx.createBiquadFilter();
  tonal.type = 'lowpass';
  tonal.frequency.value = song.cutoff;
  tonal.connect(master);
  const noise = ctx.createBuffer(1, Math.ceil(sampleRate * 0.1), sampleRate);
  const nd = noise.getChannelData(0);
  for (let i = 0; i < nd.length; i++) nd[i] = Math.random() * 2 - 1;

  const beat = 60 / song.bpm;
  const bar = beat * 4;
  for (let t = 0, i = 0; t < duration; t += bar, i++) {
    const chord = song.chords[i % song.chords.length];
    for (const n of chord) tone(ctx, tonal, hz(n), t, bar, song.wave, 0.05, 0.5, 0.6);       // pad
    tone(ctx, master, hz(chord[0] - 12), t, beat * 2, 'sine', 0.16, 0.01, 0.3);            // bass
    tone(ctx, master, hz(chord[0] - 12), t + beat * 2, beat * 2, 'sine', 0.14, 0.01, 0.3);
    if (song.arp) {
      for (let k = 0; k < 8; k++) tone(ctx, tonal, hz(chord[k % 3] + 12), t + (k * beat) / 2, beat * 0.45, 'triangle', 0.045, 0.005, 0.15);
    }
    if (song.drums) {
      for (let k = 0; k < 4; k++) {
        if (song.bpm > 100 || k % 2 === 0) kick(ctx, master, t + k * beat, 0.35);
        if (song.bpm > 100) hat(ctx, master, noise, t + k * beat + beat / 2, 0.08);
      }
    }
  }
  const rendered = await ctx.startRendering();
  return rendered.getChannelData(0);
}
