#!/usr/bin/env python3
"""Ctrl-C, Esc and Ctrl-D in a vps: session, through the Mac's ordered queue.

A fake box on 127.0.0.1 (a port in 8834-8837, MTS_INTERRUPT_PORTS to change)
answers the input routes over real HTTP and records every request that
arrives and, in order, what it "wrote". A batch can be told to stall before
it is written and answered, the way a loaded box or a slow tunnel does. The
Mac's real queue (_VpsInput through _vps_input) sends to it, and what the
page would be told (_vps_notify) is recorded. It proves:

  Ctrl-C keeps its tty meaning: with `make deploy\\r` in flight and more
  typing queued behind it, the box gets the command, THEN the Ctrl-C, and
  the queued-but-unsent typing is dropped and the page told how many keys,
  the Ctrl-C goes only once the in-flight batch has resolved, alone in its
  own request, and typing after it lands after it,
  a Ctrl-C whose request went out unanswered keeps its number and is
  resent with it, so the box writes it exactly once, and the key typed after
  it waits for it (r5 R1: a fence or the next keys used to overtake it, and
  the box dropped it as a repeat),
  Esc and Ctrl-D are ordinary keys and keep their place, so vim's
  `ihello<Esc>` and an Esc after a queued prompt arrive exactly as typed,
  with nothing stalled, a, b, Ctrl-C, c, d arrive as typed.

The box side (a plain /input under the batch lock) is in
box/tests/test_box_transport.py.

Run: python3 test_vps_interrupt.py
"""
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("vpsinterrupt")      # never the live -L mlsterm

PORTS = [int(p) for p in os.environ.get("MTS_INTERRUPT_PORTS", "8834 8835 8836 8837").split()]
STALL = 1.2            # under the Mac's 2 s request timeout: a slow answer, no retry

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


class Box:
    lock = threading.Lock()
    wrote = []          # (time, data) in the order the box wrote it
    arrived = []        # (time, route, keys) every request, as it arrived
    stall = {}          # first key of a batch -> seconds to hold it
    seen = {}           # (epoch, seq) -> Event set once it is written


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"ok": True, "sessions": []})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        path = urlparse(self.path).path
        if path == "/api/terminal/input":
            with Box.lock:
                Box.arrived.append((time.time(), "input", [body.get("data", "")]))
                Box.wrote.append((time.time(), body.get("data", "")))
            self._send({"ok": True})
        elif path == "/api/terminal/input-batch":
            keys = body.get("keys") or []
            key = (body.get("epoch"), body.get("seq"))
            with Box.lock:
                Box.arrived.append((time.time(), "batch", list(keys)))
                hold = Box.stall.pop(keys[0], 0) if keys else 0
                done = Box.seen.get(key)
                dup = done is not None
                if not dup:
                    done = Box.seen[key] = threading.Event()
            if dup:
                done.wait(30)       # as the real box: a repeat waits for the write
            else:
                if hold:
                    time.sleep(hold)
                with Box.lock:
                    for k in keys:
                        Box.wrote.append((time.time(), k))
                done.set()
            self._send({"ok": True, "dup": dup})
        else:
            self._send({"ok": False, "error": "fake box: %s" % path})


def free_port(ports):
    for p in ports:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    raise SystemExit("no free port in %s" % ports)


