#!/usr/bin/env python3
"""cc-codex-switch: move a conversation between Claude Code and Codex.

Reads the source transcript, normalises it into turns, and writes a native,
resumable session for the other engine:

  Claude Code -> Codex   rollout file in the layout Codex's own external-agent
                         importer writes (codex-rs external-agent-migration,
                         rust-v0.153.4): session_meta, then per turn
                         task_started / user_message / agent_message /
                         task_complete events plus the matching response_items.
                         `codex resume <id>` finds it by filename and repairs
                         its state DB row itself.
  Codex -> Claude Code   parentUuid-chained user/assistant entries under
                         ~/.claude/projects/<sanitised cwd>/<uuid>.jsonl, the
                         shape Claude Code 2.1.x's transcript loader resumes.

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
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")

ENGINE_NAME = {"claude": "Claude Code", "codex": "Codex"}
OTHER = {"claude": "codex", "codex": "claude"}

TOOLS_TAG = "external_handoff_tools"
NOTE_TAG = "external_handoff_note"
CONTEXT_TAG = "external_handoff_context"
HANDOFF_RE = re.compile(r"^<(external_handoff_[a-z_]+)>(.*)</\1>$", re.S)

DEFAULT_BUDGET = {"codex": 80_000, "claude": 120_000}   # estimated tokens of replayed history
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
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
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
    paths = [p for p in (g("file_path"), g("notebook_path")) if isinstance(p, str)]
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
    elif name in ("Agent", "Task"):
        args = f"[{g('subagent_type') or 'agent'}] {g('description') or ''}\n{g('prompt') or ''}"
    elif name == "WebFetch":
        args = f"{g('url')} — {g('prompt') or ''}"
    elif name == "WebSearch":
        args = str(g("query") or "")
    elif name == "Skill":
        args = f"{g('skill') or ''} {g('args') or ''}".strip()
    elif name == "TodoWrite":
        args = "\n".join(f"[{t.get('status')}] {t.get('content')}" for t in (g("todos") or []) if isinstance(t, dict))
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


def load_claude(path: Path) -> Transcript:
    by_uuid = {}
    leaf = None
    first_cwd = None
    custom_title = ai_title = None
    for obj in iter_jsonl(path):
        t = obj.get("type")
        u = obj.get("uuid")
        if first_cwd is None and isinstance(obj.get("cwd"), str):
            first_cwd = obj["cwd"]
        if t in CC_MSG_TYPES and isinstance(u, str):
            by_uuid[u] = obj
            if not obj.get("isSidechain"):
                leaf = u
        elif t == "custom-title" and obj.get("customTitle"):
            custom_title = obj["customTitle"]
        elif t == "ai-title" and obj.get("aiTitle"):
            ai_title = obj["aiTitle"]

    # The resumed context is the parentUuid chain ending at the newest non-sidechain entry;
    # it stops at the latest compact boundary (parentUuid null), exactly like Claude Code.
    chain, seen = [], set()
    while leaf and leaf in by_uuid and leaf not in seen:
        seen.add(leaf)
        chain.append(by_uuid[leaf])
        leaf = by_uuid[leaf].get("parentUuid")
    chain.reverse()

    b = Builder()
    first_user = None
    for e in chain:
        t = e.get("type")
        ts = e.get("timestamp") or ""
        if t == "assistant":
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
                b.context(f"[Claude Code 自动压缩摘要：更早的对话被压缩成了下面这段]\n{text}", ts)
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
            kind, clean = cc_classify_user_text(text)
            if kind == "user":
                b.user(clean, ts)
                first_user = first_user or clean
            elif kind == "context":
                b.context(clean, ts)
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
                kind, clean = cc_classify_user_text(ptext)
                if kind == "user":
                    b.user(clean, ts)
                    first_user = first_user or clean
                elif kind == "context":
                    b.context(clean, ts)
            else:
                b.context(f"[来自 {okind or '系统'} 的消息]\n{SYS_REMINDER_RE.sub('', ptext).strip()}", ts)

    turns, preamble = b.finish()
    title = custom_title or ai_title or (first_user.splitlines()[0][:80] if first_user else "")
    cwd = first_cwd or (chain[0].get("cwd") if chain else None) or str(HOME)
    return Transcript("claude", path.stem, path, cwd, title, turns, preamble)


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
                    b.text(text, ts)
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


def detect_engine(path: Path) -> str:
    for obj in iter_jsonl(path):
        return "codex" if obj.get("type") == "session_meta" else "claude"
    die(f"空文件: {path}")
    return ""


def _ancestor_engine() -> Optional[str]:
    """Nearest ancestor process that is claude or codex (innermost agent wins)."""
    pid = os.getppid()
    for _ in range(40):
        out = run_quiet(["ps", "-o", "ppid=,comm=", "-p", str(pid)], timeout=3)
        if not out:
            return None
        ppid, _, comm = out.strip().partition(" ")
        base = os.path.basename(comm.strip())
        if base == "claude" or "/claude/versions/" in comm:
            return "claude"
        if base == "codex":
            return "codex"
        if not ppid.strip().isdigit() or int(ppid) <= 1:
            return None
        pid = int(ppid)
    return None


def host_engine() -> Optional[str]:
    # Both session env vars leak into nested agents (and into a tmux server started from one),
    # so they cannot decide alone when both are present.
    if os.environ.get("CODEX_SANDBOX"):
        return "codex"                    # Codex's seatbelt also forbids `ps`
    engine = _ancestor_engine()
    if engine:
        return engine
    cc, cx = os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("CODEX_THREAD_ID")
    if cc and cx:
        # Both may be live and writing concurrently. mtime cannot establish
        # which agent owns this invocation; require an explicit direction.
        return None
    return "claude" if cc else ("codex" if cx else None)


def current_session(engine: str) -> Optional[Path]:
    if engine == "claude":
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        return find_claude_session(sid) if sid else None
    tid = os.environ.get("CODEX_THREAD_ID")
    return find_codex_session(tid) if tid else None


def latest_session(engine: str, cwd: Optional[str]) -> Optional[Path]:
    if engine == "claude":
        root = CLAUDE_DIR / "projects"
        files = list((root / cc_project_dirname(cwd)).glob("*.jsonl")) if cwd else list(root.glob("*/*.jsonl"))
    else:
        files = list(codex_rollouts())
        if cwd:
            files = [f for f in files if _codex_meta(f).get("cwd") == cwd]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def _codex_meta(path: Path) -> dict:
    for obj in iter_jsonl(path):
        return (obj.get("payload") or {}) if obj.get("type") == "session_meta" else {}
    return {}


def resolve_source(args, want: Optional[str]) -> Tuple[str, Path, bool]:
    """(engine, transcript path, is-the-live-session-running-this-script)."""
    if args.cwd:
        args.cwd = os.path.abspath(os.path.expanduser(args.cwd))
    live = False
    if args.source:
        p = Path(os.path.expanduser(args.source)).absolute()
        if p.is_file():
            engine = detect_engine(p)
        elif is_uuid(args.source):
            cands = [("claude", find_claude_session(args.source)), ("codex", find_codex_session(args.source))]
            cands = [(e, q) for e, q in cands if q]
            if not cands:
                die(f"找不到会话 {args.source}（查了 {CLAUDE_DIR}/projects 和 {CODEX_HOME}/sessions）")
            engine, p = cands[0]
        else:
            die(f"--from 既不是文件也不是 UUID: {args.source}")
    elif args.latest:
        engine = want or host_engine()
        if engine is None:
            die("判断不出当前在 Claude Code 还是 Codex 里；用 to-codex/to-claude --latest 指明方向")
        p = latest_session(engine, args.cwd)
        if p is None:
            die(f"没找到 {ENGINE_NAME[engine]} 会话" + (f"（目录 {args.cwd}）" if args.cwd else ""))
    else:
        host = host_engine()
        if host is None:
            die("判断不出当前在 Claude Code 还是 Codex 里；用 to-codex/to-claude 并加 --from <id|路径> 或 --latest")
        if want and host != want:
            die(f"当前在 {ENGINE_NAME[host]} 里，不能把它当 {ENGINE_NAME[want]} 会话来源；用 --from 指定会话")
        engine = host
        p = current_session(engine)
        if p is None:
            hint = "CLAUDE_CODE_SESSION_ID" if engine == "claude" else "CODEX_THREAD_ID"
            die(f"没找到当前 {ENGINE_NAME[engine]} 会话（{hint} 未设置或文件不存在）；用 --from <id|路径> 或 --latest")
        live = True
    if want and engine != want:
        die(f"{p} 是 {ENGINE_NAME[engine]} 会话，这个方向要求来源是 {ENGINE_NAME[want]}")
    return engine, p, live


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


def build_blocks(tr: Transcript, target: str, budget: int) -> Tuple[List[Block], dict]:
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
    header = header_note(tr, target, stats)
    lead = [("hidden", header)] + pre_segs
    if blocks:
        blocks[0].segs = lead + blocks[0].segs
    else:
        blocks = [Block("", lead)]
    stats["tokens"] = sum(seg_tokens(b.segs) for b in blocks)
    return blocks, stats


def shared_skills() -> bool:
    a, b = HOME / ".claude" / "skills", HOME / ".codex" / "skills"
    return a.exists() and b.exists() and os.path.realpath(a) == os.path.realpath(b)


def header_note(tr: Transcript, target: str, stats: dict) -> str:
    src_name, dst_name = ENGINE_NAME[tr.engine], ENGINE_NAME[target]
    first = parse_ts(tr.turns[0].ts) if tr.turns else None
    last = parse_ts(tr.turns[-1].ts) if tr.turns else None
    span = ""
    if first and last:
        span = f"，{first.astimezone():%m-%d %H:%M} 至 {last.astimezone():%m-%d %H:%M}"
    lines = [
        f"本会话从 {src_name} 迁移过来，现在由 {dst_name} 接着做。",
        f"- 原会话：{src_name} {tr.session_id}（{stats['turns']} 轮{span}）",
        f"- 原始记录：{tr.path}（完整未截断；需要被省略的细节时直接 grep 或读这个 jsonl）",
        f"- 工作目录：{tr.cwd}",
        f"- 你看到的用户/助手消息是原对话原文。<{TOOLS_TAG}> 块是原 agent 的工具调用记录，"
        "已转成文本并截断，不是你在本会话执行的，里面的调用 ID 无效。",
        "- 原 agent 的推理过程无法迁移。文件、进程、远程机器的状态可能已经变化，动手前先重新核实。",
    ]
    tools_hint = ("Skill / Agent / TodoWrite" if tr.engine == "claude" else "exec / apply_patch / spawn_agent")
    skills = "；技能目录两边共享（~/.claude/skills 与 ~/.codex/skills 指向同一处）" if shared_skills() else ""
    lines.append(f"- 原 agent 的部分工具（如 {tools_hint}）你这边可能没有或用法不同{skills}。")
    if stats["omitted"] or stats["condensed"]:
        lines.append(f"- 为控制上下文长度：{stats['omitted']} 轮较早的对话整轮省略，"
                     f"{stats['condensed']} 轮只保留文字和工具摘要，{stats['trimmed']} 轮工具输出被进一步截短。")
    return wrap(NOTE_TAG, "\n".join(lines))


# ─────────────────────────── writers ───────────────────────────

def marker_text(tr: Transcript, target: str, stats: dict) -> str:
    text = (f"〔以上 {stats['turns']} 轮对话迁移自 {ENGINE_NAME[tr.engine]} 会话 {tr.session_id[:8]}；"
            f"工具调用记录已作为隐藏上下文附上。从这里开始由 {ENGINE_NAME[target]} 接着做。")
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


# ─────────────────────────── launching ───────────────────────────

def launcher(target: str) -> str:
    env = os.environ.get("CC_CODEX_SWITCH_CODEX_CMD" if target == "codex" else "CC_CODEX_SWITCH_CLAUDE_CMD")
    if env:
        return env
    alias = "cx" if target == "codex" else "cc"
    if shutil.which("zsh") and run_quiet(["zsh", "-ic", f"alias {alias}"], timeout=8):
        return alias
    return "codex" if target == "codex" else "claude"


def resume_cmd(target: str, sid: str, cmd: str) -> str:
    return f"{cmd} resume {sid}" if target == "codex" else f"{cmd} --resume {sid}"


def resume_shell(target: str, sid: str, cmd: str) -> str:
    # Use export rather than env <alias>: cc/cx may be shell aliases.
    key, home = ("CODEX_HOME", CODEX_HOME) if target == "codex" else ("CLAUDE_CONFIG_DIR", CLAUDE_DIR)
    return f"export {key}={shlex.quote(str(home.absolute()))}; {resume_cmd(target, sid, cmd)}"


def launch_tmux(target: str, sid: str, cwd: str, cmd: str) -> str:
    if not shutil.which("tmux"):
        die("没有 tmux，无法 --launch tmux")
    base = ("cx-" if target == "codex" else "cc-") + (re.sub(r"[^A-Za-z0-9_]", "-", Path(cwd).name) or "home")
    name, n = base, 2
    while subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True).returncode == 0:
        name, n = f"{base}-{n}", n + 1
    inner = resume_shell(target, sid, cmd)
    shell = f"zsh -ic {shlex.quote(inner)}; exec zsh" if shutil.which("zsh") else f"{inner}; exec $SHELL"
    # Override even default homes: a long-lived server can retain test homes.
    env_args = ["-e", f"CODEX_HOME={CODEX_HOME.absolute()}",
                "-e", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR.absolute()}"]
    subprocess.run(["tmux", "new-session", "-d", "-s", name, "-c", cwd, *env_args, shell], check=True)
    return name


# ─────────────────────────── commands ───────────────────────────

def load(engine: str, path: Path) -> Transcript:
    return load_claude(path) if engine == "claude" else load_codex(path)


def dump_markdown(blocks: List[Block], out: Path) -> None:
    with open(out, "w", encoding="utf-8") as fh:
        for i, blk in enumerate(blocks, 1):
            fh.write(f"\n\n## block {i}  ({blk.ts})\n")
            for kind, text in blk.segs:
                fh.write(f"\n### [{kind}]\n{text}\n")


def cmd_convert(args, want_src: Optional[str]) -> None:
    src_engine, src_path, live = resolve_source(args, want_src)
    target = OTHER[src_engine]
    tr = load(src_engine, src_path)
    if not tr.turns:
        die(f"{src_path} 里没有可迁移的对话")
    cwd = os.path.abspath(os.path.expanduser(args.target_cwd or tr.cwd))
    if not os.path.isdir(cwd):
        print(f"提示: 工作目录 {cwd} 不存在，改用 {HOME}", file=sys.stderr)
        cwd = str(HOME)
    budget = args.budget or DEFAULT_BUDGET[target]
    blocks, stats = build_blocks(tr, target, budget)
    stats["live"] = live
    tag = "[cc]" if src_engine == "claude" else "[codex]"
    base_title = re.sub(r"^(\[(?:cc|codex)\]\s*)+", "", tr.title or "")      # no [codex] [cc] stacking
    name = args.name if args.name is not None else (f"{tag} {base_title}" if base_title else "")
    name = " ".join(name.split())[:100]
    writer = write_codex if target == "codex" else write_claude
    try:
        new_id, new_path = writer(tr, blocks, stats, cwd, name, args.dry_run)
    except PermissionError as e:
        die(f"写入被拒绝（{e.filename}）。请为目标会话目录申请必要的写入权限，"
            "或在有权访问该目录的终端中运行同一命令。")
    if args.dump:
        dump_markdown(blocks, Path(args.dump))

    cmd = launcher(target)
    resume = f"cd {shlex.quote(cwd)} && ( {resume_shell(target, new_id, cmd)} )"
    tmux_name = None
    if args.launch == "tmux" and not args.dry_run:
        try:
            tmux_name = launch_tmux(target, new_id, cwd, cmd)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f"提示: tmux 拉起失败（{e}），会话文件已写好，手动运行上面的续上命令即可", file=sys.stderr)

    result = {
        "source": {"engine": src_engine, "id": tr.session_id, "path": str(src_path), "title": tr.title},
        "target": {"engine": target, "id": new_id, "path": str(new_path), "cwd": cwd, "name": name},
        "stats": stats, "resume": resume, "tmux_session": tmux_name, "dry_run": bool(args.dry_run),
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    s = stats
    print(f"{'[dry-run] ' if args.dry_run else ''}{ENGINE_NAME[src_engine]} → {ENGINE_NAME[target]}")
    print(f"  来源  {tr.session_id}  {src_path}")
    print(f"  内容  {s['turns']} 轮 / {s['tools']} 次工具调用；完整 {s['full']}，工具截短 {s['trimmed']}，"
          f"只留摘要 {s['condensed']}，整轮省略 {s['omitted']}")
    print(f"  体积  约 {s['tokens'] / 1000:.1f}k tokens（预算 {s['budget'] // 1000}k）")
    print(f"  新会话 {new_id}  {new_path}")
    print(f"  续上  {resume}")
    if tmux_name:
        print(f"  已在 tmux 会话 {tmux_name} 里拉起：tmux a -t {tmux_name}")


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
    rows = []
    if args.engine in ("claude", "all"):
        rows += [("claude", p) for p in (CLAUDE_DIR / "projects").glob("*/*.jsonl")]
    if args.engine in ("codex", "all"):
        rows += [("codex", p) for p in codex_rollouts()]
    rows.sort(key=lambda r: r[1].stat().st_mtime, reverse=True)
    shown = 0
    for engine, p in rows:
        cwd, title = session_title_quick(engine, p)
        if args.cwd and os.path.abspath(os.path.expanduser(args.cwd)) != cwd:
            continue
        sid = p.stem if engine == "claude" else codex_session_id(p)
        mtime = dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
        print(f"{mtime}  {engine:6}  {sid}  {cwd}  {title}")
        shown += 1
        if shown >= args.n:
            break


def main() -> None:
    global CLAUDE_DIR, CODEX_HOME
    ap = argparse.ArgumentParser(description="在 Claude Code 和 Codex 之间迁移会话")
    ap.add_argument("--claude-dir", help=f"Claude Code 配置目录（默认 {CLAUDE_DIR}）")
    ap.add_argument("--codex-home", help=f"Codex home（默认 {CODEX_HOME}）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def conv(p):
        p.add_argument("--from", dest="source", help="来源会话 id 或 jsonl 路径（默认：当前所在会话）")
        p.add_argument("--latest", action="store_true", help="用来源一侧最近的会话（可配 --cwd 过滤）")
        p.add_argument("--cwd", help="配合 --latest：只看这个目录的会话")
        p.add_argument("--target-cwd", help="新会话的工作目录（默认沿用原会话）")
        p.add_argument("--budget", type=int, help="回放历史的 token 预算（默认 codex 80000 / claude 120000）")
        p.add_argument("--name", help="新会话标题（默认 [cc]/[codex] + 原标题）")
        p.add_argument("--launch", choices=["tmux", "none"], default="none", help="tmux=在新的后台 tmux 会话里直接续上")
        p.add_argument("--dry-run", action="store_true", help="只统计不写文件")
        p.add_argument("--dump", help="把回放内容写成 markdown 便于检查")
        p.add_argument("--json", action="store_true", help="输出 JSON")

    conv(sub.add_parser("switch", help="把当前所在会话切到另一边（自动判断方向）"))
    conv(sub.add_parser("to-codex", help="Claude Code 会话 → Codex"))
    conv(sub.add_parser("to-claude", help="Codex 会话 → Claude Code"))
    lp = sub.add_parser("list", help="列出两边最近的会话")
    lp.add_argument("--engine", choices=["claude", "codex", "all"], default="all")
    lp.add_argument("-n", type=int, default=15)
    lp.add_argument("--cwd")

    args = ap.parse_args()
    if args.claude_dir:
        CLAUDE_DIR = Path(os.path.expanduser(args.claude_dir))
    if args.codex_home:
        CODEX_HOME = Path(os.path.expanduser(args.codex_home))
    if args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "switch":
        cmd_convert(args, None)
    else:
        cmd_convert(args, "claude" if args.cmd == "to-codex" else "codex")


if __name__ == "__main__":
    main()
