#!/usr/bin/env python3
"""The status dots: green idle, yellow working, red attention.

Real tmux on a socket of its own (testenv), real pane text drawn by a real
process, the real hook scripts fed hand-made Claude Code events on stdin, and
terminal_manager's real classifier reading it all back. Covers the 2026-11-27
dot sweep (audit/2026-11-27-test-sweep/md-status-dots.md, findings 2-7) and the
node rule (the box's argv rule, ported):

  - "esc to interrupt" / the spinner count only in Claude's live rows
  - an attention stamp clears once the prompt is back (Esc / "No" fire no Stop)
  - blank padding below a short screen no longer hides a box or a spinner
  - Esc mid-turn drops yellow at once, and "stopped mid-turn" ages out
  - webloop does not re-arm a loop whose conversation is gone
  - a node build is work; a node-hosted Claude with MCP children is not

and that nothing that was right went wrong: a working Claude stays yellow, a
real permission box and a y/n installer stay red, vim and builds stay yellow.

Run: python3 test_dots.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("dots")   # carries "mlsterm" for the hook, never the live one

import terminal_manager as tm  # noqa: E402
import dots_cases  # noqa: E402
tm.TMUX_SOCKET = SOCKET
HOOK = os.path.join(HERE, "hooks", "webterm-state.sh")
LOOP = os.path.join(HERE, "hooks", "webloop-stamp.py")
SCRATCH = tempfile.mkdtemp(prefix="mts-dots-")
HOME = os.path.join(SCRATCH, "home")          # webloop's ~/.claude/webloop lives here
os.makedirs(HOME, exist_ok=True)

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def tmux(*args):
    return subprocess.run([tm.TMUX_BIN, "-L", SOCKET, *args],
                          capture_output=True, text=True, timeout=10)


RULE = "─" * 100
FOOTER = ["  Opus 5.5 | repo:main | ██░░░░░░░░ 25% 252k", "  ⏵⏵ auto mode on · 2 shells"]


def frame(above, typed="", footer=None):
    """Claude's bottom frame: transcript, input box between two rules, footer."""
    return list(above) + [RULE, "❯ " + typed, RULE] + list(FOOTER if footer is None else footer)


def filled(lines, rows=24):
    """Pad the TOP with transcript filler so the screen is full (no blank rows),
    which is how a pane looks once a session has been running a while."""
    filler = ["  earlier transcript line %d" % i for i in range(max(0, rows - 1 - len(lines)))]
    return filler + list(lines)


_n = [0]


def pane(lines, rows=24, cols=200):
    """A web-* session whose screen is exactly `lines`, drawn by a real process."""
    _n[0] += 1
    sid = "dots%08d" % _n[0]
    path = os.path.join(SCRATCH, sid + ".txt")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    tmux("new-session", "-d", "-s", tm._sname(sid), "-x", str(cols), "-y", str(rows),
         "bash --norc --noprofile -c 'cat %s; read -r _'" % path)
    want = next((ln for ln in reversed(lines) if ln.strip()), "").strip()[:30]
    for _ in range(200):          # up to 20 s: the pane is drawn late under load
        if want in tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout:
            break
        time.sleep(0.1)
    return sid


def classify(sid, cmd="2.1.332", ws="", kids=None, pane_pid="", loop=""):
    tm._pane_cache.clear()
    return tm.classify_session(sid, loop, cmd, pane_pid, kids or {}, ws, "")


def now_stamp(kind, age=0):
    return "%s:%d" % (kind, int(time.time() - age))


def fire(sid, event, payload, script=HOOK):
    """Invoke a hook exactly as Claude Code does, from inside session `sid`."""
    sock = tmux("display-message", "-p", "#{socket_path}").stdout.strip()
    info = tmux("display-message", "-p", "-t", tm._sname(sid), "#{session_id} #{pane_id}").stdout.split()
    env = dict(os.environ, TMUX="%s,%d,%s" % (sock, os.getpid(), info[0].lstrip("$")),
               TMUX_PANE=info[1], HOME=HOME)
    argv = ["bash", script, event] if script.endswith(".sh") else [sys.executable, script, event]
    return subprocess.run(argv, input=json.dumps(payload), capture_output=True,
                          text=True, env=env, timeout=90)   # generous: the box suite has run at load 15


def opt(sid, name):
    return tmux("show-options", "-v", "-q", "-t", tm._sname(sid), name).stdout.strip()


PERMISSION_BOX = [
    "⏺ Bash(rm -rf build)",
    RULE,
    " Bash command",
    "",
    "   rm -rf build",
    "   Remove the build folder",
    "",
    " Do you want to proceed?",
    " ❯ 1. Yes",
    "   2. Yes, and don't ask again for rm commands in /x",
    "   3. No, and tell Claude what to do differently (esc)",
]
LIVE_SPINNER = [
    "⏺ Reading the engine.",
    "",
    "✽ Schlepping… (4m 57s · ↓ 2.2k tokens)",
    "  ⎿  ☐ step one",
    "     ☐ step two",
    " " * 90 + "✔ Update installed · /restart to apply",
]


