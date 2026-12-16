#!/usr/bin/env python3
"""install-test.sh and macapp/install-app.sh (build.sh --install), end to end
in a scratch HOME.

Real signed bundles (the same way test_updater.py makes them: an Info.plist and
a Mach-O, signed with the real "Mattdaemon Local Signing" certificate), the
real scripts, the real hooks/install.sh, a real process standing in for the
running app. Every path (HOME, Applications, the updater folder, the backup
folder) is under a temp dir; the real ~/Applications, ~/.claude and the
`tmux -L mlsterm` server are never touched, and the test checks that. No
swift build runs: install-test.sh is handed a ready bundle
(MATTDAEMON_TEST_BUNDLE). It proves:

  the default is a dry run that prints every step and changes nothing,
  --go backs up the app (outside Applications), moves the stale kept copy
    aside, keeps the replaced app as the updater's kept copy, backs up the two
    hooks and settings.json, quits the running app, swaps, installs the v0.4
    hooks and starts the app again, deleting nothing,
  a build with the wrong version or no certificate is refused before anything
    changes,
  --rollback puts back the app, hooks and settings.json from the newest backup,
    and refuses a second time,
  install-app.sh (what build.sh --install now uses) keeps the replaced app,
    and an app that will not quit leaves everything as it was.

Run: python3 test_install_test.py   (macOS, needs the signing identity)
"""
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# The test build is this checkout's VERSION (install-test.sh's default).
TV = open(os.path.join(HERE, "VERSION")).read().strip()
sys.path.insert(0, HERE)
import testenv  # noqa: E402
testenv.isolate("installtest")

SIGN_ID = os.environ.get("MATTDAEMON_SIGN_ID", "Mattdaemon Local Signing")
BUNDLE_ID = "com.mathiassivertsen.mlsuiteterminal"
passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


def make_app(path, version, sign, exe_src="/usr/bin/true", marker=None):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(os.path.join(path, "Contents", "MacOS"))
    os.makedirs(os.path.join(path, "Contents", "Resources"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "MLSuiteTerminal",
                       "CFBundleName": "Mattdaemon", "CFBundlePackageType": "APPL",
                       "CFBundleShortVersionString": version, "CFBundleVersion": version}, f)
    if marker:
        with open(os.path.join(path, "Contents", "Resources", "MARKER"), "w") as f:
            f.write(marker)
    shutil.copy(exe_src, os.path.join(path, "Contents", "MacOS", "MLSuiteTerminal"))
    subprocess.run(["codesign", "--force", "--sign", sign, path], check=True, capture_output=True)


def ver(app):
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f)["CFBundleShortVersionString"]
    except OSError:
        return None


def marker(app):
    try:
        return open(os.path.join(app, "Contents", "Resources", "MARKER")).read()
    except OSError:
        return None


def strict_ok(app):
    return subprocess.run(["codesign", "--verify", "--deep", "--strict", app],
                          capture_output=True).returncode == 0


def read(p):
    try:
        return open(p).read()
    except OSError:
        return None


def snapshot(root):
    """Every path under root with its size and mtime: 'nothing changed' is this, equal."""
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            # The backup folder the lock lives in may be made by a refused run;
            # empty, it holds nothing and changes nothing.
            if n == "Mattdaemon-backups" and os.path.isdir(p) and not os.listdir(p):
                continue
            st = os.lstat(p)
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns)
    return out


def real_state():
    """The user's real install and hooks, read only (mtimes), to prove they were left alone."""
    real = os.path.expanduser("~")
    try:
        import pwd
        real = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        pass
    out = {}
    for p in ("Applications/Mattdaemon.app/Contents/Info.plist",
              "Applications/Mattdaemon.app/Contents/MacOS/MLSuiteTerminal",
              ".claude/hooks/webterm-state.sh", ".claude/hooks/webloop-stamp.py",
              ".claude/settings.json",
              "Library/Application Support/MLSuiteTerminal/updates/Mattdaemon-previous.app/Contents/Info.plist"):
        try:
            st = os.stat(os.path.join(real, p))
            out[p] = (st.st_size, st.st_mtime_ns)
        except OSError:
            out[p] = None
    return out


