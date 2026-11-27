#!/usr/bin/env python3
"""Real end-to-end test for in-app updates.

No mocks of the parts that matter: real app bundles signed with the real
"Mattdaemon Local Signing" certificate (and ad-hoc, for the ones that must be
refused), real zips, a real HTTP server standing in for GitHub's releases API,
the real codesign checks, and the real swap script swapping a real bundle.
It proves:

  a newer release is offered, an older one or none is not,
  a download that does not match GitHub's checksum is refused,
  a build signed by any other certificate is refused,
  a build that is not the version the release claims is refused,
  a copy with no certificate of its own is told it cannot self-update,
  a good release is installed: old bundle kept as backup, new one in place,
  the swap waits for the app to quit first,
  a failed swap puts the old app back, and says so where the app can read it,
  a skip is only accepted for the release on offer, and lasts a week,
  the daily check really runs once a day (not every other day),
  roll back puts the kept copy back by the same swap, and refuses a bad one.

Every bundle lives in a temp dir; ~/Applications is never touched.

Run: python3 test_updater.py   (macOS, needs the signing identity on this Mac)
"""
import glob
import hashlib
import importlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
testenv.isolate("updater")

SIGN_ID = os.environ.get("MATTDAEMON_SIGN_ID", "Mattdaemon Local Signing")
BUNDLE_ID = "com.mathiassivertsen.mlsuiteterminal"
ASSET = "Mattdaemon-macOS-arm64.zip"

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def make_app(path, version, sign):
    """A minimal real bundle: Info.plist + a Mach-O executable, signed."""
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(os.path.join(path, "Contents", "MacOS"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "MLSuiteTerminal",
                       "CFBundleName": "Mattdaemon", "CFBundlePackageType": "APPL",
                       "CFBundleShortVersionString": version, "CFBundleVersion": version}, f)
    exe = os.path.join(path, "Contents", "MacOS", "MLSuiteTerminal")
    shutil.copy("/usr/bin/true", exe)
    subprocess.run(["codesign", "--force", "--sign", sign, path],
                   check=True, capture_output=True)


def app_version(path):
    with open(os.path.join(path, "Contents", "Info.plist"), "rb") as f:
        return plistlib.load(f)["CFBundleShortVersionString"]