def test_transcript_vs_live_row():
    print("\nESC TO INTERRUPT / THE SPINNER COUNT ONLY IN THE LIVE ROWS (findings 2, 3)")
    idle = now_stamp("idle")
    s = pane(filled(frame(["⏺ The check looks for \"esc to interrupt\" in the tail.", "",
                           "✻ Worked for 2m 3s"])))
    check(classify(s, ws=idle) == "idle", "the phrase in the transcript above Claude's frame -> idle")
    s = pane(filled(["⏺ The check looks for \"esc to interrupt\" in the tail.", "", "❯ "]))
    check(classify(s, cmd="sh") == "idle", "audit repro: the phrase above a bare ❯ prompt (no frame) -> idle")
    s = pane(filled(frame(["⏺ Notes:", "* Loading… (see below)", ""])))
    check(classify(s, ws=idle) == "idle", "`* Loading… (see below)` in a reply above the frame -> idle")
    s = pane(filled(["⏺ Notes:", "* Loading… (see the note)", "", "❯ "]))
    check(classify(s, cmd="sh") == "idle", "audit repro: `* Loading… (see the note)` (no frame) -> idle")
    s = pane(filled(frame(["✽ Schlepping… (4m 57s · ↓ 2.2k tokens)", "⏺ Done, all green.", ""])))
    check(classify(s, ws=idle) == "idle",
          "a real spinner row left higher up in the transcript (not the status row) -> idle")
    s = pane(filled(frame(["⏺ Rebuilding.", "", "✻ Precipitating… (59s · ↓ 334 tokens)"],
                          footer=FOOTER[:1] + ["  ⏵⏵ auto mode on · esc to interrupt · ↓ to manage"])))
    check(classify(s, ws=idle) == "working", "live spinner row + 'esc to interrupt' footer -> working")
    s = pane(filled(frame(["⏺ Rebuilding."],
                          footer=FOOTER[:1] + ["  ⏵⏵ auto mode on · 6 background tasks · esc to interrupt"])))
    check(classify(s, ws=idle) == "working", "'esc to interrupt' in the footer under the input box -> working")
    s = pane(filled(frame(LIVE_SPINNER)))
    check(classify(s, ws=idle) == "working",
          "live spinner with its todo rows and a right-aligned notice under it -> working")
    s = pane(filled(["⏺ earlier", "• Working (12s • esc to interrupt)", "", "› Ask Codex to do anything",
                     "", "  ⏎ send   ⌃J newline"]))
    check(classify(s, cmd="codex") == "working", "Codex's status row (no Claude frame) -> working")


def test_padding():
    print("\nBLANK PADDING DOES NOT HIDE THE LIVE ROWS (finding 6)")
    s = pane(PERMISSION_BOX, rows=60)
    check(classify(s) == "attention", "a permission box at the top of a tall, mostly blank pane -> attention")
    s = pane(frame(LIVE_SPINNER), rows=60)
    check(classify(s) == "working", "a live spinner at the top of a tall pane (after /clear) -> working")
    s = pane(["Proceed with the install? (y/n) "], rows=60)
    check(classify(s, cmd="apt") == "attention", "a y/n on the first row of a tall pane -> attention")


def test_attention_stamp():
    print("\nA LEFT-OVER ATTENTION STAMP CLEARS WHEN THE PROMPT IS BACK (finding 4)")
    back = pane(filled(frame(["⏺ Bash(rm -rf build)", "  ⎿  User rejected the command", ""])))
    check(classify(back, ws=now_stamp("attention", 10)) == "idle",
          "Esc/No on a permission box: input box back on screen, fresh attention stamp -> idle")
    quiet = pane(filled(["⏺ Done.", "", "❯ "]))
    check(classify(quiet, cmd="sh", ws=now_stamp("attention", 7200)) == "idle",
          "audit repro: a 2-hour-old attention stamp on a quiet prompt (no frame) -> idle")
    check(classify(quiet, cmd="2.1.332", ws=now_stamp("attention", 5)) == "attention",
          "but a fresh attention stamp on a pane with no input box still reads red")
    box = pane(filled(PERMISSION_BOX))
    check(classify(box, ws=now_stamp("attention", 7200)) == "attention",
          "a real permission box stays red whatever the stamp's age")
    check(classify(box, ws=now_stamp("working")) == "attention",
          "and red under a working stamp too")
    yn = pane(filled(["Reading package lists... Done", "Do you want to continue? [Y/n] y/n "]))
    check(classify(yn, cmd="apt") == "attention", "a y/n installer prompt stays red, not yellow")


