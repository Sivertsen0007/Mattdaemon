#!/usr/bin/env python3
"""Real end-to-end test for the version label, Settings and the update check.

A real engine (`server.py --port 8757`, its own tmux socket, config and update
folder from testenv), a fake GitHub releases feed on 127.0.0.1:8758 that the
test steers per case, and headless Chromium (its own --user-data-dir,
--remote-debugging-port=9342) driving the real page. It proves:

  the version label is in the sidebar and clicking it opens Settings at
    About & updates, in under 300 ms,
  "Check for updates" shows a spinner and is disabled while it checks,
    and a double click is one check,
  each result: up to date, update ready (notes as text, never HTML),
    skipped earlier, could not check (with Try again),
  skipping asks first, and the skipped version stays installable (the label's
    dot goes quiet for the skip),
  Install now shows progress and a clear failure / success,
  a swap that failed is shown in the app,
  roll back asks first and puts the kept copy back.

The "installed app" is a small signed bundle in a temp dir (never
~/Applications), and the process the swap waits for is a `sleep` this test
starts. Screenshots of each state go to /private/tmp/claude-501/mdtest/s05/.

Run: python3 test_update_ui.py
"""
import glob
import hashlib
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
SOCKET = testenv.isolate("updui")       # never the live -L mlsterm

ENGINE_PORT = 8757
FEED_PORT = 8758
CDP_PORT = 9342
SHOTS = os.environ.get("MTS_SHOTS", "/private/tmp/claude-501/mdtest/s05")
SIGN_ID = os.environ.get("MATTDAEMON_SIGN_ID", "Mattdaemon Local Signing")
BUNDLE_ID = "com.mathiassivertsen.mlsuiteterminal"
ASSET = "Mattdaemon-macOS-arm64.zip"
NOTES = "- Faster start\n- <img src=x onerror=\"window.__pwned=1\"><b>not bold</b>"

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


def make_app(path, version, sign):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(os.path.join(path, "Contents", "MacOS"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "MLSuiteTerminal",
                       "CFBundleName": "Mattdaemon", "CFBundlePackageType": "APPL",
                       "CFBundleShortVersionString": version, "CFBundleVersion": version}, f)
    shutil.copy("/usr/bin/true", os.path.join(path, "Contents", "MacOS", "MLSuiteTerminal"))
    subprocess.run(["codesign", "--force", "--sign", sign, path], check=True, capture_output=True)


