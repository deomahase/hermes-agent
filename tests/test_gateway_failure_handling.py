"""Tests for the 2026-08-10 wedged-session incident fixes (items A-D).

Context: a terminal HTTP 400 ("text content blocks must contain non-whitespace
text") wedged session 20260810_083039_0dd00f71. The same 120-character reply
was emitted at 11:05 and again at 12:20 — the session re-sent the same rejected
message array every turn and nothing broke the loop.

A. Single error renderer   — one function owns user-facing failure text.
B. Incident ID required    — the unclassified path cannot render without
                             incident_id AND http_status, enforced at the
                             signature/constructor, not by convention.
C. Auto-quarantine         — 3 consecutive terminal failures moves the context
                             aside (mv, never rm) and starts clean.
D. Startup SHA             — the deployed commit is logged at gateway startup.

Run: venv/bin/pytest tests/test_gateway_failure_handling.py -v
"""

from __future__ import annotations

import logging
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from gateway.error_envelope import (  # noqa: E402
    ErrorClass,
    ProviderErrorEnvelope,
    new_incident_id,
    render_provider_error,
    render_unclassified,
)
from gateway.session_quarantine import (  # noqa: E402
    QUARANTINE_THRESHOLD,
    SessionFailureTracker,
    quarantine_session_file,
)

# The exact body Anthropic returned at 11:05 and 12:20 on 2026-08-10.
REAL_400_PAYLOAD = (
    "Error code: 400 - {'type': 'error', 'error': {'type': "
    "'invalid_request_error', 'message': 'messages: text content blocks must "
    "contain non-whitespace text'}, 'request_id': "
    "'req_011CduMRK5p9bbHnzVkfgpsU'}"
)

FALLBACK_SUBSTRING = "failed after retries"


# ---------------------------------------------------------------------------
# A — single error renderer
# ---------------------------------------------------------------------------
class TestSingleErrorRenderer(unittest.TestCase):
    """All user-facing failure text comes from render_provider_error."""

    def test_renderer_rejects_raw_strings(self):
        """Adapters must pass an envelope, not prose. Enforced by type."""
        with self.assertRaises(TypeError):
            render_provider_error("HTTP 400 something broke")  # type: ignore[arg-type]

    def test_every_error_class_renders_non_empty_text(self):
        cases = {
            ErrorClass.AUTH: dict(http_status=401),
            ErrorClass.RATE_LIMIT: dict(http_status=429),
            ErrorClass.POLICY: dict(http_status=400),
            ErrorClass.CLIENT_ERROR: dict(http_status=400),
            ErrorClass.SERVER_ERROR: dict(http_status=529),
            ErrorClass.TRANSPORT: dict(http_status=None),
            ErrorClass.UNCLASSIFIED: dict(http_status=418, incident_id="inc_abc123"),
        }
        for cls, kwargs in cases.items():
            env = ProviderErrorEnvelope(error_class=cls, **kwargs)
            out = render_provider_error(env)
            self.assertTrue(out.strip(), f"{cls} rendered empty")

    def test_error_classes_do_not_collapse_to_one_string(self):
        """The core 2026-08-07 regression: distinct faults, identical text."""
        rendered = {
            render_provider_error(
                ProviderErrorEnvelope(
                    error_class=cls,
                    http_status=status,
                    provider_message="detail",
                    incident_id="inc_fixed",
                )
            )
            for cls, status in [
                (ErrorClass.AUTH, 401),
                (ErrorClass.RATE_LIMIT, 429),
                (ErrorClass.POLICY, 400),
                (ErrorClass.CLIENT_ERROR, 400),
                (ErrorClass.SERVER_ERROR, 529),
                (ErrorClass.TRANSPORT, None),
            ]
        }
        self.assertEqual(len(rendered), 6, "error classes must render distinctly")

    def test_client_error_says_terminal_and_not_retried(self):
        env = ProviderErrorEnvelope(
            error_class=ErrorClass.CLIENT_ERROR,
            http_status=400,
            error_type="invalid_request_error",
            provider_message="messages: text content blocks must contain non-whitespace text",
        )
        out = render_provider_error(env)
        self.assertIn("terminal", out.lower())
        self.assertIn("not retried", out.lower())
        self.assertNotIn(FALLBACK_SUBSTRING, out)
        self.assertIn("400", out)
        self.assertIn("invalid_request_error", out)

    def test_transport_failure_does_not_claim_a_rejected_request(self):
        """No HTTP response means we must not imply the provider rejected us."""
        out = render_provider_error(
            ProviderErrorEnvelope(
                error_class=ErrorClass.TRANSPORT,
                provider_message="Connection error.",
            )
        )
        self.assertNotIn("rejected by the provider", out.lower())
        self.assertIn("before any HTTP response", out)

    def test_only_5xx_mentions_retries(self):
        """'after retries' is true for 5xx and false for 4xx."""
        five = render_provider_error(
            ProviderErrorEnvelope(error_class=ErrorClass.SERVER_ERROR, http_status=529)
        )
        four = render_provider_error(
            ProviderErrorEnvelope(error_class=ErrorClass.CLIENT_ERROR, http_status=400)
        )
        self.assertIn("after retries", five)
        self.assertNotIn("after retries", four)

    def test_no_channel_local_fallback_strings_remain(self):
        """Item A: the deleted fallback must not reappear as renderable text.

        AST-based, because the point is that no code can EMIT that string.
        Docstrings legitimately quote it when explaining the incident, so a
        plain substring grep would flag the very comment documenting the fix.
        Only non-docstring string literals count.

        A positive control guards the scan itself: if it cannot find a string
        that IS emitted, the 'absent' result below would be meaningless.
        """
        import ast

        roots = [Path(REPO_ROOT) / "gateway", Path(REPO_ROOT) / "agent"]
        py_files = [p for r in roots for p in r.rglob("*.py")]
        self.assertGreater(len(py_files), 20, "file discovery itself failed")

        def emitted_literals(path: Path):
            """Yield every string literal that is not a docstring."""
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                return
            docstrings = set()
            for node in ast.walk(tree):
                if isinstance(
                    node,
                    (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
                ):
                    body = getattr(node, "body", None)
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        docstrings.add(id(body[0].value))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                ):
                    yield node.value

        # Positive control: a string the renderer really does emit.
        control = [
            p for p in py_files
            if any("Request rejected by the provider" in s for s in emitted_literals(p))
        ]
        self.assertTrue(
            control,
            "positive control failed — the AST scan cannot see a literal that "
            "is definitely emitted, so an absence result would be meaningless",
        )

        offenders = [
            str(p) for p in py_files
            if any(FALLBACK_SUBSTRING in s for s in emitted_literals(p))
        ]
        self.assertEqual(
            offenders, [],
            f"channel-local fallback string is still emittable from: {offenders}",
        )


