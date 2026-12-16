#!/usr/bin/env python3
"""Real end-to-end test for the sidebar you can size or hide.

A real server, a real tmux on its own socket, a real shell and a real browser
dragging the real page's sidebar edge. What it proves:

  dragging the edge makes the session list wider or narrower, inside its
  limits (200 px up to half the window), and the terminal gets the columns,
  dragging it past the narrow end (or double-clicking the edge) hides the list,
  the header button and Cmd-\\ bring it back at the width it had,
  the width and the hidden state survive a reload,
  Focus mode keeps its own rule, and a pop-out window has neither the edge
  nor the button.

The socket is a scratch one (MTS_TMUX_SOCKET), never the sessions you work in.

Run: python3 test_sidebar_resize.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("sidebar")          # never the live -L mlsterm

passed = failed = 0


def _chromium():
    """Whatever Chromium is already installed, newest first; "" to let Playwright choose."""
    import glob
    pats = (os.path.expanduser("~/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                               "chrome-headless-shell-mac-*/chrome-headless-shell"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/"
                               "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"),
            os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/"
                               "chrome-headless-shell-linux*/chrome-headless-shell"))
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return ""


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed - skipping (pip3 install playwright)")
        return 0

    workdir = tempfile.mkdtemp(prefix="mts-sidebartest-")
    os.environ["MTS_CONFIG"] = os.path.join(workdir, "mts-config.json")
    os.environ["TERMINAL_HOME"] = workdir

    import server
    server.setup.save_config({"setupComplete": True, "home": workdir})
    tm = server._import_manager()
    tm.START_DIR = workdir
    if not tm._tmux_available():
        print("FAIL: tmux not available")
        return 1
    if tm.TMUX_SOCKET != SOCKET:
        print(f"FAIL: refusing to run against the real socket ({tm.TMUX_SOCKET})")
        return 1

    httpd = server._make_server(0)
    host, port = httpd.server_address
    base = f"http://{host}:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, obj):
        req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def tmux(*args):
        import subprocess
        return subprocess.run([tm.TMUX_BIN, "-L", SOCKET, *args],
                              capture_output=True, text=True, timeout=10)

    try:
        r = post("/api/terminal/start", {"name": "Alpha", "autostart": False})
        if not r.get("ok"):
            print(f"FAIL: could not start a session: {r}")
            return 1
        sid = r["session"]["id"]
        time.sleep(1.0)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_chromium() or None)
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_function("() => document.querySelectorAll('.sess').length >= 1",
                                   timeout=30000)
            page.click(".sess")
            page.wait_for_function("() => window.__mtsActive() && window.__mtsCols(window.__mtsActive()) > 0",
                                   timeout=15000)
            check(not errors, f"the page runs clean{' - ' + errors[0] if errors else ''}")

            def side_w():
                return page.evaluate("() => document.querySelector('.sidebar').getBoundingClientRect().width")

            def shown(sel):
                return page.eval_on_selector(sel, "e => getComputedStyle(e).display") != "none"

            def cols():
                page.wait_for_timeout(250)
                return page.evaluate("() => window.__mtsCols(window.__mtsActive())")

            def grip_x():
                b = page.eval_on_selector("#sideGrip", "e => { const r = e.getBoundingClientRect();"
                                                       " return [r.x + r.width / 2, r.y + r.height / 2]; }")
                return b

            def drag_to(x):
                gx, gy = grip_x()
                page.mouse.move(gx, gy)
                page.mouse.down()
                page.mouse.move((gx + x) / 2, gy)
                page.mouse.move(x, gy)
                page.mouse.up()

            print("\nDRAG THE EDGE")
            check(abs(side_w() - 236) < 1, "the list starts at its usual width")
            check(shown("#sideGrip") and shown("#btnSide"), "with an edge to drag and a hide button")
            start_cols = cols()
            drag_to(400)
            wide = side_w()
            check(abs(wide - 400) <= 4, f"dragging the edge right makes it wider ({wide:.0f}px)")
            check(cols() < start_cols, "and the terminal gives up the columns")
            drag_to(300)
            check(abs(side_w() - 300) <= 4, f"dragging it left makes it narrower ({side_w():.0f}px)")
            drag_to(170)
            check(abs(side_w() - 200) < 1, "it stops at 200 px rather than squeezing the buttons")
            check(shown(".sidebar"), "and short of the fold point it stays open")
            drag_to(1300)
            check(abs(side_w() - 700) < 1, "it never grows past half the window")
            drag_to(320)
            check(page.evaluate("() => localStorage.getItem('mts.sideW')") is not None,
                  "the width is saved when you let go")

            print("\nFOLD IT AWAY")
            open_cols = cols()
            drag_to(40)
            check(not shown(".sidebar"), "dragging past the narrow end hides the list")
            check(not shown("#sideGrip"), "and its edge with it")
            check(abs(page.evaluate("() => document.querySelector('.term-wrap').getBoundingClientRect().width")
                      - 1400) < 1, "the terminal takes the whole window")
            check(cols() > open_cols, "and gets the columns")
            check(page.evaluate("() => window.__mtsSide().hidden") is True, "the page says it is hidden")

            print("\nAND BACK")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => document.querySelectorAll('.sess').length >= 1", timeout=30000)
            check(not shown(".sidebar"), "it is still hidden after a reload")
            check(page.eval_on_selector("#btnSide", "e => e.classList.contains('on')"),
                  "and the header button says so")
            page.click("#btnSide")
            check(shown(".sidebar"), "the header button brings it back")
            check(abs(side_w() - 320) <= 4, f"at the width it had before ({side_w():.0f}px)")
            page.mouse.click(900, 400)          # into the terminal, where the shortcut must work
            page.keyboard.press("Control+Backslash")
            check(not shown(".sidebar"), "Cmd-\\ hides it")
            page.keyboard.press("Control+Backslash")
            check(shown(".sidebar"), "and shows it again")
            gx, gy = grip_x()
            page.mouse.dblclick(gx, gy)
            check(not shown(".sidebar"), "double-clicking the edge hides it too")
            page.click("#btnSide")

            print("\nFOCUS MODE KEEPS ITS OWN RULE")
            page.click("#btnFocus")
            check(not shown(".sidebar"), "Focus still hides the list")
            check(not shown("#btnSide") and shown("#btnRail"),
                  "the header button gives way to Focus's own rail button")
            page.click("#btnRail")
            check(shown(".sidebar"), "and the rail button still shows the list")
            page.click("#btnRail")
            page.click("#btnFocus")
            check(shown(".sidebar") and shown("#btnSide"), "leaving Focus puts both back")

            print("\nA POP-OUT WINDOW")
            solo = browser.new_page(viewport={"width": 900, "height": 600})
            solo.goto(base + "/?solo=" + sid, wait_until="domcontentloaded")
            solo.wait_for_timeout(1500)
            check(solo.eval_on_selector("#sideGrip", "e => getComputedStyle(e).display") == "none"
                  and solo.eval_on_selector("#btnSide", "e => getComputedStyle(e).display") == "none",
                  "has neither the edge nor the button")
            solo.close()

            check(not errors, f"still clean{' - ' + errors[0] if errors else ''}")
            browser.close()
    finally:
        tmux("kill-server")
        shutil.rmtree(workdir, ignore_errors=True)

    print(f"\n{'All ' + str(passed) + ' checks passed.' if not failed else str(failed) + ' FAILED, ' + str(passed) + ' passed.'}")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