def zip_app(app, out):
    if os.path.exists(out):
        os.remove(out)
    subprocess.run(["ditto", "-c", "-k", "--keepParent", app, out], check=True)
    with open(out, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Feed:
    """What GitHub's /releases/latest would say. Tests set it per case."""
    release = None          # dict, or None for 404
    files = {}              # url path -> local file
    hits = 0                # how many times /latest was asked


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/latest":
            Feed.hits += 1
            if Feed.release == "garbage":      # a captive portal / proxy page
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html>nope</html>")
                return
            if Feed.release is None:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(Feed.release).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/down":
            self.send_response(504)
            self.end_headers()
            return
        local = Feed.files.get(self.path)
        if not local:
            self.send_response(404)
            self.end_headers()
            return
        with open(local, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def release(base, version, url_path, sha, size, api_path=None):
    rel = {"tag_name": "v" + version, "draft": False, "prerelease": False,
            "body": "- Test notes for %s" % version, "html_url": base + "/page",
            "published_at": "2026-11-09T00:00:00Z",
            "assets": [{"name": ASSET, "size": size, "digest": "sha256:" + sha,
                        "browser_download_url": base + url_path}]}
    if api_path:
        rel["assets"][0]["url"] = base + api_path
    return rel


def wait_job(up, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if up._job["phase"] not in ("downloading", "verifying"):
            return up._job["phase"]
        time.sleep(0.1)
    return "timeout"


def main():
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 0
    ids = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                         capture_output=True, text=True).stdout
    if SIGN_ID not in ids:
        print("SKIP: signing identity %r not on this Mac" % SIGN_ID)
        return 0

    work = tempfile.mkdtemp(prefix="mtd-updtest-")
    apps = os.path.join(work, "Applications")
    os.makedirs(apps)
    installed = os.path.join(apps, "Mattdaemon.app")
    upd_dir = os.path.join(work, "updates")
    fixtures = os.path.join(work, "fixtures")
    os.makedirs(fixtures)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]

    os.environ.update({
        "MATTDAEMON_UPDATE_FEED": base + "/latest",
        "MATTDAEMON_APP_PATH": installed,
        "MATTDAEMON_UPDATES_DIR": upd_dir,
        "MATTDAEMON_UPDATE_NO_QUIT": "1",     # never ask a real app to quit
        "MATTDAEMON_OPEN_CMD": "true",        # and never open one
    })
    import updater as up
    importlib.reload(up)
    cur = up.current_version()
    newer = "%d.%d.%d" % (up.parse_version(cur)[0], up.parse_version(cur)[1] + 1, 0)
    older = "0.0.1"

    def reset():
        up._job.update(phase="idle", progress=0, error=None, version=None)

    # fixtures: the installed copy, a good newer build, and the bad ones
    make_app(installed, cur, SIGN_ID)
    good = os.path.join(fixtures, "good", "Mattdaemon.app")
    make_app(good, newer, SIGN_ID)
    good_zip = os.path.join(fixtures, "good.zip")
    good_sha = zip_app(good, good_zip)
    adhoc = os.path.join(fixtures, "adhoc", "Mattdaemon.app")
    make_app(adhoc, newer, "-")
    adhoc_zip = os.path.join(fixtures, "adhoc.zip")
    adhoc_sha = zip_app(adhoc, adhoc_zip)
    liar = os.path.join(fixtures, "liar", "Mattdaemon.app")
    make_app(liar, "9.9.9", SIGN_ID)
    liar_zip = os.path.join(fixtures, "liar.zip")
    liar_sha = zip_app(liar, liar_zip)
    Feed.files = {"/good.zip": good_zip, "/adhoc.zip": adhoc_zip, "/liar.zip": liar_zip}
    size = lambda p: os.path.getsize(p)

    try:
        print("\nCHECKING (running %s)" % cur)
        Feed.release = None
        st = up.status(force=True)
        check(not st["available"] and not st["error"], "no releases: nothing offered, no error")
        Feed.release = release(base, older, "/good.zip", good_sha, size(good_zip))
        st = up.status(force=True)
        check(not st["available"], "an older release is not offered")
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))
        st = up.status(force=True)
        check(st["available"] and st["latest"] == newer, "a newer release is offered")
        check(st["canInstall"] is True, "a copy signed with the certificate can install it")
        check(st["release"]["notes"].startswith("- Test notes"), "the notes come along")

        print("\nA FEED THAT ANSWERS WITH SOMETHING THAT IS NOT JSON")
        Feed.release = "garbage"
        st = up.status(force=True)
        check(not st["available"] and st["error"] == "the update server sent something unexpected",
              "says the server sent something unexpected, not 'could not reach' (%r)" % st["error"])
        check("JSONDecodeError" not in (st["error"] or "") and "reach" not in (st["error"] or ""),
              "and no exception name reaches the screen")

        print("\nREFUSING WHAT MUST BE REFUSED")
        reset()
        Feed.release = release(base, newer, "/good.zip", "0" * 64, size(good_zip))
        up.status(force=True)
        up.apply_update(app_pid=1, wait=True)
        check(up._job["phase"] == "error" and "checksum" in up._job["error"],
              "a download that does not match the checksum is refused")
        check(app_version(installed) == cur, "and the installed app is untouched")

        reset()
        Feed.release = release(base, newer, "/adhoc.zip", adhoc_sha, size(adhoc_zip))
        up.status(force=True)
        up.apply_update(app_pid=1, wait=True)
        check(up._job["phase"] == "error" and "certificate" in up._job["error"],
              "a build signed by anyone else is refused (%s)" % up._job["error"])
        check(app_version(installed) == cur, "and the installed app is untouched")

        reset()
        Feed.release = release(base, newer, "/liar.zip", liar_sha, size(liar_zip))
        up.status(force=True)
        up.apply_update(app_pid=1, wait=True)
        check(up._job["phase"] == "error" and "says it is" in up._job["error"],
              "a build that is not the version the release claims is refused")

        reset()
        make_app(installed, cur, "-")
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))
        st = up.status(force=True)
        check(st["canInstall"] is False and "ad-hoc" in (st["cannotInstall"] or ""),
              "an ad-hoc copy is told it cannot update itself")
        r = up.apply_update(app_pid=1)
        check(not r["ok"], "and apply refuses for it")
        make_app(installed, cur, SIGN_ID)

        print("\nGITHUB HAVING A BAD MOMENT")
        reset()
        Feed.release = release(base, newer, "/down", good_sha, size(good_zip), api_path="/good.zip")
        up.status(force=True)
        with up._open_download(up._check_cache["release"], pause=0) as r:
            got = r.read()
        check(hashlib.sha256(got).hexdigest() == good_sha,
              "a 504 on the browser link falls back to the API route")
        Feed.release = release(base, newer, "/down", good_sha, size(good_zip), api_path="/down")
        up.status(force=True)
        try:
            up._open_download(up._check_cache["release"], pause=0)
            check(False, "both routes down: the download reports the error")
        except Exception as e:
            check("504" in str(e), "both routes down: the download reports the error")
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))

        print("\nINSTALLING A GOOD RELEASE")
        reset()
        fake_app = subprocess.Popen(["sleep", "30"])   # stands in for the running app
        up.status(force=True)
        r = up.apply_update(app_pid=fake_app.pid, wait=True)
        check(r["ok"] and up._job["phase"] == "installing",
              "download + checks pass, the swap is handed over (%s)" % up._job.get("error"))
        time.sleep(2.5)
        check(app_version(installed) == cur, "the swap waits while the app is still running")
        fake_app.terminate()
        fake_app.wait()
        end = time.time() + 20
        while time.time() < end and app_version(installed) != newer:
            time.sleep(0.2)
        check(app_version(installed) == newer, "after it quits, the new version is installed")
        ok = subprocess.run(["codesign", "--verify", "--deep", "--strict", installed]).returncode == 0
        check(ok, "the installed app's signature is intact")
        backup = os.path.join(upd_dir, "Mattdaemon-previous.app")
        check(os.path.isdir(backup) and app_version(backup) == cur, "the old app is kept as a backup")
        state = json.load(open(os.path.join(upd_dir, "state.json")))
        check(state.get("justUpdated", {}).get("version") == newer,
              "the new copy will say what it was updated to")
        res = up.last_result()
        check(res and res["ok"] and res["version"] == newer and res["kind"] == "update",
              "the swap leaves a result the next engine reads (%s)" % res)
        end = time.time() + 5
        while time.time() < end and up._job["phase"] != "installed":
            time.sleep(0.1)
        check(up._job["phase"] == "installed",
              "an engine still running when the swap ends hears it worked")

        print("\nROLL BACK")
        st = up.status()
        check(st["rollback"] and st["rollback"]["version"] == cur,
              "the kept copy is offered as a roll back (%s)" % st["rollback"])
        check(st["rollback"]["direction"] == "back", "and it says it goes back")
        r = up.rollback(app_pid=999999, wait=True)
        check(r["ok"], "roll back starts (%s)" % r.get("error"))
        end = time.time() + 20
        while time.time() < end and app_version(installed) != cur:
            time.sleep(0.2)
        check(app_version(installed) == cur, "the previous version is back in place")
        ok = subprocess.run(["codesign", "--verify", "--deep", "--strict", installed]).returncode == 0
        check(ok, "with its signature intact")
        check(os.path.isdir(backup) and app_version(backup) == newer,
              "and the copy it replaced is kept, to go forward again")
        time.sleep(0.5)
        res = up.last_result()
        check(res and res["ok"] and res["kind"] == "rollback", "the roll back says it worked")
        check(not os.path.exists(os.path.join(upd_dir, "Mattdaemon-rollback.app")),
              "the staging copy is cleaned up")
        stt = up._load_state()
        check(stt.get("skipped") == cur and isinstance(stt.get("skippedAt"), (int, float)),
              "the version you left is skipped, with the normal expiry (%s)" % stt.get("skipped"))
        check(not glob.glob(backup + ".old-*"), "no moved-aside copy is left behind")
        reset()
        make_app(backup, newer, SIGN_ID)
        st = up.status()
        check(st["rollback"] and st["rollback"]["direction"] == "forward",
              "a kept copy newer than the running one is a way forward, not back")
        with open(os.path.join(backup, "Contents", "MacOS", "MLSuiteTerminal"), "ab") as f:
            f.write(b"tampered")                    # only the executable changes
        check(up.status()["rollback"] is None,
              "a kept copy whose executable changed after it was checked is not offered")
        reset()
        make_app(backup, cur, "-")                      # a kept copy that is not ours
        check(up.status()["rollback"] is None,
              "a kept copy that would fail roll back's checks is not offered")
        r = up.rollback(app_pid=999999)
        check(not r["ok"] and "previous copy" in (r.get("error") or ""),
              "a kept copy that fails the signature check is refused (%s)" % r.get("error"))
        check(app_version(installed) == cur, "and the installed app is untouched")
        shutil.rmtree(backup)
        check(up.status()["rollback"] is None, "no kept copy: no roll back offered")
        r = up.rollback(app_pid=999999)
        check(not r["ok"], "and asking for one anyway is refused")

        print("\nTHE KEPT COPY IS NEVER LOST")
        reset()
        make_app(installed, cur, SIGN_ID)
        make_app(backup, "0.0.7", SIGN_ID)
        script = up._write_swap_script(upd_dir)
        result_file = os.path.join(upd_dir, "result.json")
        r = subprocess.run(["/bin/bash", script, os.path.join(work, "gone.app"), good,
                            backup, "999999", ""], capture_output=True, text=True,
                           env=dict(os.environ, MATTDAEMON_OPEN_CMD="true"))
        check(r.returncode != 0 and app_version(backup) == "0.0.7",
              "the running app cannot be moved: the kept copy is still there")
        r = subprocess.run(["/bin/bash", script, installed, os.path.join(work, "nope.app"),
                            backup, "999999", ""], capture_output=True, text=True,
                           env=dict(os.environ, MATTDAEMON_OPEN_CMD="true"))
        check(r.returncode != 0 and app_version(installed) == cur
              and app_version(backup) == "0.0.7",
              "the new copy fails: the app AND the kept copy are both put back")
        check(not glob.glob(backup + ".old-*"), "and nothing moved aside is left over")
        env = dict(os.environ, MATTDAEMON_OPEN_CMD="true")

        def snapshot():
            """Every path under the updates dir and the Applications dir, with
            size and mtime - except the log, which a swap writes to."""
            out = {}
            for root in (upd_dir, apps):
                for d, dirs, files in os.walk(root):
                    for n in dirs + files:
                        p = os.path.join(d, n)
                        if n == "update.log":
                            continue
                        st_ = os.lstat(p)
                        out[p] = (st_.st_size, st_.st_mtime_ns)
            return out

        print("\nONE SWAP AT A TIME, AND NOTHING ELSE TOUCHES IT")
        reset()
        app_proc = subprocess.Popen(["sleep", "60"])          # the app, still running
        log = open(os.path.join(upd_dir, "update.log"), "a")
        ready = os.path.join(upd_dir, "Mattdaemon-%s.app" % newer)
        subprocess.run(["ditto", good, ready], check=True)
        first = subprocess.Popen(["/bin/bash", script, installed, ready, backup,
                                  str(app_proc.pid), "", "update", newer, cur, result_file],
                                 stdout=log, stderr=log, env=env)
        end = time.time() + 10
        while time.time() < end and up.swap_running() != first.pid:
            time.sleep(0.1)
        check(up.swap_running() == first.pid, "a waiting swap holds the lock with its pid")
        time.sleep(1.5)                                     # past its own tidy-up
        before = snapshot()
        code = ("import sys; sys.path.insert(0, %r); import updater; "
                "updater.status(); updater.status(cached=True); print('ok')" % HERE)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ))
        up.status(cached=True)
        check(r.stdout.strip() == "ok" and snapshot() == before,
              "status() from another process (and this one) changes nothing on disk")
        r = subprocess.run(["/bin/bash", script, installed, good, backup, "999999", "",
                            "update", newer, cur, result_file], capture_output=True,
                           text=True, env=env)
        check(r.returncode == 3 and "still running" in r.stdout and snapshot() == before,
              "a second swap refuses while the first is alive, and changes nothing")
        check(not up.rollback(app_pid=999999)["ok"] and not up.apply_update(app_pid=999999)["ok"],
              "and the engine will not start one either")
        app_proc.terminate()
        app_proc.wait()
        first.wait(timeout=30)
        log.close()
        check(first.returncode == 0 and app_version(installed) == newer
              and app_version(backup) == cur, "the first swap then finishes as normal")
        check(not os.path.exists(os.path.join(upd_dir, "swap.lock")), "and lets go of the lock")
        check(not glob.glob(backup + ".old-*"), "with nothing moved aside left over")
        make_app(installed, cur, SIGN_ID)
        make_app(backup, "0.0.7", SIGN_ID)

        print("\nA LOCK WHOSE PID IS SOMEONE ELSE NOW, OR TOO OLD, IS STALE")
        lock = os.path.join(upd_dir, "swap.lock")
        stranger = subprocess.Popen(["sleep", "60"])      # alive, but not the swap that locked
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write("%d\nThu Jan  1 00:00:00 1970\n" % stranger.pid)
        check(up.swap_running() is None, "a live pid with another start time holds nothing")
        fresh = os.path.join(upd_dir, "Mattdaemon-%s.app" % newer)
        shutil.rmtree(fresh, ignore_errors=True)
        subprocess.run(["ditto", good, fresh], check=True)
        r = subprocess.run(["/bin/bash", script, installed, fresh, backup, "999999", "",
                            "update", newer, cur, result_file], capture_output=True,
                           text=True, env=env)
        check(r.returncode == 0 and "still running" not in r.stdout
              and app_version(installed) == newer, "so the next swap takes the lock over and runs")
        check(not os.path.exists(lock), "and lets go of it")
        make_app(installed, cur, SIGN_ID)
        make_app(backup, "0.0.7", SIGN_ID)
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write("%d\n%s\n" % (stranger.pid, up._proc_started(stranger.pid)))
        check(up.swap_running() == stranger.pid, "the same pid with its own start time still holds it")
        old = time.time() - 16 * 60
        os.utime(lock, (old, old))
        check(up.swap_running() is None, "until the lock is older than 15 minutes")
        fresh = os.path.join(upd_dir, "Mattdaemon-%s.app" % newer)
        shutil.rmtree(fresh, ignore_errors=True)
        subprocess.run(["ditto", good, fresh], check=True)
        r = subprocess.run(["/bin/bash", script, installed, fresh, backup, "999999", "",
                            "update", newer, cur, result_file], capture_output=True,
                           text=True, env=env)
        check(r.returncode == 0 and app_version(installed) == newer,
              "and the swap then treats it as stale too" + ("" if r.returncode == 0 else " " + r.stdout[-400:]))
        stranger.terminate()
        stranger.wait()
        shutil.rmtree(lock, ignore_errors=True)
        make_app(installed, cur, SIGN_ID)
        make_app(backup, "0.0.7", SIGN_ID)

        print("\nLEFTOVERS ARE TIDIED BY THE NEXT SWAP, UNDER ITS LOCK")
        stage = os.path.join(upd_dir, "Mattdaemon-rollback.app")
        make_app(stage, cur, SIGN_ID)
        dead = subprocess.Popen(["true"])
        dead.wait()
        live = subprocess.Popen(["sleep", "60"])
        shutil.move(backup, backup + ".old-%d" % dead.pid)       # a swap that died mid-way
        make_app(backup + ".old-%d" % live.pid, "0.0.5", SIGN_ID)  # one a live process owns
        before = snapshot()
        up.status()
        check(snapshot() == before, "status() leaves the leftovers alone")
        r = subprocess.run(["/bin/bash", script, os.path.join(work, "gone.app"), good,
                            backup, "999999", ""], capture_output=True, text=True, env=env)
        check(not os.path.exists(stage), "the swap removes a leftover Mattdaemon-rollback.app")
        check(app_version(backup) == "0.0.7" and not os.path.exists(backup + ".old-%d" % dead.pid),
              "a kept copy left aside by a dead swap goes back in place")
        check(app_version(backup + ".old-%d" % live.pid) == "0.0.5",
              "one whose pid is alive is never moved")
        live.terminate()
        live.wait()
        shutil.rmtree(backup + ".old-%d" % live.pid)

        print("\nTHE OLD APP CANNOT BE PUT BACK: NOTHING IS DELETED")
        # A stand-in `mv` that fails only for "put the old app back"
        # (the one move whose target is the app's own path).
        shim = os.path.join(work, "shim")
        os.makedirs(shim, exist_ok=True)
        with open(os.path.join(shim, "mv"), "w") as f:
            f.write('#!/bin/bash\n[ "$2" = "$FAIL_MV_DEST" ] && exit 1\nexec /bin/mv "$@"\n')
        os.chmod(os.path.join(shim, "mv"), 0o755)
        r = subprocess.run(["/bin/bash", script, installed, os.path.join(work, "nope.app"),
                            backup, "999999", "", "update", newer, cur, result_file],
                           capture_output=True, text=True,
                           env=dict(env, PATH=shim + ":" + os.environ["PATH"],
                                    FAIL_MV_DEST=installed))
        olds = glob.glob(backup + ".old-*")
        check(r.returncode != 0 and app_version(backup) == cur,
              "the old app is still whole where it was moved to")
        check(len(olds) == 1 and app_version(olds[0]) == "0.0.7",
              "the kept copy is left aside, not put over it")
        lr = up.last_result() or {}
        check(lr.get("ok") is False and "kept at" in (lr.get("message") or ""),
              "and the result says where the old app is (%s)" % lr.get("message"))
        shutil.rmtree(installed, ignore_errors=True)
        os.replace(backup, installed)
        os.replace(olds[0], backup)
        shutil.rmtree(backup)
        up.ack_updated()

        print("\nA FAILED SWAP PUTS THE OLD APP BACK")
        reset()
        make_app(installed, cur, SIGN_ID)
        script = os.path.join(upd_dir, "swap.sh")
        result_file = os.path.join(upd_dir, "result.json")
        with open(os.path.join(upd_dir, "update.log"), "a") as log:   # as the engine runs it
            r = subprocess.run(["/bin/bash", script, installed, os.path.join(work, "nope.app"),
                                backup, "999999", "", "update", newer, cur, result_file],
                               stdout=log, stderr=log,
                               env=dict(os.environ, MATTDAEMON_OPEN_CMD="true"))
        check(r.returncode != 0, "the swap reports failure")
        check(os.path.isdir(installed) and app_version(installed) == cur,
              "and the old app is back in place")
        st = up.status()
        lr = st.get("lastResult") or {}
        check(lr.get("ok") is False and lr.get("version") == newer and lr.get("from") == cur,
              "the failure reaches the app's status, not only update.log (%s)" % lr)
        check("put back" in (lr.get("message") or ""), "with the reason in words")
        check(any("install failed" in l for l in (lr.get("log") or [])),
              "and the last lines of update.log")
        check(not any("rollback: installed" in l for l in (lr.get("log") or [])),
              "only the lines of the swap that failed, not earlier ones")
        up.ack_updated()
        check(up.status().get("lastResult") is None, "once the page has shown it, it is gone")
        r = subprocess.run(["/bin/bash", script, installed, os.path.join(work, "nope.app"),
                            backup, "999999", ""], capture_output=True, text=True,
                           env=dict(os.environ, MATTDAEMON_OPEN_CMD="true"))
        check(r.returncode != 0 and app_version(installed) == cur,
              "an old caller without a result file still works")

        print("\nA SKIPPED VERSION")
        reset()
        clock = [time.time()]
        up._now = lambda: clock[0]
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))
        up.status(force=True)
        for bad in ("<img src=x onerror=alert(1)>", "9.9.9", older, cur, ""):
            before = up._load_state()
            r = up.skip_version(bad)
            check(not r["ok"] and up._load_state() == before,
                  "skip %r is refused and nothing is stored" % bad)
        r = up.skip_version("v" + newer)
        check(r["ok"] and up._load_state().get("skipped") == newer,
              "skipping the release on offer is stored")
        st = up.status()
        check(st["available"] and st["skipped"] and st["skippedUntil"],
              "status says it is skipped, and until when")
        check(st["release"] and st["release"]["version"] == newer,
              "a skipped release is still there to install from Settings")
        clock[0] += up.SKIP_TTL - 60
        check(up.status(cached=True)["skipped"], "still skipped just before the week is up")
        clock[0] += 120
        check(not up.status(cached=True)["skipped"], "after 7 days it is offered again")
        stt = up._load_state()
        stt["skippedAt"] = clock[0] + 3600
        up._save_state(stt)
        check(not up.status(cached=True)["skipped"],
              "a skip time in the future does not stretch the skip: it counts as expired")
        stt["skipped"] = newer
        stt.pop("skippedAt", None)
        up._save_state(stt)
        check(not up.status(cached=True)["skipped"],
              "a skip stored by an older copy (no time on it) counts as expired")

        print("\nVERSION NUMBERS")
        check(up.parse_version("v0.4.0") == (0, 4, 0), "v0.4.0 reads as (0, 4, 0)")
        check(up.parse_version("\u0660.\u0664.\u0660") is None
              and up.parse_version("0.\uff14.0") is None,
              "digits from other scripts are not version numbers")
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))
        Feed.release["tag_name"] = "  v%s\n" % newer
        st = up.status(force=True)
        check(st["latest"] == newer and st["release"]["version"] == newer,
              "a tag with spaces and a v is stored as plain %s (%r)" % (newer, st["latest"]))
        Feed.release["tag_name"] = "v\u0660.\u0664.\u0660"
        st = up.status(force=True)
        check(st["latest"] is None and not st["available"], "a tag in other digits is ignored")
        Feed.release = release(base, newer, "/good.zip", good_sha, size(good_zip))

        print("\nTHE DAILY CHECK")
        # The page asks every PAGE_TICK; the first ask is ~4 s after the
        # page loads, and the page's timer started at load.
        load = clock[0] = time.time() + 10 * 86400
        clock[0] = load + 4
        Feed.hits = 0
        up._check_cache["at"] = 0
        up.status()
        check(Feed.hits == 1, "the first ask goes to GitHub")
        clock[0] = load + up.PAGE_TICK
        up.status()
        check(Feed.hits == 1, "an hour later the cached answer is used")
        clock[0] = load + 24 * 3600          # where the old 24 h interval fired
        up.status()
        check(Feed.hits == 2, "a day after load GitHub is asked again (it used to wait 48 h)")
        hits = Feed.hits
        for h in range(1, 72):               # three days of hourly ticks
            clock[0] = load + 24 * 3600 + h * up.PAGE_TICK
            up.status()
        check(Feed.hits - hits == 3, "hourly ticks for three days = three real checks (%d)"
              % (Feed.hits - hits))
        clock[0] += 30 * 86400
        hits = Feed.hits
        up.status(cached=True)
        check(Feed.hits == hits, "a cached ask never goes to the network, however stale")
        up._now = time.time
    finally:
        httpd.shutdown()
        shutil.rmtree(work, ignore_errors=True)

    print("\n%d of %d checks passed." % (passed, passed + failed) if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
