#!/usr/bin/env python3
"""Offline self-test for agent_switch.py: synthetic sessions, all directions, round trips.

Runs entirely in a temp dir (never touches ~/.claude, ~/.codex or ~/.gemini). Exit 0 = all passed.
    python3 ~/.claude/skills/cc-switch/scripts/selftest.py
"""
import json
import os
import shutil
import sqlite3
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


def homes(tmp: Path) -> list:
    return ["--claude-dir", str(tmp / "claude"), "--codex-home", str(tmp / "codex"),
            "--agy-dir", str(tmp / "agy"), "--prompt-dir", str(tmp / "prompts"),
            "--hibernated-file", str(tmp / "hibernated.json")]


def run(tmp: Path, *args) -> dict:
    cmd = [sys.executable, str(SCRIPT), *homes(tmp), *args, "--json"]
    out = subprocess.run(cmd, capture_output=True, text=True,
                         env={**os.environ, "CODEX_THREAD_ID": "", "ANTIGRAVITY_CONVERSATION_ID": ""})
    if out.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(args)}\n{out.stderr}")
    return json.loads(out.stdout)


# ── agy fixtures: a minimal protobuf encoder for gemini_coder.Step (field numbers as in agent_switch) ──

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb(d: dict) -> bytes:
    out = bytearray()
    for f, v in d.items():
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, int):
                out += _varint(f << 3) + _varint(x)
            else:
                raw = pb(x) if isinstance(x, dict) else (x.encode() if isinstance(x, str) else x)
                out += _varint(f << 3 | 2) + _varint(len(raw)) + raw
    return bytes(out)


def agy_step(kind: int, status: int, body: dict = None, src: int = 2, tool: dict = None, sec: int = 1790000000):
    meta = {1: {1: sec}, 3: src}
    if tool:
        meta[4] = tool
    step = {1: kind, 4: status, 5: meta}
    if body is not None:
        step[sw.AGY_PAYLOAD[kind]] = body
    return kind, status, pb(step)


def make_agy_conversation(tmp: Path, cid: str, steps: list, cwd: Path = None, title: str = "") -> Path:
    conv = tmp / "agy" / "conversations"
    conv.mkdir(parents=True, exist_ok=True)
    db = conv / f"{cid}.db"
    con = sqlite3.connect(db)
    con.execute("create table steps (idx integer primary key, step_type integer, status integer, step_payload blob)")
    con.executemany("insert into steps values (?,?,?,?)", [(i, *s) for i, s in enumerate(steps)])
    con.commit()
    con.close()
    sdb = sqlite3.connect(tmp / "agy" / "conversation_summaries.db")
    sdb.execute("create table if not exists conversation_summaries (conversation_id text primary key, title text, "
                "preview text, last_modified_time text, workspace_uris text, nesting_depth integer)")
    uris = json.dumps([cwd.as_uri()]) if cwd is not None else ""
    sdb.execute("insert or replace into conversation_summaries values (?,?,?,?,?,?)",
                (cid, title, "", "2026-11-23 04:50:50.5+00:00", uris, 0))
    sdb.commit()
    sdb.close()
    return db


