/**
 * MP4 export of the AI reels, in the browser.
 *
 * Primary path — WebCodecs + mp4-muxer: frames are drawn and encoded one by one (H.264 video, AAC audio, or
 * Opus where AAC encoding isn't available), faster than real time, into a regular MP4 with its index first
 * ("fast start"), the same kind of file FFmpeg would write. Nothing has to play in real time.
 * (FFmpeg itself doesn't fit here: on the serverless host uploads are capped at 4.5 MB and CPU time is short,
 * and its WebAssembly build is a ~30 MB download that encodes several times slower than WebCodecs.)
 *
 * Fallback — MediaRecorder: records the canvas while the reel plays (real time); the fragmented MP4 it writes
 * is rewritten as a regular MP4 so phones and Instagram accept it.
 */
import { ArrayBufferTarget, Muxer } from 'mp4-muxer';

export const FPS = 30;

export function canUseWebCodecs() {
  return typeof window !== 'undefined' && 'VideoEncoder' in window && 'AudioEncoder' in window
    && 'VideoFrame' in window && 'AudioData' in window;
}

async function videoConfig(width, height) {
  // High, Main, then Baseline profile, level 4.0 (enough for 1280x720 and 1024x1024).
  for (const codec of ['avc1.640028', 'avc1.4d0028', 'avc1.420028']) {
    const config = { codec, width, height, bitrate: 5_000_000, framerate: FPS, avc: { format: 'avc' } };
    try {
      if ((await VideoEncoder.isConfigSupported(config)).supported) return config;
    } catch (_) { /* try the next one */ }
  }
  return null;
}

async function audioConfig(sampleRate) {
  for (const [codec, muxCodec] of [['mp4a.40.2', 'aac'], ['opus', 'opus']]) {
    const config = { codec, sampleRate, numberOfChannels: 1, bitrate: 128_000 };
    try {
      if ((await AudioEncoder.isConfigSupported(config)).supported) return { config, muxCodec };
    } catch (_) { /* try the next one */ }
  }
  return null;
}

/** True when this browser can encode the reel with WebCodecs at this size. */
export async function webCodecsSupported(width, height, sampleRate) {
  if (!canUseWebCodecs()) return false;
  return Boolean((await videoConfig(width, height)) && (await audioConfig(sampleRate)));
}

const nextTick = () => new Promise((r) => setTimeout(r, 0));

/**
 * Encodes the reel. drawAt(ctx2d, t) paints the frame at time t; audio is the mono soundtrack.
 * Returns a Blob (video/mp4). Throws if WebCodecs can't encode at this size (use the fallback then).
 */
export async function exportWithWebCodecs({ width, height, duration, drawAt, audio, sampleRate, onProgress, signal }) {
  const vcfg = await videoConfig(width, height);
  const acfg = await audioConfig(sampleRate);
  if (!vcfg || !acfg) throw new Error('WebCodecs indisponible pour cette vidéo');

  const muxer = new Muxer({
    target: new ArrayBufferTarget(),
    video: { codec: 'avc', width, height, frameRate: FPS },
    audio: { codec: acfg.muxCodec, numberOfChannels: 1, sampleRate },
    fastStart: 'in-memory',
    firstTimestampBehavior: 'offset',
  });
  let failure = null;
  const venc = new VideoEncoder({ output: (c, m) => muxer.addVideoChunk(c, m), error: (e) => { failure = e; } });
  const aenc = new AudioEncoder({ output: (c, m) => muxer.addAudioChunk(c, m), error: (e) => { failure = e; } });
  venc.configure(vcfg);
  aenc.configure(acfg.config);

  // Audio first (fast), in blocks of 4096 samples.
  for (let off = 0; off < audio.length; off += 4096) {
    const n = Math.min(4096, audio.length - off);
    const data = new AudioData({ format: 'f32-planar', sampleRate, numberOfFrames: n, numberOfChannels: 1,
                                 timestamp: Math.round((off * 1e6) / sampleRate), data: audio.slice(off, off + n) });
    aenc.encode(data);
    data.close();
  }

  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  const frames = Math.ceil(duration * FPS);
  const frameUs = 1e6 / FPS;
  for (let i = 0; i < frames; i++) {
    if (signal?.aborted) throw new DOMException('Export annulé', 'AbortError');
    if (failure) throw failure;
    drawAt(ctx, Math.min(i / FPS, duration - 0.001));
    const frame = new VideoFrame(canvas, { timestamp: Math.round(i * frameUs), duration: Math.round(frameUs) });
    venc.encode(frame, { keyFrame: i % (FPS * 2) === 0 });
    frame.close();
    while (venc.encodeQueueSize > 6) await nextTick(); // let the encoder catch up (memory stays flat)
    if (i % 10 === 0) {
      onProgress?.(i / frames);
      await nextTick(); // keep the page responsive
    }
  }
  await venc.flush();
  await aenc.flush();
  if (failure) throw failure;
  venc.close();
  aenc.close();
  muxer.finalize();
  onProgress?.(1);
  return new Blob([muxer.target.buffer], { type: 'video/mp4' });
}