def wait_for(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    return fn()


NOTES = []


def reset(**stall):
    with Box.lock:
        del Box.wrote[:]
        del Box.arrived[:]
        Box.stall.clear()
        Box.stall.update(stall)
    del NOTES[:]


def wrote():
    with Box.lock:
        return [d for _, d in Box.wrote]


def arrived(match):
    with Box.lock:
        return [a for a in Box.arrived if match in a[2]]


def main():
    import server
    port = free_port(PORTS)
    boxd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    boxd.daemon_threads = True
    threading.Thread(target=boxd.serve_forever, daemon=True).start()
    server.VPS_BASE = "http://127.0.0.1:%d" % port
    server.VPS_TOKEN = "test-token"
    # What the page would be told, as it would be told it.
    server._vps_notify = lambda sid, ev: (NOTES.append((sid, ev)), True)[1]
    stalled_at = lambda first: wait_for(lambda: arrived(first), 3)
    try:
        print("CTRL-C AFTER A COMMAND THAT IS STILL ON ITS WAY")
        sid = "vps:intr-deploy"
        reset(**{"make deploy\r": STALL})
        server._vps_input(sid, "make deploy\r")
        stalled_at("make deploy\r")                  # at the box, not written yet
        for k in ("x", "y", "z"):                    # typed while it is stalled
            server._vps_input(sid, k)
        r = server._vps_input(sid, "\x03")
        check(r.get("ok"), "the page is answered at once")
        server._vps_input(sid, "after")
        wait_for(lambda: "after" in wrote(), 6)
        order = wrote()
        check(order == ["make deploy\r", "\x03", "after"],
              "the box gets the command, then Ctrl-C, then what came after (%r)" % order)
        with Box.lock:
            cmd_t = next((t for t, d in Box.wrote if d == "make deploy\r"), None)
        cc = arrived("\x03")
        check(cc and cmd_t and cc[0][0] >= cmd_t,
              "the Ctrl-C is sent only once the in-flight batch has resolved")
        check(len(cc) == 1 and cc[0][2] == ["\x03"], "alone in a request of its own (%r)"
              % [a[2] for a in cc])
        disc = [ev for _, ev in NOTES if ev.get("discarded")]
        check(len(disc) == 1 and disc[0].get("count") == 3
              and "3 queued keys were discarded by Ctrl-C" in disc[0].get("error", ""),
              "the 3 queued, unsent keys are dropped and the page told so (%r)"
              % [ev.get("error") for ev in disc])
        check(not any(k in order for k in ("x", "y", "z")), "and they never reach the box")

        print("\nCTRL-C TWICE DURING A STALL ARRIVES TWICE")
        sid = "vps:intr-twice"
        reset(**{"long job\r": STALL})
        server._vps_input(sid, "long job\r")
        stalled_at("long job\r")
        server._vps_input(sid, "q")
        server._vps_input(sid, "\x03")
        server._vps_input(sid, "\x03")             # pressed twice to quit Claude
        wait_for(lambda: wrote().count("\x03") == 2, 6)
        time.sleep(0.3)
        order = wrote()
        check(order == ["long job\r", "\x03", "\x03"],
              "the command, then both Ctrl-Cs, each in its own request (%r)" % order)
        disc = [ev for _, ev in NOTES if ev.get("discarded")]
        check(len(disc) == 1 and disc[0].get("count") == 1
              and disc[0].get("error", "").startswith("1 queued key was discarded"),
              "only the typed 'q' is counted as discarded, never the first Ctrl-C (%r)"
              % [ev.get("error") for ev in disc])

        print("\nDISCARDED INPUT IS COUNTED IN KEYS AND PASTES, NOT CHARACTERS")
        sid = "vps:intr-count"
        reset(**{"go\r": STALL})
        server._vps_input(sid, "go\r")
        stalled_at("go\r")
        server._vps_input(sid, "\x1b[200~" + "p" * 50 + "\x1b[201~")   # one paste
        server._vps_input(sid, "\x1b[A")                               # one arrow key
        server._vps_input(sid, "k")                                    # one key
        server._vps_input(sid, "\x03")
        wait_for(lambda: "\x03" in wrote(), 6)
        disc = [ev for _, ev in NOTES if ev.get("discarded")]
        msg = disc[0].get("error", "") if disc else ""
        check(len(disc) == 1 and disc[0].get("count") == 3
              and msg == "2 queued keys and 1 queued paste were discarded by Ctrl-C",
              "a 50-character paste is 1 paste and an arrow is 1 key (%r)" % msg)

        print("\nA CTRL-C THE BOX IS SLOW TO ANSWER FOR KEEPS ITS PLACE AND IS WRITTEN ONCE")
        sid = "vps:intr-once"
        reset(**{"\x03": 2.6})                        # longer than the 2 s request timeout
        server._vps_input(sid, "\x03")
        time.sleep(0.5)
        server._vps_input(sid, "next")
        wait_for(lambda: "next" in wrote(), 8)
        time.sleep(0.3)
        cc = arrived("\x03")
        with Box.lock:
            seqs = [a for a in Box.arrived]
        check(len(cc) >= 2 and wrote() == ["\x03", "next"],
              "resent with its own number, written once, and what was typed after it "
              "lands after it (%d requests, %r)" % (len(cc), wrote()))
        check(not [ev for _, ev in NOTES if not ev.get("held")],
              "the page is not told it may be lost: it arrived (%r)"
              % [ev.get("error") for _, ev in NOTES])
        check(not any(a[2] == [] for a in seqs),
              "no fence was sent past it (%r)" % [a[2] for a in seqs])

        print("\nESC AND CTRL-D ARE ORDINARY KEYS, IN ORDER")
        for label, key in (("Esc", "\x1b"), ("Ctrl-D", "\x04")):
            sid = "vps:intr-%d" % ord(key)
            reset(abc=STALL)
            server._vps_input(sid, "abc")
            stalled_at("abc")
            server._vps_input(sid, key)
            server._vps_input(sid, "x")
            wait_for(lambda: "x" in wrote(), 5)
            check(wrote() == ["abc", key, "x"] and not NOTES,
                  "%s behind a stalled batch keeps its place, nothing dropped (%r)"
                  % (label, wrote()))

        print("\nVIM: ihello<Esc>, AND ESC AFTER A QUEUED PROMPT")
        sid = "vps:intr-vim"
        reset(i=STALL)
        for k in ("i", "h", "e", "l", "l", "o", "\x1b", ":", "w", "\r"):
            server._vps_input(sid, k)
        wait_for(lambda: "\r" in wrote(), 6)
        check("".join(wrote()) == "ihello\x1b:w\r",
              "ihello<Esc>:w<Enter> arrives exactly as typed (%r)" % "".join(wrote()))
        sid = "vps:intr-prompt"
        reset(**{"fix the bug": STALL})
        server._vps_input(sid, "fix the bug")
        stalled_at("fix the bug")
        server._vps_input(sid, "\r")
        server._vps_input(sid, "\x1b")
        wait_for(lambda: "\x1b" in wrote(), 5)
        check(wrote() == ["fix the bug", "\r", "\x1b"],
              "Esc typed after a queued Enter lands after it, not before (%r)" % wrote())

        print("\nAN ARROW KEY IS ORDINARY TYPING")
        sid = "vps:intr-arrow"
        reset(abc=STALL)
        server._vps_input(sid, "abc")
        stalled_at("abc")
        server._vps_input(sid, "\x1b[A")
        wait_for(lambda: "\x1b[A" in wrote(), 5)
        check(wrote() == ["abc", "\x1b[A"], "an escape sequence keeps its place (%r)" % wrote())

        print("\nNOTHING STALLED: TYPED ORDER")
        sid = "vps:intr-calm"
        reset()
        for k in ("a", "b", "\x03", "c", "d"):
            server._vps_input(sid, k)
            time.sleep(0.05)
        wait_for(lambda: len(wrote()) == 5, 5)
        check(wrote() == ["a", "b", "\x03", "c", "d"] and not NOTES,
              "a, b, Ctrl-C, c, d arrive as typed, nothing dropped (%r)" % wrote())
    finally:
        boxd.shutdown()
        boxd.server_close()

    print("\n%d checks passed, %d failed" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
