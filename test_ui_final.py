#!/usr/bin/env python3
"""The final UI round (f3), in a real browser against a real engine.

A real engine (`server.py --port 8806`, its own tmux socket, config, update and
worktree folders from testenv, a scratch git repo as the only repo root), a
small stand-in for GitHub's releases feed on 127.0.0.1:8807, and headless
Chromium (its own --user-data-dir, --remote-debugging-port=9358). Nothing
leaves 127.0.0.1 and the live `tmux -L mlsterm` server is never touched. It
proves:

  the first keys typed after the engine dies are not lost silently: the
    header says "engine offline" at once (not after two missed polls) and a
    toast says what was typed was not sent; the poll brings it back,
  an ended session's dot stops being green at once, in the sidebar and on its
    tile head, also after its tmux server is gone,
  a worktree name typed as "wt/foo" becomes branch wt/foo (not wt/wt-foo), the
    final branch name is shown before Create, a shortened name says so, and
    the page's preview agrees with the engine's slugify,
  a feed that answers with something that is not JSON says "the update server
    sent something unexpected",
  the version label's update dot goes quiet once that version is skipped, and
    comes back when the skip has run out.

Run: python3 test_ui_final.py
"""
import glob
import json
import os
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
SOCKET = testenv.isolate("uifinal")      # never the live -L mlsterm

ENGINE_PORT = 8806
FEED_PORT = 8807
CDP_PORT = 9358
ASSET = "Mattdaemon-macOS-arm64.zip"
SHOTS = os.environ.get("MTS_SHOTS", "/private/tmp/claude-501/mdtest/f3")

passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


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


class Feed:
    mode = "latest"      # latest | newer | garbage
    version = "0.0.1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/latest":
            return self._send(404, b'{"error":"not found"}')
        if Feed.mode == "garbage":       # a captive portal, a proxy's error page
            return self._send(200, b"<html>nope</html>", "text/html")
        rel = {"tag_name": "v" + Feed.version, "draft": False, "prerelease": False,
               "body": "- notes", "html_url": "http://127.0.0.1:%d/page" % FEED_PORT,
               "published_at": "2026-11-27T00:00:00Z",
               "assets": [{"name": ASSET, "size": 10, "digest": "sha256:" + "0" * 64,
                           "browser_download_url": "http://127.0.0.1:%d/app.zip" % FEED_PORT}]}
        self._send(200, json.dumps(rel).encode())


def tmux(*args):
    return subprocess.run([testenv._tmux_bin(), "-L", SOCKET] + list(args),
                          capture_output=True, text=True, timeout=10)


