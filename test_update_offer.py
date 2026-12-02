#!/usr/bin/env python3
"""Is v0.4.0 offered to (and installed by) the copies people actually run?

The updater that decides is the one inside the INSTALLED app, not the one in
this tree. So this runs the updater.py of every version that can be out there
against a fake GitHub feed that publishes v0.4.0:

  - v0.3.1, the public release (its updater.py from the v0.3.1 tag),
  - the v0.3.90 and v0.3.91 test builds (install-test.sh), which can carry the
    updater.py of any commit since v0.3.1: every distinct revision of the file
    in git is tried, plus the one in this tree.

For each it proves the same as a real user would see: the check offers 0.4.0
with the release notes, the copy says it can install it, and "Update now"
downloads, verifies and swaps the bundle, so the installed app is 0.4.0 after.
And a copy that already runs 0.4.0 is not offered it again.

Real bundles signed with the real "Mattdaemon Local Signing" certificate, real
zips, a real HTTP server standing in for GitHub, the real swap script. All in
a temp dir; ~/Applications is never touched. Skips without the signing
identity (like test_updater.py).

Run: python3 test_update_offer.py
"""
import hashlib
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
testenv.isolate("updoffer")

SIGN_ID = os.environ.get("MATTDAEMON_SIGN_ID", "Mattdaemon Local Signing")
BUNDLE_ID = "com.mathiassivertsen.mlsuiteterminal"
ASSET = "Mattdaemon-macOS-arm64.zip"
NEW = "0.4.0"

passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


def make_app(path, version):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(os.path.join(path, "Contents", "MacOS"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "MLSuiteTerminal",
                       "CFBundleName": "Mattdaemon", "CFBundlePackageType": "APPL",
                       "CFBundleShortVersionString": version, "CFBundleVersion": version}, f)
    shutil.copy("/usr/bin/true", os.path.join(path, "Contents", "MacOS", "MLSuiteTerminal"))
    subprocess.run(["codesign", "--force", "--sign", SIGN_ID, path], check=True, capture_output=True)


