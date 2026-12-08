import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import time
import urllib.parse
import uuid
from html import escape as html_escape
from http.cookies import SimpleCookie

import httpx
from contextlib import asynccontextmanager
from typing import List, Dict, Any, Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Header, WebSocket, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, RedirectResponse, HTMLResponse, StreamingResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders

from backend.file_processor import normalize_attachments, process_uploaded_file
from backend.web_search import (
    perform_web_search,
    format_search_results_for_prompt,
    should_run_live_search,
)
from backend.darija import synthesize_speech_mp3, synthesize_speech_timed, detect_conversation_language
from backend.voice import VoiceError, server_stt_available, transcribe_audio, voice_reply
from backend.live import handle_live, live_available, create_live_token, run_live_tool
from backend.images import ImageError, engine_status as image_engine_status, fetch_image, verify as verify_image
from backend.auth import (
    register_email_user,
    login_email_user,
    oauth_upsert_user,
    get_user_by_token,
    logout_token,
    build_google_authorize_url,
    exchange_google_code_for_session,
    build_github_authorize_url,
    exchange_github_code_for_session,
    start_github_device_flow,
    poll_github_device_flow,
    can_manage_server_keys,
    COMPLETED_OAUTH_STATES,
    APP_URL,
    IS_LOCAL,
    SESSION_MAX_IDLE_DAYS,
)
from backend import security
from backend.security import RateLimited
from backend.agent import runs as agent_runs
from backend import hosting, maintenance, migrations, monitoring, pwa, storage, videos
from backend.observability import RequestLogMiddleware, log_event, setup_logging

setup_logging()
from backend.ai_providers import (
    PROVIDERS_CATALOG,
    get_api_keys_status,
    save_api_keys,
    generate_vasco_response,
)
from backend.agent.runner import run_agent
from backend.agent.tools import tools_catalog, code_execution_enabled
from backend import db
from backend import profile as profiles
from backend import conversations


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await run_in_threadpool(db.init_db)  # also applies pending migrations
        print(f"[Vasco] Base de données prête : {db.describe()}")
        await run_in_threadpool(maintenance.run_if_due)
    except db.DatabaseError as e:
        # Serve anyway: the schema is created on the first query once the database is reachable.
        print(f"[Vasco] ⚠️ Base de données indisponible au démarrage : {e}")
    yield


app = FastAPI(
    title="Vasco AI Agent API",
    description="Agent IA autonome multimodal : outils, recherche web, streaming temps réel (Darija, Français, Anglais, Arabe)",
    version="4.1.0",
    lifespan=lifespan,
)

def _allowed_origins() -> List[str]:
    """The browser app is served by this same server, so cross-origin calls are only needed for
    extra front-ends listed in CORS_ORIGINS (and the Vite dev server on a local install)."""
    origins = {APP_URL}
    origins |= {o.strip().rstrip("/") for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()}
    if IS_LOCAL:
        origins |= {"http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:8000", "http://127.0.0.1:8000"}
    return sorted(origins)


ALLOWED_ORIGINS = _allowed_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

SESSION_COOKIE = "vasco_session"
OAUTH_STATE_COOKIE = "vasco_oauth_state"
MAX_REQUEST_BYTES = 25 * 1024 * 1024
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(self), microphone=(self), geolocation=(), payment=()",
    "Content-Security-Policy": "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
}


def _host_of(origin: str) -> str:
    return urllib.parse.urlparse(origin).netloc.lower()


def _same_site_origin(headers: Dict[str, str], origin: str) -> bool:
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip().lower()
    return _host_of(origin) == host or origin.rstrip("/") in ALLOWED_ORIGINS


def _cookie_value(cookie_header: str, name: str) -> str:
    jar = SimpleCookie()
    with contextlib.suppress(Exception):
        jar.load(cookie_header or "")
    return jar[name].value if name in jar else ""


class SecurityMiddleware:
    """Pure ASGI (keeps SSE streaming and disconnect detection intact):
    - refuses request bodies over MAX_REQUEST_BYTES
    - refuses state-changing requests authenticated by the session cookie from another site (CSRF)
    - adds security headers to every response."""

    def __init__(self, app_):
        self.app = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if scope["method"] in UNSAFE_METHODS:
            try:
                size = int(headers.get("content-length") or 0)
            except ValueError:
                size = 0
            if size > MAX_REQUEST_BYTES:
                return await JSONResponse(status_code=413, content={"detail": "Requête trop volumineuse."})(
                    scope, receive, send)
            origin = headers.get("origin", "")
            uses_cookie = "authorization" not in headers and _cookie_value(headers.get("cookie", ""), SESSION_COOKIE)
            if origin and uses_cookie and not _same_site_origin(headers, origin):
                return await JSONResponse(status_code=403, content={"detail": "Origine non autorisée."})(
                    scope, receive, send)
        https = (headers.get("x-forwarded-proto") or scope.get("scheme", "")).split(",")[0].strip() == "https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS.items():
                    if k not in out:
                        out[k] = v
                if https:
                    out["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            await send(message)

        await self.app(scope, receive, send_with_headers)


STREAMED_PATHS = {"/api/agent/stream"}  # these keep their own clock (the agent's AGENT_TIMEOUT_S)


class DeadlineMiddleware:
    """Pure ASGI: an API request that is still running after hosting.REQUEST_TIMEOUT_S gets a JSON 504.
    On a serverless host this fires before the platform stops the function, so the browser gets a readable
    error (and the log a line) instead of the host's own timeout page."""

    def __init__(self, app_, seconds: float):
        self.app = app_
        self.seconds = seconds

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/") or scope["path"] in STREAMED_PATHS:
            return await self.app(scope, receive, send)
        started = False

        async def send_tracked(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await asyncio.wait_for(self.app(scope, receive, send_tracked), self.seconds)
        except asyncio.TimeoutError:
            log_event("request_timeout", 30, path=scope["path"], seconds=self.seconds)
            if not started:
                await JSONResponse(status_code=504, content={
                    "detail": "Le serveur a mis trop de temps à répondre. Réessayez dans un instant."})(
                    scope, receive, send)


app.add_middleware(SecurityMiddleware)
app.add_middleware(DeadlineMiddleware, seconds=hosting.REQUEST_TIMEOUT_S)
app.add_middleware(RequestLogMiddleware)  # outermost: logs every /api request, even refused ones

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
FRONTEND_SW = os.path.join(FRONTEND_DIR, "sw.js")  # served at /sw.js so that its scope is the whole site

DB_UNAVAILABLE = "Base de données indisponible pour le moment. Réessayez dans un instant."


@app.exception_handler(db.DatabaseError)
async def database_error_handler(_request: Request, exc: db.DatabaseError):
    print(f"[Vasco] Erreur base de données : {exc}")  # details stay in the server logs
    return JSONResponse(status_code=503, content={"detail": DB_UNAVAILABLE})


@app.exception_handler(RateLimited)
async def rate_limited_handler(_request: Request, exc: RateLimited):
    return JSONResponse(status_code=429, content={"detail": str(exc)}, headers={"Retry-After": str(exc.retry_after)})


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, _exc: Exception):
    """Any other error: JSON like every API answer, with the id that finds it in the logs and in
    /api/admin/errors (the exception was recorded on its way out by RequestLogMiddleware)."""
    request_id = request.scope.get("state", {}).get("request_id", "")
    return JSONResponse(status_code=500, content={"detail": "Erreur interne du serveur. Réessayez.",
                                                  "request_id": request_id})


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto.split(",")[0].strip() == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    """The session lives in an HttpOnly cookie: page scripts (and so an XSS) can't read it."""
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_IDLE_DAYS * 86400, path="/",
                        httponly=True, secure=_is_https(request), samesite="lax")


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=_is_https(request), samesite="lax")


