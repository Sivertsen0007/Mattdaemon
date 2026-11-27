#!/usr/bin/env python3
"""VPS panes through the Mac engine's proxy: scroll and replay modes.

Runs the box server.py locally as "the box" (box/tests/box_serve.py: its own
tmux socket, mouse off as on the real box) on :8755, and the Mac engine
in-process on :8753 pointed at it. Then, for a vps: pane running a fullscreen
app (fakefullscreen.py: alternate screen + mouse, like Claude Code):

  - after the box's replay ring has wrapped, a fresh stream THROUGH THE MAC
    still starts with the alternate screen and mouse modes (the box replay's
    preamble survives the relay), so a reconnected window gets its modes back;
  - the wheel, sent to the Mac's /api/terminal/scroll, is forwarded to the
    box's /scroll and reaches the app as wheel reports;
  - against an OLD box (one whose /scroll answers 404) the Mac falls back to
    wheel reports through /input only for a pane whose relayed modes show an
    app that owns the mouse; for a plain shell it answers a failure, never
    "ok" for reports that would go nowhere.

Run: python3 test_scroll_vps.py
"""
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("scrollvps")        # never the live -L mlsterm

MAC_PORT = 8753
BOX_PORT = 8755
FAKE = os.path.join(HERE, "fakefullscreen.py")
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def wait_for(fn, timeout=8.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def main():
    workdir = tempfile.mkdtemp(prefix="mts-scrollvps-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = None
    try:
        line = box.stdout.readline()
        try:
            info = json.loads(line)
        except ValueError:
            print("FAIL: the local box did not start (%r)" % line)
            return 1

        os.environ["TERMINAL_HOME"] = workdir
        import server
        server.setup.save_config({"setupComplete": True, "home": workdir})
        tm = server._import_manager()
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = "http://127.0.0.1:%d" % BOX_PORT
        server.VPS_TOKEN = info["token"]
        httpd = server._make_server(MAC_PORT)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % MAC_PORT

        def post(path, obj):
            req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read())

        def box_tmux(*args):
            return subprocess.run(["tmux", "-L", info["socket"], *args],
                                  capture_output=True, text=True, timeout=10)

        def replay_via_mac(sid):
            """Open a stream through the Mac (a reconnect) and return the replay."""
            req = urllib.request.Request(base + "/api/terminal/stream?sid=" + sid)
            with urllib.request.urlopen(req, timeout=15) as r:
                for raw in r:
                    s = raw.decode("utf-8", "replace").strip()
                    if not s.startswith("data: "):
                        continue
                    ev = json.loads(s[6:])
                    if ev.get("type") == "replay":
                        return base64.b64decode(ev["data"])
            return b""

        def received(log):
            with open(log, "rb") as fh:
                return fh.read()

        r = post("/api/terminal/start", {"host": "vps", "name": "BoxApp", "autostart": False})
        app = r["session"]["id"]
        r = post("/api/terminal/start", {"host": "vps", "name": "BoxShell", "autostart": False})
        shell = r["session"]["id"]
        check(app.startswith("vps:") and shell.startswith("vps:"), "two vps: sessions on the local box")
        real = app[4:]
        log = os.path.join(workdir, "app.log")
        open(log, "wb").close()
        replay_via_mac(app)                      # gets the box a view
        cmd = " ".join(shlex.quote(x) for x in [sys.executable, FAKE, log, "--flood", "8000"])
        post("/api/terminal/input", {"sid": app, "data": cmd + "\r"})
        check(wait_for(lambda: "READY" in box_tmux("capture-pane", "-p", "-t", "web-" + real).stdout, 15),
              "the fullscreen app runs on the box")
        for _ in range(80):                      # repaint until the box ring wraps
            post("/api/terminal/input", {"sid": app, "data": "F"})
            time.sleep(0.05)
        time.sleep(0.5)

        print("\nRECONNECT THROUGH THE MAC PROXY")
        data = replay_via_mac(app)
        head = data[:120]
        check(len(data) > 20000 and data.count(b"\x1b[?1049h") == 1,
              "the box ring has wrapped: its own ESC[?1049h is gone, only the preamble's is left")
        check(head.startswith(b"\x1b[?1049h"), "the relayed replay starts on the alternate screen")
        check(all((b"\x1b[?%dh" % m) in head for m in (1000, 1002, 1003, 1006)),
              "with the app's mouse modes (%r)" % head[:60])

        print("\nTHE WHEEL ON A VPS PANE")
        r = post("/api/terminal/scroll", {"sid": app, "lines": -4, "col": 9, "row": 4})
        check(r.get("ok") and r.get("route") == "app-mouse",
              "Mac /scroll is forwarded to the box, which routes it to the app (%s)" % r)
        check(wait_for(lambda: received(log).count(b"\x1b[<64;9;4M") == 4),
              "and the app on the box receives 4 wheel reports")
        replay_via_mac(shell)
        post("/api/terminal/input", {"sid": shell, "data": "seq 1 300\r"})
        time.sleep(0.6)
        r = post("/api/terminal/scroll", {"sid": shell, "lines": -5})
        check(r.get("ok") and r.get("route") == "history" and r.get("copyMode"),
              "a box shell scrolls its tmux history (%s)" % r)
        post("/api/terminal/input", {"sid": shell, "data": "echo BACK\r"})
        # The Mac acks vps: typing at once and forwards it in order, so wait for it.
        inmode = wait_for(lambda: box_tmux("display", "-p", "-t", "web-" + shell[4:],
                                           "#{pane_in_mode}").stdout.strip() == "0", 5)
        check(inmode, "and typing through the Mac leaves copy-mode on the box")

        print("\nAN OLD BOX WITHOUT /api/terminal/scroll")
        real_post = server._vps_post

        def old_box(path, body, timeout=None):
            if path == "/api/terminal/scroll":
                return {"ok": False, "error": "vps http 404"}
            return real_post(path, body, timeout=timeout)
        server._vps_post = old_box
        server._vps_scroll_missing["since"] = 0.0
        try:
            before = received(log).count(b"\x1b[<64;")
            r = post("/api/terminal/scroll", {"sid": app, "lines": -3})
            check(r.get("ok") and "old box" in str(r.get("via")),
                  "a fullscreen pane falls back to wheel reports through /input (%s)" % r)
            check(wait_for(lambda: received(log).count(b"\x1b[<64;") == before + 3),
                  "and they reach the app")
            r = post("/api/terminal/scroll", {"sid": shell, "lines": -3})
            check(r.get("ok") is False and "too old" in str(r.get("error")),
                  "a plain shell gets a failure, not a false ok (%s)" % r.get("error"))
        finally:
            server._vps_post = real_post
        post("/api/terminal/input", {"sid": app, "data": "Q"})
    finally:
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
