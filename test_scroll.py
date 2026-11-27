#!/usr/bin/env python3
"""Scrolling a pane, on a real tmux of its own.

Part one, tmux's history (copy-mode) on a plain pane:

The bug this guards: scroll up, scroll back down to the bottom (copy-mode -e
leaves the mode by itself there), then scroll up again. The app still thought
the pane was scrolled up, skipped entering copy-mode, and tmux answered
"not in a mode" - so every scroll up failed until a scroll down happened to
reset it. With a trackpad that made scrolling feel all but broken, worst in
pop-out windows where long answers get read.

Part two, everything the wheel and the keyboard have to get right around it:

  - a fullscreen app (alternate screen + mouse, like Claude Code) gets real
    wheel reports, an alternate-screen app without the mouse gets arrow keys;
  - the RECONNECT case: once the 32 KB replay ring has wrapped past the tmux
    client's attach-time ESC[?1049h and mouse modes, a fresh stream still gets
    them back (the replay preamble), and the wheel still reaches the app;
  - tmux entering copy-mode by itself (its own wheel/drag bindings) is noticed,
    so text typed while scrolled up reaches the shell instead of vanishing,
    and a mouse report does not end a scroll;
  - a scroll that cannot work says so, and the engine logs it.

Run: python3 test_scroll.py
"""
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time

import testenv  # noqa: E402
testenv.isolate("scroll")                    # never the live -L mlsterm
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import terminal_manager as tm  # noqa: E402

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def main():
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    sid = "scrolltest"
    name = tm._sname(sid)
    tm._tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "24",
             "sh -c 'seq 1 500; sleep 60'")
    time.sleep(0.5)
    in_mode = lambda: tm._tmux("display", "-p", "-t", name,
                               "#{pane_in_mode}").stdout.strip() == "1"
    try:
        print("\nSCROLLING")
        r = tm.scroll_session(sid, -5)
        check(r["ok"] and in_mode(), "scroll up enters the history")
        r = tm.scroll_session(sid, 3)
        check(r["ok"] and in_mode(), "a little down stays in it")
        tm.scroll_session(sid, 500)
        check(not in_mode(), "all the way down is live again")
        r = tm.scroll_session(sid, -5)
        check(r["ok"] and in_mode(), "scrolling up again works straight away (%s)" % r.get("error"))
        r = tm.scroll_session(sid, -5)
        check(r["ok"] and in_mode(), "and keeps working")
        tm.scroll_session(sid, 500)
        tm.scroll_session(sid, 500)
        r = tm.scroll_session(sid, -5)
        check(r["ok"] and in_mode(), "even after extra scrolls past the bottom")
        tm._leave_copy_mode(sid)
        check(not in_mode(), "typing leaves the history")
        part_two(tm)
    finally:
        tm._tmux("kill-server")

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0



FAKE = os.path.join(HERE, "fakefullscreen.py")