def _browser_session(session: Dict[str, Any], response: Response, request: Request) -> Dict[str, Any]:
    """Puts the new session in the cookie and returns what the page needs (never the token)."""
    set_session_cookie(response, request, session["token"])
    return {"user": session["user"]}


def session_token(request: Request, authorization: Optional[str] = Header(default=None)) -> str:
    """`Authorization: Bearer <token>` (API clients) or the HttpOnly session cookie (the web app)."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return request.cookies.get(SESSION_COOKIE, "")


def require_user(token: str = Depends(session_token)) -> Dict[str, Any]:
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Session expirée ou invalide. Reconnectez-vous.")
    return user


def client_ip(request: Request) -> str:
    return security.client_ip(request.headers, request.client.host if request.client else None)


def client_info(request: Request) -> Dict[str, str]:
    return {"user_agent": request.headers.get("user-agent", ""), "ip": client_ip(request)}


def rate_limit(name: str, limit: int, window_s: int):
    """Dependency: signed-in user, at most `limit` calls of this kind per window."""
    def dependency(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        security.hit(name, user["id"], limit, window_s)
        return user
    return dependency


def ip_rate_limit(name: str, limit: int, window_s: int):
    """Dependency for public endpoints: at most `limit` calls per client IP per window."""
    def dependency(request: Request) -> None:
        security.hit(name, client_ip(request), limit, window_s)
    return dependency


# Per-user budgets (10-minute windows) for the expensive endpoints.
AI_LIMIT = rate_limit("ai", 60, 600)
VOICE_LIMIT = rate_limit("voice", 150, 600)
TTS_LIMIT = rate_limit("tts", 200, 600)
UPLOAD_LIMIT = rate_limit("upload", 60, 600)
SENSITIVE_LIMIT = rate_limit("sensitive", 6, 900)  # password change, account deletion


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    provider: str = "vasco_free"
    model: str = "openai"
    messages: List[ChatMessage]
    attachments: List[Dict[str, Any]] = []
    deep_think: bool = False
    web_search: bool = True
    image_gen: bool = False
    voice_mode: bool = False
    system_prompt: str = ""


class AgentRequest(BaseModel):
    provider: str = "vasco_free"
    model: str = "openai"
    messages: List[ChatMessage]
    attachments: List[Dict[str, Any]] = []
    deep_think: bool = False
    web_search: bool = True
    image_gen: bool = False
    system_prompt: str = ""


class TTSRequest(BaseModel):
    text: str
    voice: str = "male"
    timed: bool = False  # JSON with the audio (base64) and each word's start/end, for synced captions


class VoiceReplyRequest(BaseModel):
    provider: str = "vasco_free"
    model: str = "openai"
    messages: List[ChatMessage]
    system_prompt: str = ""
    web_search: bool = True
    voice: str = "male"
    speak: bool = True  # False: return the text at once, the client fetches /api/tts itself


class AuthRegisterRequest(BaseModel):
    name: str
    email: str
    password: str


class AuthLoginRequest(BaseModel):
    email: str
    password: str


class GitHubDevicePollRequest(BaseModel):
    device_code: str


class ApiKeysUpdateRequest(BaseModel):
    GEMINI_API_KEY: Optional[str] = None
    OPENAI_API_KEY: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None
    DEEPSEEK_API_KEY: Optional[str] = None
    OPENROUTER_API_KEY: Optional[str] = None
    POLLINATIONS_API_KEY: Optional[str] = None
    OLLAMA_BASE_URL: Optional[str] = None


def _render_oauth_popup_html(session: Optional[Dict[str, Any]] = None, error: str = "",
                             request: Optional[Request] = None) -> HTMLResponse:
    """Page shown in the OAuth popup. On success the session is set as an HttpOnly cookie here; the page
    only tells the Vasco window (same origin, never "*") that sign-in finished — no token in the message."""
    error = security.redact(error)
    if error:
        payload = {"type": "VASCO_OAUTH_ERROR", "error": error}
        title = "Erreur d'authentification"
        subtitle = error
        color = "#ef4444"
    else:
        payload = {"type": "VASCO_OAUTH_SUCCESS"}
        title = f"Connecté en tant que {session['user']['name']}"
        subtitle = f"Compte vérifié ({session['user']['email']}). Redirection vers Vasco..."
        color = "#10b981"
    # `error` can come from the query string: escape everything placed in the page.
    title, subtitle = html_escape(title), html_escape(subtitle)
    payload_json = json.dumps(payload).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    back_link = '<p style="margin-top:18px"><a href="/" style="color:#a78bfa">Retour à Vasco</a></p>' if error else ""

    html = f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <link rel="icon" type="image/svg+xml" href="/static/favicon.svg" />
  <title>Vasco OAuth 2.0</title>
  <style>
    body {{
      margin: 0; height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #0b0d13; color: #f3f4f6; font-family: -apple-system, BlinkMacSystemFont, 'Inter', sans-serif;
      text-align: center;
    }}
    .box {{
      background: #12151f; border: 1px solid rgba(255,255,255,0.1); border-radius: 20px;
      padding: 32px 28px; max-width: 380px; box-shadow: 0 20px 50px rgba(0,0,0,0.6);
    }}
    .dot {{
      width: 48px; height: 48px; border-radius: 50%; background: {color}22; color: {color};
      display: flex; align-items: center; justify-content: center; font-size: 24px; margin: 0 auto 14px;
      border: 1px solid {color}55;
    }}
    h2 {{ font-size: 1.15rem; margin: 0 0 8px; }}
    p {{ font-size: 0.85rem; color: #9ca3af; margin: 0; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="box">
    <div class="dot">{'✕' if error else '✓'}</div>
    <h2>{title}</h2>
    <p>{subtitle}</p>
    {back_link}
  </div>
  <script>
    (function() {{
      const data = {payload_json};
      try {{
        if (window.opener && !window.opener.closed) {{
          window.opener.postMessage(data, window.location.origin);
        }}
      }} catch (e) {{}}
      setTimeout(function() {{
        // Google's pages cut the link to the opener: then this tab can't close itself,
        // so it continues to Vasco instead (signed in by the cookie; an error stays visible).
        if (window.opener) window.close();
        if (!window.closed && data.type === "VASCO_OAUTH_SUCCESS") {{
          window.location.href = "/";
        }}
      }}, 500);
    }})();
  </script>
</body>
</html>"""
    response = HTMLResponse(content=html)
    if request is not None:
        response.delete_cookie(OAUTH_STATE_COOKIE, path="/api/auth")
        if session:
            set_session_cookie(response, request, session["token"])
    return response


