"""Cron survives a session-storage write failure (10-week cron outage).

Contract
--------
When the canonical SessionDB append fails, the conversation loop stops the
turn with ``session_persistence_failed``.  For interactive surfaces that is
correct — the human re-sends.  For **cron** there is nobody to re-send, so
the same escalation killed every scheduled job for as long as the storage
fault persisted.

These tests pin the split:

    1. cron: the turn COMPLETES and produces a deliverable final response
       even though every session write fails.
    2. cron: the lost transcript is spilled to
       ``<HERMES_HOME>/sessions/orphaned/<timestamp>-<job_id>.json``.
    3. interactive (non-cron): the hard stop is PRESERVED — unchanged
       behavior, still ``session_persistence_failed``.

(3) is the regression guard: it fails if the fix is applied too broadly and
silently drops transcripts on surfaces where a human could have retried.
"""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from run_agent import AIAgent


def _make_tool_defs(*names: str) -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"{name} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in names
    ]


def _make_agent(platform=None, session_id=None):
    hermes_home = Path(tempfile.mkdtemp(prefix="hermes-test-home-"))
    (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    with (
        patch(
            "run_agent.get_tool_definitions",
            return_value=_make_tool_defs("web_search"),
        ),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI"),
        patch("run_agent._hermes_home", hermes_home),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            platform=platform,
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    if session_id:
        agent.session_id = session_id
    return agent, hermes_home


def _mock_tool_call(name="web_search", arguments="{}", call_id="call_1"):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _mock_response(content="Hello", finish_reason="stop", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


JOB_ID = "e672d838274c"
CRON_SESSION = f"cron_{JOB_ID}_20260901_080000"


def test_cron_job_completes_and_delivers_when_session_write_fails():
    """A cron job survives a total session-write failure and still delivers."""
    agent, hermes_home = _make_agent(platform="cron", session_id=CRON_SESSION)

    # Turn 1 calls a tool; turn 2 produces the final deliverable answer.
    agent.client.chat.completions.create.side_effect = [
        _mock_response(
            content="Checking the inbox.",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(call_id="call_1")],
        ),
        _mock_response(content="Daily digest: 3 critical items.", finish_reason="stop"),
    ]

    # EVERY session write fails — the exact fault behind the outage.
    agent._flush_messages_to_session_db = MagicMock(return_value=False)

    with (
        patch("agent.session_spill._orphaned_dir",
              return_value=hermes_home / "sessions" / "orphaned"),
        patch("run_agent.handle_function_call", return_value="inbox: 3 unread"),
    ):
        result = agent.run_conversation("summarize my inbox")

    # The job must NOT die.
    assert result["failed"] is not True, (
        f"cron job died on a survivable storage fault: {result.get('error')}"
    )
    assert result["turn_exit_reason"] != "session_persistence_failed"

    # And it must still deliver real content.
    assert result["final_response"].strip() == "Daily digest: 3 critical items."


def test_cron_session_write_failure_spills_orphaned_transcript():
    """The lost transcript lands in sessions/orphaned/<timestamp>-<job_id>.json."""
    agent, hermes_home = _make_agent(platform="cron", session_id=CRON_SESSION)
    orphan_dir = hermes_home / "sessions" / "orphaned"

    agent.client.chat.completions.create.side_effect = [
        _mock_response(
            content="Checking the inbox.",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(call_id="call_1")],
        ),
        _mock_response(content="Daily digest: 3 critical items.", finish_reason="stop"),
    ]
    agent._flush_messages_to_session_db = MagicMock(return_value=False)

    with (
        patch("agent.session_spill._orphaned_dir", return_value=orphan_dir),
        patch("run_agent.handle_function_call", return_value="inbox: 3 unread"),
    ):
        agent.run_conversation("summarize my inbox")

    spills = list(orphan_dir.glob(f"*-{JOB_ID}.json"))
    assert spills, f"no orphaned transcript written to {orphan_dir}"

    payload = json.loads(spills[0].read_text(encoding="utf-8"))
    assert payload["job_id"] == JOB_ID
    assert payload["session_id"] == CRON_SESSION
    assert payload["reason"]
    # The spill is only useful if it actually carries the conversation.
    roles = [m.get("role") for m in payload["messages"]]
    assert "user" in roles


def test_interactive_session_write_failure_still_stops_the_turn():
    """Regression guard: non-cron surfaces keep the original hard stop."""
    agent, _ = _make_agent(platform="discord", session_id="discord_1")
    agent.client.chat.completions.create.return_value = _mock_response(
        content="I'll inspect the repository now.",
        finish_reason="tool_calls",
        tool_calls=[_mock_tool_call(call_id="must-not-run")],
    )
    agent._flush_messages_to_session_db = MagicMock(return_value=False)
    agent._execute_tool_calls = MagicMock()

    result = agent.run_conversation("inspect the repository")

    # Unchanged interactive contract: stop, don't run side-effecting tools.
    agent._execute_tool_calls.assert_not_called()
    assert result["failed"] is True
    assert result["turn_exit_reason"] == "session_persistence_failed"
