#!/usr/bin/env python3
"""The status hooks travel with the app and are offered as an update, never
installed silently.

An in-app update swaps the .app and nothing else, so before this a user who
updated through Settings kept the old hooks in ~/.claude for ever. Now the app
carries hooks/ (both scripts, install.sh and hookinstall.py, the one
implementation behind all of them) and the engine compares ~/.claude with it.
Every HOME here is a scratch folder; the real ~/.claude is only ever read (its
mtimes, to prove it was not touched). It proves:

  each state: not installed, up to date, out of date (an older script of ours,
    or an entry missing from settings.json), changed by the user, broken
    settings.json,
  Update backs up the files and settings.json (timestamped, under
    Library/Application Support/MLSuiteTerminal/hook-backups/) and then
    installs, keeping every other entry in settings.json,
  a hook the user changed is not overwritten without an explicit force,
  a test can never write the real ~/.claude,
  install.sh is a thin wrapper over the same module, and build.sh bundles it
    with a manifest that knows the older versions,
  the engine: GET /api/hooks/status, POST /api/hooks/update, and a cross-origin
    POST gets 403 and changes nothing,
  the page (headless Chromium, CDP 9362, its own profile): the version label's
    dot, "Status hooks out of date" with Update hooks, the report afterwards,
    and the second yes a changed hook needs.

Run: python3 test_hooks_update.py
"""
import glob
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
SOCKET = testenv.isolate("hooksupd")
import hookinstall as hi  # noqa: E402

ENGINE_PORT = 8826
DEAD_PORT = 8827          # the update feed: nothing listens, so no GitHub call
CDP_PORT = 9362
SRC = os.path.join(HERE, "hooks")
passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


def read(p, mode="r"):
    try:
        with open(p, mode) as f:
            return f.read()
    except OSError:
        return None


def real_home():
    import pwd
    return pwd.getpwuid(os.getuid()).pw_dir


def real_state():
    out = {}
    for rel in (".claude/hooks/webterm-state.sh", ".claude/hooks/webloop-stamp.py",
                ".claude/settings.json", "Library/Application Support/MLSuiteTerminal/hook-backups"):
        try:
            st = os.stat(os.path.join(real_home(), rel))
            out[rel] = (st.st_size, st.st_mtime_ns)
        except OSError:
            out[rel] = None
    return out


def old_version(name):
    """The oldest committed version of hooks/<name> that differs from today's."""
    cur = hi.sha256_file(os.path.join(SRC, name))
    commits = subprocess.run(["git", "-C", SRC, "log", "--format=%H", "--", name],
                             capture_output=True, text=True).stdout.split()
    for c in reversed(commits):
        b = subprocess.run(["git", "-C", SRC, "show", "%s:./%s" % (c, name)], capture_output=True).stdout
        if b and hi.sha256_bytes(b) != cur:
            return b
    return None


def write(p, data, mode=0o755):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)
    os.chmod(p, mode)


def settings(home):
    return json.loads(read(hi.settings_path(home)))


USER_SETTINGS = ('{\n    "theme": "blå",\n    "permissions": {"allow": ["Bash(ls)"]},\n'
                 '    "hooks": {\n        "Stop": [{"matcher": "", "hooks": [{"type": "command", '
                 '"command": "my-own-stop.sh"}]}],\n        "PreCompact": [{"matcher": "", "hooks": '
                 '[{"type": "command", "command": "my-precompact.sh"}]}]\n    }\n}\n')


def user_kept(home):
    s = settings(home)
    stop = [h["command"] for e in s["hooks"]["Stop"] for h in e["hooks"]]
    return (s.get("theme") == "blå" and s.get("permissions") == {"allow": ["Bash(ls)"]}
            and "my-own-stop.sh" in stop
            and s["hooks"].get("PreCompact") == [{"matcher": "", "hooks": [
                {"type": "command", "command": "my-precompact.sh"}]}]
            and "blå" in read(hi.settings_path(home)))


