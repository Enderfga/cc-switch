#!/usr/bin/env python3
"""cc-switch: move a conversation between Claude Code, Codex and Antigravity (agy).

Reads the source transcript, normalises it into turns, and hands it to the
target engine:

  -> Codex        rollout file in the layout Codex's own external-agent
                  importer writes (codex-rs external-agent-migration,
                  rust-v0.153.4): session_meta, then per turn
                  task_started / user_message / agent_message /
                  task_complete events plus the matching response_items.
                  `codex resume <id>` finds it by filename and repairs
                  its state DB row itself.
  -> Claude Code  parentUuid-chained user/assistant entries under
                  ~/.claude/projects/<sanitised cwd>/<uuid>.jsonl, the
                  shape Claude Code 2.1.x's transcript loader resumes.
  -> agy          not native: agy keeps each conversation in a SQLite DB of
                  undocumented protobuf steps, and forging one is both fragile
                  and a risk to the Google account. The budgeted replay is
                  rendered as text and sent as the first message of a new
                  conversation (`agy --prompt-interactive`).

Sources: Claude Code jsonl, Codex rollout, and agy's conversation DB
(~/.gemini/antigravity-cli/conversations/<id>.db, read-only; the protobuf
field numbers come from the descriptors compiled into the agy binary).

User/assistant text is replayed verbatim. Tool calls become text blocks the
model reads but the UI hides: `<external_handoff_tools>` user messages (Codex
treats `<external_{key}>...</external_{key}>` as a contextual fragment) and
isMeta user entries (Claude Code). Reasoning/thinking is not transferable
(encrypted or signed by the other vendor), nor are Codex compaction summaries
(encrypted), so Codex sources are rebuilt from the full raw rollout.

Stdlib only, Python >= 3.8. See ../references/format-notes.md for the code
paths each format detail was verified against.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.parse
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
AGY_DIR = HOME / ".gemini" / "antigravity-cli"
PROMPT_DIR = HOME / ".cache" / "cc-switch"        # first-message files for agy targets
HIBERNATED_FILE = Path(os.environ.get("CC_SWITCH_HIBERNATED_FILE") or HOME / ".local" / "share" / "tmux" / "hibernated.json")

ENGINES = ("claude", "codex", "agy")
ENGINE_NAME = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity"}
# `switch` without --to: Claude Code -> agy, agy -> Claude Code, Codex -> Claude Code.
DEFAULT_TARGET = {"claude": "agy", "codex": "claude", "agy": "claude"}


def default_target(src_engine: str) -> str:
    """The target when none is given. From Claude Code that is agy — but Codex on a machine that has never
    run agy (no agy on PATH, no agy data folder, no launcher override), where agy would only fail to start."""
    t = DEFAULT_TARGET[src_engine]
    if t == "agy" and not (shutil.which("agy") or os.environ.get("CC_SWITCH_AGY_CMD")
                           or AGY_DIR.is_dir()):
        return "codex"
    return t
SESSION_ENV = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
TITLE_TAG = {"claude": "[cc]", "codex": "[codex]", "agy": "[agy]"}
TMUX_PREFIX = {"claude": "cc-", "codex": "cx-", "agy": "ca-"}

TOOLS_TAG = "external_handoff_tools"
NOTE_TAG = "external_handoff_note"
CONTEXT_TAG = "external_handoff_context"
PROJECT_CTX_TAG = "external_handoff_project_context"
HISTORY_TAG = "external_handoff_history"          # agy target: the whole replay in one user message
HANDOFF_RE = re.compile(r"^<(external_handoff_[a-z_]+)>(.*)</\1>$", re.S)
MEM_CITATION_RE = re.compile(r"\s*<oai-mem-citation>.*?</oai-mem-citation>", re.S)
AGY_TITLE_LINE_RE = re.compile(r"^#\s*会话主题：[^\n]*\n+")

# Estimated tokens of replayed history. Gemini in agy has a 1M context window, matching CC's 120k default.
DEFAULT_BUDGET = {"codex": 80_000, "claude": 120_000, "agy": 120_000}
AGY_ARGV_MAX_BYTES = 650_000                      # safely below macOS 1 MiB ARG_MAX minus env
AGY_PROJECT_CTX_MAX_CHARS = 12_000                # per file for CLAUDE.md / MEMORY.md bridge
CC_TAIL_THRESHOLD = 8 * 1024 * 1024               # scan large CC jsonl files from EOF in growing chunks
KEEP_RECENT = 6                                         # steps kept at full detail as long as possible
TOOLS_PER_STEP = 8

# Per-level character limits; `carry` applies to tool blocks carried over from an earlier
# hand-off (already budgeted once, so kept whole at level 0). Level 4 means the turn is dropped.
LEVELS = [
    dict(user=12000, asst=12000, tin=700, tout=1500, ctx=6000, carry=60000, tools="full"),
    dict(user=12000, asst=8000, tin=200, tout=300, ctx=2000, carry=4000, tools="full"),
    dict(user=4000, asst=3000, tin=0, tout=0, ctx=0, carry=0, tools="summary"),
    dict(user=1200, asst=800, tin=0, tout=0, ctx=0, carry=0, tools="summary"),
]
DROPPED = len(LEVELS)

SYS_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)
CONTROL_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
CODE_MODE_BANNER_RE = re.compile(r"^Script completed\nWall time [^\n]*\nOutput:\n?")
EXEC_CMD_RE = re.compile(r'\bcmd\s*:\s*"((?:[^"\\]|\\.)*)"')
TOOLS_CALL_RE = re.compile(r"\btools\.(\w+)\s*\(")
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


# ─────────────────────────── helpers ───────────────────────────

def die(msg: str) -> None:
    print(f"错误: {msg}", file=sys.stderr)
    sys.exit(1)


def iter_jsonl(path: Path) -> Iterator[dict]:
    yield from iter_jsonl_from(path, 0)


def iter_jsonl_from(path: Path, offset: int = 0) -> Iterator[dict]:
    with open(path, "rb") as fh:
        if offset > 0:
            fh.seek(offset)
            fh.readline()     # discard partial line at arbitrary byte boundary
        for raw in fh:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue          # torn tail of a session that is still being written
            if isinstance(obj, dict):
                yield obj


def try_json(s):
    if not isinstance(s, str):
        return None
    s = s.strip()
    if not s or s[0] not in "{[":
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def compact_json(v) -> str:
    try:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(v)


def clip(s: str, limit: int) -> str:
    s = s or ""
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    head = int(limit * 0.7)
    tail = limit - head
    return f"{s[:head]}\n…[截断 {len(s) - limit} 字]…\n{s[-tail:]}"


def clean(s: str) -> str:
    """Tool output may carry terminal escapes / binary junk; keep only printable text."""
    return CONTROL_RE.sub("", (s or "").replace("\r\n", "\n").replace("\r", "\n"))


def est_tokens(s: str) -> int:
    # bytes/3: ≈1 token per CJK char, conservative for English.
    return len(s.encode("utf-8")) // 3 + 8


def parse_ts(s) -> Optional[dt.datetime]:
    if not isinstance(s, str) or not s:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$", s.strip())
    if not m:
        return None
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    tz = m.group(3) or "Z"
    tz = "+00:00" if tz == "Z" else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
    try:
        return dt.datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}")
    except ValueError:
        return None


def iso_ms(t: dt.datetime) -> str:
    t = t.astimezone(dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class Clock:
    """Strictly increasing timestamps: Claude Code picks the leaf partly by max timestamp."""

    def __init__(self) -> None:
        self.last: Optional[dt.datetime] = None

    def __call__(self, raw=None) -> dt.datetime:
        t = parse_ts(raw) if raw else None
        if t is None:
            t = self.last or dt.datetime.now(dt.timezone.utc)
        if self.last is not None and t <= self.last:
            t = self.last + dt.timedelta(milliseconds=1)
        self.last = t
        return t


def uuid7() -> str:
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rnd = int.from_bytes(os.urandom(10), "big")
    value = (ms << 80) | (0x7 << 76) | (((rnd >> 62) & 0xFFF) << 64) | (0b10 << 62) | (rnd & ((1 << 62) - 1))
    return str(uuid.UUID(int=value))


def is_uuid(s: str) -> bool:
    try:
        uuid.UUID(s)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def run_quiet(cmd: List[str], cwd: Optional[str] = None, timeout: float = 10) -> Optional[str]:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def claude_version() -> str:
    out = run_quiet(["claude", "--version"]) or ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else "2.1.269"


def codex_version() -> str:
    out = run_quiet(["codex", "--version"]) or ""
    m = re.search(r"\d+\.\d+\.\d+", out)
    return m.group(0) if m else "0.153.4"


def codex_model_provider() -> str:
    """Top-level `model_provider` in config.toml (the resume picker filters on it)."""
    cfg = CODEX_HOME / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return "openai"
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            break
        m = re.match(r'model_provider\s*=\s*["\']([^"\']+)["\']', s)
        if m:
            return m.group(1)
    return "openai"


def cc_project_dirname(cwd: str) -> str:
    """Claude Code's project-dir name: every non-[A-Za-z0-9] UTF-16 unit -> '-',
    >200 chars gets truncated plus a base36 Java-style string hash."""
    units = cwd.encode("utf-16-le")
    chars = []
    h = 0
    for i in range(0, len(units), 2):
        cu = units[i] | (units[i + 1] << 8)
        c = chr(cu) if cu < 128 else ""
        chars.append(c if c.isalnum() else "-")
        h = ((h << 5) - h + cu) & 0xFFFFFFFF
    name = "".join(chars)
    if len(name) <= 200:
        return name
    if h >= 1 << 31:
        h -= 1 << 32
    h, digits = abs(h), ""
    while True:
        h, r = divmod(h, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + digits
        if h == 0:
            break
    return f"{name[:200]}-{digits}"


def wrap(tag: str, body: str) -> str:
    return f"<{tag}>\n{body.strip()}\n</{tag}>"


def is_handoff_block(text: str) -> bool:
    return bool(HANDOFF_RE.match(text.strip()))


def indent_block(s: str, prefix: str = "     ") -> str:
    return textwrap.indent(s, prefix, lambda _line: True)


# ─────────────────────────── data model ───────────────────────────

@dataclass
class Tool:
    name: str
    args: str
    output: Optional[str] = None
    error: bool = False
    paths: List[str] = field(default_factory=list)


@dataclass
class Turn:
    user: Optional[str]
    ts: str
    items: list = field(default_factory=list)   # ("text", str) | ("tool", Tool) | ("context", str)
    interrupted: bool = False


@dataclass
class Transcript:
    engine: str
    session_id: str
    path: Path
    cwd: str
    title: str
    turns: List[Turn]
    preamble: List[str]
    readable: Optional[Path] = None      # greppable text copy when `path` itself is binary (agy)
    pre_compact_recovered: bool = False  # True when CC pre-compact turns were pulled across compact_boundary


class Builder:
    def __init__(self) -> None:
        self.turns: List[Turn] = []
        self.preamble: List[str] = []
        self.cur: Optional[Turn] = None
        self.calls = {}

    def user(self, text: str, ts: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        if self.cur is not None and self.cur.user == text and not self.cur.items:
            return            # same message reported twice (legacy event + item event)
        self.cur = Turn(user=text, ts=ts)
        self.turns.append(self.cur)

    def _turn(self, ts: str) -> Turn:
        if self.cur is None:
            self.cur = Turn(user=None, ts=ts)
            self.turns.append(self.cur)
        return self.cur

    def text(self, text: str, ts: str) -> None:
        text = (text or "").strip()
        if text:
            self._turn(ts).items.append(("text", text))

    def tool_call(self, call_id, tool: Tool, ts: str) -> None:
        self._turn(ts).items.append(("tool", tool))
        if call_id:
            self.calls[call_id] = tool

    def tool_result(self, call_id, output: str, error: bool) -> None:
        tool = self.calls.get(call_id)
        if tool is None:
            return
        tool.output = output if tool.output is None else f"{tool.output}\n{output}"
        tool.error = tool.error or error

    def context(self, text: str, ts: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        if self.cur is None:
            self.preamble.append(text)
        else:
            self.cur.items.append(("context", text))

    def interrupt(self) -> None:
        if self.cur is not None:
            self.cur.interrupted = True

    def rollback(self, n: int) -> None:
        while n > 0 and self.turns:
            t = self.turns.pop()
            if t.user is not None:
                n -= 1
        self.cur = self.turns[-1] if self.turns else None

    def finish(self) -> Tuple[List[Turn], List[str]]:
        # Tool calls still in flight at the tail (e.g. the call running this script) have no result yet.
        if self.turns:
            items = self.turns[-1].items
            while items and items[-1][0] == "tool" and items[-1][1].output is None:
                items.pop()
        return self.turns, self.preamble


# ─────────────────────────── Claude Code source ───────────────────────────

CC_MSG_TYPES = {"user", "assistant", "system", "attachment", "progress"}


def cc_blocks(content) -> List[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def cc_render_result(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return SYS_REMINDER_RE.sub("", content)
    out = []
    for b in cc_blocks(content):
        t = b.get("type")
        if t == "text":
            out.append(SYS_REMINDER_RE.sub("", b.get("text") or ""))
        elif t == "image":
            out.append("[图片]")
        elif t == "document":
            out.append("[文档]")
        elif t == "tool_reference":
            continue
        else:
            out.append(compact_json(b)[:300])
    return "\n".join(x for x in out if x)


def cc_tool(name: str, inp) -> Tool:
    inp = inp if isinstance(inp, dict) else {}
    g = inp.get
    name = name or "tool"
    paths = [p for p in (g("file_path"), g("notebook_path"), g("path")) if isinstance(p, str)]
    if name == "Bash":
        args = f"$ {g('command') or ''}"
    elif name == "Read":
        extra = ", ".join(f"{k} {g(k)}" for k in ("offset", "limit", "pages") if g(k))
        args = f"{g('file_path')}" + (f" ({extra})" if extra else "")
    elif name == "Write":
        content = str(g("content") or "")
        args = f"{g('file_path')} ({len(content)} 字)\n{content}"
    elif name == "Edit":
        args = f"{g('file_path')}\n- {g('old_string') or ''}\n+ {g('new_string') or ''}"
    elif name == "MultiEdit":
        args = f"{g('file_path')} ({len(g('edits') or [])} 处修改)"
    elif name == "Grep":
        pat = g("pattern") or ""
        loc = g("path") or "."
        extra = ", ".join(f"{k}={g(k)}" for k in ("glob", "type", "output_mode") if g(k))
        args = f"/{pat}/ in {loc}" + (f" ({extra})" if extra else "")
    elif name == "Glob":
        args = f"{g('pattern') or ''}" + (f" in {g('path')}" if g("path") else "")
    elif name in ("Agent", "Task"):
        args = f"[{g('subagent_type') or 'agent'}] {g('description') or ''}\n{g('prompt') or ''}"
    elif name == "SendMessage":
        to = g("to") or g("recipient") or ""
        msg = g("message") or g("content") or ""
        args = f"→ {to}: {msg}" if to else str(msg)
    elif name == "ListAgents":
        args = ""
    elif name == "ToolSearch":
        args = str(g("query") or "")
    elif name == "WebFetch":
        args = f"{g('url')} — {g('prompt') or ''}"
    elif name == "WebSearch":
        args = str(g("query") or "")
    elif name == "Skill":
        args = f"{g('skill') or ''} {g('args') or ''}".strip()
    elif name == "TodoWrite":
        args = "\n".join(f"[{t.get('status')}] {t.get('content')}" for t in (g("todos") or []) if isinstance(t, dict))
    elif name == "CronCreate":
        args = f"{g('cron') or ''} — {g('prompt') or ''}".strip(" —")
    elif name in ("CronDelete", "TaskStop"):
        args = str(g("id") or g("task_id") or compact_json(inp))
    else:
        args = compact_json(inp)
    return Tool(name, args, paths=paths)


def cc_tag(s: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", s, re.S)
    return m.group(1).strip() if m else ""


def cc_classify_user_text(text: str) -> Tuple[Optional[str], str]:
    """Split real user input from harness-generated user-role text."""
    s = SYS_REMINDER_RE.sub("", text).strip()
    if not s or s.startswith("<local-command-caveat>"):
        return None, ""
    if "<command-name>" in s[:300]:
        name = cc_tag(s, "command-name")
        if name and not name.startswith("/"):
            name = "/" + name
        return "user", f"{name} {cc_tag(s, 'command-args')}".strip()
    if s.startswith("<local-command-stdout>") or s.startswith("<local-command-stderr>"):
        out = (cc_tag(s, "local-command-stdout") + "\n" + cc_tag(s, "local-command-stderr")).strip()
        return ("context", f"[Claude Code 本地命令输出]\n{out}") if out else (None, "")
    if s.startswith("<bash-input>"):
        return "user", "!" + cc_tag(s, "bash-input")
    if s.startswith("<bash-stdout>") or s.startswith("<bash-stderr>"):
        out = (cc_tag(s, "bash-stdout") + "\n" + cc_tag(s, "bash-stderr")).strip()
        return ("context", f"[用户在终端执行命令的输出]\n{out}") if out else (None, "")
    if s.startswith("<task-notification"):
        return "context", f"[后台任务通知]\n{s}"
    if s.startswith("<cross-session-message"):
        return "context", f"[来自其他 session 的消息]\n{s}"
    return "user", s


def _cc_walk_chain(by_uuid: dict, start_leaf: Optional[str]) -> Tuple[List[dict], Optional[str]]:
    """Walk parentUuid backwards from start_leaf. Returns (chronological chain, missing_parent_uuid)."""
    chain, seen, cur, missing = [], set(), start_leaf, None
    while cur and cur not in seen:
        if cur not in by_uuid:
            missing = cur
            break
        seen.add(cur)
        obj = by_uuid[cur]
        chain.append(obj)
        cur = obj.get("parentUuid")
    chain.reverse()
    return chain, missing


def _cc_chain_has_dialogue(chain: List[dict]) -> bool:
    for e in chain:
        t = e.get("type")
        if t == "assistant":
            for blk in cc_blocks((e.get("message") or {}).get("content")):
                if blk.get("type") in ("text", "tool_use", "server_tool_use"):
                    return True
        elif t == "user":
            if e.get("isCompactSummary") or e.get("isMeta"):
                continue
            for blk in cc_blocks((e.get("message") or {}).get("content")):
                if blk.get("type") == "text":
                    txt = (blk.get("text") or "").strip()
                    if txt and not is_handoff_block(txt) and not txt.startswith("[Request interrupted"):
                        kind, _ = cc_classify_user_text(txt)
                        if kind == "user":
                            return True
        elif t == "attachment":
            a = e.get("attachment") or {}
            if a.get("type") == "queued_command" and not a.get("isMeta"):
                okind = (a.get("origin") or {}).get("kind") if isinstance(a.get("origin"), dict) else None
                if okind in (None, "human"):
                    return True
    return False


def _cc_read_head_meta(path: Path) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Fast scan of the first 64 KB for initial cwd / early title when tail-reading huge transcripts."""
    first_cwd = custom_title = ai_title = None
    try:
        with open(path, "rb") as fh:
            chunk = fh.read(65536)
    except OSError:
        return None, None, None
    for raw in chunk.splitlines():
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if first_cwd is None and isinstance(obj.get("cwd"), str):
            first_cwd = obj["cwd"]
        t = obj.get("type")
        if t == "custom-title" and obj.get("customTitle"):
            custom_title = obj["customTitle"]
        elif t == "ai-title" and obj.get("aiTitle"):
            ai_title = obj["aiTitle"]
    return first_cwd, custom_title, ai_title


