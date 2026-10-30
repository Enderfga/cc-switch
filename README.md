# cc-codex-switch

Continue a Claude Code conversation in Codex, or a Codex conversation in Claude Code.

This agent skill converts a local transcript into a new native session that the destination CLI can resume. The source session stays intact: switching creates a fork, not a live sync.

## Requirements

- Python 3.8+; conversion uses only the standard library.
- Claude Code and Codex CLI installed and authenticated for interactive use.
- A Unix-like environment. Development and interactive verification were performed on macOS; Linux and Windows have not been independently verified.
- Optional: tmux for opening a detached session, zsh for discovering shell aliases.

## Install as a skill

Clone into either CLI's skill directory:

```sh
git clone https://github.com/Enderfga/cc-codex-switch.git ~/.claude/skills/cc-codex-switch
```

To expose the same installation to Codex, if that target does not already exist:

```sh
mkdir -p ~/.codex/skills
ln -s ~/.claude/skills/cc-codex-switch ~/.codex/skills/cc-codex-switch
```

Separate installations also work; shared skill directories are not required. For custom CLI homes, install under the corresponding `skills` directory.

Ask the agent to “switch this conversation to Codex” or “切回 Claude Code”. The agent follows [SKILL.md](SKILL.md).

## CLI usage

Run these commands from the repository directory:

```sh
# Detect the current agent session and open its converted copy in tmux
python3 scripts/agent_switch.py switch --launch tmux

# Explicit source: session ID or transcript path
python3 scripts/agent_switch.py to-codex --from <claude-session-id>
python3 scripts/agent_switch.py to-claude --from <codex-thread-id>

# Inspect without writing a destination session
python3 scripts/agent_switch.py to-codex --from <id> --dry-run --dump /tmp/handoff.md

# Find sessions
python3 scripts/agent_switch.py list -n 20
```

Without `--launch tmux`, conversion prints a manual resume command. Copy the complete command, including the destination home setting.

Session directories default to `~/.claude` and `~/.codex`. Override them with `CLAUDE_CONFIG_DIR` / `CODEX_HOME`, or global options placed before the subcommand:

```sh
python3 scripts/agent_switch.py --claude-dir /path/to/claude --codex-home /path/to/codex list
```

The launcher uses existing zsh aliases `cx` / `cc` when available, otherwise `codex` / `claude`. Override with `CC_CODEX_SWITCH_CODEX_CMD` / `CC_CODEX_SWITCH_CLAUDE_CMD`. No alias is required.

Additional options include `--latest --cwd DIR`, `--target-cwd DIR`, `--name TITLE`, `--budget TOKENS`, and `--json`; see `--help` on each subcommand.

## What transfers

- User and assistant text, subject to the history budget.
- Tool calls and results as text context hidden from the normal transcript UI. They are not executable native tool calls.
- Available Claude Code compaction summaries.

Reasoning/thinking is not transferred. Images become placeholders. Codex encrypted compaction content is not decoded; history is rebuilt from available raw rollout entries. Previously truncated or missing content cannot be recovered.

Default estimated budgets are 80k tokens into Codex and 120k into Claude Code. Older history is progressively shortened or omitted while preserving the opening request and recent progress. Budgets are soft targets, not exact tokenizer counts. Round trips are not lossless.

## Compatibility and data handling

This is an independent utility that writes internal CLI session formats, not a vendor-supported interchange API. Format notes record historical verification against Codex CLI 0.153.4 and Claude Code 2.1.269; they do not guarantee compatibility with every current release. See [format notes](references/format-notes.md).

Conversion runs locally and does not implement a network upload. Resuming and continuing in the destination CLI can send the converted context to that CLI's configured model provider. Tool output may contain sensitive information: review the source before transferring it between providers. Markdown dumps also contain conversation content.

The converter creates new session files and may append a Codex title index entry. It does not modify the source transcript or directly edit a state database. Verify history restoration separately from authentication and successful model execution.

## Test

```sh
python3 scripts/selftest.py
```

Tests use synthetic transcripts in temporary directories and cover both directions, round trips, session identity, launch environment, and history budgeting. They do not authenticate with either provider or prove live CLI compatibility.

## License

MIT; see [LICENSE](LICENSE).