def app_version(path):
    try:
        with open(os.path.join(path, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f)["CFBundleShortVersionString"]
    except OSError:
        return None


class Feed:
    release = None
    zip_path = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/latest":
            body = json.dumps(Feed.release).encode()
        elif self.path == "/rel.zip":
            body = open(Feed.zip_path, "rb").read()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def git(*args):
    r = subprocess.run(["git", "-C", HERE] + list(args), capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def updater_revisions():
    """[(label, source)] - each distinct updater.py a 0.3.x copy can carry."""
    seen, out = set(), []

    def add(label, src):
        h = hashlib.sha256(src.encode()).hexdigest()
        if src and h not in seen:
            seen.add(h)
            out.append((label, src))

    old = git("show", "v0.3.1:updater.py")
    since = git("rev-list", "--reverse", "v0.3.1..HEAD", "--", "updater.py") if old else None
    if old:
        add("v0.3.1", old)
    for sha in (since or "").split():
        src = git("show", "%s:updater.py" % sha)
        if src:
            add(sha[:9], src)
    add("this tree", open(os.path.join(HERE, "updater.py")).read())
    return out, bool(old)


DRIVER = r'''
import json, os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import updater as up
out = {"current": up.current_version()}
st = up.status(force=True)
out.update(available=st["available"], latest=st["latest"], canInstall=st.get("canInstall"),
           cannotInstall=st.get("cannotInstall"), error=st["error"],
           notes=(st.get("release") or {}).get("notes", ""))
if st["available"] and sys.argv[2] == "install":
    dead = subprocess.Popen(["true"]); dead.wait()
    r = up.apply_update(app_pid=dead.pid, wait=True)
    out["apply"] = r
    out["phase"] = up._job["phase"]
    out["jobError"] = up._job.get("error")
print(json.dumps(out))
'''


def run_case(work, label, src, version, mode, base):
    case = os.path.join(work, "case-%s-%s" % (label.replace(" ", "_"), version))
    os.makedirs(case)
    code = os.path.join(case, "code")
    os.makedirs(code)
    with open(os.path.join(code, "updater.py"), "w") as f:
        f.write(src)
    shutil.copy(os.path.join(HERE, "setup.py"), code)
    with open(os.path.join(code, "VERSION"), "w") as f:
        f.write(version + "\n")
    installed = os.path.join(case, "Applications", "Mattdaemon.app")
    make_app(installed, version)
    env = dict(os.environ, MATTDAEMON_UPDATE_FEED=base + "/latest", MATTDAEMON_APP_PATH=installed,
               MATTDAEMON_UPDATES_DIR=os.path.join(case, "updates"),
               MATTDAEMON_UPDATE_NO_QUIT="1", MATTDAEMON_OPEN_CMD="true")
    r = subprocess.run([sys.executable, "-c", DRIVER, code, mode], env=env, cwd=case,
                       capture_output=True, text=True, timeout=180)
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        res = {"crash": (r.stderr or r.stdout)[-300:]}
    if mode == "install" and res.get("phase") == "installing":
        end = time.time() + 30
        while time.time() < end and app_version(installed) != NEW:
            time.sleep(0.2)
    res["installedAfter"] = app_version(installed)
    return res


def main():
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 0
    ids = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                         capture_output=True, text=True).stdout
    if SIGN_ID not in ids:
        print("SKIP: signing identity %r not on this Mac" % SIGN_ID)
        return 0
    work = tempfile.mkdtemp(prefix="mts-updoffer-")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    try:
        rel_app = os.path.join(work, "release", "Mattdaemon.app")
        make_app(rel_app, NEW)
        Feed.zip_path = os.path.join(work, ASSET)
        subprocess.run(["ditto", "-c", "-k", "--keepParent", rel_app, Feed.zip_path], check=True)
        sha = hashlib.sha256(open(Feed.zip_path, "rb").read()).hexdigest()
        notes_file = os.path.join(HERE, "RELEASE-NOTES-0.4.0.md")
        notes = open(notes_file).read().strip() if os.path.exists(notes_file) else "- 0.4.0"
        Feed.release = {
            "tag_name": "v" + NEW, "draft": False, "prerelease": False, "body": notes,
            "html_url": base + "/page", "published_at": "2026-12-15T10:00:00Z",
            "assets": [{"name": ASSET, "size": os.path.getsize(Feed.zip_path),
                        "digest": "sha256:" + sha, "browser_download_url": base + "/rel.zip"}]}

        revs, have_tag = updater_revisions()
        if not have_tag:
            print("  (no v0.3.1 tag in this checkout: only this tree's updater.py is tried)")
        cases = []
        for label, src in revs:
            versions = ["0.3.1"] if label == "v0.3.1" else ["0.3.90", "0.3.91"]
            for v in versions:
                cases.append((label, src, v))
        for label, src, v in cases:
            print("\nA v%s COPY RUNNING THE UPDATER FROM %s" % (v, label))
            res = run_case(work, label, src, v, "install", base)
            if "crash" in res:
                check(False, "the updater ran (%s)" % res["crash"])
                continue
            check(res["current"] == v, "it runs as v%s" % v)
            check(res["available"] and res["latest"] == NEW and not res["error"],
                  "it is offered v%s (%s)" % (NEW, res.get("error") or res.get("latest")))
            check(res["notes"] == notes, "with the 0.4.0 release notes")
            check(res["canInstall"] is True, "and can install it (%s)" % res.get("cannotInstall"))
            check((res.get("apply") or {}).get("ok") and res.get("phase") == "installing",
                  "Update now: downloaded and verified (%s)" % (res.get("jobError") or res.get("phase")))
            check(res["installedAfter"] == NEW, "the installed app is v%s after the swap (%s)"
                  % (NEW, res["installedAfter"]))

        print("\nA COPY THAT ALREADY RUNS v%s" % NEW)
        res = run_case(work, "this tree", revs[-1][1], NEW, "check", base)
        check(not res.get("available") and res.get("latest") == NEW and res["installedAfter"] == NEW,
              "is not offered it again (%s)" % res)
    finally:
        httpd.shutdown()
        shutil.rmtree(work, ignore_errors=True)
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
