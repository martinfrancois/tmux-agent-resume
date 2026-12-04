"""A Claude conversation whose turn ended still counts as interrupted while its background agents work."""

import argparse
import importlib.util
import io
import json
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
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("TMUX", "/socket,1,0")
    spec = importlib.util.spec_from_file_location("resume_state_background", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "tmux_server_key", lambda *_args: "server")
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


def idle_claude_metadata(state, transcript_path, hooks=None):
    """Snapshot a pane whose Stop hook recorded the end of the turn."""
    pane = {"pane_id": "%1", "pane_pid": "100", "pane_current_command": "claude"}
    if hooks is None:
        hooks = {"servers": {"server": {"panes": {"%1": {
            "agent": "claude", "session_id": SESSION, "busy": False,
            "transcript_path": transcript_path,
        }}}}}
    with patch.object(state, "root_claude_session_from_process", return_value=(SESSION, transcript_path)), \
         patch.object(state, "owns_foreground_job", return_value=True), \
         patch.object(state, "launch_options_from_process", return_value=[]):
        return state.agent_metadata("claude", pane, hooks, "server", {("server", "%1"): [Path("/proc/124")]})


def send_hook(state, transcript_path, event_name, **fields):
    payload = json.dumps({
        "hook_event_name": event_name,
        "session_id": SESSION,
        "transcript_path": transcript_path,
        **fields,
    })
    with patch.object(state.sys, "stdin", io.StringIO(payload)):
        state.hook_command(argparse.Namespace(agent="claude"))


def test_stop_with_running_background_agent_resumes_after_transcript_goes_quiet(state, tmp_path):
    agent_transcript(tmp_path, seconds_ago=60 * 60)
    path = str(transcript(tmp_path))
    send_hook(state, path, "Stop", background_tasks=[
        {"id": "worker", "type": "subagent", "status": "running", "description": "private task"},
    ])
    hooks = state.load_hook_state()
    assert "private task" not in state.HOOK_STATE_PATH.read_text()
    metadata = idle_claude_metadata(state, path, hooks)
    with patch.object(state, "AUTO_CONTINUE", "interrupted"):
        assert "--continue-turn" in state.pane_launch_command({"claude": metadata})


def test_subagent_stop_only_clears_work_when_no_background_agents_remain(state, tmp_path):
    agent_transcript(tmp_path)
    path = str(transcript(tmp_path))
    worker = {"id": "worker", "type": "subagent", "status": "running"}
    second = {"id": "second", "type": "subagent", "status": "pending"}
    send_hook(state, path, "Stop", background_tasks=[worker, second])
    send_hook(state, path, "SubagentStop", background_tasks=[worker, second], agent_id="worker")
    assert idle_claude_metadata(state, path, state.load_hook_state())["was_running"] is True
    send_hook(state, path, "SubagentStop", background_tasks=[second], agent_id="second")
    hooks = state.load_hook_state()
    assert idle_claude_metadata(state, path, hooks)["was_running"] is False


def test_stop_with_no_background_agents_overrides_recent_transcripts(state, tmp_path):
    agent_transcript(tmp_path)
    path = str(transcript(tmp_path))
    shell = {"id": "shell", "type": "shell", "status": "running"}
    send_hook(state, path, "Stop", background_tasks=[shell])
    assert idle_claude_metadata(state, path, state.load_hook_state())["was_running"] is False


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