def _cc_load_chains(path: Path, pre_compact_mode: str = "never") -> Tuple[List[dict], List[dict], Optional[str], Optional[str], Optional[str]]:
    """Return (pre_chain, post_chain, latest_cwd, custom_title, ai_title).
    pre_compact_mode: 'never' | 'if_empty' | 'always'.
    Uses growing tail chunks on large (>8 MB) files so 800 MB compacted logs load in milliseconds."""
    size = path.stat().st_size
    if size <= CC_TAIL_THRESHOLD:
        offsets = [0]
    else:
        offsets = []
        win = CC_TAIL_THRESHOLD
        while win < size:
            offsets.append(size - win)
            win *= 4
        offsets.append(0)

    head_cwd = head_ct = head_at = None
    if offsets[0] > 0:
        head_cwd, head_ct, head_at = _cc_read_head_meta(path)

    for offset in offsets:
        by_uuid = {}
        leaf = None
        latest_cwd = None
        custom_title = head_ct
        ai_title = head_at
        for obj in iter_jsonl_from(path, offset):
            t = obj.get("type")
            u = obj.get("uuid")
            if isinstance(obj.get("cwd"), str) and obj["cwd"]:
                latest_cwd = obj["cwd"]
            if t in CC_MSG_TYPES and isinstance(u, str):
                by_uuid[u] = obj
                if not obj.get("isSidechain"):
                    leaf = u
            elif t == "custom-title" and obj.get("customTitle"):
                custom_title = obj["customTitle"]
            elif t == "ai-title" and obj.get("aiTitle"):
                ai_title = obj["aiTitle"]

        post_chain, missing = _cc_walk_chain(by_uuid, leaf)
        if missing and offset > 0:
            continue

        pre_chain: List[dict] = []
        want_pre = (
            pre_compact_mode == "always"
            or (pre_compact_mode == "if_empty" and not _cc_chain_has_dialogue(post_chain))
        )
        if want_pre and post_chain:
            first = post_chain[0]
            lparent = first.get("logicalParentUuid") if first.get("subtype") == "compact_boundary" else None
            if isinstance(lparent, str) and lparent:
                if lparent not in by_uuid and offset > 0:
                    continue
                pre_chain, pre_missing = _cc_walk_chain(by_uuid, lparent)
                if pre_missing and offset > 0:
                    continue

        # Prefer newest cwd along the active chain, then newest in file, then head cwd.
        chain_cwd = None
        for e in reversed(post_chain):
            if isinstance(e.get("cwd"), str) and e["cwd"]:
                chain_cwd = e["cwd"]
                break
        if not chain_cwd:
            for e in reversed(pre_chain):
                if isinstance(e.get("cwd"), str) and e["cwd"]:
                    chain_cwd = e["cwd"]
                    break
        return pre_chain, post_chain, chain_cwd or latest_cwd or head_cwd, custom_title, ai_title

    return [], [], head_cwd, head_ct, head_at


def _cc_feed_chain(chain: List[dict], b: Builder, skip_compact_summaries: bool = False) -> Optional[str]:
    first_user = None
    for e in chain:
        t = e.get("type")
        ts = e.get("timestamp") or ""
        if t == "assistant":
            if e.get("isApiErrorMessage"):
                err_kind = e.get("error") or ""
                note = f"[原 Claude Code 会话在此处遇到接口报错/拦截（{err_kind}），未能完成本轮回复]" if err_kind else "[原 Claude Code 会话在此处遇到接口报错/拦截，未能完成本轮回复]"
                b.context(note, ts)
                continue
            msg = e.get("message") or {}
            for blk in cc_blocks(msg.get("content")):
                bt = blk.get("type")
                if bt == "text":
                    b.text(blk.get("text") or "", ts)
                elif bt == "tool_use":
                    b.tool_call(blk.get("id"), cc_tool(blk.get("name"), blk.get("input")), ts)
                elif bt == "server_tool_use":
                    b.tool_call(blk.get("id"), Tool(blk.get("name") or "server_tool", compact_json(blk.get("input"))), ts)
                elif isinstance(bt, str) and bt.endswith("_tool_result"):
                    b.tool_result(blk.get("tool_use_id"), cc_render_result(blk.get("content")), False)
        elif t == "user":
            blocks = cc_blocks((e.get("message") or {}).get("content"))
            texts = []
            has_result = False
            for blk in blocks:
                bt = blk.get("type")
                if bt == "tool_result":
                    has_result = True
                    b.tool_result(blk.get("tool_use_id"), cc_render_result(blk.get("content")), bool(blk.get("is_error")))
                elif bt == "text":
                    texts.append(blk.get("text") or "")
                elif bt == "image":
                    texts.append("[图片]")
                elif bt == "document":
                    texts.append("[文档]")
            text = "\n".join(x for x in texts if x).strip()
            if not text:
                continue
            if e.get("isCompactSummary"):
                if not skip_compact_summaries:
                    clean_summary = SYS_REMINDER_RE.sub("", text).strip()
                    if clean_summary:
                        b.context(f"[Claude Code 自动压缩摘要：更早的对话被压缩成了下面这段]\n{clean_summary}", ts)
                continue
            if is_handoff_block(text):
                if not text.startswith(f"<{NOTE_TAG}>"):
                    b.context(text, ts)          # carried over from an earlier handoff
                continue
            if e.get("isMeta"):
                continue
            if has_result or text.startswith("[Request interrupted"):
                if "interrupted" in text.lower():
                    b.interrupt()
                continue
            kind, clean_txt = cc_classify_user_text(text)
            if kind == "user":
                b.user(clean_txt, ts)
                first_user = first_user or clean_txt
            elif kind == "context":
                b.context(clean_txt, ts)
        elif t == "attachment":
            a = e.get("attachment") or {}
            if a.get("type") != "queued_command":
                continue
            prompt = a.get("prompt")
            ptext = prompt if isinstance(prompt, str) else cc_render_result(prompt)
            origin = a.get("origin") if isinstance(a.get("origin"), dict) else {}
            okind = origin.get("kind")
            if okind == "auto-continuation":
                continue
            if okind in (None, "human") and not a.get("isMeta"):
                kind, clean_txt = cc_classify_user_text(ptext)
                if kind == "user":
                    b.user(clean_txt, ts)
                    first_user = first_user or clean_txt
                elif kind == "context":
                    b.context(clean_txt, ts)
            else:
                b.context(f"[来自 {okind or '系统'} 的消息]\n{SYS_REMINDER_RE.sub('', ptext).strip()}", ts)
    return first_user


def _title_from_preamble(preamble: List[str]) -> str:
    for p in preamble:
        for line in p.splitlines():
            s = line.strip()
            if not s or s.startswith("[") or s.startswith("<") or s.startswith("This session is being continued"):
                continue
            s = re.sub(r"^\*+|\*+$", "", s).strip()
            if s:
                return s[:80]
    return ""


def load_claude(path: Path, pre_compact_mode: str = "never") -> Transcript:
    pre_chain, post_chain, cwd, custom_title, ai_title = _cc_load_chains(path, pre_compact_mode=pre_compact_mode)
    b = Builder()
    first_user = None
    pre_recovered = False

    if pre_chain:
        # Put the newest compact summary (from post_chain) in preamble first, then replay pre_chain turns,
        # then any remaining post_chain turns so the model sees high-level orientation + concrete recent turns.
        post_summaries = [e for e in post_chain if e.get("type") == "user" and e.get("isCompactSummary")]
        post_rest = [e for e in post_chain if not (e.get("type") == "user" and e.get("isCompactSummary"))]
        _cc_feed_chain(post_summaries, b)
        fu_pre = _cc_feed_chain(pre_chain, b, skip_compact_summaries=bool(post_summaries))
        pre_recovered = bool(b.turns)
        fu_post = _cc_feed_chain(post_rest, b)
        first_user = fu_post or fu_pre
    else:
        first_user = _cc_feed_chain(post_chain, b)

    turns, preamble = b.finish()
    title = custom_title or ai_title or (first_user.splitlines()[0][:80] if first_user else "") or _title_from_preamble(preamble)
    return Transcript("claude", path.stem, path, cwd or str(HOME), title, turns, preamble,
                      pre_compact_recovered=pre_recovered)


# ─────────────────────────── Codex source ───────────────────────────

