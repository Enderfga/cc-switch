---
name: cc-switch
description: Move a conversation between Claude Code, Codex and Antigravity (agy) and continue it in the other CLI. Use for switching or handing off an existing session between these engines, or listing their recent sessions.
---

# Claude Code ⇄ Codex ⇄ Antigravity session handoff

Use `scripts/agent_switch.py` relative to this skill directory. Resolve its actual installed path before running commands; the CLIs need not share a skill directory.

| Direction | How |
|---|---|
| Claude Code ⇄ Codex | Writes a native session file the destination resumes with its own `resume` |
| agy → Claude Code / Codex | Reads agy's conversation database (read-only) and writes a native Claude Code / Codex session |
| Claude Code / Codex → agy | Not a native session: the history is replayed as the first message of a new agy conversation. agy's own format is unpublished, and forging it would break whenever agy changes it |

The source transcript is never modified. With `--launch tmux`, once the destination is verified, the source tmux pane is closed after its current reply finishes (the conversation moved; it did not fork). Add `--keep-source` to keep both running.

## Switch the current session

1. Run `python3 <skill-dir>/scripts/agent_switch.py switch --launch tmux` when tmux is available. Otherwise omit `--launch tmux` and return the printed manual resume command. From Claude Code the default target is agy if it is installed, otherwise Codex; from Codex or agy it is Claude Code. Use `--to claude|codex|agy` to choose.
2. Read the script's verification and source-pane lines (it waits up to 150 s):
   - Claude Code / Codex destination: verified when the closing migration marker appears. If a Codex update prompt blocks startup, the script skips it for this run only; do not upgrade or change persistent preferences without authorization.
   - agy destination: the first message is visible in the window, so the screen proves nothing. The script checks agy's conversation database for a conversation whose first message carries this run's migration id and waits for agy's reply. It stops early if agy reports an error, is not logged in, or is out of quota. The first time agy opens a directory it asks whether to trust it; the source session already worked there, so the script answers Yes once and says so. agy names the conversation itself from the first message's subject line; only with an explicit `--name` does the script rename it with agy's `/rename`, once agy is idle.
   - "Not verified": inspect the window (`tmux capture-pane -p -t '=<session-name>:' -S -40`); the source pane is left open.
   - Source pane "kept": background jobs (scheduled wake-ups, watchers) still point at the old pane or session name. Report them; the source closes once the new session repoints them, or after 6 hours.
   Do not send a new prompt in the destination session on the user's behalf.
3. Return the new session ID, the tmux session name, the complete resume command, and the printed history statistics (full / trimmed / summarized / omitted). Report authentication or startup failures separately from restored history.

The launcher uses existing zsh aliases `cc` / `cx` / `ca` when present, otherwise `claude` / `codex` / `agy`. Override with `CC_SWITCH_CLAUDE_CMD` / `CC_SWITCH_CODEX_CMD` / `CC_SWITCH_AGY_CMD`. tmux sessions are named `cc-<dir>` / `cx-<dir>` / `ca-<dir>`, with `-2`, `-3` on collisions.

## Other operations

Run `python3 <skill-dir>/scripts/agent_switch.py` with:

| Task | Arguments |
|---|---|
| Explicit source | `to-codex` / `to-claude` / `to-agy --from <session id, transcript path or agy .db>` |
| Latest in a directory | `to-agy --latest --cwd DIR` (`--src claude\|codex\|agy` picks the side) |
| Preview conversion | `--dry-run --dump /tmp/handoff.md` (for agy, the dump is the first message itself) |
| List sessions | `list [--engine claude\|codex\|agy] [--cwd DIR] [-n 20]` |
| Change target directory/title | `--target-cwd DIR` / `--name TITLE` (for agy, given explicitly, applied with its `/rename`) |
| History budget | `--budget 300000` |
| agy model / reasoning effort | `--model <model>` / `--effort low\|medium\|high\|xhigh\|max` |
| Pre-compaction turns (Claude Code source) | `--before-compact` / `--no-before-compact` |
| Skip project rules and memory (Claude Code → agy) | `--no-project-context` |
| Keep both sessions | `--keep-source` |
| Structured output | `--json` |

Global options go before the subcommand: `--claude-dir`, `--codex-home`, `--agy-dir`, `--prompt-dir`, `--hibernated-file`. Defaults honor `CLAUDE_CONFIG_DIR` / `CODEX_HOME`.

If a session manager keeps hibernation records in `~/.local/share/tmux/hibernated.json` (or `CC_SWITCH_HIBERNATED_FILE`), `--from` also accepts a hibernated session's name and reuses its working directory; `list --hibernated` lists them. Without that file these options simply find nothing.

## Transfer boundaries

User/assistant text is replayed within a soft history budget. Tool calls/results become hidden text context (Codex contextual fragments, Claude Code `isMeta` messages), not native executable tool events; into agy they are part of the visible first message. Claude Code compaction summaries are carried; when a Claude Code session has no turns since its last compaction, the turns before it are recovered when moving to agy. agy checkpoints stay where they were. Codex encrypted compaction content is not decoded; Codex sources are rebuilt from raw rollout entries. Thinking/reasoning is excluded, images become placeholders, and round trips can lose information.

agy loads `AGENTS.md` / `GEMINI.md` but not `CLAUDE.md` or Claude Code's memory. Moving from Claude Code to agy carries the directory's `CLAUDE.md` (unless it is the same file as `AGENTS.md`) and the project's `MEMORY.md` in a context block; moving back strips it again. Claude Code API errors and classifier refusals are not replayed as replies but as a one-line note that the last user message went unanswered.

Defaults are about 80k estimated tokens into Codex and 120k into Claude Code and agy. Older steps degrade before recent ones; the opening request is retained. A first message for agy over 650 KB keeps a shortened replay and writes the full one to `~/.cache/cc-switch/agy-archive-*.md` (kept 7 days) for agy to read, staying under the macOS argument limit. The first-message file is deleted once agy is verified; unverified ones are kept 7 days.

## Operational constraints

- Use the script rather than editing session files by hand (Claude Code JSONL, Codex rollouts, agy's database). agy's database is read-only here; never forge an agy session.
- The script creates new transcripts and may append a Codex title index entry; it does not edit a state database.
- Use interactive `codex resume` / `claude --resume` / `agy --conversation` for handoff. `codex exec resume`, `claude -p --resume` and `agy -p` are diagnostic one-shot modes.
- Current-session detection uses `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID` and `ANTIGRAVITY_CONVERSATION_ID`, which leak into nested agents; the script takes the nearest agent in the process ancestry. If it is still ambiguous, use an explicit `--from`; do not guess from timestamps.
- Copy the entire printed resume command, including the target home setting.
- If permissions block writing the destination home, request the specific required access using the host's approval mechanism or provide the command for the user to run. Do not bypass sandbox settings automatically.
- Conversion is local. Continuing in the target CLI may send history, including tool output and carried project files, to its configured provider; preserve the user's authorization scope.

## Maintenance

After changes run `python3 <skill-dir>/scripts/selftest.py`; require `ALL PASSED`. These synthetic offline checks do not prove interactive compatibility.

Read [references/format-notes.md](references/format-notes.md) when diagnosing format changes. Its verification versions are historical. For live diagnostics, use isolated CLI homes and synthetic content, ask the destination a factual question about that content (asking it to repeat earlier messages verbatim can be refused), and inspect TUI history separately. Avoid adding test sessions to the user's real session list.
