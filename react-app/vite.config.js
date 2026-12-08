import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import crypto from 'crypto';
import fs from 'fs';
import net from 'net';
import path from 'path';
import { spawn } from 'child_process';
import { fileURLToPath } from 'url';

const here = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(here, '..');
const BACKEND_PORT = 8000;

/** Python of the project's virtualenv on Windows, Linux and macOS; VASCO_PYTHON overrides it. */
function pythonExecutable() {
  if (process.env.VASCO_PYTHON) return process.env.VASCO_PYTHON;
  const candidates = process.platform === 'win32'
    ? [path.join(rootDir, '.venv', 'Scripts', 'python.exe'), path.join(rootDir, 'venv', 'Scripts', 'python.exe')]
    : [path.join(rootDir, '.venv', 'bin', 'python'), path.join(rootDir, 'venv', 'bin', 'python')];
  return candidates.find((p) => fs.existsSync(p)) || (process.platform === 'win32' ? 'python' : 'python3');
}

/** `npm run dev` also starts the FastAPI backend when nothing listens on port 8000 yet (and stops it after). */
function autoStartFastApiBackend() {
  let backend = null;
  const stop = () => {
    if (backend && !backend.killed) {
      try { backend.kill(); } catch (_) {}
    }
  };
  return {
    name: 'vasco-auto-fastapi-backend',
    apply: 'serve',
    configureServer(server) {
      const socket = new net.Socket();
      socket.setTimeout(600);
      socket.once('connect', () => socket.destroy()); // already running
      const start = () => {
        socket.destroy();
        if (backend) return;
        const python = pythonExecutable();
        console.log(`\n🚀 [Vasco] Démarrage du backend FastAPI sur http://127.0.0.1:${BACKEND_PORT} (${python})…`);
        backend = spawn(python, ['-m', 'uvicorn', 'backend.main:app', '--host', '127.0.0.1', '--port', String(BACKEND_PORT)],
          { cwd: rootDir, stdio: 'inherit', windowsHide: true });
        backend.on('error', (err) => console.error(`[Vasco] Backend non démarré (${err.message}). Lancez-le à la main : python run.py`));
      };
      socket.once('error', start);
      socket.once('timeout', start);
      socket.connect(BACKEND_PORT, '127.0.0.1');
      server.httpServer?.once('close', stop);
      process.once('exit', stop);
      process.once('SIGINT', () => { stop(); process.exit(0); });
      process.once('SIGTERM', () => { stop(); process.exit(0); });
    },
  };
}

/** After `vite build`: stamps frontend/sw.js with the first 12 hex characters of the SHA-256 of
 * frontend/index.html, the worker's own source and frontend/offline.html, so any change to the page, the
 * worker or the offline page gets a fresh worker cache, and identical builds give identical workers. */
function stampServiceWorker() {
  return {
    name: 'vasco-stamp-service-worker',
    apply: 'build',
    closeBundle() {
      const outDir = path.resolve(here, '../frontend');
      const swPath = path.join(outDir, 'sw.js');
      if (!fs.existsSync(swPath)) return;
      // Line endings removed first: a Windows build and a Linux build of the same commit get the same id.
      const lf = (file) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '').replace(/\r/g, '');
      const source = fs.readFileSync(swPath, 'utf8');
      const buildId = crypto.createHash('sha256')
        .update(lf(path.join(outDir, 'index.html')))
        .update(source.replace(/\r/g, ''))
        .update(lf(path.join(outDir, 'offline.html')))
        .digest('hex').slice(0, 12);
      fs.writeFileSync(swPath, source.replaceAll('__VASCO_BUILD_ID__', buildId));
    },
  };
}

export default defineConfig(({ command }) => ({
  plugins: [react(), autoStartFastApiBackend(), stampServiceWorker()],
  base: command === 'build' ? '/static/' : '/',
  build: {
    outDir: path.resolve(here, '../frontend'),
    emptyOutDir: true,
    rollupOptions: {
      output: {
        // Libraries in their own files: they change rarely, so after a deploy returning visitors only
        // download the app's code again (every /static/assets file is cached for a year by the CDN).
        manualChunks: {
          react: ['react', 'react-dom'],
          vendor: ['framer-motion', 'lucide-react', 'marked', 'dompurify', 'highlight.js/lib/common'],
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${BACKEND_PORT}`,
        changeOrigin: true,
        ws: true, // /api/voice/live (voice mode WebSocket)
      },
    },
  },
}));
