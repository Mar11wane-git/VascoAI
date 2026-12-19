import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App.jsx';
import ErrorBoundary from './components/ErrorBoundary.jsx';
import { installGlobalErrorHandlers } from './lib/errorReporting.js';
import { initPwa } from './lib/pwa.js';
import { consumeBetaFragment } from './lib/pwaBootstrap.js';
import { captureInstallPrompt } from './lib/installApp.js';
import './styles.css';
import './agent.css';
import './theme.css';
import './modern.css';
import './profile.css';
import './design.css';
import './voice.css';
import './install.css';

// First: a tester invite link (#pwa-beta=… / #pwa-install=…) leaves the address bar at once.
consumeBetaFragment();
// Chrome may offer installation before React mounts: keep the prompt for « Télécharger l'app ».
captureInstallPrompt();
installGlobalErrorHandlers();

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </React.StrictMode>
);

initPwa();