# ---------------------------------------------------------------------------
# B — incident ID required on the unclassified path
# ---------------------------------------------------------------------------
class TestIncidentIdRequired(unittest.TestCase):
    """Enforced structurally, not by convention."""

    def test_unclassified_without_incident_id_raises(self):
        with self.assertRaises(ValueError) as cm:
            ProviderErrorEnvelope(
                error_class=ErrorClass.UNCLASSIFIED, http_status=418
            )
        self.assertIn("incident_id", str(cm.exception))

    def test_unclassified_without_http_status_raises(self):
        with self.assertRaises(ValueError) as cm:
            ProviderErrorEnvelope(
                error_class=ErrorClass.UNCLASSIFIED, incident_id="inc_x"
            )
        self.assertIn("http_status", str(cm.exception))

    def test_unclassified_with_both_fields_succeeds(self):
        env = ProviderErrorEnvelope(
            error_class=ErrorClass.UNCLASSIFIED,
            http_status=418,
            incident_id="inc_deadbeef",
        )
        out = render_provider_error(env)
        self.assertIn("inc_deadbeef", out)
        self.assertIn("418", out)

    def test_render_unclassified_signature_has_no_defaults(self):
        """The guarantee must live in the signature, not in a caller's habit."""
        import inspect

        sig = inspect.signature(render_unclassified)
        for name in ("incident_id", "http_status"):
            param = sig.parameters[name]
            self.assertIs(
                param.default, inspect.Parameter.empty,
                f"{name} must be required — a default would let the "
                f"unclassified path render without it",
            )
            self.assertIs(param.kind, inspect.Parameter.KEYWORD_ONLY)

    def test_render_unclassified_rejects_empty_incident_id(self):
        with self.assertRaises(ValueError):
            render_unclassified(incident_id="", http_status=500)

    def test_client_and_server_errors_also_require_status(self):
        for cls in (ErrorClass.CLIENT_ERROR, ErrorClass.SERVER_ERROR):
            with self.assertRaises(ValueError):
                ProviderErrorEnvelope(error_class=cls)

    def test_incident_ids_are_unique(self):
        ids = {new_incident_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)

    def test_unclassified_reply_does_not_assert_a_cause(self):
        out = render_unclassified(incident_id="inc_1", http_status=418)
        self.assertIn("unrecognised", out.lower())
        self.assertNotIn(FALLBACK_SUBSTRING, out)