OLLAMA_PROBE_TTL_S = 30
_ollama_probe: Dict[str, Any] = {"at": 0.0, "base": "", "tags": None}


async def _installed_ollama_models() -> Optional[List[Dict[str, Any]]]:
    """Lists the models actually installed in the local Ollama (None if Ollama isn't running).
    The answer is kept OLLAMA_PROBE_TTL_S: the model list is asked for on every page load, and probing a
    port where nothing listens can take seconds (e.g. on Windows)."""
    base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").strip().rstrip("/")
    now = time.monotonic()
    if _ollama_probe["base"] == base and now - _ollama_probe["at"] < OLLAMA_PROBE_TTL_S:
        tags = _ollama_probe["tags"]
    else:
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(f"{base}/api/tags")
                resp.raise_for_status()
                tags = resp.json().get("models", [])
        except Exception:
            tags = None
        _ollama_probe.update(at=time.monotonic(), base=base, tags=tags)
    if tags is None:
        return None
    models = []
    for t in tags:
        name = t.get("name", "")
        caps = t.get("capabilities") or []
        size_gb = (t.get("size") or 0) / 1e9
        models.append({
            "id": name,
            "name": f"{name} (Local)",
            "badge": f"Installé • {size_gb:.1f} Go" + (" • Vision" if "vision" in caps else ""),
            "vision": "vision" in caps or any(v in name for v in ("llava", "vision", "vl")),
            "reasoning": "thinking" in caps,
            "tools": "tools" in caps if caps else True,
        })
    return models


HOME_MODEL_FAMILIES = ("vasco", "mr1")  # Ollama names of the home-trained models (v0 = vasco, trained = mr1:vN)


def _home_model_label(model_id: str) -> str:
    """'mr1:v1' -> 'MR1 v1'; 'vasco:latest' -> 'Vasco LLM — vasco:latest'."""
    family, _, tag = model_id.partition(":")
    if family == "mr1":
        return f"MR1 {tag}" if tag and tag != "latest" else "MR1"
    return f"Vasco LLM — {model_id}"


@app.get("/api/models")
async def list_models():
    """Returns all supported AI providers, models, and current API key status.
    The Ollama entry lists the models really installed on this machine when Ollama is running."""
    providers = [dict(p) for p in PROVIDERS_CATALOG]
    installed = await _installed_ollama_models()
    for p in providers:
        if p["id"] == "ollama":
            p["running"] = installed is not None
            if installed:
                p["models"] = installed
        elif p["id"] == "vasco_llm":
            # Every installed version (vasco, mr1:v1, ...) when served locally by Ollama.
            local = [
                {**m, "name": _home_model_label(m["id"]), "badge": "Modèle maison • Darija • " + m["badge"]}
                for m in (installed or []) if m["id"].split(":")[0] in HOME_MODEL_FAMILIES
            ]
            p["running"] = bool(os.getenv("VASCO_LLM_URL", "").strip()) or bool(local)
            if local and not os.getenv("VASCO_LLM_URL", "").strip():
                p["models"] = local
    # Local engines only show up where they can be reached (never on the Vercel deployment):
    # picking one would otherwise fail with "Impossible de joindre Ollama".
    providers = [p for p in providers if p["id"] not in ("vasco_llm", "ollama") or p.get("running")]
    return {
        "providers": providers,
        "keys_status": get_api_keys_status(),
    }


@app.post("/api/auth/register")
def api_register(req: AuthRegisterRequest, request: Request, response: Response):
    try:
        session = register_email_user(req.name, req.email, req.password, **client_info(request))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return _browser_session(session, response, request)


@app.post("/api/auth/login")
def api_login(req: AuthLoginRequest, request: Request, response: Response):
    try:
        session = login_email_user(req.email, req.password, **client_info(request))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return _browser_session(session, response, request)


# =====================================================================
# OAUTH 2.0 (Google, GitHub)
# The popup's `state` is bound to this browser by an HttpOnly cookie and checked on the callback:
# a sign-in link started elsewhere (login CSRF, or someone polling a state they made up) goes nowhere.
# =====================================================================

STATE_RE = re.compile(r"^[A-Za-z0-9_\-]{16,120}$")


def _oauth_redirect(url: str, state: str, request: Request) -> RedirectResponse:
    response = RedirectResponse(url=url)
    response.set_cookie(OAUTH_STATE_COOKIE, state, max_age=900, path="/api/auth",
                        httponly=True, secure=_is_https(request), samesite="lax")
    return response


def _check_state(request: Request, state: str) -> bool:
    cookie = request.cookies.get(OAUTH_STATE_COOKIE, "")
    return bool(state and cookie) and secrets.compare_digest(cookie, state)


def _oauth_failed(state: str, message: str, request: Request) -> HTMLResponse:
    message = security.redact(message)
    if state and STATE_RE.match(state):
        with contextlib.suppress(db.DatabaseError):
            COMPLETED_OAUTH_STATES[state] = {"status": "error", "error": message}
    return _render_oauth_popup_html(error=message, request=request)


async def _oauth_callback(request: Request, code: Optional[str], state: str, error: Optional[str],
                          provider: str, exchange) -> HTMLResponse:
    if error or not code:
        return _oauth_failed(state, error or f"Connexion {provider} annulée.", request)
    if not _check_state(request, state):
        return _oauth_failed(state, "Lien de connexion expiré ou ouvert dans un autre navigateur. Réessayez.", request)
    try:
        session = await exchange(code=code, state=state)
    except Exception as e:
        return _oauth_failed(state, DB_UNAVAILABLE if isinstance(e, db.DatabaseError) else str(e), request)
    return _render_oauth_popup_html(session=session, request=request)