def codex_join_text(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        if t in ("input_text", "output_text", "text", "Text"):
            out.append(c.get("text") or "")
        elif t and "image" in t.lower():
            out.append("[图片]")
    return "\n".join(x for x in out if x)


def codex_user_item_text(item: dict) -> str:
    parts = []
    for c in item.get("content") or []:
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        if t == "text":
            parts.append(c.get("text") or "")
        elif t == "local_image":
            parts.append(f"[图片: {c.get('path')}]")
        elif t and "image" in t:
            parts.append("[图片]")
        elif t and "audio" in t:
            parts.append("[音频]")
        elif t == "skill":
            parts.append(f"[选用技能 {c.get('name')}: {c.get('path')}]")
        elif t == "mention":
            parts.append(f"[@{c.get('name')} ({c.get('path')})]")
    return "\n".join(x for x in parts if x)


def codex_user_event_text(p: dict) -> str:
    parts = [p.get("message") or ""]
    parts += ["[图片]" for _ in (p.get("images") or [])]
    parts += [f"[图片: {x}]" for x in (p.get("local_images") or [])]
    return "\n".join(x for x in parts if x)


def codex_tool(p: dict) -> Tool:
    pt = p.get("type")
    if pt == "function_call":
        name = p.get("name") or "function"
        raw = p.get("arguments") or ""
        parsed = try_json(raw)
        if isinstance(parsed, dict):
            cmd = parsed.get("cmd") or parsed.get("command")
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            if isinstance(cmd, str):
                return Tool(name, f"$ {cmd}")
            paths = [p for v in parsed.values() if isinstance(v, str) for p in PATCH_FILE_RE.findall(v)]
            return Tool(name, compact_json(parsed), paths=paths)
        return Tool(name, str(raw))
    if pt == "custom_tool_call":
        name = p.get("name") or "custom_tool"
        code = str(p.get("input") or "")
        paths = PATCH_FILE_RE.findall(code)
        # Code-mode `exec` wraps tool calls in JS; when it only runs shell commands, show just those.
        if name == "exec" and set(TOOLS_CALL_RE.findall(code)) == {"exec_command"}:
            cmds = []
            for m in EXEC_CMD_RE.findall(code):
                try:
                    cmds.append("$ " + json.loads(f'"{m}"'))
                except ValueError:
                    cmds.append("$ " + m)
            if cmds:
                return Tool(name, "\n".join(cmds), paths=paths)
        return Tool(name, code, paths=paths)
    if pt == "local_shell_call":
        cmd = (p.get("action") or {}).get("command")
        return Tool("shell", "$ " + (" ".join(cmd) if isinstance(cmd, list) else str(cmd or "")))
    if pt == "web_search_call":
        action = p.get("action") or {}
        return Tool("web_search", str(action.get("query") or compact_json(action)), output="")
    skip = {"type", "id", "call_id", "status", "internal_chat_message_metadata_passthrough"}
    return Tool(pt or "tool", compact_json({k: v for k, v in p.items() if k not in skip}), output="" if pt == "image_generation_call" else None)


def codex_output_text(out) -> str:
    if isinstance(out, str):
        items = [out]
    elif isinstance(out, list):
        items = []
        for x in out:
            if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text"):
                items.append(x.get("text") or "")
            elif isinstance(x, dict) and "image" in str(x.get("type")):
                items.append("[图片]")
    elif isinstance(out, dict):
        items = [str(out.get("content") or compact_json(out))]
    else:
        items = [str(out or "")]
    parts = []
    for s in items:
        j = try_json(s)
        if isinstance(j, dict) and "output" in j:
            ec = j.get("exit_code")
            parts.append((f"[exit {ec}] " if ec not in (None, 0) else "") + str(j.get("output") or ""))
        else:
            parts.append(s)
    return CODE_MODE_BANNER_RE.sub("", "\n".join(x for x in parts if x).strip())


def codex_thread_name(thread_id: str) -> Optional[str]:
    idx = CODEX_HOME / "session_index.jsonl"
    name = None
    if idx.exists():
        for obj in iter_jsonl(idx):
            if obj.get("id") == thread_id and obj.get("thread_name"):
                name = obj["thread_name"]
    return name


def load_codex(path: Path) -> Transcript:
    b = Builder()
    meta = {}
    first_user = None
    for obj in iter_jsonl(path):
        t = obj.get("type")
        p = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        ts = obj.get("timestamp") or ""
        if t == "session_meta":
            meta = meta or p
        elif t == "event_msg":
            et = p.get("type")
            text = None
            if et == "user_message":
                text = codex_user_event_text(p)
            elif et == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
                text = codex_user_item_text(p["item"])
            elif et == "turn_aborted":
                b.interrupt()
            elif et == "thread_rolled_back":
                b.rollback(int(p.get("num_turns") or 0))
            if text:
                b.user(text, ts)
                first_user = first_user or text
        elif t == "response_item":
            pt = p.get("type")
            if pt == "message":
                text = codex_join_text(p.get("content"))
                if p.get("role") == "assistant":
                    # Codex appends its memory citations as raw markup; CC would print it verbatim.
                    b.text(MEM_CITATION_RE.sub("", text).rstrip(), ts)
                elif p.get("role") == "user" and is_handoff_block(text) and not text.strip().startswith(f"<{NOTE_TAG}>"):
                    b.context(text.strip(), ts)   # carried over from an earlier handoff
            elif pt in ("reasoning", "compaction", "context_compaction", "compaction_trigger"):
                continue
            elif isinstance(pt, str) and pt.endswith("_output"):
                b.tool_result(p.get("call_id"), codex_output_text(p.get("output")), False)
            elif isinstance(pt, str) and pt.endswith("_call"):
                b.tool_call(p.get("call_id") or p.get("id"), codex_tool(p), ts)
    turns, preamble = b.finish()
    tid = str(meta.get("id") or meta.get("session_id") or "")
    if not tid:
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path.name)
        tid = m.group(1) if m else path.stem
    title = codex_thread_name(tid) or (first_user.splitlines()[0][:80] if first_user else "")
    return Transcript("codex", tid, path, str(meta.get("cwd") or HOME), title, turns, preamble)


# ─────────────────────────── agy (Antigravity) source ───────────────────────────
#
# conversations/<id>.db, table `steps(idx, step_type, status, step_payload, ...)`; each
# step_payload is a serialized gemini_coder.Step. Field numbers below are taken from the
# FileDescriptorProtos embedded in the agy 1.5.14 binary (see format-notes.md). They are
# effectively frozen: agy has to keep reading its own older conversation DBs.

AGY_USER_INPUT, AGY_PLANNER, AGY_GENERIC = 14, 15, 132            # CortexStepType
AGY_SYSTEM, AGY_CHECKPOINT, AGY_HISTORY, AGY_ERROR = 101, 23, 98, 17
AGY_PAYLOAD = {AGY_USER_INPUT: 19, AGY_PLANNER: 20, AGY_GENERIC: 140, AGY_SYSTEM: 114,
               AGY_CHECKPOINT: 30, AGY_HISTORY: 111, AGY_ERROR: 24}   # Step oneof field per type
AGY_RUNNING, AGY_DONE, AGY_INVALID, AGY_CLEARED = 2, 3, 4, 5        # CortexStepStatus
AGY_CANCELED, AGY_FAILED, AGY_INTERRUPTED = 6, 7, 12
AGY_SRC_MODEL, AGY_SRC_USER_IMPLICIT, AGY_SRC_USER = 2, 3, 4        # CortexStepSource
# The replay block of an earlier hand-off into agy (see agy_prompt_text). Anchored at line
# starts: the note above it mentions the tag name inline.
AGY_HANDOFF_RE = re.compile(rf"^<{HISTORY_TAG}>\n.*?\n</{HISTORY_TAG}>$", re.S | re.M)
HANDOFF_CWD_RE = re.compile(r"^- 工作目录：(.+)$", re.M)


def _varint(b: bytes, i: int) -> Tuple[int, int]:
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return r, i


def pb_fields(buf) -> dict:
    """Schema-less protobuf decode: field number -> list of raw values (int or bytes)."""
    out: dict = {}
    if not isinstance(buf, (bytes, bytearray)):
        return out
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            v, i = buf[i:i + 8], i + 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            v, i = buf[i:i + ln], i + ln
        elif wt == 5:
            v, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"wire type {wt}")
        if i > n or f == 0:
            raise ValueError("truncated message")
        out.setdefault(f, []).append(v)
    return out


def pb_msg(d: dict, f: int) -> dict:
    v = (d.get(f) or [None])[0]
    try:
        return pb_fields(v) if isinstance(v, (bytes, bytearray)) else {}
    except (ValueError, IndexError):
        return {}


def pb_str(d: dict, f: int) -> str:
    v = (d.get(f) or [b""])[0]
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else ""


def pb_int(d: dict, f: int) -> int:
    v = (d.get(f) or [0])[0]
    return v if isinstance(v, int) else 0


def agy_ts(ts: dict) -> str:
    """google.protobuf.Timestamp {1: seconds, 2: nanos} -> ISO string ('' if unset)."""
    sec = pb_int(ts, 1)
    if not sec:
        return ""
    t = dt.datetime.fromtimestamp(sec + pb_int(ts, 2) / 1e9, dt.timezone.utc)
    return iso_ms(t)


@contextlib.contextmanager
def agy_open(db: Path) -> Iterator[sqlite3.Connection]:
    """Read-only, never touching the live files: agy may be writing this DB right now.
    WAL readers do not block the writer; if a read-only open is refused, read a temp copy and clean it up."""
    tmp: Optional[Path] = None
    con: Optional[sqlite3.Connection] = None
    try:
        try:
            con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True, timeout=5)
            con.execute("select 1 from sqlite_master limit 1")
        except sqlite3.Error:
            if con is not None:
                con.close()
                con = None
            tmp = Path(tempfile.mkdtemp(prefix="cc-switch-agy-"))
            for suf in ("", "-wal", "-shm"):
                if Path(f"{db}{suf}").exists():
                    shutil.copy2(f"{db}{suf}", tmp / f"c.db{suf}")
            con = sqlite3.connect(str(tmp / "c.db"))
        yield con
    finally:
        if con is not None:
            con.close()
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def agy_steps(db: Path) -> List[Tuple[int, int, int, dict]]:
    """[(idx, step_type, status, decoded Step)] in step order; undecodable steps are skipped."""
    with agy_open(db) as con:
        rows = con.execute("select idx, step_type, status, step_payload from steps order by idx").fetchall()
    out = []
    for idx, st, status, payload in rows:
        try:
            out.append((idx, st, status, pb_fields(payload or b"")))
        except (ValueError, IndexError):
            continue
    return out


def agy_user_text(u: dict) -> str:
    text = pb_str(u, 2)                       # user_response (empty once agy compacted the step)
    if not text:                              # items: TextOrScopeItem {1: text | 2: scope item}
        parts = []
        for it in u.get(3) or []:
            try:
                d = pb_fields(it)
            except (ValueError, IndexError):
                continue
            parts.append(pb_str(d, 1) if 1 in d else "[@引用]")
        text = "".join(parts) or pb_str(u, 1)
    extra = ["[图片]"] * len(u.get(5) or []) + ["[附件]"] * len(u.get(9) or [])
    return "\n".join(x for x in [text.strip(), *extra] if x)


def agy_tool(name: str, args_json: str) -> Tool:
    name = name or "tool"
    a = try_json(args_json)
    if not isinstance(a, dict):
        return Tool(name, str(args_json or ""))
    g = a.get
    path = g("AbsolutePath") or g("TargetFile") or g("FilePath") or g("Path") or g("DirectoryPath")
    paths = [path] if isinstance(path, str) else []
    if isinstance(g("CommandLine"), str):
        args = f"$ {g('CommandLine')}" + (f"   (cwd {g('Cwd')})" if g("Cwd") else "")
    elif paths and name in ("read_file", "view_file", "list_dir"):
        extra = ", ".join(f"{k}={g(k)}" for k in ("StartLine", "EndLine") if g(k) is not None)
        args = paths[0] + (f" ({extra})" if extra else "")
    elif paths and name == "write_file":
        content = str(g("Content") or "")
        args = f"{paths[0]} ({len(content)} 字)\n{content}"
    elif paths and name == "edit_file":
        if g("Edits"):
            args = f"{paths[0]} ({len(g('Edits') or [])} 处修改)"
        else:
            args = f"{paths[0]}\n- {g('Target') or ''}\n+ {g('Replacement') or ''}"
    elif name == "grep_search":
        args = f"/{g('Query') or ''}/ in {g('SearchPath') or '.'}"
    elif name == "find_by_name":
        args = f"{g('Pattern') or ''} in {g('SearchDirectory') or '.'}"
    elif name == "invoke_subagent":
        args = f"[{g('TypeName') or 'subagent'}/{g('Role') or ''}] {g('Prompt') or ''}"
    elif name == "send_message":
        args = f"→ {g('Recipient') or ''}: {g('Message') or ''}"
    elif name == "update_steps":
        steps = g("steps") or []
        args = "\n".join(f"[{s.get('status')}] {s.get('title')}" for s in steps if isinstance(s, dict))
    else:
        args = compact_json({k: v for k, v in a.items() if k not in ("toolAction", "toolSummary")})
    return Tool(name, args, paths=paths)


def agy_summary_rows() -> dict:
    """conversation_id -> (title, preview, last_modified, workspace cwd, nesting_depth)."""
    db = AGY_DIR / "conversation_summaries.db"
    if not db.exists():
        return {}
    try:
        with agy_open(db) as con:
            rows = con.execute("select conversation_id, title, preview, last_modified_time, workspace_uris, "
                               "nesting_depth from conversation_summaries").fetchall()
    except sqlite3.Error:
        return {}
    out = {}
    for cid, title, preview, mod, uris, depth in rows:
        cwd = ""
        try:
            first = (json.loads(uris or "[]") or [""])[0]
            if isinstance(first, str) and first.startswith("file://"):
                cwd = urllib.parse.unquote(urllib.parse.urlparse(first).path)
        except ValueError:
            pass
        out[cid] = (title or "", preview or "", str(mod or ""), cwd, int(depth or 0))
    return out


def agy_when(db: Path, rows: dict) -> float:
    """Last activity of an agy conversation. Prefer agy's own record: the DB files' mtimes
    get bumped in bulk (e.g. all of them at one start-up), which says nothing about use."""
    mod = rows.get(db.stem, ("", "", ""))[2]
    t = parse_ts(mod.replace(" ", "T", 1)) if mod else None
    return t.timestamp() if t else mtime(db)


def agy_readable(cid: str) -> Optional[Path]:
    p = AGY_DIR / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
    return p if p.exists() else None