def backups(home):
    root = hi.backups_root(home)
    return sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d))


def call(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", ENGINE_PORT, timeout=20)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if data is not None else {}
    h.update(headers or {})
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw


class held_lock:
    """Hold the hooks update lock the way a concurrent update would."""
    def __init__(self, home):
        self.path = os.path.join(hi.backups_root(home), ".lock")

    def __enter__(self):
        import fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        import fcntl
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _chromium():
    rh = real_home()
    for pat in (rh + "/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                "chrome-headless-shell-mac-*/chrome-headless-shell",
                rh + "/Library/Caches/ms-playwright/chromium-*/"
                "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"):
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return ""


def unit(work):
    old_state, old_loop = old_version("webterm-state.sh"), old_version("webloop-stamp.py")
    check(old_state is not None, "git has an older webterm-state.sh to stand in for an old install")

    print("\nEACH STATE")
    h = os.path.join(work, "h1")
    os.makedirs(h)
    st = hi.status(SRC, h)
    check(st["state"] == "not_installed" and st["missingEntries"] == 11,
          "an empty HOME: not installed (%s, %d entries missing)" % (st["state"], st["missingEntries"]))
    write(hi.settings_path(h), USER_SETTINGS, 0o644)
    hi.install(SRC, h, legacy_bak=False)
    st = hi.status(SRC, h)
    check(st["state"] == "up_to_date" and st["files"] == {"webterm-state.sh": "current",
                                                          "webloop-stamp.py": "current"},
          "after an install: up to date")
    check(user_kept(h), "the install kept the user's own entries, indentation-independent, non-ASCII as is")
    write(os.path.join(hi.hooks_dest(h), "webterm-state.sh"), old_state)
    st = hi.status(SRC, h)
    check(st["state"] == "out_of_date" and st["files"]["webterm-state.sh"] == "old",
          "an older webterm-state.sh of ours: out of date (%s)" % st["files"])
    hi.install(SRC, h, legacy_bak=False)
    s = settings(h)
    s["hooks"]["SubagentStart"] = []
    write(hi.settings_path(h), json.dumps(s, indent=4, ensure_ascii=False) + "\n", 0o644)
    st = hi.status(SRC, h)
    check(st["state"] == "out_of_date" and st["missingEvents"] == ["SubagentStart"],
          "current scripts but an entry gone from settings.json: out of date (%s)" % st["missingEvents"])
    os.remove(os.path.join(hi.hooks_dest(h), "webloop-stamp.py"))
    check(hi.status(SRC, h)["state"] == "out_of_date", "one of the two scripts missing: out of date")
    write(os.path.join(hi.hooks_dest(h), "webloop-stamp.py"), b"# my own loop stamp\n")
    st = hi.status(SRC, h)
    check(st["state"] == "modified" and st["modifiedFiles"] == ["webloop-stamp.py"],
          "a script that is no version of ours: modified by the user (%s)" % st["modifiedFiles"])

    print("\nA HOOK THE USER CHANGED IS NOT OVERWRITTEN WITHOUT FORCE")
    before_set = read(hi.settings_path(h))
    r = hi.update(SRC, h)
    check(not r["ok"] and r.get("needsForce") and "webloop-stamp.py" in r["error"],
          "update() refuses and says why: %s" % r.get("error"))
    check(read(os.path.join(hi.hooks_dest(h), "webloop-stamp.py")) == "# my own loop stamp\n"
          and read(hi.settings_path(h)) == before_set and backups(h) == [],
          "nothing written: the user's script, settings.json, and no backup made")
    r = hi.update(SRC, h, force=True)
    bk = backups(h)
    check(r["ok"] and len(bk) == 1 and read(os.path.join(bk[0], "webloop-stamp.py")) == "# my own loop stamp\n"
          and read(os.path.join(bk[0], "settings.json")) == before_set,
          "with force=True: the user's version and settings.json are backed up first")
    check(hi.status(SRC, h)["state"] == "up_to_date" and user_kept(h)
          and any("webloop-stamp.py" in c for c in r["changed"]),
          "then replaced and wired; the report names what changed (%s)" % r["changed"])

    print("\nUPDATE: BACKUP, INSTALL, REPORT")
    h2 = os.path.join(work, "h2")
    write(hi.settings_path(h2), USER_SETTINGS, 0o644)
    write(os.path.join(hi.hooks_dest(h2), "webterm-state.sh"), old_state)
    if old_loop:
        write(os.path.join(hi.hooks_dest(h2), "webloop-stamp.py"), old_loop)
    else:
        shutil.copy(os.path.join(SRC, "webloop-stamp.py"), os.path.join(hi.hooks_dest(h2), "webloop-stamp.py"))
    check(hi.status(SRC, h2)["state"] == "out_of_date", "an old install, as an in-app update leaves it: out of date")
    r = hi.update(SRC, h2)
    bk = backups(h2)
    root = os.path.join(h2, "Library", "Application Support", "MLSuiteTerminal", "hook-backups")
    check(r["ok"] and len(bk) == 1 and os.path.dirname(bk[0]) == root
          and len(os.path.basename(bk[0])) >= 15 and os.path.basename(bk[0])[:8].isdigit(),
          "backed up into a timestamped folder under hook-backups/ (%s)" % r.get("backup"))
    check(read(os.path.join(bk[0], "webterm-state.sh"), "rb") == old_state
          and read(os.path.join(bk[0], "settings.json")) == USER_SETTINGS,
          "the backup holds the old script and settings.json exactly as they were")
    check(hi.status(SRC, h2)["state"] == "up_to_date" and user_kept(h2),
          "installed: up to date, and settings.json keeps the user's other entries")
    check("Restart your Claude sessions" in r["message"] and r["changed"]
          and not [x for x in os.listdir(hi.claude_dir(h2)) if ".bak-" in x or x.endswith(".tmp")],
          "the report says to restart Claude sessions; no stray .bak or temp file next to settings.json")
    r2 = hi.update(SRC, h2)
    check(r2["ok"] and r2["changed"] == [] and len(backups(h2)) == 1,
          "a second update: already up to date, nothing backed up or written")

    print("\nA FAILED WRITE SAYS WHAT IT MEANS (r5 R5-5)")
    h5 = os.path.join(work, "h5")
    write(hi.settings_path(h5), USER_SETTINGS, 0o644)
    write(os.path.join(hi.hooks_dest(h5), "webterm-state.sh"), old_state)
    shutil.copy(os.path.join(SRC, "webloop-stamp.py"), os.path.join(hi.hooks_dest(h5), "webloop-stamp.py"))
    before5 = read(os.path.join(hi.hooks_dest(h5), "webterm-state.sh"), "rb")
    os.chmod(hi.hooks_dest(h5), 0o555)
    import io as _io
    import contextlib as _cl
    logged = _io.StringIO()
    try:
        with _cl.redirect_stderr(logged):
            r = hi.update(SRC, h5)
    finally:
        os.chmod(hi.hooks_dest(h5), 0o755)
    err = r.get("error") or ""
    check(not r["ok"] and err.startswith("could not write ~/.claude/hooks (permission denied)")
          and err.endswith("nothing was changed"),
          "a read-only hooks folder: a plain message (%r)" % err)
    check("Errno" not in err and ".tmp" not in err and h5 not in err,
          "with no errno, no temp file name and no home path in it")
    check("Errno 13" in logged.getvalue() or "PermissionError" in logged.getvalue(),
          "the raw error goes to the log (%r)" % logged.getvalue()[:120])
    check(read(os.path.join(hi.hooks_dest(h5), "webterm-state.sh"), "rb") == before5,
          "and the old script is still there, as the message says")

    print("\nBROKEN settings.json STOPS EVERYTHING")
    h4 = os.path.join(work, "h4")
    write(hi.settings_path(h4), '{"theme": ', 0o644)
    write(os.path.join(hi.hooks_dest(h4), "webterm-state.sh"), old_state)
    st = hi.status(SRC, h4)
    r = hi.update(SRC, h4, force=True)
    check(st["state"] == "error" and not r["ok"] and read(hi.settings_path(h4)) == '{"theme": '
          and read(os.path.join(hi.hooks_dest(h4), "webterm-state.sh"), "rb") == old_state,
          "state error, and even a forced update writes nothing (%s)" % st["error"])

    print("\nA TEST NEVER WRITES THE REAL ~/.claude")
    before = real_state()
    r = hi.update(SRC, real_home(), force=True)
    try:
        hi.install(SRC, real_home())
        refused = False
    except RuntimeError:
        refused = True
    check(not r["ok"] and "scratch HOME" in r["error"] and refused and real_state() == before,
          "update() and install() refuse the real home under MTS_TEST")

    print("\nONE IMPLEMENTATION: install.sh, install-test.sh, build.sh")
    sh = read(os.path.join(SRC, "install.sh"))
    code = [l for l in sh.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    check(len(code) <= 3 and "hookinstall.py\" install" in sh and "json" not in "\n".join(code),
          "hooks/install.sh only runs hookinstall.py install (%d line(s) of code)" % len(code))
    check("bash hooks/install.sh" in read(os.path.join(HERE, "install-test.sh")),
          "install-test.sh installs through hooks/install.sh")
    h3 = os.path.join(work, "h3")
    write(hi.settings_path(h3), USER_SETTINGS, 0o644)
    r = subprocess.run(["bash", os.path.join(SRC, "install.sh")], env=dict(os.environ, HOME=h3),
                       capture_output=True, text=True, timeout=60)
    check(r.returncode == 0 and hi.status(SRC, h3)["state"] == "up_to_date" and user_kept(h3)
          and "Restart Claude Code sessions" in r.stdout,
          "install.sh in a scratch HOME leaves exactly what the app's check calls up to date")
    build = read(os.path.join(HERE, "macapp", "build.sh"))
    check(all(x in build for x in ("../hooks/$f", "hookinstall.py manifest", "import", "hookinstall"))
          and "webterm-state.sh webloop-stamp.py install.sh hookinstall.py" in build,
          "build.sh copies hooks/ into the bundle, writes the manifest and checks it imports")
    bundle = os.path.join(work, "Resources", "hooks")
    os.makedirs(bundle)
    for f in ("webterm-state.sh", "webloop-stamp.py", "install.sh", "hookinstall.py"):
        shutil.copy(os.path.join(SRC, f), bundle)
    r = subprocess.run([sys.executable, os.path.join(SRC, "hookinstall.py"), "manifest",
                        os.path.join(bundle, "manifest.json"), "--version", "9.9.9"],
                       capture_output=True, text=True, timeout=60)
    m = json.loads(read(os.path.join(bundle, "manifest.json")) or "{}")
    check(r.returncode == 0 and m.get("version") == "9.9.9"
          and hi.sha256_bytes(old_state) in m["known"]["webterm-state.sh"]
          and m["files"]["webterm-state.sh"] == hi.sha256_file(os.path.join(SRC, "webterm-state.sh")),
          "the manifest: today's hashes, and the older versions from git (%d known)"
          % sum(len(v) for v in m.get("known", {}).values()))
    # A bundle away from git (as in the .app): the manifest is what tells old from changed.
    check(hi.load_manifest(bundle)["version"] == "9.9.9"
          and hi.status(bundle, h2)["state"] == "up_to_date", "a bundle reads its own manifest")
    write(os.path.join(hi.hooks_dest(h2), "webterm-state.sh"), old_state)
    check(hi.status(bundle, h2)["state"] == "out_of_date",
          "and with it an older script is 'out of date', not 'changed by you', without git")
    with open(os.path.join(bundle, "webterm-state.sh"), "a") as f:
        f.write("\n# edited after the build\n")
    check(hi.load_manifest(bundle)["version"] == "",
          "a manifest that no longer matches the files next to it is not trusted")

    print("\nNO GIT HISTORY FAILS THE BUILD")
    # The bundle copy is outside any git checkout: git knows no older version.
    env = {k: v for k, v in os.environ.items() if k != "MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY"}
    out = os.path.join(work, "m-nogit.json")
    r = subprocess.run([sys.executable, os.path.join(bundle, "hookinstall.py"), "manifest", out,
                        "--version", "9.9.9"], env=env, capture_output=True, text=True, timeout=60)
    check(r.returncode != 0 and "MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY" in r.stderr and not os.path.exists(out),
          "hookinstall.py manifest outside git: exits %d, says why, writes nothing" % r.returncode)
    r = subprocess.run([sys.executable, os.path.join(bundle, "hookinstall.py"), "manifest", out,
                        "--version", "9.9.9"], env=dict(env, MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY="1"),
                       capture_output=True, text=True, timeout=60)
    m = json.loads(read(out) or "{}")
    check(r.returncode == 0 and m.get("known") == {"webterm-state.sh": [], "webloop-stamp.py": []},
          "with MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY=1 it builds anyway, with 0 older versions")
    check("if ! python3 ../hooks/hookinstall.py manifest" in build and "exit 1" in build
          and "set -euo pipefail" in build,
          "build.sh stops when the manifest step fails")


def engine(work):
    import setup
    home = os.path.join(work, "eh")
    os.makedirs(home)
    term = os.path.join(work, "term")
    os.makedirs(term)
    setup.save_config({"setupComplete": True, "home": term})
    env = dict(os.environ, HOME=home, TERMINAL_HOME=term, PYTHONUNBUFFERED="1",
               MATTDAEMON_UPDATE_FEED="http://127.0.0.1:%d/latest" % DEAD_PORT)
    env.pop("MATTDAEMON_HOOK_BACKUPS_DIR", None)
    log = open(os.path.join(work, "engine.log"), "w")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"), "--port", str(ENGINE_PORT)],
                            env=env, stdout=log, stderr=log, cwd=HERE)
    end = time.time() + 30
    while time.time() < end:
        try:
            call("GET", "/api/hooks/status")
            break
        except Exception:
            time.sleep(0.3)
    return proc, home


def http_tests(home, work):
    print("\nTHE ENGINE")
    code, st = call("GET", "/api/hooks/status")
    check(code == 200 and st.get("state") == "not_installed" and st.get("hooksDir") == "~/.claude/hooks",
          "GET /api/hooks/status reads the engine's HOME: not installed (%s)" % st.get("state"))
    elog = read(os.path.join(work, "engine.log")) or ""
    check("Status hooks: not installed" in elog, "the engine says so once on start, in its log")
    code, _ = call("GET", "/api/hooks/status", headers={"Host": "evil.example"})
    check(code == 403, "a DNS-rebound Host is refused (%d)" % code)
    for hdr in ({"Origin": "http://evil.example"}, {"Origin": "null"},
                {"Origin": "http://127.0.0.1:%d" % DEAD_PORT}, {"Sec-Fetch-Site": "cross-site"}):
        code, r = call("POST", "/api/hooks/update", {"force": True}, hdr)
        check(code == 403 and not os.path.exists(hi.claude_dir(home)),
              "cross-origin POST %s: 403, nothing written" % hdr)
    conn = http.client.HTTPConnection("127.0.0.1", ENGINE_PORT, timeout=20)
    conn.request("POST", "/api/hooks/update", body=b'{"force":true}', headers={"Content-Type": "text/plain"})
    code = conn.getresponse().status
    conn.close()
    check(code == 415 and not os.path.exists(hi.claude_dir(home)), "a text/plain POST: 415, nothing written")
    code, r = call("POST", "/api/hooks/update", {}, {"Origin": "http://127.0.0.1:%d" % ENGINE_PORT})
    check(code == 200 and r.get("ok") and r["status"]["state"] == "up_to_date"
          and "Restart your Claude sessions" in r.get("message", ""),
          "the app's own POST installs and reports (%s)" % r.get("changed"))
    for body in ("[1]", "3", '"x"', "null"):
        for route in ("/api/hooks/update", "/api/update/skip"):
            conn = http.client.HTTPConnection("127.0.0.1", ENGINE_PORT, timeout=20)
            conn.request("POST", route, body=body.encode(), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            code, raw = resp.status, resp.read()
            conn.close()
            check(code == 400 and b"JSON object" in raw, "POST %s %s: 400, not a crash" % (route, body))
    code, st = call("GET", "/api/hooks/status")
    check(code == 200 and st.get("state") == "up_to_date", "the engine is still answering after them")
    write(os.path.join(hi.hooks_dest(home), "webterm-state.sh"), old_version("webterm-state.sh"))
    with held_lock(home):
        code, r = call("POST", "/api/hooks/update", {})
    check(code == 409 and r.get("busy")
          and r.get("status", {}).get("state") == "out_of_date",
          "while another update holds the lock: 409 busy, with the current status")
    write(os.path.join(hi.hooks_dest(home), "webterm-state.sh"), b"# mine\n")
    code, r = call("POST", "/api/hooks/update", {"force": "yes"})
    check(code == 409 and r.get("needsForce") and read(os.path.join(hi.hooks_dest(home), "webterm-state.sh")) == "# mine\n",
          "a changed hook: 409 needsForce, and only force=true (not a truthy string) would replace it")
    # Leave an old install for the page.
    write(os.path.join(hi.hooks_dest(home), "webterm-state.sh"), old_version("webterm-state.sh"))


def ui_tests(home):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP-UI: playwright is not installed")
        return
    shots = os.path.join(tempfile.gettempdir(), "mts-hooks-shots")
    os.makedirs(shots, exist_ok=True)
    base = "http://127.0.0.1:%d" % ENGINE_PORT
    udd = tempfile.mkdtemp(prefix="mts-hooks-chrome-")
    print("\nTHE PAGE")
    n0 = len(backups(home))
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            udd, executable_path=_chromium() or None, headless=True,
            viewport={"width": 1280, "height": 820},
            args=["--remote-debugging-port=%d" % CDP_PORT])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_function("() => document.getElementById('verLabel').classList.contains('hooks-stale')",
                                   timeout=15000)
            check(page.locator("#verLabel .hooks-dot").is_visible()
                  and not page.locator("#verLabel .ver-dot").is_visible(),
                  "out of date: the version label has its small dot (one, not the update's)")
            page.click("#verLabel")
            page.wait_for_selector("#hooksCard", timeout=10000)
            card = page.locator("#hooksCard").inner_text()
            check("Status hooks out of date" in card and "webterm-state.sh: an older version" in card,
                  "Settings > About & updates: 'Status hooks out of date' and what is old")
            check(page.locator("#hooksUpdate").is_visible() and page.locator("#hooksUpdate").inner_text() == "Update hooks",
                  "with an Update hooks button")
            check(hi.status(SRC, home)["state"] == "out_of_date" and len(backups(home)) == n0,
                  "opening Settings changed nothing (no silent update)")
            page.locator("#settingsSheet .card").screenshot(path=os.path.join(shots, "01-out-of-date.png"))
            lock = held_lock(home).__enter__()
            try:
                page.click("#hooksUpdate")
                page.wait_for_selector("#hooksCard.hk-busy", timeout=10000)
                txt = page.locator("#hooksResult").inner_text()
                check("An update is already running" in txt and "did not answer" not in txt
                      and len(backups(home)) == n0,
                      "a click that loses to a running update says so, not 'did not answer'")
                page.locator("#settingsSheet .card").screenshot(path=os.path.join(shots, "01b-busy.png"))
            finally:
                lock.__exit__()
            page.wait_for_function("() => document.getElementById('hooksCard')"
                                   " && !document.getElementById('hooksCard').classList.contains('hk-busy')"
                                   " && !document.getElementById('hooksUpdate').disabled", timeout=10000)
            check(True, "and a moment later it reads the status again: Update hooks is back")
            page.click("#hooksUpdate")
            page.wait_for_selector("#hooksOutcome", timeout=15000)
            out = page.locator("#hooksOutcome").inner_text()
            check("Status hooks updated" in out and "webterm-state.sh: updated" in out
                  and "hook-backups" in out and "Restart your Claude sessions" in out,
                  "one click: what changed, where the backup is, and to restart Claude sessions")
            check(hi.status(SRC, home)["state"] == "up_to_date" and len(backups(home)) == n0 + 1,
                  "on disk: up to date, one backup")
            page.wait_for_function("() => !document.getElementById('verLabel').classList.contains('hooks-stale')",
                                   timeout=5000)
            check(not page.locator("#verLabel .hooks-dot").is_visible(), "the label's dot is gone")
            page.locator("#settingsSheet .card").screenshot(path=os.path.join(shots, "02-updated.png"))

            write(os.path.join(hi.hooks_dest(home), "webloop-stamp.py"), b"# my own\n")
            page.click("#settingsClose")
            page.click("#verLabel")
            page.wait_for_function("() => document.getElementById('hooksCard')"
                                   " && document.getElementById('hooksCard').dataset.state === 'modified'",
                                   timeout=10000)
            card = page.locator("#hooksCard").inner_text()
            check("Status hooks changed by you" in card and "webloop-stamp.py" in card
                  and page.locator("#hooksUpdate").count() == 0,
                  "a changed hook: said so, and no plain Update hooks button")
            # r5 R5-4: a changed hook does get the small dot (it can make the
            # status dots wrong), titled for what it is; no alarm words.
            check(page.locator("#verLabel .hooks-dot").is_visible()
                  and page.locator("#verLabel .hooks-dot").get_attribute("title") == "Status hooks changed by you"
                  and not page.locator("#verLabel .hooks-warn").is_visible(),
                  "and the small dot for it, titled 'changed by you'")
            page.click("#hooksReplace")
            page.wait_for_selector("#hooksReplaceYes", timeout=5000)
            check(read(os.path.join(hi.hooks_dest(home), "webloop-stamp.py")) == "# my own\n",
                  "the first click only asks; the user's hook is still there")
            page.locator("#settingsSheet .card").screenshot(path=os.path.join(shots, "03-modified-confirm.png"))
            page.click("#hooksReplaceYes")
            page.wait_for_selector("#hooksOutcome", timeout=15000)
            bk = backups(home)
            check(hi.status(SRC, home)["state"] == "up_to_date" and len(bk) == n0 + 2
                  and read(os.path.join(bk[-1], "webloop-stamp.py")) == "# my own\n",
                  "the explicit yes replaces it, after backing the user's version up")
            check(not errors, "no page errors (%s)" % errors[:2])
            print("  screenshots: %s" % shots)
        finally:
            ctx.close()
            shutil.rmtree(udd, ignore_errors=True)


def main():
    work = tempfile.mkdtemp(prefix="mts-hooks-")
    real_before = real_state()
    proc = None
    try:
        unit(work)
        proc, home = engine(work)
        http_tests(home, work)
        ui_tests(home)
        print("\nTHE REAL ~/.claude WAS NEVER TOUCHED")
        check(real_state() == real_before, "~/.claude hooks, settings.json and hook-backups: unchanged")
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(work, ignore_errors=True)
    print("\n%d checks passed, %d failed" % (passed, failed) if not failed
          else "\n%d checks FAILED, %d passed" % (failed, passed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