def wait_for(fn, timeout=8.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def capture(name):
    return tm._tmux("capture-pane", "-p", "-t", name).stdout


def part_two(tm):
    tmp = tempfile.mkdtemp(prefix="mts-scroll-")

    def new(sid, cmd):
        tm._tmux("new-session", "-d", "-s", tm._sname(sid), "-x", "80", "-y", "24", cmd)
        tm._tmux("set-option", "-t", tm._sname(sid), "status", "off")
        tm._tmux("set-option", "-t", tm._sname(sid), "history-limit", "5000")

    def start_app(sid, *flags):
        """A shell session, a view attached to it, then the fake app run in it,
        so everything the app makes the client send goes through the view."""
        log = os.path.join(tmp, sid + ".log")
        open(log, "wb").close()
        new(sid, "sh")
        view = tm._get_view(sid)
        time.sleep(0.3)
        cmd = " ".join(shlex.quote(x) for x in
                       [sys.executable, FAKE, log] + list(flags))
        tm.write_session(sid, cmd + "\r")
        wait_for(lambda: "READY" in capture(tm._sname(sid)), 15)
        return view, log

    def received(log):
        with open(log, "rb") as fh:
            return fh.read()

    print("\nFULLSCREEN APP ON THE ALTERNATE SCREEN")
    view, log = start_app("fsapp")
    st = tm.pane_state("fsapp")
    check(st and st["alt"] and st["mouse"], "the fake app is on the alternate screen with the mouse on")
    r = tm.scroll_session("fsapp", -3, 10, 5)
    got = wait_for(lambda: received(log).count(b"\x1b[<64;") >= 3 and received(log))
    check(r.get("ok") and r.get("route") == "app-mouse", "the wheel is routed to the app (%s)" % r)
    check(got and got.count(b"\x1b[<64;10;5M") == 3, "it receives 3 SGR wheel-up reports at the pointer's cell")
    check(not tm.pane_state("fsapp")["in_mode"], "and tmux is NOT put in copy-mode over it")
    r = tm.scroll_session("fsapp", 2)
    check(wait_for(lambda: received(log).count(b"\x1b[<65;") == 2), "wheel down: 2 wheel-down reports")
    r = tm.scroll_session("fsapp", -100000)
    check(r.get("ok") and r.get("lines") == tm.SCROLL_MAX_APP,
          "a runaway fling is capped at %d reports" % tm.SCROLL_MAX_APP)

    # A stray copy-mode over the alternate screen (a tmux drag binding, say)
    # has no history to show. The wheel ends it and goes to the app.
    tm._tmux("copy-mode", "-t", tm._sname("fsapp"))
    before = received(log).count(b"\x1b[<64;")
    r = tm.scroll_session("fsapp", -1)
    check(r.get("route") == "app-mouse" and not tm.pane_state("fsapp")["in_mode"]
          and wait_for(lambda: received(log).count(b"\x1b[<64;") == before + 1),
          "a stray copy-mode over it is ended and the wheel still reaches the app")

    print("\nALTERNATE SCREEN WITHOUT THE MOUSE (less, vim)")
    _, klog = start_app("kbapp", "--no-mouse")
    r = tm.scroll_session("kbapp", -3)
    got = wait_for(lambda: received(klog).count(b"A") >= 3 and received(klog))
    check(r.get("route") == "app-keys" and got
          and (got.count(b"\x1b[A") + got.count(b"\x1bOA")) == 3,
          "it gets 3 Up arrows, and scrolls its own way (%s)" % r)

    print("\nRECONNECT AFTER THE REPLAY RING HAS WRAPPED")
    _, flog = start_app("wrapapp", "--flood", "8000")
    rview = tm._get_view("wrapapp")

    def ring_now():
        with rview.scrollback_lock:
            return bytes(rview.scrollback)
    # tmux sends a screen's changes, not every byte the app wrote, so keep the
    # app repainting (as a busy Claude does) until the ring has wrapped.
    end = time.time() + 30
    while b"\x1b[?1049h" in ring_now() and time.time() < end:
        tm.write_session("wrapapp", "F")
        time.sleep(0.05)
    time.sleep(0.3)
    ring = ring_now()
    check(len(ring) >= tm.SCROLLBACK_MAX - 4096 and b"\x1b[?1049h" not in ring,
          "the ring has wrapped past the client's ESC[?1049h (%d bytes)" % len(ring))
    check(b"\x1b[?1003h" not in ring and b"\x1b[?1006h" not in ring,
          "and past the mouse modes: a raw replay would leave xterm without them")
    snap = rview.modes.snapshot()[0]
    check(all(snap.get(m) for m in (1049, 1000, 1002, 1003, 1006)),
          "the view still knows the modes its client set (%s)" %
          sorted(k for k, v in snap.items() if v))
    # A fresh browser connection: exactly what a reconnect, a pop-out or the
    # echo watchdog's re-open does.
    gen = tm.iter_session_events("wrapapp")
    ev = next(gen)
    gen.close()
    data = base64.b64decode(ev["data"]) if ev.get("type") == "replay" else b""
    head = data[:200]
    check(head.startswith(b"\x1b[?1049h"), "the replay starts by putting xterm on the alternate screen")
    check(all((b"\x1b[?%dh" % m) in head for m in (1000, 1002, 1003, 1006)),
          "and turns the mouse modes back on (%r)" % head[:80])
    # The ring may have moved on between the two reads (a repaint, a busy
    # Mac): its tail must be what the ring held at one moment or the other.
    ring2 = ring_now()
    tail = data[-256:]
    check(len(data) > len(head) and (tail in ring or tail in ring2),
          "then carries the ring itself")
    before = received(flog).count(b"\x1b[<64;")
    r = tm.scroll_session("wrapapp", -4)
    check(r.get("route") == "app-mouse" and
          wait_for(lambda: received(flog).count(b"\x1b[<64;") == before + 4),
          "after the reconnect the wheel still reaches the fullscreen app")

    print("\nTHE PREAMBLE, AND THE PANE'S REAL STATE")
    t = tm._ModeTracker()
    whole = b"\x1b[?1049h\x1b[?1000;1006h\x1b[?2004h\x1b="
    for i in range(len(whole)):            # every possible chunk boundary
        t = tm._ModeTracker()
        t.feed(whole[:i])
        t.feed(whole[i:])
        if not all(t.modes.get(m) for m in (1049, 1000, 1006, 2004)) or not t.keypad:
            break
    check(all(t.modes.get(m) for m in (1049, 1000, 1006, 2004)) and t.keypad,
          "a sequence cut by a chunk boundary is still seen")
    import random
    longseq = (b"text\x1b[1;31mred\x1b[?1000;1002;1003;1006;1015;2004;1004h"
               b"\x1b[?25l\x1b[?1049h more \x1b[2J\x1b[?1;12h\x1b=")
    want = (1000, 1002, 1003, 1006, 1015, 2004, 1004, 1049, 1, 12)
    t = tm._ModeTracker()
    for i in range(len(longseq)):
        t.feed(longseq[i:i + 1])
    ok_bytes = all(t.modes.get(m) for m in want) and t.modes.get(25) is False and t.keypad
    rnd = random.Random(7)
    ok_split = True
    for _ in range(200):
        t = tm._ModeTracker()
        i = 0
        while i < len(longseq):
            j = i + rnd.randint(1, 9)
            t.feed(longseq[i:j])
            i = j
        if not (all(t.modes.get(m) for m in want) and t.modes.get(25) is False and t.keypad):
            ok_split = False
    check(ok_bytes, "a long multi-parameter sequence fed a byte at a time is still seen")
    check(ok_split, "and so it is for 200 random splits")
    t.feed(b"\x1b[?2004l\x1b>")
    pre = tm._ModeTracker.preamble(t.snapshot())
    check(b"2004h" not in pre and b"\x1b=" not in pre, "a mode turned off again stays off")
    pre = tm._ModeTracker.preamble(tm._ModeTracker().snapshot(),
                                   {"alt": True, "mouse": True, "mouse_all": True})
    check(pre.startswith(b"\x1b[?1049h") and b"\x1b[?1003h" in pre and b"\x1b[?1006h" in pre,
          "with nothing recorded, the pane's own state still restores alt screen + mouse")

    print("\nCOPY-MODE THAT TMUX ENTERED BY ITSELF")
    out = os.path.join(tmp, "typed.txt")
    new("shell", "sh -c 'seq 1 300; exec cat >> %s'" % out)
    tm._get_view("shell")
    time.sleep(0.4)
    sn = tm._sname("shell")
    in_mode = lambda: tm.pane_state("shell")["in_mode"]
    typed = lambda tok: wait_for(lambda: os.path.exists(out) and tok in open(out).read(), 4)
    # tmux's root WheelUpPane binding: a wheel report over a plain shell is
    # copy-mode -e, which this module never hears about.
    tm.write_session("shell", "\x1b[<64;10;10M")
    check(wait_for(in_mode, 3), "a raw wheel report puts the shell pane in copy-mode behind our back")
    tm.write_session("shell", "\x1b[<35;11;10M")       # the pointer moving
    check(in_mode(), "a mouse report does not end the scroll (no snapping back)")
    tm.write_session("shell", "TYPED-AFTER-TMUX-WHEEL\r")
    check(typed("TYPED-AFTER-TMUX-WHEEL"), "text typed then reaches the shell")
    check(not in_mode(), "and the pane is live again")

    tm.scroll_session("shell", -10)
    check(in_mode(), "scrolled up with the wheel")
    tm.write_session("shell", "TYPED-WHILE-SCROLLED\r")
    check(typed("TYPED-WHILE-SCROLLED"), "typing while scrolled up reaches the shell")

    # Entered with nothing to tell us at all (another client, a hook): caught
    # on the first key once the last look is MODE_RECHECK_S old.
    tm.write_session("shell", "x")
    tm._tmux("copy-mode", "-t", sn)
    time.sleep(tm.MODE_RECHECK_S + 0.2)
    tm.write_session("shell", "TYPED-AFTER-SILENT-MODE\r")
    check(typed("xTYPED-AFTER-SILENT-MODE"), "a mode nobody reported is caught on the next key")

    # The user's own prefix-[ copy-mode is theirs: keys there are commands.
    # tmux now and then hands a prefix that follows other input closely to the
    # pane instead (the shell then shows ^B). A person never types that fast;
    # press it again until tmux is waiting for the command key.
    key_table = lambda: tm._tmux("list-clients", "-t", sn, "-F",
                                 "#{client_key_table}").stdout.strip()
    for _ in range(5):
        tm.write_session("shell", tm._prefix_key())
        if wait_for(lambda: key_table() == "prefix", 0.5):
            break
        time.sleep(0.3)
    tm.write_session("shell", "[")
    check(wait_for(in_mode, 3), "prefix-[ opens tmux copy-mode on purpose")
    time.sleep(tm.MODE_RECHECK_S + 0.2)
    tm.write_session("shell", "k")
    time.sleep(0.2)
    check(in_mode(), "and a key a while later is left to copy-mode, not cancelled")
    tm.write_session("shell", "q")
    check(wait_for(lambda: not in_mode(), 3), "q leaves it as usual")
    tm.write_session("shell", "AFTER-USER-MODE\r")
    check(typed("AFTER-USER-MODE"), "and typing goes to the shell again")

    # The bug the first version had: after prefix-[ and q, the "user's own
    # mode" mark stayed, so a later wheel's copy-mode was treated as theirs and
    # typing vanished into it.
    def prefix_copy_and_quit():
        for _ in range(5):
            tm.write_session("shell", tm._prefix_key())
            if wait_for(lambda: key_table() == "prefix", 0.5):
                break
            time.sleep(0.3)
        tm.write_session("shell", "[")
        wait_for(in_mode, 3)
        time.sleep(0.1)
        tm.write_session("shell", "q")
        wait_for(lambda: not in_mode(), 3)
        time.sleep(0.1)
    prefix_copy_and_quit()
    tm.write_session("shell", "\x1b[<64;10;10M")       # tmux's wheel: copy-mode -e
    check(wait_for(in_mode, 3), "after prefix-[ q, a wheel report puts the shell in copy-mode")
    tm.write_session("shell", "AFTER-PREFIX-THEN-WHEEL\r")
    check(typed("AFTER-PREFIX-THEN-WHEEL") and not in_mode(),
          "and typing then reaches the shell (the prefix mark is gone)")
    prefix_copy_and_quit()
    tm.scroll_session("shell", -5)
    check(in_mode(), "after prefix-[ q, scroll_session(-5) scrolls the history")
    tm.write_session("shell", "AFTER-PREFIX-THEN-SCROLL\r")
    check(typed("AFTER-PREFIX-THEN-SCROLL") and not in_mode(),
          "and typing then reaches the shell too")

    print("\nKEYSTROKE COST")
    def median_ms(sid, motion):
        times = []
        for i in range(120):
            if motion:
                for c in range(3):                      # the pointer crossing cells
                    tm.write_session(sid, "\x1b[<35;%d;7M" % (10 + (i + c) % 40))
            t0 = time.perf_counter()
            tm.write_session(sid, "a")
            times.append((time.perf_counter() - t0) * 1000)
            time.sleep(0.004)
        times.sort()
        return times[len(times) // 2]
    m_app = median_ms("fsapp", True)
    check(m_app < 5.0, "typing into a fullscreen app between mouse-motion floods: median %.2f ms" % m_app)
    tm.write_session("shell", "\r")
    m_sh = median_ms("shell", False)
    tm.write_session("shell", "\r")
    check(m_sh < 5.0, "typing into a shell: median %.2f ms" % m_sh)
    tm.scroll_session("fsapp", -1)
    check(tm._mode_suspect.get("fsapp") is True,
          "wheel reports sent by scroll_session are noted like any other (suspect set)")

    print("\nFAILURES ARE NOT SILENT")
    r = tm.scroll_session("no-such-session", -3)
    check(not r.get("ok") and r.get("error"), "an unknown session answers ok:false with a reason (%s)" % r.get("error"))
    import server
    server._import_manager()
    server.SCROLL_LOG = os.path.join(tmp, "scroll.log")
    httpd = server._make_server(8754)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        import urllib.request
        req = urllib.request.Request(
            "http://127.0.0.1:8754/api/terminal/scroll",
            data=json.dumps({"sid": "no-such-session", "lines": -3}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
        check(body.get("ok") is False and body.get("error"), "the endpoint passes the failure on to the page")
        logged = open(server.SCROLL_LOG).read() if os.path.exists(server.SCROLL_LOG) else ""
        check("no-such-session" in logged, "and the engine logs it in mattdaemon-scroll.log")
    finally:
        httpd.shutdown()
        httpd.server_close()

    for sid in ("fsapp", "kbapp", "wrapapp", "shell"):
        v = tm.views.get(sid)
        if v:
            tm._close_view(v)

if __name__ == "__main__":
    testenv.exit(main())
