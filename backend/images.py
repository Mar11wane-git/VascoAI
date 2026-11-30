"""
AI images through a small server-side proxy (/api/image), used by generate_image and create_video.

- With GEMINI_API_KEY on a Google AI project with billing (images have no free tier there): Gemini's image
  model (GEMINI_IMAGE_MODEL). It takes the character's reference sheet as an input image, so a video's
  character stays identical from scene to scene. IMAGE_PROVIDER=pollinations turns it off.
  When Gemini refuses (no billing, quota, outage), images come from Pollinations, and Gemini is left alone
  for GEMINI_PAUSE_S before being tried again.
- With POLLINATIONS_API_KEY (free account at enter.pollinations.ai): fast images from the keyed API, the key
  never leaves the server.
- Without a key, or when the keyed API fails (pollen used up, key revoked, outage): the anonymous Pollinations
  endpoint (about one image every 45 s per IP); the proxy waits and retries when told to.

Image URLs are signed, so the proxy cannot be used by others to spend the key on arbitrary prompts.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import re
import time
import urllib.parse
from collections import OrderedDict
from typing import Optional, Tuple

import httpx

MODEL = os.getenv("POLLINATIONS_IMAGE_MODEL", "flux")
log = logging.getLogger("vasco.images")


class ImageError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def _key() -> str:
    return os.getenv("POLLINATIONS_API_KEY", "").strip()


# Free (non paid-only) Pollinations model that accepts reference images: keeps a character identical across
# the scenes of a video when given its reference sheet.
REFERENCE_MODEL = os.getenv("POLLINATIONS_REFERENCE_MODEL", "klein")
ALLOWED_MODELS = {MODEL, REFERENCE_MODEL}


def sign(prompt: str, width: int, height: int, seed: int, ref: str = "", model: str = "") -> str:
    secret = hashlib.sha256((_key() or "vasco-anonymous").encode() + b"/vasco-image").digest()
    msg = f"{prompt}|{width}|{height}|{seed}" + (f"|{model}|{ref}" if ref or model else "")
    return hmac.new(secret, msg.encode(), hashlib.sha256).hexdigest()[:32]


def verify(prompt: str, width: int, height: int, seed: int, sig: str, ref: str = "", model: str = "") -> bool:
    return hmac.compare_digest(sign(prompt, width, height, seed, ref, model), sig or "")


def image_url(prompt: str, width: int, height: int, seed: int, ref: str = "", model: str = "") -> str:
    """Signed /api/image link. `ref` is another signed /api/image link used as reference image."""
    prompt = prompt.strip()[:1000]
    params = {"p": prompt, "w": width, "h": height, "s": seed}
    if model:
        params["m"] = model
    if ref:
        params["r"] = ref
    params["sig"] = sign(prompt, width, height, seed, ref, model)
    return f"/api/image?{urllib.parse.urlencode(params)}"


def public_base_url() -> str:
    """Where Pollinations can fetch our reference images from; empty for a local install (not reachable)."""
    app_url = (os.getenv("APP_URL", "") or "").strip().rstrip("/")
    if not app_url or app_url.startswith(("http://localhost", "http://127.0.0.1")):
        return ""
    return app_url


# =====================================================================
# Gemini images
# =====================================================================

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_PAUSE_S = 600          # after a refusal (no billing, quota), Pollinations alone for this long
GEMINI_ASPECTS = {"1:1": 1.0, "2:3": 2 / 3, "3:2": 1.5, "3:4": 0.75, "4:3": 4 / 3, "4:5": 0.8, "5:4": 1.25,
                  "9:16": 9 / 16, "16:9": 16 / 9, "21:9": 21 / 9}
_gemini_paused_until = 0.0
_REF_CACHE: "OrderedDict[str, Tuple[bytes, str]]" = OrderedDict()  # reference sheets made in this process
_REF_CACHE_MAX = 16


class GeminiUnavailable(Exception):
    pass


def _gemini_model() -> str:
    return os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").strip()


def gemini_images_enabled() -> bool:
    provider = os.getenv("IMAGE_PROVIDER", "auto").strip().lower()
    return (provider in ("auto", "gemini") and bool(os.getenv("GEMINI_API_KEY", "").strip())
            and time.monotonic() >= _gemini_paused_until)


def engine_status() -> dict:
    """For /api/admin/stats: which engine draws images right now on this instance."""
    paused = max(0, int(_gemini_paused_until - time.monotonic()))
    return {"provider": os.getenv("IMAGE_PROVIDER", "auto").strip().lower(), "gemini_model": _gemini_model(),
            "gemini_key": bool(os.getenv("GEMINI_API_KEY", "").strip()), "gemini_paused_s": paused,
            "engine": "gemini" if gemini_images_enabled() else "pollinations"}


def gemini_aspect(width: int, height: int) -> str:
    """The aspect ratio Gemini supports that is closest to width x height."""
    ratio = width / max(1, height)
    return min(GEMINI_ASPECTS, key=lambda a: abs(math.log(GEMINI_ASPECTS[a] / ratio)))


def _pause_gemini(reason: str) -> None:
    global _gemini_paused_until
    _gemini_paused_until = time.monotonic() + GEMINI_PAUSE_S
    log.warning("Gemini images paused for %ss: %s", GEMINI_PAUSE_S, reason[:200])


async def _gemini_image(client: httpx.AsyncClient, prompt: str, width: int, height: int,
                        reference: Optional[Tuple[bytes, str]]) -> Tuple[bytes, str]:
    parts = []
    if reference:
        prompt = ("Keep the character of the reference image exactly the same: same face, hair, body and "
                  f"clothes. {prompt}")
        parts.append({"inline_data": {"mime_type": reference[1], "data": base64.b64encode(reference[0]).decode()}})
    parts.insert(0, {"text": f"{prompt}. No text, no letters, no watermark."})
    payload = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"responseModalities": ["IMAGE"],
                                    "imageConfig": {"aspectRatio": gemini_aspect(width, height)}}}
    try:
        r = await client.post(GEMINI_URL.format(model=_gemini_model()), json=payload,
                              headers={"x-goog-api-key": os.getenv("GEMINI_API_KEY", "").strip()})
    except httpx.HTTPError as e:
        raise GeminiUnavailable(f"network: {type(e).__name__}") from e
    if r.status_code != 200:
        msg = r.text[:300]
        if r.status_code in (400, 401, 403, 404, 429):
            _pause_gemini(f"{r.status_code} {msg}")  # billing, quota, key or model problem: won't fix itself soon
        raise GeminiUnavailable(f"HTTP {r.status_code}: {msg}")
    data = r.json()
    for cand in data.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                return base64.b64decode(inline["data"]), inline.get("mimeType") or inline.get("mime_type") or "image/png"
    reason = (data.get("promptFeedback") or {}).get("blockReason") or \
        ((data.get("candidates") or [{}])[0].get("finishReason")) or "no image"
    raise GeminiUnavailable(f"no image returned ({reason})")


def _parse_ref(ref: str) -> Optional[dict]:
    """The parameters of a reference link, if it is one of ours with a valid signature."""
    if not ref.startswith("/api/image?"):
        return None
    q = dict(urllib.parse.parse_qsl(ref.split("?", 1)[1]))
    try:
        p = {"prompt": q["p"], "width": int(q["w"]), "height": int(q["h"]), "seed": int(q["s"]),
             "ref": q.get("r", ""), "model": q.get("m", "")}
    except (KeyError, ValueError):
        return None
    return p if verify(p["prompt"], p["width"], p["height"], p["seed"], q.get("sig", ""), p["ref"], p["model"]) else None


async def _reference_image(client: httpx.AsyncClient, ref: str) -> Optional[Tuple[bytes, str]]:
    """The character sheet's bytes, identical for every scene of a video.
    Online it is read back through the app's own URL, which the CDN keeps once made (every scene then gets
    the very same picture); otherwise it is made once and kept in memory."""
    p = _parse_ref(ref)
    if not p or p["ref"]:  # not ours, or itself drawn from a reference (never chained)
        return None
    base = public_base_url()
    if base:
        try:
            r = await client.get(base + ref, timeout=180)
        except httpx.HTTPError:
            return None  # the scene is still drawn, only without the reference
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            return r.content, r.headers["content-type"].split(";")[0]
        return None
    if ref not in _REF_CACHE:
        _REF_CACHE[ref] = await fetch_image(p["prompt"], p["width"], p["height"], p["seed"], model=p["model"])
        while len(_REF_CACHE) > _REF_CACHE_MAX:
            _REF_CACHE.popitem(last=False)
    return _REF_CACHE[ref]


async def fetch_image(prompt: str, width: int, height: int, seed: int, ref: str = "",
                      model: str = "") -> Tuple[bytes, str]:
    quoted = urllib.parse.quote(prompt)
    key = _key()
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        if gemini_images_enabled():
            try:
                reference = await _reference_image(client, ref) if ref else None
                return await _gemini_image(client, prompt, width, height, reference)
            except GeminiUnavailable as e:
                log.warning("Gemini image failed (%s) — using Pollinations", e)
        if key:
            params = {"model": model if model in ALLOWED_MODELS else MODEL,
                      "width": width, "height": height, "seed": seed, "nologo": "true"}
            base = public_base_url()
            if ref and base and ref.startswith("/api/image?"):
                params["image"] = base + ref  # the reference sheet, served by this same proxy
            try:
                r = await client.get(
                    f"https://gen.pollinations.ai/image/{quoted}",
                    params=params,
                    headers={"Authorization": f"Bearer {key}"},
                )
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                    return r.content, r.headers["content-type"]
                # Out of pollen, revoked key, outage…: fall back to the anonymous endpoint (slower, still free).
                log.warning("Keyed Pollinations image failed (%s): %s — falling back to anonymous",
                            r.status_code, r.text[:120])
            except httpx.HTTPError as e:
                log.warning("Keyed Pollinations image error (%s) — falling back to anonymous", e)

        url = (f"https://image.pollinations.ai/prompt/{quoted}"
               f"?width={width}&height={height}&seed={seed}&nologo=true")
        for _ in range(4):
            r = await client.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return r.content, r.headers["content-type"]
            m = re.search(r"Retry after (\d+)\s*s", r.text, re.I)
            # Anonymous limit (402/429) or the free API at capacity (503 "at its limit right now"): wait the
            # time the service asks for, then try again.
            if r.status_code in (402, 429, 503) and m:
                await asyncio.sleep(min(int(m.group(1)) + 1, 50))
                continue
            break
        busy = r.status_code in (402, 429, 503)
        raise ImageError(f"Pollinations {r.status_code}: {r.text[:200]}", 503 if busy else 502)
