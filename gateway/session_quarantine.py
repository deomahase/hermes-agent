"""Auto-quarantine for sessions wedged by repeated terminal failures.

A terminal payload 4xx is deterministic: the assembled message array itself is
invalid, so every subsequent turn re-sends the same poisoned history and fails
identically. On 2026-08-10 this produced the same 120-character reply at 11:05
and again at 12:20 — the session was wedged and only a manual ``/reset`` could
clear it.

This module counts CONSECUTIVE terminal failures per session and, at the
threshold, moves the session's context aside so a clean one can take over.

Design rules:

* **Move, never delete.** The wedged transcript is the only evidence of what
  poisoned the array. Quarantine uses ``os.replace``/``shutil.move`` and never
  ``rm`` — a destructive default would erase the diagnostic exactly when it is
  most needed.
* **Consecutive, not cumulative.** One success resets the counter. A session
  that fails once an hour all day is not wedged; three failures back-to-back is.
* **Idempotent.** Re-quarantining an already-moved session is a no-op rather
  than an error, so a retry storm cannot produce a pile of copies.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "QUARANTINE_THRESHOLD",
    "QuarantineResult",
    "SessionFailureTracker",
    "quarantine_session_file",
]

#: Consecutive terminal failures tolerated before a session is set aside.
#: Two is within the range of a transient coincidence; three back-to-back
#: identical terminal failures is a wedged session, which is exactly the
#: 11:05 → 12:20 pattern this exists to break.
QUARANTINE_THRESHOLD = 3

#: Subdirectory (under the sessions dir) that receives quarantined contexts.
QUARANTINE_DIRNAME = "quarantined"


@dataclass
class QuarantineResult:
    """Outcome of a quarantine attempt."""

    quarantined: bool
    session_id: str
    moved_from: Optional[str] = None
    moved_to: Optional[str] = None
    reason: str = ""

    def chat_line(self) -> str:
        """The single in-channel line announcing the quarantine.

        One line, not a paragraph: this fires when the user is already
        frustrated, and it must say what happened and where the evidence went
        without burying either.
        """
        if not self.quarantined:
            return ""
        where = self.moved_to or "(nothing on disk to move)"
        return (
            f"🚨 Session quarantined after {QUARANTINE_THRESHOLD} consecutive "
            f"terminal failures — starting a clean context. The previous "
            f"context was moved (not deleted) to: {where}"
        )


def quarantine_session_file(
    session_id: str,
    sessions_dir: Path,
    *,
    now: Optional[datetime] = None,
    reason: str = "consecutive_terminal_failures",
) -> QuarantineResult:
    """Move ``<session_id>.jsonl`` aside under a timestamped name.

    Returns a result describing what moved. A session with no transcript file
    on disk (SQLite-only) still reports ``quarantined=True`` — the caller's
    job of starting a clean context is what matters, and there is simply no
    file to relocate.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    sessions_dir = Path(sessions_dir)
    src = sessions_dir / f"{session_id}.jsonl"

    if not src.exists():
        logger.info(
            "Quarantine for session %s: no transcript file at %s "
            "(SQLite-only session); proceeding with clean context.",
            session_id, src,
        )
        return QuarantineResult(
            quarantined=True,
            session_id=session_id,
            moved_from=None,
            moved_to=None,
            reason=reason,
        )

    dest_dir = sessions_dir / QUARANTINE_DIRNAME

    try:
        # mkdir must be INSIDE the try: if the destination path is occupied by
        # a file, or the volume is read-only, this raises — and an escaping
        # exception here would propagate into the gateway turn instead of
        # being reported as a failed quarantine.
        dest_dir.mkdir(parents=True, exist_ok=True)

        stamp_name = f"{session_id}.quarantined_{stamp}.jsonl"
        dest = dest_dir / stamp_name

        # Never clobber an existing quarantine artifact.
        suffix = 1
        while dest.exists():
            dest = dest_dir / f"{session_id}.quarantined_{stamp}_{suffix}.jsonl"
            suffix += 1

        # os.replace is atomic within a filesystem; shutil.move handles the
        # cross-device case. Neither deletes the payload.
        try:
            os.replace(str(src), str(dest))
        except OSError:
            shutil.move(str(src), str(dest))
    except Exception as exc:
        logger.error(
            "Quarantine FAILED for session %s (src=%s dest_dir=%s): %s. "
            "Leaving the session in place — a failed move must not be "
            "reported as a successful quarantine.",
            session_id, src, dest_dir, exc,
        )
        return QuarantineResult(
            quarantined=False,
            session_id=session_id,
            moved_from=str(src),
            moved_to=None,
            reason=f"move_failed: {exc}",
        )

    logger.warning(
        "Session %s QUARANTINED after %d consecutive terminal failures: "
        "context moved %s -> %s (reason=%s)",
        session_id, QUARANTINE_THRESHOLD, src, dest, reason,
    )
    return QuarantineResult(
        quarantined=True,
        session_id=session_id,
        moved_from=str(src),
        moved_to=str(dest),
        reason=reason,
    )


@dataclass
class SessionFailureTracker:
    """Count consecutive terminal failures per session key.

    Terminal failures only. Transient ones (429, 5xx, connection error) must
    NOT feed this counter: the session is not wedged, and quarantining it
    would throw away good context over a network blip.
    """

    threshold: int = QUARANTINE_THRESHOLD
    _counts: Dict[str, int] = field(default_factory=dict)

    def record_success(self, session_key: str) -> None:
        """Clear the streak. A completed turn proves the context is usable."""
        self._counts.pop(session_key, None)

    def record_transient_failure(self, session_key: str) -> None:
        """Explicit no-op, so the distinction is visible at call sites."""
        return None

    def record_terminal_failure(self, session_key: str) -> int:
        """Register a terminal failure and return the new consecutive count."""
        count = self._counts.get(session_key, 0) + 1
        self._counts[session_key] = count
        logger.warning(
            "Terminal failure %d/%d for session_key=%s",
            count, self.threshold, session_key,
        )
        return count

    def count(self, session_key: str) -> int:
        return self._counts.get(session_key, 0)

    def should_quarantine(self, session_key: str) -> bool:
        return self._counts.get(session_key, 0) >= self.threshold

    def reset(self, session_key: str) -> None:
        """Clear the streak after acting on it, so we don't re-fire instantly."""
        self._counts.pop(session_key, None)