def test_esc_mid_turn():
    print("\nESC MID-TURN: YELLOW DROPS AT ONCE, STUCK AGES OUT (finding 5)")
    esc = pane(filled(frame(["> run the tests", "", "⏺ Bash(sleep 100)",
                             "  ⎿  Interrupted · What should Claude do instead?", ""])))
    check(classify(esc, ws=now_stamp("working", 3)) == "idle",
          "a fresh working stamp after Esc ('⎿ Interrupted' above the input box) -> idle")
    busy = pane(filled(frame(["> run the tests", "", "⏺ Bash(pytest)", "  ⎿  Running…", ""])))
    check(classify(busy, ws=now_stamp("working", 3)) == "working",
          "a fresh working stamp with no interrupt (e.g. background agents) stays yellow")
    check(classify(busy, ws=now_stamp("working", 200)) == "idle", "a stale working stamp still falls back")
    n = tm.session_need("x", "", "", "idle", webstate=now_stamp("working", 200))
    check(n is not None and n["kind"] == "stuck", "a 200 s old working stamp on an idle dot is 'stuck'")
    n = tm.session_need("x", "", "", "idle", webstate=now_stamp("working", 35 * 86400))
    check(n is None, "a 35-day-old one has aged out (the box's live case)")


def test_hook_sequences():
    print("\nTHE REAL HOOK, FED THE SEQUENCES CLAUDE REALLY SENDS")
    back = pane(filled(frame(["⏺ Bash(rm -rf build)", "  ⎿  User rejected the command", ""])))
    fire(back, "UserPromptSubmit", {"session_id": "c1"})
    fire(back, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
    check(opt(back, "@webstate").startswith("attention") and opt(back, "@webneed").startswith("approval"),
          "PermissionRequest stamps attention + an approval need")
    check(classify(back, ws=opt(back, "@webstate")) == "idle",
          "Esc on it (no Stop, no PostToolUse): the prompt is back, so the dot is green at once")
    fire(back, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(back, "@webstate").startswith("idle"), "the idle Notification rewrites the stamp to idle")
    check(opt(back, "@webneed") == "", "and drops the approval need")

    box = pane(filled(PERMISSION_BOX))
    fire(box, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
    fire(box, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(box, "@webstate").startswith("attention"),
          "the idle Notification leaves attention alone while the box is still on screen")
    check(classify(box, ws=opt(box, "@webstate")) == "attention", "which stays red")

    esc = pane(filled(frame(["> run the tests", "", "⏺ Bash(sleep 100)",
                             "  ⎿  Interrupted · What should Claude do instead?", ""])))
    fire(esc, "UserPromptSubmit", {"session_id": "c1"})
    fire(esc, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "sleep 100"}})
    check(opt(esc, "@webstate").startswith("working"), "Esc sequence: working after PreToolUse")
    check(classify(esc, ws=opt(esc, "@webstate")) == "idle", "Esc fires nothing, yet the dot is green")
    fire(esc, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(esc, "@webstate").startswith("idle"), "the idle Notification takes the working stamp down")
    check(tm.session_need(esc, "", "", "idle", webstate=opt(esc, "@webstate")) is None,
          "so no 'stopped mid-turn' item follows")

    done = pane(filled(frame(["⏺ Built.", ""])))
    fire(done, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "make"}})
    fire(done, "Stop", {})
    fire(done, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(done, "@webneed").startswith("done|"), "a 'done' item survives the idle Notification")
    fire(done, "Notification", {"message": "Claude needs your permission to use Bash"})
    check(opt(done, "@webstate").startswith("attention"), "any other Notification still stamps attention")


def test_webloop():
    print("\nWEBLOOP DOES NOT RE-ARM A LOOP WHOSE CONVERSATION IS GONE (finding 7)")
    s = pane(filled(frame(["⏺ Looping."])))
    state = os.path.join(HOME, ".claude", "webloop", tm._sname(s) + ".json")
    fire(s, "PostToolUse", {"session_id": "conv-A", "tool_name": "CronCreate",
                            "tool_input": {"cron": "*/5 * * * *", "recurring": True}}, script=LOOP)
    check(opt(s, "@webloop") != "" and os.path.exists(state), "CronCreate arms @webloop and remembers the cron")
    tmux("set-option", "-u", "-t", tm._sname(s), "@webloop")
    fire(s, "Stop", {"session_id": "conv-A"}, script=LOOP)
    check(opt(s, "@webloop") != "", "the same conversation's Stop rolls it forward (unchanged)")
    tmux("set-option", "-u", "-t", tm._sname(s), "@webloop")
    fire(s, "Stop", {"session_id": "conv-B"}, script=LOOP)
    check(opt(s, "@webloop") == "", "after /clear or a restart (new session_id) a Stop does NOT re-arm")
    check(not os.path.exists(state), "and the dead loop is forgotten")

    fire(s, "PostToolUse", {"session_id": "conv-C", "tool_name": "CronCreate",
                            "tool_input": {"cron": "*/5 * * * *"}}, script=LOOP)
    fire(s, "SessionStart", {"session_id": "conv-C", "source": "compact"})
    check(os.path.exists(state) and opt(s, "@webloop") != "",
          "SessionStart after a compact keeps the loop (same process, crons alive)")
    fire(s, "SessionStart", {"session_id": "conv-D", "source": "clear"})
    check(not os.path.exists(state) and opt(s, "@webloop") == "",
          "SessionStart after /clear, through webterm-state.sh, forgets and disarms it")
    check(classify(s, ws=opt(s, "@webstate"), loop=opt(s, "@webloop")) == "idle", "so the dot is green")


