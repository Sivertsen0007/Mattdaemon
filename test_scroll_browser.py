#!/usr/bin/env python3
"""Real wheel events in a real browser, through the real engine, into tmux.

The scroll bug that mattered most only shows end to end: a fullscreen app
(Claude Code in fullscreen mode: alternate screen, mouse on, no tmux history)
scrolls fine on the first attach, and after any reconnect - once the 32 KB
replay ring has wrapped past the tmux client's ESC[?1049h - the wheel stopped
reaching it and drove an empty copy-mode instead. This drives headless
Chromium against `?solo=<sid>` (the pop-out path, which shares the pane code
with the grid and Focus mode) and checks, at the app itself, what arrives:

  - the wheel reaches the fullscreen app as wheel reports, several per notch;
  - after the ring has wrapped AND the page has reconnected, xterm is back on
    the alternate screen with mouse reporting, and the wheel still arrives;
  - on a plain shell the wheel scrolls tmux's history, and typing then reaches
    the shell rather than vanishing into copy-mode;
  - a scroll the engine refuses shows a hint instead of failing silently.

Own tmux (testenv), engine on :8753, Chromium with its own profile and
debugging port 9340.

Run: python3 test_scroll_browser.py
"""
import json
import os
import shlex
import shutil
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("scrollbrowser")    # never the live -L mlsterm

PORT = 8753
CDP_PORT = 9340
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


