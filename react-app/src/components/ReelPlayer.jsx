/**
 * Plays and exports the AI reels made by the create_video tool, entirely in the browser (free):
 *   AI images (one reference sheet keeps the character identical) + voice-over (/api/tts, with word timings)
 *   + generated background music, drawn on a <canvas> with Ken Burns motion, transitions and captions that
 *   appear word by word as they are spoken. Formats 9:16 / 16:9 / 1:1.
 *   "Télécharger" encodes an MP4 with WebCodecs (faster than real time), or records it while it plays where
 *   WebCodecs is missing. "Enregistrer en ligne" keeps it in the account's cloud storage, when configured.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Check, Cloud, Copy, Download, Loader2, Music2, Pause, Play, RotateCcw } from 'lucide-react';
import { apiFetch } from '../lib/api.js';
import {
  MOOD_LABELS, captionsByLength, captionsFromWords, mixTrack, renderMusic, resolveMood, transitionFor,
} from '../lib/reelAudio.js';
import {
  exportWithWebCodecs, fixMp4Duration, flattenMp4, pickRecorderMime, reelFileName, webCodecsSupported,
} from '../lib/reelExport.js';
import './reel.css';

const SIZES = { '9:16': [720, 1280], '16:9': [1280, 720], '1:1': [1024, 1024] };
const FADE = 0.5;       // transition between scenes (s)
const TAIL = 0.35;      // pause after each narration (s)
const MIN_SCENE = 2.4;  // shortest scene (s)
const TITLE_TIME = 2.0; // title banner duration (s)
const ARABIC = /[؀-ۿ]/;

let sharedCtx = null;
function audioCtx() {
  if (!sharedCtx) sharedCtx = new (window.AudioContext || window.webkitAudioContext)();
  return sharedCtx;
}

let cloudConfig = null; // fetched once per page
function getCloudConfig() {
  if (!cloudConfig) {
    cloudConfig = apiFetch('/api/videos/config').then((r) => (r.ok ? r.json() : { enabled: false }))
      .catch(() => ({ enabled: false }));
  }
  return cloudConfig;
}

function loadImage(url, tries = 4) {
  return new Promise((resolve) => {
    if (!url) return resolve(null);
    let n = 0;
    const attempt = () => {
      const img = new Image();
      img.crossOrigin = 'anonymous'; // needed to encode the canvas
      img.onload = () => resolve(img);
      img.onerror = () => (++n < tries ? setTimeout(attempt, 2000 * n) : resolve(null));
      img.src = n ? `${url}&retry=${n}` : url;
    };
    attempt();
  });
}

/** Voice of one scene: decoded audio + the time of each spoken word (for synced captions). */
async function loadVoice(ctx, text, voice) {
  for (let i = 0; i < 3; i++) {
    try {
      const res = await apiFetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, voice, timed: true }),
      });
      if (res.ok) {
        const data = await res.json();
        const bytes = Uint8Array.from(atob(data.audio), (c) => c.charCodeAt(0));
        return { buffer: await ctx.decodeAudioData(bytes.buffer), words: data.words || [] };
      }
    } catch (_) { /* retry */ }
    await new Promise((r) => setTimeout(r, 800 * (i + 1)));
  }
  return { buffer: null, words: [] };
}

function wrapLines(ctx, text, maxWidth) {
  const words = text.split(' ');
  const lines = [];
  let line = '';
  for (const w of words) {
    const test = line ? `${line} ${w}` : w;
    if (line && ctx.measureText(test).width > maxWidth) {
      lines.push(line);
      line = w;
    } else line = test;
  }
  if (line) lines.push(line);
  return lines;
}

function drawCover(ctx, img, W, H, i, p) {
  const zoomIn = i % 2 === 0;
  const k = zoomIn ? 1 + 0.12 * p : 1.12 - 0.12 * p;
  const base = Math.max(W / img.width, H / img.height) * k;
  const w = img.width * base;
  const h = img.height * base;
  const dir = (i % 3) - 1; // -1, 0, 1: pan left, none, right
  const x = (W - w) / 2 + dir * (w - W) * 0.5 * (p - 0.5);
  const y = (H - h) / 2 + (zoomIn ? -1 : 1) * (h - H) * 0.25 * (p - 0.5);
  ctx.drawImage(img, x, y, w, h);
}