@app.get("/api/auth/google/login")
async def api_google_login(request: Request, state: str = ""):
    """Redirects to Google's account chooser."""
    if not STATE_RE.match(state):
        return _render_oauth_popup_html(error="Demande de connexion invalide.", request=request)
    try:
        url = build_google_authorize_url(state=state)
    except ValueError as ve:
        return _oauth_failed(state, str(ve), request)
    return _oauth_redirect(url, state, request)


@app.get("/api/auth/google/callback")
async def api_google_callback(request: Request, code: Optional[str] = None, state: str = "",
                              error: Optional[str] = None):
    return await _oauth_callback(request, code, state, error, "Google", exchange_google_code_for_session)


@app.get("/api/auth/github/login")
async def api_github_login(request: Request, state: str = ""):
    """Redirects to GitHub's authorize page if GITHUB_CLIENT_ID & SECRET are configured."""
    if not STATE_RE.match(state):
        return _render_oauth_popup_html(error="Demande de connexion invalide.", request=request)
    url = build_github_authorize_url(state=state)
    if not url:
        raise HTTPException(status_code=400, detail="Utilisez /api/auth/github/device/start pour le flux OAuth GitHub.")
    return _oauth_redirect(url, state, request)


@app.get("/api/auth/github/callback")
async def api_github_callback(request: Request, code: Optional[str] = None, state: str = "",
                              error: Optional[str] = None):
    return await _oauth_callback(request, code, state, error, "GitHub", exchange_github_code_for_session)


@app.post("/api/auth/github/device/start", dependencies=[Depends(ip_rate_limit("gh-device", 20, 600))])
async def api_github_device_start(state: str = ""):
    """GitHub sign-in: web redirect if configured, otherwise GitHub's Device Flow."""
    if build_github_authorize_url(state=state):
        if not STATE_RE.match(state):
            raise HTTPException(status_code=400, detail="Demande de connexion invalide.")
        return {"mode": "web_redirect", "authorize_url": f"/api/auth/github/login?state={state}"}
    try:
        device_info = await start_github_device_flow()
        return {"mode": "device_flow", **device_info}
    except Exception as e:
        raise HTTPException(status_code=400, detail=security.redact(e))


@app.post("/api/auth/github/device/poll", dependencies=[Depends(ip_rate_limit("gh-poll", 300, 600))])
async def api_github_device_poll(req: GitHubDevicePollRequest, request: Request, response: Response):
    """Polls GitHub until the user authorizes the device on github.com/login/device."""
    try:
        result = await poll_github_device_flow(req.device_code)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=security.redact(ve))
    except Exception as e:
        print(f"[Vasco] GitHub device poll: {security.redact(e)}")
        raise HTTPException(status_code=502, detail="GitHub injoignable. Réessayez.")
    if result.get("status") == "completed":
        return {"status": "completed", **_browser_session(result, response, request)}
    return result


@app.get("/api/auth/oauth/status", dependencies=[Depends(ip_rate_limit("oauth-status", 400, 600))])
def api_oauth_state_status(state: str):
    """Polled by the sign-in page while the OAuth popup is open. Says only whether it finished:
    the session itself was set as a cookie by the popup."""
    found = COMPLETED_OAUTH_STATES.get(state) if STATE_RE.match(state or "") else None
    if not found:
        return {"status": "pending"}
    return {"status": found.get("status", "pending"), "error": found.get("error", "")}


class AuthMeRequest(BaseModel):
    token: str = ""  # only sent once by browsers that still kept a token from before the session cookie


@app.post("/api/auth/me", dependencies=[Depends(ip_rate_limit("auth-me", 300, 600))])
def api_auth_me(request: Request, response: Response, req: Optional[AuthMeRequest] = None,
                token: str = Depends(session_token)):
    legacy = (req.token if req else "").strip()
    user = get_user_by_token(legacy or token)
    if not user:
        raise HTTPException(status_code=401, detail="Session expirée ou invalide.")
    if legacy:  # move the old localStorage token into the HttpOnly cookie
        set_session_cookie(response, request, legacy)
    return {"user": user}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response, req: Optional[AuthMeRequest] = None,
                    token: str = Depends(session_token)):
    logout_token((req.token if req else "") or token)
    clear_session_cookie(response, request)
    return {"status": "ok"}


# =====================================================================
# PROFILE SPACE (MySQL)
# =====================================================================

class ProfileUpdateRequest(BaseModel):
    model_config = {"extra": "ignore"}
    name: Optional[str] = None
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    headline: Optional[str] = None
    bio: Optional[str] = None
    phone: Optional[str] = None
    birth_date: Optional[str] = None
    gender: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    job_title: Optional[str] = None
    company: Optional[str] = None
    website: Optional[str] = None
    github: Optional[str] = None
    linkedin: Optional[str] = None
    twitter: Optional[str] = None
    interests: Optional[List[str]] = None
    cover_theme: Optional[str] = None
    language: Optional[str] = None
    timezone: Optional[str] = None
    pref_theme: Optional[str] = None
    pref_voice: Optional[str] = None
    pref_auto_tts: Optional[bool] = None
    pref_web_search: Optional[bool] = None
    system_prompt: Optional[str] = None


class AvatarRequest(BaseModel):
    data_url: str = ""


class PasswordChangeRequest(BaseModel):
    current_password: str = ""
    new_password: str


class DeleteAccountRequest(BaseModel):
    password: str = ""
    confirm: str = ""


def _profile_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))


@app.get("/api/profile")
def api_profile(user: Dict[str, Any] = Depends(require_user)):
    return _profile_call(profiles.get_profile, user["id"])


@app.put("/api/profile")
def api_profile_update(req: ProfileUpdateRequest, request: Request, user: Dict[str, Any] = Depends(require_user)):
    data = req.model_dump(exclude_none=True)
    return _profile_call(profiles.update_profile, user["id"], data, client_info(request)["ip"])


@app.post("/api/profile/avatar")
def api_profile_avatar(req: AvatarRequest, request: Request, user: Dict[str, Any] = Depends(require_user)):
    return _profile_call(profiles.update_avatar, user["id"], req.data_url, client_info(request)["ip"])


@app.post("/api/profile/password")
def api_profile_password(req: PasswordChangeRequest, request: Request,
                         user: Dict[str, Any] = Depends(SENSITIVE_LIMIT), token: str = Depends(session_token)):
    closed = _profile_call(profiles.change_password, user["id"], req.current_password, req.new_password,
                           token, client_info(request)["ip"])
    return {"status": "ok", "sessions_closed": closed}


