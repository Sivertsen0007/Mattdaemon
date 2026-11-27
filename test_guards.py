#!/usr/bin/env python3
"""setup.is_test_run() knows a test when it sees one, pytest included.

The guards that keep a test off the user's live tmux server, config and logs
all key off is_test_run(). It knew a test_*.py script, a --selftest flag and
MTS_TEST, but a test collected by pytest runs under the name `pytest` (or
pytest/__main__.py for `python3 -m pytest`), so it passed for the real app.
This runs a stand-in `pytest` package in a child process with MTS_TEST unset
and checks every way pytest can start, plus that the real engine is still
not taken for a test.

It also checks two small engine behaviours:
  a plain session runs the user's own login shell ($SHELL -l), so a zsh user
    gets no "default interactive shell is now zsh" banner, and bash only as
    the fallback,
  a VPS address that cannot be reached, or is not an address at all, gets a
    plain sentence back, never the Python exception (that goes to the log).

Run: python3 test_guards.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
testenv.isolate("guards")

passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


PROBE = "import setup; print('TEST' if setup.is_test_run() else 'APP')"


def run(argv, extra_env=None, cwd=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("MTS_TEST", "PYTEST_CURRENT_TEST")}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (cwd, HERE) if p)
    env.update(extra_env or {})
    r = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=cwd or HERE, timeout=30)
    return (r.stdout.strip() or r.stderr.strip()).splitlines()[-1:] or [""]


def main():
    work = tempfile.mkdtemp(prefix="mts-guards-")
    try:
        # A stand-in pytest: a package whose __main__ imports setup the way a
        # collected test module would, and a `pytest` console script.
        pkg = os.path.join(work, "pytest")
        os.makedirs(pkg)
        open(os.path.join(pkg, "__init__.py"), "w").close()
        with open(os.path.join(pkg, "__main__.py"), "w") as f:
            f.write("import sys; sys.modules.pop('pytest', None); " + PROBE + "\n")
        script = os.path.join(work, "bin", "pytest")
        os.makedirs(os.path.dirname(script))
        with open(script, "w") as f:
            f.write("import sys; sys.modules.pop('pytest', None); " + PROBE + "\n")
        conftest = os.path.join(work, "conftest_like.py")
        with open(conftest, "w") as f:
            f.write("import pytest\n" + PROBE + "\n")

        print("\nWHAT IS A TEST")
        check(run([sys.executable, "-c", PROBE]) == ["APP"],
              "a plain process (the engine, no flags, no MTS_TEST) is not a test")
        check(run([sys.executable, "-c", PROBE], {"MTS_TEST": "1"}) == ["TEST"], "MTS_TEST is")
        check(run([sys.executable, "-m", "pytest"], cwd=work) == ["TEST"],
              "`python3 -m pytest` (argv[0] is pytest/__main__.py) is")
        check(run([sys.executable, script], cwd=work) == ["TEST"], "the `pytest` console script is")
        check(run([sys.executable, conftest], cwd=work) == ["TEST"],
              "a module that runs with pytest imported is")
        check(run([sys.executable, "-c", PROBE], {"PYTEST_CURRENT_TEST": "t.py::x (call)"}) == ["TEST"],
              "PYTEST_CURRENT_TEST (set by pytest while a test runs) is")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    import time
    import server
    tm = server._import_manager()
    print("\nTHE USER'S OWN LOGIN SHELL")
    old_shell = os.environ.get("SHELL")
    os.environ.pop("MTS_SHELL", None)       # testenv pins bash; this is about $SHELL
    try:
        os.environ["SHELL"] = "/bin/zsh"
        check(tm.login_shell() == ["/bin/zsh", "-l"], "SHELL=/bin/zsh starts /bin/zsh -l")
        os.environ["MTS_SHELL"] = "/bin/bash"
        check(tm.login_shell() == ["/bin/bash", "-l"], "MTS_SHELL overrides it")
        os.environ.pop("MTS_SHELL")
        os.environ["SHELL"] = "/bin/rm"
        check(tm.login_shell() == ["/bin/bash", "-l"], "something that is not a shell falls back to bash")
        os.environ.pop("SHELL")
        check(tm.login_shell() == ["/bin/bash", "-l"], "and so does no SHELL at all")
        if tm._tmux_available() and os.path.exists("/bin/zsh"):
            os.environ["SHELL"] = "/bin/zsh"
            r = tm.start_session(name="shelltest")
            sid = (r.get("session") or {}).get("id")
            screen, cmd = "", ""
            for _ in range(40):
                time.sleep(0.2)
                cmd = tm._tmux("display-message", "-p", "-t", tm._sname(sid),
                               "#{pane_current_command}").stdout.strip()
                screen = tm._tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout
                if cmd == "zsh" and screen.strip():
                    break
            check(cmd == "zsh", "a plain session really runs zsh (%r)" % cmd)
            check("default interactive shell" not in screen, "with no 'now zsh' banner")
    finally:
        if old_shell is None:
            os.environ.pop("SHELL", None)
        else:
            os.environ["SHELL"] = old_shell
        os.environ["MTS_SHELL"] = "/bin/bash"

    print("\nA VPS THAT CANNOT BE REACHED")
    for url, want in (("http://not a url", "spaces"),
                      ("http://127.0.0.1:1", "nothing is listening"),
                      ("http://host.invalid", "could not be found"),
                      ("http://127.0.0.1:notaport", "not a number")):
        r = server.setup_save_vps(url, "tok", {})
        err = r.get("error") or ""
        check(not r.get("ok") and want in err and "Errno" not in err and "URLError" not in err
              and "(" not in err, "%s -> %r" % (url, err))
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