function drawScene(ctx, seg, i, t, W, H) {
  const p = Math.min(1, Math.max(0, t / seg.dur));
  if (seg.img) drawCover(ctx, seg.img, W, H, i, p);
  else {
    const g = ctx.createLinearGradient(0, 0, W, H);
    g.addColorStop(0, '#2b1d5c');
    g.addColorStop(1, '#0d0b1a');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, H);
  }
}

const ease = (q) => (q < 0.5 ? 2 * q * q : 1 - (-2 * q + 2) ** 2 / 2);

/** Scene `idx` coming in over scene idx-1; q goes 0 -> 1 over FADE seconds. */
function drawTransition(ctx, tl, idx, local, W, H) {
  const prev = tl.segs[idx - 1];
  const cur = tl.segs[idx];
  const q = Math.min(1, Math.max(0, local / FADE));
  const e = ease(q);
  const tPrev = local + prev.dur; // the previous scene keeps moving under the transition
  switch (transitionFor(tl.transition, idx)) {
    case 'slide':
      ctx.save(); ctx.translate(-W * e, 0); drawScene(ctx, prev, idx - 1, tPrev, W, H); ctx.restore();
      ctx.save(); ctx.translate(W * (1 - e), 0); drawScene(ctx, cur, idx, local, W, H); ctx.restore();
      break;
    case 'zoom':
      drawScene(ctx, prev, idx - 1, tPrev, W, H);
      ctx.save();
      ctx.globalAlpha = e;
      ctx.translate(W / 2, H / 2);
      ctx.scale(1.25 - 0.25 * e, 1.25 - 0.25 * e);
      ctx.translate(-W / 2, -H / 2);
      drawScene(ctx, cur, idx, local, W, H);
      ctx.restore();
      break;
    case 'wipe':
      drawScene(ctx, prev, idx - 1, tPrev, W, H);
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, W * e, H);
      ctx.clip();
      drawScene(ctx, cur, idx, local, W, H);
      ctx.restore();
      ctx.fillStyle = 'rgba(255,255,255,0.55)';
      if (e > 0 && e < 1) ctx.fillRect(W * e - 2, 0, 4, H);
      break;
    case 'dip':
      if (q < 0.5) drawScene(ctx, prev, idx - 1, tPrev, W, H);
      else drawScene(ctx, cur, idx, local, W, H);
      ctx.fillStyle = `rgba(0,0,0,${q < 0.5 ? q * 2 : (1 - q) * 2})`;
      ctx.fillRect(0, 0, W, H);
      break;
    default: // fade
      drawScene(ctx, prev, idx - 1, tPrev, W, H);
      ctx.globalAlpha = e;
      drawScene(ctx, cur, idx, local, W, H);
      ctx.globalAlpha = 1;
  }
}

const FONT = '"Segoe UI", "Noto Sans Arabic", system-ui, -apple-system, sans-serif';