@app.get("/api/profile/sessions")
def api_profile_sessions(user: Dict[str, Any] = Depends(require_user), token: str = Depends(session_token)):
    return {"sessions": _profile_call(profiles.list_sessions, user["id"], token)}


@app.delete("/api/profile/sessions/{session_id}")
def api_profile_revoke_session(session_id: str, user: Dict[str, Any] = Depends(require_user),
                               token: str = Depends(session_token)):
    if not _profile_call(profiles.revoke_session, user["id"], session_id, token):
        raise HTTPException(status_code=404, detail="Session introuvable.")
    return {"status": "ok"}


@app.delete("/api/profile/sessions")
def api_profile_revoke_others(user: Dict[str, Any] = Depends(require_user), token: str = Depends(session_token)):
    return {"status": "ok", "closed": _profile_call(profiles.revoke_other_sessions, user["id"], token)}


@app.get("/api/profile/activity")
def api_profile_activity(user: Dict[str, Any] = Depends(require_user)):
    return {"activity": _profile_call(profiles.list_activity, user["id"])}


@app.post("/api/profile/delete")
def api_profile_delete(req: DeleteAccountRequest, request: Request, response: Response,
                       user: Dict[str, Any] = Depends(SENSITIVE_LIMIT)):
    _profile_call(profiles.delete_account, user["id"], req.password, req.confirm,
                  videos.delete_all_for_user)  # the stored video files go too, not only the rows
    clear_session_cookie(response, request)
    return {"status": "deleted"}


# =====================================================================
# CONVERSATIONS (synced across the user's devices)
# =====================================================================

class ConversationSaveRequest(BaseModel):
    title: str = ""
    messages: List[Any] = []
    created_at: int = 0


@app.get("/api/conversations")
def api_conversations(since: int = 0, user: Dict[str, Any] = Depends(require_user)):
    """The account's conversations changed after `since` (ms; 0 = all) and the ids deleted since, plus the
    server's `now` for the next call. Streamed: a long history may exceed a serverless response limit."""
    body = conversations.stream_conversations(user["id"], max(0, since))
    return StreamingResponse(body, media_type="application/json", headers={"Cache-Control": "no-store"})


@app.put("/api/conversations/{conv_id}")
def api_conversation_save(conv_id: str, req: ConversationSaveRequest, user: Dict[str, Any] = Depends(require_user)):
    updated = _profile_call(conversations.save_conversation, user["id"], conv_id, req.title, req.messages,
                            req.created_at)
    return {"status": "ok", "updatedAt": updated}


@app.delete("/api/conversations/{conv_id}")
def api_conversation_delete(conv_id: str, user: Dict[str, Any] = Depends(require_user)):
    _profile_call(conversations.delete_conversation, user["id"], conv_id)
    return {"status": "ok"}


@app.post("/api/settings/keys")
async def update_keys(payload: ApiKeysUpdateRequest, user: Dict[str, Any] = Depends(require_user)):
    """Updates and persists API keys in .env."""
    if not can_manage_server_keys(user):
        raise HTTPException(
            status_code=403,
            detail="Seul l'administrateur du serveur peut modifier les clés API (variable ADMIN_EMAILS).",
        )
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    if os.getenv("VERCEL"):
        raise HTTPException(
            status_code=400,
            detail="Sur Vercel, ajoutez les clés dans Settings → Environment Variables puis redéployez.",
        )
    new_status = save_api_keys(updates)
    return {
        "status": "ok",
        "keys_status": new_status,
    }


MAX_UPLOAD_FILES = 10
MAX_UPLOAD_FILE_BYTES = 15 * 1024 * 1024


async def read_limited(upload: UploadFile, limit: int) -> Optional[bytes]:
    """Reads an uploaded file, stopping as soon as it goes over `limit` (None then)."""
    chunks, size = [], 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)


@app.get("/api/upload/config")
def upload_config():
    """Limits the browser checks before sending: files go one per request, and on a serverless host every
    request (an upload, or a message with its photos) must fit the host's body limit."""
    host_limit = hosting.REQUEST_BODY_LIMIT
    return {
        "max_files": MAX_UPLOAD_FILES,
        "max_file_bytes": min(MAX_UPLOAD_FILE_BYTES, host_limit - 64_000) if host_limit else MAX_UPLOAD_FILE_BYTES,
        "max_request_bytes": min(MAX_REQUEST_BYTES, host_limit - 64_000) if host_limit else MAX_REQUEST_BYTES,
    }


@app.post("/api/upload")
async def upload_files(files: List[UploadFile] = File(...), user: Dict[str, Any] = Depends(UPLOAD_LIMIT)):
    """
    Processes one or more uploaded files (Photos/Images, PDF, DOCX, CSV, Code, Text)
    and returns extracted content + thumbnails for the prompt bar.
    """
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=400, detail=f"{MAX_UPLOAD_FILES} fichiers maximum à la fois.")
    processed_results = []
    for file in files:
        raw_bytes = await read_limited(file, MAX_UPLOAD_FILE_BYTES)
        if raw_bytes is None:
            processed_results.append({
                "filename": (file.filename or "fichier")[:200], "category": "error",
                "error": f"Fichier trop volumineux ({MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} Mo maximum).",
            })
            continue
        result = await process_uploaded_file(
            filename=file.filename or "fichier",
            content=raw_bytes,
            content_type=file.content_type or "",
        )
        processed_results.append(result)
    ok_count = sum(1 for r in processed_results if r.get("category") != "error")
    if ok_count:
        await run_in_threadpool(profiles.record_usage, user["id"], files=ok_count)
    return {"files": processed_results}


MAX_TTS_CHARS = 6000


@app.post("/api/tts")
async def tts_endpoint(req: TTSRequest, user: Dict[str, Any] = Depends(TTS_LIMIT)):
    """
    Generates high-definition Neural Voice MP3, automatically detecting language
    (Moroccan Darija/Arabic ar-MA-JamalNeural, French fr-FR-HenriNeural, English en-US-GuyNeural).
    """
    if len(req.text) > MAX_TTS_CHARS:
        raise HTTPException(status_code=400, detail=f"Texte trop long pour la synthèse vocale ({MAX_TTS_CHARS} caractères max).")
    try:
        if req.timed:
            audio_bytes, lang, words = await synthesize_speech_timed(text=req.text, gender=req.voice)
        else:
            audio_bytes, _ = await synthesize_speech_mp3(text=req.text, gender=req.voice)
    except Exception as e:
        print(f"[Vasco] TTS: {security.redact(e)}")
        raise HTTPException(status_code=502, detail="Synthèse vocale indisponible pour le moment.")
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Texte vide pour la synthèse vocale.")
    if req.timed:
        return {"audio": base64.b64encode(audio_bytes).decode("ascii"), "mime": "audio/mpeg", "lang": lang,
                "words": words}
    return Response(content=audio_bytes, media_type="audio/mpeg")