def load_agy(path: Path) -> Transcript:
    cid = path.stem
    b = Builder()
    first_user = None
    ws_uri = ""
    note_cwd = ""
    ck_title = ""
    for idx, st, status, top in agy_steps(path):
        if status == AGY_INVALID:
            continue
        meta = pb_msg(top, 5)
        ts = agy_ts(pb_msg(meta, 1))
        body = pb_msg(top, AGY_PAYLOAD[st]) if st in AGY_PAYLOAD else {}
        if st == AGY_USER_INPUT:
            text = agy_user_text(body)
            ws_uri = ws_uri or pb_str(pb_msg(body, 12), 12)
            if not text:
                continue
            stripped = AGY_TITLE_LINE_RE.sub("", text.lstrip())
            if stripped.startswith(f"<{NOTE_TAG}>"):
                # The first message of an earlier hand-off into agy: carry its replay, drop its note
                # and project-context bridge (the target engine reloads its own CLAUDE.md/MEMORY.md).
                if not note_cwd:
                    nm = re.search(rf"<{NOTE_TAG}>(.*?)</{NOTE_TAG}>", stripped, re.S)
                    cm = HANDOFF_CWD_RE.search(nm.group(1)) if nm else None
                    if cm:
                        note_cwd = cm.group(1).strip()
                m = AGY_HANDOFF_RE.search(stripped)
                if m:
                    b.context(m.group(0), ts)
                continue
            if pb_int(meta, 3) not in (0, AGY_SRC_USER):
                b.context(f"[非用户直接输入的消息]\n{text}", ts)
                continue
            b.user(text, ts)
            first_user = first_user or text
        elif st == AGY_PLANNER:
            text = pb_str(body, 8) or pb_str(body, 1)          # modified_response, else response
            b.text(text, ts)
            for raw in body.get(7) or []:                     # tool_calls: ChatToolCall
                try:
                    tc = pb_fields(raw)
                except (ValueError, IndexError):
                    continue
                b.tool_call(pb_str(tc, 1) or None, agy_tool(pb_str(tc, 2), pb_str(tc, 3)), ts)
            if status in (AGY_CANCELED, AGY_INTERRUPTED):
                b.interrupt()
        elif st == AGY_GENERIC:
            tc = pb_msg(meta, 4)
            call_id = pb_str(tc, 1) or f"agy-step-{idx}"
            if call_id not in b.calls:            # compacted planner steps lose their tool_calls
                b.tool_call(call_id, agy_tool(pb_str(tc, 2), pb_str(tc, 3)), ts)
            res = pb_msg(body, 2)
            out = pb_str(res, 1)
            uri = pb_str(res, 7)                  # full_output_uri, a file under brain/
            if not out and uri.startswith("file://"):
                try:
                    fp = Path(urllib.parse.unquote(urllib.parse.urlparse(uri).path))
                    if fp.stat().st_size < 2_000_000:
                        out = fp.read_text(errors="replace")
                except OSError:
                    pass
            if not out and status == AGY_CLEARED:
                out = "[agy 压缩上下文时清掉了这一步的输出]"
            if out or status in (AGY_DONE, AGY_FAILED, AGY_CANCELED):
                b.tool_result(call_id, out, status == AGY_FAILED)
            if status in (AGY_CANCELED, AGY_INTERRUPTED):
                b.interrupt()
        elif st == AGY_SYSTEM:
            event, msg = pb_str(body, 3), pb_str(body, 1)
            if msg and not event.endswith("_reminder"):        # skip the harness's nudges
                b.context(f"[agy 系统消息{('：' + event) if event else ''}]\n{msg}", ts)
        elif st == AGY_CHECKPOINT:
            ck_title = ck_title or pb_str(body, 10)
            summary = pb_str(body, 5)
            if summary:
                b.context(f"[agy 自动压缩摘要：到第 {pb_int(body, 12)} 步为止的对话被压缩成了下面这段，"
                          "之前的步骤 agy 模型自己也只能看到这段摘要]\n" + summary, ts)
        elif st == AGY_HISTORY:
            content = pb_str(body, 1)
            if content:
                b.context(f"[agy 注入的历史对话]\n{content}", ts)
        elif st == AGY_ERROR:
            err = pb_msg(body, 3)
            msg = pb_str(err, 1) or pb_str(err, 2) or pb_str(err, 9)
            if msg:
                b.context(f"[agy 报错] {msg}", ts)
    turns, preamble = b.finish()
    title, preview, _, ws, _ = agy_summary_rows().get(cid, ("", "", "", "", 0))
    if not ws and ws_uri.startswith("file://"):
        ws = urllib.parse.unquote(urllib.parse.urlparse(ws_uri).path)
    ws = ws or note_cwd
    title = title or ck_title or (first_user.splitlines()[0][:80] if first_user else preview)
    return Transcript("agy", cid, path, ws or str(HOME), title, turns, preamble, agy_readable(cid))


# ─────────────────────────── locating sessions ───────────────────────────