def _wait_cmd(sid, want, timeout=30.0):
    end = time.time() + timeout
    row = {}
    while time.time() < end:
        row = {x["id"]: x for x in tm.list_sessions()["sessions"]}.get(sid, {})
        if row.get("cmd") == want:
            break
        time.sleep(0.2)
    return row


def test_node_rule():
    print("\nA NODE IS THE AGENT ONLY WHEN IT RUNS CLAUDE OR CODEX (finding: Mac node rule)")
    idle = now_stamp("idle")
    quiet = pane(filled(frame(["⏺ Ready."])))
    pp = "900"
    argvs = {}
    real = getattr(tm, "_proc_argv", None)     # (absent on the old engine)
    tm._proc_argv = lambda pid: argvs.get(pid, [])
    try:
        mcp = {pp: [("906", "node")], "906": [("914", "node"), ("915", "MainThread")]}
        build = {pp: [("906", "node")], "906": [("907", "esbuild")]}
        cases = [
            (["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"], mcp, "idle",
             "node claude-code/cli.js with MCP children"),
            (["node", "/Users/x/.local/bin/claude"], mcp, "idle", "node .../bin/claude with MCP children"),
            (["node", "--max-old-space-size=8192", "/x/@anthropic-ai/claude-code/cli.js"], mcp, "idle",
             "node <flags> .../claude-code/cli.js with MCP children"),
            (["node", "--inspect", "--no-warnings", "/x/claude-code/cli.js"], mcp, "idle",
             "two flags before the script"),
            (["node", "build.mjs"], build, "working", "node build.mjs with a child"),
            (["node", "--claude", "build.mjs"], build, "working", "a flag NAMED --claude does not hide work"),
            (["node", "--label", "codex", "build.mjs"], build, "working",
             "an unknown option's bare value 'codex' does not hide work"),
            (["node", "--title", "claude", "build.mjs"], build, "working", "--title claude build.mjs"),
            (["node", "-r", "/x/claude-code/cli.js", "build.mjs"], build, "working",
             "-r <claude path> preloads; the script is build.mjs"),
            (["node", "-e", "require('/x/claude-code/cli.js')"], build, "working", "node -e runs no script"),
            (["node", "/home/x/orch.mjs", "--agent", "/x/claude-code/cli.js"], build, "working",
             "a claude path in a LATER argument does not count"),
        ]
        for argv, kids, want, label in cases:
            argvs["906"] = argv
            got = classify(quiet, cmd="node", ws=idle, kids=kids, pane_pid=pp)
            check(got == want, "%s -> %s (got %s)" % (label, want, got))
        shim = {pp: [("906", "node")], "906": [("908", "codex")]}
        argvs["906"] = ["node", "/usr/lib/node_modules/@openai/codex/bin/codex.js"]
        check(classify(quiet, cmd="node", ws=idle, kids=shim, pane_pid=pp) == "idle",
              "the codex shim (node codex.js -> one codex child) is idle")
    finally:
        if real is None:
            del tm._proc_argv
        else:
            tm._proc_argv = real
    check(classify(quiet, cmd="2.1.332", ws=idle, kids={pp: [("901", "2.1.332")], "901": [("902", "node")]},
                   pane_pid=pp) == "idle", "a version-string Claude with an MCP child stays idle")
    # Newer Claude Code runs as `claude.exe` (2026-11-30: an idle "Meta" session
    # sat yellow because that name is not in _QUIET_CMDS). The session list and
    # the ps snapshot both normalise the name before it is judged.
    check(tm._norm_cmd("claude.exe") == "claude" and tm._norm_cmd("/usr/local/bin/Claude.EXE") == "Claude"
          and tm._norm_cmd("vim") == "vim", "claude.exe normalises to claude")
    check(classify(quiet, cmd=tm._norm_cmd("claude.exe"), ws=idle) == "idle",
          "an idle claude.exe session is green, not yellow")
    check(classify(quiet, cmd=tm._norm_cmd("claude.exe"), ws=idle,
                   kids={pp: [("911", tm._norm_cmd("claude.exe"))], "911": [("912", "node")]},
                   pane_pid=pp) == "idle", "claude.exe with an MCP child stays idle")
    check(classify(quiet, cmd="vim", ws=idle) == "working", "vim in the foreground stays yellow")
    check(classify(quiet, cmd="make", ws=idle) == "working", "a build in the foreground stays yellow")

    # Real processes, real ps, as tmux reports them.
    js = os.path.join(SCRATCH, "build.mjs")
    with open(js, "w") as f:
        f.write("import {spawn} from 'node:child_process';\n"
                "spawn('sleep', ['60'], {stdio: 'ignore'});\nsetInterval(() => {}, 1000);\n")
    cli_dir = os.path.join(SCRATCH, "lib", "node_modules", "@anthropic-ai", "claude-code")
    os.makedirs(cli_dir, exist_ok=True)
    cli = os.path.join(cli_dir, "cli.js")
    with open(cli, "w") as f:
        f.write("const {spawn} = require('child_process');\n"
                "spawn(process.execPath, ['-e', 'setInterval(()=>{},1000)'], {stdio: 'ignore'});\n"
                "process.stdout.write('\\u276f \\n');\nsetInterval(() => {}, 1000);\n")
    # N5: Claude installed under a folder with a space in its name (as under
    # "~/Library/Application Support"). `ps -o args=` cut the path in two.
    sp_dir = os.path.join(SCRATCH, "App Support", "node_modules", "@anthropic-ai", "claude-code")
    os.makedirs(sp_dir, exist_ok=True)
    sp_cli = os.path.join(sp_dir, "cli.js")
    shutil.copy(cli, sp_cli)
    for line, want, label in (("node %s" % js, "working", "real `node build.mjs` with a child in a plain shell"),
                              ("node --no-warnings %s" % cli, "idle",
                               "real node-hosted Claude (flag, then cli.js) with an MCP child"),
                              ("node '%s'" % sp_cli, "idle",
                               "N5: real node-hosted Claude whose path has a space, with an MCP child")):
        _n[0] += 1
        sid = "dotsnode%04d" % _n[0]
        tmux("new-session", "-d", "-s", tm._sname(sid), "-x", "120", "-y", "24",
             "env -i PATH=\"$PATH\" HOME=\"%s\" bash --norc --noprofile -i" % HOME)
        time.sleep(0.4)
        tmux("send-keys", "-t", tm._sname(sid), line, "Enter")
        row = _wait_cmd(sid, "node")
        time.sleep(0.8)
        got = classify(sid, cmd=row.get("cmd", ""), ws=idle, kids=tm._build_proc_tree(),
                       pane_pid=row.get("pid", ""))
        check(row.get("cmd") == "node" and got == want,
              "%s -> %s (cmd=%s, got %s)" % (label, want, row.get("cmd"), got))


