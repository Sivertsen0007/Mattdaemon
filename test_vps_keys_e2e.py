#!/usr/bin/env python3
"""Esc and Ctrl-C in a vps: pane, checked by what the APP reads.

The box server.py runs locally (box/tests/box_serve.py, its own tmux socket),
fakeedge.py stands in front of it the way the Cloudflare edge does (TLS,
keep-alive towards the Mac, an 80 ms round trip, a request that can be held in
transit), and the Mac engine runs in-process. A key logger (fakekeylog.py)
sits in a box pane, so every check is on the reads the app got through tmux,
not on what the box says it wrote. It proves:

  ESC (r5 R2)
    the box lowers its own tmux server's escape-time (tmux 3.4 defaults to
    500 ms) to 10 ms when it starts a session; a lower value is kept,
    vim's `ihello<Esc>:wq` sent as one batch (keys 6 ms apart) reaches the
    app as a lone Esc and then `:`, not as one Alt key `\\x1b:`,
    with the server's escape-time still high (300 ms: one the engine could
    not lower), the key after a lone Esc waits past it: Esc `:` and Esc Esc
    stay separate keys, read from the server, not assumed.
  CTRL-C (r5 R1)
    a Ctrl-C held 2.6 s in transit (longer than the Mac's 2 s request
    timeout) reaches the app exactly once; nothing overtakes it - neither a
    fence nor the key typed 0.5 s after it, which arrives after it,
    the page is not told it may have been lost when it arrived,
    a Ctrl-C the box never answers for is given up only after the hold
    window, and the page is told plainly "Ctrl-C may not have arrived".

Ports: MTS_E2E_PORTS (default "8858 8859 8860": box, edge, Mac).

Run: python3 test_vps_keys_e2e.py
"""
import json
import os
import shlex
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("vpskeys")            # never the live -L mlsterm
import fakeedge  # noqa: E402
import fakekeylog  # noqa: E402

BOX_PORT, EDGE_PORT, MAC_PORT = [int(p) for p in os.environ.get(
    "MTS_E2E_PORTS", "8858 8859 8860").split()]