IMAGE_TIMEOUT_S = 150


@app.get("/api/image", dependencies=[Depends(ip_rate_limit("image", 400, 600))])
async def image_proxy(p: str, w: int = 1024, h: int = 1024, s: int = 0, sig: str = "", r: str = "", m: str = ""):
    """AI image for generate_image / create_video. URLs are signed by the server (see backend/images.py);
    `r` (a reference image, itself a signed link) and `m` (model) are covered by the signature."""
    if not verify_image(p, w, h, s, sig, r, m):
        raise HTTPException(status_code=403, detail="Lien d'image invalide.")
    try:
        # One deadline for the keyed attempt and the anonymous retries together.
        data, ctype = await asyncio.wait_for(
            fetch_image(p, max(256, min(w, 1536)), max(256, min(h, 1536)), s, ref=r, model=m),
            hosting.cap(IMAGE_TIMEOUT_S, margin=30))
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Le service d'images est trop lent. Réessayez.")
    except ImageError as e:
        raise HTTPException(status_code=e.status, detail=security.redact(e))
    except httpx.HTTPError as e:
        print(f"[Vasco] image proxy: {security.redact(e)}")
        raise HTTPException(status_code=502, detail="Service d'images injoignable.")
    # Same signed parameters always give the same image: let browsers and the CDN keep it.
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=31536000, s-maxage=31536000, immutable"})


# ----------------------------- Voice mode -----------------------------
MAX_VOICE_AUDIO_BYTES = 12 * 1024 * 1024


@app.get("/api/voice/config")
async def voice_config():
    """Whether the server can transcribe speech itself (needs a Gemini key)."""
    return {"server_stt": server_stt_available(), "live": live_available()}


@app.websocket("/api/voice/live")
async def voice_live(websocket: WebSocket):
    """Real-time speech-to-speech conversation (Gemini Live), relayed so the API key stays server-side.
    Signed in by the session cookie (never a token in the URL); other sites can't open it."""
    origin = websocket.headers.get("origin", "")
    if origin and not _same_site_origin({k.lower(): v for k, v in websocket.headers.items()}, origin):
        await websocket.close(code=4403)
        return
    user = await run_in_threadpool(get_user_by_token, websocket.cookies.get(SESSION_COOKIE, ""))
    await websocket.accept()
    if not user:
        await websocket.send_text(json.dumps({"type": "error", "message": "Session expirée : reconnectez-vous."}))
        await websocket.close(code=4401)
        return
    try:
        await run_in_threadpool(security.hit, "voice", user["id"], 150, 600)
    except RateLimited as e:
        await websocket.send_text(json.dumps({"type": "error", "message": str(e)}))
        await websocket.close(code=4429)
        return
    await handle_live(websocket, user)


class LiveTokenRequest(BaseModel):
    voice: str = "male"
    web_search: bool = True
    system_prompt: str = ""
    history: List[Dict[str, Any]] = []
    resume: str = ""


class LiveToolRequest(BaseModel):
    name: str
    args: Dict[str, Any] = {}
    web_search: bool = True


@app.post("/api/voice/live-token")
async def voice_live_token(req: LiveTokenRequest, user: Dict[str, Any] = Depends(VOICE_LIMIT)):
    """Single-use token so the browser streams voice straight from Gemini Live (setup locked here)."""
    history = [{"role": str(m.get("role", "")), "content": str(m.get("content", ""))[:2000]} for m in req.history[-10:]]
    try:
        return await create_live_token(voice=req.voice, custom=req.system_prompt[:4000], history=history,
                                       web=req.web_search, resume=req.resume[:2000] or None)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=security.redact(e))


@app.post("/api/voice/tool")
async def voice_tool(req: LiveToolRequest, user: Dict[str, Any] = Depends(VOICE_LIMIT)):
    """Runs a tool Gemini Live asked for during a direct voice session (web search, calculator...)."""
    return {"result": await run_live_tool(req.name, req.args, req.web_search)}


@app.post("/api/voice/transcribe")
async def voice_transcribe(audio: UploadFile = File(...), user: Dict[str, Any] = Depends(VOICE_LIMIT)):
    data = await read_limited(audio, MAX_VOICE_AUDIO_BYTES)
    if data is None:
        raise HTTPException(status_code=413, detail="Enregistrement trop long.")
    if not data:
        raise HTTPException(status_code=400, detail="Enregistrement vide.")
    try:
        return await transcribe_audio(data, audio.content_type or "audio/wav")
    except VoiceError as e:
        raise HTTPException(status_code=503, detail=security.redact(e))


