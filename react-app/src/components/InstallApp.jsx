// « Télécharger l'app »: the sidebar entry, the one-time phone banner and the install sheets
// (iPhone Safari, other iPhone browsers, Android, desktop QR). Nothing renders while the PWA flag is off.
import React, { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import { Check, Copy, MoreHorizontal, MoreVertical, PlusSquare, Share, Smartphone, X } from 'lucide-react';
import { currentInstallTarget, dismissBanner, getInstallPrompt, qrUrl, sheetFor, sheetKeyHandler, shouldShowBanner } from '../lib/installApp.js';
import { qrPath } from '../lib/qr.js';

// ------------------------------------------------------------------ shared state
// One tiny store, so the entry (sidebar) and the banner (chat area) open the same sheet host.
let openSheet = null;
const sheetListeners = new Set();
function setSheet(value) {
  openSheet = value;
  sheetListeners.forEach((cb) => cb());
}
const subscribeSheet = (cb) => {
  sheetListeners.add(cb);
  return () => sheetListeners.delete(cb);
};
const useSheet = () => useSyncExternalStore(subscribeSheet, () => openSheet, () => null);

const noopSubscribe = () => () => {};
function usePromptState() {
  const prompt = getInstallPrompt();
  const available = useSyncExternalStore(prompt ? prompt.subscribe : noopSubscribe, () => Boolean(prompt?.available()));
  const installed = useSyncExternalStore(prompt ? prompt.subscribe : noopSubscribe, () => Boolean(prompt?.installed()));
  return { available, installed };
}

function useInstallTarget() {
  const [target] = useState(() => currentInstallTarget());
  return target;
}

function safeStorage() {
  try {
    return window.localStorage;
  } catch (_) {
    return null;
  }
}

/** What a tap on « Télécharger l'app » or « Installer » does, for this visitor. */
async function startInstall(target) {
  if (target === 'android') {
    const prompt = getInstallPrompt();
    if (prompt?.available()) {
      const outcome = await prompt.prompt();
      if (outcome !== 'unavailable') return; // accepted: Chrome installs; dismissed: the visitor said no
    }
  }
  setSheet(sheetFor(target));
}

// ------------------------------------------------------------------ sidebar entry
export function InstallAppEntry() {
  const target = useInstallTarget();
  const { installed } = usePromptState();
  if (target === 'none' || installed) return null;
  return (
    <button type="button" className="footer-btn install-entry" onClick={() => startInstall(target)}>
      <span className="footer-btn-icon install-entry-icon"><Smartphone size={16} /></span>
      <div className="footer-btn-text">
        <strong>Télécharger l'app</strong>
        <small>iPhone, Android</small>
      </div>
    </button>
  );
}

// ------------------------------------------------------------------ one-time banner (phones)
export function InstallBanner() {
  const target = useInstallTarget();
  const { installed } = usePromptState();
  const [visible, setVisible] = useState(() => shouldShowBanner(target, safeStorage()));
  if (!visible || installed) return null;
  const close = () => {
    dismissBanner(safeStorage());
    setVisible(false);
  };
  return (
    <motion.div
      className="install-banner"
      role="region"
      aria-label="Installer l'application"
      initial={{ opacity: 0, y: -8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ type: 'spring', stiffness: 380, damping: 30, delay: 0.6 }}
    >
      <span className="install-banner-icon"><Smartphone size={18} /></span>
      <span className="install-banner-text">Vasco wlla app 3la tilifonek</span>
      <button
        type="button"
        className="install-banner-cta"
        onClick={() => {
          close();
          startInstall(target);
        }}
      >
        Installer
      </button>
      <button type="button" className="install-banner-close" onClick={close} aria-label="Fermer">
        <X size={16} />
      </button>
    </motion.div>
  );
}

// ------------------------------------------------------------------ sheets
function Step({ n, icon, children }) {
  return (
    <li className="install-step">
      <span className="install-step-n">{n}</span>
      <span className="install-step-text">{children}</span>
      {icon && <span className="install-step-icon">{icon}</span>}
    </li>
  );
}

function IosSteps({ safari }) {
  return (
    <ol className="install-steps">
      {safari ? (
        <Step n={1} icon={<MoreHorizontal size={18} />}>
          Touchez <b>⋯</b> en bas, puis <b>Partager</b>
          <small>Sur iOS 18 et avant : le bouton <Share size={13} className="inline-icon" /> en bas</small>
        </Step>
      ) : (
        <Step n={1} icon={<Share size={18} />}>
          Touchez le bouton <b>Partager</b> <Share size={13} className="inline-icon" /> du navigateur
          <small>Souvent dans la barre d'adresse, ou dans le menu ⋯</small>
        </Step>
      )}
      <Step n={2} icon={<PlusSquare size={18} />}>Choisissez <b>« Sur l'écran d'accueil »</b></Step>
      <Step n={3}>Touchez <b>Ajouter</b> : Vasco apparaît sur votre écran d'accueil</Step>
    </ol>
  );
}

function AndroidSteps() {
  return (
    <ol className="install-steps">
      <Step n={1} icon={<MoreVertical size={18} />}>Touchez <b>⋮</b> en haut à droite de Chrome</Step>
      <Step n={2}>Choisissez <b>« Installer l'application »</b> <small>ou « Ajouter à l'écran d'accueil »</small></Step>
      <Step n={3}>Touchez <b>Installer</b> : Vasco s'ouvre comme une app</Step>
    </ol>
  );
}

function CopyAddress() {
  const [copied, setCopied] = useState(false);
  const url = qrUrl(window.location);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
    } catch (_) {
      setCopied(false);
    }
  };
  return (
    <div className="install-copy">
      <code className="install-copy-url">{url}</code>
      <button type="button" className="install-copy-btn" onClick={copy}>
        {copied ? <Check size={15} /> : <Copy size={15} />}
        {copied ? 'Copié' : 'Copier'}
      </button>
    </div>
  );
}

