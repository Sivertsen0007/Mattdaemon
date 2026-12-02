#!/usr/bin/env python3
"""The Mac's _prime_agent answers a trust prompt only with "Yes".

A real menu program runs in a pane on a scratch tmux socket: it draws the
trust question with a highlighted option, moves the highlight on Down (with or
without wrapping) or on a number key, and prints CHOSE <option> on Enter. The
real _prime_agent watches that pane. It proves:

  Enter is pressed only when the highlighted option of this menu (below the
  trust question, the last highlighted line) has just been read off the pane
  as a "<n>. Yes" option - a menu that opens on "No, exit" is answered with
  Yes's number; an unnumbered menu is never answered,
  a highlighted Yes in the scrollback above, or "Yes" in the question text,
  is never taken for this menu's,
  a Yes that cannot be reached, a menu with no highlight at all, or a "No"
  line that merely mentions "yes" never gets an Enter,
  the menu drawn inside a box border is read the same way.

Run: python3 test_prime_trust.py
"""
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("primetrust")       # never the live -L mlsterm
import terminal_manager as tm  # noqa: E402

SCRATCH = tempfile.mkdtemp(prefix="mts-primetrust-")
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


_MENU = r"""
import sys, tty, os, json, time
cfg = json.loads(sys.argv[1])
fd = sys.stdin.fileno(); tty.setraw(fd)
opts, sel, wrap, numbered = cfg["opts"], cfg["start"], cfg["wrap"], cfg["numbered"]
mark, border = cfg.get("mark", True), cfg.get("border", "")
above, after_q = cfg.get("above", []), cfg.get("after_q", [])
def draw():
    os.write(1, b"\x1b[2J\x1b[H")
    for ln in above:
        os.write(1, (ln + "\r\n").encode())
    os.write(1, (border + " Do you trust the files in this folder?\r\n").encode())
    for ln in after_q:
        os.write(1, (border + " " + ln + "\r\n").encode())
    for i, o in enumerate(opts):
        lab = ("%d. " % (i + 1) if numbered else "") + o
        cur = ("❯ " if (i == sel and mark) else "  ")
        os.write(1, (border + " " + cur + lab + "\r\n").encode())
draw()
buf = b""
while True:
    buf += os.read(fd, 8)
    if b"\x1b[B" in buf or b"\x1bOB" in buf:
        buf = b""
        sel = (sel + 1) % len(opts) if wrap else min(sel + 1, len(opts) - 1)
        draw()
    elif numbered and buf[-1:].isdigit():
        n = int(buf[-1:]) - 1; buf = b""
        if 0 <= n < len(opts):
            sel = n
        draw()
    elif b"\r" in buf or b"\n" in buf:
        os.write(1, ("\x1b[2J\x1b[HCHOSE %s\r\n" % opts[sel]).encode()); break
time.sleep(120)
"""

# Claude's newer trust prompt, its question word-wrapped to the pane's own
# width the way Claude draws it (below about 70 columns it takes two lines).
_WRAPPED = r"""
import sys, os, tty, time, textwrap, json
cfg = json.loads(sys.argv[1])
fd = sys.stdin.fileno(); tty.setraw(fd)
W = os.get_terminal_size(1).columns
opts = cfg.get("opts", ["Yes, I trust this folder", "No, exit"]); sel = cfg.get("start", 0)
q = ("Quick safety check: Is this a project you created or one you trust? (Like your own code, "
     "a well-known open source project, or work from your team). If not, take a moment to review "
     "what's in this folder first.")
def draw():
    os.write(1, b"\x1b[2J\x1b[H")
    out = list(cfg.get("above", []))
    out += [" Accessing workspace:", "", " /Users/someone/Documents/project", ""]
    out += [" " + l for l in textwrap.wrap(q, W - 2)]
    out += ["", " Claude Code'll be able to read, edit, and execute files here.", "",
            " Security guide", ""]
    for i, o in enumerate(opts):
        out.append(" " + ("❯ " if i == sel else "  ") + "%d. %s" % (i + 1, o))
    out += ["", " Enter to confirm · Esc to cancel"]
    os.write(1, ("\r\n".join(out) + "\r\n").encode())
draw(); buf = b""
while True:
    buf += os.read(fd, 8)
    if b"\x1b[B" in buf: buf = b""; sel = (sel + 1) % len(opts); draw()
    elif buf[-1:].isdigit(): sel = int(buf[-1:]) - 1; buf = b""; draw()
    elif b"\r" in buf: os.write(1, ("\x1b[2J\x1b[HCHOSE %s\r\n" % opts[sel]).encode()); break
time.sleep(120)
"""