def app_version(path):
    try:
        with open(os.path.join(path, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f)["CFBundleShortVersionString"]
    except Exception:
        return None


class Feed:
    mode = "latest"         # latest | newer | error
    version = "0.0.1"
    sha = "0" * 64
    size = 0
    delay = 0.0
    hits = 0
    zip_path = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = "http://127.0.0.1:%d" % FEED_PORT
        if self.path == "/latest":
            Feed.hits += 1
            if Feed.delay:
                time.sleep(Feed.delay)
            if Feed.mode == "error":
                return self._send(500, b"{}")
            rel = {"tag_name": "v" + Feed.version, "draft": False, "prerelease": False,
                   "body": NOTES, "html_url": base + "/page",
                   "published_at": "2026-11-27T00:00:00Z",
                   "assets": [{"name": ASSET, "size": Feed.size, "digest": "sha256:" + Feed.sha,
                               "browser_download_url": base + "/app.zip"}]}
            return self._send(200, json.dumps(rel).encode())
        if self.path == "/app.zip" and Feed.zip_path:
            with open(Feed.zip_path, "rb") as f:
                return self._send(200, f.read(), "application/zip")
        # Anything else (the "box" asking for /api/version, the VPS poller): no.
        self._send(404, b'{"error":"not found"}')


def main():
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 0
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip3 install playwright)")
        return 0
    ids = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                         capture_output=True, text=True).stdout
    signed = SIGN_ID in ids
    os.makedirs(SHOTS, exist_ok=True)

    work = tempfile.mkdtemp(prefix="mts-updui-")
    apps = os.path.join(work, "Applications")
    os.makedirs(apps)
    installed = os.path.join(apps, "Mattdaemon.app")
    upd_dir = os.environ["MATTDAEMON_UPDATES_DIR"]
    os.makedirs(upd_dir, exist_ok=True)
    home = os.path.join(work, "home")
    os.makedirs(home)
    cur = open(os.path.join(HERE, "VERSION")).read().strip()
    major, minor, _ = (int(x) for x in cur.split("."))
    newer = "%d.%d.0" % (major, minor + 1)

    import setup
    setup.save_config({"setupComplete": True, "home": home,
                       "vps": {"base_url": "http://127.0.0.1:%d" % FEED_PORT, "token": "test"}})

    # The installed copy and a good newer build, both signed like a release.
    good_zip = os.path.join(work, "good.zip")
    if signed:
        make_app(installed, cur, SIGN_ID)
        good = os.path.join(work, "fx", "Mattdaemon.app")
        make_app(good, newer, SIGN_ID)
        subprocess.run(["ditto", "-c", "-k", "--keepParent", good, good_zip], check=True)
    stand_in = subprocess.Popen(["sleep", "600"])       # "the app" the swap waits for
    pid_file = os.path.join(work, "app.pid")            # the engine reads it per swap
    with open(pid_file, "w") as f:
        f.write(str(stand_in.pid))
    helpers = [stand_in]

    httpd = ThreadingHTTPServer(("127.0.0.1", FEED_PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    env = dict(os.environ,
               MATTDAEMON_UPDATE_FEED="http://127.0.0.1:%d/latest" % FEED_PORT,
               MATTDAEMON_UPDATE_NO_QUIT="1", MATTDAEMON_OPEN_CMD="true",
               MATTDAEMON_APP_PID="@" + pid_file)
    if signed:
        env["MATTDAEMON_APP_PATH"] = installed
    log = open(os.path.join(work, "engine.log"), "w")
    engine = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"),
                               "--port", str(ENGINE_PORT)],
                              env=env, stdout=log, stderr=log, cwd=HERE)
    base = "http://127.0.0.1:%d" % ENGINE_PORT
    shots = []

    def get(path):
        with urllib.request.urlopen(base + path, timeout=15) as r:
            return json.loads(r.read())

    try:
        end = time.time() + 30
        while time.time() < end:
            try:
                get("/api/update/status?cached=1")
                break
            except Exception:
                time.sleep(0.3)
        else:
            print("FAIL: the engine did not come up")
            return 1

        udd = os.path.join(work, "chrome-profile")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                udd, executable_path=_chromium() or None, headless=True,
                viewport={"width": 1280, "height": 820},
                args=["--remote-debugging-port=%d" % CDP_PORT])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def shot(name, locator=None):
                p = os.path.join(SHOTS, name + ".png")
                (locator or page).screenshot(path=p)
                shots.append(p)

            def result_text():
                return page.locator("#updResult").inner_text()

            def click_check():
                page.click("#setCheckUpdate")

            def wait_result(text, timeout=15000):
                page.wait_for_function(
                    "t => document.getElementById('updResult').innerText.includes(t)"
                    " && !document.getElementById('setCheckUpdate').disabled",
                    arg=text, timeout=timeout)

            print("\nTHE VERSION LABEL")
            Feed.mode, Feed.version = "latest", "0.0.1"
            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_function("v => document.getElementById('verText').textContent === v",
                                   arg="v" + cur, timeout=15000)
            check(page.locator("#verLabel").is_visible(), "v%s is shown in the sidebar footer" % cur)
            check(not page.locator("#verLabel .ver-dot").is_visible(), "no dot while nothing waits")
            shot("01-version-label", page.locator(".sidebar"))

            print("\nSETTINGS OPENS AT ONCE")
            page.wait_for_timeout(5000)       # let the 4 s auto check settle
            ms = page.evaluate("""() => new Promise(res => {
                const t0 = performance.now();
                document.getElementById('verLabel').click();
                const sheet = document.getElementById('settingsSheet');
                const about = sheet.querySelector('.set-pane[data-pane="about"]');
                requestAnimationFrame(() => res({ms: performance.now() - t0,
                    open: sheet.classList.contains('open'),
                    about: about.classList.contains('on')}));
            })""")
            check(ms["open"] and ms["about"], "clicking the label opens Settings at About & updates")
            check(ms["ms"] < 300, "Settings is up in %.0f ms (under 300)" % ms["ms"])
            for name in ("About & updates", "Accounts", "VPS", "Advanced"):
                check(page.locator("#setNav button", has_text=name).count() == 1,
                      "section '%s' is in the nav" % name)
            check(page.locator("#setCheckUpdate").evaluate("b => b.tagName") == "BUTTON"
                  and "btn-primary" in page.get_attribute("#setCheckUpdate", "class"),
                  "Check for updates is a real button")
            page.wait_for_function("() => /box: not reported/.test("
                                   "document.getElementById('setBoxVersion').textContent)",
                                   timeout=15000)
            check("Mac app v" + cur in page.inner_text("#setBoxVersion"),
                  "the Mac version and 'box: not reported' are shown")
            shot("02-settings-about", page.locator("#settingsSheet .card"))

            print("\nTHE KEYBOARD")
            inside = "() => document.getElementById('settingsSheet').contains(document.activeElement)"
            check(page.evaluate(inside), "opening Settings puts focus inside it")
            ok = True
            for _ in range(30):
                page.keyboard.press("Tab")
                ok = ok and page.evaluate(inside)
            for _ in range(30):
                page.keyboard.press("Shift+Tab")
                ok = ok and page.evaluate(inside)
            check(ok, "Tab and Shift-Tab never leave the sheet (60 presses)")
            page.focus("#settingsDone")
            page.keyboard.press("Tab")
            first = page.evaluate("() => document.activeElement.id || document.activeElement.textContent")
            check(page.evaluate("() => document.activeElement === document.getElementById('settingsClose')"),
                  "Tab on the last control wraps to the first (%s)" % first)
            page.keyboard.press("Shift+Tab")
            check(page.evaluate("() => document.activeElement === document.getElementById('settingsDone')"),
                  "Shift-Tab on the first wraps to the last")
            # A modal on top takes Esc first (the session confirm, opened the
            # way its own code opens it: the "open" class).
            page.evaluate("() => document.getElementById('confirmBackdrop').classList.add('open')")
            page.keyboard.press("Escape")
            check(not page.evaluate("() => document.getElementById('confirmBackdrop').classList.contains('open')")
                  and page.locator("#settingsSheet.open").count() == 1,
                  "Esc closes a modal on top first, Settings stays open")
            page.keyboard.press("Escape")
            check(page.locator("#settingsSheet.open").count() == 0, "the next Esc closes Settings")
            check(page.evaluate("() => document.activeElement === document.getElementById('verLabel')"),
                  "and focus goes back to the version label")
            page.click("#btnSettings")
            page.wait_for_selector("#settingsSheet.open")
            page.keyboard.press("Escape")
            check(page.evaluate("() => document.activeElement === document.getElementById('btnSettings')"),
                  "opened from the gear, Esc gives focus back to the gear")
            page.click("#verLabel")
            page.wait_for_selector("#settingsSheet.open")

            print("\nCHECKING")
            Feed.delay, Feed.hits = 1.5, 0
            click_check()
            page.wait_for_selector("#setCheckUpdate.busy .spin", state="visible", timeout=3000)
            check(page.is_disabled("#setCheckUpdate"), "the button is disabled while it checks")
            check("Checking for updates..." in page.inner_text("#setCheckUpdate"),
                  "and says 'Checking for updates...' next to a spinner")
            check(page.locator("#updResult .spin").is_visible(), "the result area shows a spinner too")
            shot("03-checking", page.locator("#settingsSheet .card"))
            wait_result("You have the latest version")
            check("You have the latest version (v%s)" % cur in result_text(), "up to date: says so")
            check("Last checked just now" in result_text(), "with 'Last checked just now'")
            check(page.locator("#updResult .ur-tick").is_visible(), "and a green tick")
            check(Feed.hits == 1, "one click asked GitHub once")
            shot("04-up-to-date", page.locator("#settingsSheet .card"))

            print("\nDOUBLE CLICK = ONE CHECK")
            Feed.hits = 0
            page.dblclick("#setCheckUpdate")
            page.evaluate("() => { const b = document.getElementById('setCheckUpdate');"
                          " b.click(); b.click(); }")
            wait_result("You have the latest version")
            page.wait_for_timeout(500)
            check(Feed.hits == 1, "a double click (and two more clicks) made %d check(s)" % Feed.hits)

            print("\nCOULD NOT CHECK")
            Feed.delay, Feed.mode = 0.3, "error"
            click_check()
            wait_result("Could not check")
            check("Could not check for updates: GitHub answered 500" in result_text(),
                  "the reason is given")
            err_color = page.locator("#updResult .ur-err").evaluate("e => getComputedStyle(e).color")
            check(err_color.startswith("rgb(255, 95, 87"), "in red (%s)" % err_color)
            check(page.locator("#updResult button", has_text="Try again").is_visible(), "with Try again")
            shot("05-error", page.locator("#settingsSheet .card"))

            print("\nUPDATE READY")
            Feed.mode, Feed.version = "newer", newer
            if signed:
                Feed.sha = "0" * 64                    # wrong on purpose: Install fails first
                Feed.size = os.path.getsize(good_zip)
                Feed.zip_path = good_zip
            page.click("#updResult button:has-text('Try again')")
            wait_result("is ready")
            card = page.locator("#updCard")
            check(("v%s is ready" % newer) in card.inner_text(), "the card says v%s is ready" % newer)
            notes = page.locator("#updCard .ur-notes")
            check("<b>not bold</b>" in notes.inner_text(), "release notes are shown as text")
            check(notes.locator("img, b").count() == 0 and not page.evaluate("() => window.__pwned"),
                  "and never as HTML")
            if signed:
                check(card.locator("button", has_text="Install now").is_visible(), "with Install now")
            page.wait_for_function("() => document.getElementById('verLabel').classList.contains('has-update')")
            check(page.locator("#verLabel .ver-dot").is_visible(), "the label gets its brass dot")
            shot("06-update-ready", page.locator("#settingsSheet .card"))

            print("\nTHE OFFER ON START")
            page.click("#settingsDone")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#upd.open", timeout=10000)
            check(("v%s is ready" % newer) in page.inner_text("#upd"), "a new release pops up once on start")
            page.click("#upd button:has-text('Skip this version')")
            check(("Skip v%s?" % newer) in page.inner_text("#upd .ur-confirm"), "its Skip asks first too")
            shot("06b-offer-skip-confirm", page.locator("#upd"))
            page.click("#upd .ur-confirm button:has-text('Cancel')")
            check(page.locator("#upd button", has_text="Later").is_visible(), "Cancel brings the buttons back")
            page.click("#upd button:has-text('Later')")
            check(not page.locator("#upd").is_visible(), "Later closes it")
            page.click("#verLabel")
            page.wait_for_selector("#updCard")

            print("\nASKING BEFORE A SKIP")
            r = page.evaluate("""async () => {
                const post = v => fetch('/api/update/skip', {method:'POST',
                    headers:{'Content-Type':'application/json'}, body: JSON.stringify({version:v})})
                    .then(r => r.json());
                return [await post('<img src=x>'), await post('9.9.9')];
            }""")
            check(not r[0]["ok"] and not r[1]["ok"], "the engine refuses a skip that is not the release on offer")
            card.locator("button", has_text="Skip this version").click()
            conf = page.locator("#updCard .ur-confirm")
            check(("Skip v%s? You can still install it from Settings" % newer) in conf.inner_text(),
                  "Skip asks 'Skip v%s? You can still install it from Settings'" % newer)
            shot("07-skip-confirm", page.locator("#settingsSheet .card"))
            page.keyboard.press("Escape")
            check(page.locator("#updCard .ur-confirm").count() == 0
                  and page.locator("#settingsSheet.open").count() == 1,
                  "Esc closes the question first, Settings stays open")
            card.locator("button", has_text="Skip this version").click()
            page.locator("#updCard .ur-confirm button", has_text="Cancel").click()
            check(page.locator("#updCard .ur-confirm").count() == 0, "Cancel leaves it as it was")
            state = {}
            try:
                state = json.load(open(os.path.join(upd_dir, "state.json")))
            except Exception:
                pass
            check(not state.get("skipped"), "and nothing is skipped")
            card.locator("button", has_text="Skip this version").click()
            page.locator("#updCard .ur-confirm button", has_text="Skip").click()
            page.wait_for_function("() => document.getElementById('updResult').innerText"
                                   ".includes('You skipped this version')", timeout=5000)
            check("You skipped this version" in result_text(), "after Skip: 'You skipped this version'")
            if signed:
                check(page.locator("#updCard button", has_text="Install now").is_visible(),
                      "and Install now is still there")
            page.wait_for_function("() => !document.getElementById('verLabel').classList.contains('has-update')",
                                   timeout=5000)
            check(not page.locator("#verLabel .ver-dot").is_visible()
                  and "skipped" in (page.locator("#verLabel").get_attribute("title") or ""),
                  "the label's dot goes quiet for the skip, its tooltip says skipped")
            state = json.load(open(os.path.join(upd_dir, "state.json")))
            check(state.get("skipped") == newer and state.get("skippedAt"),
                  "the skip is stored with its time, so it can expire")
            shot("08-skipped", page.locator("#settingsSheet .card"))

            page.click("#settingsDone")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(5500)
            check(not page.locator("#upd").is_visible(), "a skipped version does not pop up on start")
            check(not page.locator("#verLabel .ver-dot").is_visible(), "and the label stays quiet after a reload")

            if not signed:
                print("\n(no signing identity %r: install and roll back not tested)" % SIGN_ID)
            else:
                print("\nINSTALL NOW: A FAILURE IS CLEAR")
                page.click("#verLabel")
                page.wait_for_selector("#updCard")
                page.click("#updCard button:has-text('Install now')")
                page.wait_for_function("() => /Update failed/.test(document.getElementById('updResult').innerText)",
                                       timeout=20000)
                check("does not match GitHub's checksum" in result_text()
                      and "Nothing was changed" in result_text(),
                      "a bad download fails with the reason and 'Nothing was changed'")
                check(page.locator("#updCard button", has_text="Try again").is_visible(), "with Try again")
                check(app_version(installed) == cur, "and the installed copy is untouched")
                shot("09-install-failed", page.locator("#settingsSheet .card"))

                print("\nINSTALL NOW: PROGRESS AND SUCCESS")
                with open(good_zip, "rb") as f:
                    Feed.sha = hashlib.sha256(f.read()).hexdigest()
                click_check()
                wait_result("is ready")
                page.click("#updCard button:has-text('Install now')")
                page.wait_for_function("() => /Installing v/.test(document.getElementById('updResult').innerText)",
                                       timeout=20000)
                check(page.locator("#updCard .ur-bar").is_visible(), "a progress bar")
                check("your sessions keep running" in result_text(), "and what happens next")
                shot("10-installing", page.locator("#settingsSheet .card"))
                stand_in.terminate()                     # "the app quits"
                stand_in.wait()
                page.wait_for_function("() => /Installed v/.test(document.getElementById('updResult').innerText)",
                                       timeout=25000)
                check(app_version(installed) == newer, "the new copy is installed")
                check(("Installed v%s" % newer) in result_text(), "and the page says so")
                shot("11-installed", page.locator("#settingsSheet .card"))

                print("\nROLL BACK")
                page.click("#settingsDone")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(600)
                page.evaluate("() => document.getElementById('upd').classList.remove('open')")
                page.click("#verLabel")
                page.wait_for_selector("#setRollback", state="visible", timeout=10000)
                check(("Go back to v%s" % cur) in page.inner_text("#setRollback"),
                      "'Go back to v%s' is offered" % cur)
                page.click("#setRollback")
                check(("Go back to v%s?" % cur) in page.inner_text("#rbResult"), "it asks first")
                shot("12-rollback-confirm", page.locator("#settingsSheet .card"))
                app2 = subprocess.Popen(["sleep", "600"])     # the app the roll back waits for
                helpers.append(app2)
                with open(pid_file, "w") as f:
                    f.write(str(app2.pid))
                page.click("#rbResult button:has-text('Go back')")
                page.wait_for_function("() => /Switching to v/.test(document.getElementById('rbResult').innerText)",
                                       timeout=15000)
                for _ in range(3):
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(150)
                check(page.locator("#settingsSheet.open").count() == 1
                      and page.locator("#rbResult .ur-bar").is_visible()
                      and "Switching to v" in page.inner_text("#rbResult"),
                      "Esc during a running roll back leaves Settings and its progress on screen")
                shot("12b-rollback-running", page.locator("#settingsSheet .card"))
                app2.terminate()
                app2.wait()
                page.wait_for_function("() => /Now on v/.test(document.getElementById('rbResult').innerText)",
                                       timeout=25000)
                page.keyboard.press("Escape")
                check(page.locator("#settingsSheet.open").count() == 1
                      and "Now on v" in page.inner_text("#rbResult"),
                      "and Esc leaves the outcome on screen too")
                check(app_version(installed) == cur, "the previous copy is back")
                check(app_version(os.path.join(upd_dir, "Mattdaemon-previous.app")) == newer,
                      "and the newer one is kept")
                shot("13-rolled-back", page.locator("#settingsSheet .card"))
                state = json.load(open(os.path.join(upd_dir, "state.json")))
                check(state.get("skipped") == cur and state.get("skippedAt"),
                      "the version left is skipped for the normal week")
                page.click("#settingsDone")
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(600)
                page.evaluate("() => document.getElementById('upd').classList.remove('open')")
                page.click("#verLabel")
                page.wait_for_selector("#setRollback", state="visible", timeout=10000)
                check(("Return to v%s" % newer) in page.inner_text("#setRollback"),
                      "the kept newer copy is offered as 'Return to v%s'" % newer)

            print("\nA FAILED SWAP IS SHOWN IN THE APP")
            with open(os.path.join(upd_dir, "update.log"), "a") as f:
                f.write("2026-11-27 12:00:00 update: Mattdaemon-%s.app -> Mattdaemon.app\n"
                        "update: install failed - putting the old app back\n" % newer)
            with open(os.path.join(upd_dir, "result.json"), "w") as f:
                json.dump({"ok": False, "kind": "update", "version": newer, "from": cur,
                           "message": "the new copy could not be put in place or failed its "
                                      "signature check, so the previous one was put back",
                           "at": int(time.time()) - 120}, f)
            page.click("#settingsDone") if page.locator("#settingsSheet.open").count() else None
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#upd.open", timeout=10000)
            check(("The update to v%s did not finish" % newer) in page.inner_text("#upd"),
                  "on start a popup says the update did not finish")
            shot("14-swap-failed-popup")
            page.click("#upd button:has-text('Details')")
            page.wait_for_selector("#updResult .ur-card.bad")
            txt = result_text()
            check("put back" in txt and "install failed" in txt,
                  "Settings shows the reason and the log lines")
            shot("15-swap-failed-settings", page.locator("#settingsSheet .card"))
            page.click("#updResult .ur-card.bad button:has-text('OK')")
            page.wait_for_timeout(400)
            check(not os.path.exists(os.path.join(upd_dir, "result.json")), "OK clears it")

            check(not errors, "the page ran without errors%s" % (": " + errors[0] if errors else ""))
            ctx.close()
    finally:
        httpd.shutdown()
        for p in [engine] + helpers:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
        log.close()
        if failed:
            try:
                print("\nengine log (tail):")
                print("".join(open(os.path.join(work, "engine.log")).readlines()[-25:]))
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)

    print("\nscreenshots:")
    for p in shots:
        print("  " + p)
    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
