#!/usr/bin/env python3
"""Offline self-test for agent_switch.py: synthetic sessions, both directions, round trip.

Runs entirely in a temp dir (never touches ~/.claude or ~/.codex). Exit 0 = all passed.
    python3 ~/.claude/skills/cc-codex-switch/scripts/selftest.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "agent_switch.py"
sys.path.insert(0, str(HERE))
import agent_switch as sw  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def run(tmp: Path, *args) -> dict:
    cmd = [sys.executable, str(SCRIPT), "--claude-dir", str(tmp / "claude"), "--codex-home", str(tmp / "codex"),
           *args, "--json"]
    out = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "CODEX_THREAD_ID": ""})
    if out.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(args)}\n{out.stderr}")
    return json.loads(out.stdout)


def codex_matcher(text: str) -> bool:
    """Port of codex-rs AdditionalContextUserFragment::matches_text (rust-v0.153.4)."""
    t = text.strip()
    if not t.startswith("<external_"):
        return False
    rest = t[len("<external_"):]
    if ">" not in rest:
        return False
    key, value_and_close = rest.split(">", 1)
    return value_and_close.endswith(f"</external_{key}>")


def make_cc_session(tmp: Path, cwd: Path) -> str:
    sid = "11111111-2222-4333-8444-555555555555"
    proj = tmp / "claude" / "projects" / sw.cc_project_dirname(str(cwd))
    proj.mkdir(parents=True)
    rows, parent, n = [], None, 0

    def add(kind, content, **extra):
        nonlocal parent, n
        n += 1
        u = f"00000000-0000-4000-8000-{n:012d}"
        e = {"parentUuid": parent, "isSidechain": False, "type": kind, "uuid": u,
             "timestamp": f"2026-09-01T10:00:{n:02d}.000Z", "cwd": str(cwd), "sessionId": sid}
        e["message"] = ({"role": "user", "content": content} if kind == "user"
                        else {"role": "assistant", "model": "claude-opus-5", "content": content})
        e.update(extra)
        rows.append(e)
        parent = u

    add("user", "<local-command-caveat>ignore</local-command-caveat>", isMeta=True)
    add("user", "帮我查一下磁盘 NEEDLE_USER")
    add("assistant", [{"type": "thinking", "thinking": "", "signature": "x"}])
    add("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "df -h NEEDLE_CMD"}}])
    add("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "disk ok NEEDLE_OUT\x00\x1b[31m"}])
    add("assistant", [{"type": "text", "text": "磁盘正常 NEEDLE_ASSIST"}])
    rows.append({"type": "attachment", "uuid": "00000000-0000-4000-8000-000000000099", "parentUuid": parent,
                 "isSidechain": False, "timestamp": "2026-09-01T10:00:40.000Z",
                 "attachment": {"type": "queued_command", "prompt": "顺便看内存 NEEDLE_QUEUED",
                                "origin": {"kind": "human"}}})
    parent = "00000000-0000-4000-8000-000000000099"
    add("assistant", [{"type": "text", "text": "内存也正常"}])
    rows.append({"type": "ai-title", "aiTitle": "磁盘巡查", "sessionId": sid})
    with open(proj / f"{sid}.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return sid


def validate_codex(path: Path):
    lines = [json.loads(l) for l in open(path)]
    meta = lines[0]
    check(meta["type"] == "session_meta", "codex: first line is session_meta")
    for k in ("id", "timestamp", "cwd", "originator", "cli_version"):
        check(k in meta["payload"], f"codex: session_meta.{k} present")
    check(meta["payload"]["source"] == "cli", "codex: source=cli (visible in resume picker)")
    check(all(set(l) >= {"timestamp", "type", "payload"} for l in lines), "codex: every line has timestamp/type/payload")
    users = [l for l in lines if l["type"] == "response_item" and l["payload"].get("role") == "user"]
    events = [l for l in lines if l["type"] == "event_msg" and l["payload"]["type"] == "user_message"]
    hidden = [u for u in users if u["payload"]["content"][0]["text"].startswith("<external_")]
    check(len(users) == len(events) + len(hidden), "codex: every user response_item is a UI turn or a hidden block")
    check(hidden and all(codex_matcher(h["payload"]["content"][0]["text"]) for h in hidden),
          "codex: hidden blocks match Codex's <external_{key}> contextual matcher")
    usage = [l for l in lines if l["payload"].get("type") == "token_count"][0]["payload"]["info"]["total_token_usage"]
    check(set(usage) >= {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
                         "total_tokens"}, "codex: TokenUsage has all required fields")
    blob = open(path).read()
    check("\\u0000" not in blob and "\\u001b" not in blob, "codex: control characters stripped")
    return blob


def validate_claude(path: Path):
    rows = [json.loads(l) for l in open(path)]
    msgs = [r for r in rows if r.get("type") in ("user", "assistant")]
    check(msgs[0]["parentUuid"] is None and all(msgs[i]["parentUuid"] == msgs[i - 1]["uuid"]
                                                 for i in range(1, len(msgs))), "claude: parentUuid chain intact")
    ts = [m["timestamp"] for m in msgs]
    check(all(ts[i] > ts[i - 1] for i in range(1, len(ts))), "claude: timestamps strictly increasing")
    check(msgs[-1]["type"] == "assistant", "claude: ends with an assistant message")
    check(all(m["message"]["model"] == "<synthetic>" for m in msgs if m["type"] == "assistant"),
          "claude: assistant model is <synthetic> (no bogus model restore)")
    check(all(m.get("isMeta") for m in msgs if m["type"] == "user"
              and str(m["message"]["content"]).startswith("<external_")), "claude: hidden blocks are isMeta")
    return open(path).read()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="cc-codex-switch-test-"))
    try:
        cwd = tmp / "proj dir"          # a space exercises the project-dir sanitiser
        cwd.mkdir()
        print("project-dir name")
        check(sw.cc_project_dirname("/Users/alice") == "-Users-alice", "short path")
        check(sw.cc_project_dirname("/a/Matrix-Game-3.5") == "-a-Matrix-Game-3-5", "dots and dashes")
        long_path = "/Users/x/" + "目录" * 20 + "/" + "a" * 220
        if shutil.which("node"):
            js = ("const t=process.argv[1];let e=0;for(let r=0;r<t.length;r++)e=(e<<5)-e+t.charCodeAt(r)|0;"
                  "const s=t.replace(/[^a-zA-Z0-9]/g,'-');"
                  "console.log(s.length<=200?s:`${s.slice(0,200)}-${Math.abs(e).toString(36)}`)")
            want = subprocess.run(["node", "-e", js, long_path], capture_output=True, text=True).stdout.strip()
            check(sw.cc_project_dirname(long_path) == want, "long CJK path matches Claude Code's JS algorithm")

        print("claude code -> codex")
        sid = make_cc_session(tmp, cwd)
        r1 = run(tmp, "to-codex", "--from", sid)
        check(r1["stats"]["turns"] == 2, "two user turns (incl. queued mid-turn message)")
        blob = validate_codex(Path(r1["target"]["path"]))
        for needle in ("NEEDLE_USER", "NEEDLE_CMD", "NEEDLE_OUT", "NEEDLE_ASSIST", "NEEDLE_QUEUED"):
            check(needle in blob, f"codex output contains {needle}")
        check("ignore" not in blob, "isMeta caveat dropped")
        check(r1["target"]["name"] == "[cc] 磁盘巡查", "thread name from ai-title")

        print("codex -> claude code (round trip)")
        r2 = run(tmp, "to-claude", "--from", r1["target"]["id"])
        blob2 = validate_claude(Path(r2["target"]["path"]))
        for needle in ("NEEDLE_USER", "NEEDLE_CMD", "NEEDLE_OUT", "NEEDLE_ASSIST", "NEEDLE_QUEUED"):
            check(needle in blob2, f"round-trip output contains {needle}")
        check(blob2.count("<external_handoff_note>") == 1, "old hand-off note replaced, not stacked")
        check(r2["target"]["name"] == "[codex] 磁盘巡查", "title prefix not stacked")

        print("session identity and launch environment")
        original = Path(r1["target"]["path"])
        rollout_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        suffixed = original.with_name(original.stem + "_" + rollout_id + ".jsonl")
        original.rename(suffixed)
        with patch.object(sw, "CODEX_HOME", tmp / "codex"):
            check(sw.find_codex_session(r1["target"]["id"]) == suffixed,
                  "suffixed rollout resolves by thread identity")
            check(sw.find_codex_session(rollout_id) is None, "rollout UUID is not a thread UUID")
        listed = subprocess.run([sys.executable, str(SCRIPT), "--codex-home", str(tmp / "codex"),
                                 "list", "--engine", "codex"], capture_output=True, text=True, check=True)
        check(r1["target"]["id"] in listed.stdout and rollout_id not in listed.stdout,
              "list prints resumable thread ID")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid, "CODEX_THREAD_ID": r1["target"]["id"],
                                     "CODEX_SANDBOX": ""}), patch.object(sw, "_ancestor_engine", return_value=None):
            check(sw.host_engine() is None, "ambiguous nested agents are not guessed from mtime")
        # Actually execute the generated shell with a fake CLI, including a home
        # with spaces and shell metacharacters. No model or real tmux is started.
        target_home = tmp / "home with spaces $(false)"
        with patch.object(sw, "CODEX_HOME", target_home):
            command = sw.resume_shell("codex", "test-id", "probe")
            probe = 'probe() { printf "%s\\n" "$CODEX_HOME" "$@"; }; ' + command
            result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True,
                                    env={**os.environ, "CODEX_HOME": "stale-home"})
            check(result.stdout.splitlines() == [str(target_home), "resume", "test-id"],
                  "manual resume preserves target home and shell quoting")
        with patch.object(sw, "CODEX_HOME", sw.HOME / ".codex"), \
             patch.object(sw, "CLAUDE_DIR", sw.HOME / ".claude"), \
             patch.object(sw.shutil, "which", return_value="/fake/bin"), \
             patch.object(sw.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as launched:
            sw.launch_tmux("codex", "test-id", str(cwd), "cx")
            argv = launched.call_args.args[0]
            check(f"CODEX_HOME={sw.HOME / '.codex'}" in argv and
                  f"CLAUDE_CONFIG_DIR={sw.HOME / '.claude'}" in argv,
                  "tmux explicitly overrides stale homes even when defaults are used")

        print("budget")
        r3 = run(tmp, "to-codex", "--from", sid, "--budget", "100", "--dry-run")
        check(r3["stats"]["omitted"] == 0 and r3["stats"]["turns"] == 2, "opening and last turn never dropped")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED"))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
