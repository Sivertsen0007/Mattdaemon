#!/usr/bin/env python3
"""vps: panes held still, and the keys and scrolls around them (final sweep fixes).

Runs the box server.py locally (box/tests/box_serve.py, its own tmux socket) on
:8798, fakeedge.py in front of it on :8799 (TLS, keep-alive to the Mac, a fresh
connection to the box, streams answered with Connection: close) and the Mac
engine in-process on :8800. Headless Chromium (CDP 9356) drives real pages for
the second-window check.

  IDLE      an idle vps: pane's stream stays open: one stream request to the
            box and one replay in IDLE_S seconds (MTS_SOAK_S, default 40),
            through the edge and straight to the box (HTTP/1.0), with the
            box's 15 s pings arriving. It used to time out at the 6 s request
            timeout and re-attach and replay its screen every ~6.5 s.
            (md-stream-panes N1)
  ABORT     a box stream blocked reading is let go at once by abort(), and a
            closed window's relay thread is gone within about a second. (F6)
  HELD KEYS after a silent drop, a batch the box may have keeps its place:
            the keys behind it wait, so nothing lands out of order or goes
            missing mid-word; held past the limit, the run behind it goes too.
            (md-stream-panes N4)
  ANSWERS   xterm's answers to tmux's attach-time colour and device queries
            (sent again on every replay) do not cancel a scrolled-up shell's
            copy-mode, on a Mac pane and on a vps: pane; and with a real
            browser, a second window opening on a scrolled-up shell leaves it
            scrolled up. (md-scroll N1)
  HINT      a scroll that cannot reach the box says so in words, not
            "[Errno 61]". (md-scroll N2)

Run: python3 test_vps_idle_stream.py        (MTS_SOAK_S=180 for the 3-minute soak)
"""
import json
import os
import shlex
import shutil
import socket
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
SOCKET = testenv.isolate("vpsidle")           # never the live -L mlsterm
import fakeedge  # noqa: E402
import fakekeylog  # noqa: E402

BOX_PORT, EDGE_PORT, MAC_PORT, CDP_PORT = 8798, 8799, 8800, 9356
IDLE_S = float(os.environ.get("MTS_SOAK_S") or 40)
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

    def __init__(self, sids):
        self.events = []
        self.sock = socket.create_connection(("127.0.0.1", MAC_PORT), timeout=600)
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
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _chromium():
    import glob
    pats = (os.path.expanduser("~/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                               "chrome-headless-shell-mac-*/chrome-headless-shell"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/"
                               "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"))
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return ""