function drawFrame(ctx, tl, t, W, H, title) {
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.globalAlpha = 1;
  ctx.fillStyle = '#000';
  ctx.fillRect(0, 0, W, H);
  const found = tl.segs.findIndex((s) => t < s.start + s.dur);
  const idx = found === -1 ? tl.segs.length - 1 : found;
  const seg = tl.segs[idx];
  const local = t - seg.start;
  if (idx > 0 && local < FADE) drawTransition(ctx, tl, idx, local, W, H);
  else drawScene(ctx, seg, idx, local, W, H);

  // Shade under the captions so white text stays readable on any image.
  const shade = ctx.createLinearGradient(0, H * 0.5, 0, H);
  shade.addColorStop(0, 'rgba(0,0,0,0)');
  shade.addColorStop(1, 'rgba(0,0,0,0.6)');
  ctx.fillStyle = shade;
  ctx.fillRect(0, H * 0.5, W, H * 0.5);

  if (title && t < TITLE_TIME) {
    const a = Math.min(1, t / 0.25, (TITLE_TIME - t) / 0.4);
    const size = Math.round(Math.min(W, H) * 0.062);
    ctx.font = `800 ${size}px ${FONT}`;
    ctx.direction = ARABIC.test(title) ? 'rtl' : 'ltr';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    const lines = wrapLines(ctx, title, W * 0.8);
    const boxH = lines.length * size * 1.3 + size * 0.9;
    const top = H * 0.07;
    ctx.globalAlpha = a;
    ctx.fillStyle = 'rgba(255, 196, 0, 0.95)';
    const boxW = Math.min(W * 0.9, Math.max(...lines.map((l) => ctx.measureText(l).width)) + size * 1.4);
    ctx.beginPath();
    (ctx.roundRect ? ctx.roundRect((W - boxW) / 2, top, boxW, boxH, size * 0.4) : ctx.rect((W - boxW) / 2, top, boxW, boxH));
    ctx.fill();
    ctx.fillStyle = '#111';
    lines.forEach((l, k) => ctx.fillText(l, W / 2, top + size * 0.45 + size * 1.3 * (k + 0.5)));
    ctx.globalAlpha = 1;
  }

  // Captions: the words appear as they are spoken (word timings from the voice), or the whole line.
  const chunk = seg.chunks.find((c) => local >= c.start && local < c.end);
  if (chunk) {
    const spoken = chunk.words.length ? chunk.words.filter((w) => w.start <= local + 0.04) : [];
    const text = chunk.words.length ? spoken.map((w) => w.w).join(' ') : chunk.text;
    if (text) {
      const lastStart = spoken.length ? spoken[spoken.length - 1].start : chunk.start;
      const size = Math.round(Math.min(W, H) * (H > W ? 0.078 : 0.06));
      const pop = Math.min(1, (local - lastStart) / 0.12);
      ctx.save();
      ctx.translate(W / 2, H * (H > W ? 0.74 : 0.82));
      ctx.scale(0.92 + 0.08 * pop, 0.92 + 0.08 * pop);
      ctx.font = `900 ${size}px ${FONT}`;
      ctx.direction = ARABIC.test(text) ? 'rtl' : 'ltr';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.lineJoin = 'round';
      const lines = wrapLines(ctx, text, W * 0.86);
      lines.forEach((l, k) => {
        const y = (k - (lines.length - 1) / 2) * size * 1.2;
        ctx.lineWidth = size * 0.2;
        ctx.strokeStyle = '#000';
        ctx.strokeText(l, 0, y);
        ctx.fillStyle = k === lines.length - 1 ? '#ffd400' : '#fff';
        ctx.fillText(l, 0, y);
      });
      ctx.restore();
    }
  }

  ctx.font = `700 ${Math.round(Math.min(W, H) * 0.03)}px ${FONT}`;
  ctx.direction = 'ltr';
  ctx.textAlign = 'right';
  ctx.textBaseline = 'bottom';
  ctx.fillStyle = 'rgba(255,255,255,0.7)';
  ctx.fillText('Vasco AI', W - W * 0.03, H - H * 0.02);
}