// ----------------------------- MediaRecorder fallback -----------------------------
export function pickRecorderMime() {
  const types = [
    'video/mp4;codecs=avc1.42E01E,mp4a.40.2', 'video/mp4;codecs=avc1,mp4a.40.2', 'video/mp4',
    'video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/webm',
  ];
  return types.find((t) => window.MediaRecorder?.isTypeSupported?.(t)) || '';
}

/**
 * MediaRecorder writes fragmented MP4 whose header says "duration 0", which some apps (galleries, Instagram)
 * reject or show as 0:00. Writes the real duration into mvhd / tkhd / mdhd / mehd, in place.
 */
export function fixMp4Duration(buf, seconds) {
  const v = new DataView(buf);
  let movieScale = 1000;
  const put = (off, ver, value) => {
    const n = Math.round(value);
    if (ver === 1) {
      v.setUint32(off, Math.floor(n / 2 ** 32));
      v.setUint32(off + 4, n >>> 0);
    } else v.setUint32(off, Math.min(n, 0xffffffff));
  };
  const walk = (start, end) => {
    let p = start;
    while (p + 8 <= end) {
      let size = v.getUint32(p);
      const type = String.fromCharCode(v.getUint8(p + 4), v.getUint8(p + 5), v.getUint8(p + 6), v.getUint8(p + 7));
      let hdr = 8;
      if (size === 1) { size = v.getUint32(p + 8) * 2 ** 32 + v.getUint32(p + 12); hdr = 16; }
      if (size === 0) size = end - p;
      if (size < hdr || p + size > end) return;
      const b = p + hdr;
      const ver = v.getUint8(b);
      if (['moov', 'trak', 'mdia', 'mvex'].includes(type)) walk(b, p + size);
      else if (type === 'mvhd') {
        movieScale = v.getUint32(ver === 1 ? b + 20 : b + 12);
        put(ver === 1 ? b + 24 : b + 16, ver, seconds * movieScale);
      } else if (type === 'tkhd') put(ver === 1 ? b + 28 : b + 20, ver, seconds * movieScale);
      else if (type === 'mdhd') {
        const scale = v.getUint32(ver === 1 ? b + 20 : b + 12);
        put(ver === 1 ? b + 24 : b + 16, ver, seconds * scale);
      } else if (type === 'mehd') put(b + 4, ver, seconds * movieScale);
      p += size;
    }
  };
  try { walk(0, buf.byteLength); } catch (_) { /* leave the file as recorded */ }
  return buf;
}

