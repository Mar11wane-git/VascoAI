"""
Database housekeeping, at most once an hour across all server instances (triggered by /api/health,
which uptime monitors call regularly, and at startup):
  - sessions idle for longer than they stay valid, finished OAuth states, expired rate-limit counters;
  - agent runs left "running" by an instance that died (marked as errors, code "interrupted");
  - retention: agent runs after RUNS_RETENTION_DAYS, activity log after ACTIVITY_RETENTION_DAYS,
    monitored errors not seen for 30 days.
"""
import logging
import time
from typing import Dict

from backend import db, monitoring, security, videos
from backend.auth import SESSION_MAX_IDLE_DAYS
from backend.observability import log_event

RUNS_RETENTION_DAYS = 180
ACTIVITY_RETENTION_DAYS = 365
STUCK_RUN_HOURS = 1


def run() -> Dict[str, int]:
    done = {
        "sessions_expired": db.execute(
            "DELETE FROM sessions WHERE last_seen_at < NOW() - INTERVAL %s DAY", (SESSION_MAX_IDLE_DAYS,)),
        "oauth_states": db.execute("DELETE FROM oauth_states WHERE created_at < NOW() - INTERVAL 1 DAY"),
        "rate_limits": db.execute("DELETE FROM rate_limits WHERE expires_at < %s", (int(time.time()) - 60,)),
        "runs_interrupted": db.execute(
            "UPDATE agent_runs SET status='error', error_code='interrupted', finished_at=NOW() "
            "WHERE status='running' AND started_at < NOW() - INTERVAL %s HOUR", (STUCK_RUN_HOURS,)),
        "runs_purged": db.execute(
            "DELETE FROM agent_runs WHERE started_at < NOW() - INTERVAL %s DAY", (RUNS_RETENTION_DAYS,)),
        "activity_purged": db.execute(
            "DELETE FROM user_activity WHERE created_at < NOW() - INTERVAL %s DAY", (ACTIVITY_RETENTION_DAYS,)),
        "video_uploads_abandoned": videos.purge_abandoned(),
        "errors_purged": monitoring.purge(),
    }
    log_event("db_maintenance", **done)
    return done


def run_if_due() -> bool:
    """Runs the housekeeping if no instance did in the current hour. Never raises."""
    try:
        if not security.consume("maintenance", "global", 1, 3600):
            return False
        run()
        return True
    except db.DatabaseError as e:
        log_event("db_maintenance_failed", logging.WARNING, error=str(e))
        return False