def test_verifier_cases():
    print("\nTHE s04 VERIFIER'S SCREENS (dots_cases.py): A DIALOG ALWAYS WINS RED")
    now = time.time()
    for label, lines, cmd, ws, want in dots_cases.CASES:
        s = pane(lines, rows=max(24, len(lines) + 1))
        got = classify(s, cmd=cmd, ws=dots_cases.stamp_for(ws, now))
        check(got == want, "%s -> %s (got %s)" % (label, want, got))


def test_live_samples():
    print("\nTHE SAVED LIVE SAMPLES (re-verify poll2/): NO FALSE REDS")
    samples = dots_cases.live_samples()
    if not samples:
        print("  (no saved samples at %s; skipped)" % (dots_cases.LIVE_SAMPLES or "MTS_DOTS_SAMPLES, which is not set"))
        return
    import types
    real = tm._tmux
    cur = {}
    tm._tmux = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=cur["t"], stderr="")
    reds = []
    try:
        for label, raw, cmd, ws in samples:
            cur["t"] = raw
            tm._pane_cache.clear()
            if tm.classify_session("x", "", cmd, "", {}, ws, "") == "attention":
                reds.append(label)
    finally:
        tm._tmux = real
    check(not reds, "%d live samples, %d false reds %s" % (len(samples), len(reds), reds[:3]))


