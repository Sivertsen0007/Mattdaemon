#!/usr/bin/env python3
"""Agent collaboration (agent-driven rooms), end to end against a fake box.

No real box and no real room tool: the "box" is a set of real shells in tmux
sessions on a scratch socket, its input route types into them, and the room
tool is a tiny command over files in a temp folder whose status JSON carries
each member's session and invited fields. A fake agent on PATH writes down
which room, session and brief it was started with. It proves:

  the collab block is validated (unknown keys, a missing status command,
    line breaks, roomFile rules; openCommand is optional and unused) and a
    command with any {placeholder} is refused - the verifiers' templates
    (adv1, adv2, adv4) among them,
  values never go into a command line: they reach the command as one JSON
    object on stdin, and every hostile value (quotes, $(...), backticks, ;,
    newlines, NUL) arrives byte for byte through a real shell and a fake ssh
    and never runs,
  status members carry session and invited (missing: null and false), and a
    member's session maps to a running session: a Mattdaemon sid,
    tmux:web-<id> on the box, tmux:<name> on the Mac, else the agent's one
    running session there; with two it never guesses,
  every session Mattdaemon starts has MATTDAEMON_SESSION=<its sid>,
  rooms come only from the status command (and go when it stops reporting
    them); it runs less often while no room is open, and backs off on failure,
  the poller nudges with exactly the fixed line, only idle members with an
    empty input box and unread messages, once per new batch; the Enter waits
    until the box holds that line alone, and a line the operator typed in
    front of is taken back out exactly; a box member is left to the page,
  a member with news and no session is a notice; Open starts it in the room
    (MATTDAEMON_ROOM), once; an ask starts the right agent on the right host
    with the brief as a file (MATTDAEMON_BRIEF), once,
  partner brief files do not linger, and the thread and auto-open back off,
  the thread is read from a local file and through the box's file route,
  closing runs closeCommand with the summary,
  the browser bridge keeper never starts its command more than once per 30 s.

Run: python3 test_collab.py
"""
import json
import subprocess
import os
import socket
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("collab")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="mts-collab-"))
BIN = os.path.join(TMP, "bin")
OUT = os.path.join(TMP, "out")
os.makedirs(BIN)
os.makedirs(OUT)
os.environ["TERMINAL_HOME"] = TMP
os.environ["HISTFILE"] = os.path.join(TMP, "bash_history")

import agentconn as ac  # noqa: E402
import collabrooms as cr  # noqa: E402

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def wait_for(fn, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return fn()


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def script(name, body):
    path = os.path.join(BIN, name)
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)
    return path


# argv as JSON, one file per call: what a command really received.
script("argv", "#!/usr/bin/env python3\nimport json, os, sys\n"
       "open(os.environ['ARGV_OUT'], 'w').write(json.dumps(sys.argv[1:]))\n")
# ssh as the far side sees it: the words after the host, joined by spaces,
# parsed again by a shell.
script("ssh", '#!/bin/bash\nwhile [ $# -gt 0 ]; do case "$1" in --) shift; break;; '
       '-[BbcDEeFIiJLlmOoPpQRSWw]) shift 2;; -*) shift;; *) break;; esac; done\n'
       'shift\nexec /bin/sh -c "$*"\n')
# The agent: which room and brief it was started with, then a small stand-in
# for Claude at its prompt. It draws the input box with what is typed in it -
# $OUT/typed-<id> plays the operator's draft (DIM: a grey hint) in front of
# what came in on the keyboard - and Enter submits the box to $OUT/<id>.sent.
script("fakeagent", """#!/bin/sh
{ printf "id=%%s client=%%s room=%%s session=%%s\\n" "$1" "$2" "$MATTDAEMON_ROOM" "$MATTDAEMON_SESSION"
  if [ -n "$MATTDAEMON_BRIEF" ]; then printf "brief-file=%%s\\n" "$MATTDAEMON_BRIEF"; cat "$MATTDAEMON_BRIEF"; fi
} > %(o)s/"$1".tmp; mv %(o)s/"$1".tmp %(o)s/"$1".out
exec %(py)s %(b)s/fakeclaude.py "$1"
""" % {"o": OUT, "b": BIN, "py": sys.executable})
script("fakeclaude.py", r"""import os, select, sys, termios, tty
aid, out = sys.argv[1], %(o)r
fd = sys.stdin.fileno()
tty.setraw(fd)
buf = ""
def typed():
    try:
        return open(os.path.join(out, "typed-" + aid)).read()
    except OSError:
        return ""
while True:
    t = typed()
    shown = "\x1b[2mTry fix the tests\x1b[0m" if t == "DIM" and not buf else (t if t != "DIM" else "") + buf
    rule = "\u2500" * 40
    sys.stdout.write("\x1b[H\x1b[2J\u23fa ready\r\n\r\n" + rule + "\r\n\u276f " + shown + "\r\n"
                     + rule + "\r\n  ? for shortcuts\r\n")
    sys.stdout.flush()
    if select.select([fd], [], [], 0.3)[0]:
        data = os.read(fd, 4096).decode("utf-8", "replace")
        for ch in data:
            if ch == "\r":
                with open(os.path.join(out, aid + ".sent"), "a") as f:
                    f.write(((t if t != "DIM" else "") + buf) + "\n")
                buf = ""
            elif ch == "\x03":
                buf = ""
            elif ch in "\x7f\x08":
                buf = buf[:-1]
            else:
                buf += ch
""" % {"o": OUT})
os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "")

NASTY = "it's \"quoted\"; $(touch %s/PWNED) `touch %s/PWNED2` & ok \\ end" % (TMP, TMP)


def test_block():
    print("THE COLLAB BLOCK")
    good = {"statusCommand": "tool status --json", "openCommand": "tool open --stdin-json",
            "closeCommand": "ssh box 'cd /srv && tool close --stdin-json'",
            "roomFile": "/srv/rooms/{room}.jsonl"}
    c = ac.normalise({"kind": "command", "folder": TMP, "command": "x", "hosts": "both",
                      "collab": good})
    check(c["collab"]["openCommand"] == good["openCommand"] and c["collab"]["roomFileHost"] == "vps",
          "a good block is kept; roomFile on a VPS-capable connection defaults to the box")
    check(ac.normalise({"kind": "command", "folder": TMP, "command": "x",
                        "collab": json.dumps(good)})["collab"]["roomFileHost"] == "local",
          "the block may come as JSON text; a Mac-only connection reads the file here")
    check("collab" not in ac.normalise({"kind": "command", "folder": TMP, "command": "x"}),
          "no block, no collab key")
    check(ac.normalise_collab(dict(good, statusCommand='tool status --home "${HOME}"'))["statusCommand"]
          .endswith('"${HOME}"'), "a shell's own ${NAME} is not a placeholder")
    check(ac.normalise_collab({"statusCommand": "x"}) == {"statusCommand": "x"},
          "only the status command is needed (agents open their own rooms)")
    bad = [({"openCommand": "x"}, "needs a statusCommand"),
           (dict(good, bogus="1"), "unknown key"),
           (dict(good, openCommand="tool open {goal}"), "has a placeholder ({goal})"),
           (dict(good, openCommand="tool open --goal {goal:remote}"), "has a placeholder"),
           (dict(good, closeCommand="tool close {room}"), "has a placeholder ({room})"),
           (dict(good, readCommand="tool cat {room}"), "has a placeholder"),
           (dict(good, statusCommand="tool status {client}"), "is given nothing"),
           (dict(good, statusCommand="a\nb"), "one line"),
           (dict(good, roomFile="rooms/{room}.jsonl"), "absolute"),
           (dict(good, roomFile="/srv/rooms/x.jsonl"), "contain {room}"),
           (dict(good, roomFile="/srv/../{room}"), "absolute"),
           (dict(good, roomFile="/srv/{room}/{goal}"), "only use {room}"),
           (dict(good, roomFileHost="moon"), "local or vps"),
           ("not json", "must be JSON"), ([1], "an object")]
    for blk, why in bad:
        try:
            ac.normalise({"kind": "command", "folder": TMP, "command": "x", "collab": blk})
            check(False, "refused (%s)" % why)
        except ac.ConnError as e:
            check(why in str(e), "refused: %s (%s)" % (why, str(e)[:90]))
    try:
        ac.normalise_collab(dict(good, openCommand="tool open --goal {goal}"))
    except ac.ConnError as e:
        check("stdin" in str(e) and "goal" in str(e), "the error says the values arrive on stdin")


# What the command received on stdin, as a list of [field, value] pairs, plus
# whether a canary ran. The receiver is a real program reading stdin.
script("readjson", "#!/usr/bin/env python3\nimport json, os, sys\n"
       "data = sys.stdin.buffer.read()\n"
       "open(os.environ['STDIN_OUT'], 'wb').write(data)\n"
       "print(json.dumps({'room': 'c-stdin-room'}))\n")

