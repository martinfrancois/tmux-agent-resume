"""Restore each Grok or Antigravity pane from its own foreground client's lock."""

import json
import shlex
import subprocess

import pytest

import state


FIRST = "12345678-1234-4234-9234-123456789abc"
SECOND = "abcdef12-1234-4234-9234-123456789abc"


@pytest.fixture
def clients(tmp_path, monkeypatch):
    locks = {agent: tmp_path / agent for agent in ("grok", "agy")}
    monkeypatch.setattr(state, "SESSION_LOCK_DIRS", locks)
    monkeypatch.setattr(state, "process_stat", lambda process: (1, 25, 25, 100))

    def create(agent, session_id, *options):
        process = tmp_path / session_id
        (process / "fd").mkdir(parents=True)
        (process / "fd/3").symlink_to(locks[agent] / f"{session_id}.lock")
        (process / "cmdline").write_bytes(("\0".join([agent, *options]) + "\0").encode())
        return process

    return create


@pytest.mark.parametrize("agent,options,saved,marker,resume,prompt_flags", [
    ("grok", ["--permission-mode=plan", "-m", "grok-test", "--rules", "private"],
     ["--permission-mode", "plan", "-m", "grok-test"], "Shift+Tab:mode │ Ctrl+c:cancel",
     "--resume", ["--"]),
    ("agy", ["--mode=auto", "--sandbox=true", "--dangerously-skip-permissions",
             "--dangerously-skip-permissions=false", "-i", "private"],
     ["--mode", "auto", "--sandbox=true", "--dangerously-skip-permissions",
      "--dangerously-skip-permissions=false"], "esc to cancel    auto",
     "--conversation", ["--prompt-interactive"]),
])
@pytest.mark.parametrize("active,policy", [(True, "interrupted"), (False, "interrupted"), (True, "never")])
def test_snapshot_to_launch(clients, monkeypatch, tmp_path, agent, options, saved, marker,
                            resume, prompt_flags, active, policy):
    client = clients(agent, FIRST, *options)
    other = clients(agent, SECOND, "--dangerously-skip-permissions")
    rows = [
        {"pane_id": pane, "pane_current_command": agent, "session_id": "$1", "session_name": "work",
         "window_id": "@1", "window_index": "0", "pane_index": str(i), "pane_current_path": str(tmp_path),
         "window_name": "test", "window_layout": "", "window_active": "1", "window_zoomed_flag": "0",
         "pane_active": "1", "socket_path": "/test", "pid": "1"}
        for i, pane in enumerate(["%1", "%2"])
    ]
    indexes = {name: {} for name in state.AGENTS}
    indexes[agent] = {("server", "%1"): [client], ("server", "%2"): [other]}
    monkeypatch.setattr(state, "proc_agent_indexes", lambda: indexes)
    monkeypatch.setattr(state, "tmux_server_key", lambda *args: "server")
    monkeypatch.setattr(state, "load_hook_state", lambda: {})
    monkeypatch.setattr(state, "query_rows", lambda *args, **kwargs: (0, rows))

    def capture(args, **kwargs):
        footer = marker if active and args[-1] == "%1" else "shortcuts"
        return subprocess.CompletedProcess(args, 0, f"quoted {marker}\n{footer}\n\n")

    monkeypatch.setattr(state, "tmux", capture)
    snapshot = state.collect_snapshot("shutdown")
    first, second = state.snapshot_panes(snapshot)
    assert "private" not in json.dumps(snapshot)
    assert first[agent] == {"session_id": FIRST, "was_running": active, "launch_options": saved}
    assert second[agent] == {"session_id": SECOND, "was_running": False,
                             "launch_options": ["--dangerously-skip-permissions"]}

    monkeypatch.setattr(state, "AUTO_CONTINUE", policy)
    monkeypatch.setattr(state, "CONTINUE_PROMPT", "update")
    monkeypatch.setattr(state, agent.upper() + "_EXE", "/bin/true")
    monkeypatch.setattr(state, "record_managed_launcher", lambda *args: None)
    monkeypatch.setattr(state, "launch_shell", lambda cwd: 0)
    waits = []
    monkeypatch.setattr(state, "wait_for_network", waits.append)
    commands = []

    def launch(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(state.subprocess, "run", launch)
    parts = shlex.split(state.pane_launch_command(first))
    args = state.parser().parse_args(parts[parts.index("launch"):])
    assert args.func(args) == 0
    continuing = active and policy == "interrupted"
    prompt = [*prompt_flags, "update"] if continuing else []
    assert commands == [["/bin/true", *saved, resume, FIRST, *prompt]]
    assert bool(waits) == continuing


@pytest.mark.parametrize("agent", ["grok", "agy"])
def test_never_guess_a_session_from_stale_arguments_or_hooks(clients, monkeypatch, agent):
    process = clients(agent, FIRST, "--resume", FIRST)
    hooks = {"servers": {"server": {"panes": {"%1": {"agent": agent, "session_id": FIRST}}}}}

    def metadata():
        return state.agent_metadata(agent, {"pane_id": "%1"}, hooks, "server", {("server", "%1"): [process]})

    (process / "fd/4").symlink_to(state.SESSION_LOCK_DIRS[agent] / f"{SECOND}.lock")
    assert metadata()["session_id"] is None
    (process / "fd/3").unlink()
    (process / "fd/4").unlink()
    assert metadata()["session_id"] is None
    (process / "fd/3").symlink_to(state.SESSION_LOCK_DIRS[agent] / f"{FIRST}.lock")
    monkeypatch.setattr(state, "process_stat", lambda process: (1, 25, 99, 100))
    assert metadata() is None


@pytest.mark.parametrize("agent", ["grok", "agy"])
def test_keep_the_session_while_a_child_owns_the_foreground(clients, monkeypatch, agent):
    process = clients(agent, FIRST)
    task = process / "task" / process.name
    task.mkdir(parents=True)
    (task / "children").write_text("99\n")

    def process_stat(path):
        if path == process:
            return (1, 25, 99, 100)
        assert path == state.Path("/proc/99")
        return (25, 99, 99, 101)

    monkeypatch.setattr(state, "process_stat", process_stat)
    monkeypatch.setattr(state, "tmux", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "editor\n"))
    metadata = state.interactive_metadata(agent, "%1", [process])
    assert metadata is not None
    assert metadata["session_id"] == FIRST
    assert not metadata["was_running"]


