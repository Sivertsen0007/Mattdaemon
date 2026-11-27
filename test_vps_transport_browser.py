#!/usr/bin/env python3
"""The vps: transport in a real page: typing, a failed key, a slow wheel drag.

Headless Chromium against `?solo=<sid>` on a Mac engine (in-process, :8780)
whose box is the local box server (box/tests/box_serve.py, :8778) behind
fakeedge.py (:8779: TLS and an 80 ms round trip, like the tunnel). Checked at
the app itself:

  - "hello world" typed in the page 35 ms apart reaches a key logger on the box
    as 11 separate reads (typed keys), not as a few multi-character pastes;
  - with the box gone, a typed key shows a small "did not reach" hint in the
    pane instead of vanishing;
  - a slow trackpad drag (small events more than 300 ms apart) moves with the
    fingers, not a line per event; a mouse's big clicks keep their minimum.

Own tmux (testenv + the box harness), Chromium with its own profile and
debugging port 8781.

Run: python3 test_vps_transport_browser.py
"""
import json
import os
import shlex
import shutil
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
SOCKET = testenv.isolate("vpstransportbrowser")   # never the live -L mlsterm
import fakeedge  # noqa: E402
import fakekeylog  # noqa: E402

BOX_PORT, EDGE_PORT, MAC_PORT, CDP_PORT = 8778, 8779, 8780, 8781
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
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip3 install playwright)")
        return 0

    workdir = tempfile.mkdtemp(prefix="mts-vpstb-")
    profile = tempfile.mkdtemp(prefix="mts-vpstb-profile-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = None
    edge = None
    try:
        info = json.loads(box.stdout.readline() or "{}")
        if not info.get("token"):
            print("FAIL: the local box did not start")
            return 1
        ssl._create_default_https_context = ssl._create_unverified_context
        edge = fakeedge.Edge(EDGE_PORT, BOX_PORT, rtt=0.080, connect_cost=0.150, tls=True)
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

        def post(path, obj):
            req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())

        def box_screen(sid):
            return subprocess.run(["tmux", "-L", info["socket"], "capture-pane", "-p", "-t",
                                   "web-" + sid[4:]], capture_output=True, text=True,
                                  timeout=10).stdout

        keys = post("/api/terminal/start", {"host": "vps", "name": "Keys",
                                            "autostart": False})["session"]["id"]
        local = post("/api/terminal/start", {"name": "Local", "autostart": False})["session"]["id"]
        klog = os.path.join(workdir, "keys.log")
        alog = os.path.join(workdir, "app.log")
        open(alog, "wb").close()
        time.sleep(0.8)

        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                profile, headless=True, executable_path=_chromium() or None,
                args=["--remote-debugging-port=%d" % CDP_PORT],
                viewport={"width": 1100, "height": 760})
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def open_solo(sid):
                page.goto(base + "/?solo=" + sid, wait_until="domcontentloaded")
                page.wait_for_function("sid => window.__mtsHasPane && window.__mtsHasPane(sid)",
                                       arg=sid, timeout=20000)
                page.wait_for_selector(".xterm-screen", timeout=20000)
                page.wait_for_timeout(1000)

            print("\nTYPING IN THE PAGE (80 ms round trip to the box)")
            open_solo(keys)
            post("/api/terminal/input", {"sid": keys, "data": " ".join(shlex.quote(x) for x in [
                sys.executable, os.path.join(HERE, "fakekeylog.py"), klog]) + "\r"})
            check(wait_for(lambda: "KEYLOG-READY" in box_screen(keys), 15),
                  "a key logger runs in the box pane")
            page.locator(".xterm-helper-textarea").first.focus()
            page.wait_for_timeout(300)
            n0 = len(fakekeylog.reads(klog))
            page.keyboard.type("hello world", delay=35)
            wait_for(lambda: sum(len(b) for _, b in fakekeylog.reads(klog)[n0:]) >= 11, 10)
            chunks = [b.decode("utf-8", "replace") for _, b in fakekeylog.reads(klog)[n0:]]
            check(chunks == list("hello world"),
                  "\"hello world\" typed 35 ms apart arrives as 11 typed keys (%s)" % chunks)

            print("\nA KEY THAT DOES NOT ARRIVE IS NOT SILENT")
            edge.down()
            page.keyboard.type("z")
            hint = wait_for(lambda: page.evaluate(
                "() => { const e = document.querySelector('.scroll-hint');"
                " return e && getComputedStyle(e).opacity > 0 ? e.textContent : null; }"), 12)
            check(bool(hint) and "did not reach" in hint,
                  "with the box gone a small hint says so (%s)" % hint)
            edge.up()

            print("\nA SLOW WHEEL DRAG ON A FULLSCREEN APP")
            open_solo(local)
            post("/api/terminal/input", {"sid": local, "data": " ".join(shlex.quote(x) for x in [
                sys.executable, os.path.join(HERE, "fakefullscreen.py"), alog]) + "\r"})
            check(wait_for(lambda: "READY" in tm._tmux("capture-pane", "-p", "-t",
                                                       tm._sname(local)).stdout, 15),
                  "a fullscreen app runs in a local pane")
            page.wait_for_timeout(500)

            def ups():
                with open(alog, "rb") as fh:
                    return fh.read().count(b"\x1b[<64;")
            scr = page.locator(".xterm-screen").first.bounding_box()
            page.mouse.move(scr["x"] + scr["width"] / 2, scr["y"] + scr["height"] / 2)
            page.wait_for_timeout(1500)
            u0 = ups()
            for _ in range(8):                  # 8 small events, 350 ms apart
                page.mouse.wheel(0, -2)
                page.wait_for_timeout(350)
            page.wait_for_timeout(600)
            slow = ups() - u0
            check(1 <= slow <= 4,
                  "8 small events 350 ms apart move %d line(s), not one per event" % slow)
            page.wait_for_timeout(1500)
            u0 = ups()
            for _ in range(3):                  # a mouse's clicks, 400 ms apart
                page.mouse.wheel(0, -120)
                page.wait_for_timeout(400)
            page.wait_for_timeout(600)
            clicks = ups() - u0
            check(clicks >= 9, "3 big clicks 400 ms apart still move 3+ lines each (%d)" % clicks)
            post("/api/terminal/input", {"sid": local, "data": "Q"})
            check(not errors, "no page errors%s" % (" - " + errors[0] if errors else ""))
            ctx.close()
    finally:
        if edge:
            edge.close()
        if httpd:
            httpd.shutdown()
            httpd.server_close()
        try:
            box.stdin.close()
            box.wait(timeout=15)
        except Exception:
            box.kill()
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(profile, ignore_errors=True)

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
