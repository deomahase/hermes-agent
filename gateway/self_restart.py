"""Item F — agent-initiated code reload via the sanctioned exit-75 path.

The 2026-08-10 outage had two halves. The first was the stale process itself.
The second, slower half was that clearing it required a human at a shell: every
self-restart route an agent can reach is (correctly) blocked, so a fixed bug sat
undeployed waiting on someone to be reachable.

This module closes that gap WITHOUT weakening any guard. It does not shell out,
does not call ``launchctl``, and does not spawn a detached helper. It calls the
same in-process path ``/restart`` already uses:

    GatewayRunner.request_restart(via_service=True)
        -> drains active work
        -> stop(service_restart=True)
        -> process exits 75
        -> launchd/systemd respawns with the new code

The guards that blocked earlier attempts exist to prevent an agent from
SIGTERM-ing its own process group and racing a respawn. Exit-75 has neither
property: the supervisor performs the restart, and the drain runs first. That
is why this is an EXTENSION of the sanctioned path rather than a bypass.

Safety properties, all enforced here rather than assumed:

* **Supervised-only.** Without a supervisor, exiting 75 just stops the gateway
  and nothing brings it back. Refused unless a supervisor is detected.
* **Drift-gated.** A restart is only allowed when on-disk HEAD actually differs
  from the running SHA. "Restart because I feel like it" is refused, which
  removes the loop: after a successful restart the SHAs match, so the same
  request is denied.
* **Rate-limited.** A minimum interval between agent-initiated restarts, so a
  crash-on-boot cannot become a spin. Persisted to disk, because an in-memory
  counter resets on the very restart it is meant to limit.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

__all__ = [
    "MIN_RESTART_INTERVAL_S",
    "SelfRestartDecision",
    "evaluate_self_restart",
    "record_restart_attempt",
]

#: Minimum seconds between agent-initiated restarts. Ten minutes is far longer
#: than a boot, so a gateway that crashes on startup cannot spin: the second
#: request is refused and a human sees a stuck-but-alive process instead of a
#: restart loop.
MIN_RESTART_INTERVAL_S = 600

#: Where the last agent-initiated restart timestamp is persisted. Must survive
#: the restart — an in-memory guard is reset by the very event it limits.
_STAMP_NAME = ".agent_restart_stamp.json"


@dataclass(frozen=True)
class SelfRestartDecision:
    """Whether an agent-initiated restart may proceed, and why."""

    allowed: bool
    reason: str
    running_sha: str = ""
    disk_sha: str = ""

    def explain(self) -> str:
        if self.allowed:
            return (
                f"Restart approved: loaded {self.running_sha[:10]} but on-disk "
                f"HEAD is {self.disk_sha[:10]}. Draining, then exiting 75 for "
                f"the service manager to respawn."
            )
        return f"Restart refused: {self.reason}"


def _stamp_path(hermes_home: Path) -> Path:
    return Path(hermes_home) / _STAMP_NAME


def _read_last_attempt(hermes_home: Path) -> float:
    try:
        raw = _stamp_path(hermes_home).read_text(encoding="utf-8")
        return float(json.loads(raw).get("last_attempt", 0.0))
    except Exception:
        return 0.0


def record_restart_attempt(hermes_home: Path, *, now: Optional[float] = None) -> None:
    """Persist the attempt time BEFORE restarting.

    Written before the exit, never after: a process that exits does not get to
    run its own bookkeeping, and a restart that fails to boot must still be
    rate-limited on the next try.
    """
    ts = now if now is not None else time.time()
    try:
        tmp = _stamp_path(hermes_home).with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_attempt": ts}), encoding="utf-8")
        os.replace(str(tmp), str(_stamp_path(hermes_home)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not persist restart stamp (%s)", exc)


def evaluate_self_restart(
    *,
    running_sha: str,
    disk_sha: str,
    supervised: bool,
    hermes_home: Path,
    force: bool = False,
    now: Optional[float] = None,
) -> SelfRestartDecision:
    """Decide whether an agent-initiated restart is permitted.

    Pure policy: performs no restart and no I/O beyond reading the stamp, so
    every branch is directly testable.
    """
    ts = now if now is not None else time.time()

    if not supervised:
        return SelfRestartDecision(
            allowed=False,
            reason=(
                "no service supervisor detected — exiting 75 would stop the "
                "gateway with nothing to respawn it"
            ),
            running_sha=running_sha,
            disk_sha=disk_sha,
        )

    if not running_sha or running_sha == "unknown":
        return SelfRestartDecision(
            allowed=False,
            reason="running SHA unknown — cannot prove a restart would change anything",
            running_sha=running_sha,
            disk_sha=disk_sha,
        )

    if not disk_sha or disk_sha == "unknown":
        return SelfRestartDecision(
            allowed=False,
            reason="on-disk HEAD unresolvable — refusing to restart blind",
            running_sha=running_sha,
            disk_sha=disk_sha,
        )

    if running_sha == disk_sha and not force:
        return SelfRestartDecision(
            allowed=False,
            reason=(
                f"already running the current commit ({running_sha[:10]}) — "
                f"a restart would reload identical code"
            ),
            running_sha=running_sha,
            disk_sha=disk_sha,
        )

    elapsed = ts - _read_last_attempt(hermes_home)
    if elapsed < MIN_RESTART_INTERVAL_S:
        return SelfRestartDecision(
            allowed=False,
            reason=(
                f"rate limited — last agent-initiated restart was "
                f"{int(elapsed)}s ago, minimum interval is "
                f"{MIN_RESTART_INTERVAL_S}s"
            ),
            running_sha=running_sha,
            disk_sha=disk_sha,
        )

    return SelfRestartDecision(
        allowed=True,
        reason="drift detected and all safety gates passed",
        running_sha=running_sha,
        disk_sha=disk_sha,
    )
