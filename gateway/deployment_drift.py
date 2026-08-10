"""Item E — deployment drift guard.

The 2026-08-10 outage in one sentence: the gateway process started Aug 4, the
fix landed Aug 7, and the process kept serving Aug 4 code for three days with
no signal that anything was stale. The payload fix was on disk the whole time
and never in memory.

Item D (the startup SHA banner) makes the loaded commit *visible once, at boot*.
That is necessary but not sufficient — nobody re-reads a boot log on day three.
This module closes the remaining hole: it periodically compares the SHA this
process actually LOADED against the current on-disk HEAD, and warns when they
diverge.

Design rules:

* **The running SHA is captured ONCE, at import/startup, and never re-read.**
  This is the whole point. Re-resolving it from ``.git`` on every check would
  just report HEAD == HEAD and pass forever — a guard that can never fire. The
  in-memory value is the only honest witness to what this process is running.
* **Warn, never act.** No auto-restart. An agent that restarts itself on drift
  turns a stale deploy into a restart loop the moment a check misfires.
* **Never raise.** A monitoring probe that can crash the gateway is worse than
  the drift it detects.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_DRIFT_CHECK_INTERVAL_S",
    "DriftStatus",
    "DeploymentDriftGuard",
]

#: How often to compare loaded SHA against on-disk HEAD. Drift is a
#: slow-moving condition (someone commits, or pulls); a 30-minute cadence
#: surfaces it the same working session without adding log noise.
DEFAULT_DRIFT_CHECK_INTERVAL_S = 1800


@dataclass(frozen=True)
class DriftStatus:
    """Result of one drift comparison."""

    drifted: bool
    running_sha: str
    disk_sha: str
    checked: bool = True
    reason: str = ""

    def warning_line(self) -> str:
        """One-line operator-facing warning, or "" when there is nothing to say."""
        if not self.drifted:
            return ""
        return (
            f"Deployment drift: this gateway is running {self.running_sha[:10]} "
            f"but the on-disk HEAD is now {self.disk_sha[:10]}. The newer code "
            f"is NOT loaded and will not be until the gateway restarts. "
            f"(2026-08-10: a 3-day-stale process served a bug that was already "
            f"fixed on disk.)"
        )


class DeploymentDriftGuard:
    """Compare the SHA loaded at startup against on-disk HEAD.

    Args:
        running_sha: The SHA this process actually loaded, captured at startup.
        resolve_disk_sha: Callable returning the CURRENT on-disk HEAD.
    """

    def __init__(
        self,
        running_sha: str,
        resolve_disk_sha: Callable[[], str],
        *,
        interval_s: int = DEFAULT_DRIFT_CHECK_INTERVAL_S,
    ) -> None:
        self._running_sha = (running_sha or "").strip()
        self._resolve_disk_sha = resolve_disk_sha
        self.interval_s = interval_s
        # Warn once per distinct drift target, so a 30-minute loop does not
        # reprint the same line 48 times a day. A NEW commit re-arms it.
        self._warned_for: Optional[str] = None

    @property
    def running_sha(self) -> str:
        return self._running_sha

    def check(self) -> DriftStatus:
        """One comparison. Never raises."""
        try:
            disk = (self._resolve_disk_sha() or "").strip()
        except Exception as exc:  # noqa: BLE001 - a probe must not crash the gateway
            logger.debug("Drift check could not resolve on-disk HEAD: %s", exc)
            return DriftStatus(
                drifted=False,
                running_sha=self._running_sha,
                disk_sha="",
                checked=False,
                reason=f"resolve_failed: {exc}",
            )

        # "unknown"/empty on either side means we cannot make a truthful
        # comparison. Reporting no-drift there would be a false all-clear, so
        # mark it unchecked instead.
        if not disk or disk == "unknown":
            return DriftStatus(
                drifted=False,
                running_sha=self._running_sha,
                disk_sha=disk,
                checked=False,
                reason="disk_sha_unavailable",
            )
        if not self._running_sha or self._running_sha == "unknown":
            return DriftStatus(
                drifted=False,
                running_sha=self._running_sha,
                disk_sha=disk,
                checked=False,
                reason="running_sha_unavailable",
            )

        return DriftStatus(
            drifted=(disk != self._running_sha),
            running_sha=self._running_sha,
            disk_sha=disk,
        )

    def check_and_log(self) -> DriftStatus:
        """Run one check and emit the warning at most once per drift target."""
        status = self.check()
        if not status.drifted:
            return status
        if self._warned_for == status.disk_sha:
            return status  # already warned for this exact commit
        self._warned_for = status.disk_sha
        logger.warning("%s", status.warning_line())
        return status
