"""
AI images through a small server-side proxy (/api/image), used by generate_image and create_video.

- With POLLINATIONS_API_KEY (free account at enter.pollinations.ai): fast images from the keyed API, the key
  never leaves the server.
- Without a key, or when the keyed API fails (pollen used up, key revoked, outage): the anonymous Pollinations
  endpoint (about one image every 45 s per IP); the proxy waits and retries when told to.

Image URLs are signed, so the proxy cannot be used by others to spend the key on arbitrary prompts.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import urllib.parse
from typing import Tuple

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


async def fetch_image(prompt: str, width: int, height: int, seed: int, ref: str = "",
                      model: str = "") -> Tuple[bytes, str]:
    quoted = urllib.parse.quote(prompt)
    key = _key()
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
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
        for _ in range(3):
            r = await client.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return r.content, r.headers["content-type"]
            m = re.search(r"Retry after (\d+)s", r.text)
            if r.status_code in (402, 429) and m:  # anonymous limit: wait the time the service asks for
                await asyncio.sleep(min(int(m.group(1)) + 1, 50))
                continue
            break
        raise ImageError(f"Pollinations {r.status_code}: {r.text[:200]}", 429 if r.status_code in (402, 429) else 502)
