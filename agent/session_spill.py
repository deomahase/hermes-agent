"""Non-fatal handling of session-storage write failures for unattended runs.

Background
----------
When the canonical SessionDB append fails, the conversation loop stops the
turn and reports ``session_persistence_failed``.  For *interactive* surfaces
that is the correct trade: the transcript would be lost on restart, so the
loop refuses to run side-effecting tools from state that exists only in this
process, and the human simply re-sends the message.

For an *unattended* surface (cron) there is nobody to re-send.  The same
escalation converts a survivable storage warning into a dead job: every
scheduled job fails for as long as the write failure persists.  That is a
strictly worse outcome than losing one transcript.

This module keeps the interactive contract exactly as-is and makes the
failure non-fatal only where no human is present, spilling the in-memory
transcript to disk so the run is still auditable after the fact.

Nothing here touches the storage layer's contract: the DB write is still
attempted, still authoritative, and still reported when it fails.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Surfaces that run with no human able to re-send the turn.  Only these get
# the non-fatal path; CLI/gateway/desktop keep the hard stop.
UNATTENDED_PLATFORMS = frozenset({"cron"})


def persistence_failure_is_fatal(agent: Any) -> bool:
    """Return True when a session-write failure must stop the turn.

    Fatal for attended surfaces (a human can re-send).  Non-fatal for
    unattended ones, where killing the run loses the job as well as the
    transcript.
    """
    try:
        platform = (getattr(agent, "platform", None) or "").strip().lower()
    except Exception:
        return True
    return platform not in UNATTENDED_PLATFORMS


def _job_id_for(agent: Any) -> str:
    """Best-effort cron job id for the spill filename.

    The scheduler builds session ids as ``cron_<job_id>_<YYYYmmdd_HHMMSS>``
    (cron/scheduler.py), so the id is recoverable from the session id
    without threading a new parameter through the agent.
    """
    env_job = (os.environ.get("HERMES_CRON_JOB_ID") or "").strip()
    if env_job:
        return env_job
    session_id = str(getattr(agent, "session_id", "") or "")
    if session_id.startswith("cron_"):
        parts = session_id.split("_")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return session_id or "unknown"


def _orphaned_dir() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()) / "sessions" / "orphaned"


def _sanitize(messages: Optional[List[Dict]]) -> List[Dict]:
    """Coerce the in-memory message list into JSON-serializable rows."""
    rows: List[Dict] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            rows.append({"role": "unknown", "content": repr(msg)})
            continue
        row: Dict[str, Any] = {}
        for key, value in msg.items():
            # Drop private in-memory bookkeeping markers (e.g. the DB-persisted
            # sentinel) and anything that will not serialize cleanly.
            if isinstance(key, str) and key.startswith("_"):
                continue
            try:
                json.dumps(value)
                row[key] = value
            except (TypeError, ValueError):
                row[key] = repr(value)
        rows.append(row)
    return rows


def spill_orphaned_transcript(
    agent: Any,
    messages: Optional[List[Dict]],
    *,
    reason: str,
) -> Optional[str]:
    """Write the in-memory transcript to the orphaned-sessions directory.

    Returns the written path, or ``None`` if the spill itself failed.  A
    failed spill is logged and swallowed: it must never be the thing that
    kills the job we are trying to keep alive.
    """
    import hermes_time

    job_id = _job_id_for(agent)
    try:
        timestamp = hermes_time.now().strftime("%Y%m%dT%H%M%S")
    except Exception:
        from datetime import datetime

        timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")

    try:
        target_dir = _orphaned_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{timestamp}-{job_id}.json"
        payload = {
            "job_id": job_id,
            "session_id": getattr(agent, "session_id", None),
            "platform": getattr(agent, "platform", None),
            "model": getattr(agent, "model", None),
            "reason": reason,
            "spilled_at": timestamp,
            "messages": _sanitize(messages),
        }
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return str(path)
    except Exception as exc:
        logger.error(
            "Failed to spill orphaned transcript for job '%s': %s", job_id, exc
        )
        return None


def handle_nonfatal_persistence_failure(
    agent: Any,
    messages: Optional[List[Dict]],
    *,
    reason: str,
) -> Optional[str]:
    """Spill the transcript and log the failure at ERROR, then continue.

    Called only on unattended surfaces.  Clears the incremental-persistence
    flag so downstream tool dispatch is not short-circuited by a failure we
    have decided to survive.
    """
    path = spill_orphaned_transcript(agent, messages, reason=reason)
    job_id = _job_id_for(agent)
    if path:
        logger.error(
            "Session storage write failed for cron job '%s' (%s); transcript "
            "spilled to %s — continuing so the job still delivers.",
            job_id,
            reason,
            path,
        )
    else:
        logger.error(
            "Session storage write failed for cron job '%s' (%s); transcript "
            "could not be spilled — continuing so the job still delivers.",
            job_id,
            reason,
        )
    try:
        agent._incremental_persistence_failed = False
    except Exception:
        pass
    return path
