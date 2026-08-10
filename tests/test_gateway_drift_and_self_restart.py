"""Tests for items E/F and the context-overflow mislabel fix (2026-08-10).

E. Drift guard      — periodic running-SHA vs on-disk-HEAD comparison, warn only.
F. Self-restart     — agent-triggered reload through the sanctioned exit-75 path.
3. Mislabel         — a malformed-payload 400 must NOT log as "context-overflow".

Run: venv/bin/pytest tests/test_gateway_drift_and_self_restart.py -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from gateway.deployment_drift import (  # noqa: E402
    DEFAULT_DRIFT_CHECK_INTERVAL_S,
    DeploymentDriftGuard,
)
from gateway.self_restart import (  # noqa: E402
    MIN_RESTART_INTERVAL_S,
    evaluate_self_restart,
    record_restart_attempt,
)

SHA_A = "953632dd91346a137ecba43a40fce1ff89d62f01"
SHA_B = "f9c9580edb6f34e372bc371f4dfe43e9c322a8ee"


# ---------------------------------------------------------------------------
# Item E — drift guard
# ---------------------------------------------------------------------------
class TestDeploymentDriftGuard(unittest.TestCase):

    def test_no_drift_when_shas_match(self):
        g = DeploymentDriftGuard(SHA_A, lambda: SHA_A)
        s = g.check()
        self.assertFalse(s.drifted)
        self.assertTrue(s.checked)
        self.assertEqual(s.warning_line(), "")

    def test_drift_detected_when_disk_advances(self):
        """The outage shape: process loaded A, disk moved to B."""
        g = DeploymentDriftGuard(SHA_A, lambda: SHA_B)
        s = g.check()
        self.assertTrue(s.drifted)
        self.assertIn(SHA_A[:10], s.warning_line())
        self.assertIn(SHA_B[:10], s.warning_line())

    def test_running_sha_is_captured_not_re_resolved(self):
        """The guard must compare a FIXED in-memory SHA against live disk.

        If it re-read the running SHA from .git on each check it would compare
        HEAD to HEAD and could never fire — the exact bug that would make this
        whole item useless. Move disk forward; the guard's own running_sha must
        NOT follow it.
        """
        disk = {"sha": SHA_A}
        g = DeploymentDriftGuard(SHA_A, lambda: disk["sha"])
        self.assertFalse(g.check().drifted)
        disk["sha"] = SHA_B  # someone commits
        s = g.check()
        self.assertTrue(s.drifted)
        self.assertEqual(g.running_sha, SHA_A, "running SHA must not track disk")

    def test_unresolvable_disk_sha_is_unchecked_not_all_clear(self):
        """A failed probe must not report a reassuring 'no drift'."""
        for bad in ("", "unknown"):
            s = DeploymentDriftGuard(SHA_A, lambda b=bad: b).check()
            self.assertFalse(s.drifted)
            self.assertFalse(s.checked, f"{bad!r} must be reported as unchecked")

    def test_unknown_running_sha_is_unchecked(self):
        s = DeploymentDriftGuard("unknown", lambda: SHA_B).check()
        self.assertFalse(s.checked)

    def test_resolver_exception_never_propagates(self):
        def boom():
            raise RuntimeError("git exploded")

        s = DeploymentDriftGuard(SHA_A, boom).check()
        self.assertFalse(s.drifted)
        self.assertFalse(s.checked)
        self.assertIn("resolve_failed", s.reason)

    def test_warns_once_per_drift_target(self):
        """A 30-min loop must not reprint the same warning 48x/day."""
        g = DeploymentDriftGuard(SHA_A, lambda: SHA_B)
        with self.assertLogs("gateway.deployment_drift", level="WARNING") as cap:
            g.check_and_log()
            g.check_and_log()
            g.check_and_log()
        self.assertEqual(len(cap.records), 1)

    def test_new_commit_rearms_the_warning(self):
        disk = {"sha": SHA_B}
        g = DeploymentDriftGuard(SHA_A, lambda: disk["sha"])
        with self.assertLogs("gateway.deployment_drift", level="WARNING") as c1:
            g.check_and_log()
        self.assertEqual(len(c1.records), 1)
        disk["sha"] = "cb2f5d9c8465a89b3cd4dedfc9fa8dcfe0f840c0"
        with self.assertLogs("gateway.deployment_drift", level="WARNING") as c2:
            g.check_and_log()
        self.assertEqual(len(c2.records), 1)

    def test_interval_is_sane(self):
        self.assertGreaterEqual(DEFAULT_DRIFT_CHECK_INTERVAL_S, 60)
        self.assertLessEqual(DEFAULT_DRIFT_CHECK_INTERVAL_S, 86400)

    def test_watcher_is_wired_into_startup(self):
        import inspect

        import gateway.run as GR

        src = inspect.getsource(GR.GatewayRunner.start)
        self.assertIn("_deployment_drift_watcher", src)
        self.assertIn("_running_commit_sha", src)


# ---------------------------------------------------------------------------
# Item F — self-restart policy
# ---------------------------------------------------------------------------
class TestSelfRestartPolicy(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _eval(self, **kw):
        base = dict(
            running_sha=SHA_A,
            disk_sha=SHA_B,
            supervised=True,
            hermes_home=self.home,
        )
        base.update(kw)
        return evaluate_self_restart(**base)

    def test_allowed_when_supervised_and_drifted(self):
        d = self._eval()
        self.assertTrue(d.allowed)
        self.assertIn("75", d.explain())

    def test_refused_when_not_supervised(self):
        """Exit 75 without a supervisor just stops the gateway for good."""
        d = self._eval(supervised=False)
        self.assertFalse(d.allowed)
        self.assertIn("supervisor", d.reason)

    def test_refused_when_no_drift(self):
        """This is the anti-loop property: post-restart the SHAs match."""
        d = self._eval(running_sha=SHA_A, disk_sha=SHA_A)
        self.assertFalse(d.allowed)
        self.assertIn("already running", d.reason)

    def test_force_overrides_no_drift(self):
        d = self._eval(running_sha=SHA_A, disk_sha=SHA_A, force=True)
        self.assertTrue(d.allowed)

    def test_refused_when_disk_sha_unknown(self):
        for bad in ("", "unknown"):
            d = self._eval(disk_sha=bad)
            self.assertFalse(d.allowed)
            self.assertIn("unresolvable", d.reason)

    def test_refused_when_running_sha_unknown(self):
        d = self._eval(running_sha="unknown")
        self.assertFalse(d.allowed)

    def test_rate_limited_after_a_recent_attempt(self):
        record_restart_attempt(self.home)
        d = self._eval()
        self.assertFalse(d.allowed)
        self.assertIn("rate limited", d.reason)

    def test_allowed_again_after_the_interval(self):
        record_restart_attempt(self.home, now=time.time() - MIN_RESTART_INTERVAL_S - 1)
        self.assertTrue(self._eval().allowed)

    def test_rate_limit_survives_a_restart(self):
        """In-memory counters are reset by the very event they limit."""
        record_restart_attempt(self.home)
        self.assertTrue((self.home / ".agent_restart_stamp.json").exists())
        # A "fresh process" reads the same on-disk stamp.
        self.assertFalse(self._eval().allowed)

    def test_crash_loop_is_bounded(self):
        """Boot-crash scenario: second request inside the window is refused."""
        first = self._eval()
        self.assertTrue(first.allowed)
        record_restart_attempt(self.home)  # stamped before exiting
        self.assertFalse(self._eval().allowed, "a crash-on-boot must not spin")

    def test_min_interval_exceeds_a_boot(self):
        self.assertGreaterEqual(MIN_RESTART_INTERVAL_S, 300)


class TestSelfRestartUsesSanctionedPath(unittest.TestCase):
    """The whole point of item F: extend the guard, don't defeat it."""

    def test_method_exists(self):
        import gateway.run as GR

        self.assertTrue(hasattr(GR.GatewayRunner, "reload_code_if_drifted"))

    def test_uses_request_restart_via_service(self):
        import inspect

        import gateway.run as GR

        src = inspect.getsource(GR.GatewayRunner.reload_code_if_drifted)
        self.assertIn("via_service=True", src)
        self.assertIn("request_restart", src)

    def test_does_not_shell_out_or_use_launchctl(self):
        """No subprocess, no launchctl, no detached helper — those are blocked.

        Scans EXECUTABLE code only. The docstring legitimately names the
        forbidden mechanisms while explaining why they are not used, so a raw
        substring scan would flag the very comment documenting the decision
        (same trap as the fallback-string test in the sibling suite).
        """
        import ast
        import inspect

        import gateway.run as GR

        src = inspect.getsource(GR.GatewayRunner.reload_code_if_drifted)
        tree = ast.parse(textwrap.dedent(src))

        # Strip docstrings, then render what actually executes.
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if (
                isinstance(body, list)
                and body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body.pop(0)
        code = ast.unparse(tree)

        for forbidden in ("launchctl", "subprocess", "Popen", "os.system", "setsid"):
            self.assertNotIn(
                forbidden, code,
                f"self-restart must not use {forbidden} — that is the blocked path",
            )
        # Positive control: the scan can see code that IS there.
        self.assertIn("request_restart", code)
        self.assertIn("detached=False", code)

    def test_stamps_before_restarting(self):
        """A process that exits cannot record its own attempt afterwards."""
        import inspect

        import gateway.run as GR

        src = inspect.getsource(GR.GatewayRunner.reload_code_if_drifted)
        self.assertLess(
            src.index("record_restart_attempt(home)"),
            src.index("self.request_restart("),
            "the attempt must be stamped BEFORE the restart is requested",
        )


# ---------------------------------------------------------------------------
# Item 3 — context-overflow mislabel
# ---------------------------------------------------------------------------
class TestPayloadFailureNotLabelledOverflow(unittest.TestCase):
    """Replicates the gateway's classifier ordering on the real 11:05 error.

    The persistence-path logic is inline in a very large async method, so these
    tests pin the ORDERING CONTRACT that fixes the mislabel, plus assert the
    source no longer gates the payload test on `not is_context_overflow`.
    """

    REAL_ERR = (
        "Error code: 400 - {'type': 'error', 'error': {'type': "
        "'invalid_request_error', 'message': 'messages: text content blocks "
        "must contain non-whitespace text'}}"
    ).lower()

    PAYLOAD_MARKERS = (
        "non-whitespace text", "invalid_request_error",
        "text content blocks must contain", "messages: ",
        "tool_use ids were found without", "unexpected role",
        "must be a non-empty array",
    )
    OVERFLOW_MARKERS = (
        "context length", "context size", "context window", "maximum context",
        "token limit", "too many tokens", "reduce the length",
        "exceeds the limit", "request entity too large", "prompt is too long",
        "payload too large", "input is too long",
    )

    def _classify(self, err, history_len, compression_exhausted=False):
        """Mirror of the FIXED ordering in gateway/run.py."""
        payload = any(p in err for p in self.PAYLOAD_MARKERS)
        overflow = (not payload) and (
            compression_exhausted
            or any(p in err for p in self.OVERFLOW_MARKERS)
            or ("400" in err and history_len > 50)
        )
        return payload, overflow

    def test_the_real_400_on_a_long_session_is_payload_not_overflow(self):
        """The incident: 400 + 574-message session. Was mislabelled overflow."""
        payload, overflow = self._classify(self.REAL_ERR, history_len=574)
        self.assertTrue(payload, "must classify as terminal payload failure")
        self.assertFalse(overflow, "must NOT classify as context overflow")

    def test_old_ordering_would_have_mislabelled_it(self):
        """Positive control: prove the bug was real under the OLD ordering."""
        err, hist = self.REAL_ERR, 574
        old_overflow = "400" in err and hist > 50
        old_payload = (not old_overflow) and any(
            p in err for p in self.PAYLOAD_MARKERS
        )
        self.assertTrue(old_overflow, "old code labelled this overflow")
        self.assertFalse(old_payload, "old code could not reach the payload branch")

    def test_genuine_overflow_still_classifies_as_overflow(self):
        payload, overflow = self._classify(
            "error: prompt is too long for this model", history_len=900
        )
        self.assertFalse(payload)
        self.assertTrue(overflow)

    def test_compression_exhausted_is_overflow(self):
        payload, overflow = self._classify(
            "some failure", history_len=900, compression_exhausted=True
        )
        self.assertFalse(payload)
        self.assertTrue(overflow)

    def test_generic_400_without_payload_markers_still_overflow(self):
        """The heuristic is preserved for genuinely unidentified 400s."""
        payload, overflow = self._classify(
            "http 400 - something unrecognised", history_len=600
        )
        self.assertFalse(payload)
        self.assertTrue(overflow)

    def test_payload_400_on_a_SHORT_session_also_classifies_as_payload(self):
        payload, overflow = self._classify(self.REAL_ERR, history_len=3)
        self.assertTrue(payload)
        self.assertFalse(overflow)

    def test_source_no_longer_gates_payload_on_not_overflow(self):
        """The structural fix, asserted against the real file."""
        src = Path(REPO_ROOT, "gateway", "run.py").read_text(encoding="utf-8")
        i_payload = src.index("is_terminal_payload_failure = agent_failed_early")
        i_overflow = src.index("is_context_overflow_failure = (")
        self.assertLess(
            i_payload, i_overflow,
            "payload classification must be evaluated BEFORE overflow",
        )
        self.assertIn("and not is_terminal_payload_failure", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
