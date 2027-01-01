"""Tests for the parts of state.py that read files and settings. None of them need tmux."""

import argparse
import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("resume_state", Path(__file__).with_name("state.py"))
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)

EXAMPLES = Path(__file__).with_name("examples")
SNAPSHOT = json.loads((EXAMPLES / "snapshot.json").read_text())
CODEX_SESSION = EXAMPLES / "sessions" / "rollout-2026-09-01T09-58-00-0f1e2d3c-4b5a-4697-8877-665544332211.jsonl"
CODEX_ID = "0f1e2d3c-4b5a-4697-8877-665544332211"
CLAUDE_ID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"


def state_dir_with_snapshot(root: Path, snapshot: dict) -> dict:
    state_dir = root / "codex-tmux-resume"
    state.atomic_write_json(state_dir / "snapshot.json", snapshot)
    return {
        "STATE_DIR": state_dir,
        "SNAPSHOT_PATH": state_dir / "snapshot.json",
        "RESTORE_MARKER_PATH": state_dir / "restored-boot.json",
        "LOCK_PATH": state_dir / "state.lock",
        "RESTORE_LOCK_PATH": state_dir / "restore.lock",
    }


def captured(function, *args) -> str:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        function(*args)
    return buffer.getvalue()


class TmuxCommandTests(unittest.TestCase):
    def test_read_only_query_does_not_create_socket_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocked = root / "not-a-directory"
            blocked.write_text("synthetic file")
            for parent in (root / "missing", blocked):
                with self.subTest(parent=parent.name), patch.object(
                    state, "TMUX_SOCKET", str(parent / "socket")
                ), patch.object(state.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 1, stdout="", stderr="no server running"
                )) as run:
                    self.assertEqual(state.existing_sessions(), {})
                    self.assertEqual(run.call_args.args[0][:3], [
                        state.TMUX_EXE, "-S", str(parent / "socket")
                    ])
            self.assertFalse((root / "missing").exists())
            self.assertEqual(blocked.read_text(), "synthetic file")

    def test_real_restore_creates_socket_parent_before_new_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "socket-parent"
            session = {"name": "work", "windows": [{"index": 0, "panes": [{"path": str(root)}]}]}

            def fake_run(command, **kwargs):
                if command[3] == "new-session":
                    self.assertTrue(parent.is_dir())
                    return subprocess.CompletedProcess(
                        command, 0, stdout="$1\x1f@1\x1f%1\x1f0", stderr=""
                    )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with patch.object(state, "TMUX_SOCKET", str(parent / "socket")), patch.object(
                state.subprocess, "run", side_effect=fake_run
            ) as run:
                captured(state.restore_session, session, False)
            self.assertTrue(parent.is_dir())
            self.assertEqual(run.call_args_list[0].args[0][3], "new-session")

    def test_timeout_and_missing_binary_respect_check(self):
        for error in (FileNotFoundError("tmux"), subprocess.TimeoutExpired("tmux", 15)):
            with self.subTest(error=error), patch.object(state, "ensure_tmux_socket_parent"), patch.object(
                state.subprocess, "run", side_effect=error
            ) as run:
                result = state.tmux(["list-sessions"], check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("tmux", result.stderr)
                self.assertEqual(run.call_args.kwargs["timeout"], 15)
                with self.assertRaises(type(error)):
                    state.tmux(["list-sessions"], check=True)

    def test_unanswered_tmux_keeps_the_previous_snapshot(self):
        topology = subprocess.CompletedProcess([], 0, stdout="\x1f".join(
            ["/tmp/tmux", "1", "$0", "work", "", "@0", "0", "main", "1", "0", "layout",
             "%0", "1", "0", "/tmp", "1", "claude", ""]
        ), stderr="")
        for error in (FileNotFoundError("tmux"), subprocess.TimeoutExpired("tmux", 15)):
            for answers in ([error], [topology, error]):
                with self.subTest(error=error, answers=len(answers)), tempfile.TemporaryDirectory() as directory:
                    saved = Path(directory) / "snapshot.json"
                    saved.write_text('{"sessions": [{"name": "work"}]}')
                    before = saved.read_text()
                    with patch.object(state, "SNAPSHOT_PATH", saved), \
                         patch.object(state, "locked", contextlib.nullcontext), \
                         patch.object(state, "ensure_tmux_socket_parent"), \
                         patch.object(state, "load_hook_state", return_value={}), \
                         patch.object(state, "agent_metadata",
                                      side_effect=lambda *_: state.pane_screen_is_busy("%0")), \
                         patch.object(state.subprocess, "run", side_effect=answers):
                        captured(state.snapshot_command, argparse.Namespace(reason="periodic"))
                    self.assertEqual(saved.read_text(), before)

    def test_restore_stops_when_tmux_does_not_list_its_sessions(self):
        with patch.object(state, "ensure_tmux_socket_parent"), patch.object(
            state.subprocess, "run", side_effect=subprocess.TimeoutExpired("tmux", 15)
        ), self.assertRaises(state.TmuxUnavailableError):
            state.existing_sessions()


class SessionFileTests(unittest.TestCase):
    def test_codex_session_id_comes_from_the_session_meta_line(self):
        self.assertEqual(state.codex_session_id_from_file(CODEX_SESSION), CODEX_ID)

    def test_codex_session_file_must_be_an_interactive_cli_session(self):
        with tempfile.TemporaryDirectory() as directory:
            sessions = Path(directory) / "sessions"
            sessions.mkdir()
            meta = json.loads(CODEX_SESSION.read_text().splitlines()[0])
            cases = {
                "exec.jsonl": {**meta, "payload": {**meta["payload"], "source": "exec"}},
                "vscode.jsonl": {**meta, "payload": {**meta["payload"], "originator": "codex_vscode"}},
                "no-id.jsonl": {**meta, "payload": {**meta["payload"], "id": "not-a-uuid"}},
                "not-meta.jsonl": {**meta, "type": "event_msg"},
                "list.jsonl": [1, 2],
            }
            for name, first_line in cases.items():
                path = sessions / name
                path.write_text(json.dumps(first_line) + "\n")
                self.assertIsNone(state.codex_session_id_from_file(path), name)
            (sessions / "broken.jsonl").write_text("{not json\n")
            self.assertIsNone(state.codex_session_id_from_file(sessions / "broken.jsonl"))
            (sessions / "empty.jsonl").write_text("")
            self.assertIsNone(state.codex_session_id_from_file(sessions / "empty.jsonl"))
            outside = Path(directory) / "elsewhere.jsonl"
            outside.write_text(CODEX_SESSION.read_text())
            self.assertIsNone(state.codex_session_id_from_file(outside))

    def test_claude_session_id_comes_from_the_transcript_name(self):
        good = Path("/home/demo/.claude/projects/-home-demo-project-b") / f"{CLAUDE_ID}.jsonl"
        self.assertEqual(state.claude_session_id_from_path(good), CLAUDE_ID)
        self.assertIsNone(state.claude_session_id_from_path(Path("/home/demo/.claude/todos") / f"{CLAUDE_ID}.jsonl"))
        self.assertIsNone(state.claude_session_id_from_path(Path("/home/demo/.claude/projects/x/notes.jsonl")))
        self.assertIsNone(state.claude_session_id_from_path(Path("/home/demo/.claude/projects/x") / f"{CLAUDE_ID}.json"))

    def test_session_id_from_arguments(self):
        cases = [
            (["claude", "--resume", CLAUDE_ID], CLAUDE_ID),
            (["claude", f"--resume={CLAUDE_ID}"], CLAUDE_ID),
            (["claude", "-r", CLAUDE_ID], CLAUDE_ID),
            (["claude", f"-r={CLAUDE_ID}"], CLAUDE_ID),
            (["codex", "--session-id", CODEX_ID], CODEX_ID),
            (["codex", f"--session-id={CODEX_ID}"], CODEX_ID),
            (["claude", "-r", "latest"], None),
            (["claude", "--resume="], None),
            (["claude", "--resume", f"{CLAUDE_ID}-cafe"], None),
            (["claude", "--resume", "12345678-" + "-" * 27], None),
            (["--resume", CLAUDE_ID], None),
            (["claude", "--", "--resume", CLAUDE_ID], None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            process = Path(directory)
            for arguments, expected in cases:
                with self.subTest(arguments=arguments):
                    (process / "cmdline").write_bytes(("\0".join(arguments) + "\0").encode())
                    self.assertEqual(state.session_id_from_arguments(process), expected)


class SnapshotTests(unittest.TestCase):
    def test_restore_uses_pane_index_without_mutating_snapshot(self):
        panes = [{"index": 2}, {"index": 0}, {"index": 1}]
        ordered = state.sorted_panes({"panes": panes})
        self.assertEqual([p["index"] for p in ordered], [0, 1, 2])
        self.assertEqual(panes[0]["index"], 2)
        self.assertEqual(state.sorted_panes({}), [])

    def test_restore_creates_and_selects_panes_in_index_order(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(Path(directory) / name) for name in ("zero", "one", "two")]
            for path in paths:
                Path(path).mkdir()

            def window(index):
                panes = [
                    {"index": pane, "path": paths[pane], "active": pane == 1}
                    for pane in (2, 0, 1)
                ]
                if index == 0:
                    for pane in panes:
                        pane["pane_id"] = f"%{pane['index']}"
                return {"index": index, "panes": panes}

            commands = []
            new_ids = iter(f"%{number}" for number in range(100, 106))

            def fake_tmux(args, check=True):
                commands.append(args)
                output = ""
                if args[0] == "new-session":
                    output = "\x1f".join(("$1", "@1", next(new_ids), "0"))
                elif args[0] in ("new-window", "split-window"):
                    output = next(new_ids)
                elif args[0] == "list-panes":
                    # tmux places split panes in another order than it created them.
                    output = "%101\x1f0\n%105\x1f1\n%104\x1f2\n"
                return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

            with patch.object(state, "tmux", fake_tmux):
                captured(state.restore_session, {"name": "work", "windows": [window(0), window(1)]}, False)

        zero, one, two = paths
        created = [args[args.index("-c") + 1] for args in commands if "-c" in args]
        self.assertEqual(created, [zero, zero, one, two, one, two])
        selected = [args[-1] for args in commands if args[0] == "select-pane"]
        self.assertEqual(selected, ["%102", "%104"])

    def status_output(self, directory: str, **paths) -> str:
        """Run the status command without reading the real Codex directory."""
        codex_home = Path(directory) / "codex"
        codex = {
            "CODEX_HOME": codex_home,
            "CODEX_STATE_DB_PATH": codex_home / "state_5.sqlite",
            "GOALS_DB_PATH": codex_home / "goals_1.sqlite",
        }
        with patch.multiple(state, **codex, **paths), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(state.status_command(argparse.Namespace()), 0)
        return output.getvalue()

    def test_status_summarizes_the_example_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.status_output(directory, **state_dir_with_snapshot(Path(directory), SNAPSHOT))
        self.assertIn("contents: 2 sessions, 4 panes, 1 Codex panes, 1 Claude panes, 1 active turns, 0 active goals", output)
        self.assertIn("captured: 2026-09-01T10:00:00+00:00 (periodic)", output)

    def test_status_without_a_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = self.status_output(
                directory, SNAPSHOT_PATH=root / "missing.json", RESTORE_MARKER_PATH=root / "missing2.json"
            )
        self.assertIn("captured: never", output)

    def test_dry_run_lists_sessions_and_never_calls_tmux(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = state_dir_with_snapshot(Path(directory), SNAPSHOT)
            with patch.multiple(state, **paths), \
                 patch.object(state, "existing_sessions", return_value={"notes": "$1"}), \
                 patch.object(state, "tmux", side_effect=AssertionError("tmux must not run in a dry run")):
                output = captured(state.restore_command, argparse.Namespace(dry_run=True))
            self.assertFalse((paths["STATE_DIR"] / "recovery").exists())
            self.assertFalse(paths["RESTORE_MARKER_PATH"].exists())
        self.assertIn("restore tmux session 'work' (2 windows)", output)
        self.assertNotIn("'notes'", output)
        self.assertIn("Restored 1 sessions; skipped 1 existing sessions.", output)

    def test_dry_run_does_not_create_saved_socket_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "socket-parent"
            socket = str(parent / "socket")
            snapshot = {**SNAPSHOT, "tmux_socket": socket}
            paths = state_dir_with_snapshot(root, snapshot)
            with patch.multiple(state, TMUX_SOCKET=None, **paths), patch.object(
                state.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 1, stdout="", stderr="no server running"
                )
            ) as run:
                output = captured(state.restore_command, argparse.Namespace(dry_run=True))
                self.assertIsNone(state.TMUX_SOCKET)
            self.assertIn("Restored 2 sessions; skipped 0 existing sessions.", output)
            self.assertFalse(parent.exists())
            self.assertFalse(paths["RESTORE_MARKER_PATH"].exists())
            self.assertFalse((paths["STATE_DIR"] / "recovery").exists())
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:4], [state.TMUX_EXE, "-S", socket, "list-sessions"])

    def test_restore_keeps_explicit_socket_and_restores_original_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            saved = str(root / "saved" / "socket")
            explicit = str(root / "explicit" / "socket")
            paths = state_dir_with_snapshot(root, {**SNAPSHOT, "tmux_socket": saved})
            for configured, expected in ((None, saved), (explicit, explicit)):
                with self.subTest(configured=configured), patch.multiple(
                    state, TMUX_SOCKET=configured, **paths
                ), patch.object(state.subprocess, "run", side_effect=subprocess.TimeoutExpired("tmux", 15)) as run:
                    with self.assertRaises(state.TmuxUnavailableError):
                        captured(state.restore_command, argparse.Namespace(dry_run=True))
                    self.assertEqual(state.TMUX_SOCKET, configured)
                    self.assertEqual(run.call_args.args[0][:4], [
                        state.TMUX_EXE, "-S", expected, "list-sessions"
                    ])

    def test_malformed_snapshot_is_treated_as_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{oops")
            self.assertEqual(state.read_json(path, {}), {})
            with patch.multiple(state, SNAPSHOT_PATH=path, STATE_DIR=Path(directory),
                                LOCK_PATH=Path(directory) / "a.lock", RESTORE_LOCK_PATH=Path(directory) / "b.lock"):
                output = captured(state.restore_command, argparse.Namespace(dry_run=True))
        self.assertIn("No saved tmux snapshot to restore.", output)

    def test_pane_launch_command_for_example_panes(self):
        codex_pane, claude_pane = SNAPSHOT["sessions"][1]["windows"][0]["panes"]
        shell_pane = SNAPSHOT["sessions"][0]["windows"][0]["panes"][0]
        with patch.object(state, "AUTO_CONTINUE", "never"):
            codex_command = state.pane_launch_command(codex_pane)
            claude_command = state.pane_launch_command(claude_pane)
        self.assertIn(f"launch --agent codex --session-id {CODEX_ID} --cwd /home/demo/project-a", codex_command)
        self.assertNotIn("--continue-turn", codex_command)
        self.assertIn(f"launch --agent claude --session-id {CLAUDE_ID} --cwd /home/demo/project-b", claude_command)
        self.assertIsNone(state.pane_launch_command(shell_pane))

    def test_layout_pane_ids_follow_the_saved_layout_string(self):
        layout = SNAPSHOT["sessions"][1]["windows"][0]["layout"]
        self.assertEqual(state.layout_pane_ids(layout), ["%1", "%2"])
        self.assertEqual(state.layout_pane_ids("9a1b,200x50,0,0,4"), ["%4"])
        self.assertEqual(state.layout_pane_ids("garbage"), [])

    def test_parse_rows_keeps_only_complete_rows(self):
        output = "a\x1fb\nc\nd\x1fe\n"
        self.assertEqual(state.parse_rows(output, ["x", "y"], "\x1f"), [{"x": "a", "y": "b"}, {"x": "d", "y": "e"}])


class HookConfigurationTests(unittest.TestCase):
    def test_configure_hooks_keeps_foreign_handlers_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "settings.json"
            settings.write_text(json.dumps({
                "model": "example",
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}]},
            }))
            self.assertTrue(state.configure_agent_hooks(settings, "claude"))
            document = json.loads(settings.read_text())
            self.assertEqual(document["model"], "example")
            stop_commands = [hook["command"] for group in document["hooks"]["Stop"] for hook in group["hooks"]]
            self.assertEqual(stop_commands[0], "notify-send done")
            self.assertIn("CODEX_TMUX_RESUME_HOOK=1", stop_commands[1])
            self.assertIn("hook --agent claude", stop_commands[1])
            self.assertEqual(document["hooks"]["SessionStart"][0]["matcher"], "startup|resume|clear|compact")
            self.assertIn("UserPromptSubmit", document["hooks"])
            self.assertIn("hook --agent claude", document["hooks"]["SubagentStop"][0]["hooks"][0]["command"])
            self.assertFalse(state.configure_agent_hooks(settings, "claude"))
            self.assertEqual(json.loads(settings.read_text()), document)

    def test_remove_managed_handlers_leaves_the_rest(self):
        document = {"hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "notify-send done"},
                                {"type": "command", "command": "CODEX_TMUX_RESUME_HOOK=1 python3 state.py hook --agent codex"}]}],
            "SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "CODEX_TMUX_RESUME_HOOK=1 x"}]}],
        }}
        self.assertTrue(state.remove_managed_handlers(document))
        self.assertEqual(document, {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}]}})
        self.assertFalse(state.remove_managed_handlers(document))

    def test_remove_hooks_command_undoes_configure_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            codex_hooks = Path(directory) / "hooks.json"
            claude_settings = Path(directory) / "settings.json"
            claude_settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "keep"}]}]}}))
            with patch.multiple(state, CODEX_HOOKS_PATH=codex_hooks, CLAUDE_SETTINGS_PATH=claude_settings):
                state.configure_hooks_command(argparse.Namespace())
                self.assertIn("SessionStart", json.loads(codex_hooks.read_text())["hooks"])
                output = captured(state.remove_hooks_command, argparse.Namespace())
                self.assertIn("Removed Codex hooks", output)
                self.assertEqual(json.loads(codex_hooks.read_text()), {"hooks": {}})
                self.assertEqual(json.loads(claude_settings.read_text()),
                                 {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "keep"}]}]}})
                output = captured(state.remove_hooks_command, argparse.Namespace())
                self.assertIn("No Codex hooks to remove", output)
                self.assertIn("No Claude hooks to remove", output)

    def test_malformed_settings_are_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "settings.json"
            settings.write_text("[]")
            with self.assertRaises(SystemExit):
                state.configure_agent_hooks(settings, "codex")
            self.assertEqual(settings.read_text(), "[]")

    def test_malformed_hooks_are_rejected_without_replacement(self):
        malformed_hooks = (None, [], {"Stop": {}})
        with tempfile.TemporaryDirectory() as directory:
            for hooks in malformed_hooks:
                settings = Path(directory) / f"settings-{len(str(hooks))}.json"
                original = json.dumps({"hooks": hooks})
                settings.write_text(original)
                with self.assertRaises(SystemExit) as error:
                    state.configure_agent_hooks(settings, "codex")
                self.assertIn(str(settings), str(error.exception))
                self.assertEqual(settings.read_text(), original)


if __name__ == "__main__":
    unittest.main()