HOSTILE = ["a'b", "$(touch %s/PWNED)" % TMP, "`touch %s/PWNED`" % TMP, "x; touch %s/PWNED" % TMP,
           "x\ntouch %s/PWNED" % TMP, "\\", "'", "\"$(touch %s/PWNED)\"" % TMP,
           "a' ; touch %s/PWNED ; '" % TMP, "-rf", "--goal", "{goal}", "{goal:remote}", "x\x00y",
           "x\\'y", "${HOME}", "$HOME", "!!", "*", "~", "> %s/PWNED" % TMP, "日本語 ü é", " "]


def run_stdin(cmd, key, values):
    """Run `cmd` the way the engine does (shell, values as stdin JSON)."""
    import subprocess
    out = os.path.join(TMP, "stdin.out")
    if os.path.exists(out):
        os.remove(out)
    r = subprocess.run(cmd, shell=True, input=ac.stdin_json(key, values), capture_output=True,
                       env=dict(os.environ, STDIN_OUT=out), timeout=10)
    raw = open(out, "rb").read() if os.path.exists(out) else b""
    return r, raw


def test_quoting():
    print("\nVALUES GO TO STDIN, NEVER INTO A COMMAND LINE")
    for where, cmd in (("a local shell", "readjson"),
                       ("ssh, remote command in quotes", "ssh box 'cd / && readjson'"),
                       ("ssh, remote command unquoted", "ssh -o BatchMode=yes box cd / '&&' readjson")):
        bad = []
        for v in HOSTILE:
            if os.path.exists(TMP + "/PWNED"):
                os.remove(TMP + "/PWNED")
            vals = {"agents": [v, "b"], "client": v, "goal": v, "card": v}
            _, raw = run_stdin(cmd, "openCommand", vals)
            want = ac.stdin_json("openCommand", vals)
            got = json.loads(raw.decode("utf-8")) if raw else None
            if raw != want or os.path.exists(TMP + "/PWNED") \
                    or got != {"agents": [ac.clean_value("agent", v), "b"],
                               "client": ac.clean_value("client", v),
                               "goal": ac.clean_value("goal", v), "card": ac.clean_value("card", v)}:
                bad.append(v)
        check(not bad, "through %s: all %d hostile values arrive byte for byte, nothing runs %s"
              % (where, len(HOSTILE), bad[:3]))
    _, raw = run_stdin("ssh box readjson", "closeCommand", {"room": "c-room-1", "summary": NASTY})
    check(json.loads(raw.decode()) == {"room": "c-room-1", "summary": NASTY}
          and not os.path.exists(TMP + "/PWNED"), "close: room and summary as JSON on stdin")
    check(ac.stdin_json("readCommand", {"room": "c-room-1"}) == b'{"room":"c-room-1"}\n',
          "read: the room as JSON")
    data = ac.stdin_json("openCommand", {"agents": ["a"], "client": "c", "goal": "ü", "card": ""})
    check(data.decode("utf-8").endswith("\n") and "ü" in data.decode("utf-8"), "UTF-8, one line")
    check(len(ac.clean_value("goal", "x" * 5000)) == ac.VALUE_MAX["goal"], "a value is cut to its limit")
    try:
        ac.stdin_json("openCommand", {"agents": ["x" * 70] * 2000, "client": "", "goal": "", "card": ""})
        check(False, "stdin over the cap is refused")
    except ac.ConnError as e:
        check("KB" in str(e), "stdin over %d KB is refused" % (ac.STDIN_MAX // 1024))
    try:
        ac.stdin_json("closeCommand", {"room": "r"})
        check(False, "a missing value is refused")
    except ac.ConnError:
        check(True, "a missing value is refused")
    line = ac.with_env("clear; cd /x && run", {"MATTDAEMON_ROOM": "c-r1", "B": "a b'c"})
    check(line == "clear; export B='a b'\"'\"'c' MATTDAEMON_ROOM=c-r1; cd /x && run",
          "with_env exports, quoted, after the clear (%s)" % line)
    try:
        ac.with_env("clear; x", {"A;rm": "1"})
        check(False, "a bad variable name is refused")
    except ac.ConnError:
        check(True, "a bad variable name is refused")
    check(ac.parse_room_answer('noise\n{"room": "c-20261204-ab12"}\n') == "c-20261204-ab12",
          "the room id is read off the open command's output")
    for bad in ('{"room": "../../etc"}', '{"room": "AB"}', "nothing", '{"other": 1}'):
        try:
            ac.parse_room_answer(bad)
            check(False, "refused room answer %r" % bad)
        except ac.ConnError:
            check(True, "refused room answer %r" % bad)
    st = ac.parse_status(json.dumps({"rooms": [
        {"id": "c-room-1", "members": [{"agent": "a", "where": "mac", "unread": "2"},
                                        {"agent": "b", "where": "moon", "unread": 1}],
         "asks": [{"n": 3, "agent": "c", "on": "box", "brief": "go"}, {"n": 4, "agent": "c", "on": "x"}],
         "last_n": 4},
        {"id": "Bad Id"}]}))
    check(len(st) == 1 and st[0]["members"] == [{"agent": "a", "where": "mac", "unread": 2,
                                                 "session": None, "invited": False}]
          and [a["n"] for a in st[0]["asks"]] == [3] and st[0]["last_n"] == 4,
          "status: bad rooms, members and asks are dropped, numbers become numbers; an older "
          "tool without session/invited reads as null and false")
    st = ac.parse_status(json.dumps({"rooms": [{"id": "c-room-2", "opened_by": "a@box", "members": [
        {"agent": "a", "where": "box", "unread": 0, "session": "tmux:web-ab12", "invited": False},
        {"agent": "b", "where": "mac", "unread": 1, "session": "e5f6a7b8c9d0", "invited": True}]}]}))
    check(st[0]["members"][0]["session"] == "tmux:web-ab12" and st[0]["members"][1]["invited"] is True
          and st[0]["members"][1]["session"] == "e5f6a7b8c9d0" and st[0]["opened_by"] == "a@box",
          "status: session, invited and opened_by are kept")
    st = ac.parse_status(json.dumps({"rooms": [{"id": "c-room-3", "goal": "", "members": [
        {"agent": "tracking", "where": None, "unread": 1, "session": None, "invited": True},
        {"agent": "sem", "where": "box", "unread": 0, "session": "md-42", "invited": False},
        {"agent": "ghost", "where": None, "unread": 1, "invited": False}]}]}))
    check([(m["agent"], m["where"], m["session"]) for m in st[0]["members"]]
          == [("tracking", None, None), ("sem", "box", "md-42")],
          "an invited member's where may be null (machine not known yet); a joined one's may not")
    th = ac.parse_thread('{"n":1,"from":"system","kind":"invite","text":"sem invited tracking"}\n')
    check(th[0]["kind"] == "invite", "an invite line is its own kind in the thread")
    th = ac.parse_thread('{"n":2,"from":"b@box","kind":"say","text":"hi"}\nnot json\n'
                         '{"n":1,"from":"system","kind":"join","text":"x"}\n{"n":3,"kind":"ask-partner",'
                         '"text":"need c","ask":{"agent":"c","on":"mac","brief":"b"}}\n{"n":4,"te')
    check([m["n"] for m in th] == [1, 2, 3] and th[2]["ask"]["on"] == "mac",
          "thread: in order, the half-written last line skipped, the ask kept")


# The second verifier's templates (adv4): every one of them is refused now,
# because it has a placeholder at all - no shell parsing is involved.
ADV4 = [
    "sshpass -p secret ssh host tool --goal {goal}", "sshpass -f /dev/null ssh host tool --goal {goal}",
    "sudo -u root ssh host tool --goal {goal}", "env -u FOO ssh host tool --goal {goal}",
    "nice -n 5 ssh host tool --goal {goal}", "timeout -s KILL 10 ssh host tool --goal {goal}",
    "stdbuf -oL ssh host tool {goal}", "stdbuf -o L ssh host tool {goal}", "arch -arm64 ssh host tool {goal}",
    "exec -a foo ssh host tool {goal}", "bash -o pipefail -c tool\\ {goal}", "bash -O extglob -c tool\\ {goal}",
    "sh -e -c tool\\ {goal}", "watch -n1 tool {goal}", "xargs -0 ssh host tool {goal}",
    "ssh host tool --goal {goal:remote}", "ssh -p22 host tool {goal:remote}", "ssh host -p 22 tool {goal:remote}",
    "command ssh host tool {goal:remote}", "FOO=1 ssh host tool {goal:remote}", "s\\sh host tool {goal}",
    "'ssh' host tool {goal}", "$'ssh' host tool {goal}", "\"$HOME\"/bin/ssh host tool {goal}",
    "${SSH:-ssh} host tool {goal}", "$(echo ssh) host tool {goal}", "{ ssh host tool {goal}; }",
    "if true; then ssh host tool {goal}; fi", "! ssh host tool {goal}",
    "while false; do :; done; ssh host tool {goal}", "time -p ssh host tool {goal}",
    "case x in x) ssh host tool {goal};; esac", "ssh host 'tool' {goal:remote}",
    "ssh host tool --goal={goal:remote}", "tool --goal={goal}", "[[ {goal} == x ]] && tool", "tool >{goal}",
    # and the first verifier's (adv1, adv2)
    "printf '%s\\n' {goal}", "ssh host printf '%s\\n' {goal}", "ssh host 'printf \"%s\\n\" {goal}'",
    'my-tool open --goal "{goal}"', "printf %s $'{goal}'", "eval printf %s {goal}",
]


def test_adversarial():
    print("\nADVERSARIAL: EVERY PLACEHOLDER IS REFUSED (adv1, adv2, adv4)")
    let = []
    for t in ADV4:
        for key in ("openCommand", "closeCommand", "readCommand"):
            blk = {"statusCommand": "true", "openCommand": "tool open --stdin-json"}
            blk[key] = t
            try:
                ac.normalise_collab(blk)
                let.append((key, t))
            except ac.ConnError as e:
                if "placeholder" not in str(e):
                    let.append((key, t, str(e)))
    check(not let, "all %d templates refused in every command, because of the placeholder %s"
          % (len(ADV4), let[:2]))
    check(not hasattr(ac, "fill_collab") and not hasattr(ac, "check_placeholders"),
          "no code puts a value into a command line any more")

    print("\nADVERSARIAL: IDS AND NAMES (adv3)")
    for r in ("abcdef\n", "../../etc", "abc/def12", "ABCDEF1", "abcde", "a" * 41):
        check(not ac.ROOM_RE.match(r) and ac.room_file({"roomFile": "/srv/{room}.jsonl"}, r) is None,
              "room id %r refused" % r)
    check(ac.room_file({"roomFile": "/srv/{room}.jsonl"}, "abcdef") == "/srv/abcdef.jsonl", "a good one kept")
    try:
        ac.parse_room_answer('{"room": "abcdef\\n"}')
        check(False, "a room id with a trailing newline from the open command is refused")
    except ac.ConnError:
        check(True, "a room id with a trailing newline from the open command is refused")
    for bad in ("A;B", "a", "X=1", "PATH x", "ROOM\n"):
        try:
            ac.with_env("clear; claude", {bad: "1"})
            check(False, "env name %r refused" % bad)
        except ac.ConnError:
            check(True, "env name %r refused" % bad)
    line = ac.with_env("clear; cd /x && claude", {"MATTDAEMON_ROOM": "abc'$(id)"})
    got = subprocess.run(["/bin/sh", "-c", line.replace("clear; ", "").replace(
        "cd /x && claude", 'printf %s "$MATTDAEMON_ROOM"')], capture_output=True, text=True).stdout
    check(got == "abc'$(id)", "an env value arrives intact (%r)" % got)
    st = ac.parse_status(json.dumps({"rooms": [{"id": "room-0001\n"}, {"id": "room-0002", "members": [
        {"agent": "a", "where": "mac", "unread": True}]}]}))
    check([r["id"] for r in st] == ["room-0002"] and st[0]["members"][0]["unread"] == 0,
          "status: an id with a newline is dropped, a bool unread is 0")
    stored = {"state": "open", "nudged": {}}
    sr = {"last_n": 5, "members": [{"agent": "a", "where": "mac", "unread": 1, "session": "s1"},
                                   {"agent": "b", "where": "box", "unread": 2, "session": "vps:s2"}]}
    running = {"s1": {"host": "local"}, "vps:s2": {"host": "vps"}}
    check(cr.plan_room(stored, sr, lambda m: cr.resolve_session(m, running, []),
                       {"s1": "idle", "vps:s2": "idle"}, {"s1": "-zsh", "vps:s2": "/bin/bash"})[0] == [],
          "a login shell (-zsh) or a shell by path is a plain shell: never nudged")
    st = ac.parse_status(json.dumps({"rooms": [{"id": "room-0003", "members": [
        {"agent": "a", "where": "mac", "session": "x; rm -rf ~"},
        {"agent": "b", "where": "box", "session": "tmux:web-" + "z" * 300},
        {"agent": "c", "where": "box", "session": ["tmux:web-1"], "invited": "yes"}]}]}))
    check([m["session"] for m in st[0]["members"]] == [None, None, None]
          and [m["invited"] for m in st[0]["members"]] == [False, False, False],
          "status: a session that is not a session id or tmux name is dropped, invited is a real true only")

    print("\nTHE PROMPT IS EMPTY, OR NOT")
    import terminal_manager as tmm
    from dots_cases import frame

    def empty(rows, ansi=None):
        plain = "\n".join(rows)
        return cr.prompt_is_empty(plain, ansi if ansi is not None else plain,
                                  tmm._unpadded_lines, tmm._input_box)
    check(empty(["⏺ done", ""] + frame(60)), "Claude's empty input box")
    check(not empty(["⏺ done", ""] + frame(60, typed="❯ fix the login bug")), "a draft is not empty")
    check(not empty(["⏺ done", ""] + frame(60, typed="❯ ")[:2] + ["  second line"] + frame(60)[2:]),
          "nor is a second line of a draft")
    rows = ["⏺ done", ""] + frame(60, typed="❯ Try \"fix lint errors\"")
    ansi = [r if not r.startswith("❯") else "❯ \x1b[2mTry \"fix lint errors\"\x1b[22m" for r in rows]
    check(empty(rows, "\n".join(ansi)), "a dim placeholder hint is empty")
    ansi = [r if not r.startswith("❯") else "❯ \x1b[2mTry\x1b[0m my draft" for r in rows]
    check(not empty(rows, "\n".join(ansi)), "text after the hint is not")
    ansi = [r if not r.startswith("❯") else "❯ \x1b[7mT\x1b[0;2mry \"fix lint errors\"\x1b[0m" for r in rows]
    check(empty(rows, "\n".join(ansi)), "the cursor (an inverse cell) on the dim hint is still empty")
    ansi = [r if not r.startswith("❯") else "❯ my \x1b[7md\x1b[27mraft" for r in rows]
    check(not empty(rows, "\n".join(ansi)), "an inverse cursor inside real typing is not")
    one = ["⏺ done", ""] + frame(60, typed="❯ y")
    ansi = [r if not r.startswith("❯") else "❯ \x1b[7my\x1b[27m" for r in one]
    check(not empty(one, "\n".join(ansi)),
          "a one-letter draft with the cursor on it (inverse, no dim text) is not empty")
    check(not empty(["$ ls", "file", "$ "]), "a plain shell has no input box: not empty")
    check(not empty(["⏺ x"] + ["─" * 60, " Do you want to proceed?", " ❯ 1. Yes", "   2. No", "─" * 60]),
          "a question box is not an empty prompt")


def test_pure():
    print("\nWHICH SESSION A MEMBER IS")
    running = {"abc123": {"host": "local", "tmux": "web-abc123"},
               "def456": {"host": "local", "tmux": "web-def456"},
               "vps:b0b0b0": {"host": "vps", "tmux": None},
               "vps:c1c1c1": {"host": "vps", "tmux": None}}
    R = cr.resolve_session
    check(R({"agent": "b", "where": "box", "session": "tmux:web-b0b0b0"}, running, []) == ("vps:b0b0b0", "session"),
          "tmux:web-<id> on the box is the box session vps:<id>")
    check(R({"agent": "a", "where": "mac", "session": "tmux:web-def456"}, running, []) == ("def456", "session"),
          "tmux:<name> on the Mac is the session with that tmux name")
    check(R({"agent": "a", "where": "mac", "session": "abc123"}, running, []) == ("abc123", "session")
          and R({"agent": "b", "where": "box", "session": "vps:c1c1c1"}, running, []) == ("vps:c1c1c1", "session"),
          "a Mattdaemon sid is that session")
    check(R({"agent": "b", "where": "box", "session": "c1c1c1"}, running, []) == ("vps:c1c1c1", "session"),
          "a box member's bare id is its vps: session")
    check(R({"agent": "a", "where": "mac", "session": "vps:b0b0b0"}, running, []) == (None, "none"),
          "a session on the other machine is not the member's")
    check(R({"agent": "a", "where": "mac", "session": None}, running, ["def456"]) == ("def456", "fallback"),
          "no session given: the agent's one running session there")
    check(R({"agent": "a", "where": "mac", "session": "tmux:gone"}, running, ["abc123"]) == ("abc123", "fallback")
          and R({"agent": "a", "where": "mac", "session": "nope00"}, running, ["abc123"]) == ("abc123", "fallback"),
          "a session that is not running: the fallback too")
    check(R({"agent": "a", "where": "mac"}, running, ["abc123", "def456"]) == (None, "many"),
          "two running there: no guess")
    check(R({"agent": "a", "where": "mac"}, running, []) == (None, "none"), "none running: none")
    check(R({"agent": "b", "where": "box", "session": "tmux:other"}, running, ["vps:c1c1c1"])
          == ("vps:c1c1c1", "fallback"), "a box tmux name that is not a web session: the fallback")

    named = {"abc123": {"host": "local", "tmux": "web-abc123", "name": "\u25cfA"},
             "def456": {"host": "local", "tmux": "web-def456", "name": "\u25cfC"}}
    check(R({"agent": "a", "where": "mac", "session": "def456"}, named, ["abc123"], "\u25cfA")
          == ("abc123", "fallback")
          and R({"agent": "a", "where": "mac", "session": "tmux:web-def456"}, named, [], "\u25cfA")
          == (None, "none")
          and R({"agent": "a", "where": "mac", "session": "abc123"}, named, [], "\u25cfA")
          == ("abc123", "session"),
          "a recorded session that is another agent's is not this member's: the fallback rules apply")
    inv = {"agent": "g", "where": None, "invited": True, "session": None}
    check(R(inv, running, ["vps:c1c1c1"]) == ("vps:c1c1c1", "fallback")
          and R(inv, running, ["abc123", "vps:c1c1c1"]) == (None, "many")
          and R(dict(inv, session="tmux:web-b0b0b0"), running, []) == ("vps:b0b0b0", "session"),
          "an invited member with no machine yet is looked for on both, still never a guess")
    check(cr.member_who(inv) == "g@invited", "and is named g@invited here")

    print("\nWHO GETS NUDGED, WHO GETS A NOTICE")
    stored = {"state": "open", "nudged": {"c@mac": 7}, "woken": {}}
    sr = {"last_n": 7, "members": [{"agent": "a", "where": "mac", "unread": 2, "session": "s1"},
                                   {"agent": "b", "where": "box", "unread": 1, "session": "vps:s2"},
                                   {"agent": "c", "where": "mac", "unread": 3, "session": "s3"},
                                   {"agent": "d", "where": "box", "unread": 1, "session": None},
                                   {"agent": "e", "where": "mac", "unread": 1}]}
    running = {"s1": {"host": "local"}, "vps:s2": {"host": "vps"}, "s3": {"host": "local"},
               "e1": {"host": "local"}, "e2": {"host": "local"}}
    res = lambda m: cr.resolve_session(m, running, {"e": ["e1", "e2"]}.get(m["agent"], []))  # noqa: E731
    nud, wakes = cr.plan_room(stored, sr, res, {"s1": "idle", "vps:s2": "working", "s3": "idle",
                                                "e1": "idle", "e2": "idle"})
    check(nud == [("s1", "a@mac", 7)], "only the idle member with unread news not yet nudged (%s)" % nud)
    check([w[1] for w in wakes] == ["d@box"], "a member with news and no session is a notice; two sessions is neither (%s)"
          % [w[1] for w in wakes])
    check(cr.plan_room(dict(stored, woken={"d@box": 7}), sr, res, {})[1] == [],
          "a notice handled for this batch does not come back")
    check(cr.plan_room(stored, dict(sr, members=[{"agent": "a", "where": "mac", "unread": 0}]), res,
                       {"s1": "idle"}) == ([], []), "nothing unread, nothing to do")
    for st in ("attention", "looping", "offline", None):
        check(cr.plan_room(stored, sr, res, {"s1": st})[0] == [], "a member that is %s is left alone" % st)
    check(cr.plan_room(dict(stored, state="closed"), sr, res, {"s1": "idle"}) == ([], []),
          "a closed room nudges nobody")
    check(cr.plan_room(stored, sr, res, {"s1": "idle"}, {"s1": "zsh"})[0] == [],
          "a member back at a plain shell (its agent ended) is never nudged")
    check(cr.plan_room(stored, sr, res, {"s1": "idle"}, {"s1": "claude"})[0] == [("s1", "a@mac", 7)],
          "one running its agent is")

    print("\nTHE NUDGE LINE NAMES THE SENDER")
    check(cr.nudge_line("sem@box") == "Mattdaemon: sem wrote to you - read it with collab.py read "
          "and answer with collab.py say sem '...'", "the sender and how to answer it (%s)" % cr.nudge_line("sem@box"))
    check(cr.nudge_line("tracking_2-x").count("tracking_2-x") == 2, "a bare agent id works too")
    for bad in ("", None, "system", "Sem@box", "a b@mac", "x';rm -rf ~@box", "a" * 42, "-x@box", "é@mac",
                "a\nb@box", "$(id)@box"):
        check(cr.nudge_line(bad) == cr.NUDGE_LINE, "%r: the plain line" % (bad,))
    check(all(cr.nudge_line(x).isascii() and "\n" not in cr.nudge_line(x) for x in ("sem@box", "", "é")),
          "always one line of ASCII")

    print("\nBACKOFF")
    now = [1000.0]
    bo = cr.Backoff(every=10, most=120, clock=lambda: now[0])
    check(bo.start() and not bo.start(), "one run at a time")
    bo.done(False)
    check(not bo.start(), "after a failure it waits")
    now[0] += 20
    check(bo.start(), "20 s after one failure it runs again")
    bo.done(False)
    now[0] += 39
    check(not bo.start(), "two failures: it waits 40 s")
    now[0] += 1
    check(bo.start(), "and runs after them")
    for _ in range(6):
        bo.done(False)
        bo.busy = False
    check(bo.wait == 120, "never longer than the cap (%s)" % bo.wait)
    bo.done(True)
    check(bo.wait == 10, "one success and it is back to every 10 s")

    print("\nTHE BROWSER BRIDGE KEEPER")
    now[0] = 0.0
    starts, up = [], [False]
    settings = {"url": "ws://127.0.0.1:1", "keepRunning": True, "startCommand": "bridge --go"}
    k = cr.BridgeKeeper(lambda: settings, check=lambda h, p: up[0],
                        start=lambda c: starts.append(c), clock=lambda: now[0])
    k.tick()
    check(starts == ["bridge --go"], "not listening: started")
    for t in (1, 5, 10, 29.9):
        now[0] = t
        k.tick()
    check(len(starts) == 1, "and not again within 30 s, however often it is found down")
    now[0] = 30.0
    k.tick()
    check(len(starts) == 2, "once 30 s have passed it starts it again")
    up[0] = True
    now[0] = 100.0
    k.tick()
    check(len(starts) == 2 and k.state["up"], "listening: left alone")
    settings["keepRunning"] = False
    up[0] = False
    now[0] = 200.0
    k.tick()
    check(len(starts) == 2 and k.state["up"] is False, "keep-running off: only checked, never started")
    k2 = cr.BridgeKeeper(lambda: {"url": "ws://127.0.0.1:1", "keepRunning": True, "startCommand": "x"},
                         check=lambda h, p: False, start=lambda c: 1 / 0, clock=lambda: now[0])
    k2.tick()
    check("could not start" in k2.state["error"], "a command that fails to start is reported, not raised")
    import threading
    slow_starts = []

    def slow_start(c):
        time.sleep(0.2)
        slow_starts.append(c)
    k3 = cr.BridgeKeeper(lambda: {"url": "ws://127.0.0.1:1", "keepRunning": True, "startCommand": "x"},
                         check=lambda h, p: False, start=slow_start)
    ts = [threading.Thread(target=k3.tick) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    check(len(slow_starts) == 1, "8 ticks at once (poller and page) start it once (%d)" % len(slow_starts))
    check(cr.normalise_bridge({}) == {"show": False, "url": cr.BRIDGE_DEFAULT_URL,
                                      "startCommand": "", "keepRunning": False},
          "default: off, ws://127.0.0.1:8777")
    check(cr.normalise_bridge({"keepRunning": True})["keepRunning"] is False,
          "keep running needs a start command")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    check(cr.tcp_listening("127.0.0.1", port), "the TCP check sees a listener")
    srv.close()
    check(not cr.tcp_listening("127.0.0.1", port), "and sees it gone")
    check(cr.bridge_addr("ws://127.0.0.1:8777") == ("127.0.0.1", 8777)
          and cr.bridge_addr("localhost:9") == ("localhost", 9), "ws:// and host:port addresses")


def test_server():
    import server
    tm = server._import_manager()
    tm.START_DIR = TMP
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return
    assert tm.TMUX_SOCKET == SOCKET
    server.BRIEF_DIR = os.path.join(TMP, "briefs")
    os.makedirs(server.BRIEF_DIR)
    server._SUBMIT_DELAY = 0.1
    server.VPS_BASE, server.VPS_TOKEN = "http://box.invalid", "t"
    server._vps_enabled = lambda: True

    # The box: every session it starts is a real shell here; its input route types into it.
    box_sids, typed = [], []

    def fake_start(name=None, autostart=False, agent=None):
        s = tm.start_session(name="box " + str(name))["session"]
        box_sids.append(s["id"])
        time.sleep(0.5)
        return {"ok": True, "session": {"id": server.SID_VPS_PREFIX + s["id"], "realid": s["id"],
                                        "name": name, "host": "vps"}}

    def box_type(real, data):
        typed.append((real, data))
        return tm.write_session(real, data)

    def fake_call(method, path, body=None, timeout=None, idempotent=None):
        if path == "/api/terminal/input":
            r = box_type(body["sid"], body["data"])
            return (200 if r.get("ok") else 500), b"{}", None
        if method == "GET" and path.startswith("/api/terminal/file?path="):
            want = server.urllib.parse.unquote(path.split("path=", 1)[1])
            if want in box_files:
                return 200, box_files[want], None
            return 404, b'{"error": "file not found"}', None     # what the box answers
        return 404, b"", None

    def fake_wait(full_sid, data, timeout=30.0):
        real = full_sid[len(server.SID_VPS_PREFIX):] if full_sid.startswith(server.SID_VPS_PREFIX) \
            else full_sid
        return box_type(real, data)
    box_files = {}
    server._vps_start = fake_start
    server._vps_call = fake_call
    server._vps_input_wait = fake_wait
    server._vps_snap_add = lambda rows: None

    tool = os.path.join(TMP, "tool")
    os.makedirs(tool)
    with open(os.path.join(tool, "agents.json"), "w") as f:
        json.dump({"agents": [{"id": i, "name": i.upper(), "group": g, "client": g}
                              for i, g in (("a", "acme"), ("b", "acme"), ("c", "acme"), ("d", "other"))]}, f)
    script("roomtool", "#!/usr/bin/env python3\nimport json, os, sys\n"
           "d = %r\nverb = sys.argv[1]\n"
           "open(os.path.join(d, verb + '.argv'), 'w').write(json.dumps(sys.argv[2:]))\n"
           "open(os.path.join(d, verb + '.stdin'), 'wb').write(sys.stdin.buffer.read())\n"
           "if verb == 'status':\n"
           "    open(os.path.join(d, 'status.runs'), 'a').write('x\\n')\n"
           "    if os.path.exists(os.path.join(d, 'status.fail')): sys.exit(4)\n"
           "    print(open(os.path.join(d, 'status.json')).read())\n" % tool)
    rooms_dir = os.path.join(TMP, "rooms")
    os.makedirs(rooms_dir)
    conn = {"id": "team", "name": "Team", "kind": "command", "hosts": "both", "folder": tool,
            "vpsFolder": tool, "command": "cat agents.json", "launch": "fakeagent {id} {client}",
            "collab": {"statusCommand": "roomtool status",
                       "closeCommand": "ssh -o BatchMode=yes box 'roomtool close --stdin-json'",
                       "roomFile": rooms_dir + "/{room}.jsonl", "roomFileHost": "local"}}
    server.setup.save_config({"setupComplete": True, "home": TMP, "agentConnections": [conn]})
    ROOM = "c-test-room-1"

    def status(rooms=None, **room):
        r = {"id": ROOM, "client": "acme", "status": "open", "members": [], "asks": [], "last_n": 0,
             "opened_by": "a@mac"}
        r.update(room)
        with open(os.path.join(tool, "status.json"), "w") as f:
            json.dump({"rooms": [r] if rooms is None else rooms}, f)

    roster = {a["id"]: a for a in server.agent_roster(refresh=True)["agents"]}
    live = {}                     # sid -> the session row the poller sees

    def poll(states):
        for bo in server._collab["backoff"].values():
            bo.next_at = 0
        # The members' foreground command: Claude (the fake agent is a python loop).
        server.collab_poll_once(states=states, cmds={k: "claude" for k in live},
                                sessions=list(live.values()))

    def run_as(sid, agent):
        live[sid] = {"id": sid, "name": roster[agent]["session"], "cmd": "claude"}

    def mem(agent, where, unread, session=None, invited=False):
        m = {"agent": agent, "where": where, "unread": unread, "invited": invited}
        if session is not False:
            m["session"] = session
        return m

    def view():
        return server.collab_view()

    try:
        print("\nAGENTS STARTED FROM THEIR ROWS: ONE ON THE MAC, ONE ON THE BOX")
        ra = server.agent_open(roster["a"]["key"], "local")
        rb = server.agent_open(roster["b"]["key"], "vps")
        check(ra.get("ok") and rb.get("ok"), "both start (%s, %s)" % (ra.get("error"), rb.get("error")))
        a_sid, b_sid = ra["session"]["id"], rb["session"]["id"]
        breal = b_sid[len(server.SID_VPS_PREFIX):]
        a_out = wait_for(lambda: read(os.path.join(OUT, "a.out")))
        b_out = wait_for(lambda: read(os.path.join(OUT, "b.out")))
        check(a_out == "id=a client=acme room= session=%s\n" % a_sid,
              "the Mac agent runs with MATTDAEMON_SESSION=<its sid> (%r)" % a_out)
        check(b_out == "id=b client=acme room= session=%s\n" % b_sid,
              "the box agent with MATTDAEMON_SESSION=vps:<id> (%r)" % b_out)
        plain = tm.start_session(name="plain")["session"]["id"]
        env = tm._tmux("show-environment", "-t", tm._sname(plain), "MATTDAEMON_SESSION").stdout.strip()
        check(env == "MATTDAEMON_SESSION=" + plain, "a plain Mac session has it too (%r)" % env)
        tm.stop_session(plain)
        run_as(a_sid, "a")
        run_as(b_sid, "b")

        print("\nROOMS COME ONLY FROM THE STATUS COMMAND")
        status(rooms=[])
        poll({})
        check(view()["rooms"] == [] and view()["notices"] == [], "no room reported: none here")
        bo = server._collab["backoff"]["team"]
        check(25 < bo.next_at - time.time() <= 30, "and the next status run is 30 s away, not 10")
        status(last_n=1, members=[mem("a", "mac", 0, "tmux:" + tm._sname(a_sid)),
                                  mem("b", "box", 0, "tmux:web-" + breal, invited=True)])
        poll({})
        rooms = view()["rooms"]
        check([r["id"] for r in rooms] == [ROOM] and rooms[0]["opened_by"] == "a@mac"
              and [(m["agent"], m["host"], m["invited"]) for m in rooms[0]["members"]]
              == [("a", "local", False), ("b", "vps", True)],
              "an agent's room shows up, with its members, their hosts and who is only invited")
        check(10 - 1 < bo.next_at - time.time() <= 10, "with a room open the status runs every 10 s")
        check(not hasattr(server, "collab_open"), "there is no way to open a room from the app")

        print("\nNUDGES FIND THE MEMBER'S SESSION")
        nudges = []
        real_type = server._collab_type
        typed_ok = []

        def spy(sid, text, enter=True):
            nudges.append((sid, text))
            r = real_type(sid, text, enter=enter)
            typed_ok.append(r)
            return r
        server._collab_type = spy
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        status(last_n=3, members=[mem("a", "mac", 1, "tmux:" + tm._sname(a_sid)),
                                  mem("b", "box", 2, "tmux:web-" + breal)])
        poll({a_sid: "idle", b_sid: "working"})
        check(nudges == [(a_sid, cr.NUDGE_LINE)] and typed_ok == ["sent"]
              and wait_for(lambda: read(os.path.join(OUT, "a.sent")) == cr.NUDGE_LINE + "\n", 5),
              "tmux:<name> on the Mac: that session, idle with an empty prompt, gets the fixed line;"
              " the working box member nothing (%s)" % nudges)
        poll({a_sid: "idle", b_sid: "working"})
        check(len(nudges) == 1, "the same batch is not nudged twice")
        poll({a_sid: "idle", b_sid: "idle"})
        check(len(nudges) == 1 and view()["nudgeWanted"] == [{"sid": b_sid, "n": 3}],
              "tmux:web-<id> on the box is vps:<id>: never typed into blind, the page is asked to "
              "read its prompt (%s)" % view()["nudgeWanted"])

        # The other mappings, each with a fresh batch.
        status(last_n=4, members=[mem("a", "mac", 1, a_sid)])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(nudges[1:] == [(a_sid, cr.NUDGE_LINE)], "a Mattdaemon sid as the session")
        status(last_n=5, members=[mem("a", "mac", 1, False)])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(nudges[2:] == [(a_sid, cr.NUDGE_LINE)],
              "no session field at all (an older room tool): the agent's one running session")
        status(last_n=6, members=[mem("a", "mac", 1, "tmux:web-notrunning")])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(nudges[3:] == [(a_sid, cr.NUDGE_LINE)], "a session that is not running: the fallback")
        twin = tm.start_session(name="twin")["session"]["id"]
        live[twin] = {"id": twin, "name": roster["a"]["session"], "cmd": "claude"}
        status(last_n=7, members=[mem("a", "mac", 1, None)])
        poll({a_sid: "idle", twin: "idle"})
        check(len(nudges) == 4 and view()["notices"] == [],
              "two sessions of the agent there and no session named: no nudge, no notice, no guess")
        status(last_n=7, members=[mem("a", "mac", 1, "tmux:" + tm._sname(a_sid))])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle", twin: "idle"})
        check(nudges[4:] == [(a_sid, cr.NUDGE_LINE)], "naming one of the two picks it")
        del live[twin]
        tm._tmux("kill-session", "-t", tm._sname(twin))
        status(last_n=7, members=[mem("c", "mac", 1, a_sid)])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(len(nudges) == 5 and [x["agent"] for x in view()["notices"]] == ["c"],
              "a member whose recorded session is another agent's (C naming A's) never nudges A's "
              "session: C has none, so it is a notice")

        print("\nTHE BOX MEMBER, THROUGH THE PAGE")
        # A wrote last: the line names A and how to answer it.
        LINE_A = cr.nudge_line("a@mac")
        with open(os.path.join(rooms_dir, ROOM + ".jsonl"), "w") as f:
            f.write(json.dumps({"n": 8, "at": 1, "from": "a@mac", "kind": "say", "text": "b, look"}) + "\n")
        status(last_n=8, members=[mem("b", "box", 2, b_sid)])
        poll({b_sid: "idle"})
        check(view()["nudgeWanted"] == [{"sid": b_sid, "n": 8}], "due")
        server._merged_states = lambda: {"states": {b_sid: "working"}}
        r = server.collab_nudge(b_sid, 8)
        check(not r["ok"] and len(nudges) == 5, "the page's go is refused once the member is busy again")
        server._merged_states = lambda: {"states": {b_sid: "idle"}}
        check(not server.collab_nudge(b_sid, 2)["ok"] and not server.collab_nudge("vps:nope", 8)["ok"],
              "and for a batch or session no nudge is due for")
        wait_for(lambda: server._local_prompt_empty(breal), 5)
        r = server.collab_nudge(b_sid, 8)
        check(r["ok"] and nudges[5:] == [(b_sid, LINE_A)] and r.get("line") == LINE_A,
              "the page saw an empty prompt: the box member gets the line naming A, and the page is told which (%s)" % r)
        check(not server.collab_nudge(b_sid, 8)["ok"] and view()["nudgeWanted"] == [], "once")
        box_typed = [d for r_, d in typed if r_ == breal]
        check(box_typed[-1:] == [LINE_A], "on the box the line goes in alone, no Enter yet")
        check(wait_for(lambda: cr.is_nudge_only(server._local_prompt_text(breal), LINE_A), 5),
              "the box's input box now holds the line and nothing else")
        check(not server.collab_nudge_enter(b_sid, 2)["ok"], "an Enter for another batch is refused")
        r = server.collab_nudge_enter(b_sid, 8)
        check(r["ok"] and wait_for(lambda: read(os.path.join(OUT, "b.sent")) == LINE_A + "\n", 5),
              "the page's Enter submits exactly the line (%r)" % read(os.path.join(OUT, "b.sent")))
        check(not server.collab_nudge_enter(b_sid, 8)["ok"], "and only once")

        print("\nNEVER OVER A DRAFT")
        with open(os.path.join(OUT, "typed-a"), "w") as f:
            f.write("my half-written prompt")
        wait_for(lambda: not server._local_prompt_empty(a_sid), 8)
        status(last_n=10, members=[mem("a", "mac", 1, a_sid)])
        n0 = len(nudges)
        poll({a_sid: "idle"})
        check(len(nudges) == n0, "text typed in the input box: no nudge (its Enter would send the draft)")
        with open(os.path.join(OUT, "typed-a"), "w") as f:
            f.write("DIM")
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(nudges[n0:] == [(a_sid, cr.NUDGE_LINE)],
              "a dim placeholder hint is an empty prompt: the batch is nudged then, once")
        os.remove(os.path.join(OUT, "typed-a"))

        print("\nTHE RACE: THE OPERATOR TYPES IN FRONT OF THE LINE")
        import threading
        sent_before = read(os.path.join(OUT, "a.sent"))
        status(last_n=11, members=[mem("a", "mac", 1, a_sid)])
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        server._SUBMIT_DELAY = 1.2

        def operator():           # their draft lands in front of our line
            time.sleep(0.3)
            with open(os.path.join(OUT, "typed-a"), "w") as f:
                f.write("wait, ")
        threading.Thread(target=operator).start()
        poll({a_sid: "idle"})
        server._SUBMIT_DELAY = 0.1
        check(typed_ok[-1] == "" and read(os.path.join(OUT, "a.sent")) == sent_before,
              "read again before the Enter: their typing is there, so no Enter (%r)" % typed_ok[-1])
        check(wait_for(lambda: server._local_prompt_text(a_sid) == "wait,", 5),
              "our line, still last in the box, is taken back out exactly: their draft stays (%r)"
              % server._local_prompt_text(a_sid))
        check((server._collab_store().get(ROOM).get("nudged") or {}).get("a@mac", 0) < 11,
              "and the batch is not marked nudged")
        os.remove(os.path.join(OUT, "typed-a"))
        wait_for(lambda: server._local_prompt_empty(a_sid), 8)
        poll({a_sid: "idle"})
        check(typed_ok[-1] == "sent" and wait_for(
            lambda: (read(os.path.join(OUT, "a.sent")) or "").endswith(cr.NUDGE_LINE + "\n"), 5),
            "once the box is empty the batch is tried again, and sent")

        print("\nTHE BOX: A LINE THE OPERATOR TYPED IN FRONT OF IS TAKEN BACK")
        wait_for(lambda: server._local_prompt_empty(breal), 5)
        status(last_n=12, members=[mem("b", "box", 1, b_sid)])
        poll({b_sid: "idle"})
        with open(os.path.join(OUT, "typed-b"), "w") as f:
            f.write("my own words ")
        time.sleep(0.6)
        r = server.collab_nudge(b_sid, 12)
        txt = wait_for(lambda: (lambda t: t if cr.ends_with_nudge(t, LINE_A) else None)(
            server._local_prompt_text(breal)), 5)
        check(r["ok"] and txt and not cr.is_nudge_only(txt, LINE_A),
              "the page would see their words, then our line, last (%r)" % txt)
        check(not server.collab_nudge_undo(b_sid, 11)["ok"], "a take-back for another batch is refused")
        r = server.collab_nudge_undo(b_sid, 12)
        check(r["ok"] and wait_for(lambda: server._local_prompt_text(breal) == "my own words", 5),
              "the take-back removes exactly our line (%r)" % server._local_prompt_text(breal))
        check((server._collab_store().get(ROOM).get("nudged") or {}).get("b@box", 0) < 12
              and not server.collab_nudge_enter(b_sid, 12)["ok"],
              "the batch is not nudged, and no Enter can follow")
        os.remove(os.path.join(OUT, "typed-b"))
        check(all(t in (cr.NUDGE_LINE, LINE_A) for _, t in nudges),
              "never any other text: the line naming the sender, or the plain one when none is known")

        print("\nSTATUS FAILING")
        n = len(nudges)
        with open(os.path.join(tool, "status.fail"), "w") as f:
            f.write("x")
        status(last_n=13, members=[mem("a", "mac", 4, a_sid)])
        poll({a_sid: "idle"})
        waited = bo.next_at - time.time()
        server.collab_poll_once(states={a_sid: "idle"}, sessions=list(live.values()))
        check(bo.fails == 1, "a run inside the wait is skipped (fails %d)" % bo.fails)
        poll({a_sid: "idle"})
        check(len(nudges) == n and bo.fails == 2 and bo.wait == 40 and 15 < waited <= 20,
              "no nudges, and it backs off (fails %d, wait %s)" % (bo.fails, bo.wait))
        check("exit 4" in view()["rooms"][0]["error"] and "exit 4" in view()["errors"]["team"],
              "and the room says why")
        os.remove(os.path.join(tool, "status.fail"))

        print("\nNEWS FOR AN INVITED AGENT WHOSE MACHINE IS NOT KNOWN")
        status(last_n=13, members=[mem("a", "mac", 0, a_sid),
                                   {"agent": "c", "where": None, "unread": 1, "session": None, "invited": True}])
        poll({a_sid: "idle"})
        nots = view()["notices"]
        check([(x["agent"], x["where"], x["host"], sorted(x["hosts"])) for x in nots]
              == [("c", None, "local", ["local", "vps"])],
              "a notice that lets the operator pick (the box is offline here, so the Mac first) (%s)" % nots)
        r = server.collab_wake(ROOM, "c", None, "vps")
        c_out = wait_for(lambda: read(os.path.join(OUT, "c.out")))
        check(r.get("ok") and r["session"]["id"].startswith("vps:")
              and (c_out or "").startswith("id=c client=acme room=%s session=%s" % (ROOM, r["session"]["id"])),
              "Open on the box starts it there, in the room (%r)" % c_out)
        check(view()["notices"] == [] and not server.collab_wake(ROOM, "c", None, "local")["ok"],
              "once: the notice is gone and a second Open does nothing")
        os.remove(os.path.join(OUT, "c.out"))

        print("\nNEWS FOR AN AGENT THAT IS NOT RUNNING")
        status(last_n=14, members=[mem("a", "mac", 0, a_sid), mem("c", "mac", 1, None, invited=True)])
        lines = [{"n": 13, "at": 1, "from": "system", "kind": "join", "text": "a joined"},
                 {"n": 14, "at": 2, "from": "a@mac", "kind": "say", "text": "c, can you look?"}]
        with open(os.path.join(rooms_dir, ROOM + ".jsonl"), "w") as f:
            f.write("\n".join(json.dumps(m) for m in lines) + "\n")
        poll({a_sid: "idle"})
        nots = view()["notices"]
        check([(x["kind"], x["agent"], x["host"], x["from"]) for x in nots] == [("wake", "c", "local", "a@mac")],
              "a notice: a@mac wrote to c, which has no session on the Mac (%s)" % nots)
        check(not os.path.exists(os.path.join(OUT, "c.out")), "nothing is started by itself")
        r = server.collab_wake(ROOM, "c", "mac")
        c_out = wait_for(lambda: read(os.path.join(OUT, "c.out")))
        check(r.get("ok") and (c_out or "").startswith("id=c client=acme room=%s session=%s" % (ROOM, r["session"]["id"])),
              "Open starts it on the Mac, in the room, with its session id (%r)" % c_out)
        check(not server.collab_wake(ROOM, "c", "mac")["ok"] and view()["notices"] == [],
              "a second Open does nothing, and the notice is gone")
        run_as(r["session"]["id"], "c")
        poll({a_sid: "idle"})
        check(view()["notices"] == [], "and does not come back")
        check(not server.collab_wake(ROOM, "zed", "mac")["ok"], "an agent not in the room is refused")
        os.remove(os.path.join(OUT, "c.out"))

        print("\nASK FOR A PARTNER")
        brief = "Please check the tags.\n\tTabbed; " + NASTY + "\n--dangerously-skip-permissions\n"
        status(last_n=20, members=[mem("a", "mac", 0, a_sid)], asks=[
            {"n": 19, "from": "a@mac", "agent": "c", "on": "box", "brief": brief},
            {"n": 20, "from": "b@box", "agent": "c", "on": "mac", "brief": "local one"}])
        poll({})
        nots = view()["notices"]
        check([(x["kind"], x["n"], x["host"]) for x in nots] == [("ask", 19, "vps"), ("ask", 20, "local")],
              "both asks are notices, with the host each asked for")
        n_box = len(box_sids)
        res = server.collab_ask_open(ROOM, 19)
        check(res.get("ok") and res["session"]["id"].startswith("vps:") and len(box_sids) == n_box + 1,
              "Open starts the partner on the box (%s)" % res.get("error"))
        c_out = wait_for(lambda: read(os.path.join(OUT, "c.out")))
        head, _, body = (c_out or "").partition("\n")
        bf = body.split("\n", 1)[0]
        check(head == "id=c client=acme room=%s session=%s" % (ROOM, res["session"]["id"]),
              "in the room (%r)" % head)
        check(bf.startswith("brief-file=/tmp/mts-collab-brief-") and body.split("\n", 1)[1] == brief,
              "with the brief byte for byte, from a file (%r)" % bf)
        check(not os.path.exists(TMP + "/PWNED") and not os.path.exists(TMP + "/PWNED2"),
              "and nothing in the brief ran")
        check(not any("Please check" in d for _, d in typed), "the brief's text was never typed")
        again = server.collab_ask_open(ROOM, 19)
        check(not again["ok"] and again.get("handled") and len(box_sids) == n_box + 1,
              "a second Open does nothing")
        poll({})
        check([x["n"] for x in view()["notices"]] == [20], "and the ask does not come back")
        os.remove(os.path.join(OUT, "c.out"))
        res = server.collab_ask_open(ROOM, 20)
        c_out = wait_for(lambda: read(os.path.join(OUT, "c.out")))
        check(res.get("ok") and not res["session"]["id"].startswith("vps:")
              and "\nbrief-file=%s/" % server.BRIEF_DIR in (c_out or "") and c_out.endswith("local one"),
              "an ask for the Mac starts it here, brief from a 0600 file (%r)" % (c_out or "")[:120])
        local_brief = [f for f in os.listdir(server.BRIEF_DIR)]
        check(local_brief and oct(os.stat(os.path.join(server.BRIEF_DIR, local_brief[0])).st_mode & 0o777)
              == "0o600", "the brief file is 0600")
        check(server.collab_ask_dismiss(ROOM, 21)["ok"]
              and server._collab_store().is_handled(ROOM, 21), "Dismiss marks an ask handled")

        print("\nTHE THREAD")
        lines = [{"n": 1, "at": 1, "from": "system", "kind": "join", "text": "a joined"},
                 {"n": 2, "at": 2, "from": "a@mac", "kind": "say", "text": "<b>hi</b>"},
                 {"n": 3, "at": 3, "from": "b@box", "kind": "ask-partner", "text": "need c",
                  "ask": {"agent": "c", "on": "box", "brief": "x"}}]
        with open(os.path.join(rooms_dir, ROOM + ".jsonl"), "w") as f:
            f.write("\n".join(json.dumps(m) for m in lines) + "\n")
        server._collab["threads"].clear()
        th = server.collab_thread(ROOM, 1)
        check(th["ok"] and [m["n"] for m in th["messages"]] == [2, 3]
              and th["messages"][1]["ask"]["agent"] == "c", "read from the local file, after n=1")
        conn2 = dict(conn, collab=dict(conn["collab"], roomFile="/box/rooms/{room}.jsonl", roomFileHost="vps"))
        server.setup.save_config({"agentConnections": [conn2]})
        server._collab["threads"].clear()
        box_files["/box/rooms/%s.jsonl" % ROOM] = json.dumps(lines[1]).encode()
        th = server.collab_thread(ROOM, 0)
        check(th["ok"] and [m["text"] for m in th["messages"]] == ["<b>hi</b>"],
              "read through the box's file route (%s)" % th)
        server._collab["threads"].clear()
        del box_files["/box/rooms/%s.jsonl" % ROOM]
        th = server.collab_thread(ROOM, 0)
        check(th["ok"] and th["messages"] == [], "a file the box does not have yet (404) is an empty thread")
        server._collab["threads"].clear()
        real_call = server._vps_call
        server._vps_call = lambda *a, **k: (0, b"", "unreachable")
        th = server.collab_thread(ROOM, 0)
        check(not th["ok"] and "unreachable" in th["error"], "an unreachable box says so (%s)" % th.get("error"))
        server._vps_call = real_call

        print("\nBRIEF FILES DO NOT LINGER")
        launch = [d for _, d in typed if "MATTDAEMON_BRIEF=/tmp/mts-collab-brief-" in d]
        check(launch and "nohup sh -c 'sleep %d; rm -f \"$1\"' sh /tmp/mts-collab-brief-" % server.BRIEF_KEEP
              in launch[-1], "a box brief deletes itself %ds after the start (%s)"
              % (server.BRIEF_KEEP, launch[-1][:160] if launch else None))
        victim = os.path.join(TMP, "reap me.md")
        with open(victim, "w") as f:
            f.write("x")
        keep, server.BRIEF_KEEP = server.BRIEF_KEEP, 1
        subprocess.run(["/bin/sh", "-c", server._brief_reaper(victim)], timeout=5)
        server.BRIEF_KEEP = keep
        check(wait_for(lambda: not os.path.exists(victim), 5), "and the reaper really removes it")
        mine = [f for f in os.listdir(server.BRIEF_DIR) if f.startswith("mts-collab-brief-")]
        old_left = os.path.join(server.BRIEF_DIR, "mts-collab-brief-oldrun.md")
        with open(old_left, "w") as f:
            f.write("left by an earlier run")
        os.utime(old_left, (time.time() - 2 * server.BRIEF_KEEP,) * 2)
        other = os.path.join(server.BRIEF_DIR, "notes.md")
        with open(other, "w") as f:
            f.write("not ours")
        link = os.path.join(server.BRIEF_DIR, "mts-collab-brief-link.md")
        os.symlink(other, link)
        os.utime(link, (time.time() - 2 * server.BRIEF_KEEP,) * 2, follow_symlinks=False)
        server._sweep_briefs()
        left = sorted(os.listdir(server.BRIEF_DIR))
        check(mine and all(f in left for f in mine) and "mts-collab-brief-oldrun.md" not in left,
              "a sweep leaves fresh briefs and removes an old one left behind (%s)" % left)
        check("notes.md" in left and "mts-collab-brief-link.md" in left and read(other) == "not ours",
              "never another file, never a link")
        server._sweep_briefs(now=time.time() + server.BRIEF_KEEP + 1)
        left = sorted(os.listdir(server.BRIEF_DIR))
        check(not [f for f in left if f.startswith("mts-collab-brief-") and f != "mts-collab-brief-link.md"],
              "after %ds this Mac's briefs are gone (%s)" % (server.BRIEF_KEEP, left))
        os.remove(link)
        os.remove(other)
        real_wait = server._vps_input_wait
        seen = []

        def failing(sid, data, timeout=30.0):
            seen.append(data)
            if "set +o history" in data and "umask 077" in data:
                return {"ok": False, "error": "lost"}
            return real_wait(sid, data, timeout)
        server._vps_input_wait = failing
        res = server.agent_open(roster["d"]["key"], "vps", env={"MATTDAEMON_ROOM": ROOM},
                                brief="secret plan")
        server._vps_input_wait = real_wait
        check(not res["ok"] and any(d.startswith("\x03rm -f /tmp/mts-collab-brief-") and ".md.b64 " in d
                                    for d in seen),
              "a failed box write removes its .b64 chunks and the file (%s)" % [d[:50] for d in seen[1:]])

        print("\nTHREAD READS BACK OFF")
        runs = os.path.join(tool, "read.runs")
        script("roomread", "#!/bin/sh\necho x >> %s\nexit 3\n" % runs)
        conn3 = dict(conn, collab=dict(conn["collab"], readCommand="roomread"))
        conn3["collab"].pop("roomFile")
        conn3["collab"].pop("roomFileHost")
        server.setup.save_config({"agentConnections": [conn3]})
        server._collab["threads"].clear()
        server._collab["status"]["team"] = {"error": "box down", "at": time.time()}
        for _ in range(6):
            th = server.collab_thread(ROOM, 0)
        n_runs = len((read(runs) or "").splitlines())
        check(n_runs == 1 and not th["ok"], "status down and the read failing: 6 asks, 1 read (%d)" % n_runs)
        have = server._collab["threads"][ROOM]
        check(have["fails"] == 1 and 7 < have["next_at"] - time.time() <= 8, "and the next waits 8 s")
        have["next_at"] = 0
        server.collab_thread(ROOM, 0)
        check(len((read(runs) or "").splitlines()) == 2 and 15 < have["next_at"] - time.time() <= 16,
              "then 16 s")
        script("roomread", "#!/bin/sh\necho x >> %s\nexit 0\n" % runs)
        have["next_at"] = 0
        server.collab_thread(ROOM, 0)
        for _ in range(5):
            th = server.collab_thread(ROOM, 0)
        check(th["ok"] and len((read(runs) or "").splitlines()) == 3,
              "an empty answer is cached too: no status, no re-read within %ds" % server.THREAD_STALE)
        server.setup.save_config({"agentConnections": [conn2]})
        server._collab["threads"].clear()
        server._collab["status"].pop("team", None)

        print("\nAUTO-OPEN")
        status(last_n=30, members=[mem("a", "mac", 0, a_sid)],
               asks=[{"n": 30, "from": "a@mac", "agent": "ghost", "on": "mac", "brief": "x"}])
        poll({})
        server.save_collab_settings({"autoOpenPartners": True})
        calls = []
        real_open = server.collab_ask_open

        def counting(room, n):
            calls.append(n)
            return real_open(room, n)
        server.collab_ask_open = counting
        t0 = 1000.0
        for dt in (0, 1, 29, 31, 60, 92, 500, 1000):
            server._auto_open((ROOM, 30), now=t0 + dt)
        check(calls == [30, 30, 30], "a launch that keeps failing is tried 3 times, 30 and 60 s apart (%s)" % calls)
        check(not server._collab_store().is_handled(ROOM, 30), "and its notice stays for the operator")
        server.collab_ask_open = real_open
        n_d = len([1 for f in os.listdir(OUT) if f == "d.out"])
        status(last_n=31, rooms=[{"id": "c-test-room-2", "client": "other", "status": "open", "last_n": 31,
                                  "members": [mem("d", "mac", 2, None, invited=True)], "asks": []}])
        poll({})
        d_out = wait_for(lambda: read(os.path.join(OUT, "d.out")), 10)
        check(n_d == 0 and (d_out or "").startswith("id=d client=other room=c-test-room-2"),
              "with the setting on, a member with news and no session is started by itself (%r)" % d_out)
        check(server._collab_store().get(ROOM) is None, "and the room the status no longer reports is gone")
        server.save_collab_settings({"autoOpenPartners": False})

        print("\nTHE BRIDGE LOG")
        d = server._bridge_log_dir()
        check(oct(os.stat(d).st_mode & 0o777) == "0o700" and d.startswith(os.environ["MTS_LOG_DIR"]),
              "goes to the app's own log folder, 0700 (%s)" % d)
        target = os.path.join(TMP, "victim")
        with open(target, "w") as f:
            f.write("keep")
        os.symlink(target, os.path.join(d, "browser-bridge.log"))
        try:
            server._open_bridge_log()
            check(False, "a symlinked log file is refused")
        except OSError:
            check(read(target) == "keep", "a symlinked log file is refused, its target untouched")
        os.remove(os.path.join(d, "browser-bridge.log"))
        fd = server._open_bridge_log()
        os.close(fd)
        check(oct(os.stat(os.path.join(d, "browser-bridge.log")).st_mode & 0o777) == "0o600", "the log is 0600")

        print("\nCLOSING")
        R2 = "c-test-room-2"
        check(not server.collab_close(R2, "  ")["ok"], "a summary is needed")
        res = server.collab_close(R2, NASTY)
        got = json.loads(read(os.path.join(tool, "close.argv")) or "null")
        sin = json.loads(read(os.path.join(tool, "close.stdin")) or "null")
        check(res["ok"] and got == ["--stdin-json"] and sin == {"room": R2, "summary": NASTY},
              "closeCommand got the room and the summary as JSON on stdin, through ssh intact (%s)" % sin)
        check(not os.path.exists(TMP + "/PWNED"), "nothing in the summary ran")
        check(server._collab_store().get(R2) is None and view()["rooms"] == [], "the room is gone here")
        status(rooms=[{"id": R2, "status": "open", "members": []}])
        poll({})
        nocl = dict(conn2, collab={k: v for k, v in conn2["collab"].items() if k != "closeCommand"})
        server.setup.save_config({"agentConnections": [nocl]})
        r = server.collab_close(R2, "done")
        check(not r["ok"] and "closeCommand" in r["error"], "without a closeCommand it says so (%s)" % r)
        server.setup.save_config({"agentConnections": []})
        server._collab["backoff"].clear()
        server.collab_poll_once(states={}, sessions=[])
        check(view()["rooms"] == [], "a connection that loses its collab block loses its rooms")

        print("\nSETTINGS")
        s = server.collab_settings()
        check(s["autoOpenPartners"] is False and s["browserBridge"]["keepRunning"] is False
              and s["browserBridge"]["show"] is False, "everything is off by default")
        r = server.save_collab_settings({"browserBridge": {"url": "nope://", "show": True}})
        check(not r["ok"], "a bridge address without a port is refused")
        r = server.save_collab_settings({"browserBridge": {"url": "ws://127.0.0.1:9", "show": True,
                                                           "startCommand": "x", "keepRunning": True}})
        check(r["ok"] and r["browserBridge"]["keepRunning"] and r["browserBridge"]["url"] == "ws://127.0.0.1:9",
              "and a good one is kept")
    finally:
        # The fake box's /tmp is this Mac's: take the briefs it was given away.
        for f in os.listdir("/tmp"):
            if f.startswith("mts-collab-brief-"):
                try:
                    if "Please check the tags" in (read(os.path.join("/tmp", f)) or ""):
                        os.remove(os.path.join("/tmp", f))
                except OSError:
                    pass


def main():
    test_block()
    test_quoting()
    test_adversarial()
    test_pure()
    test_server()
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