def agy_disk_steps(cwd: Path) -> list:
    call = {1: "call_1", 2: "run_command", 3: json.dumps({"CommandLine": "df -h NEEDLE_AGY_CMD"})}
    S = sw
    return [
        agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: "帮我查磁盘 NEEDLE_AGY_USER", 12: {12: cwd.as_uri()}}, src=4),
        agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "先看看", 3: "NEEDLE_THINK", 7: [call]}),
        agy_step(S.AGY_GENERIC, S.AGY_DONE, {2: {1: "disk ok NEEDLE_AGY_OUT"}}, tool=call),
        agy_step(S.AGY_SYSTEM, S.AGY_DONE, {1: "Reminder NEEDLE_REMINDER", 3: "work_efficiently_reminder"}, src=5),
        agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "磁盘正常 NEEDLE_AGY_ASSIST"}),
        agy_step(S.AGY_CHECKPOINT, S.AGY_DONE, {5: "<summary>NEEDLE_CKPT</summary>", 12: 4}, src=5),
        # compacted steps: user text survives only in items, the planner lost its tool_calls
        agy_step(S.AGY_USER_INPUT, S.AGY_CLEARED, {3: [{1: "第二个问题 "}, {1: "NEEDLE_AGY_USER2"}]}, src=4),
        agy_step(S.AGY_GENERIC, S.AGY_CLEARED, {}, tool={1: "call_2", 2: "read_file",
                                                        3: json.dumps({"AbsolutePath": "/x/NEEDLE_AGY_PATH"})}),
        agy_step(S.AGY_PLANNER, S.AGY_INVALID, {1: "NEEDLE_INVALID"}),
        agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "第二个也好了"}),
        agy_step(S.AGY_ERROR, S.AGY_DONE, {3: {1: "quota NEEDLE_AGY_ERR"}}, src=5),
        # the in-flight call at the tail (e.g. the switch itself) has no result yet
        agy_step(S.AGY_PLANNER, S.AGY_RUNNING, {7: [{1: "call_3", 2: "run_command",
                                                     3: json.dumps({"CommandLine": "NEEDLE_INFLIGHT"})}]}),
    ]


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

    add("user", "Summary body NEEDLE_COMPACT\n<system-reminder>\nNEEDLE_COMPACT_REMINDER\n</system-reminder>",
        isCompactSummary=True)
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
    tmp = Path(tempfile.mkdtemp(prefix="cc-switch-test-"))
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

        print("default target")
        saved_which, saved_dir, saved_env = sw.shutil.which, sw.AGY_DIR, os.environ.pop("CC_SWITCH_AGY_CMD", None)
        try:
            sw.shutil.which = lambda name: None
            sw.AGY_DIR = tmp / "no-agy-here"
            check(sw.default_target("claude") == "codex", "from Claude Code without agy: Codex")
            sw.AGY_DIR = tmp
            check(sw.default_target("claude") == "agy", "from Claude Code with agy's folder: agy")
            check(sw.default_target("agy") == "claude" and sw.default_target("codex") == "claude", "back to Claude Code")
        finally:
            sw.shutil.which, sw.AGY_DIR = saved_which, saved_dir
            if saved_env is not None:
                os.environ["CC_SWITCH_AGY_CMD"] = saved_env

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
                  not any(a.startswith("CLAUDE_CONFIG_DIR=") for a in argv) and
                  "unset CLAUDE_CONFIG_DIR" in argv[-1],
                  "tmux pins CODEX_HOME and unsets (never sets) the default Claude home")
        # Setting CLAUDE_CONFIG_DIR, even to ~/.claude, switches CC to a suffixed
        # keychain item = logged out. The default must reach the CLI as *unset*.
        with patch.object(sw, "CLAUDE_DIR", sw.HOME / ".claude"):
            probe = 'probe() { printf "%s\n" "${CLAUDE_CONFIG_DIR-UNSET}" "$@"; }; ' + \
                    sw.resume_shell("claude", "test-id", "probe")
            result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True,
                                    env={**os.environ, "CLAUDE_CONFIG_DIR": str(sw.HOME / ".claude")})
            check(result.stdout.splitlines() == ["UNSET", "--resume", "test-id"],
                  "default Claude home is unset for the resumed CLI, even if inherited")
        custom = tmp / "custom claude"
        with patch.object(sw, "CLAUDE_DIR", custom):
            probe = 'probe() { printf "%s\n" "${CLAUDE_CONFIG_DIR-UNSET}"; }; ' + \
                    sw.resume_shell("claude", "test-id", "probe")
            result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True)
            check(result.stdout.splitlines() == [str(custom)], "custom Claude home is still exported")

        print("codex citations")
        roll = tmp / "cite.jsonl"
        cited = "结论一。\n\n<oai-mem-citation>\n<citation_entries>\nMEMORY.md:1-2|note=[x]\n</citation_entries>\n</oai-mem-citation>"
        roll.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in [
            {"type": "session_meta", "payload": {"id": "11111111-2222-4333-8444-555555555555", "cwd": str(cwd)}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "问题"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                  "content": [{"type": "output_text", "text": cited}]}},
        ]) + "\n")
        replayed = json.dumps([t.__dict__ for t in sw.load_codex(roll).turns], ensure_ascii=False, default=str)
        check("结论一" in replayed and "oai-mem-citation" not in replayed and "MEMORY.md:1-2" not in replayed,
              "Codex memory-citation markup is dropped, answer text kept")

        print("verify + retire")
        busy = ["✶ Deciphering… (4m 30s · ↓ 18.9k tokens)", "✻ Thinking… (12s · esc to interrupt)",
                "• Working (12s • esc to interrupt)", "· Compacting… (1h 2m 3s)"]
        idle = ["✻ Worked for 1m 23s · done 8:35 AM", "  Worked for 1m 23s • 18:02", "❯ ", "› Ask Codex to do anything"]
        check(all(sw.BUSY_RE.search(x) for x in busy), "busy spinners of both CLIs are recognised")
        check(not any(sw.BUSY_RE.search(x) for x in idle), "finished turns are not mistaken for busy")
        def fake(panes):
            it = iter(panes)
            return lambda target, lines: next(it)
        with patch.object(sw.time, "sleep"), patch.object(sw.subprocess, "run") as keys:
            with patch.object(sw, "capture", fake(["loading", "x\n〔以上 3 轮对话迁移自 …〕"])):
                check(sw.verify_tmux("claude", "cc-x", timeout=1e9) == (True, ""), "marker confirms resume")
            with patch.object(sw, "capture", fake(["Update available!\n1. Update\n2. Skip", "〔以上 1 轮〕"])):
                ok, _ = sw.verify_tmux("codex", "cx-x", timeout=1e9)
                check(ok and keys.call_args.args[0][-1] == "2", "Codex update prompt is skipped once")
            with patch.object(sw, "capture", fake(["Not logged in · Please run /login"])):
                ok, note = sw.verify_tmux("claude", "cc-x", timeout=1e9)
                check(not ok and "/login" in note, "logged-out window is reported, not called a success")
        cfg = tmp / "wake config.json".replace(" ", "_")
        cfg.write_text(json.dumps({"session": "cx-old", "pane": "%7"}))
        table = "\n".join([
            "100 1 -zsh",                                           # pane shell (root of its tree)
            "101 100 codex resume x",                               # the old agent itself
            "102 101 /bin/zsh -c sleep 99 # %7",                    # its tool shell: dies with the pane
            "200 1 tmux attach -t cx-old",                          # a viewer, gets switch-client
            f"300 1 sh -c python3 wake.py {cfg}",                   # wake pinned via its config file
            "301 1 sh -c TMUX_PANE=%7 python3 wake.py other.json",  # wake pinned on its command line
            "302 1 python3 unrelated.py %70 cx-older",              # look-alikes, not this window
        ])
        rq = lambda cmd, **k: "cx-old\t100" if cmd[0] == "tmux" else table
        with patch.object(sw, "run_quiet", side_effect=rq):
            deps = [d.split()[0] for d in sw.window_dependents("%7")]
            check(deps == ["300", "301"], f"only outside jobs that address the old window block closing ({deps})")
        with patch.dict(os.environ, {"TMUX_PANE": "%1"}), \
             patch.object(sw, "run_quiet", side_effect=lambda cmd, **k: "999999" if cmd[0] == "tmux" else "1"):
            check(sw.source_pane() is None, "a leaked TMUX_PANE that is not our ancestor is never retired")
        with patch.dict(os.environ, {"TMUX_PANE": "%1"}), \
             patch.object(sw, "run_quiet", side_effect=lambda cmd, **k: str(os.getppid()) if cmd[0] == "tmux" else "1"):
            check(sw.source_pane() == "%1", "the pane whose shell is our ancestor is found")

        print("budget")
        r3 = run(tmp, "to-codex", "--from", sid, "--budget", "100", "--dry-run")
        check(r3["stats"]["omitted"] == 0 and r3["stats"]["turns"] == 2, "opening and last turn never dropped")

        print("agy -> claude code / codex")
        agy_id = "a9000000-1111-4222-8333-444444444444"
        make_agy_conversation(tmp, agy_id, agy_disk_steps(cwd), cwd, title="agy 磁盘")
        r4 = run(tmp, "to-claude", "--from", agy_id)
        check(r4["source"]["engine"] == "agy" and r4["stats"]["turns"] == 2, "agy source: two user turns")
        check(r4["target"]["cwd"] == str(cwd), "agy workspace URI becomes the working directory")
        blob4 = validate_claude(Path(r4["target"]["path"]))
        for needle in ("NEEDLE_AGY_USER", "NEEDLE_AGY_CMD", "NEEDLE_AGY_OUT", "NEEDLE_AGY_ASSIST", "NEEDLE_CKPT",
                       "NEEDLE_AGY_USER2", "NEEDLE_AGY_PATH", "NEEDLE_AGY_ERR", "压缩上下文时清掉"):
            check(needle in blob4, f"agy -> claude contains {needle}")
        for needle in ("NEEDLE_REMINDER", "NEEDLE_THINK", "NEEDLE_INVALID", "NEEDLE_INFLIGHT"):
            check(needle not in blob4, f"agy -> claude drops {needle}")
        check(r4["target"]["name"] == "[agy] agy 磁盘", "title from agy's summary DB, [agy] tag")
        r5 = run(tmp, "to-codex", "--from", str(tmp / "agy" / "conversations" / f"{agy_id}.db"))
        blob5 = validate_codex(Path(r5["target"]["path"]))
        check("NEEDLE_AGY_OUT" in blob5 and "NEEDLE_AGY_USER2" in blob5, "agy .db path -> codex keeps the content")

        print("claude code -> agy (first message of a new conversation)")
        r6 = run(tmp, "to-agy", "--from", sid)
        prompt = Path(r6["target"]["prompt_file"])
        text = prompt.read_text() if prompt.exists() else ""
        check(r6["target"]["id"] is None and prompt.parent == tmp / "prompts", "no id before agy starts; file in prompt dir")
        for needle in ("NEEDLE_USER", "NEEDLE_CMD", "NEEDLE_OUT", "NEEDLE_ASSIST", "NEEDLE_QUEUED", "NEEDLE_COMPACT",
                       "迁移编号", "<external_handoff_history>\n", "〔以上 2 轮"):
            check(needle in text, f"agy first message contains {needle!r}")
        check("NEEDLE_COMPACT_REMINDER" not in text and "<system-reminder>" not in text,
              "compact summary strips <system-reminder>")
        check("--prompt-interactive" in r6["resume"] and str(prompt) in r6["resume"],
              "manual command feeds the file through the shell, not tmux argv")
        nonce = text.split("迁移编号：")[1].split()[0]

        print("agy round trip: the replay carried in agy's first message")
        S = sw
        back_id = "a9000000-1111-4222-8333-555555555555"
        # Simulate agy --prompt-interactive leaving workspace_uris and user_config.12 empty
        make_agy_conversation(tmp, back_id, [
            agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: text}, src=4),
            agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "已接上 NEEDLE_CONFIRM"}),
            agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: "继续 NEEDLE_AGY_NEXT"}, src=4),
            agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "好"}),
        ], cwd=None)
        with patch.object(sw, "AGY_DIR", tmp / "agy"):
            check(sw.agy_handoff_conversation(nonce, 0) == (back_id, True), "nonce finds the answered conversation")
            check(sw.agy_handoff_conversation("000000000000", 0) == (None, False), "other nonces do not")
        r7 = run(tmp, "to-claude", "--from", back_id)
        blob7 = open(r7["target"]["path"]).read()
        check(r7["target"]["cwd"] == str(cwd), "agy round trip recovers cwd from handoff note when workspace_uris is empty")
        check(r7["stats"]["turns"] == 2, "the big first message is carried context, not a user turn")
        check(blob7.count("<external_handoff_note>") == 1, "earlier note replaced, not stacked")
        check("迁移编号" not in blob7 and "本会话从 Claude Code 迁移过来" not in blob7,
              "no part of the earlier note leaks into the carried replay")
        for needle in ("NEEDLE_CMD", "NEEDLE_OUT", "NEEDLE_CONFIRM", "NEEDLE_AGY_NEXT"):
            check(needle in blob7, f"cc -> agy -> cc keeps {needle}")

        print("agy: host detection, busy footer, trust prompt, dependents")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
                                     "ANTIGRAVITY_CONVERSATION_ID": agy_id, "CODEX_SANDBOX": ""}), \
             patch.object(sw, "_ancestor_engine", return_value=None), patch.object(sw, "AGY_DIR", tmp / "agy"):
            check(sw.host_engine() == "agy", "only agy's conversation variable set -> agy")
            check(sw.current_session("agy") == tmp / "agy" / "conversations" / f"{agy_id}.db",
                  "current agy conversation from ANTIGRAVITY_CONVERSATION_ID")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid, "ANTIGRAVITY_CONVERSATION_ID": agy_id,
                                     "CODEX_THREAD_ID": "", "CODEX_SANDBOX": ""}), \
             patch.object(sw, "_ancestor_engine", return_value=None):
            check(sw.host_engine() is None, "two leaked session variables are not guessed")
        check(bool(sw.BUSY_RE.search("esc to cancel                    auto · Gemini 4 Argon · medium")),
              "agy busy footer recognised")
        check(not sw.BUSY_RE.search("? for shortcuts                  auto · Gemini 4 Argon · medium"),
              "agy idle footer is not busy")
        trust = "Do you trust the contents of this project?\n\n> Yes, I trust this folder\n  No, exit"
        screens = iter([trust, "> ", "> "])
        with patch.object(sw.time, "sleep"), patch.object(sw.subprocess, "run") as keys, \
             patch.object(sw, "run_quiet", side_effect=lambda cmd, **k: next(screens) if "capture-pane" in cmd else ""), \
             patch.object(sw, "agy_handoff_conversation", return_value=("cid", True)):
            ok, cid, _, trusted = sw.verify_agy("ca-x", "n", 0, timeout=1e9)
            check(ok and cid == "cid" and trusted and keys.call_args.args[0][-1] == "Enter",
                  "trust prompt confirmed once, then the answered conversation verifies")
        table = "\n".join([
            "100 1 -zsh",                                                     # old pane
            "500 1 -zsh",                                                     # new agent's pane
            "501 500 agy --prompt-interactive history mentions cc-old and %7",
            "600 1 python3 wake.py --pane %7",                                # a real dependent
        ])
        def rq(cmd, **k):
            if cmd[:2] == ["tmux", "list-panes"]:
                return "500"
            return "cc-old\t100" if cmd[0] == "tmux" else table
        with patch.object(sw, "run_quiet", side_effect=rq):
            deps = [d.split()[0] for d in sw.window_dependents("%7", spare="ca-new")]
            check(deps == ["600"], f"the new agent naming the old window is not a dependent ({deps})")

        print("list")
        listed = subprocess.run([sys.executable, str(SCRIPT), *homes(tmp), "list", "--engine", "agy"],
                                capture_output=True, text=True, check=True).stdout
        check(agy_id in listed and "agy 磁盘" in listed, "agy conversations are listed with their title")

        print("v2 upgrades: compacted CC, pre-compact recovery, API error, latest_cwd, project bridge, hibernated, overflow, error/rename")
        # 1. Compacted CC session (0 post-compact turns + logicalParentUuid + isApiErrorMessage + cwd move)
        old_cwd = tmp / "old_dir"
        new_cwd = tmp / "new_dir"
        old_cwd.mkdir(); new_cwd.mkdir()
        (new_cwd / "CLAUDE.md").write_text("PROJECT_RULE_NEEDLE: always verify outputs.", encoding="utf-8")
        mem_dir = tmp / "claude" / "projects" / sw.cc_project_dirname(str(new_cwd)) / "memory"
        mem_dir.mkdir(parents=True)
        (mem_dir / "MEMORY.md").write_text("- [note](note.md) — PROJECT_MEMORY_NEEDLE\n", encoding="utf-8")

        comp_sid = "22222222-3333-4444-8555-666666666666"
        comp_proj = tmp / "claude" / "projects" / sw.cc_project_dirname(str(new_cwd))
        comp_proj.mkdir(parents=True, exist_ok=True)
        u1 = "00000000-0000-4000-8000-000000001001"
        u2 = "00000000-0000-4000-8000-000000001002"
        u3 = "00000000-0000-4000-8000-000000001003"
        ucb = "00000000-0000-4000-8000-000000001004"
        usum = "00000000-0000-4000-8000-000000001005"
        comp_rows = [
            {"parentUuid": None, "isSidechain": False, "type": "user", "uuid": u1, "cwd": str(old_cwd),
             "timestamp": "2026-12-01T10:00:01.000Z", "sessionId": comp_sid,
             "message": {"role": "user", "content": "PRE_COMPACT_USER_NEEDLE"}},
            {"parentUuid": u1, "isSidechain": False, "type": "assistant", "uuid": u2, "cwd": str(new_cwd),
             "timestamp": "2026-12-01T10:00:02.000Z", "sessionId": comp_sid,
             "message": {"role": "assistant", "model": "claude-opus-5-5",
                         "content": [{"type": "text", "text": "PRE_COMPACT_ASST_NEEDLE"}]}},
            {"parentUuid": u2, "isSidechain": False, "type": "assistant", "uuid": u3, "cwd": str(new_cwd),
             "timestamp": "2026-12-01T10:00:03.000Z", "sessionId": comp_sid,
             "isApiErrorMessage": True, "error": "invalid_request",
             "message": {"role": "assistant", "model": "<synthetic>",
                         "content": [{"type": "text", "text": "API Error: NEEDLE_SAFEGUARD_NOISE"}]}},
            {"parentUuid": None, "logicalParentUuid": u3, "isSidechain": False, "type": "system",
             "subtype": "compact_boundary", "uuid": ucb, "cwd": str(new_cwd),
             "timestamp": "2026-12-06T10:00:04.000Z", "sessionId": comp_sid, "content": "Conversation compacted"},
            {"parentUuid": ucb, "isSidechain": False, "type": "user", "uuid": usum, "cwd": str(new_cwd),
             "isCompactSummary": True, "timestamp": "2026-12-06T10:00:05.000Z", "sessionId": comp_sid,
             "message": {"role": "user", "content": "NEW_COMPACT_SUMMARY_NEEDLE"}},
            {"type": "ai-title", "aiTitle": "论文发布筹备", "sessionId": comp_sid},
        ]
        (comp_proj / f"{comp_sid}.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in comp_rows) + "\n", encoding="utf-8"
        )

        # 1a. Default CC -> agy auto-recovers pre-compact turns + bridges CLAUDE.md/MEMORY.md + uses latest_cwd + strips API error
        r_rec = run(tmp, "to-agy", "--from", comp_sid, "--model", "gemini-4-neon-high", "--effort", "high")
        rec_text = Path(r_rec["target"]["prompt_file"]).read_text(encoding="utf-8")
        check(r_rec["target"]["cwd"] == str(new_cwd), "latest_cwd wins over old first_cwd")
        check(r_rec["stats"]["pre_compact_recovered"] is True and r_rec["stats"]["turns"] == 1,
              "CC -> agy auto-recovers pre-compact turns when post-compact has 0 turns")
        check("NEW_COMPACT_SUMMARY_NEEDLE" in rec_text and "PRE_COMPACT_USER_NEEDLE" in rec_text and
              "PRE_COMPACT_ASST_NEEDLE" in rec_text, "both newest compact summary and pre-compact turns kept")
        check("NEEDLE_SAFEGUARD_NOISE" not in rec_text and "接口报错/拦截" in rec_text,
              "CC isApiErrorMessage stripped and replaced with clean note")
        check("PROJECT_RULE_NEEDLE" in rec_text and "PROJECT_MEMORY_NEEDLE" in rec_text and
              "<external_handoff_project_context>" in rec_text, "CLAUDE.md and MEMORY.md bridged into agy")
        check(rec_text.startswith("# 会话主题：论文发布筹备\n"), "agy prompt opens with clean subject line")
        check("--add-dir" in r_rec["resume"] and "--model gemini-4-neon-high" in r_rec["resume"] and
              "--effort high" in r_rec["resume"], "agy start command passes --add-dir, --model and --effort")

        # 1b. Round-trip back out of agy strips # 会话主题 and <external_handoff_project_context>
        rt_id = "a9000000-1111-4222-8333-666666666666"
        make_agy_conversation(tmp, rt_id, [
            agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: rec_text}, src=4),
            agy_step(S.AGY_PLANNER, S.AGY_DONE, {1: "已接手 论文发布"}),
        ], cwd=None)
        r_back = run(tmp, "to-claude", "--from", rt_id)
        back_blob = Path(r_back["target"]["path"]).read_text(encoding="utf-8")
        check(r_back["target"]["cwd"] == str(new_cwd), "round-trip after # 会话主题 still recovers cwd from note")
        check("PROJECT_RULE_NEEDLE" not in back_blob and "external_handoff_project_context" not in back_blob,
              "round-trip drops bridged project context so CC does not duplicate CLAUDE.md/MEMORY.md")
        check("PRE_COMPACT_ASST_NEEDLE" in back_blob, "round-trip preserves carried history")

        # 1c. Preamble-only migration (--no-before-compact) succeeds without crashing
        r_pre = run(tmp, "to-agy", "--from", comp_sid, "--no-before-compact")
        pre_text = Path(r_pre["target"]["prompt_file"]).read_text(encoding="utf-8")
        check(r_pre["stats"]["turns"] == 0 and "NEW_COMPACT_SUMMARY_NEEDLE" in pre_text and
              "PRE_COMPACT_USER_NEEDLE" not in pre_text and "〔以上压缩摘要迁移自" in pre_text,
              "compacted 0-turn CC session migrates cleanly with --no-before-compact")

        # 2. --from <hibernated_name> + list --hibernated
        hib_cwd = tmp / "hib_moved_dir"
        hib_cwd.mkdir()
        (tmp / "hibernated.json").write_text(json.dumps([
            {"name": "cc-myhib", "agent": "claude", "cwd": str(hib_cwd),
             "resumeTarget": comp_sid, "hibernatedAt": 1796568750, "summary": "休眠测试会话"}
        ], ensure_ascii=False), encoding="utf-8")
        r_hib = run(tmp, "to-agy", "--from", "cc-myhib", "--dry-run")
        check(r_hib["source"]["id"] == comp_sid and r_hib["target"]["cwd"] == str(hib_cwd),
              "--from resolves hibernated session name and honors hibernated cwd")
        hib_list = subprocess.run([sys.executable, str(SCRIPT), *homes(tmp), "list", "--hibernated"],
                                  capture_output=True, text=True, check=True).stdout
        check("cc-myhib" in hib_list and "12-06" in hib_list, "list --hibernated formats epoch timestamp and name")

        # 3. ARG_MAX overflow split into archive_file
        tr_ov = sw.load_claude(comp_proj / f"{comp_sid}.jsonl", pre_compact_mode="if_empty")
        blks_ov, st_ov = sw.build_blocks(tr_ov, "agy", 120_000)
        # Add a big extra block so full text exceeds 4000 bytes while re-budgeted inline text fits cleanly
        big_blks = blks_ov + [sw.Block("", [("assistant", "X" * 5000)])]
        with patch.object(sw, "AGY_ARGV_MAX_BYTES", 4000), patch.object(sw, "PROMPT_DIR", tmp / "prompts"):
            _, p_ov, arch_ov, txt_ov = sw.write_agy(tr_ov, big_blks, st_ov, str(new_cwd), "overflow", False)
            check(arch_ov is not None and arch_ov.is_file() and p_ov.is_file() and
                  len(txt_ov.encode("utf-8")) <= 4000 and str(arch_ov) in txt_ov and
                  ("X" * 1000) in arch_ov.read_text(encoding="utf-8"),
                  "write_agy splits oversized prompt into persistent archive_file")

        # 4. verify_agy ignores intermediate tool-call PLANNER steps, fast-fails on AGY_ERROR, + Braille BUSY_RE
        mid_id = "a9000000-1111-4222-8333-777777777776"
        make_agy_conversation(tmp, mid_id, [
            agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: "迁移编号：midnonce123"}, src=4),
            agy_step(S.AGY_PLANNER, S.AGY_DONE, {7: [{1: "tc1", 2: "read_file", 3: "{}"}]}),
        ], cwd=new_cwd)
        with patch.object(sw, "AGY_DIR", tmp / "agy"):
            check(sw.agy_handoff_conversation("midnonce123", 0) == (mid_id, False),
                  "intermediate tool-calling PLANNER step does not count as finished reply")
        check(bool(sw.BUSY_RE.search("⣷  Working...")) and bool(sw.BUSY_RE.search("⣽  Rendering... 28s")),
              "agy 1.5.25 Braille spinner recognised as busy")
        check(sw._agy_clean_subject("[cc] /model", tr_ov, "/tmp/demo_proj") == "demo_proj" and
              sw._agy_clean_subject("[cc] 思考", tr_ov, "/tmp/demo_proj") == "demo_proj",
              "garbage slash/stub CC titles fall back to project dir name")

        err_id = "a9000000-1111-4222-8333-777777777777"
        make_agy_conversation(tmp, err_id, [
            agy_step(S.AGY_USER_INPUT, S.AGY_DONE, {2: "迁移编号：errnonce123"}, src=4),
            agy_step(S.AGY_ERROR, S.AGY_DONE, {3: {1: "5-hour quota exceeded"}}, src=5),
        ], cwd=new_cwd)
        with patch.object(sw, "AGY_DIR", tmp / "agy"), patch.object(sw.time, "sleep"), \
             patch.object(sw, "run_quiet", return_value="> "):
            ok_e, cid_e, note_e, _ = sw.verify_agy("ca-err", "errnonce123", 0, timeout=1e9)
            check((not ok_e) and cid_e == err_id and "5-hour quota exceeded" in note_e,
                  "verify_agy fast-fails on AGY_ERROR step without waiting 150s")
        with patch.object(sw.time, "sleep"), patch.object(sw.subprocess, "run") as rkeys, \
             patch.object(sw, "capture", side_effect=["> ", "⎿  Conversation renamed to: [cc] 标题"]):
            renamed_ok = sw.rename_agy_tmux("ca-x", "[cc] 标题")
            sent = [c.args[0] for c in rkeys.call_args_list]
            check(renamed_ok and any("/rename [cc] 标题" in a for a in sent),
                  "rename_agy_tmux sends official /rename command once idle")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED"))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
