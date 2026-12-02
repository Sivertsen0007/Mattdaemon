#!/usr/bin/env python3
"""release.sh and bugdesk/pull.sh after things go wrong half way.

release.sh runs here for real, but against a scratch copy of the repo with a
local bare repo as `origin`, a stand-in build (MATTDAEMON_BUILD_CMD) and
stand-in `gh`, `security` and `codesign` on PATH. Nothing reaches GitHub, no
swift build runs, and the real signing identity is never asked for. It proves:

  a failed build leaves VERSION and the tree as they were (so the next run
    goes ahead), and so does a dry run,
  an untracked file under static/ is refused before anything is built,
  the GitHub release is created (as a draft) BEFORE the tag is pushed, and made
    public only after; if gh fails, no tag reaches origin, and
    --publish-only then finishes the release,
  a failure before the push takes the local commit and tag back,
  a tree with any path from scripts/private-paths (box/ and .claude/ at any
    depth, ...), or
    the private branch itself, is refused before anything runs,
  the order is tests, build, signature check, draft, tag, publish,
  pull.sh lists a report that has no id instead of crashing, and remembers it,
  macapp/SIGNING.md says how to export, check and restore the key.

Run: python3 test_release.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
testenv.isolate("release")

passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


FAKE_BUILD = r'''#!/bin/bash
# Stand-in for macapp/build.sh: a bundle that carries $MATTDAEMON_VERSION.
set -e
[ -n "${FAKE_BUILD_FAIL:-}" ] && { echo "swift: error: pretend failure" >&2; exit 1; }
APP=macapp/build/Mattdaemon.app
rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS"
cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleShortVersionString</key><string>$MATTDAEMON_VERSION</string>
</dict></plist>
EOF
echo "build saw VERSION file=$(cat VERSION) MATTDAEMON_VERSION=$MATTDAEMON_VERSION" >> "$FAKE_LOG"
'''
FAKE_GH = r'''#!/bin/bash
# Stand-in gh: logs each call with the tags origin has at that moment.
echo "gh $* | origin tags: $(git ls-remote --tags origin 2>/dev/null | sed 's|.*refs/tags/||' | tr '\n' ' ')" >> "$FAKE_LOG"
case "$1 $2" in
  "release view")
    [ -f "$FAKE_STATE/draft" ] || exit 1
    case "$*" in
      *isDraft*) [ -f "$FAKE_STATE/public" ] && echo false || echo true ;;
      *assets*) echo "Mattdaemon-macOS-arm64.zip" ;;
    esac
    exit 0 ;;
  "release create")
    [ -n "${FAKE_GH_FAIL:-}" ] && { echo "HTTP 401: Bad credentials" >&2; exit 1; }
    touch "$FAKE_STATE/draft" ;;
  "release upload") : ;;
  "release edit") touch "$FAKE_STATE/public" ;;
esac
exit 0
'''
FAKE_TESTS = r'''#!/bin/bash
# Stand-in for ./run-tests.sh: logs that it ran, fails on request.
echo "tests ran" >> "$FAKE_LOG"
[ -n "${FAKE_TESTS_FAIL:-}" ] && { echo "FAIL  test_something" ; exit 1; }
exit 0
'''
FAKE_SECURITY = '#!/bin/bash\necho \'  1) ABC "Test Signing"\'\n'
FAKE_CODESIGN = ('#!/bin/bash\necho "codesign $*" >> "$FAKE_LOG"\n'
                 'case "$*" in *-r-*) echo \'designated => certificate leaf = H"00"\' >&2 ;;'
                 ' *) echo "Authority=Test Signing" >&2 ;; esac\n')


def sh(cmd, cwd, env=None, check_=False):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
                       shell=isinstance(cmd, str))
    if check_ and r.returncode != 0:
        raise RuntimeError("%s: %s%s" % (cmd, r.stdout, r.stderr))
    return r


def main():
    work = tempfile.mkdtemp(prefix="mts-release-")
    try:
        repo = os.path.join(work, "repo")
        bare = os.path.join(work, "origin.git")
        fake = os.path.join(work, "bin")
        state = os.path.join(work, "state")
        log = os.path.join(work, "log")
        for d in (repo, fake, state, os.path.join(repo, "static"), os.path.join(repo, "macapp")):
            os.makedirs(d, exist_ok=True)
        shutil.copy(os.path.join(HERE, "release.sh"), repo)
        shutil.copy(os.path.join(HERE, ".gitignore"), repo)
        os.makedirs(os.path.join(repo, "scripts"))
        shutil.copy(os.path.join(HERE, "scripts", "private-paths"), os.path.join(repo, "scripts"))
        with open(os.path.join(repo, "VERSION"), "w") as f:
            f.write("1.2.3\n")
        with open(os.path.join(repo, "static", "index.html"), "w") as f:
            f.write("<p>app</p>\n")
        with open(os.path.join(repo, "server.py"), "w") as f:
            f.write("print('engine')\n")
        for name, body in (("gh", FAKE_GH), ("security", FAKE_SECURITY), ("codesign", FAKE_CODESIGN)):
            with open(os.path.join(fake, name), "w") as f:
                f.write(body)
            os.chmod(os.path.join(fake, name), 0o755)
        tests = os.path.join(work, "fake-tests.sh")
        with open(tests, "w") as f:
            f.write(FAKE_TESTS)
        os.chmod(tests, 0o755)
        build = os.path.join(work, "fake-build.sh")
        with open(build, "w") as f:
            f.write(FAKE_BUILD)
        os.chmod(build, 0o755)
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        sh(["git", "init", "-q", "--bare", bare], work, check_=True)
        sh(["git", "init", "-q", "-b", "main"], repo, check_=True)
        sh(g + ["add", "-A"], repo, check_=True)
        sh(g + ["commit", "-qm", "start"], repo, check_=True)
        sh(["git", "remote", "add", "origin", bare], repo, check_=True)
        sh(["git", "push", "-q", "origin", "main"], repo, check_=True)
        env = dict(os.environ, PATH=fake + os.pathsep + os.environ["PATH"],
                   MATTDAEMON_BUILD_CMD=build, MATTDAEMON_TEST_CMD=tests,
                   MATTDAEMON_SIGN_ID="Test Signing",
                   GH_TOKEN="fake", FAKE_LOG=log, FAKE_STATE=state,
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")

        def release(*args, **extra):
            return sh(["bash", "release.sh"] + list(args), repo, dict(env, **extra))

        def version():
            return open(os.path.join(repo, "VERSION")).read().strip()

        def clean():
            return sh(["git", "status", "--porcelain", "--untracked-files=no"], repo).stdout.strip() == ""

        def origin_tags():
            return sh(["git", "ls-remote", "--tags", bare], repo).stdout.strip()

        def log_lines():
            try:
                return open(log).read().splitlines()
            except OSError:
                return []

        print("\nA FAILED BUILD CHANGES NOTHING")
        r = release("patch", FAKE_BUILD_FAIL="1")
        check(r.returncode != 0, "the run fails")
        check(version() == "1.2.3" and clean(), "VERSION is still 1.2.3 and the tree is clean")
        check(sh(["git", "tag"], repo).stdout.strip() == "", "no tag was made")

        print("\nTHE TESTS RUN FIRST, AND A FAILURE STOPS THE RELEASE")
        open(log, "w").close()
        r = release("patch", FAKE_TESTS_FAIL="1")
        check(r.returncode != 0 and "tests failed" in r.stderr and "--skip-tests" in r.stderr,
              "a failing test run stops it, and says how to skip (%s)" % r.stderr.strip()[-160:])
        check(log_lines() == ["tests ran"], "before anything was built (%s)" % log_lines())
        check(version() == "1.2.3" and clean() and sh(["git", "tag"], repo).stdout.strip() == "",
              "VERSION, tree and tags as they were")
        open(log, "w").close()
        r = release("patch", "--dry-run", "--skip-tests", FAKE_TESTS_FAIL="1")
        check(r.returncode == 0 and "tests ran" not in log_lines() and "skipped" in r.stdout,
              "--skip-tests skips them, and says so")

        print("\nA PRIVATE TREE IS REFUSED (releases come from the public repo)")
        open(log, "w").close()
        os.makedirs(os.path.join(repo, "box"))
        with open(os.path.join(repo, "box", "deploy-box.sh"), "w") as f:
            f.write("echo box\n")
        r = release("0.4.0", "--dry-run")
        check(r.returncode != 0 and "private paths: box" in r.stderr and "export-public" in r.stderr,
              "a box/ folder on disk, untracked: refused (%s)" % r.stderr.strip()[:80])
        sh(g + ["add", "-f", "box"], repo, check_=True)   # -f: the public .gitignore lists box/
        sh(g + ["commit", "-qm", "box"], repo, check_=True)
        r = release("0.4.0", "--dry-run", "--allow-branch")
        check(r.returncode != 0 and "private paths: box" in r.stderr, "box/ tracked: refused, --allow-branch or not")
        sh(g + ["reset", "-q", "--hard", "HEAD~1"], repo, check_=True)
        shutil.rmtree(os.path.join(repo, "box"), ignore_errors=True)
        os.makedirs(os.path.join(repo, ".claude", "agents"))
        open(os.path.join(repo, ".claude", "agents", "x.md"), "w").close()
        r = release("0.4.0", "--dry-run")
        check(r.returncode != 0 and ".claude" in r.stderr, ".claude/ refused too (the list, not a hard-coded box/)")
        shutil.rmtree(os.path.join(repo, ".claude"))
        for nested in (os.path.join("static", "box"), os.path.join("hooks", ".claude")):
            os.makedirs(os.path.join(repo, nested))
            open(os.path.join(repo, nested, "x"), "w").close()
            r = release("0.4.0", "--dry-run")
            check(r.returncode != 0 and "private paths:" in r.stderr and nested in r.stderr,
                  "%s/ (a private name at any depth, untracked): refused (%s)"
                  % (nested, r.stderr.strip().splitlines()[0][:70]))
            sh(g + ["add", "-f", nested], repo, check_=True)
            sh(g + ["commit", "-qm", "nested"], repo, check_=True)
            r = release("0.4.0", "--dry-run")
            check(r.returncode != 0 and nested in r.stderr, "%s/ tracked: refused" % nested)
            sh(g + ["reset", "-q", "--hard", "HEAD~1"], repo, check_=True)
            shutil.rmtree(os.path.join(repo, nested), ignore_errors=True)
        sh(["git", "checkout", "-q", "-b", "stability/v0.4"], repo, check_=True)
        r = release("0.4.0", "--dry-run", "--allow-branch")
        check(r.returncode != 0 and "private branch stability/v0.4" in r.stderr,
              "the private branch is refused by name, even with --allow-branch")
        sh(["git", "checkout", "-q", "main"], repo, check_=True)
        sh(["git", "branch", "-q", "-D", "stability/v0.4"], repo, check_=True)
        check(log_lines() == [], "all before the tests or the build ran (%s)" % log_lines())
        os.remove(os.path.join(repo, "scripts", "private-paths"))
        r = release("0.4.0", "--dry-run")
        check(r.returncode != 0 and "private-paths is missing" in r.stderr, "no list: refused, not waved through")
        sh(["git", "checkout", "-q", "--", "scripts/private-paths"], repo, check_=True)

        print("\nA VERSION THAT IS NOT X.Y.Z IS REFUSED, PLAINLY")
        for bad in ("0.4.0-rc1", "1.2.3.4", "1.2"):
            r = release(bad)
            check(r.returncode != 0 and "three numbers" in r.stderr and "Traceback" not in r.stderr + r.stdout,
                  "%s: a clear message (%s)" % (bad, r.stderr.strip()[:90]))

        print("\nA DRY RUN CHANGES NOTHING EITHER")
        r = release("patch", "--dry-run")
        check(r.returncode == 0 and version() == "1.2.3" and clean(),
              "dry run ok, VERSION untouched (%s)" % r.stdout.strip().splitlines()[-1:])
        check(any("VERSION file=1.2.3 MATTDAEMON_VERSION=1.2.4" in l for l in log_lines()),
              "the build was told 1.2.4 without VERSION being written")

        print("\nUNTRACKED FILES UNDER static/ ARE REFUSED")
        stray = os.path.join(repo, "static", "debug.js")
        with open(stray, "w") as f:
            f.write("// not in git\n")
        n = len(log_lines())
        r = release("patch")
        check(r.returncode != 0 and "static/debug.js" in r.stderr, "refused, naming the file")
        check(len(log_lines()) == n, "before anything was built")
        os.remove(stray)

        print("\nGH FAILS: NO TAG ON ORIGIN, THEN --publish-only FINISHES IT")
        open(log, "w").close()
        r = release("patch", FAKE_GH_FAIL="1")
        check(r.returncode != 0 and "--publish-only" in r.stderr, "the run fails and says how to finish")
        check("v1.2.4" not in origin_tags(), "the tag did not reach origin")
        check(version() == "1.2.4" and clean(), "the release commit is in place (VERSION 1.2.4)")
        r = release("--publish-only")
        check(r.returncode == 0, "--publish-only succeeds (%s)" % (r.stderr.strip()[-200:]))
        check("v1.2.4" in origin_tags(), "and the tag is now on origin")
        gh = [l for l in log_lines() if l.startswith("gh release")]
        create = [l for l in gh if l.startswith("gh release create")]
        edit = [l for l in gh if l.startswith("gh release edit")]
        check(create and "--draft" in create[-1] and "v1.2.4" not in create[-1].split("|")[1],
              "the release was made as a draft while origin had no v1.2.4 tag")
        check(edit and "v1.2.4" in edit[-1].split("|")[1] and "--draft=false" in edit[-1],
              "and made public only once the tag was there")

        print("\nA NORMAL RELEASE, IN THAT ORDER")
        open(log, "w").close()
        shutil.rmtree(state); os.makedirs(state)
        with open(os.path.join(repo, "server.py"), "a") as f:
            f.write("# a fix\n")
        sh(g + ["commit", "-qam", "a fix"], repo, check_=True)
        r = release("minor")
        check(r.returncode == 0 and version() == "1.3.0" and "v1.3.0" in origin_tags(),
              "1.3.0 is released and tagged on origin")
        gh = [l for l in log_lines() if l.startswith("gh release")]
        order = [l.split()[2] for l in gh if l.split()[2] in ("create", "edit")]
        check(order == ["create", "edit"] and "v1.3.0" not in gh[[l.split()[2] for l in gh].index("create")]
              .split("|")[1], "draft first (no tag yet), public after (%s)" % order)

        check(any(l == "tests ran" for l in log_lines()), "and the tests ran before it")
        steps = []
        for l in log_lines():
            for key, name in (("tests ran", "tests"), ("build saw", "build"), ("codesign -dvv", "signature"),
                              ("gh release create", "draft"), ("gh release edit", "publish")):
                if l.startswith(key) and name not in steps:
                    steps.append(name)
        check(steps == ["tests", "build", "signature", "draft", "publish"],
              "tests, then build, then signature check, then draft, then publish (%s)" % steps)

        print("\n--publish-only ON A RELEASE THAT IS ALREADY PUBLIC CHANGES NOTHING")
        open(log, "w").close()
        r = release("--publish-only")
        gh = [l for l in log_lines() if l.startswith("gh release")]
        check(r.returncode == 0 and "already public" in r.stdout, "it says the release is already public")
        check(not any(l.startswith(("gh release upload", "gh release edit", "gh release create")) for l in gh),
              "no upload, no --clobber, no edit (%s)" % [l.split("|")[0] for l in gh])

        print("\nA FAILED PUSH TAKES THE LOCAL COMMIT AND TAG BACK")
        head = sh(["git", "rev-parse", "HEAD"], repo).stdout.strip()
        sh(["git", "remote", "set-url", "origin", os.path.join(work, "nowhere.git")], repo)
        with open(os.path.join(repo, "server.py"), "a") as f:
            f.write("# another fix\n")
        sh(g + ["commit", "-qam", "another fix"], repo, check_=True)
        head = sh(["git", "rev-parse", "HEAD"], repo).stdout.strip()
        r = release("patch")
        check(r.returncode != 0 and "taken back" in r.stderr, "the push fails, and says it took it back")
        check(sh(["git", "rev-parse", "HEAD"], repo).stdout.strip() == head and version() == "1.3.0"
              and clean() and "v1.3.1" not in sh(["git", "tag"], repo).stdout,
              "HEAD, VERSION and the tags are as before the run")
        sh(["git", "remote", "set-url", "origin", bare], repo)

        print("\nPULL.SH: A REPORT WITHOUT AN ID")
        desk = os.path.join(work, "desk", "2026-11")
        os.makedirs(desk)
        with open(os.path.join(desk, "a1.json"), "w") as f:
            f.write('{"id": "a1", "received": "2026-11-27T10:00:00Z", "text": "first"}')
        with open(os.path.join(desk, "handmade.json"), "w") as f:
            f.write('{"text": "dropped in by hand"}')
        local = os.path.join(work, "pulled")
        penv = dict(env, MATTDAEMON_BUGS_HOST="", MATTDAEMON_BUGS_REMOTE=os.path.join(work, "desk") + "/",
                    MATTDAEMON_BUGS_LOCAL=local)
        r = sh(["bash", os.path.join(HERE, "bugdesk", "pull.sh")], work, penv)
        check(r.returncode == 0 and "2 reports in total, 2 new" in r.stdout
              and "dropped in by hand" in r.stdout, "both are listed (%s)" % r.stderr.strip()[-200:])
        r = sh(["bash", os.path.join(HERE, "bugdesk", "pull.sh")], work, penv)
        check(r.returncode == 0 and "2 reports in total, 0 new" in r.stdout,
              "and the next pull has remembered them, the one without an id too")

        print("\nPULL.SH: A REPORT WHOSE meta IS NOT AN OBJECT")
        for i, meta in enumerate(('"oops"', '[1, 2]', '42', 'null')):
            with open(os.path.join(desk, "odd%d.json" % i), "w") as f:
                f.write('{"id": "odd%d", "text": "odd meta %d", "meta": %s}' % (i, i, meta))
        r = sh(["bash", os.path.join(HERE, "bugdesk", "pull.sh")], work, penv)
        check(r.returncode == 0 and "6 reports in total, 4 new" in r.stdout
              and all(("odd meta %d" % i) in r.stdout for i in range(4)),
              "listed, no crash (%s)" % (r.stderr.strip()[-160:] or r.stdout.splitlines()[:1]))
        r = sh(["bash", os.path.join(HERE, "bugdesk", "pull.sh")], work, penv)
        check(r.returncode == 0 and "0 new" in r.stdout, "and remembered, so they are not repeated")

        print("\nSIGNING.md")
        doc = open(os.path.join(HERE, "macapp", "SIGNING.md")).read()
        check(all(k in doc for k in ("Export Items", "security export", "openssl pkcs12",
                                     "security import", "certificate leaf")),
              "says how to export, check and restore the key, and why the pin matters")
        check("Checklist: make the .p12 backup" in doc and doc.count("- [ ] **") >= 8,
              "has a tick-box checklist for exporting the .p12 backup")
        check("\u2014" not in doc, "and has no em dash")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
