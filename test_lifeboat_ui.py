#!/usr/bin/env python3
"""The lifeboat bar and the sidebar across box reboots, in a real browser.

The real server and page; the box is faked inside the server process (its
snapshot, its lifeboat GET and its restore POST), so a box reboot is a state
change, not a real one. It proves:

  after a box reboot, while the box answers again but its own lifeboat has
  not looked yet, a vps: session's folder and place in the list are kept
  (they used to be wiped by the very next poll),
  once the box's lifeboat lists it, the bar offers it,
  a session restored once is offered AGAIN when the box reboots a second
  time under it, without a page reload (it used to stay hidden for the life
  of the page, and its folder was wiped),
  a restore the box refuses keeps the row in the bar instead of hiding it.

Run: python3 test_lifeboat_ui.py
"""
import os
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_focus import _chromium  # noqa: E402

import testenv  # noqa: E402
SOCKET = testenv.isolate("lbui")

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


class FakeBox:
    def __init__(self):
        self.online = True
        self.sessions = [{"id": "b1", "name": "Box One", "alive": True, "worktree": ""}]
        self.lifeboat = {"ok": True, "local": [], "ready": True}
        self.restore_answer = None          # None = restore works
        self.stop = False
        self.boot = "b1"


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed - skipping (pip3 install playwright)")
        return 0

    work = tempfile.mkdtemp(prefix="mts-lbui-")
    os.environ["TERMINAL_HOME"] = work
    import server
    server.setup.save_config({"setupComplete": True, "home": work})
    tm = server._import_manager()
    tm.START_DIR = work
    import lifeboat
    server.lifeboat = lifeboat
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    tm.start_session(name="Local one")

    box = FakeBox()
    server.VPS_BASE, server.VPS_TOKEN = "http://127.0.0.1:8777", "t"   # never dialled
    server._vps_get = lambda path: None
    server._vps_get_bytes = lambda path, timeout=None: None
    server._vps_open_stream = lambda real: None

    def get_full(path, timeout=None):
        if path == "/api/terminal/lifeboat" and box.online:
            return 200, dict(box.lifeboat)
        return 0, None
    server._vps_get_full = get_full

    def post(path, body, timeout=None):
        if path == "/api/terminal/lifeboat/restore":
            if box.restore_answer is not None:
                return box.restore_answer
            for sid in body.get("sids", []):
                box.sessions.append({"id": sid, "name": "Box One", "alive": True, "worktree": ""})
            box.lifeboat = {"ok": True, "local": [], "ready": True}
            return {"ok": True, "restored": list(body.get("sids", [])), "failed": []}
        return {"ok": False, "error": "fake box: %s" % path}
    server._vps_post = post

    def poller():                           # stands in for the 3 s VPS poller
        while not box.stop:
            rows = [dict(r, realid=r["id"], id="vps:" + r["id"], host="vps")
                    for r in box.sessions]
            with server._vps_snap_lock:
                if box.online:
                    server._vps_snap.update({"ts": time.time(), "sessions": rows,
                                             "boot": box.boot})
                else:
                    server._vps_snap["ts"] = 0.0
            time.sleep(0.5)
    threading.Thread(target=poller, daemon=True).start()

    httpd = server._make_server(0)
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_chromium() or None)
            page = browser.new_page(viewport={"width": 1300, "height": 850})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/", wait_until="domcontentloaded")
            page.evaluate("""() => {
                localStorage.setItem('mts.folders', JSON.stringify([{id:'fB', name:'Box stuff', open:true}]));
                localStorage.setItem('mts.folderOf', JSON.stringify({'vps:b1':'fB'}));
                localStorage.setItem('mts.order', JSON.stringify(['vps:b1'])); }""")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => document.querySelectorAll('.folder').length >= 1", timeout=30000)

            def folder_of():
                return page.evaluate("() => JSON.parse(localStorage.getItem('mts.folderOf') || '{}')")

            def bar_names():
                return page.evaluate(
                    "() => [...document.querySelectorAll('#lifeboat.open .lb-name')].map(e => e.textContent)")

            def wait(fn, secs):
                end = time.time() + secs
                while time.time() < end:
                    if fn():
                        return True
                    time.sleep(0.5)
                return bool(fn())

            check(not errors, "the page runs clean%s" % (" - " + errors[0] if errors else ""))
            check(folder_of().get("vps:b1") == "fB", "the box session starts in its folder")

            print("\nA REBOOT TOO FAST TO LOOK OFFLINE")
            time.sleep(12)                   # the page has heard the box's lifeboat by now
            box.lifeboat = {"ok": True, "local": [], "ready": False}
            box.sessions = []
            box.boot = "b2"                  # never offline: only the boot id says so
            time.sleep(20)
            check(folder_of().get("vps:b1") == "fB",
                  "a changed boot id holds the folder until the lifeboat is ready (%s)" % folder_of())
            print("\nA BOX TOO OLD TO SAY ready")
            box.lifeboat = {"ok": True, "local": []}
            time.sleep(20)
            check(folder_of().get("vps:b1") == "fB",
                  "never has a vps: folder pruned (%s)" % folder_of())
            box.sessions = [{"id": "b1", "name": "Box One", "alive": True, "worktree": ""}]
            box.lifeboat = {"ok": True, "local": [], "ready": True}
            time.sleep(10)

            print("\nTHE BOX REBOOTS")
            box.online = False
            box.sessions = []
            time.sleep(10)
            check(folder_of().get("vps:b1") == "fB", "while it is down, the folder holds")
            # Back, listing nothing, and its lifeboat has not compared yet.
            box.lifeboat = {"ok": True, "local": [], "ready": False}
            box.online = True
            time.sleep(20)                   # two or more session polls
            check(folder_of().get("vps:b1") == "fB",
                  "back but its lifeboat not ready: the folder is NOT wiped (%s)" % folder_of())
            box.lifeboat = {"ok": True, "ready": True,
                            "local": [{"sid": "b1", "name": "Box One", "resumable": True}]}
            check(wait(lambda: "Box One" in bar_names(), 15),
                  "once the box's lifeboat lists it, the bar offers it (%s)" % bar_names())
            check(folder_of().get("vps:b1") == "fB", "and the folder still holds")

            print("\nA RESTORE THE BOX REFUSES")
            box.restore_answer = {"ok": False, "restored": [],
                                  "failed": [{"sid": "b1", "error": "no such agent"}]}
            page.click("#lifeboat .lb-acts button.go")
            page.click("#confirmOk") if page.locator("#confirmOk").count() else page.keyboard.press("Enter")
            time.sleep(3)
            check("Box One" in bar_names(), "the failed row stays in the bar (%s)" % bar_names())

            print("\nRESTORED, THEN A SECOND REBOOT WITHOUT A RELOAD")
            box.restore_answer = None
            page.click("#lifeboat .lb-acts button.go")
            page.click("#confirmOk") if page.locator("#confirmOk").count() else page.keyboard.press("Enter")
            check(wait(lambda: not bar_names(), 15), "after a restore the bar closes")
            time.sleep(12)                   # a lifeboat poll that no longer lists it
            box.online = False
            box.sessions = []
            time.sleep(5)
            box.lifeboat = {"ok": True, "ready": True,
                            "local": [{"sid": "b1", "name": "Box One", "resumable": True}]}
            box.boot = "b3"
            box.online = True
            check(wait(lambda: "Box One" in bar_names(), 25),
                  "the same session lost again is offered again (%s)" % bar_names())
            check(folder_of().get("vps:b1") == "fB",
                  "and its folder is kept for it (%s)" % folder_of())
            print("\nA BOX WHOSE LIFEBOAT IS UNAVAILABLE (final sweep, sessions #2)")
            box.lifeboat = {"ok": True, "local": [], "unavailable": True}
            toast_text = lambda: page.evaluate("() => document.getElementById('toast').textContent")
            check(wait(lambda: "lifeboat is unavailable" in toast_text(), 25),
                  "the page says the box lifeboat is unavailable (%r)" % toast_text())
            check(not errors, "no page errors%s" % (" - " + errors[0] if errors else ""))
            browser.close()
    finally:
        box.stop = True
        httpd.shutdown()
        shutil.rmtree(work, ignore_errors=True)

    print(f"\n{passed} checks passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