def test_hook_needs_the_real_input_box():
    print("\nTHE IDLE NOTIFICATION CLEARS RED ONLY WITH THE REAL INPUT BOX ON SCREEN")
    tall = pane(dots_cases.TALL_ASK, rows=60, cols=100)
    fire(tall, "PreToolUse", {"tool_name": "AskUserQuestion",
                              "tool_input": {"questions": [{"question": "Which approach?"}]}})
    fire(tall, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(tall, "@webstate").startswith("attention"),
          "tallask.sh: a tall question (first option far up) stays attention")
    fake = pane(dots_cases.T + dots_cases.FAKE_NOESC
                + ["─" * 80, " Some new dialog", "", " Choose wisely", " › Allow", " › Deny"])
    fire(fake, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "x"}})
    fire(fake, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(fake, "@webstate").startswith("attention"),
          "an unknown dialog under a fake (indented) frame: no box found, but no real input box -> stays")
    named = pane(dots_cases.T + dots_cases.frame(140, title="my-session"))
    fire(named, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "x"}})
    fire(named, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(named, "@webstate").startswith("idle"),
          "a renamed session's real input box (titled rule) -> the downgrade happens")
    typed = pane(dots_cases.T + dots_cases._TYPED_LIST)
    fire(typed, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "x"}})
    fire(typed, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(typed, "@webstate").startswith("idle"),
          "N3: a numbered list typed in the real input box is still the input box -> downgraded")
    q = pane(dots_cases.T + [dots_cases.RULE80, "\u276f 1. Mac only", "  2. Box only", dots_cases.RULE80,
                             "  3. Chat about this"])
    fire(q, "PreToolUse", {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "Which?"}]}})
    fire(q, "Notification", {"message": "Claude is waiting for your input"})
    check(opt(q, "@webstate").startswith("attention"),
          "N3 guard: options right under a rule, last option below the closing rule -> stays attention")
    mid = pane(filled(frame(LIVE_SPINNER)))
    fire(mid, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "make"}})
    fire(mid, "SessionStart", {"session_id": "c1", "source": "compact"})
    check(opt(mid, "@webstate").startswith("working"), "SessionStart(compact) mid-turn keeps the working stamp")
    fire(mid, "SessionStart", {"session_id": "c2", "source": "startup"})
    check(opt(mid, "@webstate").startswith("idle"), "a real SessionStart (startup) still stamps idle")


