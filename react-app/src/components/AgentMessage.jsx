import React, { Suspense, lazy, useEffect, useMemo, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import {
  AlertTriangle, Brain, Check, ChevronDown, Copy, Info, RefreshCw, Square, Volume2, X, Zap,
} from 'lucide-react';
import { renderMarkdown } from '../lib/markdown.js';
import { toolIcon } from '../lib/icons.js';
// The video player (and its MP4 encoder) is downloaded only when a conversation contains a video.
const ReelPlayer = lazy(() => import('./ReelPlayer.jsx'));

const ease = [0.22, 1, 0.36, 1];

function CopyButton({ text, onCopy }) {
  const [done, setDone] = useState(false);
  return (
    <button
      className="msg-action-btn"
      onClick={() => {
        onCopy(text);
        setDone(true);
        setTimeout(() => setDone(false), 1600);
      }}
    >
      {done ? <Check size={14} /> : <Copy size={14} />}
      <span>{done ? 'Copié' : 'Copier'}</span>
    </button>
  );
}

/**
 * Reveals streamed text progressively instead of in the bursts the network delivers.
 * The reveal speed adapts to the backlog (it always catches up within ~1/4 s), and the
 * Markdown is re-rendered at most ~30 times per second.
 */
function useSmoothText(target, streaming) {
  // Messages loaded from history are shown at once; only live text is animated.
  const [shown, setShown] = useState(() => (streaming ? '' : target));
  const shownRef = useRef(shown);
  const targetRef = useRef(target);
  const rafRef = useRef(0);
  targetRef.current = target;

  useEffect(() => {
    if (rafRef.current || shownRef.current === target) return;
    let last = 0;
    let lastRender = 0;
    const tick = (now) => {
      const goal = targetRef.current;
      let cur = shownRef.current;
      if (!goal.startsWith(cur)) cur = ''; // text was replaced: restart the reveal
      const backlog = goal.length - cur.length;
      if (backlog <= 0) {
        rafRef.current = 0; // caught up: sleep until new text arrives
        return;
      }
      const dt = last ? Math.min(now - last, 64) : 16;
      // ~45 chars/s minimum, or the whole backlog in ~250 ms when far behind.
      const step = Math.max(1, Math.round(Math.max(45 / 1000, backlog / 250) * dt));
      shownRef.current = goal.slice(0, cur.length + step);
      if (now - lastRender >= 33 || shownRef.current.length === goal.length) {
        lastRender = now;
        setShown(shownRef.current);
      }
      last = now;
      rafRef.current = requestAnimationFrame(tick);
    };
    rafRef.current = requestAnimationFrame(tick);
  }, [target, streaming]);

  useEffect(() => () => cancelAnimationFrame(rafRef.current), []);

  return shown;
}

function argSummary(name, args = {}) {
  if (!args || typeof args !== 'object') return '';
  if (args.query) return `« ${args.query} »`;
  if (args.url) {
    try {
      const u = new URL(args.url);
      return u.hostname.replace(/^www\./, '') + (u.pathname.length > 1 ? u.pathname.slice(0, 40) : '');
    } catch {
      return String(args.url).slice(0, 60);
    }
  }
  if (args.expression) return args.expression;
  if (args.code) return String(args.code).split('\n').find((l) => l.trim()) || 'script';
  if (args.prompt) return String(args.prompt).slice(0, 80);
  if (args.title) return `« ${String(args.title).slice(0, 60)} »`;
  if (args.timezone) return args.timezone;
  return name === 'get_datetime' ? 'heure actuelle' : '';
}

function formatMs(ms) {
  if (ms == null) return '';
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

function Markdown({ text, streaming }) {
  const visible = useSmoothText(text || '', Boolean(streaming));
  const html = useMemo(() => renderMarkdown(visible), [visible]);
  return (
    <div className={`msg-bubble agent-text ${streaming ? 'is-streaming' : ''}`} dir="auto">
      <div dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  );
}

function ThinkingBlock({ text, active }) {
  const [open, setOpen] = useState(null);
  const isOpen = open === null ? active : open;
  const words = text.trim().split(/\s+/).length;
  return (
    <motion.div
      className={`agent-thinking ${active ? 'active' : ''}`}
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.25, ease }}
    >
      <button type="button" className="agent-thinking-head" onClick={() => setOpen(!isOpen)}>
        <span className={`thinking-icon ${active ? 'pulse' : ''}`}><Brain size={15} /></span>
        <span className={active ? 'shimmer-text' : ''}>{active ? 'Réflexion en cours…' : 'Réflexion'}</span>
        <span className="agent-muted">{words} mots</span>
        <ChevronDown size={15} className={`chev ${isOpen ? 'open' : ''}`} />
      </button>
      <AnimatePresence initial={false}>
        {isOpen && (
          <motion.div
            className="agent-thinking-body"
            dir="auto"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.22, ease }}
          >
            {text}
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}

function ToolCard({ part, onOpenImage }) {
  const [open, setOpen] = useState(false);
  const status = part.status || 'running';
  const Icon = toolIcon(part.name);
  return (
    <motion.div
      className={`tool-card status-${status}`}
      initial={{ opacity: 0, y: 6, scale: 0.98 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      transition={{ duration: 0.25, ease }}
    >
      <button type="button" className="tool-card-head" onClick={() => setOpen(!open)}>
        <span className="tool-card-icon"><Icon size={15} /></span>
        <span className={`tool-card-label ${status === 'running' ? 'shimmer-text' : ''}`}>{part.label || part.name}</span>
        <span className="tool-card-arg" dir="auto">{argSummary(part.name, part.args)}</span>
        <span className="tool-card-meta">
          {status === 'running' ? (
            <span className="tool-spinner" aria-label="En cours" />
          ) : (
            <>
              <span className="tool-card-summary">{part.summary}</span>
              <span className="tool-card-time">{formatMs(part.duration_ms)}</span>
              <span className={`tool-status-dot ${status}`}>
                {status === 'ok' ? <Check size={11} strokeWidth={3} /> : <X size={11} strokeWidth={3} />}
              </span>
            </>
          )}
          <ChevronDown size={14} className={`chev ${open ? 'open' : ''}`} />
        </span>
      </button>
      {part.image_url && status !== 'running' && (
        <img className="tool-card-image" src={part.image_url} alt={part.args?.prompt || 'image'}
             loading="lazy" onClick={() => onOpenImage?.(part.image_url)} />
      )}
      {part.video && status === 'ok' && (
        <Suspense fallback={<div className="reel-loading">Chargement du lecteur vidéo…</div>}>
          <ReelPlayer video={part.video} />
        </Suspense>
      )}
      {open && (
        <div className="tool-card-body">
          <div className="tool-card-section-title">Arguments</div>
          <pre>{JSON.stringify(part.args || {}, null, 2)}</pre>
          {part.preview && (
            <>
              <div className="tool-card-section-title">Résultat</div>
              <pre dir="auto">{part.preview}</pre>
            </>
          )}
        </div>
      )}
    </motion.div>
  );
}

function Sources({ sources }) {
  if (!sources?.length) return null;
  return (
    <div className="agent-sources">
      <div className="agent-sources-title">Sources</div>
      <div className="agent-sources-list">
        {sources.map((s, i) => {
          let host = s.source;
          try {
            host = host || new URL(s.url).hostname.replace(/^www\./, '');
          } catch {}
          return (
            <a key={i} href={s.url} target="_blank" rel="noopener noreferrer" className="agent-source" title={s.title}>
              <span className="agent-source-num">{i + 1}</span>
              <span className="agent-source-text">
                <strong>{s.title}</strong>
                <small>{host}</small>
              </span>
            </a>
          );
        })}
      </div>
    </div>
  );
}

/** Seconds since `since`, ticking once a second while `active`. */
function useElapsed(since, active) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return undefined;
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [active]);
  return since ? Math.max(0, Math.round((now - since) / 1000)) : null;
}

// Errors the free engine can get around (the chosen provider's key, quota or availability).
const SWITCHABLE = new Set(['auth', 'quota', 'rate_limit', 'overloaded', 'server', 'timeout', 'not_found', 'config']);

function ErrorBlock({ msg, isLast, onRegenerate, onRetryWithFree }) {
  const canSwitch = SWITCHABLE.has(msg.errorCode) && msg.provider && msg.provider !== 'vasco_free';
  return (
    <div className="agent-error" role="alert">
      <div className="agent-error-text"><AlertTriangle size={15} /> <span>{msg.error}</span></div>
      {isLast && (onRegenerate || onRetryWithFree) && (
        <div className="agent-error-actions">
          {onRegenerate && (
            <button className="msg-action-btn" onClick={onRegenerate}>
              <RefreshCw size={14} /><span>Réessayer{msg.retryAfter ? ` (dans ${Math.ceil(msg.retryAfter)} s)` : ''}</span>
            </button>
          )}
          {canSwitch && onRetryWithFree && (
            <button className="msg-action-btn" onClick={onRetryWithFree}>
              <Zap size={14} /><span>Essayer avec Vasco Cloud</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
}

export default function AgentMessage({ msg, isLast, onCopy, onSpeak, onRegenerate, onRetryWithFree, onOpenImage }) {
  const streaming = msg.status === 'streaming';
  const parts = msg.parts;
  const elapsed = useElapsed(msg.startedAt, streaming);

  // Legacy messages (before the agent upgrade) have no parts.
  if (!parts) {
    return (
      <>
        {msg.reasoning && <ThinkingBlock text={msg.reasoning} active={false} />}
        <Markdown text={msg.content} />
        <Sources sources={msg.sources} />
        <div className="msg-actions">
          <CopyButton text={msg.content} onCopy={onCopy} />
          <button className="msg-action-btn" onClick={() => onSpeak(msg.content)}><Volume2 size={14} /><span>Écouter</span></button>
        </div>
      </>
    );
  }

  const lastIdx = parts.length - 1;
  const showWaiting =
    streaming &&
    (Boolean(msg.statusText) || parts.length === 0 || (parts[lastIdx].type === 'tool' && parts[lastIdx].status !== 'running'));
  const toolCount = parts.filter((p) => p.type === 'tool').length;
  const progress = [
    msg.step > 1 ? `étape ${msg.step}` : '',
    toolCount ? `${toolCount} outil${toolCount > 1 ? 's' : ''}` : '',
    elapsed >= 2 ? `${elapsed} s` : '',
  ].filter(Boolean).join(' · ');

  return (
    <>
      <div className="agent-timeline">
        {parts.map((p, i) => {
          if (p.type === 'reasoning') return <ThinkingBlock key={i} text={p.text} active={streaming && i === lastIdx} />;
          if (p.type === 'tool') return <ToolCard key={p.id || i} part={p} onOpenImage={onOpenImage} />;
          if (p.type === 'notice') return <div key={i} className="agent-notice"><Info size={14} /> {p.text}</div>;
          return <Markdown key={i} text={p.text} streaming={streaming && i === lastIdx} />;
        })}
        {showWaiting && (
          <motion.div className="agent-working" initial={{ opacity: 0 }} animate={{ opacity: 1 }} aria-live="polite">
            <span className="agent-orb" aria-hidden="true" />
            <span className="shimmer-text">{msg.statusText || (parts.length ? 'Analyse des résultats…' : 'Vasco réfléchit…')}</span>
            {progress && <span className="agent-progress">{progress}</span>}
          </motion.div>
        )}
        {streaming && !showWaiting && progress && (
          <div className="agent-progress agent-progress-inline" aria-hidden="true">{progress} · Échap pour arrêter</div>
        )}
        {msg.status === 'error' && (
          <ErrorBlock msg={msg} isLast={isLast} onRegenerate={onRegenerate} onRetryWithFree={onRetryWithFree} />
        )}
        {msg.status === 'stopped' && <div className="agent-notice"><Square size={12} /> Génération arrêtée.</div>}
      </div>

      {!streaming && <Sources sources={msg.sources} />}

      {!streaming && (
        <motion.div className="msg-actions" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.1 }}>
          <CopyButton text={msg.content} onCopy={onCopy} />
          {msg.content && (
            <button className="msg-action-btn" onClick={() => onSpeak(msg.content)}><Volume2 size={14} /><span>Écouter</span></button>
          )}
          {isLast && onRegenerate && msg.status !== 'error' && (
            <button className="msg-action-btn" onClick={onRegenerate}><RefreshCw size={14} /><span>Régénérer</span></button>
          )}
          {msg.stats && (
            <span className="agent-stats">
              {msg.stats.steps} étape{msg.stats.steps > 1 ? 's' : ''} · {msg.stats.tool_calls} outil{msg.stats.tool_calls > 1 ? 's' : ''} · {formatMs(msg.stats.elapsed_ms)}
            </span>
          )}
        </motion.div>
      )}
    </>
  );
}