const u32 = (n) => [(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255];
const str4 = (s) => [...s].map((c) => c.charCodeAt(0));
function box(type, ...parts) {
  const body = parts.flatMap((p) => (p instanceof Uint8Array ? [p] : [Uint8Array.from(p)]));
  const size = 8 + body.reduce((a, p) => a + p.length, 0);
  const out = new Uint8Array(size);
  out.set([...u32(size), ...str4(type)], 0);
  let o = 8;
  for (const p of body) { out.set(p, o); o += p.length; }
  return out;
}
const fullBox = (type, version, flags, ...parts) => box(type, [version, (flags >> 16) & 255, (flags >> 8) & 255, flags & 255], ...parts);

export function readBoxes(bytes, start, end) {
  const v = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const list = [];
  let p = start;
  while (p + 8 <= end) {
    let size = v.getUint32(p);
    let hdr = 8;
    if (size === 1) { size = v.getUint32(p + 8) * 2 ** 32 + v.getUint32(p + 12); hdr = 16; }
    if (size === 0) size = end - p;
    if (size < hdr || p + size > end) throw new Error('bad box');
    list.push({ type: String.fromCharCode(...bytes.subarray(p + 4, p + 8)), start: p, body: p + hdr, end: p + size });
    p += size;
  }
  return list;
}

/** Rebuilds the MediaRecorder fragmented MP4 as a regular MP4. Returns null if the file is not fragmented. */
export function flattenMp4(buf) {
  const bytes = new Uint8Array(buf);
  const v = new DataView(buf);
  const top = readBoxes(bytes, 0, bytes.length);
  const ftyp = top.find((b) => b.type === 'ftyp');
  const moov = top.find((b) => b.type === 'moov');
  if (!ftyp || !moov || !top.some((b) => b.type === 'moof')) return null;
  const kids = (b) => readBoxes(bytes, b.body, b.end);
  const child = (b, t) => kids(b).find((k) => k.type === t);
  const raw = (b) => bytes.subarray(b.start, b.end);

  const moovKids = kids(moov);
  const trex = {};
  const mvex = moovKids.find((b) => b.type === 'mvex');
  if (mvex) for (const t of kids(mvex).filter((b) => b.type === 'trex')) {
    trex[v.getUint32(t.body + 4)] = { dur: v.getUint32(t.body + 12), size: v.getUint32(t.body + 16), flags: v.getUint32(t.body + 20) };
  }
  const tracks = {};
  for (const trak of moovKids.filter((b) => b.type === 'trak')) {
    const tkhd = child(trak, 'tkhd');
    const id = v.getUint32(tkhd.body + (bytes[tkhd.body] === 1 ? 20 : 12));
    tracks[id] = { trak, samples: [] };
  }
  for (const moof of top.filter((b) => b.type === 'moof')) {
    for (const traf of kids(moof).filter((b) => b.type === 'traf')) {
      const tfhd = child(traf, 'tfhd');
      const tf = v.getUint32(tfhd.body) & 0xffffff;
      const id = v.getUint32(tfhd.body + 4);
      const d = trex[id] || { dur: 0, size: 0, flags: 0 };
      let o = tfhd.body + 8;
      let base = moof.start;
      if (tf & 0x1) { base = v.getUint32(o) * 2 ** 32 + v.getUint32(o + 4); o += 8; }
      if (tf & 0x2) o += 4;
      let defDur = d.dur; let defSize = d.size; let defFlags = d.flags;
      if (tf & 0x8) { defDur = v.getUint32(o); o += 4; }
      if (tf & 0x10) { defSize = v.getUint32(o); o += 4; }
      if (tf & 0x20) { defFlags = v.getUint32(o); o += 4; }
      const track = tracks[id];
      if (!track) continue;
      for (const trun of kids(traf).filter((b) => b.type === 'trun')) {
        const ver = bytes[trun.body];
        const rf = v.getUint32(trun.body) & 0xffffff;
        const count = v.getUint32(trun.body + 4);
        let q = trun.body + 8;
        let pos = base;
        if (rf & 0x1) { pos = base + v.getInt32(q); q += 4; }
        let firstFlags = null;
        if (rf & 0x4) { firstFlags = v.getUint32(q); q += 4; }
        for (let i = 0; i < count; i++) {
          let dur = defDur; let size = defSize; let flags = i === 0 && firstFlags !== null ? firstFlags : defFlags; let cto = 0;
          if (rf & 0x100) { dur = v.getUint32(q); q += 4; }
          if (rf & 0x200) { size = v.getUint32(q); q += 4; }
          if (rf & 0x400) { flags = v.getUint32(q); q += 4; }
          if (rf & 0x800) { cto = ver === 0 ? v.getUint32(q) : v.getInt32(q); q += 4; }
          track.samples.push({ pos, size, dur, sync: !(flags & 0x10000), cto });
          pos += size;
        }
      }
    }
  }
  const mvhd = moovKids.find((b) => b.type === 'mvhd');
  const movieScale = v.getUint32(mvhd.body + (bytes[mvhd.body] === 1 ? 20 : 12));
  const order = Object.keys(tracks).map(Number).filter((id) => tracks[id].samples.length);
  if (!order.length) return null;
  for (const id of order) {
    const counts = {};
    for (const s of tracks[id].samples) if (s.dur) counts[s.dur] = (counts[s.dur] || 0) + 1;
    const usual = Number(Object.keys(counts).sort((a, b) => counts[b] - counts[a])[0] || 0);
    if (usual) for (const s of tracks[id].samples) if (!s.dur) s.dur = usual;
  }
  const build = (chunkOffsets) => {
    let movieDur = 0;
    const trakBoxes = order.map((id, ti) => {
      const { trak, samples } = tracks[id];
      const mdia = child(trak, 'mdia');
      const mdhd = child(mdia, 'mdhd');
      const scale = v.getUint32(mdhd.body + (bytes[mdhd.body] === 1 ? 20 : 12));
      const total = samples.reduce((a, s) => a + s.dur, 0);
      const inMovie = Math.round((total / scale) * movieScale);
      movieDur = Math.max(movieDur, inMovie);
      const minf = child(mdia, 'minf');
      const stbl = child(minf, 'stbl');
      const stts = [];
      for (const s of samples) {
        const last = stts[stts.length - 1];
        if (last && last[1] === s.dur) last[0]++; else stts.push([1, s.dur]);
      }
      const ctts = [];
      for (const s of samples) {
        const last = ctts[ctts.length - 1];
        if (last && last[1] === s.cto) last[0]++; else ctts.push([1, s.cto]);
      }
      const hasCtts = samples.some((s) => s.cto !== 0);
      const allSync = samples.every((s) => s.sync);
      const newStbl = box('stbl',
        raw(child(stbl, 'stsd')),
        fullBox('stts', 0, 0, u32(stts.length), stts.flatMap(([c, d]) => [...u32(c), ...u32(d)])),
        ...(hasCtts ? [fullBox('ctts', 1, 0, u32(ctts.length), ctts.flatMap(([c, o]) => [...u32(c), ...u32(o >>> 0)]))] : []),
        ...(allSync ? [] : [fullBox('stss', 0, 0, ...(() => {
          const idx = samples.map((s, i) => (s.sync ? i + 1 : 0)).filter(Boolean);
          return [u32(idx.length), idx.flatMap(u32)];
        })())]),
        fullBox('stsc', 0, 0, u32(1), u32(1), u32(samples.length), u32(1)),
        fullBox('stsz', 0, 0, u32(0), u32(samples.length), samples.flatMap((s) => u32(s.size))),
        fullBox('stco', 0, 0, u32(1), u32(chunkOffsets[ti])));
      const newMinf = box('minf', ...kids(minf).filter((b) => b.type !== 'stbl').map(raw), newStbl);
      const mdhdCopy = raw(mdhd).slice();
      const mv = new DataView(mdhdCopy.buffer);
      if (mdhdCopy[8] === 1) { mv.setUint32(32, Math.floor(total / 2 ** 32)); mv.setUint32(36, total >>> 0); } else mv.setUint32(24, total);
      const newMdia = box('mdia', mdhdCopy, ...kids(mdia).filter((b) => !['mdhd', 'minf'].includes(b.type)).map(raw), newMinf);
      const tkhd = child(trak, 'tkhd');
      const tkhdCopy = raw(tkhd).slice();
      const tv = new DataView(tkhdCopy.buffer);
      if (tkhdCopy[8] === 1) { tv.setUint32(36, Math.floor(inMovie / 2 ** 32)); tv.setUint32(40, inMovie >>> 0); } else tv.setUint32(28, inMovie);
      return box('trak', tkhdCopy, ...kids(trak).filter((b) => !['tkhd', 'mdia'].includes(b.type)).map(raw), newMdia);
    });
    const mvhdCopy = raw(mvhd).slice();
    const hv = new DataView(mvhdCopy.buffer);
    if (mvhdCopy[8] === 1) { hv.setUint32(32, Math.floor(movieDur / 2 ** 32)); hv.setUint32(36, movieDur >>> 0); } else hv.setUint32(24, movieDur);
    return box('moov', mvhdCopy, ...trakBoxes);
  };
  const sizes = order.map((id) => tracks[id].samples.reduce((a, s) => a + s.size, 0));
  const ftypBytes = raw(ftyp);
  const moovLen = build(order.map(() => 0)).length;
  const dataStart = ftypBytes.length + moovLen + 8;
  const offsets = [];
  let acc = dataStart;
  for (const s of sizes) { offsets.push(acc); acc += s; }
  const newMoov = build(offsets);
  const mdatSize = 8 + sizes.reduce((a, b) => a + b, 0);
  const out = new Uint8Array(ftypBytes.length + newMoov.length + mdatSize);
  out.set(ftypBytes, 0);
  out.set(newMoov, ftypBytes.length);
  out.set([...u32(mdatSize), ...str4('mdat')], ftypBytes.length + newMoov.length);
  let w = dataStart;
  for (const id of order) for (const s of tracks[id].samples) { out.set(bytes.subarray(s.pos, s.pos + s.size), w); w += s.size; }
  return out.buffer;
}

/** File name for a reel title. */
export function reelFileName(title, ext = 'mp4') {
  const base = String(title || 'vasco-video').replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '') || 'vasco-video';
  return `${base}.${ext}`;
}
