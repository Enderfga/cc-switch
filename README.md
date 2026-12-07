# cc-switch

Continue a conversation in another coding agent: Claude Code, Codex or Antigravity (agy), in any direction.

Between Claude Code and Codex, and from agy to either of them, this agent skill converts a local transcript into a new native session that the destination CLI resumes. Into agy, the history is replayed as the first message of a new agy conversation, because agy's session format is unpublished. The source transcript is never modified.

With `--launch tmux`, the destination opens in a detached tmux session and is verified; the source pane is then closed once its current reply finishes, since the conversation moved. Add `--keep-source` to keep both (a fork).

## Requirements

- Python 3.8+; conversion uses only the standard library.
- At least two of Claude Code, Codex CLI and Antigravity CLI (`agy`) installed and authenticated for interactive use.
- A Unix-like environment. Development and interactive verification were performed on macOS; Linux and Windows have not been independently verified.
- Optional: tmux for opening a detached session, zsh for discovering shell aliases.

## Install as a skill

Clone into either CLI's skill directory:

```sh
git clone https://github.com/Enderfga/cc-switch.git ~/.claude/skills/cc-switch
```

To expose the same installation to Codex and agy, if those targets do not already exist:

```sh
mkdir -p ~/.codex/skills ~/.gemini/config/skills
ln -s ~/.claude/skills/cc-switch ~/.codex/skills/cc-switch
ln -s ~/.claude/skills/cc-switch ~/.gemini/config/skills/cc-switch
```

Installed under the old name `cc-codex-switch`? `git pull` still works (GitHub redirects the old address); rename the folder to `cc-switch` if you like, and update any symlinks to it. Separate installations also work; shared skill directories are not required. For custom CLI homes, install under the corresponding `skills` directory.

Ask the agent to “switch this conversation to Codex”, “move this to agy” or “切回 Claude Code”. The agent follows [SKILL.md](SKILL.md).

## CLI usage

Run these commands from the repository directory:

```sh
# Detect the current agent session and open its converted copy in tmux.
# From Claude Code the default target is agy if installed, else Codex; from Codex or agy, Claude Code.
python3 scripts/agent_switch.py switch --launch tmux
python3 scripts/agent_switch.py switch --to codex --launch tmux

# Explicit source: session ID, transcript path, or agy .db
python3 scripts/agent_switch.py to-codex --from <claude-session-id>
python3 scripts/agent_switch.py to-claude --from <codex-thread-id>
python3 scripts/agent_switch.py to-agy --from <claude-or-codex-id> --model <model> --effort high

# Inspect without writing a destination session
python3 scripts/agent_switch.py to-codex --from <id> --dry-run --dump /tmp/handoff.md

# Find sessions of all three
python3 scripts/agent_switch.py list -n 20
```

Without `--launch tmux`, conversion prints a manual resume command. Copy the complete command, including the destination home setting.

Session directories default to `~/.claude`, `~/.codex` and `~/.gemini/antigravity-cli`. Override them with `CLAUDE_CONFIG_DIR` / `CODEX_HOME`, or global options placed before the subcommand:

```sh
python3 scripts/agent_switch.py --claude-dir /path/to/claude --codex-home /path/to/codex --agy-dir /path/to/agy list
```

The launcher uses existing zsh aliases `cc` / `cx` / `ca` when available, otherwise `claude` / `codex` / `agy`. Override with `CC_SWITCH_CLAUDE_CMD` / `CC_SWITCH_CODEX_CMD` / `CC_SWITCH_AGY_CMD` (renamed from `CC_CODEX_SWITCH_*_CMD`). No alias is required.

Additional options include `--latest --cwd DIR`, `--target-cwd DIR`, `--name TITLE`, `--budget TOKENS`, `--keep-source`, `--no-project-context`, `--before-compact` / `--no-before-compact`, and `--json`; see `--help` on each subcommand. The script's own messages are in Chinese.

## What transfers

- User and assistant text, subject to the history budget.
- Tool calls and results as text context hidden from the normal transcript UI. They are not executable native tool calls.
- Available Claude Code compaction summaries. When a Claude Code session has no turns since its last compaction, the turns before it are recovered when moving to agy.
- Into agy: the directory's `CLAUDE.md` and Claude Code's project `MEMORY.md`, which agy does not load by itself (it reads `AGENTS.md` / `GEMINI.md`). Moving back to Claude Code strips them again.
- From agy: its checkpoints, and background-task notices as hidden context.

Claude Code API errors and classifier refusals are carried as a one-line note, not as replies. Reasoning/thinking is not transferred. Images become placeholders. Codex encrypted compaction content is not decoded; history is rebuilt from available raw rollout entries. Previously truncated or missing content cannot be recovered.

Default estimated budgets are 80k tokens into Codex and 120k into Claude Code and agy. A first message for agy over 650 KB keeps a shortened replay and writes the full one to `~/.cache/cc-switch/agy-archive-*.md` for agy to read. Older history is progressively shortened or omitted while preserving the opening request and recent progress. Budgets are soft targets, not exact tokenizer counts. Round trips are not lossless.

## Compatibility and data handling

This is an independent utility that writes internal CLI session formats, not a vendor-supported interchange API. Format notes record historical verification against Codex CLI 0.153.4, Claude Code 2.1.269 to 2.1.337 and Antigravity CLI 1.5.14 to 1.5.25; they do not guarantee compatibility with every current release. See [format notes](references/format-notes.md).

Conversion runs locally and does not implement a network upload. Resuming and continuing in the destination CLI can send the converted context to that CLI's configured model provider. Tool output may contain sensitive information: review the source before transferring it between providers. Markdown dumps also contain conversation content.

The converter creates new session files and may append a Codex title index entry. It does not modify the source transcript, directly edit a state database, or write to agy's database. Verify history restoration separately from authentication and successful model execution.

## Test

```sh
python3 scripts/selftest.py
```

Tests use synthetic transcripts in temporary directories and cover every direction, round trips, session identity, launch environment, and history budgeting. They do not authenticate with either provider or prove live CLI compatibility.

## License

MIT; see [LICENSE](LICENSE).