function QrCode() {
  const [qr] = useState(() => {
    try {
      return qrPath(qrUrl(window.location));
    } catch (_) {
      return null;
    }
  });
  if (!qr) return null;
  return (
    <div className="install-qr">
      <svg viewBox={`-2 -2 ${qr.size + 4} ${qr.size + 4}`} width="200" height="200" role="img" aria-label="QR code du site Vasco" shapeRendering="crispEdges">
        <rect x="-2" y="-2" width={qr.size + 4} height={qr.size + 4} fill="#fff" />
        <path d={qr.d} fill="#0b0a16" />
      </svg>
    </div>
  );
}

function IosSheetBody({ safari }) {
  return (
    <>
      <IosSteps safari={safari} />
      <details className="install-fallback">
        <summary>Pas de bouton Partager ? Ouvrez Vasco dans Safari</summary>
        <CopyAddress />
      </details>
    </>
  );
}

const SHEETS = {
  'ios-safari': { title: 'Installer sur iPhone', body: () => <IosSheetBody safari />, arrow: true },
  'ios-other-steps': { title: 'Installer sur iPhone', body: () => <IosSheetBody safari={false} /> },
  android: { title: 'Installer sur Android', body: () => <AndroidSteps /> },
  desktop: {
    title: 'Vasco sur votre téléphone',
    body: () => (
      <>
        <QrCode />
        <p className="install-lead install-center">Scannez avec l'appareil photo, puis suivez les étapes sur le téléphone.</p>
      </>
    ),
  },
};

export function InstallSheetHost() {
  const sheet = useSheet();
  const closeRef = useRef(null);
  const def = sheet ? SHEETS[sheet] : null;

  useEffect(() => {
    if (!def) return undefined;
    closeRef.current?.focus();
    // Capture phase + preventDefault: the app's own Escape (which stops the answer being written) skips it.
    const onKey = sheetKeyHandler(() => setSheet(null));
    window.addEventListener('keydown', onKey, { capture: true });
    return () => window.removeEventListener('keydown', onKey, { capture: true });
  }, [def]);

  return (
    <AnimatePresence>
      {def && (
        <motion.div
          className={`install-backdrop ${sheet === 'desktop' ? 'is-centered' : ''}`}
          onClick={() => setSheet(null)}
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
        >
          <motion.div
            className="install-sheet"
            role="dialog"
            aria-modal="true"
            aria-labelledby="install-sheet-title"
            onClick={(e) => e.stopPropagation()}
            initial={{ y: 40, opacity: 0 }}
            animate={{ y: 0, opacity: 1 }}
            exit={{ y: 30, opacity: 0 }}
            transition={{ type: 'spring', stiffness: 380, damping: 32 }}
          >
            <div className="install-sheet-head">
              <span className="install-sheet-badge"><Smartphone size={18} /></span>
              <h2 id="install-sheet-title">{def.title}</h2>
              <button ref={closeRef} type="button" className="icon-btn install-sheet-close" onClick={() => setSheet(null)} aria-label="Fermer">
                <X size={18} />
              </button>
            </div>
            {def.body()}
          </motion.div>
          {def.arrow && (
            <div className="install-arrow" aria-hidden="true">
              <span>Le bouton est ici, en bas</span>
              <svg width="28" height="34" viewBox="0 0 28 34"><path d="M14 2v26M4 19l10 10 10-10" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" /></svg>
            </div>
          )}
        </motion.div>
      )}
    </AnimatePresence>
  );
}