BATCH = "/api/terminal/input-batch"
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def wait_for(fn, timeout=8.0, step=0.03):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def main():
    workdir = tempfile.mkdtemp(prefix="mts-vpskeys-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT), "--no-lifeboat"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = edge = None
    notes = []
    try:
        line = box.stdout.readline()
        try:
            info = json.loads(line)
        except ValueError:
            print("FAIL: the local box did not start (%r)" % line)
            return 1
        ssl._create_default_https_context = ssl._create_unverified_context
        edge = fakeedge.Edge(EDGE_PORT, BOX_PORT, rtt=0.080, connect_cost=0.150, tls=True)

        os.environ["TERMINAL_HOME"] = workdir
        import server
        server.setup.save_config({"setupComplete": True, "home": workdir})
        tm = server._import_manager()
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = edge.url
        server.VPS_TOKEN = info["token"]
        # What the page would be told, as it would be told it.
        server._vps_notify = lambda sid, ev: (notes.append(ev), True)[1]
        httpd = server._make_server(MAC_PORT)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % MAC_PORT

        def post(path, obj, timeout=30):
            req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())

        def btmux(*args):
            return subprocess.run(["tmux", "-L", info["socket"], *args],
                                  capture_output=True, text=True, timeout=10)

        def escape_time():
            return (btmux("show-options", "-sv", "escape-time").stdout or "").strip()

        # The live box's server is tmux 3.4 with its default 500 ms. Play that:
        # a server already running at 500 before the engine starts a session.
        btmux("new-session", "-d", "-s", "keepalive", "sleep 900")
        btmux("set-option", "-s", "escape-time", "500")
        was = escape_time()

        r = post("/api/terminal/start", {"host": "vps", "name": "Keys", "autostart": False})
        sid = r["session"]["id"]
        real = sid[len("vps:"):]
        wait_for(lambda: btmux("has-session", "-t", "web-" + real).returncode == 0)
        time.sleep(0.8)
        klog = os.path.join(workdir, "keys.log")
        server._vps_input_wait(sid, " ".join(shlex.quote(x) for x in (
            sys.executable, os.path.join(HERE, "fakekeylog.py"), klog)) + "\r")
        ready = wait_for(lambda: "KEYLOG-READY" in btmux(
            "capture-pane", "-p", "-t", "web-" + real).stdout, 15)
        if not ready:
            print("FAIL: the key logger did not start in the box pane")
            return 1
        time.sleep(0.3)

        def reads_from(n0):
            return [b for _, b in fakekeylog.reads(klog)[n0:]]

        def joined(n0):
            return b"".join(reads_from(n0))

        def type_held(keys, hold=1.0):
            """The first key's request held in the edge, the rest typed behind
            it: they go to the box together, in one batch (keys 6 ms apart)."""
            edge.hold_next(BATCH, hold)
            server._vps_input(sid, keys[0])
            time.sleep(0.15)
            for k in keys[1:]:
                server._vps_input(sid, k)

        # ── ESC ──
        print("\nESC (r5 R2)")
        check(was == "500" and escape_time() == "10",
              "the box lowers its tmux server's escape-time from 500 ms to 10 ms "
              "when it starts a session (%s -> %s)" % (was, escape_time()))

        n0 = len(fakekeylog.reads(klog))
        type_held(["i", "h", "e", "l", "l", "o", "\x1b", ":", "w", "q", "\r"])
        wait_for(lambda: b"\r" in joined(n0), 10)
        rd = reads_from(n0)
        check(joined(n0) == b"ihello\x1b:wq\r" and b"\x1b" in rd
              and not any(b.startswith(b"\x1b") and len(b) > 1 for b in rd),
              "ihello<Esc>:wq in one batch: the app reads a lone Esc, then ':' (%r)" % rd)

        # A server whose escape-time is still high (the engine could not lower
        # it, or it was set again): the gap after Esc follows the real value.
        btmux("set-option", "-s", "escape-time", "300")
        time.sleep(2.3)                     # past the engine's 2 s read cache
        n0 = len(fakekeylog.reads(klog))
        type_held(["a", "\x1b", ":", "\x1b", "\x1b", "b"])
        wait_for(lambda: joined(n0).endswith(b"b"), 10)
        rd = reads_from(n0)
        check(rd == [b"a", b"\x1b", b":", b"\x1b", b"\x1b", b"b"],
              "escape-time 300 ms: Esc ':' and Esc Esc reach the app as separate keys (%r)" % rd)
        # And through the plain route (an older Mac, the box's own dashboard).
        n0 = len(fakekeylog.reads(klog))
        server._vps_post("/api/terminal/input", {"sid": real, "data": "\x1b"})
        server._vps_post("/api/terminal/input", {"sid": real, "data": "x"})
        wait_for(lambda: joined(n0).endswith(b"x"), 6)
        rd = reads_from(n0)
        check(rd == [b"\x1b", b"x"],
              "a lone Esc on the plain /input route, then a key: two keys (%r)" % rd)
        btmux("set-option", "-s", "escape-time", "10")
        time.sleep(2.3)

        # ── CTRL-C ──
        print("\nCTRL-C HELD 2.6 s IN TRANSIT (r5 R1)")
        del notes[:]
        edge.clear()
        n0 = len(fakekeylog.reads(klog))
        edge.hold_next(BATCH, 2.6)
        server._vps_input(sid, "\x03")
        time.sleep(6.0)
        rd = reads_from(n0)
        check(rd == [b"\x03"], "nothing typed after it: the app reads the Ctrl-C, once (%r)" % rd)
        seqs = [q["body"].get("seq") for q in edge.requests(BATCH)]
        check(all(q["body"].get("keys") == ["\x03"] for q in edge.requests(BATCH)),
              "nothing with a higher number overtook it: every request was the Ctrl-C "
              "itself (seq %r)" % seqs)
        check(not [e for e in notes if not e.get("held")],
              "the page is not told it may have been lost (%r)" % [e.get("error") for e in notes])

        del notes[:]
        edge.clear()
        n0 = len(fakekeylog.reads(klog))
        edge.hold_next(BATCH, 2.6)
        server._vps_input(sid, "\x03")
        time.sleep(0.5)
        server._vps_input(sid, "q")
        wait_for(lambda: b"q" in joined(n0), 10)
        time.sleep(0.5)
        rd = reads_from(n0)
        check(rd == [b"\x03", b"q"],
              "'q' typed 0.5 s after it waits for it: the app reads Ctrl-C, then q (%r)" % rd)

        print("\nA CTRL-C THE BOX NEVER ANSWERS FOR IS GIVEN UP, AND SAID SO")
        del notes[:]
        edge.clear()
        n0 = len(fakekeylog.reads(klog))
        hold_s = server._INPUT_HOLD_S
        server._INPUT_HOLD_S = 5.0
        edge.hold[BATCH] = 9.0              # every try, the first included
        try:
            server._vps_input(sid, "\x03")
            told = wait_for(lambda: [e for e in notes if not e.get("held")], 15)
            msg = told[0].get("error", "") if told else ""
            check(bool(told) and msg.startswith("Ctrl-C may not have arrived")
                  and "it may still have arrived" not in msg,
                  "the page is told plainly: %r" % msg)
        finally:
            edge.hold.pop(BATCH, None)
            server._INPUT_HOLD_S = hold_s
        # The held copies land late; the box writes one of them at most.
        time.sleep(10.0)
        server._vps_input(sid, "z")
        wait_for(lambda: b"z" in joined(n0), 8)
        check(joined(n0).count(b"\x03") <= 1 and joined(n0).endswith(b"z"),
              "the held copies write it once at most, and typing goes on (%r)" % reads_from(n0))

        server._vps_input_wait(sid, "\x1d", timeout=5)
        post("/api/terminal/stop", {"sid": sid})
    finally:
        if edge:
            edge.close()
        if httpd:
            httpd.shutdown()
        try:
            box.stdin.close()
            box.wait(timeout=20)
        except Exception:
            box.kill()

    print("\n%d checks passed, %d failed" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