@app.post("/api/voice/reply")
async def voice_reply_endpoint(req: VoiceReplyRequest, user: Dict[str, Any] = Depends(VOICE_LIMIT)):
    """Spoken-style agent answer + neural speech, in the user's language (Darija-aware)."""
    if not req.messages:
        raise HTTPException(status_code=400, detail="Aucun message fourni.")
    messages = [{"role": m.role, "content": m.content} for m in req.messages]
    darija = bool(detect_conversation_language(messages).get("is_darija"))
    result = await voice_reply(provider=req.provider, model=req.model, messages=messages,
                               custom_system_prompt=req.system_prompt, web_search=req.web_search, darija=darija,
                               user_id=user["id"])
    if result["error"] and not result["reply"]:
        raise HTTPException(status_code=502, detail=security.redact(result["error"]))
    await run_in_threadpool(profiles.record_usage, user["id"], voice_turns=1)
    audio_data_url, lang = None, "ar-MA" if darija else "fr-FR"
    if req.speak and result["reply"]:
        try:
            mp3, lang = await synthesize_speech_mp3(text=result["reply"], gender=req.voice)
            if mp3:
                audio_data_url = "data:audio/mpeg;base64," + base64.b64encode(mp3).decode("ascii")
        except Exception:
            audio_data_url = None  # the browser falls back to its own speech synthesis
    return {
        "reply": result["reply"],
        "display": result["display"],
        "sources": result["sources"],
        "audio_data_url": audio_data_url,
        "lang": lang,
    }


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest, user: Dict[str, Any] = Depends(AI_LIMIT)):
    """
    Main chat endpoint for Vasco.
    Supports multi-turn history, file/image attachments, live web/news/wiki search,
    Moroccan Darija mode, and DeepThink reasoning.
    """
    if not req.messages:
        raise HTTPException(status_code=400, detail="Aucun message fourni.")

    last_user_msg = req.messages[-1].content.strip()
    attachments = normalize_attachments(req.attachments)
    sources: List[Dict[str, Any]] = []
    web_context = ""

    # 1. Perform fast multi-source live search when enabled and not a casual greeting
    if not req.image_gen and should_run_live_search(last_user_msg, req.web_search):
        if req.voice_mode:
            voice_news_triggers = ("aujourd", "lyoum", "اليوم", "أخبار", "اخبار", "akhbar", "match", "score", "météo", "meteo", "2026", "دابا")
            if any(t in last_user_msg.lower() for t in voice_news_triggers):
                sources = await perform_web_search(last_user_msg, max_results=4)
                web_context = format_search_results_for_prompt(sources)
        elif req.web_search:
            sources = await perform_web_search(last_user_msg, max_results=5)
            web_context = format_search_results_for_prompt(sources)

    # 2. Generate response via selected AI provider
    try:
        msg_dicts = [{"role": m.role, "content": m.content} for m in req.messages]
        result = await generate_vasco_response(
            provider=req.provider,
            model=req.model,
            messages=msg_dicts,
            attachments=attachments,
            deep_think=req.deep_think,
            web_search_context=web_context,
            custom_system_prompt=req.system_prompt,
            image_generation_mode=req.image_gen,
            voice_mode=req.voice_mode,
        )
        await run_in_threadpool(
            profiles.record_usage, user["id"], messages=1, images=1 if req.image_gen else 0
        )

        audio_data_url = None
        detected_lang = "fr-FR"
        if req.voice_mode and result.get("reply"):
            try:
                mp3_bytes, detected_lang = await synthesize_speech_mp3(text=result["reply"])
                if mp3_bytes:
                    b64_mp3 = base64.b64encode(mp3_bytes).decode("utf-8")
                    audio_data_url = f"data:audio/mpeg;base64,{b64_mp3}"
            except Exception:
                audio_data_url = None

        return {
            "reply": result["reply"],
            "reasoning": result.get("reasoning"),
            "sources": sources,
            "provider_used": result.get("provider_used", req.provider),
            "model_used": result.get("model_used", req.model),
            "audio_data_url": audio_data_url,
            "detected_lang": detected_lang,
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=security.redact(ve))
    except Exception as e:
        await run_in_threadpool(monitoring.capture_exception, e, where="/api/chat", user_id=user["id"])
        raise HTTPException(status_code=500, detail=security.redact(e))


@app.get("/api/agent/tools")
async def agent_tools():
    """Lists the agent's tools and whether each one is enabled on this server."""
    return {"tools": tools_catalog(), "code_execution": code_execution_enabled()}


# ----------------------------- Videos in cloud storage -----------------------------
VIDEO_ID_RE = re.compile(r"^[a-f0-9]{16}$")


class VideoUploadRequest(BaseModel):
    title: str = ""
    size_bytes: int
    duration_s: float = 0
    aspect: str = "9:16"


def _video_call(fn, *args):
    try:
        return fn(*args)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except httpx.HTTPError as e:
        print(f"[Vasco] storage: {security.redact(e)}")
        raise HTTPException(status_code=502, detail="Stockage cloud injoignable. Réessayez.")


@app.get("/api/videos/config")
def videos_config():
    return {"enabled": storage.enabled(), "max_mb": storage.MAX_VIDEO_MB}


@app.post("/api/videos")
def videos_start_upload(req: VideoUploadRequest, user: Dict[str, Any] = Depends(UPLOAD_LIMIT)):
    """Reserves a video; the browser then PUTs the MP4 straight to the bucket (never through this server)."""
    return _video_call(videos.start_upload, user["id"], req.title, req.size_bytes, req.duration_s, req.aspect)


@app.post("/api/videos/{video_id}/complete")
def videos_complete(video_id: str, user: Dict[str, Any] = Depends(require_user)):
    if not VIDEO_ID_RE.match(video_id):
        raise HTTPException(status_code=404, detail="Vidéo introuvable.")
    return _video_call(videos.complete_upload, user["id"], video_id)


@app.get("/api/videos")
def videos_list(user: Dict[str, Any] = Depends(require_user)):
    return {"enabled": storage.enabled(), "videos": _video_call(videos.list_videos, user["id"])}


@app.delete("/api/videos/{video_id}")
def videos_delete(video_id: str, user: Dict[str, Any] = Depends(require_user)):
    if not VIDEO_ID_RE.match(video_id) or not _video_call(videos.delete_video, user["id"], video_id):
        raise HTTPException(status_code=404, detail="Vidéo introuvable.")
    return {"status": "ok"}


RUN_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")


@app.post("/api/agent/runs/{run_id}/cancel")
def agent_run_cancel(run_id: str, user: Dict[str, Any] = Depends(require_user)):
    """Stop button: the run (possibly on another server instance) stops within ~2 s, tools included."""
    if not RUN_ID_RE.match(run_id) or not agent_runs.request_cancel(run_id, user["id"]):
        raise HTTPException(status_code=404, detail="Aucune réponse en cours avec cet identifiant.")
    return {"status": "cancelling"}


@app.get("/api/profile/usage")
def api_profile_usage(days: int = 30, user: Dict[str, Any] = Depends(require_user)):
    """The user's agent usage: runs, tool calls, tokens and estimated cost per model."""
    return agent_runs.user_usage(user["id"], max(1, min(days, 365)))


@app.get("/api/admin/stats")
def api_admin_stats(hours: int = 24, user: Dict[str, Any] = Depends(require_user)):
    """Monitoring for administrators (ADMIN_EMAILS): runs, error rate and codes, latency, tools, spend."""
    _require_admin(user)
    hours = max(1, min(hours, 24 * 31))
    stats = agent_runs.admin_stats(hours)
    stats["database"] = {"engine": "postgresql" if db.is_postgres() else "mysql",
                         "schema": migrations.status(), "pool": db.pool_stats()}
    stats["errors"] = monitoring.summary(hours)
    stats["images"] = image_engine_status()
    return stats


class ClientErrorReport(BaseModel):
    kind: str = "Error"
    message: str = ""
    stack: str = ""
    url: str = ""            # the page's path (no query string: it can carry OAuth codes)
    component: str = ""      # React component stack, for crashes caught by the error boundary