_n = [0]


def run_menu(cfg, window=6.0, wait=8.0, program=None, width=100, rows=24):
    _n[0] += 1
    sid = "trust%07d" % _n[0]
    script = os.path.join(SCRATCH, "menu%d.py" % _n[0])
    with open(script, "w") as f:
        f.write(program or _MENU)
    r = tm._tmux("new-session", "-d", "-s", tm._sname(sid), "-x", str(width), "-y", str(rows),
                 "python3 %s '%s'" % (script, json.dumps(cfg)))
    assert r.returncode == 0, r.stderr
    time.sleep(0.6)
    tm._prime_agent(sid, tm.AGENTS["claude"], None, window=window)
    text = ""
    end = time.time() + wait
    while time.time() < end:
        time.sleep(0.4)
        text = tm._tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout
        if "CHOSE" in text:
            break
    return text


def main():
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    assert tm.TMUX_SOCKET == SOCKET
    try:
        print("READING THE MENU")
        screen = ("Do you trust the files in this folder?\n"
                  "❯ 1. No, exit\n  2. Yes, I trust this folder\n")
        check(tm._selected_option(screen) == "❯ 1. no, exit", "reads the highlighted option")
        has = hasattr(tm, "_yes_option_number") and hasattr(tm, "_option_is_yes")
        check(has and tm._yes_option_number(screen) == "2", "reads the number of the Yes option")
        check(has and tm._option_is_yes("❯ 2. yes, i trust this folder")
              and not tm._option_is_yes("❯ 1. no, exit")
              and not tm._option_is_yes("❯ 1. no, exit (yes would trust it)"),
              "tells Yes from No, even a No that mentions yes")
        check(tm._selected_option("│ ❯ 2. Yes\n") == "❯ 2. yes",
              "a highlight inside a box border is read")

        print("\nANSWERED YES WHEN YES CAN BE REACHED")
        no_yes = ["No, exit", "Yes, I trust this folder"]
        yes_no = ["Yes, I trust this folder", "No, exit"]
        t = run_menu({"opts": no_yes, "start": 0, "wrap": True, "numbered": True})
        check("CHOSE Yes" in t, "numbered, opens on 'No, exit': answered Yes")
        t = run_menu({"opts": yes_no, "start": 1, "wrap": False, "numbered": True})
        check("CHOSE Yes" in t, "numbered, non-wrapping, highlight below Yes: the number key gets Yes")
        t = run_menu({"opts": no_yes, "start": 0, "wrap": False, "numbered": True,
                      "border": "│"})
        check("CHOSE Yes" in t, "a menu drawn in a box border: answered Yes")

        print("\nNEVER ENTER UNLESS YES IS READ AS HIGHLIGHTED")
        t = run_menu({"opts": yes_no, "start": 1, "wrap": False, "numbered": False},
                     window=5.0, wait=7.0)
        check("CHOSE" not in t and "No, exit" in t,
              "unnumbered, Yes above and unreachable: Enter is never pressed")
        t = run_menu({"opts": ["No, exit (yes would trust it)", "Maybe later"],
                      "start": 0, "wrap": False, "numbered": False},
                     window=5.0, wait=7.0)
        check("CHOSE" not in t,
              "a highlighted No that mentions 'yes' is not taken for Yes")
        t = run_menu({"opts": no_yes, "start": 0, "wrap": False, "numbered": False},
                     window=5.0, wait=7.0)
        check("CHOSE" not in t,
              "unnumbered, Yes below: not an option line, so never answered")
        t = run_menu({"opts": no_yes, "start": 0, "wrap": False, "numbered": False,
                      "mark": False}, window=4.0, wait=6.0)
        check("CHOSE" not in t,
              "no highlight on screen at all: nothing is pressed")

        print("\nONLY THIS MENU, BELOW THE QUESTION, COUNTS (verifier repros)")
        # 1: a highlighted "2. Yes" left in the scrollback above the question
        # (an earlier menu). The first highlighted line on screen used to win,
        # so Enter went to this menu's "1. No, exit".
        stale = ["\u276f 2. Yes, I trust this folder", "  (an earlier session)", ""]
        screen = ("\n".join(stale) + "\nDo you trust the files in this folder?\n"
                  "\u276f 1. No, exit\n  2. Yes, I trust this folder\n")
        mk = tm.AGENTS["claude"]["trust"]

        def sel_of(screen):
            try:
                return tm._selected_option(screen, mk)
            except TypeError:           # a copy that cannot be told the question
                return tm._selected_option(screen)
        check(sel_of(screen) == "\u276f 1. no, exit",
              "the highlight is read below the question, not from the scrollback")
        t = run_menu({"opts": no_yes, "start": 0, "wrap": False, "numbered": True,
                      "above": stale})
        check("CHOSE Yes" in t, "a stale highlighted Yes above the question: still answered Yes")
        # 2: "Yes" in the question text, drawn like a highlighted line, above
        # a menu that opens on No: it used to be taken for the selected Yes.
        q = ["> Yes, Claude Code may read and run files here.", "Only continue if you trust it."]
        screen = ("Do you trust the files in this folder?\n" + "\n".join(q) + "\n"
                  "\u276f 1. No, exit\n  2. Yes, I trust this folder\n")
        check(sel_of(screen) == "\u276f 1. no, exit"
              and not tm._option_is_yes("> yes, claude code may read and run files here."),
              "the LAST highlighted line is the menu's; question text is never an option")
        t = run_menu({"opts": no_yes, "start": 0, "wrap": False, "numbered": True,
                      "after_q": q})
        check("CHOSE Yes" in t, "'> Yes...' in the question text: answered Yes, not Enter on No")
        # A numbered line of the body that says "Yes" is not the menu's option:
        # the number comes only from the block that holds the highlighted line.
        body = ("Do you trust the files in this folder?\n"
                "1. Yes is recommended if you wrote it\n\n"
                "\u276f 1. No, exit\n  2. Yes, I trust this folder\n")
        check(tm._yes_option_number(body, tm.AGENTS["claude"]["trust"]) == "2",
            "the Yes number comes from the highlighted menu, not a body line (%r)"
            % tm._yes_option_number(body, tm.AGENTS["claude"]["trust"]))
        t = run_menu({"opts": ["Yes, I trust this folder", "No, exit"], "start": 1, "wrap": False,
                 "numbered": True, "after_q": ["2. Yes is recommended if you wrote it", ""]})
        check("CHOSE Yes" in t, "'2. Yes is recommended' in the body: the menu's own 1 is pressed")

        print("\nCLAUDE'S NEWER PROMPT, ITS QUESTION WRAPPED TO THE PANE (r5 R3)")
        folded = ("Accessing workspace:\n\n Quick safety check: Is this a project you\n"
                  " created or one you trust? (Like your own\n\n"
                  "❯ 1. Yes, I trust this folder\n  2. No, exit\n")
        check(tm._selected_option(folded, mk) == "❯ 1. yes, i trust this folder",
              "a question wrapped over two lines still anchors the menu below it")
        across_blank = ("Is this a project you created\n\nor one you trust\n"
                        "❯ 1. No, exit\n")
        check(tm._menu_lines(across_blank, mk) == [],
              "a blank line is a hard break: no question is pieced together across it")
        for w in (50, 60, 66, 80, 120):
            t = run_menu({"start": 0}, program=_WRAPPED, width=w, rows=30)
            check("CHOSE Yes" in t, "%d columns, opens on Yes: answered Yes" % w)
            t = run_menu({"opts": ["No, exit", "Yes, I trust this folder"], "start": 0},
                         program=_WRAPPED, width=w, rows=30)
            check("CHOSE Yes" in t, "%d columns, opens on 'No, exit': answered Yes" % w)
        stale = ["❯ 1. Yes, I trust this folder", ""]
        t = run_menu({"opts": ["No, exit", "Yes, I trust this folder"], "start": 0,
                      "above": stale}, program=_WRAPPED, width=50, rows=30)
        check("CHOSE Yes" in t,
              "50 columns, a stale highlighted Yes above the wrapped question: still Yes")

    finally:
        shutil.rmtree(SCRATCH, ignore_errors=True)

    print("\n%d checks passed, %d failed" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
