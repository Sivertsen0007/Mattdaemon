#!/usr/bin/env python3
"""The UI's dialogs, shortcuts and edge states, in a real browser.

A real engine (`server.py --port 8782`, its own tmux socket, config and folders
from testenv, a scratch git repo as the only repo root) and headless Chromium
(its own --user-data-dir, --remote-debugging-port=9348) driving the real page.
Where a failure has to be staged (a refused start, an odd name from the
engine) the page's own requests are answered by playwright routes; nothing
leaves 127.0.0.1. It proves:

  Enter on a focused Cancel never runs the action, and every confirm and modal
    opens with focus on its safe button or its first field,
  Cmd shortcuts do nothing while you type in a field or while a modal is open,
    and Cmd-Enter sends the bug report,
  Enter in the clone search does not create a worktree underneath, and Esc
    closes only the top modal,
  a failed "+ New session" says why,
  a new session goes to the end of the list, whatever order the engine lists in,
  an empty wall shows one "no session" text, not two on top of each other,
  a pane whose shell exited says it ended,
  the engine going away shows "engine offline", and typing then says it was
    not sent; it comes back by itself,
  names with a tab or newline show as one line, and names have a length limit,
  the Focus strip and a long worktree branch fit at 900 px,
  a worktree count of 0 is refused rather than turned into 1,
  "Run first-time setup again" asks first,
  the page loads no fonts from the network,
  and the sidebar's section labels ("This Mac", "VPS", ...) read at WCAG AA
    (4.5:1) on the sidebar, with a hover that still shows (a static check of
    the page's CSS, so it runs on any platform).

Run: python3 test_ui_polish.py
"""
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
SOCKET = testenv.isolate("uipolish")      # never the live -L mlsterm

ENGINE_PORT = 8782
CDP_PORT = 9348
SHOTS = os.environ.get("MTS_SHOTS", "/private/tmp/claude-501/mdtest/s08")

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
    pats = (os.path.expanduser("~/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                               "chrome-headless-shell-mac-*/chrome-headless-shell"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/"
                               "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"))
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return ""


def tmux(*args):
    return subprocess.run([testenv._tmux_bin(), "-L", SOCKET] + list(args),
                          capture_output=True, text=True, timeout=10)


def _css_var(page, name):
    import re
    m = re.search(r"--" + re.escape(name) + r":\s*(#[0-9a-fA-F]{6})", page)
    return m.group(1) if m else None


def _css_color(page, selector):
    """The colour a rule sets, a hex or a var(--x) resolved from :root."""
    import re
    m = re.search(re.escape(selector) + r"\{[^}]*?(?<![-\w])color:\s*([^;}]+)", page)
    if not m:
        return None
    v = m.group(1).strip()
    vm = re.fullmatch(r"var\(--([\w-]+)\)", v)
    return _css_var(page, vm.group(1)) if vm else v


def _contrast(fg, bg):
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    a, b = lum(fg), lum(bg)
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def check_section_labels():
    """The section labels in the sidebar are readable on its background."""
    with open(os.path.join(HERE, "static", "index.html"), encoding="utf-8") as f:
        page = f.read()
    import re
    m = re.search(r"\.sidebar\{[^}]*background:\s*var\(--([\w-]+)\)", page)
    bg = _css_var(page, m.group(1)) if m else None
    fg = _css_color(page, ".sess-section")
    hov = _css_color(page, ".sess-section.fold:hover")
    ok = bool(bg and fg and fg.startswith("#"))
    ratio = _contrast(fg, bg) if ok else 0
    check(ok and ratio >= 4.5,
          "section labels (This Mac / VPS) are %s on %s: %.2f:1, WCAG AA" % (fg, bg, ratio))
    check(bool(hov and fg and hov.lower() != fg.lower()),
          "hovering a section label still changes its colour (%s -> %s)" % (fg, hov))


