---
name: cc-codex-switch
description: Move a conversation between Claude Code and Codex and resume it in the other CLI. Use for switching or handing off an existing session between these engines, or listing their recent sessions.
---

# Claude Code ⇄ Codex session handoff

Use `scripts/agent_switch.py` relative to this skill directory. Resolve its actual installed path before running commands; the two CLIs need not share a skill directory.

Conversion creates a new native session. The source is preserved and the two sessions proceed independently.

## Switch the current session

1. Run `python3 <skill-dir>/scripts/agent_switch.py switch --launch tmux` when tmux is available. Otherwise omit `--launch tmux` and return the printed manual resume command.
2. After a short startup wait, inspect `tmux capture-pane -p -t '=<session-name>:' -S -40`. Confirm that the old conversation and closing migration marker appear. A running process alone does not prove restoration. If an update prompt blocks startup, follow its displayed options to skip this invocation; do not upgrade or change persistent preferences without authorization. Do not send a new prompt in the destination session on the user's behalf.
3. Return the new session ID, tmux attach command, complete resume command, and the printed history retention statistics. Report authentication or startup failures separately from restored history.

The launcher detects existing zsh aliases `cx` / `cc`, falls back to `codex` / `claude`, and supports `CC_CODEX_SWITCH_CODEX_CMD` / `CC_CODEX_SWITCH_CLAUDE_CMD` overrides. It does not require custom shell aliases or a session dashboard.

## Other operations

Run `python3 <skill-dir>/scripts/agent_switch.py` with:

| Task | Arguments |
|---|---|
| Explicit Claude source | `to-codex --from <session-id-or-jsonl-path>` |
| Explicit Codex source | `to-claude --from <thread-id-or-rollout-path>` |
| Latest in a directory | `to-codex --latest --cwd DIR` |
| Preview conversion | `to-codex --from ID --dry-run --dump /tmp/handoff.md` |
| List sessions | `list [--engine claude\|codex] [--cwd DIR] [-n 20]` |
| Change target directory/title | Add `--target-cwd DIR` / `--name TITLE` |
| Increase history budget | Add `--budget 400000` if the target supports it |
| Structured output | Add `--json` |

Global `--claude-dir DIR` / `--codex-home DIR` options go before the subcommand. Defaults honor `CLAUDE_CONFIG_DIR` / `CODEX_HOME`.

## Transfer boundaries

User/assistant text is replayed within a soft history budget. Tool calls/results become hidden text context, not native executable tool events. Claude compaction summaries are carried when available; Codex encrypted compaction content is not decoded. Thinking/reasoning is excluded, images become placeholders, and round trips can lose information.

Defaults are 80k estimated tokens into Codex and 120k into Claude Code. Older steps degrade before recent ones; the opening request is retained. Include the script's full/trimmed/summary/omitted statistics in the result.

## Operational constraints

- Use the script rather than manually editing session JSONL. It creates new transcripts and may append a Codex title index entry; it does not directly edit the state database.
- Use interactive `codex resume` / `claude --resume` for handoff. `codex exec resume` and `claude -p --resume` are diagnostic one-shot modes.
- If current-session detection is ambiguous, use an explicit `--from`; do not guess from timestamps. Nested agents can inherit both session variables.
- Copy the entire printed resume command, including the target home export.
- If permissions block writing the destination home, request the specific required access using the host's approval mechanism or provide the command for the user to run. Do not bypass sandbox settings automatically.
- Conversion is local. Continuing in the target CLI may send history, including tool output, to its configured provider; preserve the user's authorization scope.

## Maintenance

After changes run `python3 <skill-dir>/scripts/selftest.py`; require `ALL PASSED`. These synthetic offline checks do not prove interactive compatibility.

Read [references/format-notes.md](references/format-notes.md) when diagnosing format changes. Its verification versions are historical. For live diagnostics, use isolated CLI homes and synthetic content, check that the destination can answer a factual question about that content, and inspect TUI history separately. Avoid adding test sessions to the user's real session list.
