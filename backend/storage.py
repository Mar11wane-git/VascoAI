"""
Cloud storage for exported videos, on any S3-compatible service (Cloudflare R2 — 10 GB free —, Backblaze B2,
AWS S3, MinIO...). Files never go through this server (Vercel caps request bodies at 4.5 MB): the browser
uploads straight to the bucket with a short-lived presigned URL, and gets presigned links to watch them.

Configuration (all required to enable it):
    S3_ENDPOINT            e.g. https://<account-id>.r2.cloudflarestorage.com
    S3_BUCKET              bucket name
    S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY
    S3_REGION              "auto" for R2 (default), e.g. "us-east-1" for AWS
    S3_PUBLIC_BASE_URL     optional public domain of the bucket; otherwise links are presigned (private bucket)
The bucket needs a CORS rule allowing PUT from the app's origin (see README).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
import urllib.parse
from typing import Dict, Optional

import httpx

MAX_VIDEO_MB = 200
UPLOAD_EXPIRES_S = 15 * 60
VIEW_EXPIRES_S = 24 * 3600


def _cfg() -> Dict[str, str]:
    return {
        "endpoint": os.getenv("S3_ENDPOINT", "").strip().rstrip("/"),
        "bucket": os.getenv("S3_BUCKET", "").strip(),
        "access": os.getenv("S3_ACCESS_KEY_ID", "").strip(),
        "secret": os.getenv("S3_SECRET_ACCESS_KEY", "").strip(),
        "region": os.getenv("S3_REGION", "").strip() or "auto",
        "public": os.getenv("S3_PUBLIC_BASE_URL", "").strip().rstrip("/"),
    }


def enabled() -> bool:
    c = _cfg()
    return all(c[k] for k in ("endpoint", "bucket", "access", "secret"))


def _quote(value: str, safe: str = "~") -> str:
    return urllib.parse.quote(value, safe=safe)


def presign(method: str, host: str, path: str, *, region: str, access_key: str, secret_key: str,
            expires: int = 900, now: Optional[dt.datetime] = None, scheme: str = "https") -> str:
    """AWS Signature Version 4 query-string presigned URL (only the Host header is signed)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/{region}/s3/aws4_request"
    query = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(int(expires)),
        "X-Amz-SignedHeaders": "host",
    }
    canonical_query = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query.items()))
    canonical_uri = _quote(path, safe="/~")
    canonical_request = "\n".join([method.upper(), canonical_uri, canonical_query, f"host:{host}\n", "host",
                                   "UNSIGNED-PAYLOAD"])
    string_to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                                hashlib.sha256(canonical_request.encode()).hexdigest()])

    def h(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    signing_key = h(h(h(h(("AWS4" + secret_key).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{scheme}://{host}{canonical_uri}?{canonical_query}&X-Amz-Signature={signature}"


def object_url(method: str, key: str, expires: int) -> str:
    """Presigned URL for an object of the configured bucket (path-style addressing)."""
    c = _cfg()
    u = urllib.parse.urlparse(c["endpoint"])
    return presign(method, u.netloc, f"{u.path}/{c['bucket']}/{key}", region=c["region"], access_key=c["access"],
                   secret_key=c["secret"], expires=expires, scheme=u.scheme or "https")


def upload_url(key: str) -> str:
    return object_url("PUT", key, UPLOAD_EXPIRES_S)


def view_url(key: str) -> str:
    c = _cfg()
    if c["public"]:
        return f"{c['public']}/{_quote(key, safe='/~')}"
    return object_url("GET", key, VIEW_EXPIRES_S)


def head(key: str) -> Optional[int]:
    """Size of the stored object, or None if it isn't there."""
    r = httpx.head(object_url("HEAD", key, 300), timeout=20)
    if r.status_code == 200:
        return int(r.headers.get("content-length") or 0)
    return None


def delete(key: str) -> bool:
    r = httpx.delete(object_url("DELETE", key, 300), timeout=20)
    return r.status_code in (200, 204, 404)
