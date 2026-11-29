"""The user's videos kept in cloud storage (see storage.py): upload slots, listing, deletion."""
from __future__ import annotations

import logging
import secrets
from typing import Any, Dict, List

from backend import db, storage

log = logging.getLogger("vasco.videos")
MAX_VIDEOS_PER_USER = 50
ASPECTS = {"9:16", "16:9", "1:1"}


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"], "title": row["title"], "aspect": row["aspect"], "duration_s": int(row["duration_s"] or 0),
        "size_bytes": int(row["size_bytes"] or 0), "created_at": db.to_ts(row["created_at"]),
        "url": storage.view_url(row["object_key"]),
    }


def start_upload(user_id: str, title: str, size_bytes: int, duration_s: float, aspect: str) -> Dict[str, Any]:
    """Reserves a video and returns the presigned URL the browser PUTs the MP4 to."""
    if not storage.enabled():
        raise ValueError("Le stockage cloud n'est pas configuré sur ce serveur.")
    if size_bytes <= 0 or size_bytes > storage.MAX_VIDEO_MB * 1024 * 1024:
        raise ValueError(f"Vidéo trop lourde ({storage.MAX_VIDEO_MB} Mo maximum).")
    n = db.query_one("SELECT COUNT(*) AS n FROM videos WHERE user_id=%s AND status='ready'", (user_id,))["n"]
    if int(n) >= MAX_VIDEOS_PER_USER:
        raise ValueError(f"Limite de {MAX_VIDEOS_PER_USER} vidéos atteinte : supprimez-en une d'abord.")
    vid = secrets.token_hex(8)
    key = f"videos/{user_id}/{vid}.mp4"
    db.execute(
        "INSERT INTO videos (id, user_id, object_key, title, aspect, duration_s, size_bytes) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (vid, user_id, key, (title or "Vidéo Vasco").strip()[:200], aspect if aspect in ASPECTS else "9:16",
         int(max(0, duration_s)), int(size_bytes)),
    )
    return {"id": vid, "upload_url": storage.upload_url(key), "method": "PUT",
            "headers": {"Content-Type": "video/mp4"}, "expires_in": storage.UPLOAD_EXPIRES_S}


def complete_upload(user_id: str, vid: str) -> Dict[str, Any]:
    row = db.query_one("SELECT * FROM videos WHERE id=%s AND user_id=%s", (vid, user_id))
    if not row:
        raise LookupError("Vidéo introuvable.")
    size = storage.head(row["object_key"])
    if size is None:
        raise ValueError("Le fichier n'est pas arrivé dans le stockage. Réessayez l'envoi.")
    if size > storage.MAX_VIDEO_MB * 1024 * 1024:  # the presigned PUT can't cap the size itself
        storage.delete(row["object_key"])
        db.execute("DELETE FROM videos WHERE id=%s", (vid,))
        raise ValueError(f"Vidéo trop lourde ({storage.MAX_VIDEO_MB} Mo maximum).")
    db.execute("UPDATE videos SET status='ready', size_bytes=%s WHERE id=%s", (size, vid))
    row.update(status="ready", size_bytes=size)
    return _public(row)


def list_videos(user_id: str) -> List[Dict[str, Any]]:
    rows = db.query("SELECT * FROM videos WHERE user_id=%s AND status='ready' ORDER BY created_at DESC LIMIT 100",
                    (user_id,))
    return [_public(r) for r in rows]


def delete_video(user_id: str, vid: str) -> bool:
    row = db.query_one("SELECT object_key FROM videos WHERE id=%s AND user_id=%s", (vid, user_id))
    if not row:
        return False
    if storage.enabled() and not storage.delete(row["object_key"]):
        raise ValueError("Suppression impossible dans le stockage pour le moment. Réessayez.")
    db.execute("DELETE FROM videos WHERE id=%s", (vid,))
    return True


def delete_all_for_user(user_id: str) -> None:
    """Account deletion: the files too, not only the rows (best effort)."""
    if not storage.enabled():
        return
    for row in db.query("SELECT object_key FROM videos WHERE user_id=%s", (user_id,)):
        try:
            storage.delete(row["object_key"])
        except Exception as e:  # noqa: BLE001 - never block an account deletion
            log.warning("video %s not deleted: %s", row["object_key"], e)


def purge_abandoned() -> int:
    """Uploads started more than a day ago and never completed (maintenance)."""
    rows = db.query("SELECT id, object_key FROM videos WHERE status='uploading' AND created_at < NOW() - INTERVAL 1 DAY")
    for row in rows:
        if storage.enabled():
            try:
                storage.delete(row["object_key"])
            except Exception:  # noqa: BLE001
                pass
        db.execute("DELETE FROM videos WHERE id=%s", (row["id"],))
    return len(rows)
