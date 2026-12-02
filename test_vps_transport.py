#!/usr/bin/env python3
"""The vps: transport: a Mac engine relaying to a local box, end to end.

Runs the box server.py locally (box/tests/box_serve.py, its own tmux socket) on
:8778, fakeedge.py in front of it on :8779 (a stand-in for the Cloudflare edge:
TLS, keep-alive towards the Mac, a fresh connection per request to the box, an
optional round trip and set-up cost), and the Mac engine in-process on :8780.
A key logger (fakekeylog.py) runs in a box pane, so what is checked is what
the app on the box actually READ:

  POOL      calls share kept-alive connections; a dropped one is replaced
  TYPING    keys typed 35 ms apart over an 80 ms hop reach the app as 11
            separate reads for "hello world" (the page's own queue rule is
            simulated), the Mac acks at once, a paste stays one read, 300
            keys fired at once arrive whole and in order, and an older box
            (no /input-batch) gets them one per request
  MOUSE     pointer motion waiting behind a slow box is collapsed to the
            newest position, wheel reports waiting together are merged, and
            the Mac sends one /scroll per pane at a time without splitting one
  FAILURE   a dead box: the window is told (input-failed on its stream), a
            short outage is retried and the key still lands, a box that
            refuses is reported in the next answer, and a timed-out batch is
            resent without being written twice
  THREADS   relay threads let go within seconds of the window going
  RESIZE    an unchanged heartbeat is not forwarded; a change is
  LEFTOVERS the /scroll probe comes back after 30 s or a stream reopen, the
            Mac forgets a session's modes when it ends, and the pane-state
            cache is dropped when an app leaves the alternate screen

Run: python3 test_vps_transport.py
"""
import base64
import json
import os
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("vpstransport")       # never the live -L mlsterm
import fakeedge  # noqa: E402
import fakekeylog  # noqa: E402

BOX_PORT, EDGE_PORT, MAC_PORT = 8778, 8779, 8780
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