function deliverFile(blob, name, title) {
  const file = new File([blob], name, { type: blob.type });
  const touch = window.matchMedia?.('(pointer: coarse)').matches;
  if (touch && navigator.canShare?.({ files: [file] })) {
    return navigator.share({ files: [file], title: title || 'Vasco' }).catch(() => {});
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return Promise.resolve();
}

export default function ReelPlayer({ video }) {
  const formats = (video.scenes || []).every((s) => s.images) ? Object.keys(SIZES) : [video.aspect || '9:16'];
  const [aspect, setAspect] = useState(video.aspect || '9:16');
  const [W, H] = SIZES[aspect] || [video.width || 720, video.height || 1280];
  // Old reels (before music existed) stay voice-only unless the user picks a mood.
  const [mood, setMood] = useState(resolveMood(video.music ?? 'none'));
  const wrapRef = useRef(null);
  const canvasRef = useRef(null);
  const tlRef = useRef(null);
  const voicesRef = useRef(null);
  const imagesRef = useRef({});   // aspect -> [Image|null]
  const musicRef = useRef({});    // mood -> Float32Array
  const runRef = useRef(null);
  const lastBlobRef = useRef(null);
  const [phase, setPhase] = useState('idle'); // idle | loading | ready | playing | exporting | recording | error
  const [progress, setProgress] = useState('');
  const [pct, setPct] = useState(0);
  const [cloud, setCloud] = useState({ enabled: false });
  const [saved, setSaved] = useState(null); // {state: 'saving'|'done'|'error', url, error}
  const [copied, setCopied] = useState(false);

  useEffect(() => { getCloudConfig().then(setCloud); }, []);

  const paint = useCallback((t = 0) => {
    const c = canvasRef.current;
    if (c && tlRef.current) drawFrame(c.getContext('2d'), tlRef.current, t, W, H, video.title);
  }, [W, H, video.title]);

  /** Images of a format (cached), one at a time: the image service limits parallel requests. */
  const loadImages = useCallback(async (fmt, report) => {
    if (imagesRef.current[fmt]) return imagesRef.current[fmt];
    const imgs = [];
    for (const s of video.scenes || []) {
      imgs.push(await loadImage(s.images?.[fmt] || (fmt === (video.aspect || '9:16') ? s.image : null)));
      report?.(imgs.length);
    }
    imagesRef.current[fmt] = imgs;
    return imgs;
  }, [video]);

  const build = useCallback(async (fmt, moodName) => {
    const ctx = audioCtx();
    const scenes = video.scenes || [];
    const voices = voicesRef.current;
    const imgs = imagesRef.current[fmt];
    let t = 0;
    const segs = scenes.map((s, i) => {
      const v = voices[i] || {};
      const voiceDur = v.buffer?.duration || Math.max(2, s.narration.length / 14);
      const lead = i === 0 && video.title ? 0.4 : 0;
      const dur = Math.max(MIN_SCENE, voiceDur + TAIL + lead);
      const chunks = v.words?.length ? captionsFromWords(v.words, lead) : captionsByLength(s.narration, voiceDur, lead);
      const seg = { start: t, dur, img: imgs[i], audio: v.buffer, lead, chunks };
      t += dur;
      return seg;
    });
    const total = t + 0.2;
    const sr = ctx.sampleRate;
    let music = null;
    if (moodName !== 'none') {
      const cached = musicRef.current[moodName];
      music = cached && cached.length >= Math.ceil(total * sr) ? cached : await renderMusic(moodName, total, sr);
      if (music) musicRef.current[moodName] = music;
    }
    const data = mixTrack({
      voices: segs.map((s) => ({ data: s.audio?.getChannelData(0), start: s.start + s.lead })),
      music, total, sampleRate: sr,
    });
    const track = ctx.createBuffer(1, data.length, sr);
    track.copyToChannel(data, 0);
    tlRef.current = { segs, total, track, data, sampleRate: sr, transition: video.transition || 'fade' };
  }, [video]);

  const loadingRef = useRef(false);
  const load = useCallback(async (fmt = aspect, moodName = mood) => {
    if (loadingRef.current) return;
    loadingRef.current = true;
    setPhase('loading');
    const ctx = audioCtx();
    const scenes = video.scenes || [];
    let doneImg = 0;
    let doneVoice = voicesRef.current ? scenes.length : 0;
    const report = () => setProgress(`Tsawer ${doneImg}/${scenes.length} · Sout ${doneVoice}/${scenes.length}`);
    report();
    const voices = voicesRef.current || Promise.all(scenes.map((s) => loadVoice(ctx, s.narration, video.voice || 'male')
      .then((v) => { doneVoice++; report(); return v; })));
    const imgs = await loadImages(fmt, (n) => { doneImg = n; report(); });
    voicesRef.current = await voices;
    if (!imgs.some(Boolean)) {
      loadingRef.current = false;
      delete imagesRef.current[fmt];
      setPhase('error');
      setProgress("Ma 9dertch njib tsawer. 3awed jarreb mn b3d chwiya.");
      return;
    }
    setProgress(moodName !== 'none' ? 'Musique…' : '');
    await build(fmt, moodName);
    loadingRef.current = false;
    setPhase('ready');
    setProgress('');
    requestAnimationFrame(() => paint(0.6));
  }, [aspect, mood, video, loadImages, build, paint]);

  // Load once, when the player scrolls into view (not for every old message in the history).
  const loadRef = useRef(load);
  loadRef.current = load;
  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return undefined;
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        io.disconnect();
        loadRef.current();
      }
    }, { rootMargin: '200px' });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  useEffect(() => { if (tlRef.current && phase === 'ready') paint(0.6); }, [W, H]); // eslint-disable-line react-hooks/exhaustive-deps

  const stop = useCallback(() => {
    const r = runRef.current;
    if (!r) return;
    cancelAnimationFrame(r.raf);
    try { r.src.stop(); } catch (_) { /* already stopped */ }
    runRef.current = null;
  }, []);

  useEffect(() => () => {
    const r = runRef.current;
    if (r?.recorder && r.recorder.state !== 'inactive') r.recorder.stop();
    stop();
  }, [stop]);

  const changeFormat = async (fmt) => {
    if (fmt === aspect || !['ready', 'error'].includes(phase)) return;
    stop();
    setAspect(fmt);
    setSaved(null);
    lastBlobRef.current = null;
    await load(fmt, mood);
  };

  const changeMood = async (m) => {
    if (m === mood || phase !== 'ready') return;
    stop();
    setMood(m);
    setSaved(null);
    lastBlobRef.current = null;
    setPhase('loading');
    setProgress(m !== 'none' ? 'Musique…' : '');
    await build(aspect, m);
    setPhase('ready');
    setProgress('');
    requestAnimationFrame(() => paint(0.6));
  };

  /** Plays the reel; with `record`, also records it in real time (fallback export). */
  const run = useCallback(async ({ record = false } = {}) => {
    const tl = tlRef.current;
    if (!tl) return;
    stop();
    const ctx = audioCtx();
    try { if (navigator.audioSession) navigator.audioSession.type = 'playback'; } catch (_) { /* optional */ }
    await ctx.resume();
    const src = ctx.createBufferSource();
    src.buffer = tl.track;
    src.connect(ctx.destination);
    let recorder = null;
    let chunks = [];
    if (record) {
      const dest = ctx.createMediaStreamDestination();
      src.connect(dest);
      const stream = canvasRef.current.captureStream(30);
      dest.stream.getAudioTracks().forEach((tr) => stream.addTrack(tr));
      const mime = pickRecorderMime();
      recorder = new MediaRecorder(stream, { ...(mime ? { mimeType: mime } : {}), videoBitsPerSecond: 5_000_000 });
      recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
      recorder.onstop = async () => {
        const type = recorder.mimeType || mime || 'video/webm';
        const ext = type.includes('mp4') ? 'mp4' : 'webm';
        let blob = new Blob(chunks, { type });
        chunks = [];
        if (ext === 'mp4') {
          const data = await blob.arrayBuffer();
          let flat = null;
          try { flat = flattenMp4(data); } catch (_) { flat = null; }
          blob = new Blob([flat || fixMp4Duration(data, tl.total)], { type: 'video/mp4' });
        }
        lastBlobRef.current = ext === 'mp4' ? blob : null;
        await deliverFile(blob, reelFileName(video.title, ext), video.title);
        setPhase('ready');
        setPct(0);
      };
      recorder.start(1000);
    }
    const start = ctx.currentTime + 0.08;
    src.start(start);
    const r = { src, start, recorder, raf: 0 };
    runRef.current = r;
    setPhase(record ? 'recording' : 'playing');
    const c2d = canvasRef.current.getContext('2d');
    const tick = () => {
      const t = Math.max(0, ctx.currentTime - start);
      drawFrame(c2d, tl, Math.min(t, tl.total - 0.01), W, H, video.title);
      if (record) setPct(Math.min(99, Math.round((t / tl.total) * 100)));
      if (t >= tl.total) {
        runRef.current = null;
        if (recorder) setTimeout(() => recorder.state !== 'inactive' && recorder.stop(), 150);
        else setPhase('ready');
        return;
      }
      r.raf = requestAnimationFrame(tick);
    };
    r.raf = requestAnimationFrame(tick);
  }, [stop, W, H, video.title]);

  /** MP4 export: WebCodecs (fast, offline) when available, otherwise real-time recording. */
  const exportMp4 = async () => {
    const tl = tlRef.current;
    if (!tl) return;
    stop();
    setSaved(null);
    if (!(await webCodecsSupported(W, H, tl.sampleRate))) return run({ record: true });
    setPhase('exporting');
    setPct(0);
    try {
      const blob = await exportWithWebCodecs({
        width: W, height: H, duration: tl.total, audio: tl.data, sampleRate: tl.sampleRate,
        drawAt: (c, t) => drawFrame(c, tl, t, W, H, video.title),
        onProgress: (p) => setPct(Math.round(p * 100)),
      });
      lastBlobRef.current = blob;
      await deliverFile(blob, reelFileName(video.title), video.title);
      setPhase('ready');
      setPct(0);
      paint(0.6);
    } catch (_) {
      run({ record: true }); // the encoder refused this video: record it while it plays instead
    }
  };

  /** Keeps the exported MP4 in the account's cloud storage (uploaded straight to the bucket). */
  const saveOnline = async () => {
    const blob = lastBlobRef.current;
    if (!blob) return;
    setSaved({ state: 'saving' });
    try {
      const slotRes = await apiFetch('/api/videos', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: video.title || 'Vidéo Vasco', size_bytes: blob.size,
                               duration_s: tlRef.current?.total || 0, aspect }),
      });
      const slot = await slotRes.json();
      if (!slotRes.ok) throw new Error(slot.detail || 'Envoi refusé.');
      const put = await fetch(slot.upload_url, { method: 'PUT', headers: slot.headers, body: blob });
      if (!put.ok) throw new Error("Le stockage a refusé l'envoi.");
      const doneRes = await apiFetch(`/api/videos/${slot.id}/complete`, { method: 'POST' });
      const done = await doneRes.json();
      if (!doneRes.ok) throw new Error(done.detail || 'Envoi incomplet.');
      setSaved({ state: 'done', url: done.url });
    } catch (e) {
      setSaved({ state: 'error', error: e.message || "Échec de l'envoi." });
    }
  };

  const portrait = H > W;
  const canExport = typeof window !== 'undefined'
    && (('VideoEncoder' in window) || (!!window.MediaRecorder && !!HTMLCanvasElement.prototype.captureStream));
  const busy = ['loading', 'exporting', 'recording'].includes(phase);

  return (
    <div ref={wrapRef} className={`reel ${portrait ? 'reel-portrait' : 'reel-landscape'}`}>
      <div className="reel-stage" style={{ aspectRatio: `${W} / ${H}` }}>
        <canvas ref={canvasRef} width={W} height={H} className="reel-canvas"
                onClick={() => (phase === 'playing' ? (stop(), setPhase('ready')) : phase === 'ready' && run())} />
        {(phase === 'idle' || phase === 'loading' || phase === 'error') && (
          <div className="reel-overlay">
            {phase !== 'error' && <Loader2 size={28} className="reel-spin" />}
            <div className="reel-overlay-text" dir="auto">{progress || 'Kanwajjed l-video…'}</div>
          </div>
        )}
        {phase === 'ready' && (
          <button type="button" className="reel-bigplay" onClick={() => run()} aria-label="Lecture">
            <Play size={34} fill="currentColor" />
          </button>
        )}
        {phase === 'recording' && <div className="reel-rec">● REC {pct}% · khlli had l-page m7loula</div>}
        {phase === 'exporting' && <div className="reel-rec">Encodage MP4… {pct}%</div>}
      </div>

      <div className="reel-bar">
        {phase === 'playing' ? (
          <button type="button" onClick={() => { stop(); setPhase('ready'); }}><Pause size={15} /> Pause</button>
        ) : (
          <button type="button" disabled={phase !== 'ready'} onClick={() => run()}>
            {tlRef.current ? <RotateCcw size={15} /> : <Play size={15} />} Lecture
          </button>
        )}
        {canExport && (
          <button type="button" className="reel-primary" disabled={phase !== 'ready'} onClick={exportMp4}>
            {phase === 'exporting' || phase === 'recording' ? <Loader2 size={15} className="reel-spin" /> : <Download size={15} />}
            {phase === 'exporting' || phase === 'recording' ? `${pct}%` : 'Télécharger'}
          </button>
        )}
        {phase === 'error' && (
          <button type="button" onClick={() => load()}><RotateCcw size={15} /> 3awed</button>
        )}
      </div>

      <div className="reel-options">
        {formats.length > 1 && (
          <div className="reel-formats" role="group" aria-label="Format">
            {formats.map((f) => (
              <button key={f} type="button" className={f === aspect ? 'is-active' : ''} disabled={busy}
                      onClick={() => changeFormat(f)}>{f}</button>
            ))}
          </div>
        )}
        <label className="reel-music" title="Musique de fond (générée, libre de droits)">
          <Music2 size={14} />
          <select value={mood} disabled={phase !== 'ready'} onChange={(e) => changeMood(e.target.value)}>
            {Object.entries(MOOD_LABELS).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
          </select>
        </label>
        {cloud.enabled && lastBlobRef.current && phase === 'ready' && saved?.state !== 'done' && (
          <button type="button" className="reel-cloud" disabled={saved?.state === 'saving'} onClick={saveOnline}>
            {saved?.state === 'saving' ? <Loader2 size={14} className="reel-spin" /> : <Cloud size={14} />}
            Enregistrer en ligne
          </button>
        )}
        {saved?.state === 'done' && (
          <button type="button" className="reel-cloud" onClick={() => {
            navigator.clipboard?.writeText(saved.url);
            setCopied(true);
            setTimeout(() => setCopied(false), 1500);
          }}>
            {copied ? <Check size={14} /> : <Copy size={14} />} {copied ? 'Lien copié' : 'Copier le lien'}
          </button>
        )}
        {saved?.state === 'error' && <span className="reel-error">{saved.error}</span>}
      </div>
    </div>
  );
}