@app.post("/api/errors", status_code=202, dependencies=[Depends(ip_rate_limit("client-errors", 20, 600))])
def report_client_error(report: ClientErrorReport):
    """Errors the browser could not handle (uncaught exceptions, crashed views), grouped with the server's
    in error_events. Public, so that the sign-in screen can report too; rate-limited per IP."""
    if not report.message.strip() and not report.stack.strip():
        raise HTTPException(status_code=400, detail="Rapport vide.")
    where = urllib.parse.urlparse(report.url[:300]).path[:120]
    stack = report.stack[:3000] + ("\n--- composants ---\n" + report.component[:1500] if report.component else "")
    monitoring.record(source="client", kind=report.kind[:120] or "Error", message=report.message[:500],
                      where=where, stack=stack, fingerprint_where="")
    return {"status": "recorded"}


def _require_admin(user: Dict[str, Any]) -> None:
    if not can_manage_server_keys(user):
        raise HTTPException(status_code=403, detail="Réservé aux administrateurs.")


@app.get("/api/admin/errors")
def api_admin_errors(all: bool = False, user: Dict[str, Any] = Depends(require_user)):
    """Grouped errors (server, agent, browser), most recent first; `all=true` includes resolved ones."""
    _require_admin(user)
    return {"errors": monitoring.list_errors(include_resolved=all), "summary": monitoring.summary(24)}


@app.post("/api/admin/errors/{fp}/resolve")
def api_admin_error_resolve(fp: str, user: Dict[str, Any] = Depends(require_user)):
    """Marks an error group as fixed; it reopens (and alerts) if it happens again."""
    _require_admin(user)
    if not re.fullmatch(r"[a-f0-9]{40}", fp) or not monitoring.resolve(fp):
        raise HTTPException(status_code=404, detail="Erreur introuvable.")
    return {"status": "resolved"}


@app.get("/api/health")
def api_health():
    """For uptime monitors: 200 when the API and its database answer, 503 otherwise.
    Also the hourly trigger of the database housekeeping (backend/maintenance.py)."""
    schema = 0
    try:
        db.query_one("SELECT 1 AS ok")
        schema = migrations.current_version()
        db_ok = True
    except db.DatabaseError:
        db_ok = False
    if db_ok:
        maintenance.run_if_due()
    body = {"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "unavailable",
            "schema_version": schema, "schema_latest": migrations.MIGRATIONS[-1].version, "version": app.version}
    return JSONResponse(status_code=200 if db_ok else 503, content=body,
                        headers={"Cache-Control": "no-store"})


SSE_KEEPALIVE_S = 15.0


async def with_keepalive(agen, every: float = SSE_KEEPALIVE_S):
    """Items of `agen`, plus None whenever it stays silent for `every` seconds (sent as an SSE comment):
    proxies and mobile networks drop idle connections, and the browser uses it to tell a slow answer
    from a dead link. The underlying generator is never cancelled by a keep-alive."""
    task = None
    try:
        while True:
            task = asyncio.ensure_future(agen.__anext__())
            while not (await asyncio.wait({task}, timeout=every))[0]:
                yield None
            try:
                item = task.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        await agen.aclose()


@app.post("/api/agent/stream")
async def agent_stream(req: AgentRequest, user: Dict[str, Any] = Depends(AI_LIMIT)):
    """
    Runs the autonomous agent and streams every step as Server-Sent Events:
    reasoning, tool calls and results, answer tokens, then a final `done` event.
    """
    if not req.messages:
        raise HTTPException(status_code=400, detail="Aucun message fourni.")

    run_id = uuid.uuid4().hex[:16]

    async def event_source():
        tool_calls = images = 0
        async for event in with_keepalive(run_agent(
            provider=req.provider,
            model=req.model,
            messages=[m.model_dump() for m in req.messages],
            attachments=normalize_attachments(req.attachments),
            deep_think=req.deep_think,
            web_search=req.web_search,
            image_mode=req.image_gen,
            custom_system_prompt=req.system_prompt,
            run_id=run_id,
            user_id=user["id"],
        )):
            if event is None:  # nothing to send for a while (long tool, slow model): keep the link alive
                yield ": ping\n\n"
                continue
            if event.get("type") == "tool_end" and event.get("ok") and event.get("image_url"):
                images += 1
            if event.get("type") == "done":
                tool_calls = int(event.get("tool_calls") or 0)
            if event.get("type") in ("error", "notice", "status") and event.get("message"):
                event = {**event, "message": security.redact(event["message"])}  # provider errors may quote keys
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        await run_in_threadpool(
            profiles.record_usage, user["id"], messages=1, tool_calls=tool_calls, images=images
        )

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# Mount static files and root index.html
if os.path.isdir(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(os.path.join(FRONTEND_DIR, "favicon.svg"), media_type="image/svg+xml")


# ----------------------------- Installable app (PWA), testers first -----------------------------
PWA_BETA_REJECTED = "Lien de test invalide ou expiré."


class PwaBetaRequest(BaseModel):
    """The invite code or install token travels here, in a POST body: never in a URL (request logs keep those)."""
    code: str = Field("", max_length=200)
    install: str = Field("", max_length=300)
    off: bool = False


@app.post("/api/pwa/beta", dependencies=[Depends(ip_rate_limit("pwa-beta", 10, 600))])
def api_pwa_beta(req: PwaBetaRequest, request: Request, response: Response):
    if req.off:
        response.delete_cookie(pwa.COOKIE_NAME, path="/", httponly=True, secure=_is_https(request), samesite="lax")
        return {"status": "off"}
    if pwa.rollout_mode() == "off":
        raise HTTPException(status_code=400, detail=PWA_BETA_REJECTED)
    if not ((req.code and pwa.code_matches(req.code)) or (req.install and pwa.install_token_valid(req.install))):
        raise HTTPException(status_code=400, detail=PWA_BETA_REJECTED)
    response.set_cookie(pwa.COOKIE_NAME, pwa.make_cookie_value(), max_age=pwa.COOKIE_MAX_AGE, path="/",
                        httponly=True, secure=_is_https(request), samesite="lax")
    return {"status": "on"}


@app.get("/manifest.webmanifest", include_in_schema=False)
async def pwa_manifest(request: Request):
    if not pwa.enabled_for(request.cookies):
        raise HTTPException(status_code=404, detail="Not Found")
    return JSONResponse(pwa.manifest(pwa.rollout_mode()), media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    if not os.path.isfile(FRONTEND_SW):
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(FRONTEND_SW, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/")
async def serve_index(request: Request):
    index_path = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(index_path):
        # No ETag/Last-Modified: on Vercel every file has the same mtime and a rebuilt index.html often
        # has the same size, so FileResponse's ETag never changes and browsers keep a stale page (304)
        # that points to deleted /static/assets/index-*.js bundles.
        with open(index_path, encoding="utf-8") as f:
            html = pwa.inject_head(f.read(), pwa.enabled_for(request.cookies))
        return HTMLResponse(html, headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
    return {"message": "Vasco AI Backend is running."}