def find_claude_session(sid: str) -> Optional[Path]:
    hits = sorted((CLAUDE_DIR / "projects").glob(f"*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime)
    return hits[-1] if hits else None


def codex_rollouts() -> Iterator[Path]:
    root = CODEX_HOME / "sessions"
    if root.exists():
        yield from root.rglob("rollout-*.jsonl")


def find_codex_session(tid: str) -> Optional[Path]:
    hits = [p for p in codex_rollouts() if tid in p.name and codex_session_id(p) == tid]
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def codex_session_id(path: Path) -> str:
    # Newer filenames may end in <thread-id>_<rollout-id>. The final UUID is
    # a storage identity, not the ID accepted by resume.
    meta = _codex_meta(path)
    return str(meta.get("id") or meta.get("session_id") or "")


def find_agy_session(cid: str) -> Optional[Path]:
    p = AGY_DIR / "conversations" / f"{cid}.db"
    return p if is_uuid(cid) and p.is_file() else None


def find_session(engine: str, sid: str) -> Optional[Path]:
    return {"claude": find_claude_session, "codex": find_codex_session, "agy": find_agy_session}[engine](sid)


def mtime(p: Path) -> float:
    """Last write; an agy DB is mostly written through its -wal file."""
    return max(os.path.getmtime(q) for q in (str(p), f"{p}-wal") if os.path.exists(q))


def detect_engine(path: Path) -> str:
    with open(path, "rb") as fh:
        if fh.read(16) == b"SQLite format 3\x00":
            return "agy"
    for obj in iter_jsonl(path):
        return "codex" if obj.get("type") == "session_meta" else "claude"
    die(f"空文件: {path}")
    return ""


def _ancestor_engine() -> Optional[str]:
    """Nearest ancestor process that is claude, codex or agy (innermost agent wins)."""
    pid = os.getppid()
    for _ in range(40):
        out = run_quiet(["ps", "-o", "ppid=,comm=", "-p", str(pid)], timeout=3)
        if not out:
            return None
        ppid, _, comm = out.strip().partition(" ")
        base = os.path.basename(comm.strip())
        if base == "claude" or "/claude/versions/" in comm:
            return "claude"
        if base in ("codex", "agy"):
            return base
        if not ppid.strip().isdigit() or int(ppid) <= 1:
            return None
        pid = int(ppid)
    return None


def host_engine() -> Optional[str]:
    # The session env vars leak into nested agents (and into a tmux server started from one),
    # so they cannot decide alone when more than one is present.
    if os.environ.get("CODEX_SANDBOX"):
        return "codex"                    # Codex's seatbelt also forbids `ps`
    engine = _ancestor_engine()
    if engine:
        return engine
    present = [e for e, var in SESSION_ENV.items() if os.environ.get(var)]
    # Several may be live and writing concurrently. mtime cannot establish
    # which agent owns this invocation; require an explicit direction.
    return present[0] if len(present) == 1 else None


def current_session(engine: str) -> Optional[Path]:
    sid = os.environ.get(SESSION_ENV[engine])
    return find_session(engine, sid) if sid else None


def latest_session(engine: str, cwd: Optional[str]) -> Optional[Path]:
    if engine == "claude":
        root = CLAUDE_DIR / "projects"
        files = list((root / cc_project_dirname(cwd)).glob("*.jsonl")) if cwd else list(root.glob("*/*.jsonl"))
    elif engine == "codex":
        files = list(codex_rollouts())
        if cwd:
            files = [f for f in files if _codex_meta(f).get("cwd") == cwd]
    else:
        rows = agy_summary_rows()
        files = list((AGY_DIR / "conversations").glob("*.db"))
        # Top-level conversations only: subagents get their own conversation DBs too.
        files = [f for f in files if rows.get(f.stem, ("", "", "", "", 0))[4] == 0
                 and (not cwd or rows.get(f.stem, ("", "", "", ""))[3] == cwd)]
        return max(files, key=lambda f: agy_when(f, rows)) if files else None
    return max(files, key=mtime) if files else None


def _codex_meta(path: Path) -> dict:
    for obj in iter_jsonl(path):
        return (obj.get("payload") or {}) if obj.get("type") == "session_meta" else {}
    return {}


def load_hibernated() -> List[dict]:
    """Read Nexus Fleet hibernated session records (best-effort; empty if missing)."""
    if not HIBERNATED_FILE.is_file():
        return []
    try:
        data = json.loads(HIBERNATED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict) and isinstance(data.get("sessions"), list):
        return [x for x in data["sessions"] if isinstance(x, dict)]
    return []


def _hibernated_ts(raw) -> float:
    if isinstance(raw, (int, float)):
        return raw / 1000.0 if raw > 1e12 else float(raw)
    if isinstance(raw, str) and raw.strip():
        if raw.strip().isdigit():
            v = float(raw.strip())
            return v / 1000.0 if v > 1e12 else v
        t = parse_ts(raw)
        if t:
            return t.timestamp()
    return 0.0


def find_hibernated_by_name(name: str) -> Optional[dict]:
    matches = [r for r in load_hibernated() if r.get("name") == name and r.get("resumeTarget")]
    if not matches:
        return None
    matches.sort(key=lambda r: _hibernated_ts(r.get("hibernatedAt")), reverse=True)
    return matches[0]


def resolve_source(args, target: Optional[str]) -> Tuple[str, Path, bool, Optional[str], Optional[str]]:
    """(engine, transcript path, is-live, hint_cwd, hint_title).
    `target` is None for `switch`, whose target follows from the source."""
    if args.cwd:
        args.cwd = os.path.abspath(os.path.expanduser(args.cwd))
    live = False
    hint_cwd: Optional[str] = None
    hint_title: Optional[str] = None
    if args.source:
        p = Path(os.path.expanduser(args.source)).absolute()
        if p.is_file():
            engine = detect_engine(p)
        elif is_uuid(args.source):
            cands = [(e, find_session(e, args.source)) for e in ENGINES]
            cands = [(e, q) for e, q in cands if q]
            if not cands:
                die(f"找不到会话 {args.source}（查了 {CLAUDE_DIR}/projects、{CODEX_HOME}/sessions 和 "
                    f"{AGY_DIR}/conversations）")
            engine, p = cands[0]
        else:
            rec = find_hibernated_by_name(args.source)
            if not rec:
                die(f"--from 既不是文件、也不是 UUID，在休眠清单里也找不到同名记录: {args.source}")
            eng_hint = str(rec.get("agent") or "").lower()
            sid = str(rec.get("resumeTarget") or "")
            p_found = find_session(eng_hint, sid) if eng_hint in ENGINES else None
            if p_found is not None:
                engine, p = eng_hint, p_found
            else:
                cands = [(e, find_session(e, sid)) for e in ENGINES]
                cands = [(e, q) for e, q in cands if q]
                if not cands:
                    die(f"休眠记录 {args.source} 指向 {sid}，但找不到对应的会话文件")
                engine, p = cands[0]
            if isinstance(rec.get("cwd"), str) and rec["cwd"]:
                hint_cwd = rec["cwd"]
            if isinstance(rec.get("summary"), str) and rec["summary"]:
                hint_title = rec["summary"]
    elif args.latest:
        host = host_engine()
        # Default source for --latest: the engine we run in, unless that is the target;
        # then the target's usual partner (to-agy --latest = latest CC session).
        engine = args.src or (host if host and host != target else (DEFAULT_TARGET[target] if target else None))
        if engine is None:
            die("判断不出当前在哪个引擎里；用 --src claude|codex|agy 指明 --latest 找哪边的会话")
        p = latest_session(engine, args.cwd)
        if p is None:
            die(f"没找到 {ENGINE_NAME[engine]} 会话" + (f"（目录 {args.cwd}）" if args.cwd else ""))
    else:
        engine = host_engine()
        if engine is None:
            die("判断不出当前在 Claude Code、Codex 还是 agy 里；用 to-<目标> 并加 --from <id|路径|休眠名> 或 --latest")
        if engine == target:
            die(f"当前就在 {ENGINE_NAME[engine]} 里；要转别的会话用 --from <id|路径|休眠名> 或 --latest --src <来源>")
        p = current_session(engine)
        if p is None:
            die(f"没找到当前 {ENGINE_NAME[engine]} 会话（{SESSION_ENV[engine]} 未设置或文件不存在）；"
                "用 --from <id|路径|休眠名> 或 --latest")
        live = True
    if engine == target:
        die(f"{p} 本来就是 {ENGINE_NAME[engine]} 会话，来源和目标不能是同一个引擎")
    return engine, p, live, hint_cwd, hint_title


# ─────────────────────────── rendering + budget ───────────────────────────

def tools_block(tools: List[Tool], lim: dict, src: str, interrupted: bool) -> str:
    lines = [f"[原 {ENGINE_NAME[src]} 会话在这一步的工具调用 —— 已转成文本并截断，不是你在本会话执行的]"]
    for i, t in enumerate(tools, 1):
        args = clip(clean(t.args).strip(), lim["tin"])
        if "\n" in args:
            lines.append(f"{i}. {t.name}:")
            lines.append(indent_block(args))
        else:
            lines.append(f"{i}. {t.name}: {args}" if args else f"{i}. {t.name}")
        if t.output is None:
            lines.append("   → (没有结果记录)")
            continue
        out = clip(clean(SYS_REMINDER_RE.sub("", t.output)).strip(), lim["tout"])
        mark = "   → [错误] " if t.error else "   → "
        if not out:
            lines.append(mark + "(空)")
        else:
            first, _, rest = out.partition("\n")
            lines.append(mark + first)
            if rest:
                lines.append(indent_block(rest))
    if interrupted:
        lines.append("（这一轮被用户中断）")
    return wrap(TOOLS_TAG, "\n".join(lines))


def context_block(text: str, lim: dict) -> Optional[str]:
    text = clean(text).strip()
    m = HANDOFF_RE.match(text)
    if m:
        return wrap(m.group(1), clip(m.group(2).strip(), lim["carry"])) if lim["carry"] > 0 else None
    return wrap(CONTEXT_TAG, clip(text, lim["ctx"])) if lim["ctx"] > 0 else None


def summary_block(turn: Turn, src: str) -> Optional[str]:
    tools = [v for k, v in turn.items if k == "tool"]
    ctxs = [v for k, v in turn.items if k == "context"]
    parts = []
    if tools:
        counts = Counter(t.name for t in tools)
        paths = []
        for t in tools:
            for p in t.paths:
                if p not in paths:
                    paths.append(p)
        desc = ", ".join(f"{n}×{c}" for n, c in counts.most_common(8))
        s = f"这一轮原 {ENGINE_NAME[src]} agent 调用了 {len(tools)} 次工具（{desc}），细节因篇幅省略。"
        if paths:
            s += "涉及文件：" + ", ".join(paths[:8]) + (" 等" if len(paths) > 8 else "")
        parts.append(s)
    if ctxs:
        parts.append(f"另有 {len(ctxs)} 条系统/后台上下文已省略。")
    if turn.interrupted:
        parts.append("这一轮被用户中断。")
    return wrap(TOOLS_TAG, "\n".join(parts)) if parts else None


def render_turn(turn: Turn, level: int, src: str) -> List[Tuple[str, str]]:
    """Segments: ("user"|"assistant"|"hidden", text)."""
    if level >= DROPPED:
        return []
    lim = LEVELS[level]
    segs: List[Tuple[str, str]] = []

    def say(text: str) -> None:
        if segs and segs[-1][0] == "assistant":
            segs[-1] = ("assistant", segs[-1][1] + "\n\n" + text)
        else:
            segs.append(("assistant", text))

    if turn.user is not None:
        segs.append(("user", clip(turn.user, lim["user"])))
    if lim["tools"] == "full":
        pending: List[Tool] = []
        for kind, val in turn.items:
            if kind == "tool":
                pending.append(val)
                continue
            if pending:
                segs.append(("hidden", tools_block(pending, lim, src, False)))
                pending = []
            if kind == "text":
                say(clip(val, lim["asst"]))
            else:
                block = context_block(val, lim)
                if block:
                    segs.append(("hidden", block))
        if pending or turn.interrupted:
            if pending:
                segs.append(("hidden", tools_block(pending, lim, src, turn.interrupted)))
            else:
                segs.append(("hidden", wrap(TOOLS_TAG, "（这一轮被用户中断）")))
    else:
        block = summary_block(turn, src)
        if block:
            segs.append(("hidden", block))
        texts = [v for k, v in turn.items if k == "text"]
        if texts:
            say(clip("\n\n".join(texts), lim["asst"]))
    return segs


def seg_tokens(segs: List[Tuple[str, str]]) -> int:
    return sum(est_tokens(t) for _, t in segs)


def split_steps(turn: Turn) -> List[Turn]:
    """Cut a turn into steps — at every assistant text that follows tool calls, and every
    TOOLS_PER_STEP tool calls (Claude Code does not persist mid-turn text, so a long turn may
    have no text at all) — so one request with hundreds of tool calls condenses oldest-first."""
    steps, cur, ntools = [], Turn(user=turn.user, ts=turn.ts), 0
    for kind, val in turn.items:
        if (kind == "text" and ntools) or (kind == "tool" and ntools >= TOOLS_PER_STEP):
            steps.append(cur)
            cur, ntools = Turn(user=None, ts=turn.ts), 0
        cur.items.append((kind, val))
        ntools += kind == "tool"
    steps.append(cur)
    cur.interrupted = turn.interrupted
    return steps


def plan_levels(turns: List[Turn], src: str, budget: int, fixed: int):
    """Returns (units, levels, total): units are (turn index, step) in order."""
    units = [(ti, st) for ti, t in enumerate(turns) for st in split_steps(t)]
    n = len(units)
    levels = [0] * n
    cache = {}

    def cost(u: int, lv: int) -> int:
        if lv >= DROPPED:
            return 0
        if (u, lv) not in cache:
            cache[(u, lv)] = seg_tokens(render_turn(units[u][1], lv, src))
        return cache[(u, lv)]

    total = fixed + sum(cost(u, 0) for u in range(n))

    def raise_to(indices, lv) -> bool:
        nonlocal total
        for u in indices:
            if total <= budget:
                return True
            if levels[u] >= lv:
                continue
            total += cost(u, lv) - cost(u, levels[u])
            levels[u] = lv
        return total <= budget

    recent_start = max(0, n - KEEP_RECENT)
    by_turn = {}
    for u, (ti, _) in enumerate(units):
        by_turn.setdefault(ti, []).append(u)
    last = len(turns) - 1

    # 1. shorten, then summarise, the older steps
    for lv in range(1, DROPPED):
        if raise_to(range(recent_start), lv):
            return units, levels, total
    # 2. drop whole middle turns, oldest first (the opening request and the latest turn stay)
    for ti in range(1, last):
        if total <= budget or by_turn[ti][-1] >= recent_start:
            break
        if raise_to(by_turn[ti], DROPPED):
            return units, levels, total
    # 3. drop the middle steps of the first and the last turn (their first step carries the user message)
    middle = [u for ti in {0, last} for u in by_turn.get(ti, [])[1:] if u < recent_start]
    if raise_to(sorted(middle), DROPPED):
        return units, levels, total
    # 4. finally squeeze the recent steps, the very last one after everything else
    for lv in range(1, DROPPED):
        if raise_to(range(recent_start, n - 1), lv):
            return units, levels, total
    for lv in range(1, DROPPED):
        if raise_to([n - 1], lv):
            break
    return units, levels, total


@dataclass
class Block:
    ts: str
    segs: List[Tuple[str, str]]


def build_blocks(tr: Transcript, target: str, budget: int, note_extra: Tuple[str, ...] = ()) -> Tuple[List[Block], dict]:
    src = tr.engine
    pre_lim = dict(LEVELS[0], ctx=40000)            # compact summaries etc. before the first turn
    pre_segs = [("hidden", b) for b in (context_block(p, pre_lim) for p in tr.preamble) if b]
    fixed = seg_tokens(pre_segs) + 900      # + header note and closing marker
    units, levels, total = plan_levels(tr.turns, src, budget, fixed)

    per_turn = [[] for _ in tr.turns]           # levels of each turn's steps
    for (ti, _), lv in zip(units, levels):
        per_turn[ti].append(lv)

    blocks: List[Block] = []
    carry: List[Tuple[str, str]] = []
    run_start = None
    u = 0
    for ti, turn in enumerate(tr.turns):
        steps = units[u:u + len(per_turn[ti])]
        lvls = levels[u:u + len(per_turn[ti])]
        u += len(per_turn[ti])
        if all(lv >= DROPPED for lv in lvls):
            run_start = ti if run_start is None else run_start
            continue
        if run_start is not None:
            carry.append(("hidden", wrap(CONTEXT_TAG,
                f"[这里省略了第 {run_start + 1}–{ti} 轮对话（共 {ti - run_start} 轮），原文见迁移说明里的原始记录文件]")))
            run_start = None
        segs, skipped = list(carry), 0
        for (_, step), lv in zip(steps, lvls):
            if lv >= DROPPED:
                skipped += 1
                continue
            if skipped:
                segs.append(("hidden", wrap(CONTEXT_TAG, f"[这一轮中间省略了 {skipped} 个步骤，原文见原始记录文件]")))
                skipped = 0
            segs += render_turn(step, lv, src)
        if skipped:
            segs.append(("hidden", wrap(CONTEXT_TAG, f"[这一轮最后省略了 {skipped} 个步骤]")))
        blocks.append(Block(turn.ts, segs))
        carry = []

    def worst(lvls: List[int]) -> int:
        kept = [lv for lv in lvls if lv < DROPPED]
        if not kept:
            return DROPPED
        return 2 if len(kept) < len(lvls) else max(kept)

    status = [worst(lv) for lv in per_turn]
    stats = {
        "turns": len(tr.turns),
        "full": sum(1 for s in status if s == 0),
        "trimmed": sum(1 for s in status if s == 1),
        "condensed": sum(1 for s in status if s in (2, 3)),
        "omitted": sum(1 for s in status if s >= DROPPED),
        "tokens": total,
        "budget": budget,
        "tools": sum(1 for t in tr.turns for k, _ in t.items if k == "tool"),
    }
    header = header_note(tr, target, stats, note_extra)
    lead = [("hidden", header)] + pre_segs
    if blocks:
        blocks[0].segs = lead + blocks[0].segs
    else:
        blocks = [Block("", lead)]
    stats["tokens"] = sum(seg_tokens(b.segs) for b in blocks)
    return blocks, stats


SKILL_DIRS = {"claude": HOME / ".claude" / "skills", "codex": HOME / ".codex" / "skills",
              "agy": HOME / ".gemini" / "config" / "skills"}
TOOLS_HINT = {"claude": "Skill / Agent / TodoWrite", "codex": "exec / apply_patch / spawn_agent",
              "agy": "run_command / manage_task / invoke_subagent"}


def shared_skills(*engines: str) -> bool:
    dirs = [SKILL_DIRS[e] for e in engines]
    return all(d.exists() for d in dirs) and len({os.path.realpath(d) for d in dirs}) == 1


def collect_cc_project_context(src_cwd: str, target_cwd: str) -> Tuple[Optional[str], List[str]]:
    """Bridge Claude Code's project CLAUDE.md and per-cwd MEMORY.md into agy, which only auto-loads
    GEMINI.md / AGENTS.md. Returns (wrapped block or None, list of included source descriptions)."""
    dirs = []
    for d in (target_cwd, src_cwd):
        if d and os.path.isdir(d):
            rp = os.path.realpath(d)
            if rp not in [os.path.realpath(x) for x in dirs]:
                dirs.append(d)
    parts: List[str] = []
    included: List[str] = []
    seen_files: set = set()

    for d in dirs:
        dp = Path(d)
        # Skip CLAUDE.md only if GEMINI.md or AGENTS.md in the same dir resolves to the exact same file.
        agy_rule_reals = {
            os.path.realpath(dp / fn) for fn in ("GEMINI.md", "AGENTS.md") if (dp / fn).is_file()
        }
        claude_md = dp / "CLAUDE.md"
        if claude_md.is_file():
            rp = os.path.realpath(claude_md)
            if rp not in agy_rule_reals and rp not in seen_files:
                try:
                    txt = claude_md.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    txt = ""
                if txt:
                    seen_files.add(rp)
                    body = clip(txt, AGY_PROJECT_CTX_MAX_CHARS)
                    parts.append(f"### 项目规则（{claude_md}，agy 不会自动加载 CLAUDE.md，此处随迁移桥接）\n{body}")
                    included.append(str(claude_md))

        mem_dir = CLAUDE_DIR / "projects" / cc_project_dirname(d) / "memory"
        mem_md = mem_dir / "MEMORY.md"
        if mem_md.is_file():
            rp = os.path.realpath(mem_md)
            if rp not in seen_files:
                try:
                    txt = mem_md.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    txt = ""
                if txt:
                    seen_files.add(rp)
                    body = clip(txt, AGY_PROJECT_CTX_MAX_CHARS)
                    parts.append(f"### Claude 项目记忆索引（{mem_md}；其余记忆文件在 {mem_dir}，按需 read_file）\n{body}")
                    included.append(str(mem_md))

    if not parts:
        return None, []
    return wrap(PROJECT_CTX_TAG, "\n\n".join(parts)), included


def header_note(tr: Transcript, target: str, stats: dict, extra: Tuple[str, ...] = ()) -> str:
    src_name, dst_name = ENGINE_NAME[tr.engine], ENGINE_NAME[target]
    first = parse_ts(tr.turns[0].ts) if tr.turns else None
    last = parse_ts(tr.turns[-1].ts) if tr.turns else None
    span = ""
    if first and last:
        span = f"，{first.astimezone():%m-%d %H:%M} 至 {last.astimezone():%m-%d %H:%M}"
    if tr.engine == "agy":
        raw = f"- 原始记录：{tr.path}（agy 的 SQLite 会话库，内容是 protobuf，不能直接读）"
        if tr.readable:
            raw += f"；可读版本：{tr.readable}（agy 自己导出的 JSON Lines，可以 grep，可能缺最后一两步）"
    else:
        raw = f"- 原始记录：{tr.path}（完整未截断；需要被省略的细节时直接 grep 或读这个 jsonl）"
    if target == "agy":
        shown = (f"- 原对话按顺序回放在下面的 <{HISTORY_TAG}> 块里：【用户】【助手】段是原文，"
                 f"<{TOOLS_TAG}> 块是原 agent 的工具调用记录，已转成文本并截断，不是你在本会话执行的。")
    else:
        shown = (f"- 你看到的用户/助手消息是原对话原文。<{TOOLS_TAG}> 块是原 agent 的工具调用记录，"
                 "已转成文本并截断，不是你在本会话执行的，里面的调用 ID 无效。")
    turn_desc = f"{stats['turns']} 轮{span}" if stats["turns"] else "仅压缩摘要（压缩边界后暂无新轮次）"
    lines = [
        f"本会话从 {src_name} 迁移过来，现在由 {dst_name} 接着做。",
        f"- 原会话：{src_name} {tr.session_id}（{turn_desc}）",
        raw,
        f"- 工作目录：{tr.cwd}",
        shown,
        "- 原 agent 的推理过程无法迁移。文件、进程、远程机器的状态可能已经变化，动手前先重新核实。",
    ]
    if tr.pre_compact_recovered:
        lines.append("- 原会话尾部刚做过上下文压缩：本次已同时带上最新压缩摘要，并跨越该压缩边界找回了压缩前的最近对话轮次。")
    skills = ""
    if shared_skills(tr.engine, target):
        skills = f"；技能目录两边共享（{SKILL_DIRS[tr.engine]} 与 {SKILL_DIRS[target]} 指向同一处）"
    lines.append(f"- 原 agent 的部分工具（如 {TOOLS_HINT[tr.engine]}）你这边可能没有或用法不同{skills}。")
    if stats["omitted"] or stats["condensed"]:
        lines.append(f"- 为控制上下文长度：{stats['omitted']} 轮较早的对话整轮省略，"
                     f"{stats['condensed']} 轮只保留文字和工具摘要，{stats['trimmed']} 轮工具输出被进一步截短。")
    lines.extend(extra)
    return wrap(NOTE_TAG, "\n".join(lines))


# ─────────────────────────── writers ───────────────────────────

def marker_text(tr: Transcript, target: str, stats: dict) -> str:
    tools = "工具调用记录以文本形式附在上面" if target == "agy" else "工具调用记录已作为隐藏上下文附上"
    if stats["turns"]:
        lead = f"〔以上 {stats['turns']} 轮对话迁移自 {ENGINE_NAME[tr.engine]} 会话 {tr.session_id[:8]}；{tools}。"
    else:
        lead = f"〔以上压缩摘要迁移自 {ENGINE_NAME[tr.engine]} 会话 {tr.session_id[:8]}。"
    text = lead + f"从这里开始由 {ENGINE_NAME[target]} 接着做。"
    if stats.get("live"):
        # The last user turn of a live source is the switch request itself; it is done now.
        text += "最后那条切换请求已经完成，等用户的下一条指令。"
    return text + "〕"


def write_codex(tr: Transcript, blocks: List[Block], stats: dict, cwd: str, name: str, dry: bool) -> Tuple[str, Path]:
    tid = uuid7()
    now = dt.datetime.now().astimezone()
    path = CODEX_HOME / "sessions" / now.strftime("%Y/%m/%d") / f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{tid}.jsonl"
    lines = []

    def add(kind: str, payload: dict, t: dt.datetime) -> None:
        lines.append({"timestamp": iso_ms(t), "type": kind, "payload": payload})

    clock = Clock()
    t0 = clock(blocks[0].ts if blocks and blocks[0].ts else iso_ms(now))
    add("session_meta", {
        "session_id": tid, "id": tid, "timestamp": iso_ms(t0), "cwd": cwd,
        "originator": "codex-tui", "cli_version": codex_version(), "source": "cli",
        "thread_source": "user", "model_provider": codex_model_provider(),
    }, t0)

    def msg(role: str, text: str) -> dict:
        kind = "output_text" if role == "assistant" else "input_text"
        return {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}

    for i, blk in enumerate(blocks):
        turn_id = f"handoff-turn-{i + 1}"
        start = clock(blk.ts)
        add("event_msg", {"type": "task_started", "turn_id": turn_id, "started_at": int(start.timestamp()),
                          "model_context_window": None, "collaboration_mode_kind": "default"}, start)
        last_agent = None
        for kind, text in blk.segs:
            t = clock()
            if kind == "user":
                add("event_msg", {"type": "user_message", "message": text, "local_images": [], "text_elements": []}, t)
                add("response_item", msg("user", text), t)
            elif kind == "assistant":
                add("event_msg", {"type": "agent_message", "message": text, "phase": None, "memory_citation": None}, t)
                add("response_item", msg("assistant", text), t)
                last_agent = text
            else:
                add("response_item", msg("user", text), t)      # model-visible, not a UI turn item
        # The hand-off itself happens now: the last record carries the current time so the
        # thread sorts as most recent in the resume picker.
        end = clock(iso_ms(now) if i == len(blocks) - 1 else None)
        if i == len(blocks) - 1:
            marker = marker_text(tr, "codex", stats)
            add("event_msg", {"type": "agent_message", "message": marker, "phase": None, "memory_citation": None}, end)
            add("response_item", msg("assistant", marker), end)
            last_agent = marker
            usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0,
                     "reasoning_output_tokens": 0, "total_tokens": stats["tokens"]}
            add("event_msg", {"type": "token_count", "rate_limits": None, "info": {
                "total_token_usage": usage, "last_token_usage": usage, "model_context_window": None}}, end)
        add("event_msg", {"type": "task_complete", "turn_id": turn_id, "last_agent_message": last_agent,
                          "started_at": int(start.timestamp()), "completed_at": int(end.timestamp())}, end)

    if not dry:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as fh:
            for obj in lines:
                fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        if name:
            with open(CODEX_HOME / "session_index.jsonl", "a", encoding="utf-8") as fh:
                upd = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                fh.write(json.dumps({"id": tid, "thread_name": name, "updated_at": upd}, ensure_ascii=False) + "\n")
    return tid, path


def write_claude(tr: Transcript, blocks: List[Block], stats: dict, cwd: str, name: str, dry: bool) -> Tuple[str, Path]:
    sid = str(uuid.uuid4())
    path = CLAUDE_DIR / "projects" / cc_project_dirname(cwd) / f"{sid}.jsonl"
    version = claude_version()
    branch = run_quiet(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], timeout=3)
    # "<synthetic>" is skipped by Claude Code's resume-time model restore (a Codex model name
    # would trigger "could not be restored"); these messages are still sent to the API.
    model = "<synthetic>"
    entries = []
    parent = None
    clock = Clock()

    def emit(kind: str, text: str, raw_ts=None, usage_in: int = 0) -> None:
        nonlocal parent
        u = str(uuid.uuid4())
        if kind == "assistant":
            e = {"parentUuid": parent, "isSidechain": False, "message": {
                "model": model, "id": "msg_handoff_" + uuid.uuid4().hex[:24], "type": "message",
                "role": "assistant", "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": usage_in, "cache_creation_input_tokens": 0,
                          "cache_read_input_tokens": 0, "output_tokens": 0}},
                "type": "assistant"}
        else:
            e = {"parentUuid": parent, "isSidechain": False, "type": "user",
                 "message": {"role": "user", "content": text}}
            if kind == "hidden":
                e["isMeta"] = True        # sent to the model, hidden in the transcript UI
        e.update({"uuid": u, "timestamp": iso_ms(clock(raw_ts)), "userType": "external", "entrypoint": "cli",
                  "cwd": cwd, "sessionId": sid, "version": version})
        if branch:
            e["gitBranch"] = branch
        entries.append(e)
        parent = u

    for blk in blocks:
        for j, (kind, text) in enumerate(blk.segs):
            emit(kind, text, blk.ts if j == 0 else None)
    emit("assistant", marker_text(tr, "claude", stats), iso_ms(dt.datetime.now(dt.timezone.utc)),
         usage_in=stats["tokens"])
    if name:
        entries.append({"type": "ai-title", "aiTitle": name, "sessionId": sid})

    if not dry:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    return sid, path