def main():
    workdir = tempfile.mkdtemp(prefix="mts-vpsidle-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = edge = None
    streams = []
    try:
        line = box.stdout.readline()
        try:
            info = json.loads(line)
        except ValueError:
            print("FAIL: the local box did not start (%r)" % line)
            return 1
        ssl._create_default_https_context = ssl._create_unverified_context
        edge = fakeedge.Edge(EDGE_PORT, BOX_PORT, tls=True)

        os.environ["TERMINAL_HOME"] = workdir
        import server
        server.setup.save_config({"setupComplete": True, "home": workdir})
        tm = server._import_manager()
        tm.START_DIR = workdir
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = edge.url
        server.VPS_TOKEN = info["token"]
        httpd = server._make_server(MAC_PORT)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % MAC_PORT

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

        def stream_opens():
            return len(edge.requests("/api/terminal/stream"))

        # ── IDLE ──
        print("\nIDLE (a quiet vps: pane, %.0f s through the edge, TLS, Connection: close)" % IDLE_S)
        quiet = start("Quiet")
        edge.clear()
        st = Stream([quiet])
        streams.append(st)
        wait_for(lambda: st.of("replay"), 10)
        t0 = time.time()
        while time.time() - t0 < IDLE_S:
            time.sleep(1.0)
        check(stream_opens() == 1,
              "the box was asked for the stream once in %.0f s (%d), not every ~6.5 s"
              % (IDLE_S, stream_opens()))
        check(len(st.of("replay")) == 1,
              "and the pane was replayed once (%d replays)" % len(st.of("replay")))
        alive = len(st.of("ping")) + len(st.of("output"))
        check(alive >= max(1, int(IDLE_S // 16) - 1),
              "the box kept the quiet stream alive with its pings or output (%d ping(s), "
              "%d output event(s) in %.0f s)" % (len(st.of("ping")), len(st.of("output")), IDLE_S))
        up = server._vps_open_stream(quiet[4:])
        try:
            sk = getattr(up, "sock", None)
            read_s = getattr(server, "STREAM_READ_S", 45.0)
            check(sk is not None and up.conn.sock is None and sk.gettimeout() == read_s
                  and read_s > getattr(server, "BOX_PING_S", 15.0),
                  "the stream's own socket has the %.0f s read timeout (conn.sock is %s), "
                  "longer than the box's 15 s ping" % (read_s, up and up.conn.sock))

            # ── ABORT ──
            print("\nABORT")
            res = {}

            def reader():
                try:
                    for _ in up:
                        pass
                except Exception as e:
                    res["err"] = e
                res["t"] = time.time()
            th = threading.Thread(target=reader, daemon=True)
            th.start()
            time.sleep(1.0)
            t1 = time.time()
            up.abort()
            th.join(3)
            # Blocked, the reader would sit until the 3 s join gives up; 1 s
            # is "at once" with room for a loaded Mac.
            check("t" in res and res["t"] - t1 < 1.0,
                  "abort() unblocks a stream blocked reading at once (%.2f s)"
                  % ((res.get("t", t1 + 9) - t1)))
        finally:
            if up is not None:
                up.close()
        st.close()

        def pumps(sid):
            return [t for t in threading.enumerate() if t.name == "stream-pump " + sid]
        wait_for(lambda: not pumps(quiet), 5)
        w = Stream([quiet])
        wait_for(lambda: w.of("replay"), 10)
        time.sleep(1.5)                  # well inside the old 6 s request timeout
        check(len(pumps(quiet)) == 1, "a window's relay is running")
        t1 = time.time()
        w.close()
        wait_for(lambda: not pumps(quiet), 8, 0.02)
        gone = time.time() - t1
        check(not pumps(quiet) and gone < 2.0,
              "and is gone %.2f s after the window closes (it used to wait out a 6 s read)"
              % gone)

        # Straight to the box: HTTP/1.0, so every answer is "will close".
        print("\nIDLE, STRAIGHT TO THE BOX (HTTP/1.0), %.0f s" % min(IDLE_S, 20))
        server.VPS_BASE = "http://127.0.0.1:%d" % BOX_PORT
        server._box_pool.clear()
        opened0 = server._box_pool.stats()["opened"]
        d = Stream([quiet])
        streams.append(d)
        wait_for(lambda: d.of("replay"), 10)
        time.sleep(min(IDLE_S, 20))
        check(len(d.of("replay")) == 1,
              "one replay in %.0f s straight from the box (%d)" % (min(IDLE_S, 20), len(d.of("replay"))))
        check(server._box_pool.stats()["opened"] - opened0 <= 2,
              "and no reconnects (%d connections)" % (server._box_pool.stats()["opened"] - opened0))
        d.close()
        server.VPS_BASE = edge.url
        server._box_pool.clear()

        # ── HELD KEYS ──
        print("\nHELD KEYS (a silent 10 s drop: nothing answers, nothing closes)")
        keys = start("Keys")
        ks = Stream([keys])
        streams.append(ks)
        time.sleep(0.8)
        klog = os.path.join(workdir, "keys.log")
        post("/api/terminal/input", {"sid": keys, "data": " ".join(shlex.quote(x) for x in [
            sys.executable, os.path.join(HERE, "fakekeylog.py"), klog]) + "\r"})
        check(wait_for(lambda: "KEYLOG-READY" in screen(keys), 15), "a key logger runs in a box pane")
        time.sleep(0.3)

        def typed(n0):
            return b"".join(b for _, b in fakekeylog.reads(klog)[n0:])
        n0 = len(fakekeylog.reads(klog))
        for ch in "ab":
            post("/api/terminal/input", {"sid": keys, "data": ch})
            time.sleep(0.05)
        wait_for(lambda: typed(n0) == b"ab", 5)
        edge.frozen = True
        t_freeze = time.time()
        for ch in "cdef":
            post("/api/terminal/input", {"sid": keys, "data": ch})
            time.sleep(0.5)
        while time.time() - t_freeze < 10:
            time.sleep(0.1)
        edge.frozen = False
        for ch in "XYZ":
            post("/api/terminal/input", {"sid": keys, "data": ch})
            time.sleep(0.05)
        wait_for(lambda: typed(n0).endswith(b"Z"), 15)
        time.sleep(0.5)
        got = typed(n0)
        check(got == b"abcdefXYZ",
              "every key lands, in order, none missing mid-word (%r; %d requests lost "
              "in the drop)" % (got, edge.lost))
        held = [e for e in ks.of("input-failed") if e.get("held")]
        check(len(held) == 1 and not [e for e in ks.of("input-failed") if not e.get("held")],
              "the window is told once that typing is waiting, and nothing is called lost "
              "(%s)" % ks.of("input-failed"))

        # Held past the limit: the run behind it goes too, never one hidden key.
        saved = server._INPUT_RETRY_S, getattr(server, "_INPUT_HOLD_S", 60.0)
        server._INPUT_RETRY_S, server._INPUT_HOLD_S = 1.5, 3.0
        try:
            q = server._vps_inputs.get(keys)
            wait_for(lambda: q is None or q.idle(), 10)
            n0 = len(fakekeylog.reads(klog))
            e0 = len(ks.of("input-failed"))
            edge.frozen = True
            for ch in "gh":
                post("/api/terminal/input", {"sid": keys, "data": ch})
                time.sleep(0.4)
            wait_for(lambda: [e for e in ks.of("input-failed")[e0:] if not e.get("held")], 10)
            edge.frozen = False
            time.sleep(0.3)
            post("/api/terminal/input", {"sid": keys, "data": "I"})
            wait_for(lambda: b"I" in typed(n0), 10)
            time.sleep(0.4)
            gave = [e for e in ks.of("input-failed")[e0:] if not e.get("held")]
            check(typed(n0) == b"I" and gave and gave[0].get("count") == 2,
                  "held past its limit, the batch and the keys behind it are dropped together "
                  "and reported (%r, %s)" % (typed(n0), gave))
        finally:
            server._INPUT_RETRY_S, server._INPUT_HOLD_S = saved
            edge.frozen = False
        post("/api/terminal/input", {"sid": keys, "data": "\x1d"})

        # ── ANSWERS ──
        print("\nANSWERS (xterm's replies to tmux's attach-time queries)")
        answers = ["\x1b]10;rgb:f2f2/f2f2/f3f3\x1b\\", "\x1b]11;rgb:0b0b/0b0b/0c0c\x1b\\"]
        local = tm.start_session(name="LocalShell")["session"]["id"]
        vshell = start("VpsShell")

        def in_mode(sid):
            if sid.startswith("vps:"):
                r = box_tmux("display", "-p", "-t", "web-" + sid[4:], "#{pane_in_mode}")
            else:
                r = tm._tmux("display", "-p", "-t", tm._sname(sid), "#{pane_in_mode}")
            return r.stdout.strip() == "1"

        def cap(sid):
            if sid.startswith("vps:"):
                return screen(sid)
            return tm._tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout
        for sid in (local, vshell):
            s2 = Stream([sid])
            streams.append(s2)
            time.sleep(0.8)
            post("/api/terminal/input", {"sid": sid, "data": "seq 1 400\r"})
            wait_for(lambda: "400" in cap(sid), 10)
            time.sleep(0.3)
            post("/api/terminal/scroll", {"sid": sid, "lines": -10})
            check(wait_for(lambda: in_mode(sid), 5), "%s: scrolled up (copy-mode)" % sid[:9])
            time.sleep(1.3)              # past MODE_RECHECK_S
            for a in answers:
                post("/api/terminal/input", {"sid": sid, "data": a})
            time.sleep(1.0)
            check(in_mode(sid), "%s: the colour answers a new viewer sends leave it scrolled up"
                  % sid[:9])
            post("/api/terminal/input", {"sid": sid, "data": "echo T\r"})
            check(wait_for(lambda: not in_mode(sid), 5), "%s: typing still takes it live" % sid[:9])

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            sync_playwright = None
            print("  (playwright not installed: the browser half is skipped)")
        if sync_playwright is not None:
            print("\nANSWERS, REAL BROWSER: a second window opens on a scrolled-up shell")
            profile = tempfile.mkdtemp(prefix="mts-vpsidle-profile-")
            try:
                with sync_playwright() as pw:
                    ctx = pw.chromium.launch_persistent_context(
                        profile, headless=True, executable_path=_chromium() or None,
                        args=["--remote-debugging-port=%d" % CDP_PORT],
                        viewport={"width": 1000, "height": 700})
                    errors = []
                    posted = []

                    def page_for(sid):
                        pg = ctx.new_page()
                        pg.on("pageerror", lambda e: errors.append(str(e)))
                        pg.on("request", lambda r: posted.append(r.post_data or "")
                              if r.url.endswith("/api/terminal/input") else None)
                        pg.goto(base + "/?solo=" + sid, wait_until="domcontentloaded")
                        pg.wait_for_function("sid => window.__mtsHasPane && window.__mtsHasPane(sid)",
                                             arg=sid, timeout=20000)
                        pg.wait_for_selector(".xterm-screen", timeout=20000)
                        pg.wait_for_timeout(1000)
                        return pg
                    for sid in (local, vshell):
                        a = page_for(sid)
                        b = a.locator(".xterm-screen").first.bounding_box()
                        a.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
                        for _ in range(3):
                            a.mouse.wheel(0, -120)
                            a.wait_for_timeout(80)
                        check(wait_for(lambda: in_mode(sid), 5),
                              "%s: window A scrolled the shell up" % sid[:9])
                        time.sleep(1.5)
                        del posted[:]
                        second = page_for(sid)
                        second.wait_for_timeout(1500)
                        osc = [p for p in posted if "\\u001b]1" in p or "\x1b]1" in p]
                        check(in_mode(sid),
                              "%s: window B opened, and A's view is still scrolled up "
                              "(B sent %d colour answer(s))" % (sid[:9], len(osc)))
                        second.close()
                        a.close()
                    check(not errors, "no page errors%s" % (" - " + errors[0] if errors else ""))
                    ctx.close()
            finally:
                shutil.rmtree(profile, ignore_errors=True)

        # ── HINT ──
        print("\nHINT")
        edge.down()
        server._box_pool.clear()
        r = post("/api/terminal/scroll", {"sid": vshell, "lines": -3})
        check(not r.get("ok") and "Errno" not in r.get("error", "")
              and "could not be reached" in r.get("error", ""),
              "a scroll that cannot reach the box says so in words (%r)" % r.get("error"))
        edge.up()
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
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
