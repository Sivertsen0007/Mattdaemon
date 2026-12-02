#!/usr/bin/env python3
"""The r5 UI minors, in a real browser against a real engine.

The engine runs from source on 127.0.0.1:8862 with a scratch HOME (its
~/.claude is a throwaway folder; the real one is only ever read, to prove it
was not touched), its own tmux socket and config, and no VPS. The page is
headless Chromium on CDP 9370 with its own profile. It proves:

  R5-3  the lifeboat's account-fallback warning is a notice that stays up
        until dismissed (not a 2.6 s toast) and names the session,
  R5-4  the hooks dot also shows for hooks "changed by you", and a broken
        settings.json is very visible: a red dot even beside an update dot,
        words on the version label, and a red notice that stays until
        dismissed (and is not brought back by the next check),
  R5-5  a failed hooks write says what it means (folder, permission denied,
        nothing changed), never the errno or the temp file name, and the raw
        error is in the engine log,
  R5-7  a remembered vps: session (the active one, in the wall) is dropped
        from the restore when no VPS is configured: no blank "ready" pane,
        no 404s, the empty-wall placeholder instead.

Run: python3 test_sessions_notes_ui.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(HERE, "hooks"))
import testenv  # noqa: E402
SOCKET = testenv.isolate("notesui")
import hookinstall as hi  # noqa: E402
from test_focus import _chromium  # noqa: E402

ENGINE_PORT = int(os.environ.get("MTS_NOTES_PORT", "8862"))
DEAD_PORT = ENGINE_PORT + 1          # the update feed: nothing listens there
CDP_PORT = int(os.environ.get("MTS_NOTES_CDP", "9370"))
SRC = os.path.join(HERE, "hooks")
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def real_claude_state():
    import pwd
    rh = pwd.getpwuid(os.getuid()).pw_dir
    out = {}
    for rel in (".claude/hooks/webterm-state.sh", ".claude/hooks/webloop-stamp.py",
                ".claude/settings.json"):
        try:
            st = os.stat(os.path.join(rh, rel))
            out[rel] = (st.st_size, st.st_mtime_ns)
        except OSError:
            out[rel] = None
    return out


def call(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", ENGINE_PORT, timeout=20)
    hdr = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, json.dumps(body) if body is not None else None, hdr)
    r = conn.getresponse()
    return r.status, json.loads(r.read() or b"null")


def write(p, data, mode=0o755):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)
    os.chmod(p, mode)


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed")
        return 0
    work = tempfile.mkdtemp(prefix="mts-notesui-")
    home = os.path.join(work, "home")
    term = os.path.join(work, "term")
    os.makedirs(home)
    os.makedirs(term)
    real_before = real_claude_state()
    import setup
    setup.save_config({"setupComplete": True, "home": term})
    # Hooks installed, then one changed by the user: state "modified".
    write(hi.settings_path(home), '{\n  "theme": "dark"\n}\n', 0o644)
    hi.install(SRC, home, legacy_bak=False)
    write(os.path.join(hi.hooks_dest(home), "webloop-stamp.py"), b"# my own loop stamp\n")
    env = dict(os.environ, HOME=home, TERMINAL_HOME=term, PYTHONUNBUFFERED="1",
               MATTDAEMON_UPDATE_FEED="http://127.0.0.1:%d/latest" % DEAD_PORT)
    log_path = os.path.join(work, "engine.log")
    log = open(log_path, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"), "--port", str(ENGINE_PORT)],
                            env=env, stdout=log, stderr=log, cwd=HERE)
    udd = tempfile.mkdtemp(prefix="mts-notesui-chrome-")
    try:
        end = time.time() + 30
        while time.time() < end:
            try:
                call("GET", "/api/hooks/status")
                break
            except Exception:
                time.sleep(0.3)
        check(call("GET", "/api/hooks/status")[1]["state"] == "modified",
              "the engine sees the user's changed hook (state modified)")
        base = "http://127.0.0.1:%d" % ENGINE_PORT
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                udd, executable_path=_chromium() or None, headless=True,
                viewport={"width": 900, "height": 700},
                args=["--remote-debugging-port=%d" % CDP_PORT])
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                errors, bad = [], []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("response", lambda r: bad.append(r.url) if r.status == 404 else None)

                print("\nR5-7: A REMEMBERED vps: SESSION WITH NO VPS CONFIGURED")
                # The prefs a page that last showed a box session leaves behind.
                page.add_init_script("""
                  if (!sessionStorage.getItem('seeded')) {
                    sessionStorage.setItem('seeded', '1');
                    localStorage.setItem('mts.active', JSON.stringify('vps:72b5b4206816'));
                    localStorage.setItem('mts.tiles', JSON.stringify(['vps:72b5b4206816', null, null, null]));
                    localStorage.setItem('mts.layout', JSON.stringify(1));
                  }""")
                page.goto(base + "/", wait_until="domcontentloaded")
                page.wait_for_function("() => document.getElementById('termPlaceholder')"
                                       " && getComputedStyle(document.getElementById('termPlaceholder')).display !== 'none'",
                                       timeout=15000)
                time.sleep(2.5)
                check(page.locator("#termPlaceholder").is_visible()
                      and "No session" in page.locator("#termPlaceholder").inner_text(),
                      "the wall is empty: 'No session - create one to begin.'")
                check(page.locator(".xterm").count() == 0, "no blank terminal pane for the vps: id")
                check("vps:" not in page.title(), "the title does not name it (%r)" % page.title())
                check(not [u for u in bad if "/api/terminal/" in u],
                      "no 404s from the engine (%s)" % bad[:3])
                tiles = page.evaluate("() => JSON.parse(localStorage.getItem('mts.tiles'))")
                check(not any(t and t.startswith("vps:") for t in tiles),
                      "and the saved wall no longer holds it (%s)" % tiles)

                print("\nR5-4: THE HOOKS DOT FOR 'CHANGED BY YOU'")
                page.wait_for_function("() => document.getElementById('verLabel').classList.contains('hooks-stale')",
                                       timeout=10000)
                check(page.locator("#verLabel .hooks-dot").is_visible(),
                      "a changed hook gets the small dot on the version label")
                check(page.locator("#verLabel .hooks-dot").get_attribute("title") == "Status hooks changed by you",
                      "titled 'Status hooks changed by you'")
                check(not page.locator("#verLabel .hooks-warn").is_visible() and page.locator(".note").count() == 0,
                      "no alarm for it: no words on the label, no notice")

                print("\nR5-4: A BROKEN settings.json IS VERY VISIBLE")
                write(hi.settings_path(home), "{ not json", 0o644)
                page.evaluate("() => fetchHooks().then(noteHooks)")
                page.wait_for_function("() => document.getElementById('verLabel').classList.contains('hooks-broken')",
                                       timeout=10000)
                dot_bg = page.evaluate("() => getComputedStyle(document.querySelector('#verLabel .hooks-dot')).backgroundColor")
                check(page.locator("#verLabel .hooks-dot").is_visible() and dot_bg == "rgb(255, 95, 87)",
                      "a red dot on the version label (%s)" % dot_bg)
                check(page.locator("#verLabel .hooks-warn").is_visible()
                      and page.locator("#verLabel .hooks-warn").inner_text() == "status dots off",
                      "and words on it: 'status dots off'")
                note = page.locator(".note.bad")
                check(note.count() == 1 and "not valid JSON" in note.inner_text()
                      and "no session shows its status" in note.inner_text(),
                      "a red notice says why and what it means (%r)"
                      % (note.inner_text()[:140] if note.count() else None))
                page.evaluate("() => document.getElementById('verLabel').classList.add('has-update')")
                check(page.locator("#verLabel .hooks-dot").is_visible(),
                      "the red dot shows even beside an app update dot")
                page.evaluate("() => document.getElementById('verLabel').classList.remove('has-update')")
                time.sleep(3.0)
                check(page.locator(".note.bad").is_visible(), "the notice is still up 3 s later")
                page.locator(".note.bad .note-x").click()
                check(page.locator(".note.bad").count() == 0, "Dismiss takes it away")
                page.evaluate("() => fetchHooks().then(noteHooks)")
                time.sleep(0.8)
                check(page.locator(".note.bad").count() == 0
                      and page.locator("#verLabel .hooks-warn").is_visible(),
                      "the next check does not bring the notice back; the label still says it")
                page.screenshot(path=os.path.join(work, "broken.png"))

                print("\nR5-5: A FAILED HOOKS WRITE, IN WORDS")
                # Out of date (an entry gone from settings.json), with the
                # hooks folder read-only: the update cannot write there.
                s = json.loads(json.dumps({"theme": "dark"}))
                write(hi.settings_path(home), json.dumps(s, indent=2) + "\n", 0o644)
                hi.install(SRC, home, legacy_bak=False)
                st = json.load(open(hi.settings_path(home)))
                st["hooks"].pop("SubagentStart", None)
                write(hi.settings_path(home), json.dumps(st, indent=2) + "\n", 0o644)
                # And an older webterm-state.sh of ours, so the scripts need
                # writing too (the oldest committed version that differs).
                cur = hi.sha256_file(os.path.join(SRC, "webterm-state.sh"))
                commits = subprocess.run(["git", "-C", SRC, "log", "--format=%H", "--", "webterm-state.sh"],
                                         capture_output=True, text=True).stdout.split()
                for c in reversed(commits):
                    b = subprocess.run(["git", "-C", SRC, "show", "%s:./webterm-state.sh" % c],
                                       capture_output=True).stdout
                    if b and hi.sha256_bytes(b) != cur:
                        write(os.path.join(hi.hooks_dest(home), "webterm-state.sh"), b)
                        break
                os.chmod(hi.hooks_dest(home), 0o555)
                try:
                    page.click("#verLabel")
                    page.wait_for_selector("#hooksUpdate", timeout=10000)
                    check(page.locator(".note.bad").count() == 0
                          and not page.locator("#verLabel .hooks-warn").is_visible(),
                          "settings.json fixed: the broken state clears by itself")
                    page.click("#hooksUpdate")
                    page.wait_for_selector("#hooksOutcome", timeout=15000)
                    out = page.locator("#hooksOutcome").inner_text()
                finally:
                    os.chmod(hi.hooks_dest(home), 0o755)
                check("could not write ~/.claude/hooks (permission denied)" in out
                      and "nothing was changed" in out,
                      "the page says which folder, why, and that nothing changed (%r)" % out)
                check("Errno" not in out and ".tmp" not in out and home not in out,
                      "no errno, no temp file name, no home path")
                time.sleep(0.3)
                logtxt = open(log_path, errors="replace").read()
                check("hooks update failed" in logtxt and "Errno 13" in logtxt,
                      "the raw error is in the engine log")
                page.click("#settingsClose")

                print("\nR5-3: THE ACCOUNT-FALLBACK WARNING STAYS UP AND NAMES THE SESSION")
                answer = {"ok": True, "restored": [], "failed": [],
                          "moved": {"vps:aa1": "loc1", "vps:bb2": "loc2"},
                          "warnings": ['"Box build": The Claude account it ran on (ZZ) is not set up on '
                                       'this Mac, so it continues on the main account (Main).'],
                          "notices": [{"sid": "loc1", "name": "Box build",
                                       "text": "The Claude account it ran on (ZZ) is not set up on this "
                                               "Mac, so it continues on the main account (Main)."}]}
                page.route("**/api/terminal/lifeboat/restore",
                           lambda route: route.fulfill(status=200, content_type="application/json",
                                                       body=json.dumps(answer)))
                page.evaluate("() => lifeboatAct('restore', ['vps:aa1', 'vps:bb2'])")
                page.wait_for_selector(".note", timeout=5000)
                txt = page.locator(".note").first.inner_text()
                check('Session "Box build" changed Claude account' in txt and "(ZZ)" in txt
                      and "main account (Main)" in txt,
                      "a notice names the session and says which account (%r)" % txt)
                check("Restored 2 sessions" in page.locator("#toast").inner_text(),
                      "the toast stays short: %r" % page.locator("#toast").inner_text())
                time.sleep(4.0)
                check(page.locator(".note").count() == 1 and page.locator(".note").is_visible(),
                      "4 s later (the toast long gone) the notice is still up")
                box = page.locator(".note").bounding_box()
                side = page.locator("aside").bounding_box() if page.locator("aside").count() else None
                check(box and box["x"] + box["width"] <= 900 and (not side or box["x"] >= side["x"] + side["width"]),
                      "at 900 px it sits clear of the sidebar (%s)" % box)
                page.screenshot(path=os.path.join(work, "lifeboat-note.png"))
                page.locator(".note .note-x").click()
                check(page.locator(".note").count() == 0, "and Dismiss takes it away")
                check(not errors, "no page errors (%s)" % errors[:2])
            finally:
                ctx.close()
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        shutil.rmtree(udd, ignore_errors=True)
        try:
            os.chmod(hi.hooks_dest(home), 0o755)
        except OSError:
            pass
        shutil.rmtree(work, ignore_errors=True)
    check(real_claude_state() == real_before, "the real ~/.claude was not touched")
    print("\n%d checks passed, %d failed" % (passed, failed) if not failed
          else "\n%d checks FAILED, %d passed" % (failed, passed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