PROMPT_KEEP_S = 7 * 86400      # unverified first-message files & overflow archives are kept a week


def _agy_clean_subject(name: str, tr: Transcript, cwd: str) -> str:
    base = re.sub(r"^(\[(?:cc|codex|agy)\]\s*)+", "", name or tr.title or "").strip()
    base = " ".join(base.split())[:80]
    # Drop slash commands ("/model", "/compact") and 1-2 char stub titles ("思考", "hi").
    if not base or base.startswith("/") or len(base) <= 2:
        return Path(cwd).name or "会话续接"
    return base


def agy_prompt_text(tr: Transcript, blocks: List[Block], stats: dict, nonce: str,
                    title: str = "", project_ctx: Optional[str] = None,
                    archive_path: Optional[Path] = None) -> str:
    """The whole replay as agy's first user message: subject heading, note, optional project context,
    fenced history, closing marker, and structured takeover confirmation prompt."""
    note, body = [], []
    end_tag = f"</{HISTORY_TAG}>"
    extra_note = f"- 迁移编号：{nonce}\n"
    if archive_path is not None:
        extra_note += f"- 完整回放档案：{archive_path}（首条消息超长已自动拆分，需要更早细节时用 read_file 查阅）\n"
    for blk in blocks:
        for kind, text in blk.segs:
            text = text.replace(end_tag, f"</{HISTORY_TAG}_>")     # keep the fence unambiguous
            if kind == "hidden" and text.startswith(f"<{NOTE_TAG}>"):
                note.append(text.replace(f"</{NOTE_TAG}>", f"{extra_note}</{NOTE_TAG}>"))
            elif kind == "user":
                body.append(f"【用户】\n{text}")
            elif kind == "assistant":
                body.append(f"【助手】\n{text}")
            else:
                body.append(text)
    parts: List[str] = []
    subject = _agy_clean_subject(title, tr, tr.cwd)
    if subject:
        # Putting the topic on line 1 prevents agy's title summarizer from turning the closing line
        # into a generic "收到，已接管会话。请指示。" title.
        parts.append(f"# 会话主题：{subject}")
    parts.extend(note)
    if project_ctx:
        parts.append(project_ctx.replace(end_tag, f"</{HISTORY_TAG}_>"))
    parts.append(f"<{HISTORY_TAG}>\n" + "\n\n".join(body) + f"\n{end_tag}")
    parts.append(marker_text(tr, "agy", stats))
    closing = (
        "以上是迁移上下文；当前进入接管确认阶段。请勿调用任何工具，用 3–5 行简明列出："
        "1) 当前项目与阶段；2) 最近完成的关键进展；3) 接下来的待办或待确认项，随后等待下一步指令。"
    )
    if archive_path is not None:
        closing += f"（更早的完整回放已存放在 {archive_path}，后续需要查阅时再调用 read_file。）"
    parts.append(closing)
    return "\n\n".join(parts)


def write_agy(tr: Transcript, blocks: List[Block], stats: dict, cwd: str, name: str, dry: bool,
              project_ctx: Optional[str] = None, note_extra: Tuple[str, ...] = ()) -> Tuple[str, Path, Optional[Path], str]:
    """agy cannot resume a foreign session: write the first message of a new conversation.
    If the rendered message exceeds macOS ARG_MAX safety cap (AGY_ARGV_MAX_BYTES), write the full
    replay to a persistent archive file and re-budget the inline prompt so argv never hits E2BIG.
    Returns (nonce, prompt_file, archive_file_or_None, prompt_text)."""
    nonce = uuid.uuid4().hex[:12]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = PROMPT_DIR / f"agy-{stamp}-{nonce}.md"
    archive_path: Optional[Path] = None
    full_text = agy_prompt_text(tr, blocks, stats, nonce, title=name, project_ctx=project_ctx)
    prompt_text = full_text

    if len(full_text.encode("utf-8")) > AGY_ARGV_MAX_BYTES:
        archive_path = PROMPT_DIR / f"agy-archive-{stamp}-{nonce}.md"
        # Re-budget inline prompt down until it comfortably fits inside AGY_ARGV_MAX_BYTES.
        for cap_budget in (140_000, 90_000, 50_000, 20_000):
            small_blocks, small_stats = build_blocks(tr, "agy", cap_budget, note_extra)
            small_stats["live"] = stats.get("live", False)
            cand = agy_prompt_text(tr, small_blocks, small_stats, nonce, title=name,
                                   project_ctx=project_ctx, archive_path=archive_path)
            prompt_text = cand
            if len(cand.encode("utf-8")) <= AGY_ARGV_MAX_BYTES:
                stats["inline_tokens"] = est_tokens(cand)
                stats["archive_split"] = True
                break
        if len(prompt_text.encode("utf-8")) > AGY_ARGV_MAX_BYTES:
            # Final hard byte guard so shell argv can never hit E2BIG.
            prompt_text = clip(prompt_text, AGY_ARGV_MAX_BYTES // 3)
            stats["inline_tokens"] = est_tokens(prompt_text)
            stats["archive_split"] = True

    if not dry:
        PROMPT_DIR.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for old in PROMPT_DIR.glob("agy-*.md"):            # verified prompt files are removed at once; archives stay 7d
            try:
                if now - old.stat().st_mtime > PROMPT_KEEP_S:
                    old.unlink()
            except OSError:
                pass
        if archive_path is not None:
            with open(archive_path, "x", encoding="utf-8") as fh:
                fh.write(full_text)
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(prompt_text)
    return nonce, path, archive_path, prompt_text


# ─────────────────────────── launching ───────────────────────────

LAUNCH_ALIAS = {"claude": "cc", "codex": "cx", "agy": "ca"}      # the user's own aliases, if defined
LAUNCH_BIN = {"claude": "claude", "codex": "codex", "agy": "agy"}


def launcher(target: str) -> str:
    env = os.environ.get(f"CC_SWITCH_{target.upper()}_CMD")
    if env:
        return env
    alias = LAUNCH_ALIAS[target]
    if shutil.which("zsh") and run_quiet(["zsh", "-ic", f"alias {alias}"], timeout=8):
        return alias
    return LAUNCH_BIN[target]


def _agy_extra_flags(cwd: Optional[str] = None, model: Optional[str] = None, effort: Optional[str] = None) -> str:
    flags: List[str] = []
    if cwd:
        # Passing --add-dir ensures agy records workspace_uris in conversation_summaries.db
        # even when created via --prompt-interactive.
        flags += ["--add-dir", shlex.quote(cwd)]
    if model:
        flags += ["--model", shlex.quote(model)]
    if effort:
        flags += ["--effort", shlex.quote(effort)]
    return (" " + " ".join(flags)) if flags else ""


def resume_cmd(target: str, sid: str, cmd: str, model: Optional[str] = None, effort: Optional[str] = None) -> str:
    if target == "agy":
        extra = _agy_extra_flags(model=model, effort=effort)
        return f"{cmd}{extra} --conversation {sid}"
    return {"codex": f"{cmd} resume {sid}", "claude": f"{cmd} --resume {sid}"}[target]


def agy_start_cmd(prompt: Path, cmd: str, cwd: Optional[str] = None,
                  model: Optional[str] = None, effort: Optional[str] = None) -> str:
    # The prompt goes through the shell, not tmux's argv (tmux caps a command at ~16 KB).
    extra = _agy_extra_flags(cwd=cwd, model=model, effort=effort)
    return f'{cmd}{extra} --prompt-interactive "$(cat {shlex.quote(str(prompt))})"'


def claude_dir_is_default() -> bool:
    return os.path.normpath(str(CLAUDE_DIR.absolute())) == os.path.normpath(str(HOME / ".claude"))


def home_env_shell() -> str:
    """Shell prefix that pins both homes for the launched agent (and anything it spawns).

    CC names its macOS keychain item "Claude Code-credentials" only while
    CLAUDE_CONFIG_DIR is unset; once it is set (even to ~/.claude) the name gets
    a sha256 suffix, i.e. a separate, logged-out identity that asks for /login.
    So the default Claude home is expressed by *unsetting* the variable, which
    also clears a stale value leaked from a long-lived tmux server or parent agent.
    """
    claude = ("unset CLAUDE_CONFIG_DIR" if claude_dir_is_default()
              else f"export CLAUDE_CONFIG_DIR={shlex.quote(str(CLAUDE_DIR.absolute()))}")
    return f"export CODEX_HOME={shlex.quote(str(CODEX_HOME.absolute()))}; {claude}"


def resume_shell(target: str, sid: str, cmd: str) -> str:
    # Use export rather than env <alias>: cc/cx/ca may be shell aliases.
    return f"{home_env_shell()}; {resume_cmd(target, sid, cmd)}"


def launch_tmux(target: str, sid: str, cwd: str, cmd: str, inner: Optional[str] = None) -> str:
    if not shutil.which("tmux"):
        die("没有 tmux，无法 --launch tmux")
    base = TMUX_PREFIX[target] + (re.sub(r"[^A-Za-z0-9_]", "-", Path(cwd).name) or "home")
    name, n = base, 2
    while subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True).returncode == 0:
        name, n = f"{base}-{n}", n + 1
    inner = inner or resume_shell(target, sid, cmd)
    shell = f"zsh -ic {shlex.quote(inner)}; exec zsh" if shutil.which("zsh") else f"{inner}; exec $SHELL"
    # Override even default homes: a long-lived server can retain test homes.
    # The default Claude home is never set here (see home_env_shell: setting it
    # logs CC out); the inner shell unsets any leaked value instead.
    env_args = ["-e", f"CODEX_HOME={CODEX_HOME.absolute()}"]
    if not claude_dir_is_default():
        env_args += ["-e", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR.absolute()}"]
    subprocess.run(["tmux", "new-session", "-d", "-s", name, "-c", cwd, *env_args, shell], check=True)
    return name


# ─────────────────────────── handoff check + retiring the old window ───────────────────────────

HANDOFF_MARKER = "〔以上"          # last line of the replayed transcript, see build_blocks
# Busy indicators: Codex "Working (12s • esc to interrupt)"; CC spinner "✶ Thinking… (4m 30s · ↓ 18k tokens)";
# agy footer "esc to cancel" OR Braille spinner ("⣷ Working..." / "⣽ ...") when custom statusLine hides the footer.
BUSY_RE = re.compile(r"esc to interrupt|esc to cancel|Working \(\d|…\s*\(\s*(?:\d+h\s*)?(?:\d+m\s*)?\d+s\b|[\u2801-\u28ff]\s+\S")
LOGGED_OUT_RE = re.compile(r"Not logged in|Please run /login|Invalid API key")
RETIRE_QUIET_CHECKS = 6          # × 5 s of no busy indicator before the old pane is closed
RETIRE_MAX_S = 6 * 3600          # not idle and free of dependents within 6 h → leave it alone


def capture(target: str, lines: int) -> Optional[str]:
    return run_quiet(["tmux", "capture-pane", "-p", "-J", "-t", target, "-S", f"-{lines}"], timeout=5)


