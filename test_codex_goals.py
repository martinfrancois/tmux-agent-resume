"""Tests for Codex goal-aware resume behavior."""

import argparse
import importlib.util
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("resume_state", Path(__file__).with_name("state.py"))
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


SESSION_ID = "12345678-1234-4234-9234-123456789abc"
EXECUTABLE = sys.executable
GOAL_STATUSES = (
    "active", "paused", "blocked", "usage_limited", "budget_limited", "complete",
)
PROMPT_STATUSES = ("paused", "blocked", "usage_limited")


class CodexGoalStatusTests(unittest.TestCase):
    def test_known_statuses_are_returned_and_other_values_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "goals_1.sqlite"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE thread_goals (thread_id TEXT, status TEXT)")
                connection.executemany(
                    "INSERT INTO thread_goals VALUES (?, ?)",
                    [(status, status) for status in GOAL_STATUSES] + [("unknown", "future_status")],
                )
            with patch.object(state, "GOALS_DB_PATH", database):
                for status in GOAL_STATUSES:
                    with self.subTest(status=status):
                        self.assertEqual(state.codex_goal_status(status), status)
                self.assertIsNone(state.codex_goal_status("unknown"))
                self.assertIsNone(state.codex_goal_status("not-recorded"))

    def test_missing_database_is_none(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(state, "GOALS_DB_PATH", Path(directory) / "goals_1.sqlite"):
                self.assertIsNone(state.codex_goal_status(SESSION_ID))

    def test_sqlite_errors_are_none(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            malformed = root / "malformed.sqlite"
            malformed.write_text("not a sqlite database")
            missing_table = root / "missing-table.sqlite"
            with sqlite3.connect(missing_table):
                pass
            for database in (malformed, missing_table):
                with self.subTest(database=database.name), patch.object(state, "GOALS_DB_PATH", database):
                    self.assertIsNone(state.codex_goal_status(SESSION_ID))


class CodexResumePromptTests(unittest.TestCase):
    def test_prompt_depends_on_goal_status_and_continue_turn(self):
        cases = [
            ("active", False, None),
            ("active", True, None),
            ("paused", False, ""),
            ("paused", True, ""),
            ("blocked", False, ""),
            ("blocked", True, ""),
            ("usage_limited", False, ""),
            ("usage_limited", True, ""),
            ("budget_limited", False, None),
            ("budget_limited", True, "continue"),
            ("complete", False, None),
            ("complete", True, "continue"),
            (None, False, None),
            (None, True, "continue"),
        ]
        with patch.object(state, "CONTINUE_PROMPT", "continue"):
            for goal_status, continue_turn, expected in cases:
                with self.subTest(goal_status=goal_status, continue_turn=continue_turn):
                    self.assertEqual(
                        state.codex_resume_prompt(goal_status, continue_turn),
                        expected,
                    )

    def test_prompt_statuses_suppress_the_continuation_prompt(self):
        for status in PROMPT_STATUSES:
            with self.subTest(status=status):
                self.assertEqual(state.codex_resume_prompt(status, True), "")


class CodexLaunchGoalTests(unittest.TestCase):
    def test_launch_passes_the_goal_prompt_and_records_whether_work_resumes(self):
        cases = [
            ("active", False, True, None),
            ("active", True, True, None),
            ("paused", False, False, ""),
            ("paused", True, False, ""),
            ("blocked", False, False, ""),
            ("blocked", True, False, ""),
            ("usage_limited", False, False, ""),
            ("usage_limited", True, False, ""),
            ("budget_limited", False, False, None),
            ("budget_limited", True, True, "continue"),
            ("complete", False, False, None),
            ("complete", True, True, "continue"),
            (None, False, False, None),
            (None, True, True, "continue"),
        ]
        for goal_status, continue_turn, resumes_work, prompt in cases:
            with self.subTest(goal_status=goal_status, continue_turn=continue_turn):
                with tempfile.TemporaryDirectory() as directory:
                    args = argparse.Namespace(
                        agent="codex",
                        session_id=SESSION_ID,
                        cwd=directory,
                        goal_status=None,
                        continue_turn=continue_turn,
                    )
                    with patch.object(state, "AUTO_CONTINUE", state.AUTO_CONTINUE_NEVER), \
                         patch.object(state, "CODEX_PERMISSION_MODE", state.CODEX_PERMISSION_INHERIT), \
                         patch.object(state, "CODEX_EXE", EXECUTABLE), \
                         patch.object(state, "CONTINUE_PROMPT", "continue"), \
                         patch.object(state, "codex_goal_status", return_value=goal_status) as lookup, \
                         patch.object(state, "prepare_codex_update", return_value=True) as update, \
                         patch.object(state, "record_managed_launcher") as record, \
                         patch.object(state, "wait_for_network") as wait, \
                         patch.object(state, "launch_shell", return_value=0), \
                         patch.object(
                             state.subprocess,
                             "run",
                             return_value=subprocess.CompletedProcess([], 0),
                         ) as run:
                        self.assertEqual(state.launch_command(args), 0)

                        lookup.assert_called_once_with(SESSION_ID)
                        update.assert_called_once_with(EXECUTABLE, network_checked=resumes_work)
                        record.assert_called_once_with(
                            "codex", SESSION_ID, directory, resumes_work, [],
                        )
                        if resumes_work:
                            wait.assert_called_once_with("chatgpt.com")
                        else:
                            wait.assert_not_called()

                        command = run.call_args.args[0]
                        expected = [EXECUTABLE, "resume", SESSION_ID]
                        if prompt is not None:
                            expected.append(prompt)
                        self.assertEqual(command, expected)


if __name__ == "__main__":
    unittest.main()
