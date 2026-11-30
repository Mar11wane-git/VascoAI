"""
Smoke test of a running Vasco deployment: is it up, current and correctly configured?

    python scripts/smoke_test.py https://vasco-omega.vercel.app

Run after every deploy (deploy.ps1 does it) and every 30 minutes by the "Uptime" GitHub workflow, whose
failure e-mails the repository owner. Read-only: no account is created, nothing is written (the only side
effect is /api/health's hourly database housekeeping, which is meant to be triggered this way).
Exit code 0 when every check passes, 1 otherwise.
"""
from __future__ import annotations

import re
import sys
import time
from typing import Callable, List, Tuple

import httpx

HOST_BODY_LIMIT = 4_500_000  # Vercel


def _get(client: httpx.Client, url: str, **kw) -> httpx.Response:
    """GET with one retry: the first request after a quiet period may hit a cold start."""
    for attempt in (0, 1):
        try:
            return client.get(url, **kw)
        except httpx.HTTPError:
            if attempt:
                raise
            time.sleep(3)
    raise AssertionError("unreachable")


def run(base: str) -> List[Tuple[str, bool, str]]:
    base = base.rstrip("/")
    results: List[Tuple[str, bool, str]] = []
    serverless = ".vercel.app" in base or "vercel" in base

    def check(name: str, fn: Callable[[], str]) -> None:
        try:
            results.append((name, True, fn() or "ok"))
        except AssertionError as e:
            results.append((name, False, str(e)))
        except Exception as e:  # noqa: BLE001 - report any failure as a failed check
            results.append((name, False, f"{type(e).__name__}: {e}"))

    with httpx.Client(timeout=30, follow_redirects=False, headers={"User-Agent": "vasco-smoke-test"}) as c:
        state = {}

        def health() -> str:
            t = time.perf_counter()
            r = _get(c, f"{base}/api/health")
            ms = int((time.perf_counter() - t) * 1000)
            body = r.json()
            assert r.status_code == 200 and body.get("status") == "ok", f"HTTP {r.status_code} {body}"
            assert body["schema_version"] == body["schema_latest"], \
                f"migrations en retard : {body['schema_version']}/{body['schema_latest']}"
            return f"v{body.get('version')} · schéma {body['schema_version']}/{body['schema_latest']} · {ms} ms"

        def index() -> str:
            r = _get(c, f"{base}/")
            assert r.status_code == 200, f"HTTP {r.status_code}"
            m = re.search(r'/static/assets/index-[\w-]+\.js', r.text)
            assert m, "index.html ne référence aucun bundle /static/assets/index-*.js"
            state["js"] = m.group(0)
            assert "no-store" in r.headers.get("cache-control", ""), "index.html ne doit pas être mis en cache"
            missing = [h for h in ("x-content-type-options", "x-frame-options", "content-security-policy")
                       if h not in r.headers]
            assert not missing, f"en-têtes de sécurité absents : {missing}"
            if base.startswith("https://"):
                assert "strict-transport-security" in r.headers, "HSTS absent"
            return state["js"]

        def bundle() -> str:
            assert "js" in state, "pas de bundle à vérifier"
            r = _get(c, base + state["js"])
            assert r.status_code == 200, f"HTTP {r.status_code} (bundle introuvable : page et fichiers désynchronisés)"
            assert "javascript" in r.headers.get("content-type", ""), r.headers.get("content-type")
            cache = r.headers.get("cache-control", "")
            if serverless:
                assert "immutable" in cache, f"le bundle n'est pas mis en cache par le CDN ({cache!r})"
            return f"{len(r.content) // 1024} Ko · {cache or 'pas de Cache-Control'}"

        def models() -> str:
            r = _get(c, f"{base}/api/models")
            assert r.status_code == 200, f"HTTP {r.status_code}"
            providers = [p["id"] for p in r.json()["providers"]]
            assert "vasco_free" in providers, f"moteur gratuit absent : {providers}"
            return f"{len(providers)} fournisseurs"

        def upload_limits() -> str:
            r = _get(c, f"{base}/api/upload/config")
            assert r.status_code == 200, f"HTTP {r.status_code}"
            cfg = r.json()
            if serverless:
                assert cfg["max_request_bytes"] < HOST_BODY_LIMIT, f"limite au-dessus de celle de Vercel : {cfg}"
            return f"fichier ≤ {cfg['max_file_bytes'] // 1024} Ko · requête ≤ {cfg['max_request_bytes'] // 1024} Ko"

        def auth_enforced() -> str:
            r = c.post(f"{base}/api/agent/stream", json={"messages": [{"role": "user", "content": "x"}]})
            assert r.status_code == 401, f"agent sans session : HTTP {r.status_code} (attendu 401)"
            r = _get(c, f"{base}/api/conversations")
            assert r.status_code == 401, f"conversations sans session : HTTP {r.status_code} (attendu 401)"
            assert r.headers.get("x-request-id"), "X-Request-ID absent"
            return "401 sans session"

        check("API + base de données", health)
        check("Page d'accueil", index)
        check("Bundle JS (CDN)", bundle)
        check("Fournisseurs IA", models)
        check("Limites d'envoi", upload_limits)
        check("Authentification exigée", auth_enforced)
    return results


def main(argv: List[str]) -> int:
    base = argv[1] if len(argv) > 1 else "http://127.0.0.1:8000"
    results = run(base)
    width = max(len(n) for n, _, _ in results)
    print(f"Smoke test : {base}")
    for name, ok, detail in results:
        print(f"  {'OK  ' if ok else 'ECHEC'} {name.ljust(width)}  {detail}")
    failed = [n for n, ok, _ in results if not ok]
    print("Résultat :", "tout est bon." if not failed else f"{len(failed)} échec(s) : {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