def test_all_states():
    print("\nall_states END TO END")
    back = pane(filled(frame(["⏺ Bash(rm -rf build)", "  ⎿  User rejected the command", ""])))
    fire(back, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "deploy"}})
    box = pane(filled(PERMISSION_BOX))
    fire(box, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
    st = tm.all_states()
    check(st["states"].get(back) == "idle" and back not in st["needs"],
          "a dismissed permission box is green with no need (got %r)" % st["states"].get(back))
    check(st["states"].get(box) == "attention" and st["needs"].get(box, {}).get("headline") == "rm -rf build",
          "a real one is red with the hook's headline")



def tmux_set(sid, name, value):
    tm._tmux("set-option", "-t", tm._sname(sid), name, value)


def TMUX_OF(sid):
    return tm._tmux("display-message", "-p", "#{socket_path}").stdout.strip()


def test_parallel_subagents():
    """SubagentStop must not stamp idle while other subagents still run."""
    print("\nPARALLEL SUBAGENTS: IDLE ONLY WHEN THE LAST ONE IS BACK")
    s = pane(filled(frame(["\u23fa Running 3 agents.", ""])))
    fire(s, "UserPromptSubmit", {"session_id": "c1"})
    for i in range(3):
        fire(s, "PreToolUse", {"tool_name": "Task", "tool_input": {"description": "job %d" % i}})
        fire(s, "SubagentStart", {"agent_id": "a%d" % i})
    check(opt(s, "@webstate").startswith("working"), "three subagents started: working")
    fire(s, "SubagentStop", {})
    check(opt(s, "@webstate").startswith("working"), "the first SubagentStop leaves it working (2 still run)")
    fire(s, "SubagentStop", {})
    check(opt(s, "@webstate").startswith("working"), "the second leaves it working (1 still runs)")
    fire(s, "SubagentStop", {})
    check(opt(s, "@webstate").startswith("idle"), "the last SubagentStop stamps idle")
    check(opt(s, "@websubs") == "", "and the count is cleared")
    # Two stops arriving at once.
    p = pane(filled(frame(["\u23fa Two agents.", ""])))
    fire(p, "SubagentStart", {"agent_id": "x"})
    fire(p, "SubagentStart", {"agent_id": "y"})
    import threading
    th = [threading.Thread(target=fire, args=(p, "SubagentStop", {})) for _ in range(2)]
    [t.start() for t in th]
    [t.join() for t in th]
    check(opt(p, "@webstate").startswith("idle") and opt(p, "@websubs") == "",
          "two simultaneous SubagentStops: neither decrement is lost, idle at zero")
    # N1 (final sweep): an Agent call the user refused fired PreToolUse but no
    # SubagentStart / SubagentStop. Counted at PreToolUse it leaked: the last
    # real agent's SubagentStop never stamped idle again.
    n = pane(filled(frame(["\u23fa Refused agent.", ""])))
    fire(n, "UserPromptSubmit", {"session_id": "c1"})
    fire(n, "PreToolUse", {"tool_name": "Agent", "tool_input": {"description": "refused"}})
    fire(n, "PermissionRequest", {"tool_name": "Agent", "tool_input": {"description": "refused"}})
    check(opt(n, "@websubs") == "", "a PreToolUse Agent alone counts no running subagent")
    fire(n, "UserPromptSubmit", {"session_id": "c1"})
    fire(n, "PreToolUse", {"tool_name": "Agent", "tool_input": {"description": "bg"}})
    fire(n, "SubagentStart", {"agent_id": "bg"})
    fire(n, "Stop", {})
    fire(n, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "make"}})
    fire(n, "PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "make"}})
    fire(n, "SubagentStop", {})
    check(opt(n, "@webstate").startswith("idle") and opt(n, "@websubs") == "",
          "refused Agent, then one real background agent: its SubagentStop stamps idle (got %r)"
          % opt(n, "@webstate"))
    # A background subagent outlives the turn: Stop keeps the count (the
    # verifier's sequence), and only a fresh SessionStart resets it.
    v = pane(filled(frame(["\u23fa Background agent.", ""])))
    fire(v, "UserPromptSubmit", {"session_id": "c1"})
    fire(v, "PreToolUse", {"tool_name": "Agent", "tool_input": {"description": "bg one"}})
    fire(v, "SubagentStart", {"agent_id": "b1"})
    fire(v, "Stop", {})
    fire(v, "UserPromptSubmit", {"session_id": "c1"})
    fire(v, "PreToolUse", {"tool_name": "Agent", "tool_input": {"description": "bg two"}})
    fire(v, "SubagentStart", {"agent_id": "b2"})
    fire(v, "SubagentStop", {})
    check(opt(v, "@webstate").startswith("working"),
          "Agent+start, Stop, prompt, Agent+start, SubagentStop: still working (one runs on)")
    fire(v, "SubagentStop", {})
    check(opt(v, "@webstate").startswith("idle"), "and idle once the second one is back")
    r = pane(filled(frame(["\u23fa One agent.", ""])))
    fire(r, "SubagentStart", {"agent_id": "bg"})
    fire(r, "Stop", {})
    check(opt(r, "@websubs") != "", "Stop keeps the count")
    fire(r, "SessionStart", {"source": "compact"})
    check(opt(r, "@websubs") != "", "a compaction keeps it (the turn carries on)")
    fire(r, "SessionStart", {"source": "startup"})
    check(opt(r, "@websubs") == "", "a fresh SessionStart resets it")
    fire(r, "SubagentStop", {})
    check(opt(r, "@webstate").startswith("idle"), "a stop with nothing counted still stamps idle")
    # A count that has not moved for over 30 minutes has gone astray.
    tmux_set(r, "@websubs", "3 3 0 %d" % int(time.time() - 31 * 60))
    fire(r, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "make"}})
    fire(r, "SubagentStop", {})
    check(opt(r, "@webstate").startswith("idle"), "a count idle for 31 minutes is read as zero")
    # The lock: taken over only once it is over 10 s old, never sooner.
    import subprocess as sp
    sock = TMUX_OF(r)
    lock = os.path.join(os.environ.get("TMPDIR") or "/tmp", "webterm-subs-%d-%s-web-%s.lock" % (
        os.getuid(), sp.run(["cksum"], input=sock, capture_output=True, text=True).stdout.split()[0],
        r))
    holder = sp.Popen(["sleep", "60"])
    try:
        fire(r, "SubagentStart", {"agent_id": "q"})
        os.makedirs(lock, exist_ok=True)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write("%d\n" % holder.pid)
        t = threading.Thread(target=fire, args=(r, "SubagentStop", {}))
        t0 = time.time()
        t.start()
        t.join(3)
        check(t.is_alive(), "a live holder's fresh lock is waited for (still waiting after 3 s)")
        t.join(45)
        waited = time.time() - t0
        check(not t.is_alive() and 9 <= waited < 45 and opt(r, "@webstate").startswith("idle"),
              "and taken over only once it is over 10 s old (%.1f s)" % waited)
    finally:
        holder.kill(); holder.wait()
        import shutil as _sh
        _sh.rmtree(lock, ignore_errors=True)