def main():
    check_section_labels()
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 1 if failed else 0
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip3 install playwright)")
        return 1 if failed else 0
    os.makedirs(SHOTS, exist_ok=True)
    work = tempfile.mkdtemp(prefix="mts-uipolish-")
    home = os.path.join(work, "home")
    repo = os.path.join(home, "proj")
    os.makedirs(repo)
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    with open(os.path.join(repo, "README"), "w") as f:
        f.write("x\n")
    subprocess.run(g + ["-C", repo, "add", "-A"], check=True)
    subprocess.run(g + ["-C", repo, "commit", "-qm", "start"], check=True)

    import setup
    setup.save_config({"setupComplete": True, "home": home})
    env = dict(os.environ, MTS_REPO_ROOTS=home, TERMINAL_HOME=home,
               MATTDAEMON_UPDATE_FEED="http://127.0.0.1:1/none",
               MATTDAEMON_BUG_URL="http://127.0.0.1:1/bugs")
    log_path = os.path.join(work, "engine.log")
    log = open(log_path, "w")
    base = "http://127.0.0.1:%d" % ENGINE_PORT
    engine = [None]

    def start_engine():
        engine[0] = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"),
                                      "--port", str(ENGINE_PORT)],
                                     env=env, stdout=log, stderr=log, cwd=HERE)
        end = time.time() + 30
        while time.time() < end:
            try:
                api("/api/terminal/sessions")
                return True
            except Exception:
                time.sleep(0.3)
        return False

    def stop_engine():
        p = engine[0]
        if p and p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def api(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def start(name):
        j = api("/api/terminal/start", {"name": name, "autostart": False})
        return j["session"]["id"]

    try:
        if not start_engine():
            print("FAIL: the engine did not come up")
            return 1
        sids = [start(n) for n in ("alpha", "beta", "gamma")]

        udd = os.path.join(work, "chrome-profile")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                udd, executable_path=_chromium() or None, headless=True,
                viewport={"width": 1280, "height": 820},
                args=["--remote-debugging-port=%d" % CDP_PORT])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors, net = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda r: net.append(r.url))

            def shot(name):
                page.screenshot(path=os.path.join(SHOTS, name + ".png"))

            def toast_text():
                return page.evaluate("() => [...document.querySelectorAll('.toast')]"
                                     ".map(t => t.textContent).join(' | ')")

            def wait_toast(part, timeout=6000):
                try:
                    page.wait_for_function(
                        "p => [...document.querySelectorAll('.toast')].some(t => t.textContent.includes(p))",
                        arg=part, timeout=timeout)
                    return True
                except Exception:
                    return False

            def active():
                return page.evaluate("() => (document.activeElement || {}).id || ''")

            def row(name):
                return page.locator(".sess .sname", has_text=name).first

            def alive(sid):
                return any(s["id"] == sid for s in api("/api/terminal/sessions")["sessions"])

            def open_state(sel):
                return page.evaluate("s => document.querySelector(s).classList.contains('open')", sel)

            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_selector(".sess .sname", timeout=15000)
            page.wait_for_timeout(800)

            print("\nFONTS")
            check(not any("fonts.googleapis.com" in u or "fonts.gstatic.com" in u for u in net),
                  "no request goes to Google Fonts")
            fonts = page.evaluate("""async () => {
                const got = await Promise.all(['12px "JetBrains Mono"', '600 12px Inter']
                    .map(f => document.fonts.load(f).then(l => l.length > 0, () => false)));
                return got.concat([...document.fonts].filter(f => f.status === 'error').map(f => f.family)); }""")
            check(fonts == [True, True], "JetBrains Mono and Inter are there, from the app itself (%s)" % fonts)

            print("\nCONFIRM: FOCUS ON CANCEL, ENTER ON CANCEL CANCELS")
            row("gamma").click(button="right")
            page.click("#ctxClose")
            page.wait_for_selector("#confirmBackdrop.open")
            check(active() == "confirmCancel", "the close confirm opens on Cancel (%r)" % active())
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)
            check(not open_state("#confirmBackdrop") and alive(sids[2]),
                  "Enter on Cancel closes the dialog and the session lives")
            row("gamma").click(button="right")
            page.click("#ctxClose")
            page.wait_for_selector("#confirmBackdrop.open")
            page.focus("#confirmCancel")
            page.keyboard.press("Tab")
            check(active() == "confirmOk", "Tab moves to the action (%r)" % active())
            page.keyboard.press("Shift+Tab")
            page.keyboard.press("Shift+Tab")
            check(active() in ("confirmCancel", "confirmOk"), "and focus stays inside the dialog (%r)" % active())
            page.focus("#confirmCancel")
            page.keyboard.press("Space")
            page.wait_for_timeout(400)
            check(alive(sids[2]), "Space on Cancel cancels too")
            row("gamma").click(button="right")
            page.click("#ctxClose")
            page.wait_for_selector("#confirmBackdrop.open")
            page.focus("#confirmOk")
            page.keyboard.press("Enter")
            end = time.time() + 6
            while time.time() < end and alive(sids[2]):
                time.sleep(0.2)
            check(not alive(sids[2]), "Enter on the action button does run it")
            page.wait_for_timeout(500)

            print("\nWORKTREE MODAL: ENTER ON CANCEL, COUNT 0, CLONE ON TOP")
            creates = []

            def wt_create(route):
                creates.append(route.request.post_data)
                route.fulfill(status=200, content_type="application/json",
                              body='{"ok": false, "error": "test: not created"}')
            page.route("**/api/terminal/worktree/create", wt_create)
            page.click("#btnWt")
            page.wait_for_selector("#wtBackdrop.open")
            page.wait_for_function("() => !document.getElementById('wtGo').disabled", timeout=10000)
            page.wait_for_timeout(100)
            check(active() == "wtName", "it opens on the name field (%r)" % active())
            page.wait_for_timeout(600)       # its own focus and repo refresh settle first
            page.fill("#wtName", "enter-on-cancel")
            page.focus("#wtCancel")
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            check(not creates and not open_state("#wtBackdrop"),
                  "Enter on a focused Cancel closes it and creates nothing")
            page.click("#btnWt")
            page.wait_for_selector("#wtBackdrop.open")
            page.wait_for_function("() => !document.getElementById('wtGo').disabled", timeout=10000)
            page.wait_for_timeout(600)       # its own focus and repo refresh settle first
            page.fill("#wtName", "zero")
            page.fill("#wtCount", "0")
            page.focus("#wtName")
            page.wait_for_function("() => document.getElementById('wtCount').value === '0'"
                                   " && document.activeElement.id === 'wtName'", timeout=3000)
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            check(not creates and open_state("#wtBackdrop"),
                  "a count of 0 is not sent (and does not become 1) %s" % creates)
            check("at least 1" in (page.locator("#wtWarn").inner_text() or "").lower()
                  or wait_toast("at least 1", 1500), "and it says why")
            maxlen = page.evaluate("() => document.getElementById('wtName').maxLength")
            check(0 < maxlen <= 80, "the worktree name has a length limit (%d)" % maxlen)
            page.fill("#wtCount", "2")
            page.click("#wtCloneLink")
            page.wait_for_selector("#ghBackdrop.open")
            page.wait_for_timeout(100)
            check(active() == "ghFilter", "the clone modal opens on its search (%r)" % active())
            page.keyboard.type("abc")
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            check(not creates and open_state("#ghBackdrop") and open_state("#wtBackdrop"),
                  "Enter in the clone search creates no worktree underneath %s" % creates)
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            check(not open_state("#ghBackdrop") and open_state("#wtBackdrop"),
                  "Esc closes only the clone modal, the worktree modal stays")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            check(not open_state("#wtBackdrop"), "a second Esc closes the worktree modal")
            page.unroute("**/api/terminal/worktree/create")

            print("\nCMD SHORTCUTS WHILE TYPING OR WITH A MODAL OPEN")
            page.keyboard.press("Meta+0")
            page.wait_for_function("() => document.body.classList.contains('focus')", timeout=4000)
            before = page.evaluate("() => activeSid")
            page.click("#btnBug")
            page.wait_for_selector("#bugBackdrop.open")
            page.focus("#bugText")
            page.keyboard.type("line one")
            for key in ("Meta+ArrowDown", "Meta+ArrowUp", "Meta+0", "Meta+1", "Meta+2", "Meta+."):
                page.keyboard.press(key)
            page.wait_for_timeout(300)
            check(page.evaluate("() => activeSid") == before,
                  "Cmd-Down/Up/1/2 in the bug text do not switch the session behind it")
            check(page.evaluate("() => document.body.classList.contains('focus')"),
                  "and Cmd-0 there does not turn Focus off")
            reports = []

            def bug_route(route):
                reports.append(route.request.post_data)
                route.fulfill(status=200, content_type="application/json",
                              body='{"ok": true, "id": "t1"}')
            page.route("**/api/bug/report", bug_route)
            page.keyboard.press("Meta+Enter")
            page.wait_for_timeout(800)
            check(len(reports) == 1 and "line one" in reports[0], "Cmd-Enter sends the bug report")
            check(not open_state("#bugBackdrop"), "and the form closes")
            page.unroute("**/api/bug/report")
            before = page.evaluate("() => activeSid")
            page.evaluate("() => askConfirm('Test?', 'A test question.', 'Do it', () => { window.__did = 1; })")
            page.wait_for_selector("#confirmBackdrop.open")
            page.keyboard.press("Meta+ArrowDown")
            page.keyboard.press("Meta+0")
            page.wait_for_timeout(300)
            check(page.evaluate("() => activeSid") == before
                  and page.evaluate("() => document.body.classList.contains('focus')"),
                  "with a confirm open, Cmd-Down and Cmd-0 do nothing")
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            check(not open_state("#confirmBackdrop") and not page.evaluate("() => window.__did"),
                  "and Esc cancels it")
            page.keyboard.press("Meta+0")
            page.wait_for_function("() => !document.body.classList.contains('focus')", timeout=4000)
            # Rename field: Cmd-Down must not move focus out of it.
            row("beta").click(button="right")
            page.click("#ctxRename")
            page.wait_for_timeout(200)
            page.keyboard.press("Meta+ArrowDown")
            page.wait_for_timeout(200)
            check(page.evaluate("() => !!document.activeElement && document.activeElement.isContentEditable"),
                  "Cmd-Down in a rename keeps you in the rename")
            page.keyboard.press("Escape")
            # In the terminal itself the shortcuts still work.
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_selector(".tile .xterm", timeout=8000)
            page.click(".tile .xterm")
            page.keyboard.press("Meta+0")
            page.wait_for_timeout(300)
            check(page.evaluate("() => document.body.classList.contains('focus')"),
                  "while in a terminal, Cmd-0 still toggles Focus")
            page.keyboard.press("Meta+0")
            page.wait_for_timeout(300)

            print("\nNAMES: TAB, NEWLINE, LENGTH")

            def odd_names(route):
                resp = route.fetch()
                j = resp.json()
                for s in j.get("sessions", []):
                    if s.get("name") == "alpha":
                        s["name"] = "tab\there\nnext   line"
                route.fulfill(response=resp, body=json.dumps(j))
            page.route("**/api/terminal/sessions", odd_names)
            page.evaluate("() => refreshSessions()")
            page.wait_for_timeout(500)
            names = page.evaluate("() => [...document.querySelectorAll('.sess .sname')].map(e => e.textContent)")
            odd = [n for n in names if n.startswith("tab")]
            check(odd == ["tab here next line"], "a name with a tab and a newline shows as one line (%r)" % odd)
            page.unroute("**/api/terminal/sessions")
            page.evaluate("() => refreshSessions()")
            page.wait_for_timeout(400)
            renames = []

            def rename_route(route):
                renames.append(json.loads(route.request.post_data))
                route.continue_()
            page.route("**/api/terminal/rename", rename_route)
            row("beta").click(button="right")
            page.click("#ctxRename")
            page.wait_for_timeout(200)
            page.keyboard.insert_text("x" * 300 + "\tand\nmore")
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)
            sent = renames[-1]["name"] if renames else ""
            check(renames and len(sent) <= 80 and "\t" not in sent and "\n" not in sent,
                  "a rename is sent as one line of at most 80 characters (%d)" % len(sent))
            page.unroute("**/api/terminal/rename")
            api("/api/terminal/rename", {"sid": sids[1], "name": "beta"})
            page.evaluate("() => refreshSessions()")
            page.wait_for_timeout(400)

            print("\nA FAILED + NEW SESSION SAYS WHY")
            page.route("**/api/terminal/start", lambda r: r.fulfill(
                status=200, content_type="application/json",
                body='{"ok": false, "error": "tmux not installed"}'))
            page.click("#btnNew", modifiers=["Alt"])
            check(wait_toast("tmux not installed"), "the engine's reason is shown (%r)" % toast_text())
            page.unroute("**/api/terminal/start")
            page.route("**/api/terminal/start", lambda r: r.abort())
            page.wait_for_timeout(300)
            page.click("#btnNew", modifiers=["Alt"])
            check(wait_toast("did not answer"), "a network failure says it could not start (%r)" % toast_text())
            page.unroute("**/api/terminal/start")

            print("\nNEW SESSIONS GO TO THE END OF THE LIST")

            def scrambled(route):
                resp = route.fetch()
                j = resp.json()
                j["sessions"] = sorted(j.get("sessions", []), key=lambda s: s["id"], reverse=True)
                route.fulfill(response=resp, body=json.dumps(j))
            page.route("**/api/terminal/sessions", scrambled)
            n_before = page.locator(".sess").count()
            time.sleep(1.1)              # tmux's created time has second granularity
            page.click("#btnNew", modifiers=["Alt"])
            page.wait_for_function("n => document.querySelectorAll('.sess').length > n",
                                   arg=n_before, timeout=10000)
            page.wait_for_timeout(500)
            order = page.evaluate("() => [...document.querySelectorAll('.sess')].map(r => r.dataset.s)")
            newest = max(api("/api/terminal/sessions")["sessions"], key=lambda s: s["created_at"])["id"]
            check(order and order[-1] == newest,
                  "the new session is the last row, though the engine listed it elsewhere")
            page.unroute("**/api/terminal/sessions")
            sids.append(newest)

            print("\nA PANE WHOSE SHELL EXITED SAYS SO")
            page.evaluate("sid => switchTo(sid)", newest)
            page.wait_for_timeout(1200)
            api("/api/terminal/input", {"sid": newest, "data": "exit\n"})
            try:
                page.wait_for_function(
                    "() => [...document.querySelectorAll('.tile')].some(t => /ended/i.test(t.innerText))",
                    timeout=10000)
                ended = True
            except Exception:
                ended = False
            shot("s08-exited")
            check(ended, "the tile says the session ended")
            check("ended" in page.locator("#termChip").inner_text().lower(),
                  "and the header says it ended (%r, %s)" % (page.locator("#termChip").inner_text(),
                  page.evaluate("() => [activeSid, tiles, layout, focused]")))

            tmux("kill-session", "-t", "web-" + newest)       # and now it is gone from tmux too
            page.evaluate("() => refreshSessions()")
            page.wait_for_timeout(600)
            gone = page.evaluate("""() => ({ tile: [...document.querySelectorAll('.tile.ended')].map(t => t.innerText).join(' '),
                                             chip: document.getElementById('termChip').innerText })""")
            shot("s08-ended-gone")
            check("Session ended" in gone["tile"] and "ended" in gone["chip"],
                  "once tmux drops it, the pane still says it ended instead of going blank (%s)" % gone)

            print("\nAN EMPTY WALL HAS ONE 'NO SESSION' TEXT")
            page.evaluate("() => { tiles.fill(null); saveLayout(); render(); }")
            page.wait_for_timeout(300)
            vis = page.evaluate("""() => {
                const shown = e => !!e && e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden';
                return { ph: shown(document.getElementById('termPlaceholder')),
                         tiles: [...document.querySelectorAll('.tile .empty')].filter(shown).length,
                         text: document.getElementById('termPlaceholder').textContent }; }""")
            check(vis["ph"] + vis["tiles"] == 1, "exactly one empty-state text is visible (%s)" % vis)
            check("\u2014" not in vis["text"], "and it has no em dash")
            shot("s08-empty-wall")
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_timeout(600)

            print("\nRUN FIRST-TIME SETUP AGAIN ASKS FIRST")
            resets = []
            page.route("**/api/setup/reset", lambda r: (resets.append(1), r.fulfill(
                status=200, content_type="application/json", body='{"ok": true}')))
            page.evaluate("() => openSettings()")
            page.wait_for_selector("#settingsSheet.open")
            page.evaluate("() => document.getElementById('setRerun').scrollIntoView()")
            page.evaluate("() => document.getElementById('setRerun').click()")
            page.wait_for_timeout(300)
            asked = open_state("#confirmBackdrop")
            check(asked and not resets, "a confirm comes up and nothing is reset yet")
            check(active() == "confirmCancel", "on Cancel (%r)" % active())
            page.keyboard.press("Enter")
            page.wait_for_timeout(300)
            check(not resets and not open_state("#confirmBackdrop") and open_state("#settingsSheet"),
                  "Cancel leaves setup alone and Settings open")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            page.unroute("**/api/setup/reset")

            print("\nFOCUS GOES BACK WHERE IT WAS")
            typed = []
            page.on("request", lambda r: typed.append(r.post_data or "")
                    if r.url.endswith("/api/terminal/input") else None)
            page.evaluate("() => openSettings()")
            page.wait_for_selector("#settingsSheet.open")
            page.wait_for_timeout(300)
            page.evaluate("() => openBugReport()")       # as the app's menu does, over Settings
            page.wait_for_selector("#bugBackdrop.open")
            vis = page.evaluate("""() => { const r = document.getElementById('bugText').getBoundingClientRect();
                const hit = document.elementFromPoint(r.left + 5, r.top + 5);
                return !!hit && document.getElementById('bugBackdrop').contains(hit); }""")
            check(vis, "the bug report shows on top of Settings, not behind it")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            where = page.evaluate("() => document.getElementById('settingsSheet').contains(document.activeElement)")
            check(not open_state("#bugBackdrop") and open_state("#settingsSheet") and where,
                  "Esc closes the bug report and focus is back in Settings")
            n = len(typed)
            page.keyboard.type("zzzq")
            page.wait_for_timeout(600)
            check(not any("zzzq" in t or "zz" in t for t in typed[n:]), "so typing does not reach the shell")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            check(not open_state("#settingsSheet"), "and the next Esc closes Settings")

            print("\nPOP-OUT IN A PLAIN BROWSER: CLOSING IT PUTS THE SESSION BACK")
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_timeout(500)
            with ctx.expect_page(timeout=8000) as pop_info:
                page.evaluate("sid => popOut(sid)", sids[0])
            pop = pop_info.value
            page.wait_for_timeout(500)
            check(page.evaluate("sid => popped.has(sid) && !tiles.includes(sid)", sids[0]),
                  "popped out: off the wall")
            pop.close()
            try:
                page.wait_for_function("sid => !popped.has(sid) && tiles.includes(sid)", arg=sids[0],
                                       timeout=5000)
                back = True
            except Exception:
                back = False
            check(back, "closing its window puts it back on the wall")
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_timeout(400)

            print("\n900 PX: THE FOCUS STRIP AND A LONG BRANCH FIT")
            for i, sid in enumerate(sids[:2]):
                tmux("set-option", "-t", "web-" + sid, "@webstate", "attention:%d" % int(time.time()))
                tmux("set-option", "-t", "web-" + sid, "@webneed",
                     "approval|%d|rm -rf build number %d and a long headline" % (int(time.time()), i))
            page.set_viewport_size({"width": 900, "height": 600})

            def long_wt(route):
                resp = route.fetch()
                j = resp.json()
                j["worktrees"] = (j.get("worktrees") or []) + [{
                    "id": "wtlong", "name": "longish", "host": "local", "repo": repo,
                    "path": repo, "branch": "wt/" + "x" * 90, "sessions": [], "missing": False}]
                route.fulfill(response=resp, body=json.dumps(j))
            page.route("**/api/terminal/worktrees", long_wt)
            page.evaluate("() => refreshWorktrees()")
            page.keyboard.press("Meta+0")
            page.wait_for_function("() => document.body.classList.contains('focus')", timeout=4000)
            # Two polls: the queue debounces an item for one (a box drawn and
            # answered in the same breath never reaches the strip).
            page.evaluate("() => refreshStates()")
            page.wait_for_timeout(400)
            page.evaluate("() => refreshStates()")
            try:
                page.wait_for_function("() => document.querySelectorAll('#strip .strip-item').length >= 2",
                                       timeout=8000)
            except Exception:
                pass
            strip = page.evaluate("""() => { const s = document.getElementById('strip');
                return {sw: s.scrollWidth, cw: s.clientWidth, n: s.querySelectorAll('.strip-item').length}; }""")
            shot("s08-strip-900")
            check(strip["n"] >= 2 and strip["sw"] <= strip["cw"] + 1,
                  "the strip fits: scrollWidth %(sw)d <= clientWidth %(cw)d with %(n)d cards" % strip)
            foot = page.evaluate("""() => { const f = document.querySelector('.strip-foot'), s = document.getElementById('strip');
                return f ? f.getBoundingClientRect().right <= s.getBoundingClientRect().right + 1 : false; }""")
            check(foot, "and its footer ends inside it")
            page.keyboard.press("Meta+0")
            page.wait_for_timeout(300)
            br = page.evaluate("""() => { const h = document.querySelector('.sec-wt[data-wt="wtlong"] .sec-branch');
                const side = document.querySelector('.sidebar') || document.body;
                if (!h) return null;
                return {right: h.getBoundingClientRect().right, side: side.getBoundingClientRect().right,
                        clipped: h.scrollWidth > h.clientWidth}; }""")
            shot("s08-branch-900")
            check(br and br["right"] <= br["side"] + 0.5 and br["clipped"],
                  "a 93-character branch ends inside the sidebar, ellipsised (%s)" % br)
            page.unroute("**/api/terminal/worktrees")
            page.set_viewport_size({"width": 1280, "height": 820})

            print("\nTHE ENGINE GOES AWAY")
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_timeout(800)
            stop_engine()
            try:
                page.wait_for_function(
                    "() => /offline/i.test(document.getElementById('termChip').innerText)", timeout=15000)
                off = True
            except Exception:
                off = False
            shot("s08-engine-offline")
            check(off, "the header says the engine is offline (%r)" % page.locator("#termChip").inner_text())
            page.click(".tile .xterm")
            page.keyboard.type("echo WHILE_DOWN")
            check(wait_toast("not sent"), "typing says it was not sent (%r)" % toast_text())
            check(start_engine(), "the engine comes back")
            try:
                page.wait_for_function(
                    "() => !/offline/i.test(document.getElementById('termChip').innerText)", timeout=20000)
                back = True
            except Exception:
                back = False
            check(back, "and the header stops saying offline (%r)" % page.locator("#termChip").inner_text())

            check(not errors, "no page errors (%s)" % errors[:3])
            ctx.close()
    finally:
        stop_engine()
        log.close()
        if failed:
            try:
                print("\nengine log (tail):")
                print("".join(open(log_path).readlines()[-25:]))
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)

    print("\nscreenshots: " + SHOTS)
    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