def verify_tmux(target: str, name: str, timeout: float = 150) -> Tuple[bool, str]:
    """Wait until the new pane shows the end-of-handoff marker; a live process alone proves nothing."""
    deadline, skipped_update, where = time.time() + timeout, False, f"={name}:"
    while time.time() < deadline:
        time.sleep(3)
        pane = capture(where, 400)
        if pane is None:
            if run_quiet(["tmux", "has-session", "-t", f"={name}"], timeout=5) is None:
                return False, "新会话已退出"
            continue
        tail = "\n".join(pane.splitlines()[-40:])
        if target == "claude" and LOGGED_OUT_RE.search(tail):
            return False, "新窗口未登录，需要先在里面执行 /login"
        if HANDOFF_MARKER in pane:
            return True, ""
        if target == "codex" and not skipped_update and "Update available" in tail:
            # Unrelated to the handoff; "2" = Skip once. Upgrading stays the user's call.
            subprocess.run(["tmux", "send-keys", "-t", where, "2"], capture_output=True)
            skipped_update = True
    return False, f"{int(timeout)} 秒内没看到迁移结尾标记，去新窗口看一眼"


def _agy_is_final_reply(top: dict) -> bool:
    """True only for a final text-bearing PLANNER response with no pending tool calls."""
    body = pb_msg(top, AGY_PAYLOAD[AGY_PLANNER])
    if body.get(7):
        return False
    return bool((pb_str(body, 8) or pb_str(body, 1)).strip())


def agy_handoff_conversation(nonce: str, since: float) -> Tuple[Optional[str], bool]:
    """(id of the agy conversation whose first message carries `nonce`, has agy answered it).
    agy's first message echoes the marker line into the pane, so the pane proves nothing;
    the conversation DB does."""
    dbs = [d for d in (AGY_DIR / "conversations").glob("*.db") if mtime(d) >= since]
    for db in sorted(dbs, key=mtime, reverse=True):
        try:
            steps = agy_steps(db)
        except sqlite3.Error:
            continue
        first = next((i for i, (_, st, _, _) in enumerate(steps) if st == AGY_USER_INPUT), None)
        if first is None or nonce not in agy_user_text(pb_msg(steps[first][3], 19)):
            continue
        replied = any(
            st == AGY_PLANNER and status == AGY_DONE and _agy_is_final_reply(top)
            for _, st, status, top in steps[first + 1:]
        )
        return db.stem, replied
    return None, False


def agy_handoff_error(cid: str) -> str:
    """Return error message if conversation `cid` recorded an AGY_ERROR step after its first user input."""
    db = find_agy_session(cid)
    if db is None:
        return ""
    try:
        steps = agy_steps(db)
    except sqlite3.Error:
        return ""
    first = next((i for i, (_, st, _, _) in enumerate(steps) if st == AGY_USER_INPUT), None)
    if first is None:
        return ""
    for _, st, _, top in steps[first + 1:]:
        if st == AGY_ERROR:
            err = pb_msg(pb_msg(top, AGY_PAYLOAD[AGY_ERROR]), 3)
            return pb_str(err, 1) or pb_str(err, 2) or pb_str(err, 9) or "agy 发生错误"
    return ""


AGY_TRUST_RE = re.compile(r"Do you trust the contents of this project\?")
AGY_FATAL_SCREEN_RE = re.compile(r"Not logged in|Sign in with Google|5-hour usage limit reached|Organization prepaid AI credits are empty")


def verify_agy(name: str, nonce: str, since: float, timeout: float = 150) -> Tuple[bool, Optional[str], str, bool]:
    """(answered, conversation id, note, trust prompt confirmed on the user's behalf).

    agy trusts workspaces by exact path, so a directory it has not opened before brings
    up "Do you trust the contents of this project?" even though the moved session was
    already working there; the highlighted default ("Yes") is confirmed once."""
    deadline, cid, trusted, asking = time.time() + timeout, None, False, False
    where = f"={name}:"
    while time.time() < deadline:
        time.sleep(3)
        screen = run_quiet(["tmux", "capture-pane", "-p", "-J", "-t", where], timeout=5) or ""
        asking = bool(AGY_TRUST_RE.search(screen))
        if asking and not trusted and re.search(r">\s*Yes, I trust this folder", screen):
            subprocess.run(["tmux", "send-keys", "-t", where, "Enter"], capture_output=True)
            trusted = True
            continue
        cid, replied = agy_handoff_conversation(nonce, since)
        if replied and not asking:
            return True, cid, "", trusted
        if cid and not replied and not asking:
            err_msg = agy_handoff_error(cid)
            if err_msg:
                return False, cid, f"agy 报错：{err_msg[:160]}", trusted
        if not asking and AGY_FATAL_SCREEN_RE.search(screen):
            m = AGY_FATAL_SCREEN_RE.search(screen)
            return False, cid, f"agy 界面提示异常（{m.group(0)}），去新窗口看一眼", trusted
        if run_quiet(["tmux", "has-session", "-t", f"={name}"], timeout=5) is None:
            return False, cid, "新会话已退出", trusted
    why = ("agy 还在问是否信任这个目录" if asking else
           "agy 还没回复第一条消息" if cid else "agy 没有建出带这次迁移编号的会话")
    return False, cid, f"{int(timeout)} 秒内{why}，去新窗口看一眼", trusted


def rename_agy_tmux(name: str, title: str, cid: Optional[str] = None) -> bool:
    """Use agy's official TUI /rename command once the first turn is idle so conversation_summaries.db
    and Nexus Fleet show the real session title instead of a generic takeover reply."""
    clean_title = " ".join((title or "").split()).lstrip("/")[:80].strip()
    if not clean_title:
        return False
    where = f"={name}:"
    # Wait briefly for the UI footer to settle out of busy state before typing /rename.
    for _ in range(6):
        tail = "\n".join((capture(where, 12) or "").splitlines()[-6:])
        if not BUSY_RE.search(tail):
            break
        time.sleep(1)
    else:
        return False
    subprocess.run(["tmux", "send-keys", "-t", where, "-l", f"/rename {clean_title}"], capture_output=True)
    time.sleep(0.25)
    subprocess.run(["tmux", "send-keys", "-t", where, "Enter"], capture_output=True)
    for _ in range(5):
        time.sleep(0.8)
        tail = "\n".join((capture(where, 15) or "").splitlines()[-8:])
        if "Conversation renamed to:" in tail:
            return True
        if cid and agy_summary_rows().get(cid, ("",))[0] == clean_title:
            return True
    return False


def source_pane() -> Optional[str]:
    """The tmux pane hosting this agent, only if its shell really is our ancestor (TMUX_PANE leaks)."""
    pane = os.environ.get("TMUX_PANE") or ""
    if not re.fullmatch(r"%\d+", pane):
        return None
    pid = run_quiet(["tmux", "display-message", "-p", "-t", pane, "#{pane_pid}"], timeout=5)
    if not pid or not pid.isdigit():
        return None
    cur = os.getppid()
    for _ in range(60):
        if cur == int(pid):
            return pane
        out = run_quiet(["ps", "-o", "ppid=", "-p", str(cur)], timeout=3)
        if not out or not out.strip().isdigit() or int(out) <= 1:
            return None
        cur = int(out)
    return None


def window_dependents(pane: str, exclude: Tuple[int, ...] = (), spare: Optional[str] = None) -> List[str]:
    """Background jobs outside the old pane that still address it (pane id or session name in
    their arguments, or in a small JSON config named on their command line). Closing the
    window would silently break them, e.g. a scheduled wake pinned to the old agent's pane.
    Arguments only: environments carry tokens and are never read or printed.

    `spare` is the tmux session of the new agent: its processes are the destination, not a
    dependent, though they may name the old window (agy takes the whole replayed history,
    old session names included, as its first argument)."""
    info = run_quiet(["tmux", "display-message", "-p", "-t", pane, "#{session_name}\t#{pane_pid}"], timeout=5)
    out = run_quiet(["ps", "-ww", "-A", "-o", "pid=,ppid=,command="], timeout=15)
    if not info or out is None:
        return ["（查不了进程表，保守起见当作有依赖）"]
    session, root = info.split("\t")
    procs = []
    for line in out.splitlines():
        f = line.split(None, 2)
        if len(f) == 3 and f[0].isdigit() and f[1].isdigit():
            procs.append((int(f[0]), int(f[1]), f[2]))

    def tree_of(roots: set) -> set:
        tree, grew = set(roots), True
        while grew:
            grew = False
            for pid, ppid, _ in procs:
                if ppid in tree and pid not in tree:
                    tree.add(pid); grew = True
        return tree

    # The pane's own processes go away with it by design.
    tree = tree_of({int(root)} if root.isdigit() else set())
    if spare:
        roots = run_quiet(["tmux", "list-panes", "-s", "-t", f"={spare}", "-F", "#{pane_pid}"], timeout=5) or ""
        tree |= tree_of({int(x) for x in roots.split() if x.isdigit()})
    hit = re.compile(rf"(?<![\w%]){re.escape(pane)}(?!\d)|(?<![\w.-]){re.escape(session)}(?![\w.-])")
    found = []
    for pid, _, cmd in procs:
        if pid in tree or pid in exclude or pid == os.getpid() or re.match(r"(\S*/)?tmux\s", cmd):
            continue                 # tmux clients viewing the window are moved, not lost
        why = hit.search(cmd)
        if not why:
            for tok in re.findall(r"(/[^\s'\"]+\.json)\b", cmd):
                try:
                    if os.path.getsize(tok) < 256_000 and hit.search(Path(tok).read_text(errors="replace")):
                        why = True
                        break
                except OSError:
                    continue
        if why:
            found.append(f"{pid} {cmd[:160]}")
    return found


def spawn_retire(pane: str, dest: str) -> None:
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "_retire", "--pane", pane, "--to", dest],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def cmd_retire(args) -> None:
    """Detached: close the old agent's pane once its final reply is done.

    The transcript stays on disk (resumable); only the live window goes, so two
    copies of the same agent never keep running side by side. Viewers attached to
    a session that will vanish are moved to the new one first."""
    pane, dest = args.pane, args.to
    start, quiet = time.time(), 0
    time.sleep(20)
    while True:
        out = capture(pane, 15)
        if out is None:
            return                                   # already gone
        quiet = 0 if BUSY_RE.search(out) else quiet + 1
        if quiet >= RETIRE_QUIET_CHECKS:
            if not window_dependents(pane, spare=dest):
                break
            quiet = 0                                # wait for the new agent to re-point them
            time.sleep(55)
        if time.time() - start > RETIRE_MAX_S:
            return
        time.sleep(5)
    info = run_quiet(["tmux", "display-message", "-p", "-t", pane,
                      "#{session_name}\t#{session_windows}\t#{window_panes}"], timeout=5) or ""
    parts = info.split("\t")
    if len(parts) == 3 and parts[1] == "1" and parts[2] == "1":
        clients = run_quiet(["tmux", "list-clients", "-t", f"={parts[0]}", "-F", "#{client_name}"], timeout=5) or ""
        for client in clients.splitlines():
            run_quiet(["tmux", "switch-client", "-c", client, "-t", f"={dest}"], timeout=5)
    run_quiet(["tmux", "kill-pane", "-t", pane], timeout=5)


# ─────────────────────────── commands ───────────────────────────

def load(engine: str, path: Path, pre_compact_mode: str = "never") -> Transcript:
    if engine == "claude":
        return load_claude(path, pre_compact_mode=pre_compact_mode)
    return {"codex": load_codex, "agy": load_agy}[engine](path)


def dump_markdown(blocks: List[Block], out: Path) -> None:
    with open(out, "w", encoding="utf-8") as fh:
        for i, blk in enumerate(blocks, 1):
            fh.write(f"\n\n## block {i}  ({blk.ts})\n")
            for kind, text in blk.segs:
                fh.write(f"\n### [{kind}]\n{text}\n")


