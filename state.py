#!/usr/bin/env python3
"""Persist and restore tmux topology and interactive agent conversations."""

from __future__ import annotations

import argparse
import copy
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "")
    return Path(value).expanduser() if value.strip() else default


def resolve_executable(override: str | None, default_name: str | None = None) -> str | None:
    name = override or default_name
    if not name:
        return None
    if "/" in name or name.startswith("~"):
        try:
            return str(Path(name).expanduser().absolute())
        except RuntimeError:
            return override
    found = shutil.which(name)
    # Keep an unresolved explicit override so a restored pane cannot silently
    # switch to the default executable when the configured one is missing.
    return str(Path(found).absolute()) if found else override


APP = "codex-tmux-resume"
HOME = Path.home()
CODEX_HOME = env_path("CODEX_HOME", HOME / ".codex")
CLAUDE_HOME = env_path("CLAUDE_CONFIG_DIR", HOME / ".claude")
STATE_DIR = env_path("XDG_STATE_HOME", HOME / ".local/state") / APP
RUNTIME_ROOT = env_path("XDG_RUNTIME_DIR", Path(f"/run/user/{os.getuid()}"))
# Hook records are keyed by boot ID, so they belong in the per-boot runtime
# directory. On a disk under heavy writeback a single write there can stall
# longer than the agents' hook timeout.
HOOK_DIR = RUNTIME_ROOT / APP if os.access(RUNTIME_ROOT, os.W_OK | os.X_OK) else STATE_DIR
SNAPSHOT_PATH = STATE_DIR / "snapshot.json"
HOOK_STATE_PATH = HOOK_DIR / "hook-state.json"
LEGACY_HOOK_STATE_PATH = STATE_DIR / "hook-state.json"
RESTORE_MARKER_PATH = STATE_DIR / "restored-boot.json"
LOCK_PATH = STATE_DIR / "state.lock"
HOOK_LOCK_PATH = HOOK_DIR / "hook-state.lock"
RESTORE_LOCK_PATH = STATE_DIR / "restore.lock"
CODEX_HOOKS_PATH = CODEX_HOME / "hooks.json"
CLAUDE_SETTINGS_PATH = CLAUDE_HOME / "settings.json"
GOALS_DB_PATH = CODEX_HOME / "goals_1.sqlite"
# Replace this internal lookup when a supported pane-to-thread mapping exists: https://github.com/martinfrancois/tmux-agent-resume/issues/4
CODEX_STATE_DB_PATH = CODEX_HOME / "state_5.sqlite"
TMUX_EXE = resolve_executable(os.environ.get("CODEX_TMUX_RESUME_TMUX_BIN"), "tmux") or "tmux"
CODEX_EXE = resolve_executable(os.environ.get("CODEX_TMUX_RESUME_CODEX_BIN"), "codex")
CLAUDE_EXE = resolve_executable(os.environ.get("CODEX_TMUX_RESUME_CLAUDE_BIN"), "claude")
GROK_EXE = resolve_executable(os.environ.get("CODEX_TMUX_RESUME_GROK_BIN"), "grok")
AGY_EXE = resolve_executable(os.environ.get("CODEX_TMUX_RESUME_AGY_BIN"), "agy")
GROK_HOME = env_path("GROK_HOME", HOME / ".grok")
SESSION_LOCK_DIRS = {
    "grok": GROK_HOME / "agent-host/session-leases",
    "agy": HOME / ".gemini/antigravity-cli/presence",
}
AGENT_NAMES = {"codex": "Codex", "claude": "Claude", "grok": "Grok", "agy": "Antigravity"}
AGENTS = tuple(AGENT_NAMES)
ENV_EXE = shutil.which("env") or "/usr/bin/env"
TMUX_SOCKET = os.environ.get("CODEX_TMUX_RESUME_TMUX_SOCKET") or None
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
ROOT_CODEX_SOURCES = {"cli", "vscode"}
CODEX_DEFAULT_BYPASS_FLAG = "--dangerously-bypass-approvals-and-sandbox"
CODEX_BYPASS_FLAGS = ("--yolo", CODEX_DEFAULT_BYPASS_FLAG)
CODEX_MODEL_RE = re.compile(r"[A-Za-z0-9_.:/-]+")
CODEX_PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]+")
CODEX_FEATURE_RE = re.compile(r"[A-Za-z0-9_]+")
CODEX_PROVIDER_OVERRIDE_RE = re.compile(r'model_provider=(?:[A-Za-z0-9_-]+|"[A-Za-z0-9_-]+")')
CLAUDE_PERMISSION_MODE_RE = re.compile(r"default|manual|plan|acceptEdits|auto|dontAsk|bypassPermissions")
# Options a snapshot keeps, mapped to the values that are safe to save. Any
# other value, such as a prompt or a token, never reaches the snapshot.
LAUNCH_VALUE_OPTIONS: dict[str, dict[str, re.Pattern[str]]] = {
    "codex": {
        "-m": CODEX_MODEL_RE,
        "--model": CODEX_MODEL_RE,
        "-p": CODEX_PROFILE_RE,
        "--profile": CODEX_PROFILE_RE,
        "--enable": CODEX_FEATURE_RE,
        "--disable": CODEX_FEATURE_RE,
        "-c": CODEX_PROVIDER_OVERRIDE_RE,
        "--config": CODEX_PROVIDER_OVERRIDE_RE,
    },
    "claude": {"--model": CODEX_MODEL_RE, "--permission-mode": CLAUDE_PERMISSION_MODE_RE},
    "grok": {
        "--model": CODEX_MODEL_RE, "-m": CODEX_MODEL_RE,
        "--permission-mode": re.compile(r"default|acceptEdits|auto|dontAsk|bypassPermissions|plan"),
        "--reasoning-effort": CODEX_MODEL_RE, "--effort": CODEX_MODEL_RE,
        "--sandbox": CODEX_PROFILE_RE,
    },
    "agy": {
        "--model": CODEX_MODEL_RE,
        "--mode": re.compile(r"accept-edits|auto|plan"),
        "--effort": re.compile(r"none|low|medium|high|xhigh|max"),
    },
}
LAUNCH_FLAGS = {
    "codex": set(CODEX_BYPASS_FLAGS),
    "claude": {"--dangerously-skip-permissions"},
    "grok": {
        "--always-approve", "--yolo", "--dangerously-skip-permissions",
        "--no-plan", "--no-memory", "--no-subagents", "--disable-web-search",
    },
    "agy": {"--dangerously-skip-permissions", "--sandbox"},
}
# Codex prefixes the thread name with a spinner or status glyph of a few
# characters; a longer prefix is other title text.
MAX_TITLE_ACTIVITY_WIDTH = 4
CODEX_TITLE_SEPARATOR = " | "
SQLITE_TIMEOUT_SECONDS = 0.2
CODEX_THREAD_NAMES_QUERY = (
    "SELECT id, rollout_path, name FROM threads "
    "WHERE archived = 0 AND name IS NOT NULL AND name != ''"
)
CODEX_THREAD_ID_QUERY = "SELECT id, rollout_path, archived FROM threads WHERE archived = 0 AND id GLOB ? LIMIT 2"
CODEX_UUID_PREFIX = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-"
# Codex 0.174 truncates the title's thread-id item to 29 characters plus "...".
CODEX_TITLE_THREAD_ID_RE = re.compile(
    r"^(?:● )?(?:(?:[\u2800-\u28ff] |\[ [!.] \] Action Required \| ))?"
    rf"codex \| ({CODEX_UUID_PREFIX}[0-9a-f]{{5}}(?:[0-9a-f]{{7}}|\.\.\.))"
    r"(?= \| |$)"
)
BUSY_RE = re.compile(r"(?:Working.*?)?esc to interrupt", re.IGNORECASE | re.DOTALL)
# A working Claude background agent writes its transcript at every tool call.
# The window is longer than the longest foreground tool call (10 minutes).
CLAUDE_BACKGROUND_AGENT_WINDOW_SECONDS = 15 * 60
# Agents that a workflow starts keep their transcripts under workflows/<run>/.
CLAUDE_AGENT_TRANSCRIPT_PATTERNS = ("agent-*.jsonl", "workflows/*/agent-*.jsonl")
CLAUDE_BACKGROUND_AGENT_TYPES = ("subagent", "workflow", "teammate")
MANAGED_COMMAND_MARKER = "CODEX_TMUX_RESUME_HOOK=1"
LEGACY_MANAGED_SCRIPT_FRAGMENT = "/.local/libexec/codex-tmux-resume/state.py"
CONTINUE_PROMPT = os.environ.get("CODEX_TMUX_RESUME_PROMPT", "").strip() or "continue"
CODEX_PERMISSION_INHERIT = "inherit"
CODEX_PERMISSION_BYPASS = "bypass"
CODEX_PERMISSION_MODES = (CODEX_PERMISSION_INHERIT, CODEX_PERMISSION_BYPASS)
AUTO_CONTINUE_NEVER = "never"
AUTO_CONTINUE_INTERRUPTED = "interrupted"
AUTO_CONTINUE_MODES = (AUTO_CONTINUE_NEVER, AUTO_CONTINUE_INTERRUPTED)