# ---------------------------------------------------------------------------
# C — auto-quarantine
# ---------------------------------------------------------------------------
class TestSessionFailureTracker(unittest.TestCase):

    def setUp(self):
        self.tracker = SessionFailureTracker()

    def test_quarantines_at_threshold_not_before(self):
        key = "discord:chat:1"
        for i in range(1, QUARANTINE_THRESHOLD):
            self.tracker.record_terminal_failure(key)
            self.assertFalse(
                self.tracker.should_quarantine(key),
                f"must not quarantine after only {i} failures",
            )
        self.tracker.record_terminal_failure(key)
        self.assertTrue(self.tracker.should_quarantine(key))

    def test_threshold_is_three(self):
        self.assertEqual(QUARANTINE_THRESHOLD, 3)

    def test_success_resets_the_streak(self):
        key = "k"
        self.tracker.record_terminal_failure(key)
        self.tracker.record_terminal_failure(key)
        self.tracker.record_success(key)
        self.assertEqual(self.tracker.count(key), 0)
        self.tracker.record_terminal_failure(key)
        self.assertFalse(self.tracker.should_quarantine(key))

    def test_transient_failures_never_count(self):
        """A network blip must not cost the user their context."""
        key = "k"
        for _ in range(10):
            self.tracker.record_transient_failure(key)
        self.assertEqual(self.tracker.count(key), 0)
        self.assertFalse(self.tracker.should_quarantine(key))

    def test_sessions_are_tracked_independently(self):
        self.tracker.record_terminal_failure("a")
        self.tracker.record_terminal_failure("a")
        self.tracker.record_terminal_failure("b")
        self.assertEqual(self.tracker.count("a"), 2)
        self.assertEqual(self.tracker.count("b"), 1)

    def test_reset_prevents_immediate_refire(self):
        key = "k"
        for _ in range(QUARANTINE_THRESHOLD):
            self.tracker.record_terminal_failure(key)
        self.tracker.reset(key)
        self.assertFalse(self.tracker.should_quarantine(key))


class TestQuarantineMovesNeverDeletes(unittest.TestCase):

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_session(self, sid: str, body: str = '{"role":"user"}\n') -> Path:
        p = self.sessions / f"{sid}.jsonl"
        p.write_text(body, encoding="utf-8")
        return p

    def test_context_is_moved_and_content_preserved(self):
        sid = "20260810_083039_0dd00f71"
        body = '{"role":"user","content":"the poisoned turn"}\n'
        src = self._make_session(sid, body)

        result = quarantine_session_file(sid, self.sessions)

        self.assertTrue(result.quarantined)
        self.assertFalse(src.exists(), "original must be moved, not copied")
        dest = Path(result.moved_to)
        self.assertTrue(dest.exists(), "quarantined file must exist")
        self.assertEqual(
            dest.read_text(encoding="utf-8"), body,
            "evidence must survive the move byte-for-byte",
        )

    def test_nothing_is_deleted(self):
        """The whole directory tree must still hold the data somewhere."""
        sid = "s1"
        self._make_session(sid, "payload\n")
        quarantine_session_file(sid, self.sessions)
        surviving = list(self.sessions.rglob("*.jsonl"))
        self.assertEqual(len(surviving), 1)
        self.assertIn("payload", surviving[0].read_text(encoding="utf-8"))

    def test_destination_name_is_timestamped(self):
        sid = "s2"
        self._make_session(sid)
        fixed = datetime(2026, 8, 10, 12, 20, 18)
        result = quarantine_session_file(sid, self.sessions, now=fixed)
        self.assertIn("20260810_122018", Path(result.moved_to).name)
        self.assertIn(sid, Path(result.moved_to).name)

    def test_repeated_quarantine_does_not_clobber(self):
        fixed = datetime(2026, 8, 10, 12, 20, 18)
        sid = "s3"
        self._make_session(sid, "first\n")
        r1 = quarantine_session_file(sid, self.sessions, now=fixed)
        self._make_session(sid, "second\n")
        r2 = quarantine_session_file(sid, self.sessions, now=fixed)
        self.assertNotEqual(r1.moved_to, r2.moved_to)
        self.assertEqual(Path(r1.moved_to).read_text(encoding="utf-8"), "first\n")
        self.assertEqual(Path(r2.moved_to).read_text(encoding="utf-8"), "second\n")

    def test_missing_file_still_allows_clean_context(self):
        result = quarantine_session_file("never_existed", self.sessions)
        self.assertTrue(result.quarantined)
        self.assertIsNone(result.moved_to)

    def test_chat_line_states_what_happened_and_where(self):
        sid = "s4"
        self._make_session(sid)
        result = quarantine_session_file(sid, self.sessions)
        line = result.chat_line()
        self.assertEqual(len(line.strip().splitlines()), 1, "must be ONE line")
        self.assertIn("quarantined", line.lower())
        self.assertIn(result.moved_to, line)
        self.assertIn("not deleted", line.lower())

    def test_failed_move_is_not_reported_as_success(self):
        """A quarantine that did not happen must never claim it did."""
        sid = "s5"
        self._make_session(sid)
        dest_dir = self.sessions / "quarantined"
        # Block mkdir by occupying the directory name with a FILE.
        dest_dir.write_text("not a directory", encoding="utf-8")
        result = quarantine_session_file(sid, self.sessions)
        self.assertFalse(result.quarantined)
        self.assertIsNone(result.moved_to)
        self.assertEqual(result.chat_line(), "")
        self.assertTrue(
            (self.sessions / f"{sid}.jsonl").exists(),
            "a failed move must leave the original in place",
        )