def main():
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 0
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip3 install playwright)")
        return 0
    os.makedirs(SHOTS, exist_ok=True)
    work = tempfile.mkdtemp(prefix="mts-uifinal-")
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
    upd_dir = os.environ["MATTDAEMON_UPDATES_DIR"]
    httpd = ThreadingHTTPServer(("127.0.0.1", FEED_PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env = dict(os.environ, MTS_REPO_ROOTS=home, TERMINAL_HOME=home,
               MATTDAEMON_UPDATE_FEED="http://127.0.0.1:%d/latest" % FEED_PORT,
               MATTDAEMON_BUG_URL="http://127.0.0.1:1/bugs",
               MATTDAEMON_UPDATE_NO_QUIT="1", MATTDAEMON_OPEN_CMD="true")
    env.pop("MATTDAEMON_APP_PATH", None)
    log_path = os.path.join(work, "engine.log")
    log = open(log_path, "w")
    base = "http://127.0.0.1:%d" % ENGINE_PORT
    engine = [None]

    def api(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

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

    def start(name):
        return api("/api/terminal/start", {"name": name, "autostart": False})["session"]["id"]

    try:
        if not start_engine():
            print("FAIL: the engine did not come up")
            return 1
        sids = [start(n) for n in ("alpha", "beta")]

        print("\nWORKTREE NAMES: THE ENGINE")
        import terminal_worktree as W
        check(W.slugify("wt/foo") == "foo" and W.branch_name(W.slugify("wt/foo")) == "wt/foo",
              "'wt/foo' is branch wt/foo, not wt/wt-foo")
        check(W.slugify("WT/Email Fix") == "email-fix" and W.slugify("wt/wt/x") == "x",
              "any case, and a doubled prefix")
        check(W.slugify("wt-foo") == "wt-foo" and W.slugify("a/wt/b") == "a-wt-b",
              "only a leading 'wt/' is the prefix")
        try:
            W.slugify("wt/")
            bare = False
        except W.WorktreeError:
            bare = True
        check(bare, "'wt/' alone is refused like any name without letters")
        j = api("/api/terminal/worktree/create", {"name": "wt/foo", "host": "local", "repo": repo,
                                                   "base": "HEAD", "count": 1, "autostart": False})
        check(j.get("ok") and j["worktree"]["branch"] == "wt/foo",
              "creating 'wt/foo' makes branch wt/foo (%s)" % (j.get("worktree") or j.get("error")))

        udd = os.path.join(work, "chrome-profile")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                udd, executable_path=_chromium() or None, headless=True,
                viewport={"width": 1280, "height": 820},
                args=["--remote-debugging-port=%d" % CDP_PORT])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def shot(name):
                page.screenshot(path=os.path.join(SHOTS, name + ".png"))

            def toast_text():
                return page.evaluate("() => [...document.querySelectorAll('.toast')]"
                                     ".map(t => t.textContent).join(' | ')")

            def chip():
                return page.locator("#termChip").inner_text()

            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_selector(".sess .sname", timeout=15000)
            page.wait_for_timeout(800)

            print("\nWORKTREE NAMES: THE PAGE SHOWS THE BRANCH BEFORE CREATE")
            names = ["wt/foo", "WT/Email Fix", "wt/wt/x", "wt-foo", "email fix", "Email!! fix??",
                     "../../etc", "a/b", "  spaced  out  ", "x" * 60, "wt/" + "y" * 57,
                     "a" * 47 + "-b", "a" * 47 + "--bc", "æøå ok", "wt//double"]
            js = page.evaluate("ns => ns.map(n => wtSlug(n).slug)", names)
            py = []
            for n in names:
                try:
                    py.append(W.slugify(n))
                except W.WorktreeError:
                    py.append("")
            check(js == py, "the page's preview and the engine agree on %d names%s"
                  % (len(names), "" if js == py else ": %s" % [(n, a, b) for n, a, b in zip(names, js, py) if a != b]))
            page.click("#btnWt")
            page.wait_for_selector("#wtBackdrop.open")
            page.fill("#wtName", "wt/bar")
            page.dispatch_event("#wtName", "input")
            prev = page.locator("#wtBranch").inner_text()
            check(prev == "Branch: wt/bar", "typing 'wt/bar' shows 'Branch: wt/bar' (%r)" % prev)
            page.fill("#wtName", "")
            page.keyboard.type("z" * 70 + "-long-branch")
            prev = page.locator("#wtBranch").inner_text()
            shot("f3-wt-long-name")
            check("Branch: wt/" + "z" * 48 in prev and "shortened" in prev and "names stop at 60" in prev,
                  "a long name shows the shortened branch and says so (%r)" % prev)
            check(page.evaluate("() => document.getElementById('wtBranch').classList.contains('warn')"),
                  "in the warning colour")
            page.fill("#wtName", "!!!")
            page.dispatch_event("#wtName", "input")
            check("No letters or numbers" in page.locator("#wtBranch").inner_text(),
                  "a name with nothing usable says so before Create")
            page.fill("#wtName", "wt/bar")
            page.dispatch_event("#wtName", "input")
            page.fill("#wtCount", "1")
            if page.is_checked("#wtAuto"):
                page.uncheck("#wtAuto")
            page.click("#wtGo")
            try:
                page.wait_for_function("() => [...document.querySelectorAll('.toast')]"
                                       ".some(t => t.textContent.includes('Worktree wt/bar '))", timeout=20000)
                made = True
            except Exception:
                made = False
            check(made, "Create says 'Worktree wt/bar' (%r)" % toast_text())
            page.click("#btnWt")
            page.wait_for_selector("#wtBackdrop.open")
            check(page.locator("#wtBranch").inner_text() == "", "the preview starts empty when the form opens again")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)

            print("\nAN ENDED SESSION'S DOT IS NOT GREEN")
            ender = start("ender")
            page.evaluate("() => refreshSessions()")
            page.wait_for_selector(".sess[data-s='%s']" % ender, timeout=8000)
            page.evaluate("sid => switchTo(sid)", ender)
            page.wait_for_function("sid => panes[sid] && panes[sid].connected", arg=ender, timeout=10000)
            page.wait_for_timeout(600)
            page.click(".tile.focused .xterm")
            page.keyboard.type("exit")
            page.keyboard.press("Enter")
            page.wait_for_function("sid => panes[sid] && panes[sid].exited", arg=ender, timeout=10000)
            got = page.evaluate("""sid => {
                const row = document.querySelector(".sess[data-s='" + sid + "'] .sdot");
                const head = [...document.querySelectorAll('.tile')].map(t => t.querySelector('.tile-head .sdot'))
                    .filter(Boolean).map(d => d.className);
                return {row: row ? row.className : null, heads: head, cls: dotClass(sid)};
            }""", ender)
            shot("f3-ended-dot")
            check(got["cls"] == "s-offline", "dotClass says offline the moment the exit arrives (%s)" % got["cls"])
            check(got["row"] is None or "s-idle" not in got["row"],
                  "the sidebar row is not green (%s)" % got["row"])
            check(any("s-offline" in h for h in got["heads"]) and not any("s-idle" in h for h in got["heads"]),
                  "nor is its tile head (%s)" % got["heads"])
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_timeout(500)

            print("\nA FEED THAT ANSWERS WITH SOMETHING THAT IS NOT JSON")
            Feed.mode = "garbage"
            page.click("#verLabel")
            page.wait_for_selector("#settingsSheet.open")
            page.click("#setCheckUpdate")
            try:
                page.wait_for_function("() => document.getElementById('updResult').innerText.includes('unexpected')"
                                       " && !document.getElementById('setCheckUpdate').disabled", timeout=20000)
            except Exception:
                pass
            res = page.locator("#updResult").inner_text()
            shot("f3-feed-garbage")
            check("the update server sent something unexpected" in res and "reach" not in res
                  and "JSONDecodeError" not in res, "it says the update server sent something unexpected (%r)" % res)

            print("\nA SKIPPED VERSION: THE LABEL GOES QUIET UNTIL THE SKIP RUNS OUT")
            Feed.mode, Feed.version = "newer", "9.9.0"
            page.click("#setCheckUpdate")
            page.wait_for_function("() => document.getElementById('verLabel').classList.contains('has-update')",
                                   timeout=20000)
            check(page.locator("#verLabel .ver-dot").is_visible(), "v9.9.0 on offer: the label has its dot")
            r = page.evaluate("""() => fetch('/api/update/skip', {method:'POST',
                headers:{'Content-Type':'application/json'}, body: JSON.stringify({version:'9.9.0'})}).then(r => r.json())""")
            check(r.get("ok"), "skipped (%s)" % r)
            page.click("#setCheckUpdate")
            try:
                page.wait_for_function("() => !document.getElementById('verLabel').classList.contains('has-update')",
                                       timeout=20000)
            except Exception:
                pass
            title = page.locator("#verLabel").get_attribute("title") or ""
            check(not page.locator("#verLabel .ver-dot").is_visible(), "after the skip the label has no dot")
            check("skipped" in title, "and its tooltip says skipped (%r)" % title)
            check(not page.evaluate("() => document.querySelector('#setNav [data-pane=\"about\"]').classList.contains('has-update')"),
                  "nor does About & updates in the Settings nav")
            check("You skipped this version" in page.locator("#updResult").inner_text(),
                  "Settings still shows it, as skipped")
            path = os.path.join(upd_dir, "state.json")
            st = json.load(open(path))
            st["skippedAt"] = time.time() - 8 * 24 * 3600      # the week is up
            with open(path, "w") as f:
                json.dump(st, f)
            page.click("#setCheckUpdate")
            try:
                page.wait_for_function("() => document.getElementById('verLabel').classList.contains('has-update')",
                                       timeout=20000)
                again = True
            except Exception:
                again = False
            check(again and page.locator("#verLabel .ver-dot").is_visible(), "a week later the dot is back")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            Feed.mode, Feed.version = "latest", "0.0.1"

            print("\nTHE ENGINE DIES: THE FIRST KEYS ARE NOT LOST SILENTLY")
            page.evaluate("sid => switchTo(sid)", sids[0])
            page.wait_for_function("sid => panes[sid] && panes[sid].connected", arg=sids[0], timeout=10000)
            page.wait_for_timeout(1500)
            check("offline" not in chip().lower(), "the header says ready before (%r)" % chip())
            page.click(".tile.focused .xterm")
            stop_engine()
            t0 = time.time()
            page.keyboard.type("echo EARLY")
            page.keyboard.press("Enter")
            try:
                page.wait_for_function("() => /offline/i.test(document.getElementById('termChip').innerText)",
                                       timeout=2500)
                off = time.time() - t0
            except Exception:
                off = None
            shot("f3-engine-offline-at-once")
            check(off is not None and off < 2.5,
                  "the header says engine offline at once, not after two polls (%s s)"
                  % (None if off is None else round(off, 2)))
            check("was not sent" in toast_text() or "not sent" in toast_text(),
                  "and a toast says what was typed was not sent (%r)" % toast_text())
            check(start_engine(), "the engine comes back")
            try:
                page.wait_for_function("() => !/offline/i.test(document.getElementById('termChip').innerText)",
                                       timeout=20000)
                back = True
            except Exception:
                back = False
            check(back, "and the poll clears it by itself (%r)" % chip())
            page.wait_for_timeout(1500)
            page.click(".tile.focused .xterm")
            page.keyboard.type("echo AFTER_BACK")
            page.keyboard.press("Enter")
            got = ""
            end = time.time() + 8
            while time.time() < end and "AFTER_BACK" not in got:
                got = tmux("capture-pane", "-p", "-t", "web-" + sids[0]).stdout
                time.sleep(0.3)
            check("AFTER_BACK" in got, "typing works again")

            print("\nTHE TMUX SERVER GOES: NO GREEN DOT ON AN ENDED TILE")
            tmux("kill-server")          # our own scratch socket, never mlsterm
            try:
                page.wait_for_function("() => [...document.querySelectorAll('.tile')].some(t => /ended/i.test(t.innerText))",
                                       timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(500)
            heads = page.evaluate("() => [...document.querySelectorAll('.tile.ended .tile-head .sdot')].map(d => d.className)")
            shot("f3-after-tmux-kill")
            check(heads and not any("s-idle" in h for h in heads),
                  "the ended tiles' dots are not green (%s)" % heads)

            check(not errors, "no page errors (%s)" % errors[:3])
            ctx.close()
    finally:
        stop_engine()
        httpd.shutdown()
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