def cmd_convert(args, target: Optional[str]) -> None:
    src_engine, src_path, live, hint_cwd, hint_title = resolve_source(args, target)
    target = target or args.to or default_target(src_engine)
    if target == src_engine:
        die(f"来源本来就是 {ENGINE_NAME[target]} 会话，--to 要选另一个引擎")
    if args.before_compact:
        pre_mode = "always"
    elif args.no_before_compact:
        pre_mode = "never"
    else:
        # For CC -> agy, if the CC session was just compacted (0 turns after compact_boundary),
        # automatically recover pre-compact turns alongside the compact summary.
        pre_mode = "if_empty" if (src_engine == "claude" and target == "agy") else "never"
    tr = load(src_engine, src_path, pre_compact_mode=pre_mode)
    if not tr.turns and not tr.preamble:
        die(f"{src_path} 里没有可迁移的对话")
    if not tr.title and hint_title:
        tr.title = hint_title
    src_cwd = tr.cwd
    cwd = os.path.abspath(os.path.expanduser(args.target_cwd or hint_cwd or tr.cwd))
    if not os.path.isdir(cwd):
        print(f"提示: 工作目录 {cwd} 不存在，改用 {HOME}", file=sys.stderr)
        cwd = str(HOME)
    tr.cwd = cwd
    budget = args.budget or DEFAULT_BUDGET[target]
    # Jobs that address the old window by pane/session do not follow the conversation;
    # tell the new agent up front (and the old window stays open until they are re-pointed).
    pane = source_pane() if live and args.launch == "tmux" and not args.dry_run else None
    dependents = window_dependents(pane) if pane else []
    note_extra = ()
    if dependents:
        note_extra = (f"- 原窗口（tmux 窗格 {pane}）上还挂着下面这些后台任务，它们按窗格号或会话名指向原窗口，"
                      "不会自动转给你：需要的就改成指向本窗口，确认作废的告诉用户。全部处理掉之前原窗口不会自动关闭。",
                      *(f"  - {d}" for d in dependents))
    project_ctx, project_ctx_files = (None, [])
    if src_engine == "claude" and target == "agy" and not args.no_project_context:
        project_ctx, project_ctx_files = collect_cc_project_context(src_cwd, cwd)
    blocks, stats = build_blocks(tr, target, budget, note_extra)
    stats["live"] = live
    stats["pre_compact_recovered"] = tr.pre_compact_recovered
    stats["project_context_files"] = project_ctx_files
    base_title = re.sub(r"^(\[(?:cc|codex|agy)\]\s*)+", "", tr.title or "")     # no [codex] [cc] stacking
    name = args.name if args.name is not None else (f"{TITLE_TAG[src_engine]} {base_title}" if base_title else "")
    name = " ".join(name.split())[:100]

    prompt_file, archive_file, nonce, prompt_text = None, None, None, None
    new_id, new_path = None, None
    try:
        if target == "agy":
            nonce, prompt_file, archive_file, prompt_text = write_agy(
                tr, blocks, stats, cwd, name, args.dry_run,
                project_ctx=project_ctx, note_extra=note_extra,
            )
        else:
            writer = {"codex": write_codex, "claude": write_claude}[target]
            new_id, new_path = writer(tr, blocks, stats, cwd, name, args.dry_run)
    except PermissionError as e:
        die(f"写入被拒绝（{e.filename}）。在 Codex 沙箱里需要完全访问权限才能写另一边的会话目录："
            "用 cx（--dangerously-bypass-approvals-and-sandbox）运行，或让 Codex 提权执行这条命令")
    if args.dump:
        if target == "agy":
            Path(args.dump).write_text(prompt_text or "", encoding="utf-8")
        else:
            dump_markdown(blocks, Path(args.dump))

    cmd = launcher(target)
    model = args.model if target == "agy" else None
    effort = args.effort if target == "agy" else None
    start = (f"{home_env_shell()}; {agy_start_cmd(prompt_file, cmd, cwd=cwd, model=model, effort=effort)}"
             if target == "agy" else None)
    resume = f"cd {shlex.quote(cwd)} && ( {start or resume_shell(target, new_id, cmd)} )"
    tmux_name, verified, verify_note, retiring, auto_trusted, renamed = None, None, "", None, False, False
    if args.launch == "tmux" and not args.dry_run:
        since = time.time() - 2
        try:
            tmux_name = launch_tmux(target, new_id, cwd, cmd, inner=start)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f"提示: tmux 拉起失败（{e}），" + ("首条消息文件" if target == "agy" else "会话文件") +
                  "已写好，手动运行上面的续上命令即可", file=sys.stderr)
    if tmux_name:
        if target == "agy":
            verified, new_id, verify_note, auto_trusted = verify_agy(tmux_name, nonce, since)
            if new_id:
                new_path = AGY_DIR / "conversations" / f"{new_id}.db"
                resume = f"cd {shlex.quote(cwd)} && ( {home_env_shell()}; {resume_cmd(target, new_id, cmd, model=model, effort=effort)} )"
            if verified:
                # Only inject TUI /rename when the user explicitly passed --name:
                # otherwise let agy auto-name cleanly without popping up /rename in the pane
                # or stamping stale CC titles (like "/model" or weeks-old ai-titles).
                if args.name:
                    renamed = rename_agy_tmux(tmux_name, name, cid=new_id)
                try:
                    prompt_file.unlink()            # now part of agy's own conversation DB (archive stays 7d)
                except OSError:
                    pass
        else:
            verified, verify_note = verify_tmux(target, tmux_name)
        # Moving, not forking: only the live session that ran this switch, and only once
        # the other side has provably resumed. --keep-source keeps both running.
        if verified and live and not args.keep_source:
            retiring = pane
            if retiring:
                spawn_retire(retiring, tmux_name)

    result = {
        "source": {"engine": src_engine, "id": tr.session_id, "path": str(src_path), "title": tr.title},
        "target": {"engine": target, "id": new_id, "path": str(new_path) if new_path else None, "cwd": cwd,
                   "name": name, "prompt_file": str(prompt_file) if prompt_file else None,
                   "archive_file": str(archive_file) if archive_file else None},
        "stats": stats, "resume": resume, "tmux_session": tmux_name, "dry_run": bool(args.dry_run),
        "verified": verified, "verify_note": verify_note, "source_pane_retiring": retiring,
        "source_dependents": dependents, "agy_trust_confirmed": auto_trusted, "agy_renamed": renamed,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    s = stats
    print(f"{'[dry-run] ' if args.dry_run else ''}{ENGINE_NAME[src_engine]} → {ENGINE_NAME[target]}")
    print(f"  来源  {tr.session_id}  {src_path}")
    print(f"  内容  {s['turns']} 轮 / {s['tools']} 次工具调用；完整 {s['full']}，工具截短 {s['trimmed']}，"
          f"只留摘要 {s['condensed']}，整轮省略 {s['omitted']}"
          + ("（已跨压缩边界找回压缩前轮次）" if s.get("pre_compact_recovered") else ""))
    print(f"  体积  约 {s['tokens'] / 1000:.1f}k tokens（预算 {s['budget'] // 1000}k）")
    if project_ctx_files:
        print("  桥接  " + "、".join(project_ctx_files))
    if archive_file:
        print(f"  档案  {archive_file}（首条消息超 {AGY_ARGV_MAX_BYTES // 1024}KB，完整回放已留档供 read_file）")
    if new_id:
        print(f"  新会话 {new_id}  {new_path}")
    elif target == "agy" and args.dry_run:
        print("  首条消息 dry-run 不写文件" + (f"；原文已写到 {args.dump}" if args.dump else "，加 --dump 看原文"))
    elif target == "agy":
        print(f"  首条消息 {prompt_file}（agy 开始处理后才有会话 id）")
    print(f"  续上  {resume}")
    if tmux_name:
        print(f"  已在 tmux 会话 {tmux_name} 里拉起：tmux a -t {tmux_name}")
        ok_text = ("已接上（agy 已回复迁移过来的第一条消息）" if target == "agy"
                   else "已续上（新窗口里能看到迁移结尾那行）")
        print("  核实  " + (ok_text if verified else f"未确认：{verify_note}"))
        if renamed:
            print(f"  标题  已通过 /rename 设为 {name}")
        if auto_trusted:
            print(f"  信任  agy 第一次在 {cwd} 打开，问了是否信任这个目录；原会话就在这里工作，已代为选 Yes")
        if retiring and dependents:
            print(f"  原窗口 {retiring} 暂不关闭：下面这些后台任务还指向它，关了会静默失效。"
                  f"让 {tmux_name} 里的新会话把它们改指向自己（或确认作废）后，原窗口会自动关闭：")
            for d in dependents:
                print(f"      {d}")
        elif retiring:
            print(f"  原窗口 {retiring} 等这一轮回复结束、空闲 30 秒后自动关闭，看着它的终端会跳到 {tmux_name}；"
                  "会话记录保留在磁盘上，随时能 --resume")
        elif live and not args.keep_source:
            print("  原窗口  没有自动关闭（" + ("新会话未核实" if not verified else "找不到所在 tmux 窗口") +
                  "），确认新窗口没问题后手动关掉，免得两个同样的 agent 同时在跑")


def session_title_quick(engine: str, path: Path) -> Tuple[str, str]:
    """(cwd, title) from the first few hundred lines — cheap enough for listings."""
    cwd, title = "", ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh):
            if n > 400:
                break
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if engine == "codex":
                p = o.get("payload") or {}
                if o.get("type") == "session_meta":
                    cwd = p.get("cwd") or ""
                    title = codex_thread_name(str(p.get("id"))) or ""
                    if title:
                        break
                elif o.get("type") == "event_msg" and not title:
                    if p.get("type") == "user_message":
                        title = p.get("message") or ""
                    elif p.get("type") == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
                        title = codex_user_item_text(p["item"])
                    if title:
                        break
            else:
                cwd = cwd or o.get("cwd") or ""
                if o.get("type") in ("ai-title", "custom-title"):
                    title = o.get("aiTitle") or o.get("customTitle") or title
                elif o.get("type") == "user" and not title and not o.get("isMeta"):
                    blocks = cc_blocks((o.get("message") or {}).get("content"))
                    if blocks and not any(b.get("type") == "tool_result" for b in blocks):
                        kind, clean = cc_classify_user_text("\n".join(b.get("text") or "" for b in blocks))
                        if kind == "user":
                            title = clean
    return cwd, " ".join(title.split())[:70]


def cmd_list(args) -> None:
    hib_recs = load_hibernated()
    if args.hibernated:
        recs = sorted(hib_recs, key=lambda r: _hibernated_ts(r.get("hibernatedAt")), reverse=True)
        shown = 0
        for r in recs:
            eng = str(r.get("agent") or "claude").lower()
            if args.engine != "all" and eng != args.engine:
                continue
            cwd = str(r.get("cwd") or "")
            if args.cwd and os.path.abspath(os.path.expanduser(args.cwd)) != cwd:
                continue
            sid = str(r.get("resumeTarget") or "")
            name = str(r.get("name") or "")
            ts_val = _hibernated_ts(r.get("hibernatedAt"))
            when = dt.datetime.fromtimestamp(ts_val).strftime("%m-%d %H:%M") if ts_val else "----- -----"
            summary = " ".join(str(r.get("summary") or "").split())[:60]
            print(f"{when}  {eng:6}  {name:24}  {sid}  {cwd}  {summary}")
            shown += 1
            if shown >= args.n:
                break
        return

    hib_by_sid = {}
    for r in hib_recs:
        rt = r.get("resumeTarget")
        if rt and r.get("name") and rt not in hib_by_sid:
            hib_by_sid[rt] = r["name"]

    rows = []
    if args.engine in ("claude", "all"):
        rows += [("claude", p) for p in (CLAUDE_DIR / "projects").glob("*/*.jsonl")]
    if args.engine in ("codex", "all"):
        rows += [("codex", p) for p in codex_rollouts()]
    agy = {}
    if args.engine in ("agy", "all"):
        agy = agy_summary_rows()
        # Subagent conversations get their own DBs; only top-level ones are worth switching.
        rows += [("agy", p) for p in (AGY_DIR / "conversations").glob("*.db")
                 if agy.get(p.stem, ("", "", "", "", 0))[4] == 0]
    when_of = {p: agy_when(p, agy) if e == "agy" else mtime(p) for e, p in rows}
    rows.sort(key=lambda r: when_of[r[1]], reverse=True)
    shown = 0
    for engine, p in rows:
        if engine == "agy":
            title, preview, _, cwd, _ = agy.get(p.stem, ("", "", "", "", 0))
            title, sid = " ".join((title or preview).split())[:70], p.stem
        else:
            cwd, title = session_title_quick(engine, p)
            sid = p.stem if engine == "claude" else codex_session_id(p)
        if args.cwd and os.path.abspath(os.path.expanduser(args.cwd)) != cwd:
            continue
        when = dt.datetime.fromtimestamp(when_of[p]).strftime("%m-%d %H:%M")
        htag = f"  [休眠:{hib_by_sid[sid]}]" if sid in hib_by_sid else ""
        print(f"{when}  {engine:6}  {sid}  {cwd}  {title}{htag}")
        shown += 1
        if shown >= args.n:
            break


def main() -> None:
    global CLAUDE_DIR, CODEX_HOME, AGY_DIR, PROMPT_DIR, HIBERNATED_FILE
    ap = argparse.ArgumentParser(description="在 Claude Code、Codex 和 Antigravity (agy) 之间迁移会话")
    ap.add_argument("--claude-dir", help=f"Claude Code 配置目录（默认 {CLAUDE_DIR}）")
    ap.add_argument("--codex-home", help=f"Codex home（默认 {CODEX_HOME}）")
    ap.add_argument("--agy-dir", help=f"agy 数据目录（默认 {AGY_DIR}）")
    ap.add_argument("--prompt-dir", help=f"转到 agy 时首条消息文件放哪（默认 {PROMPT_DIR}）")
    ap.add_argument("--hibernated-file", help=f"Nexus 休眠记录文件路径（默认 {HIBERNATED_FILE}）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def conv(p, switch=False):
        p.add_argument("--from", dest="source", help="来源会话 id、jsonl / agy .db 路径，或休眠记录名（默认：当前所在会话）")
        p.add_argument("--latest", action="store_true", help="用来源一侧最近的会话（可配 --cwd 过滤）")
        p.add_argument("--src", choices=ENGINES, help="配合 --latest：找哪个引擎的会话（默认当前所在引擎）")
        p.add_argument("--cwd", help="配合 --latest：只看这个目录的会话")
        if switch:
            p.add_argument("--to", choices=ENGINES,
                           help="目标引擎（默认：Claude Code → agy，agy / Codex → Claude Code）")
        p.add_argument("--target-cwd", help="新会话的工作目录（默认沿用原会话）")
        p.add_argument("--budget", type=int, help="回放历史的 token 预算（默认 codex 80000 / claude 120000 / agy 120000）")
        p.add_argument("--name", help="新会话标题（默认 [cc]/[codex]/[agy] + 原标题；agy 仅在显式传 --name 时才调用 /rename，否则自动起名）")
        p.add_argument("--model", help="目标为 agy 时指定模型（如 gemini-4-neon-high）")
        p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="目标为 agy 时指定推理强度")
        p.add_argument("--before-compact", action="store_true",
                       help="来源为 CC 时强行跨越最近一次 compact_boundary，同时带出压缩前轮次")
        p.add_argument("--no-before-compact", action="store_true",
                       help="来源为 CC 时严守最近一次 compact_boundary（即使压缩后为 0 轮也不回溯）")
        p.add_argument("--no-project-context", action="store_true",
                       help="CC → agy 时不自动桥接项目 CLAUDE.md 与 Claude MEMORY.md")
        p.add_argument("--launch", choices=["tmux", "none"], default="none", help="tmux=在新的后台 tmux 会话里直接续上")
        p.add_argument("--keep-source", action="store_true",
                       help="新会话核实续上后，原窗口默认在回复结束后自动关闭；加这个就保留（两边分叉各走各的）")
        p.add_argument("--dry-run", action="store_true", help="只统计不写文件")
        p.add_argument("--dump", help="把回放内容写成 markdown 便于检查（目标是 agy 时写的是首条消息原文）")
        p.add_argument("--json", action="store_true", help="输出 JSON")

    conv(sub.add_parser("switch", help="把当前所在会话切到另一个引擎（默认 Claude Code → agy，agy/Codex → Claude Code）"),
         switch=True)
    conv(sub.add_parser("to-codex", help="Claude Code / agy 会话 → Codex"))
    conv(sub.add_parser("to-claude", help="Codex / agy 会话 → Claude Code"))
    conv(sub.add_parser("to-agy", help="Claude Code / Codex 会话 → agy（文本回放成新会话的第一条消息）"))
    lp = sub.add_parser("list", help="列出三个引擎最近的会话")
    lp.add_argument("--engine", choices=[*ENGINES, "all"], default="all")
    lp.add_argument("-n", type=int, default=15)
    lp.add_argument("--cwd")
    lp.add_argument("--hibernated", action="store_true", help="只列出 Nexus 休眠记录中的可切换会话")
    rp = sub.add_parser("_retire", help="（内部）切换成功后关闭原窗口")
    rp.add_argument("--pane", required=True)
    rp.add_argument("--to", required=True)

    args = ap.parse_args()
    if args.claude_dir:
        CLAUDE_DIR = Path(os.path.expanduser(args.claude_dir))
    if args.codex_home:
        CODEX_HOME = Path(os.path.expanduser(args.codex_home))
    if args.agy_dir:
        AGY_DIR = Path(os.path.expanduser(args.agy_dir))
    if args.prompt_dir:
        PROMPT_DIR = Path(os.path.expanduser(args.prompt_dir))
    if args.hibernated_file:
        HIBERNATED_FILE = Path(os.path.expanduser(args.hibernated_file))
    if args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "_retire":
        cmd_retire(args)
    elif args.cmd == "switch":
        cmd_convert(args, None)
    else:
        cmd_convert(args, args.cmd[len("to-"):])


if __name__ == "__main__":
    main()
