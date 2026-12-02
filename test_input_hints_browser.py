#!/usr/bin/env python3
"""The pane's input hints in a real page, for a vps: session behind a stall.

Headless Chromium against `?solo=<sid>` on a Mac engine (in-process) whose box
is the local box server (box/tests/box_serve.py) behind fakeedge.py (TLS, an
80 ms round trip), with a key logger in the box pane. The edge holds every
/input-batch, the way a stalled tunnel does. It proves (r5 R5-1, R5-2, R5-6):

  - the "your typing is waiting" hint stays up for as long as the typing is
    held, not 2.5 s, and comes back after a notice shown over it;
  - a Ctrl-C "discarded" notice is shown even right after another hint (the
    4 s throttle used to swallow it);
  - keys typed at machine speed behind the stall are counted as keys in that
    notice ("5 queued keys"), never as a paste;
  - when the held typing is finally sent, the hint goes, and the app reads the
    held key and then the Ctrl-C.

Ports: MTS_HINT_PORTS (default "8858 8859 8860 9368": box, edge, Mac, CDP).

Run: python3 test_input_hints_browser.py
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
SOCKET = testenv.isolate("inputhints")        # never the live -L mlsterm
import fakeedge  # noqa: E402
import fakekeylog  # noqa: E402

BOX_PORT, EDGE_PORT, MAC_PORT, CDP_PORT = [int(p) for p in os.environ.get(
    "MTS_HINT_PORTS", "8858 8859 8860 9368").split()]
BATCH = "/api/terminal/input-batch"
HELD = "your typing is waiting"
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

    workdir = tempfile.mkdtemp(prefix="mts-hints-")
    profile = tempfile.mkdtemp(prefix="mts-hints-profile-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT), "--no-lifeboat"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
    httpd = edge = None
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
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = edge.url
        server.VPS_TOKEN = info["token"]
        server._INPUT_RETRY_S = 3.0          # "held" after ~3 s, not 6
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

        sid = post("/api/terminal/start", {"host": "vps", "name": "Hints",
                                           "autostart": False})["session"]["id"]
        klog = os.path.join(workdir, "keys.log")
        time.sleep(0.8)
        post("/api/terminal/input", {"sid": sid, "data": " ".join(shlex.quote(x) for x in [
            sys.executable, os.path.join(HERE, "fakekeylog.py"), klog]) + "\r"})
        if not wait_for(lambda: "KEYLOG-READY" in box_screen(sid), 15):
            print("FAIL: the key logger did not start in the box pane")
            return 1

        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                profile, headless=True, executable_path=_chromium() or None,
                args=["--remote-debugging-port=%d" % CDP_PORT],
                viewport={"width": 1100, "height": 760})
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/?solo=" + sid, wait_until="domcontentloaded")
            page.wait_for_function("sid => window.__mtsHasPane && window.__mtsHasPane(sid)",
                                   arg=sid, timeout=20000)
            page.wait_for_selector(".xterm-screen", timeout=20000)
            page.wait_for_timeout(1200)
            page.locator(".xterm-helper-textarea").first.focus()
            page.wait_for_timeout(300)

            def hint():
                """The pane hint's text while it is up, else None."""
                return page.evaluate(
                    "() => { const e = document.querySelector('.scroll-hint');"
                    " return e && e.style.opacity === '1' ? e.textContent : null; }")

            print("\nCTRL-C RIGHT AFTER THE SLOW HINT: SHOWN, IN KEYS (R5-1, R5-6)")
            n0 = len(fakekeylog.reads(klog))
            edge.hold[BATCH] = 60.0
            page.keyboard.type("x")
            shown = wait_for(lambda: (hint() or "") if HELD in (hint() or "") else None, 12)
            check(bool(shown), "the slow hint shows (%r)" % shown)
            # Within the old 4 s throttle: what a user does when it hangs.
            page.keyboard.type("bcdef", delay=0)
            page.keyboard.press("Control+C")
            disc = wait_for(lambda: (hint() or "") if "discarded" in (hint() or "") else None, 3)
            check(bool(disc), "the Ctrl-C notice is shown, not swallowed (%r)" % disc)
            check(disc == "5 queued keys were discarded by Ctrl-C",
                  "machine-speed typing counts as 5 keys, no paste (%r)" % disc)

            print("\nTHE HELD HINT STAYS WHILE THE TYPING IS HELD (R5-2)")
            back = wait_for(lambda: HELD in (hint() or ""), 9)
            check(back, "it comes back once the notice has had its time (%r)" % hint())
            page.wait_for_timeout(4500)
            check(HELD in (hint() or ""),
                  "4.5 s later it is still up, the typing still held (%r)" % hint())

            print("\nSENT AT LAST: THE HINT GOES")
            edge.hold.pop(BATCH, None)
            got = wait_for(lambda: b"\x03" in b"".join(
                b for _, b in fakekeylog.reads(klog)[n0:]), 15)
            rd = [b for _, b in fakekeylog.reads(klog)[n0:]]
            check(got and rd == [b"x", b"\x03"],
                  "the app reads the held key, then the Ctrl-C (%r)" % rd)
            gone = wait_for(lambda: hint() is None, 5)
            check(gone, "and the slow hint is gone (%r)" % hint())
            check(not errors, "no page errors (%s)" % errors[:3])
            ctx.close()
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
        shutil.rmtree(profile, ignore_errors=True)

    print("\n%d checks passed, %d failed" % (passed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