def real_pids():
    """PIDs running the REAL installed app (read only, by exact executable path)."""
    import pwd
    exe = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, "Applications", "Mattdaemon.app",
                       "Contents", "MacOS", "MLSuiteTerminal")
    out = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True, text=True).stdout
    return sorted(l.split(None, 1)[0] for l in out.splitlines()
                  if len(l.split(None, 1)) == 2 and l.split(None, 1)[1].strip() == exe)


def live_tmux():
    r = subprocess.run(["tmux", "-L", "mlsterm", "ls"], capture_output=True, text=True)
    return sorted(l.split(":")[0] for l in r.stdout.splitlines())


def main():
    if sys.platform != "darwin":
        print("SKIP: macOS only")
        return 0
    ids = subprocess.run(["security", "find-identity", "-v", "-p", "codesigning"],
                         capture_output=True, text=True).stdout
    if SIGN_ID not in ids:
        print("SKIP: signing identity %r not on this Mac" % SIGN_ID)
        return 0

    real_before, tmux_before, real_pids_before = real_state(), live_tmux(), real_pids()
    work = tempfile.mkdtemp(prefix="mts-installtest-")
    procs = []
    try:
        home = os.path.join(work, "home")
        apps = os.path.join(home, "Applications")
        upd = os.path.join(home, "Library", "Application Support", "MLSuiteTerminal", "updates")
        backups = os.path.join(home, "Mattdaemon-backups")
        hooks = os.path.join(home, ".claude", "hooks")
        settings = os.path.join(home, ".claude", "settings.json")
        fixtures = os.path.join(work, "fixtures")
        for d in (apps, upd, hooks, fixtures):
            os.makedirs(d)
        dest = os.path.join(apps, "Mattdaemon.app")
        kept = os.path.join(upd, "Mattdaemon-previous.app")
        opened = os.path.join(work, "opened.log")
        open_cmd = os.path.join(work, "fake-open")
        with open(open_cmd, "w") as f:
            f.write('#!/bin/bash\necho "$@" >> "%s"\n' % opened)
        os.chmod(open_cmd, 0o755)

        # Today's state on the user's Mac, in miniature: 0.3.1 installed (it
        # "runs": its executable is a copy of sleep), the stale 0.2.0 kept copy,
        # the old hooks and a settings.json with something of the user's in it.
        # A copy of /bin/sleep cannot be re-signed and still run (arm64e is
        # for Apple's own binaries), so the stand-in app is a tiny plain arm64
        # one that sleeps.
        sleeper = os.path.join(fixtures, "sleeper")
        src = sleeper + ".c"
        with open(src, "w") as f:
            f.write("#include <unistd.h>\n#include <stdlib.h>\n"
                    "int main(int c, char **v) { sleep(c > 1 ? atoi(v[1]) : 1); return 0; }\n")
        if subprocess.run(["cc", "-o", sleeper, src], capture_output=True).returncode != 0:
            print("SKIP: no C compiler for the stand-in app")
            return 0
        make_app(dest, "0.3.1", SIGN_ID, exe_src=sleeper, marker="the-0.3.1-you-run")
        make_app(kept, "0.2.0", SIGN_ID, marker="stale-0.2.0")
        with open(os.path.join(hooks, "webterm-state.sh"), "w") as f:
            f.write("#!/bin/bash\n# OLD 0.3.1 hook\n")
        with open(os.path.join(hooks, "webloop-stamp.py"), "w") as f:
            f.write("# OLD 0.3.1 loop stamp\n")
        with open(settings, "w") as f:
            f.write('{"theme": "mine", "hooks": {}}\n')
        old_settings = read(settings)
        new_app = os.path.join(fixtures, "new", "Mattdaemon.app")
        make_app(new_app, TV, SIGN_ID, marker="test-build")

        env = dict(os.environ, HOME=home, MATTDAEMON_INSTALL_DIR=apps, MATTDAEMON_UPDATES_DIR=upd,
                   MATTDAEMON_BACKUP_ROOT=backups, MATTDAEMON_OPEN_CMD=open_cmd,
                   MATTDAEMON_TEST_BUNDLE=new_app, MATTDAEMON_QUIT_WAIT="20")
        env.pop("MATTDAEMON_QUIT_CMD", None)    # the default for a non-real folder: TERM its processes

        def run(*args, **extra):
            return subprocess.run(["bash", os.path.join(HERE, "install-test.sh")] + list(args),
                                  cwd=work, env=dict(env, **extra), capture_output=True,
                                  text=True, timeout=120)

        def start_app():
            p = subprocess.Popen([os.path.join(dest, "Contents", "MacOS", "MLSuiteTerminal"), "600"])
            procs.append(p)
            return p

        print("\nTHE DEFAULT IS A DRY RUN")
        app_proc = start_app()
        before = snapshot(home)
        r = run()
        out = r.stdout
        check(r.returncode == 0, "exits 0 (%s)" % r.stderr.strip()[-200:])
        check(out.count("[dry run]") >= 8, "prints every step (%d)" % out.count("[dry run]"))
        for needle in ("v0.3.1", "v0.2.0", "kept-before", "webterm-state.sh", "webloop-stamp.py",
                       "settings.json", "hooks/install.sh", "tmux -L mlsterm", "v" + TV,
                       "Nothing was changed"):
            check(needle in out, "names %r" % needle)
        check(snapshot(home) == before, "and nothing under HOME changed")
        check(app_proc.poll() is None, "the running app was not quit")
        check(not os.path.exists(opened), "nothing was opened")

        print("\nA BUILD THAT IS NOT THE TEST VERSION, OR NOT SIGNED, IS REFUSED")
        wrong = os.path.join(fixtures, "wrong", "Mattdaemon.app")
        # Any version that is not the test version: derived from VERSION, so the
        # fixture never collides with it after a release bumps VERSION (it used
        # to be a literal "0.4.0", which IS the test version once 0.4.0 shipped).
        _maj, _min, _pat = (int(x) for x in TV.split("."))
        WRONG = "%d.%d.%d" % (_maj, _min, _pat + 100)
        make_app(wrong, WRONG, SIGN_ID)
        r = run("--go", MATTDAEMON_TEST_BUNDLE=wrong)
        check(r.returncode != 0 and "not v" + TV in r.stderr, "a %s build is refused (%s)" % (WRONG, r.stderr.strip()[-120:]))
        adhoc = os.path.join(fixtures, "adhoc", "Mattdaemon.app")
        make_app(adhoc, TV, "-")
        r = run("--go", MATTDAEMON_TEST_BUNDLE=adhoc)
        check(r.returncode != 0 and "nothing was changed" in r.stderr,
              "an ad-hoc signed build is refused (%s)" % r.stderr.strip()[-120:])
        check(snapshot(home) == before and app_proc.poll() is None,
              "and nothing changed, the app still runs")

        print("\nAN APP THAT WILL NOT QUIT: NOTHING IS SWAPPED")
        r = run("--go", MATTDAEMON_QUIT_CMD="true", MATTDAEMON_QUIT_WAIT="2")
        check(r.returncode != 0 and "did not quit" in r.stderr, "it stops and says so")
        check(ver(dest) == "0.3.1" and marker(dest) == "the-0.3.1-you-run" and app_proc.poll() is None,
              "the installed app is untouched and still running")
        check(read(os.path.join(hooks, "webterm-state.sh")).find("OLD") > 0, "the hooks are untouched")
        made = sorted(os.listdir(backups)) if os.path.isdir(backups) else []
        check(len(made) == 1 and os.path.isdir(os.path.join(backups, made[0], "Mattdaemon.app")),
              "the backup it made first is kept")
        check(marker(kept) == "stale-0.2.0", "the old kept copy is back in its slot")
        shutil.rmtree(backups, ignore_errors=True)     # a clean start for the real run

        print("\nTWO RUNS AT ONCE ARE REFUSED; A STALE LOCK IS TAKEN OVER")
        lock = os.path.join(backups, ".install-test.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(str(os.getpid()))              # a live process holds it
        before = snapshot(home)
        r = run("--go")
        check(r.returncode != 0 and "another install-test.sh is running" in r.stderr,
              "a live lock refuses the run (%s)" % r.stderr.strip()[-120:])
        check(snapshot(home) == before and app_proc.poll() is None, "and nothing changed")
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write("999999")                      # nobody: a run that died
        before_bk = set(os.listdir(backups))

        print("\n--go")
        r = run("--go")
        check("Taking over a lock" in r.stdout and not os.path.exists(lock),
              "the stale lock is taken over, and released at the end")
        check(r.returncode == 0, "exits 0 (%s)" % (r.stderr.strip()[-300:]))
        check(app_proc.wait(timeout=10) is not None, "the running app was quit first")
        check(ver(dest) == TV and marker(dest) == "test-build" and strict_ok(dest),
              "the test build (v%s) is installed and passes a strict signature check" % TV)
        bks = sorted(x for x in os.listdir(backups) if not x.startswith("."))
        bk = os.path.join(backups, bks[-1]) if bks else ""
        check(len(bks) == 1 and not bk.startswith(apps), "one timestamped backup folder, outside Applications (%s)" % bks)
        check(ver(os.path.join(bk, "Mattdaemon.app")) == "0.3.1"
              and marker(os.path.join(bk, "Mattdaemon.app")) == "the-0.3.1-you-run"
              and strict_ok(os.path.join(bk, "Mattdaemon.app")), "the backup holds the 0.3.1 you ran, signature intact")
        check(ver(kept) == "0.3.1" and marker(kept) == "the-0.3.1-you-run",
              "the updater's kept copy is now 0.3.1 (Settings: Go back to v0.3.1)")
        check(marker(os.path.join(bk, "kept-before", "Mattdaemon-previous.app")) == "stale-0.2.0",
              "the stale 0.2.0 kept copy was moved aside into the backup, not deleted")
        check(read(os.path.join(bk, "claude", "webterm-state.sh")).find("OLD") > 0
              and read(os.path.join(bk, "claude", "webloop-stamp.py")).find("OLD") >= 0
              and read(os.path.join(bk, "claude", "settings.json")) == old_settings,
              "both hooks and settings.json are backed up as they were")
        check(read(os.path.join(hooks, "webterm-state.sh")) == read(os.path.join(HERE, "hooks", "webterm-state.sh"))
              and read(os.path.join(hooks, "webloop-stamp.py")) == read(os.path.join(HERE, "hooks", "webloop-stamp.py")),
              "the v0.4 hooks are installed")
        import json
        s = json.load(open(settings))
        check(s.get("theme") == "mine" and "SubagentStart" in s.get("hooks", {}),
              "settings.json keeps what was there and has the hooks wired")
        check(read(opened) and dest in read(opened), "the app was started again (%r)" % read(opened))
        check("manifest.txt" in os.listdir(bk) and "replaced_version 0.3.1" in read(os.path.join(bk, "manifest.txt")),
              "a manifest says what was replaced")
        n_apps = sum(1 for d, ds, _ in os.walk(home) for x in ds if x.endswith(".app"))
        check(n_apps == 4, "nothing deleted: %s installed, 0.3.1 kept + backed up, 0.2.0 aside (%d bundles)" % (TV, n_apps))

        print("\n--rollback (dry run first)")
        os.remove(opened)
        before = snapshot(home)
        r = run("--rollback")
        check(r.returncode == 0 and "[dry run]" in r.stdout and "v0.3.1" in r.stdout, "prints the plan")
        check(snapshot(home) == before, "and changes nothing")
        start_app()      # the test build "runs" (its exe is true, so this exits at once; fine)
        # While testing, the user changes settings.json: a setting of their own
        # and a hook of their own. Rollback must keep both.
        s_now = json.load(open(settings))
        s_now["model"] = "opus"
        s_now["hooks"]["Stop"].append({"matcher": "", "hooks": [{"type": "command", "command": "my-own-stop.sh"}]})
        with open(settings, "w") as f:
            f.write(json.dumps(s_now) + "\n")
        during = read(settings)
        r = run("--rollback", "--go")
        check(r.returncode == 0, "--rollback --go exits 0 (%s)" % r.stderr.strip()[-300:])
        check(ver(dest) == "0.3.1" and marker(dest) == "the-0.3.1-you-run" and strict_ok(dest),
              "0.3.1 is back in place, signature intact")
        check(ver(kept) == TV, "the test build is the kept copy now (Settings: Return to v%s)" % TV)
        check(read(os.path.join(hooks, "webterm-state.sh")).find("OLD") > 0
              and "OLD" in read(os.path.join(hooks, "webloop-stamp.py")), "the old hook files are back")
        s_after = json.load(open(settings))
        flat = json.dumps(s_after)
        check(s_after.get("theme") == "mine" and s_after.get("model") == "opus",
              "settings.json keeps the user's own settings, old and new (%s)" % flat[:160])
        check(s_after.get("hooks") == {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "my-own-stop.sh"}]}]},
              "only the user's own hook is left: every entry the test install added is gone (%s)" % s_after.get("hooks"))
        check("SubagentStart" not in flat and "webterm-state.sh" not in flat and "webloop-stamp.py" not in flat,
              "no SubagentStart, no webterm-state / webloop-stamp entries")
        check("took out 11 hook command(s)" in r.stdout and "- SubagentStart:" in r.stdout,
              "and it says exactly what it took out (%s)" % [l for l in r.stdout.splitlines() if "took out" in l])
        check(read(settings).count("\n") == 1, "written in the file's own style (one line, as the user left it)")
        asides = [x for x in os.listdir(bk) if x.startswith("rolled-back-")]
        aside = os.path.join(bk, asides[0]) if asides else ""
        check(len(asides) == 1 and read(os.path.join(aside, "settings.json")) == during,
              "the file as it was before the rollback is kept (%s)" % asides)
        check(read(os.path.join(aside, "webterm-state.sh")) == read(os.path.join(HERE, "hooks", "webterm-state.sh")),
              "the v0.4 hooks were moved aside, not deleted")
        kept_settings = read(settings)
        check(ver(os.path.join(bk, "Mattdaemon.app")) == "0.3.1", "the backup itself is still there")
        check(read(opened) and dest in read(opened), "the app was started again")
        r = run("--rollback", "--go")
        check(r.returncode != 0 and "already rolled back" in r.stderr, "a second rollback is refused")

        print("\n--go TWICE, THEN --rollback: BACK TO THE APP FROM BEFORE TESTING")
        time.sleep(1.1)                    # backup folders are named by the second
        r1 = run("--go")
        time.sleep(1.1)
        r2 = run("--go")
        check(r1.returncode == 0 and r2.returncode == 0 and ver(dest) == TV,
              "two test installs in a row (%s)" % (r1.stderr + r2.stderr).strip()[-200:])
        r = run("--rollback", "--go")
        check(r.returncode == 0 and "passing over 1 newer" in r.stdout,
              "rollback passes over the backup of the first test build (%s)" % r.stderr.strip()[-200:])
        check(ver(dest) == "0.3.1" and marker(dest) == "the-0.3.1-you-run",
              "and puts the 0.3.1 from before testing back, not the first test build")
        check("OLD" in read(os.path.join(hooks, "webterm-state.sh")) and read(settings) == kept_settings,
              "with the old hooks, and settings.json exactly as it was before this round (%r)" % read(settings)[:120])
        r = run("--rollback", "--go")
        check(r.returncode != 0 and "already rolled back" in r.stderr, "and then there is nothing left to roll back")

        print("\nAN INTERRUPTED --go: --rollback FINDS ITS KEPT COPY")
        check(ver(kept) == TV, "before: the kept slot holds v%s" % TV)
        app_proc = start_app()           # 0.3.1 is back, and "runs"
        time.sleep(1.1)
        # The "quit" interrupts install-test.sh itself (TERM to its pid, the
        # grandparent of the quit command), and the app never quits: the run
        # stops after its backups and after moving the kept copy aside.
        r = run("--go", MATTDAEMON_QUIT_CMD='kill -TERM "$(ps -o ppid= -p $PPID | tr -d " ")"',
                MATTDAEMON_QUIT_WAIT="2")
        check(r.returncode != 0 and "interrupted" in r.stderr, "the run is interrupted (%s)" % r.stderr.strip()[-160:])
        check(not os.path.exists(kept), "and left the kept slot empty, as a real interruption would")
        newest = sorted(x for x in os.listdir(backups) if not x.startswith("."))[-1]
        man = read(os.path.join(backups, newest, "manifest.txt")) or ""
        check("kept_before " in man and "swapped yes" not in man and "state finished" not in man,
              "its manifest records where the kept copy went, and that no swap happened")
        check(not os.path.exists(os.path.join(backups, ".install-test.lock")), "the lock was released")
        r = run("--rollback", "--go")
        check(r.returncode == 0 and "never swapped" in r.stdout and "did not finish" in r.stdout,
              "rollback says the run did not finish and the app was never swapped (%s)" % r.stderr.strip()[-160:])
        check(ver(kept) == TV and ver(dest) == "0.3.1" and app_proc.poll() is None,
              "the kept copy is back in its slot; the app was left alone, still running")
        check(read(settings) == kept_settings and "settings.json: nothing the test install added" in r.stdout,
              "settings.json untouched (nothing was added by that run)")

        print("\nINSTALL-APP.SH (WHAT build.sh --install USES) KEEPS THE REPLACED APP")
        build = read(os.path.join(HERE, "macapp", "build.sh"))
        check("install-app.sh" in build and 'rm -rf "$DEST"' not in build,
              "build.sh --install goes through install-app.sh and deletes nothing")
        a2 = os.path.join(work, "apps2")
        u2 = os.path.join(work, "upd2")
        os.makedirs(a2)
        make_app(os.path.join(a2, "Mattdaemon.app"), "0.3.1", SIGN_ID, marker="old-install")
        make_app(os.path.join(u2, "Mattdaemon-previous.app"), "0.2.0", SIGN_ID, marker="older")
        e2 = dict(env, MATTDAEMON_INSTALL_DIR=a2, MATTDAEMON_UPDATES_DIR=u2)
        r = subprocess.run(["bash", os.path.join(HERE, "macapp", "install-app.sh"), new_app],
                           env=e2, capture_output=True, text=True, timeout=60)
        check(r.returncode == 0 and ver(os.path.join(a2, "Mattdaemon.app")) == TV,
              "installs (%s)" % r.stderr.strip()[-200:])
        check(marker(os.path.join(u2, "Mattdaemon-previous.app")) == "old-install",
              "the replaced 0.3.1 is the kept copy")
        aside2 = [x for x in os.listdir(u2) if x.startswith("Mattdaemon-0.2.0-kept-")]
        check(len(aside2) == 1 and marker(os.path.join(u2, aside2[0])) == "older",
              "the older kept copy is moved aside next to it (%s)" % aside2)
        broken = os.path.join(fixtures, "broken", "Mattdaemon.app")
        make_app(broken, "0.3.91", SIGN_ID)
        with open(os.path.join(broken, "Contents", "MacOS", "MLSuiteTerminal"), "ab") as f:
            f.write(b"tampered")                     # the seal no longer matches
        before2 = snapshot(work)
        r = subprocess.run(["bash", os.path.join(HERE, "macapp", "install-app.sh"), broken],
                           env=e2, capture_output=True, text=True, timeout=60)
        check(r.returncode != 0 and "nothing was changed" in r.stderr
              and ver(os.path.join(a2, "Mattdaemon.app")) == TV and snapshot(work) == before2,
              "a bundle whose signature is broken is refused before anything moves")

        print("\nMOVED-ASIDE COPIES NEVER LAND ON EACH OTHER")
        for i in range(3):                          # three installs within a second or two
            subprocess.run(["bash", os.path.join(HERE, "macapp", "install-app.sh"), new_app],
                           env=e2, capture_output=True, text=True, timeout=60)
        asides = sorted(x for x in os.listdir(u2) if "-kept-" in x)
        nested = [x for x in asides if any(y.endswith(".app") for y in os.listdir(os.path.join(u2, x)))]
        check(len(asides) == 4 and len(set(asides)) == 4 and not nested,
              "each displaced kept copy has its own name, none moved inside another (%s)" % asides)

        print("\nTHE QUIT STEP MATCHES ONLY THIS BUNDLE'S OWN BINARY, BY EXACT PATH")
        sh_src = open(os.path.join(HERE, "macapp", "install-app.sh")).read() + read(os.path.join(HERE, "install-test.sh"))
        pat = ["pgrep" + " -f", "pkill" + " -f"]
        check(not any(p in sh_src for p in pat), "install-app.sh and install-test.sh have no pattern kills")
        app_proc = start_app()                     # the fake 0.3.1 in the scratch HOME runs
        decoy = subprocess.Popen(["perl", "-e", "sleep 600", os.path.join(a2, "Mattdaemon.app", "Contents",
                                                                        "MacOS", "MLSuiteTerminal")])
        procs.append(decoy)
        r = subprocess.run(["bash", os.path.join(HERE, "macapp", "install-app.sh"), new_app],
                           env=e2, capture_output=True, text=True, timeout=60)
        check(r.returncode == 0 and "Quitting" not in r.stdout and decoy.poll() is None,
              "a process that only MENTIONS the path in its command line is not taken for the app")
        for rel in ("Applications", "./Applications", os.path.join(home, "x", "..", "Applications")):
            before = snapshot(home)
            r = subprocess.run(["bash", os.path.join(HERE, "macapp", "install-app.sh"), new_app],
                               env=dict(env, MATTDAEMON_INSTALL_DIR=rel), cwd=home,
                               capture_output=True, text=True, timeout=60)
            r2 = subprocess.run(["bash", os.path.join(HERE, "install-test.sh"), "--go"],
                                env=dict(env, MATTDAEMON_INSTALL_DIR=rel), cwd=home,
                                capture_output=True, text=True, timeout=60)
            check(r.returncode == 2 and r2.returncode == 2 and "nothing was changed" in r.stderr
                  and snapshot(home) == before and app_proc.poll() is None,
                  "install folder %r is refused by both scripts; the running app is not touched" % rel)
        check(real_pids() == real_pids_before, "the real Mattdaemon's process is the same before and after (%s)"
              % real_pids_before)

        print("\nHOOKS/INSTALL.SH WRITES settings.json ATOMICALLY, IN ITS OWN STYLE")
        for style, text in (("tabs", '{\n\t"theme": "bl\u00e5",\n\t"x": 1\n}\n'),
                            ("4 spaces", '{\n    "theme": "bl\u00e5",\n    "x": 1\n}\n'),
                            ("one line", '{"theme": "bl\u00e5", "x": 1}')):
            h3 = os.path.join(work, "h3-" + style.replace(" ", ""))
            os.makedirs(os.path.join(h3, ".claude"))
            sp = os.path.join(h3, ".claude", "settings.json")
            with open(sp, "w", encoding="utf-8") as f:
                f.write(text)
            r = subprocess.run(["bash", os.path.join(HERE, "hooks", "install.sh")], env=dict(env, HOME=h3),
                               capture_output=True, text=True, timeout=60)
            out = open(sp, encoding="utf-8").read()
            first = text.splitlines()[1] if "\n" in text else None
            style_ok = (out.startswith("{\n" + first + "\n") if first else ("\n" not in out.rstrip("\n")))
            check(r.returncode == 0 and json.loads(out).get("hooks", {}).get("SubagentStart") and style_ok
                  and "bl\u00e5" in out and "\\u00e5" not in out and out.endswith("\n") == text.endswith("\n"),
                  "%s: wired, the existing lines unchanged, non-ASCII kept as is" % style)
            left = [x for x in os.listdir(os.path.join(h3, ".claude")) if x.endswith(".tmp")]
            m1 = os.stat(sp).st_mtime_ns
            r = subprocess.run(["bash", os.path.join(HERE, "hooks", "install.sh")], env=dict(env, HOME=h3),
                               capture_output=True, text=True, timeout=60)
            check(not left and os.stat(sp).st_mtime_ns == m1 and r.returncode == 0,
                  "%s: no temp file left, and a second run does not rewrite it" % style)
        # install.sh runs hooks/hookinstall.py, the one implementation the app shares.
        inst = read(os.path.join(HERE, "hooks", "hookinstall.py"))
        check("hookinstall.py" in read(os.path.join(HERE, "hooks", "install.sh"))
              and "os.replace" in inst and "fsync" in inst and "ensure_ascii=False" in inst and "mkstemp" in inst,
              "install.sh (hookinstall.py) writes through a temp file in the same folder, fsync and os.replace")

        print("\nTHE REAL INSTALL WAS NEVER TOUCHED")
        check(real_state() == real_before, "~/Applications/Mattdaemon.app, ~/.claude hooks and settings, the real kept copy: unchanged")
        check(live_tmux() == tmux_before, "tmux -L mlsterm: the same sessions")
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
        shutil.rmtree(work, ignore_errors=True)
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
