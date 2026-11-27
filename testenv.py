"""Isolation for every test. Import it FIRST, before server or terminal_manager.

    import testenv
    SOCKET = testenv.isolate("focus")

gives the run a tmux server of its own (unique per process, so two runs never
kill each other's), a throwaway config, log, update, bug and worktree folder,
and sets MTS_TEST so the guards in setup.py and terminal_manager.py know this
is a test. At exit the tmux server is killed and the throwaway folder removed.

The user's live server is `-L mlsterm`. A test must never create, type into,
resize or kill anything there: terminal_manager refuses outright when a test
is pointed at it. The socket name still carries "mlsterm" because the status
hook only stamps sessions on Mattdaemon's own servers.

Not a test file itself (no test_ prefix), and not shipped in the app bundle.
"""
import atexit
import os
import shutil
import subprocess
import tempfile

LIVE_SOCKET = "mlsterm"
_owned = []          # (socket, tmpdir) made by this process


def _tmux_bin():
    for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"):
        if os.path.exists(p):
            return p
    return shutil.which("tmux") or "tmux"


def kill_socket(sock):
    """Kill a scratch tmux server and remove its socket file. Never the live one."""
    if not sock or sock == LIVE_SOCKET:
        return
    try:
        subprocess.run([_tmux_bin(), "-L", sock, "kill-server"],
                       capture_output=True, timeout=10)
    except Exception:
        pass
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    path = os.path.join(base, "tmux-%d" % os.getuid(), sock)
    try:
        os.remove(path)
    except OSError:
        pass


def isolate(name):
    """Point this process at its own tmux socket, config and logs. Returns the socket."""
    sock = "mlsterm-test-%s-%d" % (name, os.getpid())
    assert sock != LIVE_SOCKET
    tmp = tempfile.mkdtemp(prefix="mts-test-%s-" % name)
    os.environ["MTS_TEST"] = "1"
    # Plain sessions start the user's login shell ($SHELL -l); a test wants the
    # same quiet bash every time, not whatever the user's ~/.zshrc draws.
    os.environ.setdefault("MTS_SHELL", "/bin/bash")
    os.environ["MTS_TMUX_SOCKET"] = sock
    os.environ["MTS_CONFIG"] = os.path.join(tmp, "cfg", "mts-config.json")
    os.environ["MTS_LOG_DIR"] = os.path.join(tmp, "logs")
    os.makedirs(os.environ["MTS_LOG_DIR"], exist_ok=True)
    # A test that names its own folder for these keeps it (setdefault).
    os.environ.setdefault("MATTDAEMON_UPDATES_DIR", os.path.join(tmp, "updates"))
    os.environ.setdefault("MATTDAEMON_BUGS_DIR", os.path.join(tmp, "bugs"))
    os.environ.setdefault("MTS_WORKTREE_ROOT", os.path.join(tmp, "worktrees"))
    _owned.append((sock, tmp))
    return sock


@atexit.register
def _cleanup():
    for sock, tmp in _owned:
        kill_socket(sock)
        shutil.rmtree(tmp, ignore_errors=True)


def exit(code):
    """Clean up and leave at once, without Python's interpreter shutdown.

    A test that ran the engine in-process leaves daemon threads (stream
    readers, pop-out listeners) behind. At shutdown one of them can still be
    writing to stderr, and Python 3.9 then aborts with "could not acquire lock
    for <stderr>", turning a passing run into a failure. Nothing is left to
    finalise that matters, so flush, clean up and _exit with the real code.
    """
    import sys
    _cleanup()
    del _owned[:]
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except Exception:
            pass
    os._exit(code or 0)
