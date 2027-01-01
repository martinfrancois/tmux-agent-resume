# tmux-agent-resume

Restore tmux layouts and saved Codex, Claude Code, Grok Build and Antigravity
CLI conversations after a Linux reboot. A systemd user service restores the
saved panes. A timer refreshes the snapshot every five minutes.

The repository contains the installed script, its regression tests, an
invented example snapshot, and systemd unit templates. Installation paths and
service names remain `codex-tmux-resume` for compatibility.

See the [setup runbook](docs/setup.md) to install and uninstall it and the
[Codex update notes](docs/codex-updates.md) for failure handling.

## Resume behavior

The script restores missing tmux sessions and skips sessions that already
exist. It reopens saved conversations by ID. It continues interrupted turns
only when `CODEX_TMUX_RESUME_AUTO_CONTINUE` is `interrupted`.
A Claude conversation also counts as interrupted when its turn had ended but
its background agents were still working: Claude ends the turn while it waits
for them, and a reboot ends them, so nothing would report back.
Codex goal handling preserves the distinction between active, paused, and
blocked goals.

Snapshots retain supported launch options from the process that owns each
conversation. For Codex, the script saves model and profile selections, the
`model_provider` override, feature toggles, and the approval bypass flag. Each
value may follow its option as the next argument or after `=`, as in
`--model X` and `--model=X`. The short options `-m`, `-p` and `-c` also accept
an attached value, as in `-mX`. For Claude, it saves `--model` in split or
inline form, `--permission-mode`, and `--dangerously-skip-permissions`. It
omits prompts, tokens, and other configuration arguments.

For Grok and Antigravity, the snapshot checks the session lock held by the
foreground client in each pane. This works when several panes share a working
directory. If the client holds no session lock or several different ones, the
pane reopens at a shell. The script never chooses the most recent chat in a
directory. Start a conversation before testing a new Antigravity pane.

Both clients keep explicit model, effort, sandbox and permission options.
Grok also keeps `--no-plan`, `--no-memory`, `--no-subagents` and
`--disable-web-search`. Changes made inside either UI are outside the
saved command line. The script omits prompts, custom rules and settings.
Only the selected client's own flags apply, including Grok's `--always-approve`
and Antigravity's `--dangerously-skip-permissions`.

Claude hooks also record the permission mode reported at prompt submission
and turn completion. That mode overrides the original launch options for the
same conversation, including a switch out of bypass mode. Without a recorded
mode, the snapshot uses the conversation's process options. When only hooks
identify a fresh conversation, it reads options from the single foreground
Claude process in that pane. An ambiguous process match supplies no options.
This works with direct commands, aliases, and wrappers; no alias name is
required. It never adds bypass merely because another pane uses it.

Before managed Codex instances launch, the script attempts one unattended
`codex update` per boot. A shared lock makes other panes wait for that attempt.
If updating fails or times out, restoration proceeds with the installed
executable. That failure path suppresses the startup update prompt so the
fallback does not block on "Update now / Skip".

After a successful update check, Codex launches with the saved options and can
use its shared app-server daemon. If the update fails, the prompt-suppression
override makes that boot's managed launches use embedded mode.

Codex replays a saved bypass flag when present. Without one, `inherit` uses
Codex's own approval and sandbox settings, and `bypass` adds the bypass flag.

Codex panes may share the app-server daemon. When the TUI process does not own
its transcript, the snapshot can read the thread ID from the pane's terminal
title. Set `tui.terminal_title` as shown in the [setup runbook](docs/setup.md)
to identify unnamed threads and threads with the same name. Codex can shorten
the ID in the title, so the script checks the prefix against the state database.
The older `<thread name> | codex` layout still works for unique names.
An absent or ambiguous match leaves the pane unrestored.

For such a pane, the snapshot does not fall back to the session ID that Codex
hooks recorded. Hooks can run inside the shared daemon, which files them under
the pane that started the daemon, so that ID may belong to another pane. Only a
pane where the managed launcher still runs uses its cached session ID.
The snapshot verifies the launcher's PID, process start time, command and pane
ancestry, so interpreter names such as `pypy3` work without trusting unrelated
Python processes. Older hook entries without process identity are not used for
a waiting launcher; newly started managed launchers record that identity.