class Stream:
    """A window's merged stream through the Mac, read in a thread."""

    def __init__(self, base, sids):
        self.events = []
        self.sock = socket.create_connection(("127.0.0.1", MAC_PORT), timeout=60)
        self.sock.sendall(("GET /api/terminal/stream-multi?sids=%s HTTP/1.1\r\n"
                           "Host: 127.0.0.1:%d\r\n\r\n" % (",".join(sids), MAC_PORT)).encode())
        threading.Thread(target=self._read, daemon=True, name="test-reader").start()

    def _read(self):
        buf = b""
        try:
            while True:
                d = self.sock.recv(65536)
                if not d:
                    return
                buf += d
                while b"\n" in buf:
                    ln, buf = buf.split(b"\n", 1)
                    ln = ln.strip()
                    if ln.startswith(b"data: "):
                        try:
                            self.events.append(json.loads(ln[6:]))
                        except ValueError:
                            pass
        except OSError:
            return

    def of(self, kind):
        return [e for e in self.events if e.get("type") == kind]

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # wakes our own reader too
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def main():
    workdir = tempfile.mkdtemp(prefix="mts-vpstransport-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = None
    edge = None
    streams = []
    try:
        line = box.stdout.readline()
        try:
            info = json.loads(line)
        except ValueError:
            print("FAIL: the local box did not start (%r)" % line)
            return 1
        # The edge's certificate is self-signed: trust it in this process only.
        ssl._create_default_https_context = ssl._create_unverified_context
        edge = fakeedge.Edge(EDGE_PORT, BOX_PORT, tls=True)

        os.environ["TERMINAL_HOME"] = workdir
        import server
        server.setup.save_config({"setupComplete": True, "home": workdir})
        tm = server._import_manager()
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = edge.url
        server.VPS_TOKEN = info["token"]
        httpd = server._make_server(MAC_PORT)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % MAC_PORT
        pool = getattr(server, "_box_pool", None)

        def post(path, obj, timeout=20):
            req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())

        def box_tmux(*args):
            return subprocess.run(["tmux", "-L", info["socket"], *args],
                                  capture_output=True, text=True, timeout=10)

        def screen(sid):
            return box_tmux("capture-pane", "-p", "-t", "web-" + sid[4:]).stdout

        def start(name):
            r = post("/api/terminal/start", {"host": "vps", "name": name, "autostart": False})
            sid = r["session"]["id"]
            wait_for(lambda: box_tmux("has-session", "-t", "web-" + sid[4:]).returncode == 0)
            return sid

        def run_in(sid, argv, ready):
            post("/api/terminal/input", {"sid": sid, "data": " ".join(
                shlex.quote(x) for x in argv) + "\r"})
            return wait_for(lambda: ready in screen(sid), 15)

        def type_like_page(sid, text, gap):
            """The page's queue rule (flushInput / nextWrite in index.html): one
            request in flight; single characters typed meanwhile go together."""
            q, cv = [], threading.Condition()
            state = {"done": False}
            acks = []
            solo = {"\r", "\n", "\x1b", "\x03", "\x04", "\t"}

            def worker():
                while True:
                    with cv:
                        while not q:
                            if state["done"]:
                                return
                            cv.wait(0.05)
                        out = q.pop(0)
                        if len(out) == 1 and out not in solo:
                            while q and len(q[0]) == 1 and q[0] not in solo:
                                out += q.pop(0)
                    t0 = time.time()
                    post("/api/terminal/input", {"sid": sid, "data": out})
                    acks.append(time.time() - t0)
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            for ch in text:
                with cv:
                    q.append(ch)
                    cv.notify()
                time.sleep(gap)
            with cv:
                state["done"] = True
            th.join(30)
            return acks

        def got(log, n0, nbytes, timeout=15):
            def enough():
                rd = fakekeylog.reads(log)[n0:]
                return rd if sum(len(b) for _, b in rd) >= nbytes else None
            return wait_for(enough, timeout) or fakekeylog.reads(log)[n0:]

        # ── POOL ──
        print("\nPOOL")
        edge.clear()
        for _ in range(20):
            server._vps_get("/api/terminal/sessions")
        check(edge.accepts <= 2,
              "20 calls to the box over TLS open %d connection(s), not 20" % edge.accepts)
        edge.down()
        time.sleep(0.3)
        edge.up()
        r = server._vps_get("/api/terminal/sessions")
        check(bool(r and r.get("ok")),
              "after the edge drops every connection, the next call still answers")
        res = []
        ths = [threading.Thread(target=lambda: res.append(server._vps_get("/api/terminal/sessions")))
               for _ in range(16)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(20)
        ths = [threading.Thread(target=lambda: res.append(server._vps_get("/api/terminal/sessions")))
               for _ in range(24)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(20)
        cap = pool.MAX_IDLE if pool else 0
        idle = pool.stats()["idle"] if pool else 99
        check(len(res) == 40 and all(x and x.get("ok") for x in res) and 12 <= cap and idle <= cap,
              "40 calls at once all answer; the pool keeps a warm connection for 12+ "
              "sessions and never more than %d idle (%s)" % (cap, idle))

        # A session with a key logger and a window looking at it.
        keys = start("Keys")
        st = Stream(base, [keys])
        streams.append(st)
        time.sleep(1.0)
        klog = os.path.join(workdir, "keys.log")
        check(run_in(keys, [sys.executable, os.path.join(HERE, "fakekeylog.py"), klog, "--mouse"],
                     "KEYLOG-READY"), "a key logger runs in a box pane")
        time.sleep(0.3)

        # ── TYPING ──
        print("\nTYPING (80 ms round trip, 150 ms per new connection)")
        edge.rtt, edge.connect_cost = 0.080, 0.150
        n0 = len(fakekeylog.reads(klog))
        acks = type_like_page(keys, "hello world", 0.035)
        rd = got(klog, n0, 11)
        chunks = [b.decode() for _, b in rd]
        check(chunks == list("hello world"),
              "\"hello world\" typed 35 ms apart reaches the app as 11 typed keys (%s)" % chunks)
        acks.sort()
        # Under load a local ack can take tens of ms; relayed, it would be at
        # least the 80 ms round trip. 60 ms still tells the two apart.
        check(acks and acks[len(acks) // 2] < 0.06,
              "the Mac acknowledges each key at once (p50 %.1f ms)" % (acks[len(acks) // 2] * 1000))
        paste = "\x1b[200~pasted text, all of it\x1b[201~"
        n0 = len(fakekeylog.reads(klog))
        post("/api/terminal/input", {"sid": keys, "data": paste})
        rd = got(klog, n0, len(paste))
        check(len(rd) == 1 and rd[0][1].decode() == paste,
              "a bracketed paste arrives as the one read it was (%d reads)" % len(rd))
        edge.rtt, edge.connect_cost = 0.0, 0.0
        burst = "".join(chr(ord("a") + (i % 26)) for i in range(300))
        n0 = len(fakekeylog.reads(klog))
        ths = []
        for ch in burst:                         # one POST per key, as fast as possible
            post("/api/terminal/input", {"sid": keys, "data": ch})
        rd = got(klog, n0, len(burst), 30)
        check(b"".join(b for _, b in rd).decode() == burst,
              "300 keys sent back to back arrive whole and in order")
        check(sum(1 for _, b in rd if len(b) > 1) <= 3,
              "and as separate reads (%d of %d reads hold more than one key)"
              % (sum(1 for _, b in rd if len(b) > 1), len(rd)))
        edge.missing.add("/api/terminal/input-batch")
        getattr(server, "_vps_batch_missing", {})["since"] = 0.0
        edge.rtt = 0.040
        n0 = len(fakekeylog.reads(klog))
        type_like_page(keys, "old box", 0.020)
        rd = got(klog, n0, 7)
        check([b.decode() for _, b in rd] == list("old box"),
              "an older box (no /input-batch) gets them one per request, still typed keys")
        edge.missing.discard("/api/terminal/input-batch")
        getattr(server, "_vps_batch_missing", {})["since"] = 0.0
        edge.rtt = 0.0

        # ── MOUSE ──
        print("\nMOUSE")
        n0 = len(fakekeylog.reads(klog))
        edge.hold_next("/api/terminal/input-batch", 0.6)
        post("/api/terminal/input", {"sid": keys, "data": "A"})
        time.sleep(0.05)
        for x in range(1, 31):
            post("/api/terminal/input", {"sid": keys, "data": "\x1b[<35;%d;5M" % x})
        post("/api/terminal/input", {"sid": keys, "data": "B"})
        rd = got(klog, n0, 2)
        wait_for(lambda: b"B" in b"".join(b for _, b in fakekeylog.reads(klog)[n0:]))
        rd = fakekeylog.reads(klog)[n0:]
        alls = b"".join(b for _, b in rd)
        motions = alls.count(b"\x1b[<35;")
        check(1 <= motions <= 2 and b"\x1b[<35;30;5M" in alls and alls.index(b"A") < alls.index(b"B"),
              "30 motion reports queued behind a slow box arrive as %d, the newest kept" % motions)
        n0 = len(fakekeylog.reads(klog))
        edge.hold_next("/api/terminal/input-batch", 0.6)
        post("/api/terminal/input", {"sid": keys, "data": "C"})
        time.sleep(0.05)
        for _ in range(10):
            post("/api/terminal/input", {"sid": keys, "data": "\x1b[<64;9;9M"})
        wait_for(lambda: b"".join(b for _, b in fakekeylog.reads(klog)[n0:]).count(b"\x1b[<64;") >= 10)
        rd = fakekeylog.reads(klog)[n0:]
        wheel_reads = [b for _, b in rd if b"\x1b[<64;" in b]
        check(sum(b.count(b"\x1b[<64;") for b in wheel_reads) == 10 and len(wheel_reads) <= 2,
              "10 wheel reports waiting together: all 10 arrive, in %d write(s)" % len(wheel_reads))

        app = start("App")
        st2 = Stream(base, [app])
        streams.append(st2)
        time.sleep(0.8)
        alog = os.path.join(workdir, "app.log")
        open(alog, "wb").close()
        check(run_in(app, [sys.executable, os.path.join(HERE, "fakefullscreen.py"), alog], "READY"),
              "a fullscreen app runs in another box pane")
        time.sleep(0.4)

        def ups():
            with open(alog, "rb") as fh:
                return fh.read().count(b"\x1b[<64;")
        edge.clear()
        u0 = ups()
        post("/api/terminal/scroll", {"sid": app, "lines": -12, "col": 4, "row": 4})
        wait_for(lambda: ups() >= u0 + 12)
        check(len(edge.requests("/api/terminal/scroll")) == 1 and ups() - u0 == 12,
              "one 12-line scroll is one request to the box, 12 reports at the app")
        edge.clear()
        edge.hold["/api/terminal/scroll"] = 0.4
        u0 = ups()
        res = []
        ths = [threading.Thread(target=lambda: res.append(post("/api/terminal/scroll", {
            "sid": app, "lines": -2, "col": 4, "row": 4}))) for _ in range(5)]
        for t in ths:
            t.start()
            time.sleep(0.02)
        for t in ths:
            t.join(20)
        wait_for(lambda: ups() >= u0 + 10, 10)
        edge.hold.pop("/api/terminal/scroll", None)
        n_req = len(edge.requests("/api/terminal/scroll"))
        check(n_req <= 2 and ups() - u0 == 10 and all(r.get("ok") for r in res),
              "5 scrolls at once on one pane: %d request(s) to the box, all 10 lines arrive" % n_req)

        # ── FAILURE ──
        print("\nFAILURE")
        edge.down()
        t0 = time.time()
        r = post("/api/terminal/input", {"sid": keys, "data": "x"})
        # At once: well inside the 2 s a try at the box may take (load-tolerant).
        check(r.get("ok") and time.time() - t0 < 1.0, "with the box gone the key is still taken at once")
        ev = wait_for(lambda: st.of("input-failed"), 10)
        check(bool(ev) and ev[-1].get("sid") == keys and ev[-1].get("count") == 1,
              "and after a few seconds of retrying the window is told (%s)" % (ev[-1:] or "-"))
        edge.up()
        time.sleep(0.2)
        n0 = len(fakekeylog.reads(klog))
        nfail = len(st.of("input-failed"))
        edge.down()
        post("/api/terminal/input", {"sid": keys, "data": "y"})
        time.sleep(1.2)
        edge.up()
        rd = got(klog, n0, 1)
        check(b"".join(b for _, b in rd) == b"y" and len(st.of("input-failed")) == nfail,
              "a 1.2 s outage is retried: the key lands, once, and nothing is reported")
        r = post("/api/terminal/input", {"sid": "vps:nosuchsession", "data": "z"})
        time.sleep(1.0)
        r = post("/api/terminal/input", {"sid": "vps:nosuchsession", "data": "z"})
        check(r.get("ok") and r.get("undelivered") == 1 and "not found" in str(r.get("error")),
              "a box that refuses (no such session), with no window open, is reported in the "
              "next answer (%s)" % r)
        print("\nSTALLS AND LOST ANSWERS (production timeouts: VPS_TIMEOUT %s s, input "
              "try %s s, retry window %s s)" % (server.VPS_TIMEOUT, getattr(server, "_INPUT_TIMEOUT", "-"),
                                               server._INPUT_RETRY_S))

        def idle(sid):
            q = server._vps_inputs.get(sid)
            return q is None or q.idle()
        wait_for(lambda: idle(keys), 10)
        n0 = len(fakekeylog.reads(klog))
        e0 = len(st.of("input-failed"))
        edge.clear()
        edge.hold_next("/api/terminal/input-batch", 6.5)    # longer than VPS_TIMEOUT
        post("/api/terminal/input", {"sid": keys, "data": "S"})
        time.sleep(0.3)
        for ch in "tail":
            post("/api/terminal/input", {"sid": keys, "data": ch})
        time.sleep(9.0)                                     # the stalled one lands too
        got = b"".join(b for _, b in fakekeylog.reads(klog)[n0:])
        check(got == b"Stail" and len(st.of("input-failed")) == e0,
              "a 6.5 s stall: the key is retried, nothing is reported as lost, the keys "
              "behind it are kept, and the stalled copy is not written again (%r, %d batches)"
              % (got, len(edge.requests("/api/terminal/input-batch"))))

        n0 = len(fakekeylog.reads(klog))
        for ch in "abcdef":
            post("/api/terminal/input", {"sid": keys, "data": ch})
            time.sleep(0.02)
        wait_for(lambda: idle(keys) and b"f" in b"".join(b for _, b in fakekeylog.reads(klog)[n0:]))
        server._vps_prune([], time.time() + 1)      # the poller tidies the idle queue away
        n0 = len(fakekeylog.reads(klog))
        for ch in "XYZ":
            post("/api/terminal/input", {"sid": keys, "data": ch})
            time.sleep(0.05)
        wait_for(lambda: b"Z" in b"".join(b for _, b in fakekeylog.reads(klog)[n0:]), 5)
        time.sleep(0.3)
        got = b"".join(b for _, b in fakekeylog.reads(klog)[n0:])
        check(got == b"XYZ", "after the queue is made afresh, new keys are not taken for "
                             "repeats of old ones (%r)" % got)

        edge.missing.add("/api/terminal/input-batch")
        getattr(server, "_vps_batch_missing", {})["since"] = 0.0
        post("/api/terminal/input", {"sid": keys, "data": "a"})
        wait_for(lambda: idle(keys))
        time.sleep(0.3)
        n0 = len(fakekeylog.reads(klog))
        edge.drop_after["/api/terminal/input"] = 1          # the box writes it, the answer is lost
        post("/api/terminal/input", {"sid": keys, "data": "Z"})
        wait_for(lambda: idle(keys), 8)
        time.sleep(0.8)
        got = b"".join(b for _, b in fakekeylog.reads(klog)[n0:])
        check(got == b"Z", "an older box whose answer is lost after it wrote the key: once, "
                           "never resent (%r)" % got)
        edge.missing.discard("/api/terminal/input-batch")
        getattr(server, "_vps_batch_missing", {})["since"] = 0.0
        server._vps_get("/api/terminal/sessions")           # a warm connection to reuse
        before = len(box_tmux("ls").stdout.splitlines())
        edge.drop_after["/api/terminal/start"] = 1
        try:
            post("/api/terminal/start", {"host": "vps", "name": "Dup", "autostart": False})
        except Exception:
            pass
        time.sleep(1.0)
        after = len(box_tmux("ls").stdout.splitlines())
        check(after - before == 1, "a /start whose answer is lost starts one session, not two "
                                   "(%d new)" % (after - before))

        print("\nENGINE TYPING GOES THROUGH THE SAME QUEUE")
        n0 = len(fakekeylog.reads(klog))
        edge.hold_next("/api/terminal/input-batch", 0.5)
        post("/api/terminal/input", {"sid": keys, "data": "1"})
        post("/api/terminal/input", {"sid": keys, "data": "2"})
        r = server._vps_input_wait(keys[4:], "3")
        got = b"".join(b for _, b in fakekeylog.reads(klog)[n0:])
        check(r.get("ok") and got == b"123",
              "a brief or prompt the engine types waits its turn behind the page's keys (%r)" % got)

        print("\nRESIZE PER PANE")
        edge.clear()
        post("/api/terminal/resize", {"sid": keys, "cols": 90, "rows": 30, "viewer": "z"})
        wait_for(lambda: edge.requests("/api/terminal/resize"), 3)
        edge.hold_next("/api/terminal/resize", 3.0)
        post("/api/terminal/resize", {"sid": keys, "cols": 70, "rows": 20, "viewer": "z"})
        time.sleep(0.2)
        t0 = time.time()
        post("/api/terminal/resize", {"sid": app, "cols": 85, "rows": 30, "viewer": "z"})
        hit = wait_for(lambda: [q for q in edge.requests("/api/terminal/resize")
                                if (q["body"] or {}).get("cols") == 85], 6)
        # The other pane's resize is held 3 s; anything well under that is
        # "not held up" (1.0 flaked on a loaded Mac).
        check(hit and hit[0]["t_in"] - t0 < 1.5,
              "one pane's stalled resize does not hold up another's (%.2f s)"
              % ((hit[0]["t_in"] - t0) if hit else -1))
        wait_for(lambda: server._vps_sizes.get(keys, {}).get("inflight") is False, 6)
        edge.down()
        post("/api/terminal/resize", {"sid": keys, "cols": 66, "rows": 20, "viewer": "z"})
        time.sleep(0.6)
        edge.up()
        edge.clear()
        t0 = time.time()
        hit = wait_for(lambda: [q for q in edge.requests("/api/terminal/resize")
                                if (q["body"] or {}).get("cols") == 66], 6)
        # The next heartbeat refresh would be 4.5 s away; 2.5 s is still "soon".
        check(hit and hit[0]["t_in"] - t0 < 2.5,
              "a resize the box did not take is tried again soon, not at the next refresh "
              "(%.2f s after the box came back)" % ((hit[0]["t_in"] - t0) if hit else -1))

        wait_for(lambda: not server._vps_sizes.get(keys, {}).get("inflight"), 6)
        with server._vps_size_cv:       # these viewers must not bleed into RESIZE below
            server._vps_sizes.pop(keys, None)
            server._vps_sizes.pop(app, None)

        print("\nTHE REPLAY RING CUT (fuzz, this Mac's engine)")
        import trimfuzz
        bad = trimfuzz.run(tm._trim_scrollback, rounds=300)
        check(not bad, "every trim starts where a terminal can read (%s)" % (bad[:1] or "ok"))

        edge.down()
        try:
            socket.create_connection(("127.0.0.1", EDGE_PORT), timeout=1).close()
            refused = False
        except OSError:
            refused = True
        edge.up()
        check(refused, "the stand-in edge, once down, really refuses connections")

        # ── THREADS ──
        print("\nTHREADS")
        edge.down()
        time.sleep(0.5)
        def engine_threads():
            return sum(1 for t in threading.enumerate() if t.name != "test-reader")
        before = engine_threads()
        tmp = [Stream(base, ["vps:gone1", "vps:gone2", "vps:gone3"]) for _ in range(3)]
        time.sleep(1.5)
        during = engine_threads()
        for s in tmp:
            s.close()
        wait_for(lambda: engine_threads() <= before, 6)
        if engine_threads() > before:
            import traceback
            frames = sys._current_frames()
            for t in threading.enumerate():
                f = frames.get(t.ident)
                print("    thread %s: %s" % (t.name, traceback.extract_stack(f)[-1] if f else "-"))
        check(during >= before + 9 and engine_threads() <= before,
              "relays for a dead box: %d threads before, %d while 3 windows look, %d within "
              "seconds of them closing" % (before, during, engine_threads()))
        edge.up()

        # ── RESIZE ──
        print("\nRESIZE")
        edge.clear()
        for i in range(3):
            t0 = time.time()
            r = post("/api/terminal/resize", {"sid": keys, "cols": 101, "rows": 31, "viewer": "w1"})
            if i == 0:
                # A relayed resize waits on the tunnel; 1 s is "at once" under load.
                check(r.get("ok") and time.time() - t0 < 1.0, "a resize is answered at once")
            time.sleep(1.0)
        n1 = len(edge.requests("/api/terminal/resize"))
        post("/api/terminal/resize", {"sid": keys, "cols": 99, "rows": 31, "viewer": "w1"})
        wait_for(lambda: len(edge.requests("/api/terminal/resize")) > n1, 3)
        reqs = edge.requests("/api/terminal/resize")
        check(n1 == 1 and len(reqs) == 2 and reqs[-1]["body"]["cols"] == 99,
              "the same size three times is forwarded once (%d), a new one at once" % n1)
        wait_for(lambda: box_tmux("display", "-p", "-t", "web-" + keys[4:],
                                  "#{window_width}").stdout.strip() == "99", 3)
        width = box_tmux("display", "-p", "-t", "web-" + keys[4:], "#{window_width}").stdout.strip()
        check(width == "99", "and the box window is 99 wide (%s; forwarded %s)" % (
            width, [((q["body"] or {}).get("cols"), (q["body"] or {}).get("viewer"))
                    for q in edge.requests("/api/terminal/resize")]))

        # ── LEFTOVERS ──
        print("\nLEFTOVERS (from the scroll step)")
        server._vps_scroll_missing["since"] = time.time() - 31
        edge.clear()
        post("/api/terminal/scroll", {"sid": app, "lines": -1, "col": 4, "row": 4})
        check(len(edge.requests("/api/terminal/scroll")) == 1,
              "a box that lacked /scroll 31 s ago is asked again")
        server._vps_scroll_missing["since"] = time.time()
        tmp = Stream(base, [app])
        time.sleep(1.0)
        tmp.close()
        check(server._vps_scroll_missing["since"] == 0.0,
              "and so is one whose stream has just been reopened")
        check(app in server._vps_modes, "the Mac keeps the modes of a live vps: pane")
        post("/api/terminal/input", {"sid": app, "data": "Q"})
        time.sleep(0.3)
        post("/api/terminal/stop", {"sid": app})
        check(app not in server._vps_modes and app not in getattr(server, "_vps_inputs", {}),
              "and forgets them when the session is stopped")
        gone = start("Gone")
        tmp = Stream(base, [gone])
        streams.append(tmp)
        time.sleep(0.8)
        post("/api/terminal/input", {"sid": gone, "data": "exit\r"})
        wait_for(lambda: tmp.of("exit"), 10)
        check(gone not in server._vps_modes,
              "and when it exits on its own (%s)" % bool(tmp.of("exit")))

        print("\nPARITY (md-vps-parity F9, F11)")
        edge.clear()
        r = post("/api/terminal/clipdebug", {"sid": keys, "step": "test"})
        check(r.get("ok") and not edge.requests("/api/terminal/clipdebug"),
              "a vps: pane's copy trace is logged on the Mac, not forwarded to the box")
        try:
            post("/api/terminal/input", {"sid": "vps:", "data": "x"})
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        check(code == 400, "input for an empty box id is refused (%s)" % code)
        tmp = Stream(base, ["vps:"])
        time.sleep(1.5)
        tmp.close()
        check(not [q for q in edge.requests("/api/terminal/stream")
                   if not q["target"].split("sid=", 1)[-1]],
              "and a stream for one never asks the box (which would START a session)")

        # The Mac's own pane-state cache, which _note_report trusts for 1 s.
        local = tm.start_session(name="Local")["session"]["id"]
        lst = Stream(base, [local])
        streams.append(lst)
        time.sleep(0.8)
        llog = os.path.join(workdir, "local.log")
        open(llog, "wb").close()
        post("/api/terminal/input", {"sid": local, "data": " ".join(shlex.quote(x) for x in [
            sys.executable, os.path.join(HERE, "fakefullscreen.py"), llog]) + "\r"})
        wait_for(lambda: "READY" in tm._tmux("capture-pane", "-p", "-t", tm._sname(local)).stdout, 15)
        time.sleep(0.3)
        stt = tm.pane_state(local)
        check(bool(stt and stt["alt"] and stt["mouse"]), "a local fullscreen app: alt screen, mouse on")
        post("/api/terminal/input", {"sid": local, "data": "Q"})
        wait_for(lambda: not tm._tmux("display", "-p", "-t", tm._sname(local),
                                      "#{alternate_on}").stdout.strip() == "1", 5)
        time.sleep(0.3)
        cached = tm._pstate.get(local)
        check(cached is None or not cached[1]["alt"],
              "when it exits, the cached 'app owns the mouse' answer is dropped at once")
    finally:
        for s in streams:
            s.close()
        if edge:
            edge.close()
        if httpd:
            httpd.shutdown()
            httpd.server_close()
        try:
            box.stdin.close()
            box.wait(timeout=15)
        except Exception:
            box.terminate()
            try:
                box.wait(timeout=5)
            except Exception:
                box.kill()
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