def wait_for(fn, timeout=8.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip3 install playwright)")
        return 0

    workdir = tempfile.mkdtemp(prefix="mts-scrollbrowser-")
    os.environ["TERMINAL_HOME"] = workdir
    import server
    server.setup.save_config({"setupComplete": True, "home": workdir})
    tm = server._import_manager()
    tm.START_DIR = workdir
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    if tm.TMUX_SOCKET != SOCKET:
        print("FAIL: refusing to run against the real socket (%s)" % tm.TMUX_SOCKET)
        return 1

    httpd = server._make_server(PORT)
    base = "http://127.0.0.1:%d" % PORT
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, obj):
        req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def capture(sid):
        return tm._tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout

    def received(log):
        with open(log, "rb") as fh:
            return fh.read()

    profile = tempfile.mkdtemp(prefix="mts-scrollbrowser-profile-")
    try:
        r = post("/api/terminal/start", {"name": "Fullscreen", "autostart": False})
        app = r["session"]["id"]
        r = post("/api/terminal/start", {"name": "Shell", "autostart": False})
        shell = r["session"]["id"]
        log = os.path.join(workdir, "app.log")
        open(log, "wb").close()
        time.sleep(0.8)

        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                profile, headless=True, executable_path=_chromium() or None,
                args=["--remote-debugging-port=%d" % CDP_PORT],
                viewport={"width": 1100, "height": 760})
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            answers = []

            def on_response(resp):
                if resp.url.endswith("/api/terminal/scroll"):
                    try:
                        answers.append(resp.json())
                    except Exception:
                        answers.append({"ok": None})
            page.on("response", on_response)

            def open_solo(sid):
                page.goto(base + "/?solo=" + sid, wait_until="domcontentloaded")
                page.wait_for_function("sid => window.__mtsHasPane && window.__mtsHasPane(sid)",
                                       arg=sid, timeout=20000)
                page.wait_for_selector(".xterm-screen", timeout=20000)
                page.wait_for_timeout(800)

            def wheel(notches, dy=-120):
                box = page.locator(".xterm-screen").first.bounding_box()
                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                for _ in range(notches):
                    page.mouse.wheel(0, dy)
                    page.wait_for_timeout(60)
                page.wait_for_timeout(400)

            print("\nFULLSCREEN APP, FIRST ATTACH")
            open_solo(app)
            cmd = " ".join(shlex.quote(x) for x in
                           [sys.executable, FAKE, log, "--flood", "8000"])
            post("/api/terminal/input", {"sid": app, "data": cmd + "\r"})
            check(wait_for(lambda: "READY" in capture(app), 15), "the fake fullscreen app is up")
            page.wait_for_timeout(500)
            wheel(3)
            ups = received(log).count(b"\x1b[<64;")
            check(ups >= 9, "3 wheel notches reach the app as %d wheel-up reports (3+ per notch)" % ups)
            check(any(a.get("route") == "app-mouse" for a in answers),
                  "the engine routed them to the app (%s)" % (answers[-1:] or "-"))
            check(tm.pane_state(app)["in_mode"] is False, "and tmux stayed out of copy-mode")
            ups0 = received(log).count(b"\x1b[<64;")
            wheel(1, dy=-4)                 # a Mac mouse click can be this small
            check(received(log).count(b"\x1b[<64;") - ups0 == 2,
                  "a lone tiny wheel event still sends two reports (Claude Code spends "
                  "the first at the live bottom on leaving follow mode)")
            ups0 = received(log).count(b"\x1b[<64;")
            box = page.locator(".xterm-screen").first.bounding_box()
            page.mouse.move(box["x"] + 50, box["y"] + 50)
            page.wait_for_timeout(400)
            for _ in range(25):             # a slow, continuous trackpad drag
                page.mouse.wheel(0, -2)
                page.wait_for_timeout(40)
            page.wait_for_timeout(500)
            row_h = page.evaluate("() => { const s = document.querySelector('.xterm-screen');"
                                  " const n = document.querySelector('.xterm-rows').children.length;"
                                  " return s.getBoundingClientRect().height / Math.max(1, n); }")
            slow = received(log).count(b"\x1b[<64;") - ups0
            expect = 50.0 / row_h          # what 50 px of finger travel is in lines
            check(1 <= slow <= int(expect) + 2,
                  "a slow continuous drag moves with the fingers (%d lines for 50 px, "
                  "about %.1f), no per-event bump" % (slow, expect))

            print("\nAFTER THE RING WRAPS AND THE PAGE RECONNECTS")
            view = tm.views.get(app)

            def ring():
                with view.scrollback_lock:
                    return bytes(view.scrollback)
            end = time.time() + 30
            while b"\x1b[?1049h" in ring() and time.time() < end:
                post("/api/terminal/input", {"sid": app, "data": "F"})
                time.sleep(0.05)
            time.sleep(0.4)
            check(b"\x1b[?1049h" not in ring(),
                  "the replay ring no longer holds the client's ESC[?1049h")
            open_solo(app)                      # a fresh stream: the reconnect
            modes = page.evaluate("sid => window.__mtsTermModes(sid)", app)
            check(modes and modes["buffer"] == "alternate",
                  "xterm is back on the alternate screen (%s)" % modes)
            check(modes and modes["mouse"] not in ("", "none"),
                  "and reports the mouse again (%s)" % (modes and modes["mouse"]))
            before = received(log).count(b"\x1b[<64;")
            answers.clear()
            wheel(3)
            after = received(log).count(b"\x1b[<64;")
            check(after - before >= 9,
                  "after the forced reconnect the wheel still reaches the app (%d reports)"
                  % (after - before))
            check(tm.pane_state(app)["in_mode"] is False, "still no copy-mode over it")
            downs0 = received(log).count(b"\x1b[<65;")
            wheel(2, dy=120)
            check(received(log).count(b"\x1b[<65;") - downs0 >= 6, "and wheel down works too")
            post("/api/terminal/input", {"sid": app, "data": "Q"})

            print("\nPLAIN SHELL: TMUX HISTORY, THEN TYPING")
            post("/api/terminal/input", {"sid": shell, "data": "seq 1 400\r"})
            wait_for(lambda: "400" in capture(shell), 8)
            open_solo(shell)
            wheel(3)
            check(wait_for(lambda: tm.pane_state(shell)["in_mode"], 3),
                  "the wheel scrolls the shell's history (copy-mode)")
            page.locator(".xterm-helper-textarea").first.focus()
            page.keyboard.type("echo TYPED-IN-BROWSER")
            page.keyboard.press("Enter")
            check(wait_for(lambda: "TYPED-IN-BROWSER" in capture(shell)
                           and not tm.pane_state(shell)["in_mode"], 6),
                  "typing while scrolled up reaches the shell and goes live")

            print("\nA REFUSED SCROLL IS NOT SILENT")
            page.route("**/api/terminal/scroll", lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"ok": False, "error": "test refusal"})))
            wheel(1)
            hint = page.evaluate("() => { const e = document.querySelector('.scroll-hint');"
                                 " return e ? [e.textContent, getComputedStyle(e).opacity] : null; }")
            check(hint and "test refusal" in hint[0] and float(hint[1]) > 0,
                  "a small hint says so (%s)" % (hint and hint[0]))
            page.unroute("**/api/terminal/scroll")
            check(not errors, "no page errors%s" % (" - " + errors[0] if errors else ""))
            ctx.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        tm._tmux("kill-server")
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(profile, ignore_errors=True)

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