def parse_choice(
    environ: dict[str, str] | os._Environ[str], name: str, choices: tuple[str, ...], default: str,
) -> str:
    """Read a setting with a fixed set of values. An unknown value stops the program."""
    value = environ.get(name, "").strip().lower() or default
    if value not in choices:
        raise SystemExit(f"{name} must be one of {', '.join(choices)}, got {value!r}")
    return value


# Both default to the safe choice, because bypass and interrupted let an agent act unattended.
CODEX_PERMISSION_MODE = parse_choice(
    os.environ, "CODEX_TMUX_RESUME_CODEX_PERMISSION_MODE", CODEX_PERMISSION_MODES,
    CODEX_PERMISSION_INHERIT,
)
AUTO_CONTINUE = parse_choice(
    os.environ, "CODEX_TMUX_RESUME_AUTO_CONTINUE", AUTO_CONTINUE_MODES, AUTO_CONTINUE_NEVER,
)
GOAL_STATUSES = {
    "active", "paused", "blocked", "usage_limited", "budget_limited", "complete",
}
GOAL_PROMPT_STATUSES = {"paused", "blocked", "usage_limited"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    marker = RUNTIME_ROOT / APP / "boot-id"
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        value = f"runtime-{uuid.uuid4()}"
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return marker.read_text(encoding="utf-8").strip() or None
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
        return value
    except OSError:
        return None


@contextmanager
def locked(path: Path | None = None):
    path = path or LOCK_PATH
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


@contextmanager
def restore_locked():
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with RESTORE_LOCK_PATH.open("a+", encoding="utf-8") as handle:
        os.chmod(RESTORE_LOCK_PATH, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return copy.deepcopy(default)


def atomic_write_json(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def ensure_tmux_socket_parent() -> None:
    if not TMUX_SOCKET:
        return
    Path(TMUX_SOCKET).expanduser().parent.mkdir(mode=0o700, parents=True, exist_ok=True)


TMUX_TIMEOUT_SECONDS = 15
TMUX_TIMED_OUT = 124
TMUX_NOT_FOUND = 127


class TmuxUnavailableError(RuntimeError):
    """tmux gave no answer, so the state of its sessions and panes is unknown."""


def tmux(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    command = [*tmux_command(), *args]
    try:
        return subprocess.run(
            command,
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=TMUX_TIMEOUT_SECONDS,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as error:
        if check:
            raise
        code = TMUX_NOT_FOUND if isinstance(error, FileNotFoundError) else TMUX_TIMED_OUT
        return subprocess.CompletedProcess(command, code, stdout="", stderr=str(error))


def tmux_query(args: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Read tmux state without mistaking a missing answer for an empty one."""
    result = tmux(args, check=check)
    if result.returncode in (TMUX_TIMED_OUT, TMUX_NOT_FOUND):
        raise TmuxUnavailableError(result.stderr)
    return result


def tmux_command() -> list[str]:
    command = [TMUX_EXE]
    if TMUX_SOCKET:
        command.extend(["-S", TMUX_SOCKET])
    return command


def parse_rows(output: str, fields: list[str], separator: str) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for line in output.splitlines():
        values = line.split(separator)
        if len(values) == len(fields):
            parsed.append(dict(zip(fields, values)))
    return parsed


def query_rows(
    args: list[str], fields: list[str], *, check: bool = True
) -> tuple[int, list[dict[str, str]]]:
    separator = "\x1f"
    fmt = separator.join(f"#{{{field}}}" for field in fields)
    result = tmux_query([*args, "-F", fmt], check=check)
    if result.returncode != 0:
        return result.returncode, []
    return result.returncode, parse_rows(result.stdout, fields, separator)


def rows(args: list[str], fields: list[str], *, check: bool = True) -> list[dict[str, str]]:
    return query_rows(args, fields, check=check)[1]


def hook_state_moved() -> bool:
    return HOOK_STATE_PATH != LEGACY_HOOK_STATE_PATH


def load_hook_state() -> dict[str, Any]:
    migrating = hook_state_moved() and not HOOK_STATE_PATH.exists()
    path = LEGACY_HOOK_STATE_PATH if migrating else HOOK_STATE_PATH
    state = read_json(path, {"version": 3, "servers": {}})
    if not isinstance(state, dict) or not isinstance(state.get("servers"), dict):
        return {"version": 3, "servers": {}}
    if migrating:
        # Releases before the move kept every boot's records on disk; carry over this boot's.
        current_boot = boot_id() or UNKNOWN_BOOT
        state["servers"] = {
            key: value for key, value in state["servers"].items()
            if server_key_boot(key) == current_boot
        }
    return state


UNKNOWN_BOOT = "unknown-boot"


def server_key_boot(key: str) -> str | None:
    # Keys end in boot ID and start time; the socket path before them may contain commas.
    parts = key.rsplit(",", 2)
    return parts[1] if len(parts) == 3 else None


def tmux_server_key(value: str | None, server_pid: str | None = None) -> str | None:
    if not value:
        return None
    socket_path = value
    if server_pid is None:
        parts = value.rsplit(",", 2)
        if len(parts) == 3:
            socket_path, server_pid, _client_id = parts
    try:
        socket_path = str(Path(socket_path).resolve())
    except OSError:
        pass
    identity = [socket_path, server_pid or "unknown-pid", boot_id() or UNKNOWN_BOOT]
    if server_pid and server_pid.isdigit():
        status = process_stat(Path("/proc") / server_pid)
        identity.append(str(status[3]) if status is not None else "unknown-start")
    else:
        identity.append("unknown-start")
    return ",".join(identity)


def proc_agent_indexes() -> dict[str, dict[tuple[str, str], list[Path]]]:
    matches: dict[str, dict[tuple[str, str], list[Path]]] = {agent: {} for agent in AGENTS}
    server_keys: dict[str, str | None] = {}
    proc = Path("/proc")
    try:
        candidates = list(proc.iterdir())
    except OSError:
        return matches
    for candidate in candidates:
        if not candidate.name.isdigit():
            continue
        try:
            comm = (candidate / "comm").read_text().strip()
            if comm not in matches:
                continue
            environment_items = (candidate / "environ").read_bytes().split(b"\0")
            environment = {}
            for item in environment_items:
                key, separator, value = item.partition(b"=")
                if separator:
                    environment[key.decode(errors="ignore")] = value.decode(errors="ignore")
            pane_id = environment.get("TMUX_PANE")
            tmux_value = environment.get("TMUX")
            if pane_id and tmux_value:
                if tmux_value not in server_keys:
                    server_keys[tmux_value] = tmux_server_key(tmux_value)
                server_key = server_keys[tmux_value]
                if server_key:
                    matches[comm].setdefault((server_key, pane_id), []).append(candidate)
        except (OSError, UnicodeError):
            continue
    for index in matches.values():
        for processes in index.values():
            processes.sort(key=lambda path: int(path.name))
    return matches


def process_stat(process_dir: Path) -> tuple[int, int, int, int] | None:
    """Return (parent PID, process group, foreground group, start ticks)."""
    try:
        value = (process_dir / "stat").read_text(encoding="utf-8")
        fields = value[value.rindex(")") + 2:].split()
        return int(fields[1]), int(fields[2]), int(fields[5]), int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def owns_foreground_job(process_dir: Path) -> bool:
    """Whether this process or one of its children owns its tty."""
    status = process_stat(process_dir)
    if status is None:
        return False
    _parent, process_group, foreground_group, _started = status
    if foreground_group <= 0:
        return False
    if process_group == foreground_group:
        return True

    pending = [process_dir]
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current.name in visited:
            continue
        visited.add(current.name)
        try:
            child_ids = (current / "task" / current.name / "children").read_text().split()
        except OSError:
            continue
        for child_id in child_ids:
            child = Path("/proc") / child_id
            child_status = process_stat(child)
            if child_status is not None and child_status[1] == foreground_group:
                return True
            pending.append(child)
    return False


def process_arguments(process_dir: Path) -> list[str]:
    try:
        raw = (process_dir / "cmdline").read_bytes()
    except OSError:
        return []
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    if not raw:
        return []
    return [item.decode(errors="ignore") for item in raw.split(b"\0")]


def is_codex_app_server(process_dir: Path) -> bool:
    return "app-server" in process_arguments(process_dir)[1:]


def codex_session_id_from_file(target: Path) -> str | None:
    """Return the conversation ID of an interactive Codex session file, or None.

    Codex writes one JSON object per line under `$CODEX_HOME/sessions/`. The
    first line is a `session_meta` record whose payload carries the ID, the
    originator and the source. Only interactive parent sessions are restorable.
    """
    if target.suffix != ".jsonl" or "sessions" not in target.parts:
        return None
    try:
        with target.open("r", encoding="utf-8") as handle:
            metadata = json.loads(handle.readline())
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(metadata, dict):
        return None
    payload = metadata.get("payload", {})
    if not isinstance(payload, dict):
        return None
    session_id = payload.get("id")
    if (
        metadata.get("type") == "session_meta"
        and payload.get("originator") in {"codex-tui", "codex_cli_rs"}
        and isinstance(payload.get("source"), str)
        and payload["source"] in ROOT_CODEX_SOURCES
        and isinstance(session_id, str)
        and UUID_RE.match(session_id)
    ):
        return session_id
    return None


def claude_session_id_from_path(target: Path) -> str | None:
    """Return the conversation ID a Claude Code transcript path encodes, or None.

    Claude Code keeps transcripts under `$CLAUDE_CONFIG_DIR/projects/` and
    names each file after its conversation ID.
    """
    if target.suffix == ".jsonl" and "projects" in target.parts and UUID_RE.match(target.stem):
        return target.stem
    return None


def root_codex_session_from_process(process_dir: Path) -> tuple[str | None, str | None]:
    if is_codex_app_server(process_dir):
        # The shared daemon inherits one client's TMUX_PANE while serving many
        # clients. Its open transcripts cannot identify the pane that owns a
        # session.
        return None, None
    candidates: list[tuple[str, str]] = []
    fd_dir = process_dir / "fd"
    try:
        descriptors = list(fd_dir.iterdir())
    except OSError:
        return None, None
    for descriptor in descriptors:
        try:
            target = Path(os.readlink(descriptor))
        except OSError:
            continue
        session_id = codex_session_id_from_file(target)
        if session_id:
            candidates.append((session_id, str(target)))
    if not candidates:
        return None, None
    candidates.sort()
    return candidates[0]


def inline_option_value(
    argument: str, value_options: dict[str, re.Pattern[str]],
) -> tuple[str, str] | None:
    """Split --option=value, -o=value and -ovalue into option and value."""
    name, separator, value = argument.partition("=")
    if separator and name in value_options:
        return name, value
    short_name = argument[:2]
    if not argument.startswith("--") and len(argument) > 2 and short_name in value_options:
        return short_name, argument[2:]
    return None


def launch_options_from_arguments(agent: str, arguments: list[str]) -> list[str]:
    """Keep supported user options without saving prompts or credentials."""
    value_options = LAUNCH_VALUE_OPTIONS[agent]
    flags = LAUNCH_FLAGS[agent]
    options: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            break
        if agent == "agy":
            # Go's flag parser accepts either dash form and explicit boolean overrides.
            if re.match(r"^-[^-].", argument):
                argument = "-" + argument
            if argument in {"-i", "--prompt-interactive"}:
                index += 2
                continue
            name, equals, value = argument.partition("=")
            if name in flags and equals and value in {
                "1", "t", "T", "true", "True", "TRUE", "0", "f", "F", "false", "False", "FALSE",
            }:
                options.append(argument)
                index += 1
                continue
        if argument in flags:
            options.append(argument)
            index += 1
            continue
        if argument in value_options:
            option = (argument, arguments[index + 1]) if index + 1 < len(arguments) else None
            index += 2
        else:
            option = inline_option_value(argument, value_options)
            index += 1
        if option is not None and value_options[option[0]].fullmatch(option[1]):
            # Saved in split form so replay does not depend on how it was typed.
            options.extend(option)
    return options


def launch_options_from_process(agent: str, process_dir: Path) -> list[str]:
    return launch_options_from_arguments(agent, process_arguments(process_dir)[1:])


def claude_options_with_permission_mode(options: list[str], mode: Any) -> list[str]:
    """Let a matching hook's current mode override the original launch mode."""
    if not isinstance(mode, str) or not CLAUDE_PERMISSION_MODE_RE.fullmatch(mode):
        return options
    retained = []
    arguments = iter(launch_options_from_arguments("claude", options))
    for argument in arguments:
        if argument == "--permission-mode":
            next(arguments, None)
        elif argument != "--dangerously-skip-permissions":
            retained.append(argument)
    if mode == "bypassPermissions":
        return [*retained, "--dangerously-skip-permissions"]
    return [*retained, "--permission-mode", mode]


def session_id_from_arguments(process_dir: Path) -> str | None:
    arguments = process_arguments(process_dir)[1:]
    for index, argument in enumerate(arguments):
        if argument == "--":
            break
        for option in ("--resume", "--session-id", "-r"):
            prefix = f"{option}="
            if argument.startswith(prefix):
                candidate = argument[len(prefix):]
                if UUID_RE.match(candidate):
                    return candidate
            if argument == option and index + 1 < len(arguments):
                candidate = arguments[index + 1]
                if UUID_RE.match(candidate):
                    return candidate
    return None


def root_claude_session_from_process(process_dir: Path) -> tuple[str | None, str | None]:
    candidates: list[tuple[str, str]] = []
    try:
        descriptors = list((process_dir / "fd").iterdir())
    except OSError:
        descriptors = []
    for descriptor in descriptors:
        try:
            target = Path(os.readlink(descriptor))
        except OSError:
            continue
        session_id = claude_session_id_from_path(target)
        if session_id:
            candidates.append((session_id, str(target)))
    if candidates:
        candidates.sort()
        return candidates[0]
    return session_id_from_arguments(process_dir), None


def claude_agent_transcript_dirs(session_id: str, transcript_path: Any) -> list[Path]:
    if isinstance(transcript_path, str) and transcript_path:
        return [Path(transcript_path).with_suffix("") / "subagents"]
    return list((CLAUDE_HOME / "projects").glob(f"*/{glob.escape(session_id)}/subagents"))


def modified_since(path: Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime >= cutoff
    except OSError:
        return False


def claude_background_agents_active(session_id: str, transcript_path: Any) -> bool:
    """Estimate background activity when Claude did not supply a task list."""
    cutoff = time.time() - CLAUDE_BACKGROUND_AGENT_WINDOW_SECONDS
    return any(
        modified_since(agent_transcript, cutoff)
        for directory in claude_agent_transcript_dirs(session_id, transcript_path)
        for pattern in CLAUDE_AGENT_TRANSCRIPT_PATTERNS
        for agent_transcript in directory.glob(pattern)
    )


def read_only_rows(path: Path, query: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
    """Run one query without writing to, or waiting long on, an agent's database."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
    try:
        return connection.execute(query, parameters).fetchall()
    finally:
        connection.close()


def codex_goal_status(session_id: str) -> str | None:
    if not GOALS_DB_PATH.exists():
        return None
    try:
        rows = read_only_rows(
            GOALS_DB_PATH,
            "SELECT status FROM thread_goals WHERE thread_id = ?",
            (session_id,),
        )
    except (OSError, sqlite3.Error):
        return None
    status = rows[0][0] if rows else None
    return status if status in GOAL_STATUSES else None


def codex_state_problems() -> list[str]:
    """Say why title lookup cannot work, so a Codex upgrade cannot turn it off silently."""
    if not CODEX_HOME.is_dir():
        return []
    if not CODEX_STATE_DB_PATH.exists():
        others = sorted(path.name for path in CODEX_HOME.glob("state_*.sqlite"))
        found = f"; found {', '.join(others)}" if others else ""
        return [f"Codex state database {CODEX_STATE_DB_PATH} is missing{found}"]
    try:
        read_only_rows(CODEX_STATE_DB_PATH, f"{CODEX_THREAD_NAMES_QUERY} LIMIT 0")
    except (OSError, sqlite3.Error) as error:
        return [f"Codex state database {CODEX_STATE_DB_PATH} cannot be read for thread names: {error}"]
    return []


def pane_title_has_thread_name(pane_title: str, thread_name: str) -> bool:
    suffix = f"{CODEX_TITLE_SEPARATOR}codex"
    if not pane_title.endswith(suffix):
        return False
    title_name = pane_title[:-len(suffix)]
    if title_name == thread_name:
        return True
    if not title_name.endswith(f" {thread_name}"):
        return False
    activity = title_name[:-len(thread_name)].strip()
    return bool(activity) and len(activity) <= MAX_TITLE_ACTIVITY_WIDTH and not any(
        character.isalnum() for character in activity
    )


def codex_session_from_pane_title(pane_title: str) -> tuple[str | None, str | None]:
    if not pane_title or not CODEX_STATE_DB_PATH.exists():
        return None, None
    try:
        thread_id = CODEX_TITLE_THREAD_ID_RE.match(pane_title)
        if thread_id:
            pattern = thread_id[1].replace("...", "*")
            matches = read_only_rows(CODEX_STATE_DB_PATH, CODEX_THREAD_ID_QUERY, (pattern,))
            if len(matches) == 1 and matches[0][2] == 0:
                session_id, transcript_path, _archived = matches[0]
                if re.fullmatch(rf"{CODEX_UUID_PREFIX}[0-9a-f]{{12}}", session_id):
                    return session_id, transcript_path
            return None, None
        rows = read_only_rows(CODEX_STATE_DB_PATH, CODEX_THREAD_NAMES_QUERY)
    except (OSError, sqlite3.Error):
        return None, None
    matches = {
        (session_id, transcript_path)
        for session_id, transcript_path, thread_name in rows
        if isinstance(session_id, str)
        and UUID_RE.match(session_id)
        and isinstance(thread_name, str)
        and pane_title_has_thread_name(pane_title, thread_name)
    }
    return next(iter(matches)) if len(matches) == 1 else (None, None)


def pane_screen_is_busy(pane_id: str) -> bool:
    result = tmux_query(["capture-pane", "-p", "-t", pane_id, "-S", "-20"])
    return result.returncode == 0 and bool(BUSY_RE.search(result.stdout))


def foreground_session_id(process: Path, lock_dir: Path) -> str | None:
    """Read the one session lease held by this client, never a directory-wide last session."""
    sessions = set()
    try:
        directory = lock_dir.resolve()
        for descriptor in (process / "fd").iterdir():
            try:
                target = Path(os.readlink(descriptor))
                if target.suffix != ".lock" or target.parent.resolve() != directory:
                    continue
            except (OSError, RuntimeError):
                continue
            try:
                session_id = str(uuid.UUID(target.stem))
            except ValueError:
                continue
            if target.stem == session_id:
                sessions.add(session_id)
    except OSError:
        return None
    return next(iter(sessions)) if len(sessions) == 1 else None


AGY_VALUE_OPTIONS = frozenset(LAUNCH_VALUE_OPTIONS["agy"]) | {
    "--add-dir", "--agent", "--conversation", "--hub-port", "--i",
    "--input-format", "--json-schema", "--log-file", "--output-format",
    "--print-timeout", "--project", "--prompt-interactive", "--r",
    "--resume", "--settings",
}


def is_noninteractive_invocation(agent: str, arguments: list[str]) -> bool:
    """Recognize one-shot flags before positional arguments."""
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            break
        name, equals, _ = argument.partition("=")
        if agent == "agy" and re.match(r"^-[^-]", name):
            # Go accepts single-dash and double-dash forms for every flag.
            name = "-" + name
        if name in {"-p", "--print", "--single", "--prompt", "--prompt-file", "--prompt-json"} or (
            agent == "agy" and name == "--p"
        ):
            return True
        if agent == "agy" and not equals and name in AGY_VALUE_OPTIONS:
            # Value flags consume their next token even if it looks like a flag or --.
            next(remaining, None)
    return False


def interactive_metadata(agent: str, pane_id: str, processes: list[Path]) -> dict[str, Any] | None:
    clients = []
    for process in processes:
        if not owns_foreground_job(process):
            continue
        arguments = process_arguments(process)[1:]
        if is_noninteractive_invocation(agent, arguments):
            continue
        clients.append((process, arguments))
    if not clients:
        return None
    unknown = {"session_id": None, "was_running": False, "warning": "session ID unavailable"}
    if len(clients) != 1:
        return unknown
    process, arguments = clients[0]
    session_id = foreground_session_id(process, SESSION_LOCK_DIRS[agent])
    if not session_id:
        return unknown
    # Only inspect the live footer. Past replies can quote the cancel shortcut.
    result = tmux_query(["capture-pane", "-p", "-t", pane_id])
    footer = result.stdout.rstrip().rpartition("\n")[2] if result.returncode == 0 else ""
    marker = r"^\s*esc to cancel\b" if agent == "agy" else r"\bCtrl\+c:cancel\b"
    return {
        "session_id": session_id,
        "was_running": bool(re.search(marker, footer, re.IGNORECASE)),
        "launch_options": launch_options_from_arguments(agent, arguments),
    }


def managed_launcher_matches_pane(
    agent: str, pane: dict[str, str], entry: Any,
) -> bool:
    """Verify the recorded launcher process still owns this pane's foreground job."""
    if not isinstance(entry, dict) or not entry.get("managed_launcher"):
        return False
    pid = entry.get("launcher_pid")
    started = entry.get("launcher_start_ticks")
    session_id = entry.get("session_id")
    pane_pid = pane.get("pane_pid", "")
    if (
        not isinstance(pid, int) or pid <= 0
        or not isinstance(started, int)
        or not isinstance(session_id, str) or not UUID_RE.match(session_id)
        or not pane_pid.isdigit()
    ):
        return False
    process = Path("/proc") / str(pid)
    status = process_stat(process)
    if status is None or status[3] != started:
        return False
    arguments = process_arguments(process)
    expected = [str(Path(__file__).resolve()), "launch", "--agent", agent,
                "--session-id", session_id]
    if arguments[1:7] != expected or not owns_foreground_job(process):
        return False
    # A stale entry must not follow a reused PID or a launcher in another pane.
    visited = set()
    while pid > 1 and pid not in visited:
        if pid == int(pane_pid):
            return True
        visited.add(pid)
        status = process_stat(Path("/proc") / str(pid))
        if status is None:
            break
        pid = status[0]
    return False


def agent_metadata(
    agent: str,
    pane: dict[str, str], hook_state: dict[str, Any], server_key: str,
    process_index: dict[tuple[str, str], list[Path]],
) -> dict[str, Any] | None:
    command = Path(pane.get("pane_current_command", "")).name
    pane_id = pane["pane_id"]
    hook_entry = (
        hook_state.get("servers", {}).get(server_key, {}).get("panes", {}).get(pane_id, {})
    )
    if isinstance(hook_entry, dict):
        hook_agent = hook_entry.get("agent", "codex")
        if hook_agent != agent:
            hook_entry = {}
    processes = process_index.get((server_key, pane_id), [])
    managed_launcher = managed_launcher_matches_pane(agent, pane, hook_entry)
    if managed_launcher and not processes:
        metadata = {
            "session_id": hook_entry["session_id"],
            "was_running": bool(hook_entry.get("busy")),
            "transcript_path": hook_entry.get("transcript_path"),
            "launch_options": hook_entry.get("launch_options", []),
        }
        if agent == "codex":
            metadata["goal_status"] = codex_goal_status(hook_entry["session_id"])
        return metadata

    if agent in SESSION_LOCK_DIRS:
        return interactive_metadata(agent, pane_id, processes)

    cached_session_id = hook_entry.get("session_id") if isinstance(hook_entry, dict) else None
    session_id = None
    transcript_path = None
    launch_options: list[str] = []
    candidates: list[tuple[bool, bool, int, str, str | None, list[str]]] = []
    session_reader = (
        root_codex_session_from_process
        if agent == "codex"
        else root_claude_session_from_process
    )
    for process_dir in processes:
        process_session_id, process_transcript = session_reader(process_dir)
        if not process_session_id:
            continue
        status = process_stat(process_dir)
        started = status[3] if status is not None else 0
        candidates.append((
            owns_foreground_job(process_dir),
            process_session_id == cached_session_id,
            started,
            process_session_id,
            process_transcript,
            launch_options_from_process(agent, process_dir),
        ))
    if candidates:
        # Prefer the tree that currently owns the tty, then the session
        # most recently recorded by hooks, then the newest process.
        _foreground, _hook_match, _started, session_id, transcript_path, launch_options = max(
            candidates, key=lambda item: item[:3]
        )
    if not session_id and agent == "codex":
        session_id, transcript_path = codex_session_from_pane_title(
            pane.get("pane_title", "")
        )
        if session_id:
            foreground_processes = [
                process for process in processes if not is_codex_app_server(process)
            ]
            if foreground_processes:
                selected = max(
                    foreground_processes,
                    key=lambda process: (
                        owns_foreground_job(process),
                        (process_stat(process) or (0, 0, 0, 0))[3],
                    ),
                )
                launch_options = launch_options_from_process(agent, selected)
    if (
        not session_id
        and (command == agent or processes)
        and isinstance(cached_session_id, str)
        and UUID_RE.match(cached_session_id)
        and (
            agent == "claude"
            # Codex hooks can run inside the shared app-server daemon, which
            # records them under the pane that started the daemon. Only a
            # managed launcher still running in this pane wrote its own entry.
            or managed_launcher
        )
    ):
        # The cache is scoped by socket path, tmux server PID, and pane ID, so
        # it remains a safe fallback when procfs is restricted.
        session_id = cached_session_id
        transcript_path = hook_entry.get("transcript_path")
        launch_options = hook_entry.get("launch_options", [])
        if agent == "claude":
            # Fresh Claude sessions often close their transcript between writes
            # and have no --resume ID. Use only an unambiguous foreground process.
            foreground = [process for process in processes if owns_foreground_job(process)]
            if len(foreground) == 1:
                launch_options = launch_options_from_process(agent, foreground[0])
    if command != agent and not processes:
        return None
    authoritative_hook_busy = (
        isinstance(hook_entry, dict)
        and cached_session_id == session_id
        and isinstance(hook_entry.get("busy"), bool)
        and not hook_entry.get("managed_launcher")
    )

    if not session_id:
        return {"session_id": None, "was_running": pane_screen_is_busy(pane_id), "warning": "session ID unavailable"}

    if agent == "claude" and cached_session_id == session_id:
        launch_options = claude_options_with_permission_mode(
            launch_options, hook_entry.get("permission_mode"),
        )

    # A matching hook is authoritative, including an idle Stop event. Screen
    # scraping is only for sessions that predate hooks or lost hook delivery.
    was_running = (
        bool(hook_entry["busy"])
        if authoritative_hook_busy
        else pane_screen_is_busy(pane_id)
    )
    if agent == "claude" and not was_running:
        background_agents = (
            hook_entry.get("background_agents_active") if cached_session_id == session_id else None
        )
        was_running = (
            background_agents if isinstance(background_agents, bool)
            else claude_background_agents_active(session_id, transcript_path)
        )
    metadata = {
        "session_id": session_id,
        "was_running": was_running,
        "transcript_path": transcript_path,
        "launch_options": launch_options,
    }
    if agent == "codex":
        metadata["goal_status"] = codex_goal_status(session_id)
    return metadata


def collect_snapshot(reason: str) -> dict[str, Any] | None:
    # One tmux command supplies a consistent session/window/pane hierarchy.
    topology_fields = [
        "socket_path", "pid", "session_id", "session_name", "session_group",
        "window_id", "window_index", "window_name", "window_active", "window_zoomed_flag",
        "window_layout",
        "pane_id", "pane_pid", "pane_index", "pane_current_path", "pane_active",
        "pane_current_command", "pane_title",
    ]
    topology = None
    for attempt in range(3):
        returncode, candidate = query_rows(
            ["list-panes", "-a"], topology_fields, check=False
        )
        if returncode == 0:
            topology = candidate
            break
        if attempt < 2:
            time.sleep(0.05)
    if topology is None:
        # During shutdown systemd may stop tmux before ExecStop runs. Retain
        # the last periodic snapshot whenever tmux is already unavailable.
        # Periodic snapshots still record deliberate closure as an empty state.
        if reason == "shutdown":
            return None
        topology = []
    if any(pane.get("session_group") for pane in topology):
        raise RuntimeError("grouped tmux sessions are outside this installer's scope")
    topology.sort(key=lambda pane: (
        pane.get("session_name", ""),
        int(pane.get("window_index") or 0),
        int(pane.get("pane_index") or 0),
    ))
    hooks = load_hook_state()
    server_key = tmux_server_key(topology[0]["socket_path"], topology[0]["pid"]) if topology else None
    process_indexes = proc_agent_indexes() if topology else {}

    sessions_by_id: dict[str, dict[str, Any]] = {}
    windows_by_id: dict[tuple[str, str], dict[str, Any]] = {}
    window_owners: dict[str, tuple[str, str]] = {}
    for pane in topology:
        session = sessions_by_id.setdefault(pane["session_id"], {
            "name": pane["session_name"],
            "windows": [],
        })
        owner = (pane["session_id"], pane["window_index"])
        prior_owner = window_owners.setdefault(pane["window_id"], owner)
        if prior_owner != owner:
            raise RuntimeError("linked tmux windows are outside this installer's scope")
        window_key = (pane["session_id"], pane["window_id"])
        window = windows_by_id.get(window_key)
        if window is None:
            window = {
                "index": int(pane["window_index"]),
                "name": pane["window_name"],
                "active": pane["window_active"] == "1",
                "zoomed": pane["window_zoomed_flag"] == "1",
                "layout": pane["window_layout"],
                "panes": [],
            }
            windows_by_id[window_key] = window
            session["windows"].append(window)
        pane_record: dict[str, Any] = {
            "pane_id": pane["pane_id"],
            "index": int(pane["pane_index"]),
            "path": pane["pane_current_path"] or str(HOME),
            "active": pane["pane_active"] == "1",
        }
        for agent in AGENTS:
            pane_record[agent] = agent_metadata(
                agent, pane, hooks, server_key, process_indexes[agent]
            ) if server_key else None
        window["panes"].append(pane_record)

    sessions = list(sessions_by_id.values())
    for session in sessions:
        session["windows"].sort(key=lambda item: item["index"])
        for window in session["windows"]:
            window["panes"].sort(key=lambda item: item["index"])

    return {
        "version": 4,
        "source_boot_id": boot_id(),
        "captured_at": now_iso(),
        "reason": reason,
        "tmux_socket": topology[0]["socket_path"] if topology else TMUX_SOCKET,
        "sessions": sorted(sessions, key=lambda item: item["name"]),
    }


def semantic_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    comparable = copy.deepcopy(value)
    comparable.pop("captured_at", None)
    comparable.pop("reason", None)
    return comparable


def snapshot_panes(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        pane
        for session in snapshot.get("sessions", [])
        for window in session.get("windows", [])
        for pane in window.get("panes", [])
    ]


def warn_about_codex_state(snapshot: dict[str, Any]) -> None:
    if not any(pane.get("codex") for pane in snapshot_panes(snapshot)):
        return
    for problem in codex_state_problems():
        print(f"warning: {problem}; shared-daemon Codex panes cannot be matched by title.", file=sys.stderr)


def snapshot_command(args: argparse.Namespace) -> int:
    with locked():
        try:
            snapshot = collect_snapshot(args.reason)
        except TmuxUnavailableError as error:
            print(f"tmux did not answer: {error}", file=sys.stderr)
            snapshot = None
        if snapshot is None:
            print("tmux was unavailable; retained the previous snapshot.")
            return 0
        warn_about_codex_state(snapshot)
        if hook_state_moved() and HOOK_STATE_PATH.exists():
            # The snapshot service has no timeout, so it removes the migrated file instead of a hook.
            LEGACY_HOOK_STATE_PATH.unlink(missing_ok=True)
        previous = read_json(SNAPSHOT_PATH, {})
        if isinstance(previous, dict) and semantic_snapshot(previous) == semantic_snapshot(snapshot):
            print(f"Snapshot unchanged ({len(snapshot['sessions'])} sessions); no disk write.")
            return 0
        atomic_write_json(SNAPSHOT_PATH, snapshot)
        pane_count = sum(len(window["panes"]) for session in snapshot["sessions"] for window in session["windows"])
        print(f"Saved {len(snapshot['sessions'])} tmux sessions and {pane_count} panes.")
    return 0


def claude_hook_background_agents(event: dict[str, Any]) -> bool | None:
    tasks = event.get("background_tasks")
    if not isinstance(tasks, list):
        return None
    # SubagentStop can fire while the agent that is stopping is still registered.
    stopped_agent = event.get("agent_id") if event.get("hook_event_name") == "SubagentStop" else None
    return any(
        isinstance(task, dict)
        and task.get("type") in CLAUDE_BACKGROUND_AGENT_TYPES
        and task.get("status") in ("pending", "running")
        and (stopped_agent is None or task.get("id") != stopped_agent)
        for task in tasks
    )


def hook_command(args: argparse.Namespace) -> int:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    event_name = event.get("hook_event_name")
    pane_id = os.environ.get("TMUX_PANE")
    server_key = tmux_server_key(os.environ.get("TMUX"))
    session_id = event.get("session_id")
    if pane_id and server_key and isinstance(session_id, str):
        with locked(HOOK_LOCK_PATH):
            state = load_hook_state()
            state["version"] = 3
            server = state.setdefault("servers", {}).setdefault(server_key, {})
            panes = server.setdefault("panes", {})
            entry = panes.get(pane_id, {})
            previous_session_id = entry.get("session_id")
            if event_name == "SubagentStop":
                background_agents = claude_hook_background_agents(event)
                if (
                    args.agent == entry.get("agent") == "claude"
                    and previous_session_id == session_id
                    and background_agents is not None
                ):
                    entry["background_agents_active"] = background_agents
                    atomic_write_json(HOOK_STATE_PATH, state)
                print("{}")
                return 0
            if previous_session_id != session_id or entry.get("agent") != args.agent:
                entry = {}
            elif event_name == "SessionStart" and event.get("source") != "compact":
                entry.pop("permission_mode", None)
                entry.pop("background_agents_active", None)
                if not entry.get("managed_launcher"):
                    entry.pop("launch_options", None)
            entry.update({
                "agent": args.agent,
                "session_id": session_id,
                "updated_at": now_iso(),
            })
            for key in ("cwd", "transcript_path"):
                value = event.get(key)
                if isinstance(value, str) and value.strip():
                    entry[key] = value
            mode = event.get("permission_mode")
            if args.agent == "claude" and isinstance(mode, str) and CLAUDE_PERMISSION_MODE_RE.fullmatch(mode):
                entry["permission_mode"] = mode
            if event_name == "SessionStart":
                source = event.get("source")
                if source != "compact" or previous_session_id != session_id:
                    entry["busy"] = False
                else:
                    entry.setdefault("busy", False)
                entry["source"] = source
                entry.pop("managed_launcher", None)
            elif event_name == "UserPromptSubmit":
                entry["busy"] = True
            elif event_name == "Stop":
                entry["busy"] = False
                if args.agent == "claude":
                    background_agents = claude_hook_background_agents(event)
                    if background_agents is None:
                        entry.pop("background_agents_active", None)
                    else:
                        entry["background_agents_active"] = background_agents
            panes[pane_id] = entry
            atomic_write_json(HOOK_STATE_PATH, state)
    if event_name in ("Stop", "SubagentStop"):
        # Stop hooks require JSON output on successful exit.
        print("{}")
    return 0


def record_managed_launcher(
    agent: str, session_id: str, cwd: str, busy: bool, launch_options: list[str],
) -> None:
    pane_id = os.environ.get("TMUX_PANE")
    server_key = tmux_server_key(os.environ.get("TMUX"))
    if not pane_id or not server_key:
        return
    launcher_pid = os.getpid()
    launcher_status = process_stat(Path("/proc") / str(launcher_pid))
    with locked(HOOK_LOCK_PATH):
        state = load_hook_state()
        state["version"] = 3
        server = state.setdefault("servers", {}).setdefault(server_key, {})
        server.setdefault("panes", {})[pane_id] = {
            "agent": agent,
            "session_id": session_id,
            "cwd": cwd,
            "busy": busy,
            "launch_options": launch_options,
            "managed_launcher": True,
            "launcher_pid": launcher_pid,
            "launcher_start_ticks": launcher_status[3] if launcher_status is not None else None,
            "updated_at": now_iso(),
        }
        atomic_write_json(HOOK_STATE_PATH, state)


def managed_hook(command: str, status: str | None = None) -> dict[str, Any]:
    hook: dict[str, Any] = {"type": "command", "command": command, "timeout": 5}
    if status:
        hook["statusMessage"] = status
    return hook


def read_user_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"Refusing to modify unreadable or malformed {path}: {error}") from error
    if not isinstance(value, dict):
        raise SystemExit(f"Refusing to replace non-object JSON in {path}")
    return value


def remove_managed_handlers(document: dict[str, Any]) -> bool:
    changed = False
    hooks = document.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event_name in list(hooks):
        groups = hooks.get(event_name)
        if not isinstance(groups, list):
            continue
        new_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                new_groups.append(group)
                continue
            handlers = [
                handler for handler in group["hooks"]
                if not (
                    isinstance(handler, dict)
                    and (
                        MANAGED_COMMAND_MARKER in str(handler.get("command", ""))
                        or LEGACY_MANAGED_SCRIPT_FRAGMENT in str(handler.get("command", ""))
                    )
                )
            ]
            if len(handlers) != len(group["hooks"]):
                changed = True
            if handlers:
                updated_group = dict(group)
                updated_group["hooks"] = handlers
                new_groups.append(updated_group)
        if new_groups:
            hooks[event_name] = new_groups
        else:
            hooks.pop(event_name, None)
    return changed


def configure_agent_hooks(path: Path, agent: str) -> bool:
    document = read_user_json(path)
    hooks = document.get("hooks")
    if "hooks" in document:
        if not isinstance(hooks, dict):
            raise SystemExit(
                f"Refusing to modify {path}: hooks must be a dict, got {type(hooks).__name__}"
            )
        managed_events = ("SessionStart", "UserPromptSubmit", "Stop")
        if agent == "claude":
            managed_events += ("SubagentStop",)
        for event_name in managed_events:
            if event_name in hooks and not isinstance(hooks[event_name], list):
                raise SystemExit(
                    f"Refusing to modify {path}: hooks.{event_name} must be a list, "
                    f"got {type(hooks[event_name]).__name__}"
                )
    remove_managed_handlers(document)
    hooks = document.setdefault("hooks", {})
    python = shlex.quote(sys.executable)
    script = shlex.quote(str(Path(__file__).resolve()))
    command = f"{MANAGED_COMMAND_MARKER} {python} {script} hook --agent {agent}"
    display_name = agent.capitalize()
    hooks.setdefault("SessionStart", []).append({
        "matcher": "startup|resume|clear|compact",
        "hooks": [managed_hook(command, f"Recording restorable {display_name} session")],
    })
    hooks.setdefault("UserPromptSubmit", []).append({"hooks": [managed_hook(command)]})
    hooks.setdefault("Stop", []).append({"hooks": [managed_hook(command)]})
    if agent == "claude":
        hooks.setdefault("SubagentStop", []).append({"hooks": [managed_hook(command)]})
    current = read_json(path, None)
    if current == document:
        print(f"{display_name} hooks already configured in {path}.")
        return False
    atomic_write_json(path, document)
    print(f"Configured {display_name} hooks in {path}.")
    return True


def agent_hook_files() -> tuple[tuple[Path, str], ...]:
    # A function, not a constant, so tests that patch the paths reach both commands.
    return ((CODEX_HOOKS_PATH, "codex"), (CLAUDE_SETTINGS_PATH, "claude"))


def configure_hooks_command(_: argparse.Namespace) -> int:
    for path, agent in agent_hook_files():
        configure_agent_hooks(path, agent)
    return 0


def remove_hooks_command(_: argparse.Namespace) -> int:
    for path, agent in agent_hook_files():
        remove_agent_hooks(path, agent)
    return 0


def remove_agent_hooks(path: Path, agent: str) -> bool:
    document = read_user_json(path)
    if not remove_managed_handlers(document):
        print(f"No {agent.capitalize()} hooks to remove in {path}.")
        return False
    atomic_write_json(path, document)
    print(f"Removed {agent.capitalize()} hooks from {path}.")
    return True


def pane_launch_command(pane: dict[str, Any]) -> str | None:
    for agent in AGENTS:
        metadata = pane.get(agent)
        if isinstance(metadata, dict) and metadata.get("session_id"):
            break
    else:
        return None
    environment = {
        "HOME": str(HOME),
        "CODEX_HOME": str(CODEX_HOME),
        "CLAUDE_CONFIG_DIR": str(CLAUDE_HOME),
        "XDG_CONFIG_HOME": str(env_path("XDG_CONFIG_HOME", HOME / ".config")),
        "XDG_STATE_HOME": str(STATE_DIR.parent),
        "CODEX_TMUX_RESUME_TMUX_BIN": TMUX_EXE,
        "CODEX_TMUX_RESUME_CODEX_BIN": CODEX_EXE or "",
        "CODEX_TMUX_RESUME_CLAUDE_BIN": CLAUDE_EXE or "",
        "CODEX_TMUX_RESUME_GROK_BIN": GROK_EXE or "",
        "CODEX_TMUX_RESUME_AGY_BIN": AGY_EXE or "",
        "GROK_HOME": str(GROK_HOME),
        "CODEX_TMUX_RESUME_TMUX_SOCKET": TMUX_SOCKET or "",
        "CODEX_TMUX_RESUME_PROMPT": CONTINUE_PROMPT,
        "CODEX_TMUX_RESUME_CODEX_PERMISSION_MODE": CODEX_PERMISSION_MODE,
        "CODEX_TMUX_RESUME_AUTO_CONTINUE": AUTO_CONTINUE,
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "SHELL": os.environ.get("SHELL") or "/bin/bash",
    }
    if os.environ.get("XDG_RUNTIME_DIR", "").strip():
        environment["XDG_RUNTIME_DIR"] = str(env_path("XDG_RUNTIME_DIR", RUNTIME_ROOT))
    command = [
        ENV_EXE,
        *(f"{key}={value}" for key, value in environment.items()),
        sys.executable,
        str(Path(__file__).resolve()),
        "launch",
        "--agent",
        agent,
        "--session-id",
        metadata["session_id"],
        "--cwd",
        pane.get("path") or str(HOME),
    ]
    if metadata.get("was_running") and AUTO_CONTINUE == AUTO_CONTINUE_INTERRUPTED:
        command.append("--continue-turn")
    if agent == "codex" and metadata.get("goal_status") in GOAL_STATUSES:
        command.extend(["--goal-status", metadata["goal_status"]])
    if metadata.get("launch_options"):
        command.extend(["--launch-options", json.dumps(metadata["launch_options"])])
    return shlex.join(command)


def restored_cwd(value: Any) -> str:
    candidate = Path(value).expanduser() if value else HOME
    return str(candidate) if candidate.is_dir() else str(HOME)


def window_target(session_id: str, index: int) -> str:
    return f"{session_id}:{index}"


def layout_pane_ids(layout: str) -> list[str]:
    _checksum, separator, body = layout.partition(",")
    if not separator:
        return []
    return [
        f"%{pane_id}"
        for pane_id in re.findall(
            r"\d+x\d+,\d+,\d+,(\d+)(?=,|[}\]]|$)", body
        )
    ]


def align_panes_to_saved_layout(target: str, saved_layout: str, pane_map: dict[str, str]) -> None:
    desired = [pane_map.get(old_id) for old_id in layout_pane_ids(saved_layout)]
    if not desired or any(pane_id is None for pane_id in desired):
        return
    live_layout = tmux(["display-message", "-p", "-t", target, "#{window_layout}"]).stdout.strip()
    current = layout_pane_ids(live_layout)
    if len(current) != len(desired):
        return
    for position, desired_id in enumerate(desired):
        if current[position] == desired_id:
            continue
        try:
            other_position = current.index(desired_id)
        except ValueError:
            return
        tmux(["swap-pane", "-d", "-s", desired_id, "-t", current[position]])
        current[position], current[other_position] = current[other_position], current[position]


def sorted_panes(window: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(window.get("panes") or [], key=lambda pane: pane.get("index", 0))


def restore_session(session: dict[str, Any], dry_run: bool) -> None:
    name = session["name"]
    windows = sorted(session.get("windows", []), key=lambda item: item["index"])
    if not windows:
        raise RuntimeError(f"saved tmux session {name!r} has no windows")
    first_window = windows[0]
    first_pane = (sorted_panes(first_window) or [{"path": str(HOME)}])[0]
    command = [
        "new-session", "-d", "-P", "-F",
        "#{session_id}\x1f#{window_id}\x1f#{pane_id}\x1f#{window_index}",
        "-s", name,
        "-n", first_window.get("name") or "shell",
        "-c", restored_cwd(first_pane.get("path")),
    ]
    launch = pane_launch_command(first_pane)
    if launch:
        command.append(launch)
    print(f"restore tmux session {name!r} ({len(windows)} windows)")
    if dry_run:
        return
    ensure_tmux_socket_parent()
    created = tmux(command).stdout.strip().split("\x1f")
    if len(created) != 4:
        raise RuntimeError(f"tmux returned unexpected new-session metadata: {created!r}")
    live_session_id, first_id, first_live_pane, current_index_text = created
    session["_live_session_id"] = live_session_id

    pane_map: dict[str, str] = {}
    # Live pane IDs per window, in saved index order.
    live_panes = {first_window["index"]: [first_live_pane]}

    # Move the automatically allocated first window to its saved index.
    if first_pane.get("pane_id"):
        pane_map[first_pane["pane_id"]] = first_live_pane
    current_index = int(current_index_text)
    if current_index != first_window["index"]:
        tmux([
            "move-window", "-s", first_id,
            "-t", window_target(live_session_id, first_window["index"]),
        ])

    for window in windows[1:]:
        panes = sorted_panes(window) or [{"path": str(HOME)}]
        first = panes[0]
        new_command = [
            "new-window", "-d", "-P", "-F", "#{pane_id}",
            "-t", window_target(live_session_id, window["index"]),
            "-n", window.get("name") or "shell", "-c", restored_cwd(first.get("path")),
        ]
        launch = pane_launch_command(first)
        if launch:
            new_command.append(launch)
        new_pane_id = tmux(new_command).stdout.strip()
        live_panes[window["index"]] = [new_pane_id]
        if first.get("pane_id"):
            pane_map[first["pane_id"]] = new_pane_id

    for window in windows:
        target = window_target(live_session_id, window["index"])
        panes = sorted_panes(window)
        for pane in panes[1:]:
            split_command = [
                "split-window", "-d", "-P", "-F", "#{pane_id}",
                "-t", target, "-c", restored_cwd(pane.get("path")),
            ]
            launch = pane_launch_command(pane)
            if launch:
                split_command.append(launch)
            new_pane_id = tmux(split_command).stdout.strip()
            live_panes[window["index"]].append(new_pane_id)
            # Keep temporary panes balanced so the next split does not hit the
            # minimum size before the exact saved layout is applied below.
            tmux(["select-layout", "-t", target, "tiled"], check=False)
            if pane.get("pane_id"):
                pane_map[pane["pane_id"]] = new_pane_id

        layout = window.get("layout")
        if layout:
            applied = tmux(["select-layout", "-t", target, layout], check=False)
            if applied.returncode == 0:
                align_panes_to_saved_layout(target, layout, pane_map)
        active_position = next((idx for idx, pane in enumerate(panes) if pane.get("active")), 0)
        selected_live_id = live_panes[window["index"]][active_position]
        tmux(["select-pane", "-t", selected_live_id], check=False)
        if window.get("zoomed"):
            tmux(["resize-pane", "-Z", "-t", selected_live_id], check=False)

    active_window = next((window for window in windows if window.get("active")), windows[0])
    tmux([
        "select-window", "-t", window_target(live_session_id, active_window["index"]),
    ], check=False)


def cleanup_failed_restore(
    sessions: list[dict[str, Any]], existing: dict[str, str],
) -> None:
    for session in reversed(sessions):
        if session["name"] in existing:
            continue
        live_session_id = session.get("_live_session_id")
        if live_session_id:
            tmux(["kill-session", "-t", live_session_id], check=False)


def existing_sessions() -> dict[str, str]:
    return {
        row["session_name"]: row["session_id"]
        for row in rows(
            ["list-sessions"], ["session_name", "session_id"], check=False
        )
    }


def ordered_snapshot_sessions(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(
        copy.deepcopy(snapshot["sessions"]),
        key=lambda session: session.get("name", ""),
    )


@contextmanager
def preserve_tmux_socket():
    """Keep a snapshot socket override scoped to the restore operation."""
    global TMUX_SOCKET
    original_socket = TMUX_SOCKET
    try:
        yield
    finally:
        TMUX_SOCKET = original_socket


def restore_command(args: argparse.Namespace) -> int:
    global TMUX_SOCKET
    with restore_locked(), preserve_tmux_socket():
        with locked():
            snapshot = read_json(SNAPSHOT_PATH, {})
            if not isinstance(snapshot, dict) or not snapshot.get("sessions"):
                print("No saved tmux snapshot to restore.")
                return 0
            current_boot = boot_id()
        if not TMUX_SOCKET and snapshot.get("tmux_socket"):
            TMUX_SOCKET = snapshot["tmux_socket"]

        existing = existing_sessions()
        sessions = ordered_snapshot_sessions(snapshot)
        if not args.dry_run:
            # Periodic snapshots must not erase the input used for this boot.
            recovery_path = STATE_DIR / "recovery" / f"{current_boot or 'unknown'}.json"
            if not recovery_path.exists():
                atomic_write_json(recovery_path, snapshot)
        restored: list[str] = []
        skipped: list[str] = []
        try:
            for session in sessions:
                if session.get("name") in existing:
                    skipped.append(session["name"])
                    continue
                restore_session(session, args.dry_run)
                restored.append(session["name"])
        except Exception:
            if not args.dry_run:
                cleanup_failed_restore(sessions, existing)
            raise

        if not args.dry_run:
            with locked():
                atomic_write_json(RESTORE_MARKER_PATH, {
                    "boot_id": current_boot,
                    "restored_at": now_iso(),
                    "restored": restored,
                    "skipped_existing": skipped,
                })
        print(f"Restored {len(restored)} sessions; skipped {len(skipped)} existing sessions.")
    return 0


def wait_for_network(host: str, timeout: int = 300) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            return
        except OSError:
            time.sleep(5)


def codex_resume_prompt(goal_status: str | None, continue_turn: bool) -> str | None:
    if goal_status == "active":
        return None
    if goal_status in GOAL_PROMPT_STATUSES:
        # An explicit empty initial prompt suppresses the paused-goal dialog
        # without submitting a user turn. The stored goal remains unchanged.
        return ""
    return CONTINUE_PROMPT if continue_turn else None


def prepare_codex_update(executable: str, *, network_checked: bool = False) -> bool:
    """Attempt one unattended update per boot before any managed Codex resumes."""
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = STATE_DIR / "update-boot.json"
    current_boot = boot_id()
    with (STATE_DIR / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_json(marker, {})
        if current_boot and previous.get("boot_id") == current_boot:
            return previous.get("status") == 0
        # An idle pane can win the lock before the network comes up.
        # Its update result applies to every restored pane this boot.
        if not network_checked:
            wait_for_network("chatgpt.com", timeout=30)
        print("Checking for a Codex update before resuming the saved session...", flush=True)
        status = None
        try:
            with (STATE_DIR / "update.log").open("w") as output:
                process = subprocess.Popen(
                    [executable, "update"], stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT,
                    env={**os.environ, "CODEX_NON_INTERACTIVE": "1"},
                    start_new_session=True,
                )
                try:
                    status = process.wait(timeout=180)
                except subprocess.TimeoutExpired:
                    # Stop installer children too, before another pane resumes.
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        except OSError as error:
            print(f"Codex update failed: {error}", file=sys.stderr)
        atomic_write_json(marker, {
            "boot_id": current_boot, "attempted_at": now_iso(), "status": status,
        })
        if status != 0:
            print(f"Codex update did not finish successfully; resuming the installed version. See {STATE_DIR / 'update.log'}.", file=sys.stderr)
        return status == 0


def launch_command(args: argparse.Namespace) -> int:
    cwd = Path(restored_cwd(args.cwd))
    goal_status = args.goal_status
    try:
        saved_options = json.loads(getattr(args, "launch_options", "[]"))
    except (TypeError, json.JSONDecodeError):
        saved_options = []
    if not isinstance(saved_options, list) or not all(isinstance(item, str) for item in saved_options):
        saved_options = []
    launch_options = launch_options_from_arguments(args.agent, saved_options)
    if args.agent == "codex" and goal_status is None:
        goal_status = codex_goal_status(args.session_id)
    resumes_work = (
        args.continue_turn
        if args.agent != "codex"
        else goal_status == "active"
        or (args.continue_turn and goal_status not in GOAL_PROMPT_STATUSES)
    )
    record_managed_launcher(args.agent, args.session_id, str(cwd), resumes_work, launch_options)
    if resumes_work:
        hosts = {"codex": "chatgpt.com", "claude": "api.anthropic.com",
                 "grok": "grok.com", "agy": "antigravity.google"}
        wait_for_network(hosts[args.agent])

    executable = resolve_executable(
        {"codex": CODEX_EXE, "claude": CLAUDE_EXE, "grok": GROK_EXE, "agy": AGY_EXE}[args.agent]
    )
    display_name = AGENT_NAMES[args.agent]
    if (
        not executable or not Path(executable).is_absolute()
        or not Path(executable).is_file() or not os.access(executable, os.X_OK)
    ):
        print(f"{args.agent} executable not found; opening a shell instead", file=sys.stderr)
        return launch_shell(cwd)
    if args.agent == "codex":
        update_succeeded = prepare_codex_update(executable, network_checked=resumes_work)
        command = [executable]
        if not update_succeeded:
            command.extend(["-c", "check_for_update_on_startup=false"])
        command.extend(launch_options)
        if CODEX_PERMISSION_MODE == CODEX_PERMISSION_BYPASS and not any(option in launch_options for option in CODEX_BYPASS_FLAGS):
            command.append(CODEX_DEFAULT_BYPASS_FLAG)
        command.extend(["resume", args.session_id])
        prompt = codex_resume_prompt(goal_status, args.continue_turn)
    else:
        resume = "--conversation" if args.agent == "agy" else "--resume"
        command = [executable, *launch_options, resume, args.session_id]
        prompt = CONTINUE_PROMPT if args.continue_turn else None
        if prompt is not None and args.agent == "agy":
            command.append("--prompt-interactive")
        elif prompt is not None and args.agent == "grok":
            # Otherwise a prompt like "update" invokes the Grok subcommand.
            command.append("--")
    if prompt is not None:
        command.append(prompt)
    print(f"Resuming {display_name} session {args.session_id}", flush=True)
    try:
        result = subprocess.run(command, cwd=cwd)
    except OSError as error:
        print(f"could not launch {display_name} ({error}); opening a shell instead", file=sys.stderr)
        return launch_shell(cwd)
    print(
        f"{display_name} exited with status {result.returncode}; opening a login shell.",
        file=sys.stderr,
    )
    print(f"Resume this conversation with: {shlex.join(command)}", file=sys.stderr)
    return launch_shell(cwd)


def launch_shell(cwd: Path) -> int:
    shell = os.environ.get("SHELL") or "/bin/bash"
    os.chdir(cwd)
    os.execv(shell, [shell, "-l"])
    return 127


def status_command(_: argparse.Namespace) -> int:
    snapshot = read_json(SNAPSHOT_PATH, {})
    marker = read_json(RESTORE_MARKER_PATH, {})
    print(f"snapshot: {SNAPSHOT_PATH}")
    if isinstance(snapshot, dict) and snapshot.get("sessions") is not None:
        sessions = snapshot.get("sessions", [])
        all_panes = snapshot_panes(snapshot)
        panes = len(all_panes)
        counts = {
            agent: sum(1 for pane in all_panes if (pane.get(agent) or {}).get("session_id"))
            for agent in AGENTS
        }
        agent_counts = ", ".join(
            f"{count} {AGENT_NAMES[agent]} panes" for agent, count in counts.items()
            if count or agent in ("codex", "claude")
        )
        active_turns = sum(
            1 for pane in all_panes
            if any((pane.get(agent) or {}).get("was_running") for agent in AGENTS)
        )
        active_goals = sum(
            1 for pane in all_panes if (pane.get("codex") or {}).get("goal_status") == "active"
        )
        unresolved_panes = sum(
            1 for pane in all_panes
            if any((pane.get(agent) or {}).get("warning") for agent in AGENTS)
        )
        digest = hashlib.sha256(json.dumps(semantic_snapshot(snapshot), sort_keys=True).encode()).hexdigest()[:12]
        print(f"captured: {snapshot.get('captured_at')} ({snapshot.get('reason')})")
        print(
            f"contents: {len(sessions)} sessions, {panes} panes, "
            f"{agent_counts}, "
            f"{active_turns} active turns, {active_goals} active goals"
        )
        print(f"semantic hash: {digest}")
        if unresolved_panes:
            print(f"warning: {unresolved_panes} agent panes have no session ID and will not resume")
    else:
        print("captured: never")
    if marker:
        print(f"last restore boot: {marker.get('boot_id')} at {marker.get('restored_at')}")
    problems = codex_state_problems()
    for problem in problems:
        print(f"warning: {problem}")
    return 1 if problems else 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    sub = root.add_subparsers(dest="command", required=True)

    snapshot_parser = sub.add_parser("snapshot", help="Save the current tmux layout and agent conversations")
    snapshot_parser.add_argument("--reason", default="manual", help="Label stored with the snapshot (default: manual)")
    snapshot_parser.set_defaults(func=snapshot_command)

    hook_parser = sub.add_parser("hook", help="Record an agent hook event read from standard input")
    hook_parser.add_argument("--agent", choices=("codex", "claude"), default="codex",
                             help="Agent that sent the hook event (default: codex)")
    hook_parser.set_defaults(func=hook_command)

    configure_parser = sub.add_parser("configure-hooks", help="Install this script's Codex and Claude hook handlers")
    configure_parser.set_defaults(func=configure_hooks_command)

    remove_parser = sub.add_parser("remove-hooks", help="Remove hook handlers installed by configure-hooks")
    remove_parser.set_defaults(func=remove_hooks_command)

    restore_parser = sub.add_parser("restore", help="Recreate saved tmux sessions that are not already running")
    restore_parser.add_argument("--dry-run", action="store_true",
                                help="Show the sessions that would be restored without creating them")
    restore_parser.set_defaults(func=restore_command)

    launch_parser = sub.add_parser("launch", help="Resume a saved agent conversation in the current pane")
    launch_parser.add_argument("--agent", choices=AGENTS, default="codex", help="Agent to resume (default: codex)")
    launch_parser.add_argument("--session-id", required=True, help="Conversation ID to resume")
    launch_parser.add_argument("--cwd", required=True, help="Working directory for the resumed conversation")
    launch_parser.add_argument("--continue-turn", action="store_true",
                               help="Send the continue prompt after resuming an interrupted turn")
    launch_parser.add_argument("--goal-status", choices=sorted(GOAL_STATUSES),
                               help="Saved Codex goal status used when deciding whether to continue")
    launch_parser.add_argument("--launch-options", help="JSON list of saved command-line options to replay")
    launch_parser.set_defaults(func=launch_command)

    status_parser = sub.add_parser("status", help="Show the saved snapshot summary and Codex state warnings")
    status_parser.set_defaults(func=status_command)
    return root


if __name__ == "__main__":
    arguments = parser().parse_args()
    raise SystemExit(arguments.func(arguments))
