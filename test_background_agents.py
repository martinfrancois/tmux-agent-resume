"""A Claude conversation whose turn ended still counts as interrupted while its background agents work."""

import importlib.util
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).with_name("state.py")
SESSION = "12345678-1234-1234-1234-123456789abc"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    spec = importlib.util.spec_from_file_location("resume_state_background", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def transcript(tmp_path):
    return tmp_path / "claude" / "projects" / "-home-user" / f"{SESSION}.jsonl"


def agent_transcript(tmp_path, name="agent-a1b2c3.jsonl", seconds_ago=0):
    path = transcript(tmp_path).with_suffix("") / "subagents" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    written = time.time() - seconds_ago
    os.utime(path, (written, written))
    return path


def idle_claude_metadata(state, transcript_path):
    """Snapshot a pane whose Stop hook recorded the end of the turn."""
    pane = {"pane_id": "%1", "pane_pid": "100", "pane_current_command": "claude"}
    hooks = {"servers": {"server": {"panes": {"%1": {
        "agent": "claude", "session_id": SESSION, "busy": False,
        "transcript_path": transcript_path,
    }}}}}
    with patch.object(state, "root_claude_session_from_process", return_value=(SESSION, transcript_path)), \
         patch.object(state, "owns_foreground_job", return_value=True), \
         patch.object(state, "launch_options_from_process", return_value=[]):
        return state.agent_metadata("claude", pane, hooks, "server", {("server", "%1"): [Path("/proc/124")]})


def test_idle_conversation_with_a_working_background_agent_was_running(state, tmp_path):
    agent_transcript(tmp_path, seconds_ago=30)
    assert idle_claude_metadata(state, str(transcript(tmp_path)))["was_running"] is True


def test_idle_conversation_without_background_agents_was_not_running(state, tmp_path):
    assert idle_claude_metadata(state, str(transcript(tmp_path)))["was_running"] is False


def test_agent_started_by_a_workflow_counts(state, tmp_path):
    agent_transcript(tmp_path, name="workflows/wf_1a2b3c/agent-d4e5f6.jsonl", seconds_ago=30)
    assert idle_claude_metadata(state, str(transcript(tmp_path)))["was_running"] is True


def test_background_agent_that_stopped_writing_long_ago_does_not_count(state, tmp_path):
    agent_transcript(tmp_path, seconds_ago=state.CLAUDE_BACKGROUND_AGENT_WINDOW_SECONDS + 60)
    assert idle_claude_metadata(state, str(transcript(tmp_path)))["was_running"] is False


def test_only_agent_transcripts_count(state, tmp_path):
    agent_transcript(tmp_path, name="agent-a1b2c3.meta.json", seconds_ago=30)
    assert idle_claude_metadata(state, str(transcript(tmp_path)))["was_running"] is False


def test_agents_are_found_by_session_id_when_the_transcript_path_is_unknown(state, tmp_path):
    agent_transcript(tmp_path, seconds_ago=30)
    assert idle_claude_metadata(state, None)["was_running"] is True


def test_another_conversations_agents_do_not_count(state, tmp_path):
    other = tmp_path / "claude" / "projects" / "-home-user" / "87654321-4321-4321-4321-cba987654321" / "subagents"
    other.mkdir(parents=True)
    (other / "agent-ffff.jsonl").write_text("{}\n")
    assert idle_claude_metadata(state, None)["was_running"] is False


def test_codex_panes_ignore_claude_agent_transcripts(state, tmp_path):
    agent_transcript(tmp_path, seconds_ago=30)
    pane = {"pane_id": "%1", "pane_pid": "100", "pane_current_command": "codex"}
    hooks = {"servers": {"server": {"panes": {"%1": {"agent": "codex", "session_id": SESSION, "busy": False}}}}}
    with patch.object(state, "root_codex_session_from_process", return_value=(SESSION, None)), \
         patch.object(state, "owns_foreground_job", return_value=True), \
         patch.object(state, "launch_options_from_process", return_value=[]), \
         patch.object(state, "codex_goal_status", return_value=None):
        metadata = state.agent_metadata("codex", pane, hooks, "server", {("server", "%1"): [Path("/proc/124")]})
    assert metadata["was_running"] is False
