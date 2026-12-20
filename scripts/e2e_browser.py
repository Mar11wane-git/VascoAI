"""
End-to-end test in a real browser (headless Chrome or Edge, sound muted): the built web app, the API, the
database and the agent loop together, with scripts/fake_llm.py as the AI.

    python scripts/fake_llm.py 11500 &
    OLLAMA_BASE_URL=http://127.0.0.1:11500 python -m uvicorn backend.main:app --port 8000 &
    python scripts/e2e_browser.py http://127.0.0.1:8000 [--screenshot e2e.png]

Checks: sign-up, the engine list, sending a message with Enter, the tool card and the streamed answer,
no uncaught JavaScript error, the conversation saved to the account and still there after a reload.
Exit code 0 when everything passes.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import httpx
import websockets

CANDIDATES = [
    os.getenv("BROWSER_PATH", ""),
    shutil.which("google-chrome") or "", shutil.which("chromium") or "", shutil.which("chromium-browser") or "",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


class Page:
    def __init__(self, ws):
        self.ws, self.n, self.exceptions = ws, 0, []

    async def cmd(self, method, **params):
        self.n += 1
        my = self.n
        await self.ws.send(json.dumps({"id": my, "method": method, "params": params}))
        while True:
            m = json.loads(await asyncio.wait_for(self.ws.recv(), 60))
            if m.get("method") == "Runtime.exceptionThrown":
                d = m["params"]["exceptionDetails"]
                self.exceptions.append((d.get("exception") or {}).get("description") or d.get("text", ""))
            if m.get("id") == my:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    async def js(self, expr):
        r = await self.cmd("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if r.get("exceptionDetails"):
            raise RuntimeError(f"page script failed: {r['exceptionDetails'].get('text')}")
        return r.get("result", {}).get("value")

    async def wait(self, expr, seconds=30):
        deadline = time.time() + seconds
        while time.time() < deadline:
            v = await self.js(expr)
            if v:
                return v
            await asyncio.sleep(0.3)
        return None


async def run(base: str, browser: str, screenshot: str) -> list:
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(f"  {'OK   ' if ok else 'ECHEC'} {name}{' — ' + str(detail) if detail else ''}", flush=True)

    port = 9400 + os.getpid() % 500
    profile = tempfile.mkdtemp(prefix="vasco_e2e_")
    args = [browser, "--headless=new", "--mute-audio", "--no-first-run", "--no-default-browser-check",
            f"--remote-debugging-port={port}", f"--user-data-dir={profile}", "--window-size=1280,900", "about:blank"]
    if sys.platform.startswith("linux"):
        args.insert(1, "--no-sandbox")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        target = None
        for _ in range(100):
            try:
                target = next(t for t in httpx.get(f"http://127.0.0.1:{port}/json", timeout=2).json()
                              if t["type"] == "page" and t["url"] == "about:blank")
                break
            except Exception:
                await asyncio.sleep(0.2)
        if not target:
            raise SystemExit("browser did not start")
        async with websockets.connect(target["webSocketDebuggerUrl"], max_size=2 ** 26) as ws:
            p = Page(ws)
            await p.cmd("Runtime.enable")
            await p.cmd("Page.enable")
            await p.cmd("Page.navigate", url=base + "/")
            check("page d'accueil (connexion)", await p.wait("!!document.querySelector('.auth-screen')"))

            email = f"e2e.{uuid.uuid4().hex[:10]}@example.com"
            status = await p.js(f"""fetch('/api/auth/register', {{method: 'POST', credentials: 'same-origin',
                headers: {{'Content-Type': 'application/json'}},
                body: JSON.stringify({{name: 'E2E Test', email: '{email}', password: 'Vasco-E2E-Pw-2026!'}})}})
                .then(r => r.status)""")
            check("inscription", status == 200, status)
            await p.js("localStorage.setItem('vasco_provider', 'ollama'); localStorage.setItem('vasco_model', "
                       "'vasco-e2e:latest'); true")
            await p.cmd("Page.reload")
            check("application chargée", await p.wait("!!document.querySelector('textarea')"))
            check("pas d'entrée d'installation (PWA off)", not await p.js("!!document.querySelector('.install-entry')"))
            models = await p.js("fetch('/api/models').then(r => r.json()).then(d => d.providers.map(p => p.id))")
            check("moteur de test disponible", "ollama" in (models or []), models)
            uid = await p.js("JSON.parse(localStorage.getItem('vasco_user') || '{}').id")
            await p.wait(f"!!localStorage.getItem('vasco_sync_since_{uid}')", 15)  # first sync done

            await p.js("document.querySelector('textarea').focus(); true")
            await p.cmd("Input.insertText", text="Combien font 6 fois 7 ?")
            await p.cmd("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter",
                        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
            await p.cmd("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter",
                        windowsVirtualKeyCode=13, nativeVirtualKeyCode=13)
            card = await p.wait("[...document.querySelectorAll('.tool-card-head')].map(e => e.innerText)"
                                ".find(t => /6\\s*\\*\\s*7|6\\*7/.test(t))", 40)
            check("carte d'outil (calculatrice)", card, (card or "").replace("\n", " ")[:80])
            answer = await p.wait("document.body.innerText.includes('Le résultat est 42.')", 40)
            check("réponse de l'agent affichée", answer)
            check("aucun écran planté", not await p.js("!!document.querySelector('.error-boundary')"))

            saved = await p.wait("""fetch('/api/conversations').then(r => r.json())
                .then(d => d.conversations.some(c => JSON.stringify(c.messages).includes('Le résultat est 42.')))""", 20)
            check("discussion enregistrée sur le compte", saved)
            await p.cmd("Page.reload")
            await p.wait("!!document.querySelector('textarea')")
            kept = await p.wait("document.body.innerText.includes('Combien font 6 fois 7')", 15)
            check("discussion toujours là après rechargement", kept)

            if screenshot:
                shot = await p.cmd("Page.captureScreenshot", format="png")
                with open(screenshot, "wb") as f:
                    f.write(base64.b64decode(shot["data"]))
            check("aucune erreur JavaScript", not p.exceptions, p.exceptions[:2])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base", nargs="?", default="http://127.0.0.1:8000")
    ap.add_argument("--screenshot", default="")
    args = ap.parse_args()
    browser = next((c for c in CANDIDATES if c and os.path.exists(c)), None)
    if not browser:
        print("No Chrome/Edge found (set BROWSER_PATH).")
        return 2
    print(f"E2E navigateur : {args.base} ({os.path.basename(browser)})")
    results = asyncio.run(run(args.base.rstrip("/"), browser, args.screenshot))
    failed = [n for n, ok, _ in results if not ok]
    print("Résultat :", "tout est bon." if not failed else f"{len(failed)} échec(s) : {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