def test_subs_lock_gives_up_on_wall_time():
    """Final sweep 4: a lock held (and kept fresh) by someone else is given up
    on after a set wall time, measured with `date +%s`, not after 1500 rounds
    of a 20 ms sleep that forks stat on every round (about 53 s, not 30)."""
    print("\nSUBS LOCK: GIVES UP ON ELAPSED WALL TIME")
    import subprocess as sp
    import threading
    with open(HOOK) as f:
        src = f.read()
    check('_t0="$(date +%s)"' in src and '${SUBS_LOCK_WAIT:-30}' in src,
        "the wait is wall time from date +%s, 30 s unless set")
    r = pane(filled(frame(["\u23fa Lock test.", ""])))
    sock = TMUX_OF(r)
    lock = os.path.join(os.environ.get("TMPDIR") or "/tmp", "webterm-subs-%d-%s-web-%s.lock" % (
        os.getuid(), sp.run(["cksum"], input=sock, capture_output=True, text=True).stdout.split()[0],
        r))
    os.makedirs(lock, exist_ok=True)
    stop = threading.Event()

    def keep_fresh():               # a holder that never lets go: no takeover
        while not stop.wait(1.0):
            try:
                os.utime(lock)
            except OSError:
                pass
    toucher = threading.Thread(target=keep_fresh, daemon=True)
    toucher.start()
    old = os.environ.get("SUBS_LOCK_WAIT")
    os.environ["SUBS_LOCK_WAIT"] = "4"
    try:
        t = threading.Thread(target=fire, args=(r, "SubagentStart", {"agent_id": "w"}))
        t0 = time.time()
        t.start()
        t.join(20)
        waited = time.time() - t0
        # 4 s by whole seconds of `date` (so 3 to 5 s), plus start-up; generous under load,
        # but nowhere near the minute the round count took.
        check(not t.is_alive() and 2.5 <= waited < 20,
            "a held lock is given up after 4 s of wall time (%.1f s)" % waited)
    finally:
        if old is None:
            os.environ.pop("SUBS_LOCK_WAIT", None)
        else:
            os.environ["SUBS_LOCK_WAIT"] = old
        stop.set()
        toucher.join(3)
        import shutil as _sh
        _sh.rmtree(lock, ignore_errors=True)


def test_install_wires_subagent_start():
    """hooks/install.sh wires every event the count needs, in a throwaway HOME."""
    print("\nINSTALL.SH WIRES SubagentStart AND SubagentStop")
    home = os.path.join(SCRATCH, "install-home")
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    r = subprocess.run(["bash", os.path.join(HERE, "hooks", "install.sh")], capture_output=True,
                       text=True, env=dict(os.environ, HOME=home), timeout=30)
    with open(os.path.join(home, ".claude", "settings.json")) as f:
        d = json.load(f)
    cmds = lambda ev: [h["command"] for e in d["hooks"].get(ev, []) for h in e["hooks"]]
    check(r.returncode == 0 and any(c.endswith("webterm-state.sh\" SubagentStart") for c in cmds("SubagentStart"))
          and any(c.endswith("webterm-state.sh\" SubagentStop") for c in cmds("SubagentStop")),
          "SubagentStart and SubagentStop both run webterm-state.sh")


def test_subagent_stress():
    """20 parallel SubagentStart then 19 parallel SubagentStop, 5 rounds: exact."""
    print("\nSUBAGENT COUNT UNDER LOAD: 20 STARTS, 19 STOPS, 5 ROUNDS")
    import threading
    exact = []
    for rnd in range(5):
        sid = pane(filled(frame(["\u23fa Twenty agents.", ""])))
        fire(sid, "UserPromptSubmit", {"session_id": "c1"})
        for event, n in (("SubagentStart", 20), ("SubagentStop", 19)):
            th = [threading.Thread(target=fire, args=(sid, event, {"agent_id": "a%d" % k}))
                  for k in range(n)]
            [t.start() for t in th]
            [t.join() for t in th]
        f = (opt(sid, "@websubs") or "0 0 0 0").split()
        exact.append((int(f[1]), int(f[2]), opt(sid, "@webstate").split(":")[0]))
    check(all(e == (20, 19, "working") for e in exact),
          "every round counts all 20 starts and 19 stops, and stays working (%s)" % exact)

def main():
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    tmux("kill-server")
    try:
        for t in (test_transcript_vs_live_row, test_padding, test_attention_stamp, test_esc_mid_turn,
                  test_hook_sequences, test_webloop, test_node_rule, test_verifier_cases,
                  test_live_samples, test_hook_needs_the_real_input_box, test_all_states,
                  test_parallel_subagents, test_install_wires_subagent_start, test_subs_lock_gives_up_on_wall_time,
                  test_subagent_stress):
            try:
                t()
            except Exception as e:
                import traceback
                traceback.print_exc()
                check(False, "%s raised %r" % (t.__name__, e))
    finally:
        tmux("kill-server")
        shutil.rmtree(SCRATCH, ignore_errors=True)
    print(f"\n{'All ' + str(passed) + ' checks passed.' if not failed else str(failed) + ' FAILED, ' + str(passed) + ' passed.'}")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