## Configuration

All settings are environment variables. The unit templates set the standard
path and binary defaults. Optional overrides can be added to the installed
user service. `state.py launch` passes the settings on into the restored panes.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CODEX_TMUX_RESUME_CODEX_PERMISSION_MODE` | `inherit` | Saved bypass flags replay in either mode. Without one, `inherit` uses Codex's config and `bypass` adds `--dangerously-bypass-approvals-and-sandbox`. |
| `CODEX_TMUX_RESUME_AUTO_CONTINUE` | `never` | `never` reopens conversations and waits for you. `interrupted` also sends the prompt below to conversations that were mid-turn at snapshot time, and to Claude conversations whose background agents were working then. |
| `CODEX_TMUX_RESUME_PROMPT` | `continue` | The prompt sent when `AUTO_CONTINUE` is `interrupted`. |
| `CODEX_TMUX_RESUME_CODEX_BIN`, `CODEX_TMUX_RESUME_CLAUDE_BIN`, `CODEX_TMUX_RESUME_GROK_BIN`, `CODEX_TMUX_RESUME_AGY_BIN`, `CODEX_TMUX_RESUME_TMUX_BIN` | found on `PATH` | Executables to use. Bare names are resolved on `PATH`; paths may start with `~`. |
| `CODEX_TMUX_RESUME_TMUX_SOCKET` | tmux default | Socket path passed to `tmux -S`. |
| `GROK_HOME` | `~/.grok` | Grok Build data directory. Use the same setting in the shell and both user services. |
| `CODEX_HOME`, `CLAUDE_CONFIG_DIR` | `~/.codex`, `~/.claude` | Where the agents keep hooks, sessions and transcripts. |
| `XDG_CONFIG_HOME` | `~/.config` | Configuration directory forwarded into restored panes. |
| `XDG_STATE_HOME` | `~/.local/state` | Parent of the `codex-tmux-resume` state directory. |
| `XDG_RUNTIME_DIR` | `/run/user/<uid>` | Parent of the `codex-tmux-resume` hook-state directory. If it isn't writable, hook records go to the state directory instead. Forwarded into restored panes only when non-blank. |

Directory variables use their defaults when unset or blank; an explicit leading
`~` expands to the user's home directory.

Both `bypass` and `interrupted` mean an agent acts after a reboot without
anyone at the keyboard. Turn them on only on a machine and user account where
that is acceptable, by editing
`~/.config/systemd/user/codex-tmux-resume.service` and running
`systemctl --user daemon-reload`. A Codex conversation with an active goal
continues on its own once Codex reopens it, whatever `AUTO_CONTINUE` says.

The script reads both settings when it starts. An unknown value makes every
`state.py` command exit with a message naming the allowed values: the restore
and the launcher, but also the snapshot timer and the agent hooks.

## Example

`examples/snapshot.json` is an invented snapshot with two tmux sessions, one
Codex pane and one Claude Code pane. Read it through the script without
touching your own state:

```sh
XDG_STATE_HOME="$(mktemp -d)"
export XDG_STATE_HOME
export CODEX_HOME="$XDG_STATE_HOME/codex"
install -D -m 600 examples/snapshot.json "$XDG_STATE_HOME/codex-tmux-resume/snapshot.json"
python3 state.py status
```

Expected output, except for the first line:

```
snapshot: /tmp/tmp.XXXXXXXXXX/codex-tmux-resume/snapshot.json
captured: 2026-09-01T10:00:00+00:00 (periodic)
contents: 2 sessions, 4 panes, 1 Codex panes, 1 Claude panes, 1 active turns, 0 active goals
semantic hash: 3af2c0e8710f
```

With tmux installed, `python3 state.py restore --dry-run` in the same shell
prints `restore tmux session 'notes' (1 windows)` and
`restore tmux session 'work' (2 windows)` for each of the two that does not
already exist, and creates no session.

## Agent interfaces the script depends on

The script has no version check. It was written against the interfaces below,
read from `state.py`, and breaks when an agent changes one of them. The
command-line flags were checked against the help output of codex-cli 0.155.1
and Claude Code 2.1.314.

Codex CLI:

- `codex resume <uuid> [prompt]`, `codex update`, `-c check_for_update_on_startup=false`, `--dangerously-bypass-approvals-and-sandbox`, and `CODEX_NON_INTERACTIVE=1` for the unattended update.
- `$CODEX_HOME/hooks.json` with `SessionStart`, `UserPromptSubmit` and `Stop` handlers in the same shape as Claude Code's, and a `session_id` field in each event.
- Session files under `$CODEX_HOME/sessions/` whose first line is a `session_meta` record with `payload.id`, `payload.originator` in `codex-tui` or `codex_cli_rs`, and `payload.source` equal to `cli` or `vscode`.
- `$CODEX_HOME/state_5.sqlite` with thread IDs, names, and rollout paths for title matching. Issue [#4](https://github.com/martinfrancois/tmux-agent-resume/issues/4) tracks replacing this internal lookup.
- `$CODEX_HOME/goals_1.sqlite` with a `thread_goals(thread_id, status)` table for goal-aware resumes.
- The text `esc to interrupt` on screen while a turn runs, used only for panes without hook records.

Claude Code:

- `claude --resume <uuid> [prompt]`, and `--resume`, `-r` or `--session-id` on the command line of a running process.
- `$CLAUDE_CONFIG_DIR/settings.json` hooks for `SessionStart` (matcher `startup|resume|clear|compact`), `UserPromptSubmit`, `Stop` and `SubagentStop`. The two stop handlers record whether [`background_tasks`](https://code.claude.com/docs/en/hooks#stop-input) lists a running or pending subagent, workflow or teammate.
- The [`permission_mode` hook field](https://code.claude.com/docs/en/hooks#common-input-fields), when present. Accepted values are `default`, `manual`, `plan`, `acceptEdits`, `auto`, `dontAsk`, and `bypassPermissions`.
- Transcripts under `$CLAUDE_CONFIG_DIR/projects/` named `<uuid>.jsonl`.
- Agent transcripts named `agent-*.jsonl` in the `<uuid>/subagents/` directory next to a conversation's transcript, or in `<uuid>/subagents/workflows/<run>/` for agents that a workflow started. The script uses their modification times when no hook task list is available.

Grok Build 2.0.15 and Antigravity CLI 1.5.30:

- Grok holds `$GROK_HOME/agent-host/session-leases/<uuid>.lock` and resumes with `grok --resume <uuid> [-- <prompt>]`.
- Antigravity holds `~/.gemini/antigravity-cli/presence/<uuid>.lock` and resumes with `agy --conversation <uuid> [--prompt-interactive <prompt>]`.
- The snapshot checks the last nonblank screen line for Grok's `Ctrl+c:cancel` or Antigravity's `esc to cancel`. If the shortcut is hidden, the script reopens the chat without a continuation prompt.

## Limitations

- Grouped tmux sessions and linked windows stop the snapshot with an error.
- A session that exists at restore time is skipped as a whole, even if some of its panes are back at a shell. Resume those by hand with the printed command.
- Layouts are restored by pane count and position. A window whose pane sizes fall below tmux's minimum keeps the tiled layout.
- Busy detection for Codex and Claude conversations without hook records reads the last 20 screen lines, so a conversation that hides that text is treated as idle.
- Without a Claude hook task list, an agent whose transcript changed in the previous 15 minutes counts as working. This can continue a conversation whose agent already finished or miss an agent that stayed quiet for longer. Background shell commands alone do not trigger continuation.
- Claude mode changes made inside the UI are recorded on the next prompt submission or turn completion. A change followed immediately by a reboot has no hook record. Old snapshots that already lost the bypass setting cannot reconstruct it.
- The Codex update step is a single attempt per boot. A stuck installer is killed after 180 seconds.

## Tests

```sh
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest
```

The tests use temporary files, fake executables, and the files under
`examples/`. They exercise update and resume behavior without starting tmux,
opening real conversations, or updating Codex.

## License

MIT, see [LICENSE](LICENSE).