@pytest.mark.parametrize("agent,options", [
    ("agy", ["-prompt", "invented prompt"]),
    ("agy", ["-prompt-file=example.txt"]),
    ("agy", ["-prompt-json", "{}"]),
    ("agy", ["--prompt", "invented prompt"]),
    ("agy", ["--prompt-file=example.txt"]),
    ("agy", ["--prompt-json", "{}"]),
    ("grok", ["-p", "invented prompt"]),
    ("agy", ["-p=invented prompt"]),
    ("agy", ["--p", "invented prompt"]),
    ("agy", ["-i", "", "--prompt", "invented prompt"]),
    ("agy", ["-i", "--", "-prompt", "invented prompt"]),
    ("agy", ["--prompt-interactive=initial", "-prompt", "invented prompt"]),
    ("grok", ["--print=invented prompt"]),
    ("grok", ["--single", "--", "positional"]),
])
def test_ignore_noninteractive_clients(clients, monkeypatch, agent, options):
    process = clients(agent, FIRST, *options)
    monkeypatch.setattr(state, "tmux", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "shortcuts\n"))
    assert state.interactive_metadata(agent, "%1", [process]) is None


@pytest.mark.parametrize("agent,options", [
    ("grok", ["--resume", FIRST, "--", "-p"]),
    ("grok", ["--", "--print=invented prompt"]),
    ("grok", ["-prompt"]),
    ("agy", ["--", "-prompt", "invented prompt"]),
    ("agy", ["--conversation", FIRST, "--", "--prompt-json={}"]),
    ("agy", ["-i", "invented prompt"]),
    ("agy", ["-prompt-interactive", "invented prompt"]),
    ("agy", ["-i", "-prompt"]),
    ("agy", ["--i", "-prompt"]),
    ("agy", ["--log-file", "-prompt"]),
    ("agy", ["--add-dir", "-prompt"]),
    ("agy", ["-r", "-prompt"]),
    ("agy", ["--prompt-interactive", "-prompt-json"]),
    ("agy", ["-prompt-interactive", "-prompt-file=example.txt"]),
    ("agy", ["-i", "--prompt"]),
    ("agy", ["-i", "--", "--", "-prompt"]),
    ("agy", ["-prompt-interactive=-prompt"]),
    ("agy", ["--model", "-prompt"]),
    ("agy", ["-model", "-prompt-json"]),
])
def test_keep_interactive_clients_with_prompt_like_positionals(clients, monkeypatch, agent, options):
    process = clients(agent, FIRST, *options)
    monkeypatch.setattr(state, "tmux", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "shortcuts\n"))
    metadata = state.interactive_metadata(agent, "%1", [process])
    assert metadata is not None
    assert metadata["session_id"] == FIRST
    assert not metadata["was_running"]


def test_one_shot_does_not_hide_interactive_client(clients, monkeypatch):
    one_shot = clients("agy", FIRST, "-prompt=invented prompt")
    interactive = clients("agy", SECOND, "--", "--prompt")
    monkeypatch.setattr(state, "tmux", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "shortcuts\n"))
    metadata = state.interactive_metadata("agy", "%1", [one_shot, interactive])
    assert metadata is not None
    assert metadata["session_id"] == SECOND


def test_unreadable_descriptor_before_session_lock(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir()
    fd = tmp_path / "fd"
    fd.mkdir()
    (fd / "1").touch()
    (fd / "2").touch()

    def readlink(path):
        if path.name == "1":
            raise PermissionError
        return str(locks / (FIRST + ".lock"))

    monkeypatch.setattr(state.os, "readlink", readlink)
    assert state.foreground_session_id(tmp_path, locks) == FIRST


def test_session_lock_through_directory_alias(tmp_path):
    locks = tmp_path / "locks"
    locks.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(locks, target_is_directory=True)
    fd = tmp_path / "fd"
    fd.mkdir()
    (fd / "1").symlink_to(alias / (FIRST + ".lock"))
    assert state.foreground_session_id(tmp_path, locks) == FIRST