# ---------------------------------------------------------------------------
# D — deployed commit SHA at startup
# ---------------------------------------------------------------------------
class TestStartupCommitSha(unittest.TestCase):

    def test_resolver_returns_the_real_head(self):
        import subprocess

        import gateway.run as GR

        expected = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
        self.assertEqual(GR._resolve_deployed_commit_sha(), expected)

    def test_startup_logs_exactly_one_sha_line(self):
        import gateway.run as GR

        with self.assertLogs("gateway.run", level="INFO") as cap:
            sha = GR._log_deployed_commit_sha()
        matching = [r for r in cap.records if "deployed commit SHA" in r.getMessage()]
        self.assertEqual(len(matching), 1, "must log exactly one line")
        self.assertIn(sha, matching[0].getMessage())

    def test_resolver_never_raises_on_a_broken_repo(self):
        """A bad .git must degrade to 'unknown', never take the gateway down."""
        import tempfile
        from unittest.mock import patch

        import gateway.run as GR

        with tempfile.TemporaryDirectory() as tmp:
            fake_file = Path(tmp) / "gateway" / "run.py"
            fake_file.parent.mkdir(parents=True)
            fake_file.write_text("", encoding="utf-8")
            with patch.object(GR, "__file__", str(fake_file)):
                self.assertEqual(GR._resolve_deployed_commit_sha(), "unknown")

    def test_start_method_calls_the_sha_logger(self):
        """Wiring check: the banner must be reached from GatewayRunner.start."""
        import inspect

        import gateway.run as GR

        src = inspect.getsource(GR.GatewayRunner.start)
        self.assertIn("_log_deployed_commit_sha()", src)


# ---------------------------------------------------------------------------
# Integration — the incident payload end to end
# ---------------------------------------------------------------------------
class TestIncidentPayloadEndToEnd(unittest.TestCase):

    def test_the_real_400_classifies_as_terminal_client_error(self):
        import gateway.run as GR

        env = GR._classify_gateway_provider_error(REAL_400_PAYLOAD)
        self.assertIs(env.error_class, ErrorClass.CLIENT_ERROR)
        self.assertEqual(env.http_status, 400)
        self.assertEqual(env.error_type, "invalid_request_error")
        self.assertIn("non-whitespace text", env.provider_message)

    def test_the_real_400_reply_is_actionable(self):
        import gateway.run as GR

        logging.disable(logging.CRITICAL)
        try:
            reply = GR._gateway_provider_error_reply(REAL_400_PAYLOAD)
        finally:
            logging.disable(logging.NOTSET)
        self.assertNotIn(FALLBACK_SUBSTRING, reply)
        self.assertIn("400", reply)
        self.assertIn("non-whitespace text", reply)
        self.assertIn("terminal", reply.lower())

    def test_connection_error_is_transport_not_unclassified(self):
        import gateway.run as GR

        env = GR._classify_gateway_provider_error("API call failed: Connection error.")
        self.assertIs(env.error_class, ErrorClass.TRANSPORT)

    def test_three_consecutive_incident_400s_trigger_quarantine(self):
        """The 11:05 / 12:20 loop, replayed: the third failure breaks it."""
        import gateway.run as GR

        tracker = SessionFailureTracker()
        key = "discord:1504833590805139579"
        logging.disable(logging.CRITICAL)
        try:
            for _ in range(QUARANTINE_THRESHOLD):
                env = GR._classify_gateway_provider_error(REAL_400_PAYLOAD)
                self.assertIs(env.error_class, ErrorClass.CLIENT_ERROR)
                tracker.record_terminal_failure(key)
        finally:
            logging.disable(logging.NOTSET)
        self.assertTrue(tracker.should_quarantine(key))


if __name__ == "__main__":
    unittest.main(verbosity=2)
