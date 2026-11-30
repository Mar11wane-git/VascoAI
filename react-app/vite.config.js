import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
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

export default defineConfig(({ command }) => ({
  plugins: [react(), autoStartFastApiBackend()],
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
