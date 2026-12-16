"""
Terminal Manager - tmux-backed web terminal for the AI-Hub dashboard.

Sessions live in a dedicated tmux server (socket: mlsterm), not as children of
this web server. The PTY here is only a *view* onto tmux: restarting, deploying
or crashing aihub-server tears down the view and leaves the shell - and anything
running in it - untouched. Reconnecting re-attaches and tmux redraws the screen.

The session registry is tmux itself (`tmux list-sessions`), so it survives a
restart of this process. Display names are stored as a tmux user option
(@webname) on each session for the same reason.

Worktree grouping rides the same mechanism: a session opened inside a worktree
carries @webworktree (the worktree id) and @webwtname (its display name), so
`tmux list-sessions` alone says which shells belong together. There is no second
datastore that could disagree with the shells that actually exist.

Persistence rests on the tmux server being owned by cron rather than by this
process: ensure-web-terminals.sh (@reboot + every minute) holds a _keepalive
session open, so the server sits in cron.service's cgroup where a
`systemctl restart aihub-server` - which only kills its own cgroup - cannot reach
it. KillMode=process on aihub-server.service achieves the same thing but needs
root; either is sufficient, neither is needed if the other is in place.

The gap that leaves: if the tmux server is ever down when a session is created,
tmux gets spawned from here and inherits this service's cgroup, so that session
dies on the next restart. The every-minute cron keeps that window under a minute.

Architecture:
  tmux server (independent lifetime)
    └── session web-<sid>  ← the shell; survives everything below
          ↑ attach
      tmux client on a PTY  ← disposable view, owned by this process
          ↑ read
      reader thread → scrollback ring buffer + broadcast queue
          ↑
      SSE stream generators (never touch the PTY fd directly)
"""

import base64
import fcntl
import json
import os
import pty
import queue
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
import unicodedata
import uuid

import terminal_worktree


# ── tmux backend ──

# Dedicated server, isolated from the `farm` tmux. Overridable so a test can run
# a whole app against a scratch socket instead of the one holding the sessions
# you are actually working in - a test that shares the socket shares the size
# heartbeat with them, and the server sizes a session to its smallest viewer.
TMUX_SOCKET = os.environ.get("MTS_TMUX_SOCKET") or "mlsterm"
LIVE_SOCKET = "mlsterm"       # the server holding the user's real sessions
SESSION_PREFIX = "web-"


def _is_test_run():
    try:
        from setup import is_test_run
    except ImportError:
        return False
    return is_test_run()


# Fixed for the life of the process: argv and MTS_TEST do not change under it.
_TEST_RUN = _is_test_run()


def _on_live_socket_in_test():
    """True when a test is pointed at the user's live tmux server.

    Checked at import and again on every tmux call (a test can reassign
    TMUX_SOCKET after import), so a test that forgot to isolate itself fails
    instead of creating, typing into and killing the user's real sessions.
    """
    return _TEST_RUN and TMUX_SOCKET == LIVE_SOCKET


if _on_live_socket_in_test():
    raise RuntimeError("refusing to run a test on the live tmux socket -L %s: "
                       "set MTS_TMUX_SOCKET (see testenv.py)" % LIVE_SOCKET)
TMUX_HISTORY = "50000"        # lines of scrollback tmux keeps per session

# ── View storage (disposable; tmux is the source of truth) ──
views = {}                    # {session_id: TerminalView}
views_lock = threading.RLock()

SCROLLBACK_MAX = 32768        # bytes kept per view for instant replay on reconnect

# New sessions open here so `claude` runs in the project, not in $HOME. Without
# this, tmux new-session inherits the tmux server's cwd (/home/aihub) and you
# cannot launch Claude in the AI-Hub context. Override with TERMINAL_HOME.
START_DIR = os.environ.get("TERMINAL_HOME") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# tmux's ways of saying "definitively gone" vs. "I could not answer you". Only
# the former may be treated as proof of death; a timeout or a fork failure must
# never close a user's session.
_GONE_MARKERS = (
    "no server running",
    "no such file or directory",
    "error connecting to",
    "can't find session",
    "session not found",
)


def _resolve_tmux():
    """Absolute path to a usable tmux binary, or None if none is found.

    A double-clicked .app inherits launchd's minimal PATH (/usr/bin:/bin:...),
    which misses every place tmux normally lives - a Homebrew prefix or a
    userland (~/.local) build. shutil.which alone therefore returns None inside
    the bundled app even when tmux is installed, so we also probe the usual
    absolute locations. MTS_TMUX_BIN overrides everything for odd setups.
    """
    override = os.environ.get("MTS_TMUX_BIN")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    found = shutil.which("tmux")
    if found:
        return found
    home = os.path.expanduser("~")
    for cand in (os.path.join(home, ".local", "bin", "tmux"),
                 "/opt/homebrew/bin/tmux",
                 "/usr/local/bin/tmux",
                 "/usr/bin/tmux"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


# Resolved once at import. Falls back to the bare name so a tmux that only
# appears on PATH later still gets one last chance via the OS resolver.
TMUX_BIN = _resolve_tmux() or "tmux"


def _tmux(*args, timeout=10):
    """Run a tmux command against the dedicated socket.

    Never raises. A timed-out or un-spawnable tmux comes back as a non-zero
    result whose stderr matches no _GONE_MARKER, so callers can tell "tmux says
    no" apart from "tmux did not answer".
    """
    if _on_live_socket_in_test():
        return subprocess.CompletedProcess(
            args, 1, "", "refused: a test may not use the live tmux socket")
    try:
        return subprocess.run(
            [TMUX_BIN, "-L", TMUX_SOCKET, *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, "", "tmux timed out")
    except OSError as e:
        return subprocess.CompletedProcess(args, 1, "", f"tmux failed: {e}")


def _tmux_says_gone(result):
    """True only if tmux positively confirmed the thing does not exist."""
    err = (result.stderr or "").lower()
    return any(m in err for m in _GONE_MARKERS)


def _tmux_available():
    return _resolve_tmux() is not None


_server_options_done = threading.Event()


def _ensure_server_options():
    """Turn the mouse on, once per tmux server.

    tmux ships with `mouse off`, and with it off tmux never asks the client
    terminal for mouse reporting - whatever the pane app wants. So the wheel
    scrolls nothing, and a click on something the app drew (Claude Code's diff
    sidebar and the X that closes it, for one) never reaches it. Every piece of
    mouse handling in static/index.html - the drag that selects, the wheel that
    is swallowed over an unscrollable pane - was written for a mouse that tmux
    was quietly withholding.

    Set globally, not per session: a session that has not set `mouse` itself
    reads the global value, so the ones already running pick this up too.

    Idempotent and best-effort. A tmux that will not answer must never stop a
    session from opening, so the flag is only set on success and the next
    attach simply tries again.
    """
    if _server_options_done.is_set():
        return
    if _tmux("set-option", "-g", "mouse", "on").returncode == 0:
        _server_options_done.set()


_SHELLS = ("zsh", "bash", "sh", "fish", "dash", "ksh", "tcsh", "csh")


def login_shell():
    """The user's own login shell, as argv: `$SHELL -l`, else `/bin/bash -l`.

    A plain session used to start `/bin/bash --login` whatever the user ran,
    so on a Mac (zsh since Catalina) every new shell opened with Apple's
    "the default interactive shell is now zsh" banner, and none of the user's
    zsh setup. MTS_SHELL overrides it (tests that need one exact shell).
    Only an absolute path to an executable shell this list knows is used.
    """
    for cand in (os.environ.get("MTS_SHELL"), os.environ.get("SHELL")):
        if (cand and os.path.isabs(cand) and os.access(cand, os.X_OK)
                and os.path.basename(cand) in _SHELLS):
            return [cand, "-l"]
    return ["/bin/bash", "-l"]


# ── Esc and tmux's escape-time ─────────────────────────────────────────────
# tmux reads ESC followed by another byte within `escape-time` as ONE key,
# Meta+byte. Keys written to a pane a few ms apart (the box's write_keys, a
# vps: batch) then reach the app wrong: vim's `<Esc>:` arrives as M-:, Esc Esc
# as M-Esc, and Esc - Claude Code's interrupt - followed by typing becomes an
# Alt key. tmux 3.5 defaults to 10 ms; 3.4 (the box) to 500 ms, longer than a
# whole tunnel round trip. Two fixes, both needed:
#   - this server's escape-time is lowered to ESCAPE_TIME_MS when it is higher.
#     Input reaches tmux in whole keys from a program, never byte by byte from
#     a slow serial line, so nothing here needs the long wait; a lone Esc only
#     reaches the app sooner. A lower value the user chose is kept.
#   - whatever the value, a write that follows a lone ESC waits until
#     escape-time + 5 ms have passed since it (read from the server, not
#     assumed), so the two are never merged.
ESCAPE_TIME_MS = 10
_ESC_READ_TTL_S = 2.0
_ESC_WAIT_MAX_S = 1.0
_escape_time = {"at": 0.0, "ms": None}
_lone_esc_at = {}             # sid -> monotonic time a lone ESC was written
_esc_lock = threading.Lock()
_escape_time_done = threading.Event()


def _cap_escape_time():
    """Lower this tmux server's escape-time to ESCAPE_TIME_MS if it is higher.
    Best-effort; True once the server is known to be at or below it."""
    r = _tmux("show-options", "-sv", "escape-time")
    try:
        cur = int((r.stdout or "").strip())
    except ValueError:
        return False
    if cur > ESCAPE_TIME_MS:
        if _tmux("set-option", "-s", "escape-time", str(ESCAPE_TIME_MS)).returncode != 0:
            return False
    with _esc_lock:
        _escape_time["at"] = 0.0          # read it afresh next time
    return True


def _ensure_escape_time():
    """_cap_escape_time once per engine (again after a new session, in case
    the tmux server was started afresh)."""
    if not _escape_time_done.is_set() and _cap_escape_time():
        _escape_time_done.set()


def _escape_time_s():
    """This tmux server's escape-time in seconds, read at most every 2 s.
    Unreadable and never read: 500 ms, tmux 3.4's default (the safe side)."""
    now = time.monotonic()
    with _esc_lock:
        if _escape_time["ms"] is not None and now - _escape_time["at"] < _ESC_READ_TTL_S:
            return _escape_time["ms"] / 1000.0
    r = _tmux("show-options", "-sv", "escape-time")
    try:
        ms = max(0, int((r.stdout or "").strip()))
    except ValueError:
        ms = _escape_time["ms"] if _escape_time["ms"] is not None else 500
    with _esc_lock:
        _escape_time.update(at=now, ms=ms)
    return ms / 1000.0


def _esc_gap_s():
    """How long the key after a lone ESC must wait: max(escape-time + 5 ms, 6 ms)."""
    return min(max(_escape_time_s() + 0.005, 0.006), _ESC_WAIT_MAX_S)


def _wait_after_lone_esc(sid, data):
    """Before writing `data`: if the last write to this session was a lone ESC,
    wait until tmux can no longer merge the two. Then note `data` if it is one."""
    with _esc_lock:
        at = _lone_esc_at.pop(sid, None)
    if at is not None:
        since = time.monotonic() - at
        if since < _ESC_WAIT_MAX_S:
            left = _esc_gap_s() - since
            if left > 0:
                time.sleep(left)
    if data == "\x1b":
        with _esc_lock:
            _lone_esc_at[sid] = time.monotonic()


def _sname(sid):
    return f"{SESSION_PREFIX}{sid}"


def _session_exists(sid):
    """Does the tmux session exist?

    Assumes alive unless tmux confirms otherwise. A tmux hiccup (busy server,
    timeout) reporting "gone" would make the stream emit `exit`, which the client
    treats as final and never reconnects from - killing a live session over a
    transient blip.
    """
    r = _tmux("has-session", "-t", _sname(sid))
    if r.returncode == 0:
        return True
    return not _tmux_says_gone(r)


_last_good_sessions = []      # last listing tmux actually answered, for hiccups
_last_good_lock = threading.Lock()


def _list_sessions_raw():
    """(answered, sessions) straight from tmux.

    answered=False means tmux did not give us a usable answer, so the caller must
    not conclude anything - least of all that every session is gone.
    """
    fmt = "#{session_name}\t#{session_created}\t#{window_width}\t#{window_height}\t#{@webname}\t#{@webplan}\t#{@webloop}\t#{pane_current_command}\t#{pane_pid}\t#{@webstate}\t#{@webfile}\t#{session_activity}\t#{@webworktree}\t#{@webwtname}\t#{@webagent}\t#{window_activity}\t#{@webneed}\t#{@webclaude}"
    r = _tmux("list-sessions", "-F", fmt)
    if r.returncode != 0:
        # A dead server genuinely means zero sessions; anything else is unknown.
        return _tmux_says_gone(r), []
    out = []
    for line in r.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not parts[0].startswith(SESSION_PREFIX):
            continue
        sid = parts[0][len(SESSION_PREFIX):]
        try:
            created = float(parts[1])
        except ValueError:
            created = 0.0
        try:
            cols, rows = int(parts[2]), int(parts[3])
        except ValueError:
            cols, rows = 80, 24
        name = parts[4] if len(parts) > 4 and parts[4] else f"Terminal {sid[:4]}"
        plan = parts[5] if len(parts) > 5 else ""
        loop = parts[6] if len(parts) > 6 else ""
        cmd = _norm_cmd(parts[7]) if len(parts) > 7 else ""
        pid = parts[8] if len(parts) > 8 else ""
        webstate = parts[9] if len(parts) > 9 else ""
        webfile = parts[10] if len(parts) > 10 else ""
        worktree = parts[12] if len(parts) > 12 else ""
        wtname = parts[13] if len(parts) > 13 else ""
        agent = parts[14] if len(parts) > 14 else ""
        # Why this session wants you, stamped by the Claude Code hook at the
        # moment it happened: `kind|epoch|headline`. The pane can tell you a box
        # is open; only the hook knows it is ExitPlanMode and not a Bash
        # permission, and only the transcript knows what the turn produced.
        webneed = parts[16] if len(parts) > 16 else ""
        # Which Claude conversation this is (`id|cwd`, stamped by the hook) -
        # what the lifeboat needs to resume it after the machine went down.
        claude = parts[17] if len(parts) > 17 else ""
        # The "has this pane changed?" stamp that lets the status poll skip
        # re-reading a screen that cannot have moved - see _pane_signals.
        #
        # It must be `window_activity`. `session_activity` is NOT an output
        # timestamp despite the name: tmux only touches it from
        # session_update_activity() - session created, client switched onto it -
        # so on a long-lived session it is frozen, measured here as never moving
        # again over minutes of Claude drawing to the pane (tmux 3.4 and 3.5a
        # alike). Keying the cache on it meant the pane was read ONCE and the
        # answer kept forever: whatever the screen said at that moment is what
        # the dot showed all day. A session that happened to be caught mid
        # permission box stayed red long after it was answered; one caught idle
        # never went yellow again. `window_activity` does move on every write to
        # the pane. Both are kept in the key so a tmux that revives
        # session_activity still invalidates.
        activity = "%s/%s" % (parts[11] if len(parts) > 11 else "",
                              parts[15] if len(parts) > 15 else "")
        out.append({
            "id": sid, "name": name, "alive": True,
            "cols": cols, "rows": rows, "created_at": created, "plan": plan,
            "loop": loop, "cmd": cmd, "pid": pid, "webstate": webstate,
            "webfile": webfile, "activity": activity, "webneed": webneed,
            "worktree": worktree, "worktree_name": wtname, "agent": agent,
            "claude": claude,
        })
    out.sort(key=lambda s: s["created_at"])
    with _last_good_lock:
        global _last_good_sessions
        _last_good_sessions = out
    return True, out


def _tmux_sessions():
    """Sessions tmux told us about; [] if it could not tell us."""
    return _list_sessions_raw()[1]


class TerminalView:
    """A tmux client on a PTY, broadcasting output to SSE subscribers.

    Disposable: if this dies the tmux session is unaffected, and the next
    reader re-attaches. Never kill the tmux session from here.
    """

    def __init__(self, sid):
        self.id = sid
        self.process = None
        self.master_fd = None
        self.client_tty = ""     # how tmux knows this client; see _open_view
        self.fd_lock = threading.RLock()   # guards master_fd against the close/read race
        self.scrollback = bytearray()
        self.scrollback_lock = threading.Lock()
        self.modes = _ModeTracker()   # what the client has set; see replay_bytes
        self.subscribers = []
        self.subscribers_lock = threading.Lock()
        self._reader_thread = None
        self._reader_done = threading.Event()
        self._closing = False

    @property
    def attached(self):
        return self.process is not None and self.process.poll() is None

    @property
    def alive(self):
        """Usable only if BOTH the tmux client and its reader thread are up.

        `attached` alone is not enough: if the reader thread dies (an unhandled
        exception, a closed fd) while the tmux client keeps running, the view
        looks healthy and produces nothing forever. Anything deciding whether to
        re-attach must ask this, not `attached`.
        """
        return (self.attached
                and not self._reader_done.is_set()
                and not self._closing)

    def subscribe(self):
        q = queue.Queue(maxsize=256)
        with self.subscribers_lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self.subscribers_lock:
            try:
                self.subscribers.remove(q)
            except ValueError:
                pass

    def broadcast(self, event):
        """Push an event to all subscribers.

        A slow client (backgrounded tab, sleeping laptop) stops draining its
        queue. Previously that filled the queue and the subscriber was dropped
        silently and permanently - the shell kept running but the user never saw
        output again, which read as "my session was closed while I was away".
        Instead we drop the backlog and tell the client it desynced, so it can
        re-request a replay and carry on.
        """
        with self.subscribers_lock:
            for q in self.subscribers:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    try:
                        while True:
                            q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait({"type": "desync"})
                    except queue.Full:
                        pass


def _open_view(sid, cols=80, rows=24):
    """Attach a PTY-backed tmux client to an existing session."""
    if _on_live_socket_in_test():
        raise RuntimeError("refused: a test may not attach to the live tmux socket")
    _ensure_server_options()
    _ensure_escape_time()
    view = TerminalView(sid)

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    # tmux identifies a client by the tty it attached on, and this is the only
    # moment that name is available - the slave is closed a few lines down.
    try:
        client_tty = os.ttyname(slave_fd)
    except OSError:
        client_tty = ""

    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["LANG"] = "en_US.UTF-8"
    env.pop("TMUX", None)  # never let a nested client refuse to attach

    proc = subprocess.Popen(
        [TMUX_BIN, "-L", TMUX_SOCKET, "attach-session", "-t", _sname(sid)],
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        preexec_fn=os.setsid, env=env,
        cwd=os.environ.get("HOME", "/"),
    )
    os.close(slave_fd)

    view.process = proc
    view.master_fd = master_fd
    view.client_tty = client_tty

    t = threading.Thread(target=_reader_loop, args=(view,), daemon=True)
    t.start()
    view._reader_thread = t
    return view


def _get_view(sid, cols=80, rows=24):
    """Return a live view for sid, re-attaching if the previous client died."""
    with views_lock:
        view = views.get(sid)
        if view is not None and view.alive:
            return view
        if view is not None:
            _close_view(view)
        if not _session_exists(sid):
            return None
        view = _open_view(sid, cols, rows)
        views[sid] = view
        return view


# ── Public API ──

def list_sessions():
    """Return all sessions, straight from tmux."""
    if not _tmux_available():
        return {"ok": False, "error": "tmux not installed", "sessions": []}
    answered, sessions = _list_sessions_raw()
    if not answered:
        # tmux did not answer (busy, timed out). Reaping here would close every
        # view over a blip; reporting [] would make the client hide the user's
        # terminals and helpfully open a brand new one. Serve the last answer we
        # trust and change nothing.
        with _last_good_lock:
            return {"ok": True, "sessions": list(_last_good_sessions), "stale": True}
    live = {s["id"] for s in sessions}
    # Take the dead views out of the map under the lock, then tear them down
    # outside it. _close_view terminates a tmux client and waits on it, and
    # holding views_lock across that stalls every keystroke, resize and stream
    # attach on the box for as long as the wait takes - a freeze that arrives
    # exactly when a session ends, which is the worst possible moment.
    with views_lock:
        dead = [views.pop(sid) for sid in [k for k in views if k not in live]]
    for view in dead:
        _close_view(view)
    return {"ok": True, "sessions": sessions}


# ── Activity classification for the dashboard status dots ──
# Read a session's visible tmux pane and infer what it is doing, so the browser
# can colour every session's dot from ONE poll without holding a live stream per
# session (which the browser's ~6-connections-per-host limit would cap at ~6):
#   working   = something is running (Claude shows "esc to interrupt")
#   attention = a prompt is waiting for you (permission box / yes-no question)
#   idle      = alive and waiting for input
#   offline   = the tmux session is gone
def _loop_deadline(raw):
    """Seconds-since-epoch this session's loop is armed until, or 0.

    @webloop carries a DEADLINE rather than a bare on/off flag so the state can
    heal itself: a loop that dies, crashes, or is killed stops refreshing the
    stamp and the session goes honestly idle once it lapses. An on/off flag
    would strand the session yellow forever - lying in the other direction.
    """
    if not raw:
        return 0.0
    try:
        return float(str(raw).split(":", 1)[0])
    except (TypeError, ValueError):
        return 0.0


# Commands that mean "nothing is running here". A shell at its prompt is idle;
# an agent sitting at its input box is idle too - claude and codex both - and
# only its own UI text (below) can tell its idle apart from its working. Every
# OTHER foreground command -
# npm, pytest, git, curl, a build - IS work, and the pane text alone cannot see
# it: a quiet build looks exactly like a quiet prompt.
#
# 'node' is listed as quiet on purpose. Some Claude installs show up as node, so
# excluding it would strand those sessions permanently yellow - a dot that lies
# every second is worse than one that misses a bare `node script.js`.
_QUIET_CMDS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tmux",
               "claude", "codex", "node"}

# A background job (`cmd &`) or a command Claude launched with run_in_background
# never changes pane_current_command and prints no "esc to interrupt", so the
# text + foreground-command checks both miss it and the dot stays green while
# real work runs. To catch it we look at the pane's process SUBTREE instead.
#
# Idle spine = the login shell + a single childless `claude`/`node` under it
# (empirically an idle Claude session is exactly `bash -> claude` with claude a
# leaf). Anything running below that spine is live work -> yellow.
_SPINE_SHELLS = {"bash", "zsh", "sh", "fish", "dash", "ksh",
                 "-bash", "-zsh", "-sh", "tmux", "login"}
# Ambiguous runtimes: a childless one is idle scaffolding (an idle Claude often
# shows as `node`); one that has spawned children is doing work. Kept in step
# with the `node` reasoning in _QUIET_CMDS - miss a bare `node x.js`, never lie.
# `codex` is here for the same reason `claude` is: it keeps children that are
# not its main loop (the shells it runs commands in), and it says "esc to
# interrupt" on its own while it is genuinely busy - which is caught above.
_AMBIGUOUS_RUNTIME = {"claude", "codex", "node"}
# The agents themselves. Codex ships as an npm shim, so an idle one is
# `bash -> node -> codex`: a node with exactly one child, and that child IS the
# agent (see _subtree_has_work).
_AGENT_RUNTIME = {"claude", "codex"}

# Claude Code renames its own process to its version, so on macOS tmux reports
# the pane's foreground command as e.g. "2.1.199" instead of "claude". A bare
# version string is therefore treated like the ambiguous claude/node runtime:
# idle at its prompt unless its process subtree is actually doing work. Without
# this an idle Claude session shows a version cmd that is not in _QUIET_CMDS and
# gets wrongly painted yellow (working) forever.
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)+$")


def _norm_cmd(name):
    """A process name as the status code compares it: the basename, without a
    trailing ".exe". Newer Claude Code builds run as `claude.exe` on macOS too;
    unnormalised that name is not in _QUIET_CMDS, so every idle Claude session
    read as "some other program is running" and its dot stayed yellow."""
    n = (name or "").strip()
    n = n.rsplit("/", 1)[-1]
    if n.lower().endswith(".exe"):
        n = n[:-4]
    return n


def _looks_like_version(cmd):
    return bool(cmd and _VERSION_RE.match(cmd.strip()))


# A foreground `node` is ambiguous: it is how some Claude installs show up
# (`node .../@anthropic-ai/claude-code/cli.js`) and how Codex's npm shim runs, but
# it is ALSO `npm run build`, `node build.mjs`, vite, a dev server, an
# orchestrator driving several Claude workers. Only the first kind may have its
# children (MCP servers, background shells) waved through as "not work"; anything
# else under node is exactly the work the dot must show. So a node is only the
# agent when its SCRIPT is Claude's or Codex's own entry point. Codex's shim
# additionally has exactly one child, the native `codex`. Everything else falls
# through to the normal subtree check.
#
# The script is the first argument that is not one of node's own options
# (`node --max-old-space-size=8192 .../claude-code/cli.js` is still Claude). A
# flag is never the script, whatever it is called, and neither is the value of
# an option known to take one (`node -r /x/claude build.mjs` runs build.mjs).
# Once options were skipped the script must be a path (contain a "/"), so an
# option we do not know that takes a bare value (`node --label codex build.mjs`)
# cannot pass its value off as Codex. `-e`/`-p`/`-i` run no script at all.
_CLAUDE_SCRIPT_RE = re.compile(r"(?:^|/)(?:claude|claude-code/cli\.(?:js|mjs|cjs))$")
_CODEX_SCRIPT_RE = re.compile(r"(?:^|/)(?:codex|codex/bin/codex\.(?:js|mjs|cjs))$")
_NODE_VALUE_OPTS = {
    "-r", "--require", "--import", "--loader", "--experimental-loader",
    "-C", "--conditions", "--title", "--env-file", "--input-type",
    "--inspect-port", "--debug-port", "--redirect-warnings", "--openssl-config",
    "--icu-data-dir", "--diagnostic-dir", "--report-dir", "--report-directory",
    "--report-filename", "--secure-heap", "--secure-heap-min", "--stack-size",
    "--max-old-space-size", "--max-semi-space-size", "--cpu-prof-dir",
    "--heap-prof-dir", "--heapsnapshot-signal", "--watch-path", "--experimental-config-file",
}
_NODE_NO_SCRIPT = {"-e", "--eval", "-p", "--print", "-i", "--interactive", "-c", "--check"}


def _node_script(argv):
    """The script a node command line runs, or "" when it runs none we can name."""
    args = list(argv[1:])
    k = 0
    while k < len(args):
        a = args[k]
        if a == "--":
            k += 1
            break
        if a == "-" or not a.startswith("-"):
            break
        name = a.split("=", 1)[0]
        if name in _NODE_NO_SCRIPT:
            return ""
        k += 2 if ("=" not in a and name in _NODE_VALUE_OPTS) else 1
    script = args[k] if k < len(args) else ""
    if script == "-" or (k > 0 and "/" not in script):
        return ""
    return script


def _procargs2(pid):
    """argv from macOS's KERN_PROCARGS2 sysctl, or None.

    `ps -o args=` joins argv with spaces, so a script under
    "~/Library/Application Support/..." came back cut in two. The kernel keeps
    the real argv: an int argc, the exec path, NUL padding, then argc
    NUL-terminated strings. Only our own user's processes can be read, which
    is every process in our panes."""
    import sys
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        import struct
        libc = ctypes.CDLL(None, use_errno=True)
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax),     # CTL_KERN, KERN_ARGMAX
                       ctypes.byref(size), None, 0) != 0 or argmax.value <= 0:
            return None
        buf = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, int(pid)), 3, buf,          # KERN_PROCARGS2
                       ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[:size.value]
        if len(raw) < 4:
            return None
        argc = struct.unpack("i", raw[:4])[0]
        k = raw.index(b"\0", 4)                  # end of the exec path
        while k < len(raw) and raw[k:k + 1] == b"\0":
            k += 1
        out = []
        while len(out) < argc and k < len(raw):
            e = raw.index(b"\0", k) if b"\0" in raw[k:] else len(raw)
            out.append(raw[k:e].decode("utf-8", "replace"))
            k = e + 1
        return out if len(out) == argc and argc > 0 else None
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        return None


def _rejoin_paths(tokens):
    """`ps -o args=` split on spaces, with paths that contain spaces put back.

    The last resort when neither /proc nor the sysctl can be read: a token
    starting with "/" is joined with the ones after it for as long as the
    longer string is a path that exists, so ".../Application" + "Support/x/cli.js"
    becomes one argument again."""
    out, k = [], 0
    while k < len(tokens):
        cur, used = tokens[k], k + 1
        if cur.startswith("/"):
            for m in range(k + 1, len(tokens)):
                cand = " ".join(tokens[k:m + 1])
                if os.path.exists(cand):
                    cur, used = cand, m + 1
                elif not os.path.exists(os.path.dirname(cand) or "/"):
                    break
        out.append(cur)
        k = used
    return out


def _proc_argv(pid):
    """A process's argv as a list, or [] (only ever asked for node panes).

    Linux (the box) reads /proc/<pid>/cmdline and macOS the KERN_PROCARGS2
    sysctl, both of which keep an argument with spaces in it whole. Only if
    both fail is `ps -o args=` used, split on spaces with existing paths
    joined back up (_rejoin_paths)."""
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as f:
            raw = f.read()
        if raw:
            return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
    except OSError:
        pass
    argv = _procargs2(pid)
    if argv:
        return argv
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=3).stdout
    except (subprocess.SubprocessError, OSError):
        return []
    return _rejoin_paths(out.split())


def _node_hosts_agent(pane_pid, kids):
    """Is the pane's foreground node process Claude or Codex itself?"""
    if not pane_pid or not kids:
        return False
    stack = list(kids.get(str(pane_pid), []))
    seen = set()
    while stack:
        pid, comm = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        c = (comm or "").lower()
        if c in _SPINE_SHELLS:
            stack.extend(kids.get(pid, []))
            continue
        if c != "node":
            continue
        script = _node_script(_proc_argv(pid))
        if _CLAUDE_SCRIPT_RE.search(script):
            return True
        children = kids.get(pid) or []
        if (len(children) == 1 and (children[0][1] or "").lower() == "codex"
                and _CODEX_SCRIPT_RE.search(script)):
            return True                    # the codex shim: node codex.js -> codex
    return False


def _agent_foreground(cmd, pane_pid="", kids=None):
    """True when the pane's foreground process is the agent itself.

    `claude`, `codex` and a bare version string (Claude renames its process to
    e.g. "2.1.251") are the agent outright. A `node` is the agent only when
    _node_hosts_agent can show it is; otherwise it is a build or a server, and
    whatever runs under it is real work.
    """
    c = (cmd or "").lower()
    if c in _AGENT_RUNTIME or _looks_like_version(cmd):
        return True
    if c == "node":
        return _node_hosts_agent(pane_pid, kids)
    return False


# How much of the bottom of a pane counts as "what this session is doing or
# asking right now". A permission box, a y/n, and Claude's "esc to interrupt"
# spinner all sit within a few lines of the input; anything higher up is
# transcript - already dealt with, or merely text that happens to contain the
# words. Sized to cover a multi-line permission box plus the input and status
# rows beneath it.
#
# This matters more on a Mac than on the box: the Claude Code hooks that stamp
# @webstate are not installed here, so for local sessions the pane text is the
# ONLY signal. Scanning the whole screen meant any transcript containing "(y/n)"
# - documentation, a code block, an old answered prompt - painted the session
# red until something scrolled it away.
#
# Counted in non-blank rows, the same 25 on the Mac and the box. Prompt wording
# is no longer read from this tail but from _prompt_region (the dialog itself);
# _pane_tail stays as a helper for "the last drawn rows".
_PROMPT_TAIL_LINES = 25


def _pane_tail(low):
    """The live region of a captured pane: its last few rows above the blank
    padding (see _unpadded_lines)."""
    return "\n".join([ln for ln in _unpadded_lines(low) if ln.strip()][-_PROMPT_TAIL_LINES:])


# A pick-one box: the selector caret sitting on a numbered option. Every dialog
# that stops and waits for you draws this same shape - a tool permission, a plan
# waiting for its go-ahead, a multiple-choice question - and they word themselves
# differently enough that matching their prose one phrase at a time has always
# missed some. A plan approval says "Would you like to proceed?", which nothing
# here was looking for, so a session sat green while it waited on you.
#
# The caret alone would not do: it also draws the input line you type into. With
# a number after it, it is a list, and a list in the live region is one nobody
# has answered.
# Two carets, because two agents draw this box: Claude selects with ❯ (u276f),
# Codex with › (u203a). Matching only Claude's is why a Codex session waiting on
# an approval sat green - the one thing the dot exists to tell you.
_CHOICE_RE = re.compile(r"^\s*[\u276f\u203a]\s*\d+[.)]\s+\S", re.M)

# "y/n" as a standalone token. A bare substring test matched paths:
# "tooling/glossary/nl.json" contains y/n, so a session whose brief named that
# file sat red all day asking nothing.
_YN_RE = re.compile(r"(?<![\w/])y/n(?![\w/])")


# Claude's live spinner row: a star glyph, a gerund ending in an ellipsis, then a
# parenthesised timer - "✽ Schlepping… (4m 57s · ↓ 2.2k tokens)". Newer Claude
# Code no longer prints "esc to interrupt", so this row is the pane's only proof
# that a turn is running. It matters most in auto mode: PermissionRequest stamps
# `attention`, auto mode then approves the call itself, and no hook fires again
# until PostToolUse - so a long approved command (a 5-minute prod promote) sat
# red asking for an approval nobody needed to give. The finished form "✻ Worked
# for 2m 3s" has no ellipsis, so an idle pane does not match. It is only read in
# the live rows (see _live_region): the same shape in the transcript is prose.


# ── Claude's live rows: what the agent is doing NOW, never what it once said ──
#
# Claude Code draws the same frame at the bottom of every session:
#
#     <transcript>
#     ✻ Precipitating… (59s · ↓ 334 tokens)        <- the status row (live)
#       ⎿  ☐ a todo item                            (its sub-rows, indented)
#                          ✔ Update installed         (a right-aligned notice)
#     ──────────────────────────────────────────    <- the input box
#     ❯ what you are typing
#     ──────────────────────────────────────────
#       Opus | repo:main | 25%                      <- the footer (live)
#       ⏵⏵ auto mode on · esc to interrupt · ↓ to manage
#
#       ⏺ main                                      <- the agent rail
#       ◯ general-purpose  Running tests  17m · ↓ 235k tokens
#
# "esc to interrupt" and the spinner only mean "working" when they are IN that
# frame: the status row straight above the input box, or the footer straight
# below it. Anywhere higher up they are transcript - Claude explaining this very
# code, a reply with a "* Loading… (see below)" bullet - and matching them there
# pinned quiet sessions yellow.
#
# The frame also says whether the prompt is back: Claude hides its input box
# while a permission box, a plan approval or a question is open, so an input box
# on screen means nothing is being asked, whatever a left-over stamp says.
#
# Because of that the frame must be the REAL one, anchored where Claude draws
# it: both rules and the ❯ in column 0, and below the closing rule nothing in
# column 0 at all (only the indented footer and agent rail, then padding). A
# copy of the frame printed in the transcript (a diagram in a reply, a
# capture-pane result) is indented, or has transcript or a dialog below it,
# and never counts. Even so, a box asking something always outranks whatever
# the frame says (classify_session checks it first).
#
# A pane that has no such frame (Codex, an older Claude, a plain shell) is read
# from its last few non-blank rows, with the stricter shapes below: a spinner
# needs its timer, and "esc to interrupt" must sit in a status row's brackets or
# between its separators, not in a sentence.
# A rule may carry the session's name ("──── my-session ──") when it was renamed.
_RULE_RE = re.compile(r"^[\u256d\u2570]?[\u2500\u2501]{4,}(?: [^\n]{1,80}? [\u2500\u2501]{2,})?[\u256e\u256f]?\s*$")
_INPUT_RE = re.compile(r"^(?:\u276f|\u2502\s*>)(?:\s|$)")
_NUMBERED_RE = re.compile(r"^(?:\u2502\s*)?[\u276f\u203a>]\s*\d+[.)]\s")
# Glyph, a status verb (one or more words) ending in an ellipsis, then a
# bracket that opens with the timer ("(59s", "(4m 57s", "(1h 2m") or carries
# one of the status words. "(see the note)" and "(step 2)" are prose.
_LIVE_SPINNER_RE = re.compile(
    r"^\s*[\u00b7\u2722\u2733\u2736\u273b\u273d*]\s+\S[^\n\u2026]{0,60}\u2026\s+"
    r"\((?:\d+[hms]\b|[^)\n]*(?:esc to interrupt|tokens|thinking))", re.I)
_ESC_ROW_RE = re.compile(r"[(\u00b7\u2022][^()\n]*?\besc to interrupt\b\s*(?:[)\u00b7\u2022]|$)", re.I)
# What Claude prints where the turn was when you pressed Esc.
_INTERRUPTED_RE = re.compile(r"^\s*\u23bf\s*interrupted\b", re.I)
_LIVE_FALLBACK_ROWS = 6        # bottom non-blank rows read when there is no frame
# Without Claude's frame, an "esc to interrupt" row must also LOOK like a status
# row: it starts with a status glyph (Codex's "• Working (12s • esc to
# interrupt)", a spinner star, a braille spinner, an older Claude's "⏵⏵" footer).
# `grep -n "· esc to interrupt" file` in a plain shell prints the same words
# behind "file:line:", and a quoted footer behind "#": neither is a status row.
# On top of this a frameless spinner only counts while the foreground process
# IS an agent (classify_session): a shell has no live status row at all.
_FRAMELESS_ROW_RE = re.compile(
    r"^\s*(?:[\u2022\u25e6\u00b7\u2722\u2733\u2736\u273b\u273d*\u23f5]|[\u2800-\u28ff])")
_INPUT_BOX_ROWS = 16           # the tallest input box (multi-line typing) we look through


def _unpadded_lines(text):
    """The pane's rows without the blank padding below the last drawn row.

    `capture-pane -p` returns every row of the pane. After /clear, or in a fresh
    session, Claude's frame sits at the TOP of a tall pane and the rest is blank,
    so "the last 20 rows" was 20 empty rows and a permission box or a spinner
    above them was never seen."""
    lines = (text or "").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


# The agent rail, when it has the focus, draws its caret in column 0 under the
# input box ("❯ ⏺ main", "❯ ◯ general-purpose ..."). That row is chrome too.
_RAIL_CARET_RE = re.compile(r"^\u276f\s+[\u23fa\u25ef\u25cf\u25cb]")
_OPTION_RE = re.compile(r"^\s*\d+[.)]\s")


def _input_box(lines):
    """(top, bottom) row indexes of Claude's real input box, or None.

    From the last drawn row up, every row must be blank, indented (footer,
    agent rail) or the rail's own caret, until the closing rule in column 0;
    above it, within the box, the opening rule in column 0 with the ❯ input line
    straight under it.

    What you type is never read as a dialog: a numbered list typed into the box
    ("❯ 1. first", "  2. second", shift-Enter between items) is still the input
    box. A pick-one list that happens to start right under a rule is told apart
    by what is BELOW its closing rule: Claude's question box puts its last
    option there ("  5. Chat about this"), and the input box puts its footer
    (statusline, mode row, agent rail), never a numbered option."""
    j = len(lines) - 1
    while j >= 0 and (not lines[j].strip() or lines[j][:1].isspace()
                      or _RAIL_CARET_RE.match(lines[j])):
        j -= 1
    if j < 2 or not _RULE_RE.match(lines[j]):
        return None
    for i in range(j - 1, max(-1, j - _INPUT_BOX_ROWS), -1):
        if _RULE_RE.match(lines[i]):
            if i + 1 >= j or not _INPUT_RE.match(lines[i + 1]):
                return None
            below = next((ln for ln in lines[j + 1:] if ln.strip()), "")
            if _OPTION_RE.match(below) or _NUMBERED_RE.match(below.lstrip()):
                return None
            return i, j
    return None


# Where a waiting pane's question is. Prompt wording ("do you want to", "y/n",
# "❯ 1.") is everywhere in ordinary chat - "What do you want to do?" - so it is
# only ever matched in the dialog itself, never in a flat run of transcript:
#
#   - Claude's real input box on screen: no region at all. Claude hides that
#     box while any permission, plan or question is open, so its presence
#     proves nothing is being asked.
#   - otherwise, from the dialog's opening rule or box border (column 0) down to
#     the last drawn row. The dialog starts below the last transcript entry
#     ("⏺ ..." in column 0, "● ..." in some Claude versions), at the topmost
#     rule or border after it.
#   - a pane with no such rule (a shell, an installer, Codex): its last
#     _PROMPT_FALLBACK_ROWS non-blank rows, so a y/n at the bottom stays red.
_PROMPT_FALLBACK_ROWS = 8
_BORDER_RE = re.compile(r"^[\u256d\u250c]")


def _prompt_region(raw):
    """The rows a prompt may be read from, as one string ("" when none)."""
    lines = _unpadded_lines(raw)
    if _input_box(lines) is not None:
        return ""
    start = None
    for k in range(len(lines) - 1, -1, -1):
        ln = lines[k]
        if ln.startswith(("\u23fa", "\u25cf")):     # ⏺ / ● : a transcript entry
            break
        if _RULE_RE.match(ln) or _BORDER_RE.match(ln):
            start = k
    if start is None:
        rows = [ln for ln in lines if ln.strip()][-_PROMPT_FALLBACK_ROWS:]
    else:
        rows = [ln for ln in lines[start:] if ln.strip()]
    return "\n".join(rows)


def _live_region(raw):
    """What the bottom frame of a pane says, as a dict:

    input_ready  Claude's real input box is on screen, so no box is asking anything
    working      a live spinner or "esc to interrupt" in the status row/footer
    interrupted  the turn above the input box ends in "⎿ Interrupted"
    """
    lines = _unpadded_lines(raw)
    box = _input_box(lines)
    if box is None:
        rows = [ln for ln in lines if ln.strip()][-_LIVE_FALLBACK_ROWS:]
        return {"input_ready": False,
                "working": any(_LIVE_SPINNER_RE.match(ln)
                               or (_FRAMELESS_ROW_RE.match(ln) and _ESC_ROW_RE.search(ln))
                               for ln in rows),
                "interrupted": any(_INTERRUPTED_RE.match(ln) for ln in rows)}
    top, bottom = box
    footer = []
    for ln in lines[bottom + 1:]:
        if not ln.strip():
            break
        footer.append(ln)
    # Up from the input box: skip blank rows and right-aligned notices, collect
    # indented sub-rows, stop at the first row that starts in column 0 - the
    # status row while a turn runs, the last transcript entry when it does not.
    block, head = [], ""
    for ln in reversed(lines[max(0, top - 14):top]):
        if not ln.strip() or len(ln) - len(ln.lstrip()) >= 20:
            continue
        block.append(ln)
        if not ln[:1].isspace():
            head = ln
            break
    working = bool(head and _LIVE_SPINNER_RE.match(head)) or any(
        "esc to interrupt" in ln.lower() for ln in footer)
    return {"input_ready": True, "working": working,
            "interrupted": any(_INTERRUPTED_RE.match(ln) for ln in block)}


# ── Why a waiting pane is waiting (inference, not fact) ─────────────────────
#
# The Claude Code hook is the EXACT source for this (see _parse_need): it knows
# the tool name, so it can say "ExitPlanMode" rather than "a box is open". But
# Codex has no hooks, and neither does a plain `apt` asking y/n, so a waiting
# pane must still be readable off its own live region. Everything here is
# therefore best-effort and is reported with source="pane", so the UI can show
# the raw prompt line rather than pass inference off as certainty.
#
# Deliberately NOT used by classify_session: the dot's rank order is untouched
# by any of this, so nothing below can change a session's colour.

# Box drawing + block elements. Every agent draws its prompt inside a frame, and
# the frame is noise in a headline.
_BOX_RE = re.compile("[─-╿▀-▟]")

# The same pick-one shape as _CHOICE_RE, but tolerant of a leading frame edge,
# because an option INSIDE a box starts with the border and not with the caret.
# _CHOICE_RE itself is load-bearing for the status dots and is left exactly as
# it is - this is only ever used to find where a headline stops.
_OPT_RE = re.compile(r"^[\s│┃║|]*[❯›]\s*\d+[.)]\s+\S")

# Lines that are true of every prompt and therefore say nothing about this one.
_GENERIC = (
    "do you want to proceed?", "would you like to proceed?",
    "do you want to make this edit", "do you want to create",
    "press enter to confirm or esc to cancel", "press enter to continue",
    "esc to cancel", "(y/n)", "y/n",
)

_MAX_HEADLINE = 90


def _clean_line(line):
    return " ".join(_BOX_RE.sub(" ", line).split())


def _trim(text):
    text = (text or "").strip()
    return text[:_MAX_HEADLINE - 1] + "…" if len(text) > _MAX_HEADLINE else text


# How long a finished turn stays news. A `done` item is the one kind that is not
# blocking - nothing is stopped waiting for it - so left alone it would turn the
# strip into a list of everything you ever ignored. Half an hour is roughly how
# long "the build finished, your move" stays true.
_DONE_TTL = 1800.0


def _parse_webneed(raw):
    """(kind, epoch, headline) from a `kind|epoch|headline` stamp.

    ("", 0.0, "") when there is no stamp. The epoch is what the strip sorts and
    ages by: "waiting 4m" is this number, and a `done` item expires against it.

    No TTL for the blocking kinds, unlike @webstate. A `working` stamp has to
    expire because a session whose agent died mid-turn never fires Stop and
    would sit yellow for ever. An approval or a question is only ever READ for a
    session the dots already classified as waiting, so a stale stamp cannot
    strand anything: if nothing is waiting, nobody asks what it wants.
    """
    parts = (raw or "").split("|", 2)
    if len(parts) < 3 or not parts[0].strip():
        return "", 0.0, ""
    try:
        ts = float(parts[1])
    except ValueError:
        ts = 0.0
    return parts[0].strip(), ts, parts[2].strip()


def session_need(sid, webneed="", activity="", state="", webstate=""):
    """Why a session wants you: {"kind", "headline", "ts", "source"}, or None.

    Three cases, and they are not the same question.

    A session the dots call `attention` is BLOCKED on you, and the only thing
    left to establish is what for. Two sources answer that, and the order is the
    point: the hook was handed the tool name and its input at the moment the
    turn stopped, so it can say "plan" where the pane shows the same box as a
    Bash permission. The pane scrape is the floor underneath it - it answers for
    a session that was already waiting when the hook was installed, and for an
    agent that fires no hooks at all.

    A session that is `idle` is not blocked, but it may still be news: a turn
    that did real work and then stopped stamps `done`, which is "the build
    finished, your move". That one ages out, because nothing is waiting on it.

    And a session whose `working` stamp has gone stale while the dot has already
    fallen back to idle is neither: its agent died mid-turn and never fired
    Stop. Nothing is going to arrive, and nothing is asking - which is exactly
    why it needs saying out loud rather than sitting quietly green.

    Only ever asked about a session that is already waiting or already idle, and
    the pane read it may do is the cached one, so this adds no work to a poll.
    """
    kind, ts, headline = _parse_webneed(webneed)

    if state == "attention":
        if kind and kind not in ("done",):
            return {"kind": kind, "headline": headline, "ts": ts, "source": "hook"}
        signals = _pane_signals(sid, activity)
        if not signals or len(signals) < 4:
            return None
        pkind, pheadline = signals[2], signals[3]
        if not pkind and not pheadline:
            return None
        # No stamp to date it by, so "waiting" starts from now. Honest about
        # what it knows: the pane can say WHAT is being asked, never since when.
        return {"kind": pkind or "question", "headline": pheadline,
                "ts": 0.0, "source": "pane"}

    if state != "idle":
        return None

    if kind == "done" and ts and time.time() - ts < _DONE_TTL:
        return {"kind": "done", "headline": headline, "ts": ts, "source": "hook"}

    ws, ws_ts = _parse_webstate((webstate or "").strip().lower())
    if (ws == "working" and ws_ts
            and _WEBSTATE_WORKING_TTL <= time.time() - ws_ts < _WEBSTATE_WORKING_TTL + _STUCK_TTL):
        return {"kind": "stuck", "headline": "stopped mid-turn",
                "ts": ws_ts, "source": "hook"}
    return None


def _pane_reason(raw_tail, low_tail):
    """(kind, headline) for a pane that is waiting on you.

    kind is one of approval / plan / question, or "" when the pane is waiting in
    a way we cannot name - the caller then falls back to a generic item, which
    is still better than silence.
    """
    lines = raw_tail.splitlines()
    first_opt = next((i for i, ln in enumerate(lines) if _OPT_RE.match(ln)), len(lines))

    # The block above the options, cleaned of the frame and of the lines that
    # every prompt carries. What is left is what makes THIS prompt specific.
    said = []
    for ln in lines[:first_opt]:
        c = _clean_line(ln)
        if not c or c.lower() in _GENERIC:
            continue
        if said and said[-1] == c:
            continue
        said.append(c)

    kind = ""
    if "do you trust the contents of this directory" in low_tail:
        return "approval", "Folder trust"
    if ("no, keep planning" in low_tail or "ready to code?" in low_tail):
        kind = "plan"
    elif "would you like to run the following command?" in low_tail:
        # Codex names the command on its own line; that IS the headline.
        cmd = next((_clean_line(ln) for ln in reversed(lines[:first_opt])
                    if _clean_line(ln).startswith("$ ")), "")
        return "approval", _trim(cmd.lstrip("$ ").strip() or "run a command")
    elif ("do you want to" in low_tail or "don't ask again" in low_tail
          or "y/n" in low_tail or "press enter to confirm" in low_tail
          or "press enter to continue" in low_tail):
        kind = "approval"
    elif first_opt < len(lines):
        # A pick-one list with none of the wording above: a question.
        kind = "question"
    elif "would you like to proceed" in low_tail:
        kind = "plan"

    if not kind:
        return "", ""
    # The last two lines of the block are the specific ones: a Claude permission
    # box reads "Bash command" then the command itself, so taking the tail of
    # the block is what names the thing rather than its category.
    return kind, _trim(" - ".join(said[-2:]))


def _build_proc_tree():
    """One ps snapshot -> {ppid: [(pid, comm), ...]} for the whole box.

    Built once per all_states() poll so classifying N sessions is one cheap call,
    not N. Zombies are dropped so a finished-but-unreaped child never strands a
    session yellow. Returns {} on any failure (callers then skip the subtree
    check and fall back to the text/foreground heuristics).
    """
    kids = {}
    try:
        out = subprocess.run(["ps", "-eo", "ppid=,pid=,stat=,comm="],
                             capture_output=True, text=True, timeout=5).stdout
    except (subprocess.SubprocessError, OSError):
        return kids
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        ppid, pid, stat, comm = parts
        if "Z" in stat:            # skip zombies / <defunct>
            continue
        kids.setdefault(ppid, []).append((pid, _norm_cmd(comm)))
    return kids


def _subtree_has_work(pane_pid, kids):
    """True if the pane's process subtree holds a live command beyond the idle
    spine (login shell + a lone idle Claude). Catches foreground builds AND
    background jobs / Claude run_in_background work that the text check cannot."""
    if not pane_pid or not kids:
        return False
    seen = set()
    stack = list(kids.get(pane_pid, []))
    while stack:
        pid, comm = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        c = (comm or "").lower()
        if c in _AMBIGUOUS_RUNTIME:
            # Idle Claude/node is a childless leaf; children => real work. The
            # exception is a runtime whose only children are the agent it is
            # there to run (the codex shim): step through to the agent and judge
            # THAT by the same rule.
            children = kids.get(pid) or []
            if children and all((cm or "").lower() in _AGENT_RUNTIME
                                for _, cm in children):
                stack.extend(children)
                continue
            if children:
                return True
            continue
        if c in _SPINE_SHELLS:
            # A nested shell only counts if something runs under it.
            stack.extend(kids.get(pid, []))
            continue
        # Any other live process in the subtree is a running command.
        return True
    return False


# A `working` @webstate stamp carries the epoch it was written at (kind:ts). A
# genuinely busy Claude re-stamps it on every hook (PreToolUse/PostToolUse) and
# also shows "esc to interrupt"/agent rows in the pane, so a stamp that has gone
# quiet for longer than this is stale - a turn that was interrupted (Esc/Ctrl-C)
# or crashed before its Stop hook could reset it to idle. Ageing it out stops
# such sessions being stranded yellow forever.
_WEBSTATE_WORKING_TTL = 90.0

# An `attention` stamp is only consulted for a pane where Claude's input box is
# not on screen (see classify_session). This is the floor under that: a pane we
# cannot read that way still stops being red half an hour after the question was
# asked. The idle Notification in the hook normally clears it long before.
_WEBSTATE_ATTENTION_TTL = 1800.0

# How long "stopped mid-turn" stays on the strip. Like `done` it is news, not a
# demand: nothing is waiting on it, and a dead turn from last month is noise.
_STUCK_TTL = 1800.0


def _parse_webstate(raw):
    """('kind', epoch). New hook writes 'kind:epoch'; a bare legacy value gets
    epoch 0.0 so it reads as stale (heals sessions the old hook left 'working')."""
    if not raw:
        return "", 0.0
    kind, _, ts = raw.partition(":")
    try:
        return kind, float(ts)
    except ValueError:
        return kind, 0.0


# Reading a pane costs a `tmux capture-pane` subprocess, and the status poll runs
# every few seconds for EVERY session: fourteen sessions was fourteen processes
# spawned every three seconds, all day, on top of one `ps` over the whole
# machine. Most of those reads answer a question that cannot have changed - a
# session that has produced no output since the last poll shows the same screen.
#
# tmux already tracks that as window_activity (see _list_sessions_raw for why it
# is that one and not session_activity), so the pane text is only re-read when it
# moves. The cheap signals (foreground command, process subtree, hook stamp) are
# still evaluated on every poll, so work that starts silently is still caught
# within one poll.
#
# The stamp is a cache key, never a lease: an entry also expires on its own after
# _PANE_CACHE_TTL. That is deliberate insurance, because the whole class of bug
# this cache has caused is a timestamp that stops moving - and a dot frozen on a
# stale screen is the one failure the status dots cannot survive, since the one
# thing they exist to say (THIS SESSION IS WAITING FOR YOU) is exactly what a
# frozen dot gets wrong. With the TTL, the worst any future dead stamp can do is
# delay a dot by a few seconds instead of pinning it forever.
_PANE_CACHE_TTL = 8.0            # seconds an unchanged stamp may skip a re-read
_pane_cache = {}                 # sid -> (activity, (interrupt, prompt), read_at)
_pane_cache_lock = threading.Lock()


def _pane_signals(sid, activity):
    """(interrupt, prompt_waiting, kind, headline, spinner, input_ready,
    interrupted), re-reading the pane
    only when tmux says the session has produced output since we last looked.
    Returns None when tmux says the session is gone.

    The reason rides along with the booleans deliberately: it comes off the same
    captured tail, under the same cache, so naming what a session wants costs no
    extra `capture-pane`. That matters - this runs for every session every few
    seconds, and the box has been throttled by less."""
    key = str(activity or "")
    if key:
        with _pane_cache_lock:
            hit = _pane_cache.get(sid)
        if hit and hit[0] == key and time.time() - hit[2] < _PANE_CACHE_TTL:
            return hit[1]

    r = _tmux("capture-pane", "-p", "-t", _sname(sid))
    if r.returncode != 0:
        return None if _tmux_says_gone(r) else (False, False, "", "")
    raw = r.stdout or ""
    low = raw.lower()
    # Prompt wording is only read in the dialog itself (see _prompt_region), and
    # not at all while Claude's real input box is on screen.
    raw_tail = _prompt_region(raw)
    tail = raw_tail.lower()
    live = _live_region(raw)
    signals = (
        # Claude's own frame says it is working (its real input box is on screen).
        live["input_ready"] and live["working"],
        ("do you want to" in tail
         or "would you like to proceed" in tail            # a plan awaiting your go-ahead
         # Each agent's permission box names itself, so both are spelled out
         # rather than matching the shared half of the sentence: "what to do
         # differently" on its own is a thing either of them might simply say.
         or "no, and tell claude what to do differently" in tail
         or "no, and tell codex what to do differently" in tail
         or bool(_CHOICE_RE.search(tail))
         or bool(_YN_RE.search(tail))
         or "press enter to continue" in tail
         # Codex's approval footer. The caret shape above catches the same
         # screen, but this one survives a box long enough to push its options
         # out of the live region.
         or "press enter to confirm" in tail),
    )
    signals = signals + (_pane_reason(raw_tail, tail) if signals[1] else ("", ""))
    # A spinner or "esc to interrupt" row in a pane without Claude's frame
    # (Codex, an older Claude). Both rank below a box on screen.
    signals = signals + (not live["input_ready"] and live["working"],
                         live["input_ready"], live["interrupted"])
    if key:
        with _pane_cache_lock:
            _pane_cache[sid] = (key, signals, time.time())
    return signals


def _forget_pane_cache(live_ids):
    with _pane_cache_lock:
        for sid in [k for k in _pane_cache if k not in live_ids]:
            _pane_cache.pop(sid, None)


def classify_session(sid, loop_raw="", cmd="", pane_pid="", proc_kids=None,
                     webstate="", activity=""):
    # webstate is the precise state stamped by Claude Code hooks (webterm-state.sh)
    # on the tmux session: attention (Notification/PermissionRequest), working
    # (PreToolUse/prompt), idle (Stop). It is preferred where it is reliable, but
    # the pane-text + process heuristics remain the floor so a session whose Claude
    # died mid-turn (never firing Stop) cannot be stranded by a stale stamp.
    # What a session is asking, or busy with, is at the BOTTOM of the pane -
    # that is where a terminal puts what is happening now. Matching the whole
    # visible screen meant an ALREADY ANSWERED permission box, or any transcript
    # text containing "(y/n)", kept the dot red long after the session had moved
    # on: you click it and it wants nothing. Only the live region counts.
    signals = _pane_signals(sid, activity)
    if signals is None:
        return "offline"
    interrupt, prompt_waiting = signals[0], signals[1]
    # A spinner or status row without Claude's frame is only the live status of
    # an agent while an agent is the foreground process; in a plain shell the
    # same words are output (`grep "esc to interrupt" file`), never a status.
    spinner = (len(signals) > 4 and signals[4]
               and _agent_foreground(cmd, pane_pid, proc_kids))
    input_ready = len(signals) > 5 and signals[5]
    interrupted = len(signals) > 6 and signals[6]
    ws, ws_ts = _parse_webstate((webstate or "").strip().lower())
    # A box asking something in the live region always wins: a permission, a
    # plan approval, a question, a y/n. Nothing the frame says may paint over
    # it, because the one thing the dot exists to say is THIS ONE WANTS YOU.
    if prompt_waiting:
        return "attention"
    # Claude's live rows say a turn is running. Outranks the hook's `attention`:
    # the stamp can be left over from a permission auto mode already granted.
    if interrupt or spinner:
        return "working"
    # The hook caught a Notification / PermissionRequest. The stamp is only
    # believed while the prompt has NOT come back: Esc or "No" on a permission
    # box fires no hook at all (no Stop, no PostToolUse), so the stamp outlives
    # the box, and a quiet session sat red until its next prompt. Claude hides
    # its input box while a box is open, so the real input box on screen is the
    # answer; a pane we cannot read that way gets _WEBSTATE_ATTENTION_TTL.
    if (ws == "attention" and not input_ready
            and time.time() - ws_ts < _WEBSTATE_ATTENTION_TTL):
        return "attention"
    # Background agents deliberately do NOT force yellow. The dot tracks the MAIN
    # conversation loop - "does this session need YOU?" - not whether every side
    # task has finished. A working main loop shows "esc to interrupt" (caught
    # above) and the hook stamps `working` (caught below via the fresh-stamp
    # branch); a main loop genuinely BLOCKED waiting on its agents keeps that fresh
    # `working` stamp too, so it stays yellow. But the instant the main loop
    # returns to the prompt, "esc to interrupt" disappears and Stop stamps `idle` -
    # even while a dispatched agent keeps churning in the rail ("↓ to manage" /
    # "◯ agent … ↓ 105k tokens"). Treating that lingering agent row as work is
    # exactly what pinned done-but-waiting sessions yellow for hours; it now reads
    # as idle (green) = your move. If you care about the background agent, the pane
    # still shows it; the dot just no longer lies that the session is busy.
    # A foreground command that is not a shell and not Claude is running work.
    # Ranked BELOW attention so a prompting installer (cmd=apt, asking y/n)
    # still shows red rather than being painted over yellow.
    if cmd and cmd.lower() not in _QUIET_CMDS and not _looks_like_version(cmd):
        return "working"
    # Background work the checks above cannot see: a `cmd &` job in a plain
    # shell. It never changes the foreground command and prints no spinner, so
    # we inspect the process subtree. Ranked BELOW attention so a y/n prompt
    # still shows red, not yellow.
    #
    # NOT under Claude, and that exclusion is the whole point. Claude keeps
    # children alive that have nothing to do with whether it needs you: a shell
    # started with run_in_background, a dev server, an MCP process. The pane
    # says so plainly - "1 shell", "3 shells", "↓ to manage" - while the main
    # loop sits at the prompt waiting for an answer. Counting those as work is
    # the same mistake the agent rows were: it pinned finished sessions yellow,
    # so the one thing the dot exists to tell you - THIS ONE IS WAITING FOR YOU
    # - was exactly what it hid. A busy Claude is caught above by "esc to
    # interrupt" and by its own fresh `working` stamp; that is the main loop,
    # which is what the dot answers for. The background shell is still visible
    # in the pane; the dot just stops lying about whose turn it is.
    if (not _agent_foreground(cmd, pane_pid, proc_kids)
            and _subtree_has_work(pane_pid, proc_kids)):
        return "working"
    # The hook stamped working (PreToolUse / prompt) - trust it only while Claude
    # is still the foreground process, so a dead session that never fired Stop
    # cannot stay stranded yellow, and not once the turn on screen ends in
    # "⎿ Interrupted": Esc fires no Stop either, and the stamp would otherwise
    # hold the dot yellow for its whole _WEBSTATE_WORKING_TTL.
    if (ws == "working" and (cmd.lower() in ("claude", "node") or _looks_like_version(cmd))
            and not interrupted
            and time.time() - ws_ts < _WEBSTATE_WORKING_TTL):
        return "working"
    # An armed loop is between iterations, not finished. The pane is quiet, so
    # the checks above see 'idle' and the dot would go green - which reads as
    # "done, waiting for you" when the session is going to carry on by itself.
    # Ranked BELOW attention on purpose: a loop must never mask a red.
    if time.time() < _loop_deadline(loop_raw):
        return "looping"
    return "idle"


def all_states():
    """{sid: status} for every live session - one cheap call drives all dots."""
    if not _tmux_available():
        return {"ok": True, "states": {}}
    answered, sessions = _list_sessions_raw()
    if not answered:
        with _last_good_lock:
            sessions = list(_last_good_sessions)
    kids = _build_proc_tree()
    _forget_pane_cache({s["id"] for s in sessions})
    states = {s["id"]: classify_session(s["id"], s.get("loop", ""),
                                        s.get("cmd", ""),
                                        s.get("pid", ""), kids,
                                        s.get("webstate", ""),
                                        s.get("activity", ""))
              for s in sessions}
    # Only the waiting and the idle ones are asked what they want, and the idle
    # ones are answered from a stamp alone - so the green majority still adds no
    # pane read to a poll that runs every few seconds for every session.
    needs = {}
    for sess in sessions:
        n = session_need(sess["id"], sess.get("webneed", ""),
                         sess.get("activity", ""), states.get(sess["id"], ""),
                         sess.get("webstate", ""))
        if n:
            needs[sess["id"]] = n
    return {"ok": True,
            "states": states,
            "needs": needs,
            "plans": {s["id"]: s.get("plan", "") for s in sessions},
            "files": {s["id"]: s.get("webfile", "") for s in sessions},
            "loops": {s["id"]: s.get("loop", "") for s in sessions}}


# ── File uploads (browser -> session) ───────────────────────────────────────
# The dashboard runs on the VPS, so an image on the user's machine cannot reach a
# session by a normal drag/paste. The browser uploads the bytes here; we drop them
# into <session cwd>/.uploads and return the absolute path, which the frontend
# types into the prompt so Claude can read the file.
_UPLOAD_MAX = 5 * 1024 * 1024   # 5 MB - matches Claude Code's per-image limit
_UPLOAD_MIME = {
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
    "application/pdf", "text/plain", "text/csv", "text/markdown", "application/json",
}
_UPLOAD_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
    "image/gif": ".gif", "image/webp": ".webp", "application/pdf": ".pdf",
    "text/plain": ".txt", "text/csv": ".csv", "text/markdown": ".md",
    "application/json": ".json",
}


def session_cwd(sid):
    """The session's current working directory (tmux pane_current_path)."""
    r = _tmux("display-message", "-p", "-t", _sname(sid), "#{pane_current_path}")
    p = (r.stdout or "").strip()
    return p if p and os.path.isdir(p) else None


def save_upload(sid, name, mime, b64_data):
    """Decode a base64 upload from the browser into the session's .uploads dir.

    Validated (size + mime allowlist) and sanitised (basename only, safe chars),
    so a crafted name can never escape the uploads directory."""
    if not _session_exists(sid):
        return {"ok": False, "error": "no such session"}
    mime = (mime or "").split(";")[0].strip().lower()
    if mime and mime not in _UPLOAD_MIME:
        return {"ok": False, "error": "file type not allowed: %s" % mime}
    try:
        raw = base64.b64decode(b64_data or "")
    except (ValueError, TypeError):
        return {"ok": False, "error": "bad file data"}
    if not raw:
        return {"ok": False, "error": "empty file"}
    if len(raw) > _UPLOAD_MAX:
        return {"ok": False, "error": "file too large (max 5MB)"}
    cwd = session_cwd(sid) or START_DIR
    updir = os.path.join(cwd, ".uploads")
    base = os.path.basename(name or "upload")
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "upload"
    if len(base) > 80:
        base = base[-80:]
    if not os.path.splitext(base)[1]:
        base += _UPLOAD_EXT.get(mime, "")
    fname = "%d-%s" % (int(time.time()), base)
    try:
        os.makedirs(updir, exist_ok=True)
    except OSError as e:
        return {"ok": False, "error": "mkdir failed: %s" % e}
    fpath = os.path.join(updir, fname)
    if not os.path.realpath(fpath).startswith(os.path.realpath(updir) + os.sep):
        return {"ok": False, "error": "unsafe path"}
    try:
        with open(fpath, "wb") as f:
            f.write(raw)
        os.chmod(fpath, 0o644)
    except OSError as e:
        return {"ok": False, "error": "write failed: %s" % e}
    return {"ok": True, "path": fpath, "name": fname, "bytes": len(raw)}


def session_diff(sid):
    """Read-only git status + diff for a session's working directory.

    Never mutates anything - just runs status/diff so you can review what a
    session changed. The diff is capped so a huge change set can't balloon the
    response."""
    if not _session_exists(sid):
        return {"ok": False, "error": "no such session"}
    cwd = session_cwd(sid)
    if not cwd:
        return {"ok": False, "error": "no working directory"}

    def _git(*args, timeout=12):
        try:
            return subprocess.run(["git", "-C", cwd, *args],
                                  capture_output=True, text=True, timeout=timeout).stdout
        except (subprocess.SubprocessError, OSError):
            return ""

    top = ""
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=8)
        if r.returncode == 0:
            top = r.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        pass
    if not top:
        return {"ok": True, "cwd": cwd, "repo": None, "text": "(%s is not a git repository)" % cwd}

    status = _git("status", "-sb")
    stat = _git("diff", "--stat")
    full = _git("diff", timeout=15)
    MAXD = 200 * 1024
    trunc = ""
    if len(full) > MAXD:
        full = full[:MAXD]
        trunc = "\n\n[... diff truncated at 200 KB - run `git diff` in the session for the rest ...]"
    text = ("# %s\n\n$ git status -sb\n%s\n$ git diff --stat\n%s\n$ git diff\n%s%s"
            % (top, status, stat, full, trunc))
    return {"ok": True, "cwd": cwd, "repo": top, "text": text}


# The agents a session can be autostarted with. `cmd` is typed into the fresh
# shell; `trust` is the folder prompt that agent opens with in a directory it has
# never seen (accepted by moving the highlight to the "Yes" option and pressing
# Enter only once "Yes" is read back as highlighted - see _prime_agent); `brief_as_arg` is how it takes an opening brief - codex
# reads one as a positional argument, claude has to be typed at once its input is
# listening, which is the whole reason _prime_agent watches the pane at all.
AGENTS = {
    "claude": {"name": "claude", "label": "Claude", "cmd": "claude",
               "brief_as_arg": False,
               "trust": ("do you trust the files in this folder",
                         "is this a project you created or one you trust",
                         "yes, i trust this folder")},
    "codex":  {"name": "codex", "label": "Codex", "cmd": "codex",
               "brief_as_arg": True,
               "trust": ("do you trust the contents of this directory",
                         "yes, continue")},
}
DEFAULT_AGENT = "claude"


def agent_spec(agent):
    """The spec for an agent name, or None when it is not one we know.

    An unknown name is never quietly turned into the default: a caller that asks
    for codex and silently gets Claude is worse off than one that gets an error.
    """
    name = (agent or "").strip().lower() or DEFAULT_AGENT
    if name == "codex" or name.startswith("codex-"):
        return _codex_spec(name)
    if name in AGENTS:
        return AGENTS[name]
    # An extra Claude account from Settings: the same Claude, with
    # CLAUDE_CONFIG_DIR pointing at that account's folder (see setup.accounts).
    acc = _account_for_agent(name)
    if acc is None:
        return None
    return dict(AGENTS["claude"], name=name, label=acc["label"],
                cmd="CLAUDE_CONFIG_DIR=%s %s" % (shlex.quote(acc["dir"]),
                                                 AGENTS["claude"]["cmd"]))


def _codex_writable_dirs():
    """The folders a Codex session may write besides its own cwd: the working
    folder chosen in Settings, and that folder's Claude memory. Claude reaches
    both from any session; handing Codex the same --add-dir list is what lets it
    carry on a project Claude started, on the same files and the same memory."""
    home = ""
    try:
        import setup
        home = setup.configured_home()
    except ImportError:
        pass
    home = home or os.environ.get("TERMINAL_HOME") or ""
    out = []
    if home and os.path.isdir(home):
        out.append(home)
        mem = os.path.join(os.path.expanduser("~/.claude/projects"),
                           re.sub(r"[^A-Za-z0-9]", "-", home), "memory")
        if os.path.isdir(mem):
            out.append(mem)
    return out


def _codex_spec(name):
    """codex, or codex-<id> for an extra Codex account (CODEX_HOME=its folder)."""
    base = AGENTS["codex"]
    env = ""
    label = base["label"]
    if name != "codex":
        try:
            import setup
            acc = setup.codex_account_for_agent(name)
        except ImportError:
            acc = None          # the box has no Codex accounts
        if acc is None:
            return None
        env = "CODEX_HOME=%s " % shlex.quote(acc["dir"])
        label = "Codex (%s)" % acc["label"]
    dirs = "".join(" --add-dir %s" % shlex.quote(d) for d in _codex_writable_dirs())
    return dict(base, name=name, label=label, cmd="%s%s%s" % (env, base["cmd"], dirs))


def _account_for_agent(name):
    if not name.startswith("claude-"):
        return None
    try:
        import setup
    except ImportError:
        return None          # the box has no accounts
    return setup.account_for_agent(name)


def agent_list():
    """Every agent a new session can start, in menu order, with its label."""
    out = []
    try:
        import setup
        accs = setup.accounts()
    except ImportError:
        accs = [{"agent": "claude", "label": "Claude", "main": True}]
    for a in accs:
        out.append({"name": a["agent"], "label": "Claude (%s)" % a["label"]
                    if len(accs) > 1 else "Claude", "account": a["label"],
                    "main": a["main"]})
    try:
        import setup
        caccs = setup.codex_accounts()
    except ImportError:
        caccs = [{"agent": "codex", "label": "Codex", "main": True}]
    for a in caccs:
        out.append({"name": a["agent"], "label": "Codex (%s)" % a["label"]
                    if len(caccs) > 1 else AGENTS["codex"]["label"],
                    "account": a["label"] if len(caccs) > 1 else "",
                    "main": a["main"]})
    return out
# What a Claude that is up and waiting for you looks like. The input caret is the
# signal: the footer text varies with version and settings - one session says
# "auto mode on", another only "for agents" - but the caret is what "ready" means
# on screen, and it is the same in every version.
_READY_CARET = "❯"
_READY_MARKERS = ("auto mode on", "for shortcuts", "bypass permissions")


def _looks_ready(text):
    if any(line.strip().startswith(_READY_CARET) for line in text.splitlines()):
        return True
    low = text.lower()
    return any(m in low for m in _READY_MARKERS)


def worktree_brief(path, branch, repo, base, count):
    """The one thing a fresh agent in a worktree cannot work out for itself.

    It already knows the repo and the branch - it starts in the folder and reads
    the repo's own instructions file. What it cannot see is that this checkout
    is disposable, which tree it must NOT wander into, that other terminals are
    editing the same files, and where the work is supposed to end up.

    One line, because a newline would submit it half-written.
    """
    others = ("%d terminals share this folder, so check git status before "
              "editing widely. " % count) if count > 1 else ""
    return (
        "Context before we start: you are in a git worktree at %s, on branch %s, "
        "cut from %s of the repo at %s. This checkout is disposable - the main "
        "checkout at %s is untouched, so do not switch branches here and do not "
        "edit anything outside this folder. %s"
        "When the work is done the route is: commit here, push this branch, open "
        "a PR - and ask me before you push or deploy anything. "
        "Reply with a single short line that you are ready, then wait."
        % (path, branch, base or "its base", repo, repo, others))


_BORDER = "\u2502\u2503\u2551| "
_CARETS = ("\u276f", "\u203a", ">")
# A menu option: optional border, optional caret, then "<n>. " or "<n>) ".
_OPTION_RE = re.compile(r"^[\s\u2502\u2503\u2551|]*(?:[\u276f\u203a>]\s*)?(\d)[.)]\s+(\S.*)$")


def _fold_screen(lines):
    """The screen as one lowercased string with each line's border and
    surrounding space trimmed and the lines joined by one space, so a phrase
    the agent word-wrapped onto two lines (its trust question, in a pane
    narrower than the question) reads as it was written. A blank line is a
    hard break no phrase is matched across. Returns (text, starts): starts[i]
    is where line i begins in text."""
    parts, starts, pos = [], [], 0
    for line in lines:
        t = " ".join(line.strip().strip(_BORDER).split()).lower()
        if not t:
            t = "\x00"
        if parts:
            pos += 1
        starts.append(pos)
        parts.append(t)
        pos += len(t)
    return " ".join(parts), starts


def _marker_spans(lines, markers):
    """[(first line, last line)] of every place a marker is on screen, a
    marker wrapped over several lines included."""
    import bisect
    text, starts = _fold_screen(lines)
    out = []
    for m in markers:
        m = " ".join(m.lower().split())
        at = text.find(m)
        while at >= 0:
            first = bisect.bisect_right(starts, at) - 1
            last = bisect.bisect_right(starts, at + len(m) - 1) - 1
            out.append((first, last))
            at = text.find(m, at + 1)
    return out


def _trust_showing(screen, markers):
    """Is one of the agent's trust markers on screen, wrapped or not?"""
    return bool(markers) and bool(_marker_spans(screen.splitlines(), markers))


def _menu_lines(screen, markers=None):
    """The lines of the menu: everything after the LAST line that asks the
    trust question (a marker on lines that are not themselves options), so a
    highlighted line or a "Yes" higher up - scrollback, an earlier menu, the
    question text - is never read as this menu's. A question the agent
    word-wrapped to the pane is matched across its lines (Claude's newer
    prompt wraps below about 70 columns, and the menu was then never found).
    Without markers, the whole screen."""
    lines = screen.splitlines()
    if not markers:
        return lines
    start = None
    for first, last in _marker_spans(lines, markers):
        if any(_OPTION_RE.match(lines[i]) for i in range(first, last + 1)):
            continue
        if start is None or last + 1 > start:
            start = last + 1
    return lines[start:] if start is not None else []


def _selected_option(screen, markers=None):
    """The highlighted line of the menu on screen, lowercased, or None. The
    LAST highlighted line counts: a menu is drawn below whatever was there."""
    found = None
    for line in _menu_lines(screen, markers):
        t = line.strip().lstrip(_BORDER)
        if t[:1] in _CARETS:
            found = t.lower()
    return found


def _option_block(lines):
    """[(number, text)] of the menu that holds the highlighted line: from the
    highlighted option, up and down through options numbered one apart (an
    indented description line between them is skipped), stopping at a blank
    line, anything else, or a number out of sequence. So a body line such as
    "1. Yes is recommended if you wrote it", above or below the menu, is
    never one of its options."""
    at = None
    for i, line in enumerate(lines):
        t = line.strip().lstrip(_BORDER)
        if t[:1] in _CARETS and _OPTION_RE.match(line):
            at = i
    if at is None:
        return []
    m = _OPTION_RE.match(lines[at])
    block = [(int(m.group(1)), m.group(2))]

    def walk(step):
        want = block[0][0] - 1 if step < 0 else block[-1][0] + 1
        i = at + step
        while 0 <= i < len(lines) and 1 <= want <= 9:
            line = lines[i]
            if not line.strip(_BORDER + " \t"):
                return
            m = _OPTION_RE.match(line)
            if m:
                if int(m.group(1)) != want:
                    return
                if step < 0:
                    block.insert(0, (want, m.group(2)))
                else:
                    block.append((want, m.group(2)))
                want += step
            elif not line[:1].isspace() and not line.lstrip(_BORDER)[:1].isspace():
                return            # not an option, not an indented description
            i += step
    walk(-1)
    walk(1)
    return block


def _yes_option_number(screen, markers=None):
    """The number printed in front of the menu's "Yes" option, or None. Only
    an option of the block that holds the highlighted line ("<n>. Yes..."),
    never "yes" in the question text or a numbered line of the body."""
    for num, text in _option_block(_menu_lines(screen, markers)):
        if re.match(r"yes\b", text, re.I):
            return str(num)
    return None


def _option_is_yes(sel):
    """Is a highlighted menu line (from _selected_option) the accepting
    option? Only "<n>. Yes..." counts: an unnumbered line that happens to
    start with "yes" may be question text, and no answer beats a wrong one."""
    m = _OPTION_RE.match(sel or "")
    return bool(m) and re.match(r"yes\b", m.group(2), re.I) is not None


def _fg_not_shell(sid):
    """Has the pane's shell handed over to something (the agent it started)?"""
    r = _tmux("display-message", "-p", "-t", _sname(sid), "#{pane_current_command}")
    cmd = (r.stdout or "").strip().lower() if r.returncode == 0 else ""
    return bool(cmd) and cmd not in _SPINE_SHELLS


def _prime_agent(sid, spec, brief=None, window=90.0, send=True):
    """Get the agent past its opening prompt and, optionally, hand it the brief.

    Two things happen on a first launch in a brand new directory. The agent asks
    whether you trust the folder - always, because a worktree is a folder it has
    never seen - and until that is answered, "autostart" has delivered a session
    that is not actually started. Then it needs a moment before it can take input.

    Deliberately narrow on both counts: the trust prompt is answered only when
    THAT agent's prompt is on screen, and the brief is typed only once it looks
    ready. Nothing is blind-fired into a terminal that might be showing something
    else entirely. If neither state ever appears, nothing is sent.

    A brief is only ever typed for an agent that cannot be handed one on the
    command line; the caller passes brief=None for the ones that can.

    send=False leaves the brief typed in the input but not submitted - the
    lifeboat's note to a session that died mid-turn, which is yours to send.
    """
    trust_markers = spec["trust"]
    def watch():
        deadline = time.time() + window
        trusted = False
        downs = 0
        number_sent = False
        ready_seen = 0
        while time.time() < deadline:
            time.sleep(0.7)
            r = _tmux("capture-pane", "-p", "-t", _sname(sid))
            if r.returncode != 0:
                if _tmux_says_gone(r):
                    return
                continue
            showing = _trust_showing(r.stdout or "", trust_markers)
            if not trusted and number_sent and not showing:
                trusted = True     # the number key answered it by itself
            if not trusted and showing:
                # Enter takes whichever option is highlighted, and that is not
                # always "yes": Claude's newer prompt opens on "No, exit", so a
                # blind Enter quit Claude and left a bare shell - where typing
                # `claude` again starts it on the MAIN account, not this one.
                # So Enter is pressed ONLY when the highlighted option of THIS
                # menu (below the trust question, the last highlighted line)
                # has just been read off the pane as a "<n>. Yes" option - a
                # line merely containing "yes", in the question or scrollback,
                # is not enough. To get it there: the option's own number (one
                # key, no wrapping to reason about). Each key is followed by a
                # fresh read on the next turn of the loop. A menu that never
                # shows "Yes" highlighted, an unnumbered one, or one with no
                # highlight at all, is left alone for the user: no answer beats
                # the wrong one. Same logic as the box copy.
                screen = r.stdout or ""
                sel = _selected_option(screen, trust_markers)
                if sel is not None and _option_is_yes(sel):
                    _tmux("send-keys", "-t", _sname(sid), "Enter")
                    trusted = True
                    continue
                num = _yes_option_number(screen, trust_markers)
                if num and not number_sent:
                    _tmux("send-keys", "-t", _sname(sid), "-l", num)
                    number_sent = True
                    continue
                # Down only in a menu of numbered options (one whose Yes is
                # not numbered like the rest); an unnumbered list is never
                # answered, so there is nothing to walk towards.
                if sel is not None and _OPTION_RE.match(sel) and downs < 4:
                    _tmux("send-keys", "-t", _sname(sid), "Down")
                    downs += 1
                continue
            if not brief:
                if trusted:
                    return          # nothing else to do
                # The agent is up at its own prompt with no trust question
                # (a folder it already trusts): nothing to answer, so stop
                # reading the pane now instead of for the whole window. Twice
                # in a row, and only once the shell has handed over, so a
                # shell prompt drawn with a caret is never taken for it.
                if (_looks_ready(r.stdout or "") and not showing
                        and _fg_not_shell(sid)):
                    ready_seen += 1
                    if ready_seen >= 2:
                        return
                else:
                    ready_seen = 0
                continue
            if _looks_ready(r.stdout or "") and not showing:
                # Let it finish painting before typing into it - the caret shows
                # up a moment before the input is actually listening.
                time.sleep(1.5)
                # -l sends the text literally, so a word like "Enter" inside the
                # brief stays a word instead of becoming a keypress.
                _tmux("send-keys", "-t", _sname(sid), "-l", brief)
                if send:
                    time.sleep(0.4)
                    _tmux("send-keys", "-t", _sname(sid), "Enter")
                return
    threading.Thread(target=watch, daemon=True, name="wt-prime-%s" % sid[:6]).start()


# A session name lands in a tmux user option and comes back out of a
# TAB-separated `list-sessions -F` line, so a tab or newline inside one shifts
# every later field: phantom worktree groups, a bogus plan, fake sessions. It
# also travels into the lifeboat record and the box. So every name is cleaned
# where it enters: control characters become spaces, runs of space collapse,
# and it is capped. A name that is not text is refused outright, before any
# shell exists for it to orphan.
NAME_MAX = 120


class BadName(ValueError):
    pass


# Invisible characters that change how a name reads without showing: zero
# width spaces and joiners, the BOM, and bidi controls (a right-to-left
# override can make "gpj.exe" display as "exe.jpg"). Removed outright. The
# list is a fallback; _invisible() below takes every Unicode "format"
# character (category Cf: word joiner U+2060, soft hyphen U+00AD, U+180E,
# U+061C, the tag characters U+E0000-E007F and the rest), plus the few that
# draw nothing but are filed under another category: the combining grapheme
# joiner U+034F and the Hangul fillers (U+115F, U+1160, U+3164, U+FFA0).
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
# Also blank, though filed as marks or symbols: the variation selectors
# (U+FE00-FE0F and the supplement U+E0100-E01EF), the Mongolian free variation
# selectors U+180B-180D and U+180F, the Khmer inherent vowels U+17B4-17B5 and the braille
# blank U+2800. A name of only these drew as an empty row.
_INVISIBLE_EXTRA = frozenset("\u034f\u115f\u1160\u3164\uffa0"
                             "\u180b\u180c\u180d\u180f\u17b4\u17b5\u2800")
_BLACK_FLAG = "\U0001F3F4"


def _invisible(c):
    o = ord(c)
    return (c in _INVISIBLE_EXTRA or 0xfe00 <= o <= 0xfe0f or 0xe0100 <= o <= 0xe01ef
            or unicodedata.category(c) == "Cf")


# A subdivision flag (England, Scotland, Wales): U+1F3F4, then 2-6 tag
# letters or digits, then CANCEL TAG U+E007F. The only tag characters ever
# kept; any other tag text (hidden words after a flag, say) is stripped.
_FLAG_SEQ = re.compile("\U0001F3F4[\U000E0030-\U000E0039\U000E0061-\U000E007A]{2,6}\U000E007F")


def _strip_invisible(text):
    """`text` without invisible characters, keeping only complete, valid
    subdivision flag sequences intact."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == _BLACK_FLAG:
            m = _FLAG_SEQ.match(text, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        if not _invisible(c):
            out.append(c)
        i += 1
    return "".join(out)


def _looks_blank(text):
    """True when nothing in `text` draws: only spaces, marks with no base,
    format characters and the blank set above."""
    for c in text:
        if c.isspace() or _invisible(c) or 0xe0020 <= ord(c) <= 0xe007f:
            continue
        if unicodedata.category(c) in ("Mn", "Me", "Cf", "Zs", "Zl", "Zp", "Cc"):
            continue
        return False
    return True


def clean_name(name, allow_none=True):
    """A session or group name made safe for tmux, or None for "pick one".

    None or an all-blank string means "pick one" when allow_none; text that
    is not blank but has nothing left after cleaning (only control or
    invisible characters) is refused, never silently renamed."""
    if name is None:
        if allow_none:
            return None
        raise BadName("a name is required")
    if not isinstance(name, str):
        raise BadName("name must be text, not %s" % type(name).__name__)
    out = _INVISIBLE_RE.sub("", name)
    out = _strip_invisible(out)
    out = "".join(" " if (ord(c) < 32 or 0x7f <= ord(c) < 0xa0
                          or c in "\u2028\u2029") else c for c in out)
    out = re.sub(r"\s+", " ", out).strip()[:NAME_MAX].rstrip()
    # The cap may cut a flag sequence in two: what is left of it is no flag.
    out = _strip_invisible(out).rstrip()
    if out and _looks_blank(out):
        out = ""
    if not out:
        if allow_none and not name.strip():
            return None
        raise BadName("the name is empty" if not name.strip()
                      else "the name has no visible characters")
    return out


def _tmux_value(v):
    """`v` as one tmux argument. tmux reads an argument ENDING in `;` as a
    command separator (and drops the `;`), so a trailing one is escaped."""
    return v[:-1] + "\\;" if v.endswith(";") else v


def start_session(name=None, cwd=None, worktree=None, worktree_name=None,
                  autostart=False, brief=None, agent=None, sid=None,
                  resume=None, send_brief=True):
    """Create a new tmux-backed session.

    `cwd` opens it somewhere other than the configured working folder - used by
    a handover, which has to land in the folder that matches the machine the
    work came from, not wherever new sessions normally start, and by a worktree
    group, whose shells all open inside its checkout.

    `worktree`/`worktree_name` stamp @webworktree/@webwtname, which is the whole
    of the grouping mechanism: list_sessions() reads them straight back out.

    `autostart` types an agent into the fresh shell and `agent` says which one
    (claude when unsaid; see AGENTS). Off by default - a new terminal should be a
    terminal, and starting an agent is a decision rather than a side effect of
    opening a window.

    `sid`, `resume` and `send_brief` are the lifeboat's: a lost session comes
    back under its old id (so its folder, order and pane hold) running
    `claude --resume <resume>`, with any brief typed but left unsent.
    """
    if not _tmux_available():
        return {"ok": False, "error": "tmux not installed"}

    # Names are checked before the shell exists, like the agent below: a bad
    # one is answered with an error, never with an unnamed orphan session.
    try:
        name = clean_name(name)
        worktree_name = clean_name(worktree_name)
    except BadName as e:
        return {"ok": False, "error": str(e)}

    # Resolved BEFORE the shell exists: a name we do not know is a mistake to
    # answer with an error, not with a stray session sitting at a bare prompt.
    spec = agent_spec(agent) if autostart else None
    if autostart and spec is None:
        return {"ok": False, "error": "unknown agent: %s" % agent}

    if sid:
        if _session_exists(sid):
            return {"ok": False, "error": "session %s already exists" % sid}
    else:
        sid = uuid.uuid4().hex[:12]
    if name is None:
        # Default sessions are named after the folder they open in: for
        # ~/code/Ledger the first is "Ledger", then "Ledger 2", "Ledger 3"...
        # (the bare name counts as 1). Read from START_DIR rather than fixed at
        # import, because the folder can be changed from the settings panel.
        base = os.path.basename(START_DIR.rstrip(os.sep)) or "Session"
        existing = []
        for s in _tmux_sessions():
            nm = s["name"]
            if nm == base:
                existing.append(1)
            elif nm.startswith(base + " "):
                try:
                    existing.append(int(nm.split(" ")[-1]))
                except (ValueError, IndexError):
                    pass
        n = 1
        while n in existing:
            n += 1
        name = base if n == 1 else f"{base} {n}"

    start_dir = START_DIR
    if cwd and os.path.isdir(os.path.expanduser(cwd)):
        start_dir = os.path.expanduser(cwd)

    cols, rows = 80, 24
    # MATTDAEMON_SESSION=<sid> in the shell's environment: a room tool run in
    # it records which session it is, so a nudge finds this one. tmux before
    # 3.0 has no -e; there the session starts without it (the tmux:<name>
    # mapping covers it).
    r = _tmux("new-session", "-d", "-s", _sname(sid), "-c", start_dir,
              "-e", "MATTDAEMON_SESSION=" + sid,
              "-x", str(cols), "-y", str(rows), *login_shell())
    if r.returncode != 0 and not _session_exists(sid):
        r = _tmux("new-session", "-d", "-s", _sname(sid), "-c", start_dir,
                  "-x", str(cols), "-y", str(rows), *login_shell())
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or "tmux new-session failed").strip()}

    _cap_escape_time()          # a server started just now has tmux's default
    _tmux("set-option", "-t", _sname(sid), "status", "off")
    _tmux("set-option", "-t", _sname(sid), "history-limit", TMUX_HISTORY)
    _tmux("set-option", "-t", _sname(sid), "destroy-unattached", "off")
    _tmux("set-option", "-t", _sname(sid), "@webname", _tmux_value(name))
    if worktree:
        _tmux("set-option", "-t", _sname(sid), "@webworktree", worktree)
        _tmux("set-option", "-t", _sname(sid), "@webwtname", _tmux_value(worktree_name or worktree))

    if autostart:
        # @webagent is what the session is running, so the rail can say so and
        # "one more session in this group" can start the same agent as the rest.
        _tmux("set-option", "-t", _sname(sid), "@webagent", spec["name"])
        # An agent that takes its brief on the command line gets it there: it
        # arrives with the session instead of being typed in once the pane looks
        # ready, which is one screen-scrape fewer to be wrong about.
        line = spec["cmd"]
        if resume and spec["name"].startswith("claude"):
            line = "%s --resume %s" % (spec["cmd"], shlex.quote(resume))
        elif brief and spec["brief_as_arg"]:
            # `--` ends the options: a brief that starts with "-" (front
            # matter, "--yolo") is the prompt, never a flag.
            line = "%s -- %s" % (spec["cmd"], shlex.quote(brief))
        _tmux("send-keys", "-t", _sname(sid), line, "Enter")
        _prime_agent(sid, spec, None if spec["brief_as_arg"] else brief,
                     send=send_brief)

    return {"ok": True, "session": {
        "id": sid, "name": name, "alive": True,
        "cols": cols, "rows": rows, "created_at": time.time(),
        "worktree": worktree or "", "worktree_name": worktree_name or "",
        "agent": spec["name"] if spec else "",
    }}


def stop_session(sid):
    """Explicitly kill a session. The only path that destroys a shell."""
    if not _session_exists(sid):
        return {"ok": False, "error": "session not found"}
    with views_lock:
        view = views.pop(sid, None)
    if view:
        _close_view(view)
    _tmux("kill-session", "-t", _sname(sid))
    return {"ok": True}


def view_stats():
    """What this process is actually holding open.

    A terminal app that goes sticky after hours of use is nearly always holding
    something it should have let go of - a view whose tmux client died, a
    subscriber queue nobody drains, a reader thread that outlived its fd. None of
    that is visible from the outside, which is what makes such a bug a matter of
    opinion. This makes it a number.
    """
    with views_lock:
        views_now = list(views.values())
    subs = 0
    dead = 0
    for v in views_now:
        with v.subscribers_lock:
            subs += len(v.subscribers)
        if not v.alive:
            dead += 1
    return {
        "views": len(views_now),
        "dead_views": dead,
        "subscribers": subs,
        "threads": threading.active_count(),
        "pane_cache": len(_pane_cache),
        "size_reports": sum(len(v) for v in _size_reports.values()),
    }


def stop_all():
    """Detach all views on shutdown. Deliberately leaves tmux sessions running.

    This is what makes a deploy survivable: the web server goes away, the shells
    do not.
    """
    with views_lock:
        all_views = list(views.values())
        views.clear()
    for view in all_views:
        _close_view(view)


def rename_session(sid, name):
    try:
        name = clean_name(name, allow_none=False)
    except BadName as e:
        return {"ok": False, "error": str(e)}
    if not _session_exists(sid):
        return {"ok": False, "error": "session not found"}
    _tmux("set-option", "-t", _sname(sid), "@webname", _tmux_value(name))
    for s in _tmux_sessions():
        if s["id"] == sid:
            return {"ok": True, "session": s}
    return {"ok": True, "session": {"id": sid, "name": name, "alive": True}}


# ── Worktree groups ──
# One git worktree, several shells whose cwd is inside it, drawn as a folder in
# the sidebar. terminal_worktree owns the git half; this owns the tmux half and
# the join between them, which is nothing more than the @webworktree stamp.
#
# START_DIR is read at CALL time, never captured: the folder the app is set to
# is changeable from the settings panel, and a worktree cut from the folder you
# used to have open would be a bad surprise.

def _sessions_in_worktree(wt_id):
    return [s for s in _tmux_sessions() if s.get("worktree") == wt_id]


def _group_display_name(wt_id, sessions=None):
    """The human name for a group, recovered from its own sessions.

    git knows an id and a branch, not a name, so the name lives on the sessions
    as @webwtname. Any one of them can answer.
    """
    for s in (sessions if sessions is not None else _sessions_in_worktree(wt_id)):
        if s.get("worktree_name"):
            return s["worktree_name"]
    return wt_id


def _next_group_index(sessions, display):
    """Number the next shell after the highest already in the group.

    Closing "Fix 2" of three and adding one back should give you "Fix 4", not a
    second "Fix 3" sitting next to the first.
    """
    highest = 0
    for s in sessions:
        m = re.match(r"^" + re.escape(display) + r" (\d+)$", s.get("name") or "")
        if m:
            highest = max(highest, int(m.group(1)))
    return max(highest, len(sessions)) + 1


def list_repos():
    """Repos this machine can cut a worktree from, plus which one is the default.

    The folder the app is set to is always in the list even if it sits outside
    the folders that get scanned, because that is the one you would reach for
    first and its absence would read as a bug.
    """
    try:
        repos = terminal_worktree.discover_repos(always=[START_DIR])
    except (terminal_worktree.WorktreeError, subprocess.TimeoutExpired, OSError) as e:
        return {"ok": False, "error": str(e), "repos": [], "default": ""}
    default = ""
    real_start = os.path.realpath(START_DIR)
    for r in repos:
        if os.path.realpath(r["path"]) == real_start:
            default = r["path"]
    if not default and terminal_worktree.is_git_repo(START_DIR):
        # Set to a repo the scan did not reach. Offer it anyway - it is the one
        # every session already opens in.
        repos.insert(0, {"path": START_DIR,
                         "name": os.path.basename(START_DIR.rstrip(os.sep)),
                         "slug": terminal_worktree.remote_slug(START_DIR),
                         "branch": terminal_worktree.current_branch(START_DIR),
                         "worktrees": 0})
        default = START_DIR
    return {"ok": True, "repos": repos, "default": default or (repos[0]["path"] if repos else "")}


def clone_repo(full_name, dest_parent=None, name=None):
    """Clone a GitHub repo so it can be worktreed. Returns the new checkout."""
    parent = dest_parent or os.path.dirname(START_DIR.rstrip(os.sep)) or os.path.expanduser("~")
    try:
        path = terminal_worktree.clone(full_name, parent, name)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git clone timed out"}
    return {"ok": True, "repo": {
        "path": path, "name": os.path.basename(path.rstrip(os.sep)),
        "slug": terminal_worktree.remote_slug(path),
        "branch": terminal_worktree.current_branch(path), "worktrees": 0}}


def github_repos():
    try:
        return {"ok": True, "repos": terminal_worktree.github_repos()}
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e), "repos": []}


def create_worktree_group(name, base=None, count=1, autostart=False, repo=None,
                          agent=None):
    """One worktree plus `count` shells already inside it.

    A create that produces no shells at all disposes of the worktree again
    rather than leaving an empty directory behind: at that point nothing has
    happened in it, so there is nothing to preserve.
    """
    try:
        count = int(count)
    except (TypeError, ValueError):
        return {"ok": False, "error": "count must be a number"}
    if count < 1 or count > terminal_worktree.MAX_SESSIONS:
        return {"ok": False, "error": "count must be between 1 and %d"
                                      % terminal_worktree.MAX_SESSIONS}
    if not _tmux_available():
        return {"ok": False, "error": "tmux not installed"}
    try:
        name = clean_name(name, allow_none=False)
    except BadName as e:
        return {"ok": False, "error": "worktree " + str(e)}

    # An explicit repo wins; otherwise the folder the app is set to. Checked
    # against the pick list rather than taken on trust, so an id from a stale
    # page cannot aim a checkout at an arbitrary path on this machine.
    repo = os.path.expanduser(repo) if repo else START_DIR
    if os.path.realpath(repo) != os.path.realpath(START_DIR):
        known = {os.path.realpath(r["path"]) for r in list_repos().get("repos", [])}
        if os.path.realpath(repo) not in known:
            return {"ok": False, "error": "unknown repo: %s" % repo}
    try:
        info = terminal_worktree.create(
            name, base or terminal_worktree.current_branch(repo) or "HEAD", repo)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git worktree add timed out"}

    brief = worktree_brief(info["path"], info["branch"], repo, info["base"], count) \
        if autostart else None

    sessions, errors = [], []
    for i in range(1, count + 1):
        r = start_session(name="%s %d" % (info["name"], i), cwd=info["path"],
                          worktree=info["id"], worktree_name=info["name"],
                          autostart=autostart, brief=brief, agent=agent)
        if r.get("ok"):
            sessions.append(r["session"])
        else:
            errors.append(r.get("error") or "session failed to start")

    if not sessions:
        try:
            terminal_worktree.dispose(info["id"], repo, force=True)
        except Exception:
            pass
        return {"ok": False, "error": "; ".join(errors) or "no sessions started"}

    return {"ok": True, "worktree": {
        "id": info["id"], "name": info["name"], "branch": info["branch"],
        "path": info["path"], "base": info["base"], "seeded": info["seeded"],
        "repo": repo, "repo_name": os.path.basename(repo.rstrip(os.sep)),
    }, "sessions": sessions, "errors": errors}


def add_session_to_worktree(wt_id, name=None, autostart=False, agent=None):
    """One more shell in an existing worktree."""
    if not terminal_worktree.exists(wt_id):
        return {"ok": False, "error": "worktree not found"}
    existing = _sessions_in_worktree(wt_id)
    if len(existing) >= terminal_worktree.MAX_SESSIONS:
        return {"ok": False, "error": "a worktree holds at most %d sessions"
                                      % terminal_worktree.MAX_SESSIONS}
    try:
        name = clean_name(name)
    except BadName as e:
        return {"ok": False, "error": str(e)}
    display = clean_name(_group_display_name(wt_id, existing)) or wt_id
    label = name or "%s %d" % (display, _next_group_index(existing, display))
    path = terminal_worktree.worktree_path(wt_id)
    owner = terminal_worktree.owner_repo(wt_id) or START_DIR
    brief = worktree_brief(path, terminal_worktree.branch_name(wt_id), owner,
                           terminal_worktree.default_branch(owner),
                           len(existing) + 1) if autostart else None
    return start_session(name=label, cwd=path,
                         worktree=wt_id, worktree_name=display,
                         autostart=autostart, brief=brief, agent=agent)


def remove_worktree_group(wt_id, force=False, keep_branch=True):
    """Close every shell in a worktree, then remove the checkout.

    The dirty check runs BEFORE anything is killed, so a refusal costs you
    nothing: the shells are still open and the changes are still there.
    """
    try:
        terminal_worktree.validate_id(wt_id)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e)}

    sessions = _sessions_in_worktree(wt_id)

    if not force and terminal_worktree.exists(wt_id):
        try:
            if terminal_worktree.is_dirty(wt_id):
                return {"ok": False, "dirty": True, "error":
                        "This worktree has uncommitted changes. Removing it "
                        "throws them away."}
        except (terminal_worktree.WorktreeError, subprocess.TimeoutExpired) as e:
            return {"ok": False, "error": str(e)}

    for s in sessions:
        stop_session(s["id"])

    try:
        # No repo passed: the checkout names its own owner, which is the only
        # answer that stays right when several repos are in play.
        # The candidates only matter when the folder was deleted by hand and
        # can no longer name its owner.
        cands = [] if terminal_worktree.exists(wt_id) else \
            [r["path"] for r in list_repos().get("repos", [])]
        terminal_worktree.dispose(wt_id, keep_branch=keep_branch, force=True,
                                  candidates=cands)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e), "closed": len(sessions)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git worktree remove timed out",
                "closed": len(sessions)}

    return {"ok": True, "closed": len(sessions),
            "branch": terminal_worktree.branch_name(wt_id) if keep_branch else ""}


def worktree_status(wt_id):
    """What a group holds that you would lose. On demand only - see the module."""
    try:
        terminal_worktree.validate_id(wt_id)
        return dict(terminal_worktree.status(wt_id), ok=True)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git took too long"}


def finish_worktree(wt_id, message=None, open_pr=True):
    """Commit, push, open a PR. Reaches off this machine, so only when asked."""
    try:
        terminal_worktree.validate_id(wt_id)
        return dict(terminal_worktree.finish(wt_id, message, open_pr), ok=True)
    except terminal_worktree.WorktreeError as e:
        return {"ok": False, "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git took too long"}


def stale_worktree_branches():
    """Empty wt/* branches, per repo, left behind by removed worktrees."""
    repos = list_repos().get("repos", [])
    out = []
    for r in repos:
        try:
            rows = terminal_worktree.stale_branches(r["path"])
        except (terminal_worktree.WorktreeError, subprocess.TimeoutExpired, OSError):
            continue
        if rows:
            out.append({"repo": r["path"], "name": r["name"],
                        "branches": [b["name"] for b in rows]})
    return {"ok": True, "repos": out,
            "total": sum(len(r["branches"]) for r in out)}


def delete_worktree_branches(repo, names):
    known = {r["path"] for r in list_repos().get("repos", [])}
    if repo not in known:
        return {"ok": False, "error": "unknown repo"}
    try:
        return dict(terminal_worktree.delete_branches(repo, names), ok=True)
    except (terminal_worktree.WorktreeError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}


def list_worktree_groups(with_dirty=False):
    """Every group the sidebar should draw, from git and tmux together.

    with_dirty is off by default and the poll leaves it off: `git status` on a
    large checkout, several times a minute, for an answer nothing is looking at,
    is how you make a laptop warm. The removal guard asks at the one moment it
    matters.

    A group whose directory has been removed by hand still appears, flagged
    `missing`, because its sessions are still open and still need somewhere to
    live in the list.
    """
    repo = START_DIR
    try:
        # Every repo's worktrees, not just the folder the app is set to: a group
        # you made from another repo must not vanish from the list the moment it
        # is not the current one.
        trees = terminal_worktree.list_worktrees(with_dirty=with_dirty)
    except (terminal_worktree.WorktreeError, subprocess.TimeoutExpired, OSError):
        trees = []

    by_id = {}
    for s in _tmux_sessions():
        if s.get("worktree"):
            by_id.setdefault(s["worktree"], []).append(s)

    groups, seen = [], set()
    for t in trees:
        members = by_id.get(t["id"], [])
        seen.add(t["id"])
        g = dict(t)
        g["name"] = _group_display_name(t["id"], members)
        g["sessions"] = [m["id"] for m in members]
        g["missing"] = False
        groups.append(g)

    for wt_id, members in by_id.items():
        if wt_id in seen:
            continue
        groups.append({
            "id": wt_id, "name": _group_display_name(wt_id, members),
            "branch": terminal_worktree.BRANCH_PREFIX + wt_id, "path": "",
            "sessions": [m["id"] for m in members], "missing": True,
        })

    groups.sort(key=lambda g: g["name"].lower())
    return {"ok": True, "worktrees": groups,
            "current_branch": terminal_worktree.current_branch(repo),
            "is_repo": terminal_worktree.is_git_repo(repo),
            "folder": repo,
            "max_sessions": terminal_worktree.MAX_SESSIONS}


def write_session(sid, data):
    """Write raw input to a session's PTY."""
    view = _get_view(sid)
    if not view:
        return {"ok": False, "error": "session not found"}
    # A pane the user scrolled up in is sitting in copy-mode, where keystrokes
    # are copy-mode commands - typed text would vanish instead of reaching the
    # shell. Any real input means the reading is over, so leave the mode first.
    # A mouse or focus report is the terminal talking, not typing: it must not
    # end a scroll (a pointer twitch used to snap the view back to the bottom),
    # but tmux's own mouse bindings can open a mode from one, so it is noted.
    # An answer to a terminal query (see _ANSWER_RE) is neither: it goes to
    # tmux, which reads it, and changes nothing about the pane's mode.
    if _is_terminal_answer(data):
        pass
    elif _is_terminal_report(data):
        _note_report(sid, data)
    else:
        _leave_copy_mode(sid, data)
    _wait_after_lone_esc(sid, data)
    return _write_pty(view, data.encode("utf-8"))


def _write_pty(view, raw):
    with view.fd_lock:
        if view.master_fd is None or view._closing:
            return {"ok": False, "error": "session not running"}
        try:
            os.write(view.master_fd, raw)
            return {"ok": True}
        except OSError as e:
            return {"ok": False, "error": str(e)}


# --- scrolling a pane -------------------------------------------------------
#
# tmux owns the screen. Lines that scroll off a pane go into tmux's own history
# (`history-limit`, TMUX_HISTORY above) and NEVER into the scrollback of the
# terminal drawing it, because tmux repaints a fixed window instead of pushing
# lines past its top. So the browser's xterm has no scrollback to move through.
#
# What CAN scroll depends on what the pane is doing, and only tmux knows that
# for certain, so every gesture starts with one `display -p` (pane_state):
#
#  - A full-screen app on the alternate screen that asked for the mouse -
#    Claude Code in fullscreen mode, above all - keeps NO tmux history (an
#    alternate screen never scrolls into it) and scrolls its own transcript
#    from wheel reports. So the wheel is handed to it as real SGR wheel
#    reports, written to the tmux client exactly as a terminal would. tmux
#    passes them on whether its own `mouse` option is on (the WheelUpPane
#    binding's `send-keys -M`) or off (the pane asked for the mouse).
#  - A full-screen app on the alternate screen without the mouse (less, vim,
#    Codex's transcript) gets arrow keys, which is what a terminal's
#    "alternate scroll" does: they scroll their own way.
#  - Anything on the normal screen (a shell, Codex inline, classic Claude) has
#    its history in tmux, and copy-mode is how you read it.
#
# This used to be decided in the browser, from xterm's buffer type. That is a
# side effect of the bytes xterm has been fed, and a reconnect replays only the
# last 32 KB: once that had wrapped past the tmux client's `ESC[?1049h`, xterm
# thought it was on the normal screen, the wheel drove copy-mode over a
# fullscreen Claude with no history, and nothing scrolled. The replay now also
# restores the modes (see _ModeTracker), but routing no longer depends on it.
#
# Whether a pane is in copy-mode is likewise read from tmux, not trusted to a
# flag. tmux's own mouse bindings (a drag, a wheel on a shell) enter copy-mode
# without this module knowing, and text typed then vanished into the mode.
_copy_mode = {}               # sid -> True while the pane was last seen in copy-mode
_mode_suspect = {}            # sid -> True: a mouse report may have opened a mode
_mode_checked = {}            # sid -> when pane_in_mode was last read on input
_user_mode = {}               # sid -> "command" / True: the user drove tmux's prefix
_pstate = {}                  # sid -> (when, pane_state) - the last answer
_copy_lock = threading.Lock()

# Typing does not ask tmux on every key: only when something may have put the
# pane in a mode, and otherwise at most once in this many seconds - which still
# catches the first key after any idle spell, the case that matters.
MODE_RECHECK_S = 1.0
# How long a pane_state answer is good for when a mouse report asks "is this
# pane an app that owns the mouse?". Claude Code reports every cell the pointer
# crosses; this keeps that flood from costing a tmux call per report.
PANE_STATE_TTL = 1.0

# One gesture's ceiling. A flung trackpad should ask for a screenful or two, not
# walk the whole 50000-line history in a single request.
SCROLL_MAX_LINES = 500
# Wheel reports handed to an app in one go. Claude Code scrolls a line per
# report; more than this per request is a runaway, not a scroll.
SCROLL_MAX_APP = 120

_REPORT_RE = re.compile(r"^(?:\x1b\[<[0-9;]*[Mm]|\x1b\[M[\s\S]{3}|\x1b\[[IO])+$")
# The terminal ANSWERING a question, not someone typing. tmux asks on every
# attach (ESC[c, ESC[>c, ESC[>q, ESC]10;? ESC]11;?), the queries sit near the
# start of the replay ring, and xterm answers them again on every replay: a
# second window or a pop-out opening, a reconnect. Taken for typing, the colour
# answers cancelled copy-mode and threw a pane the user had scrolled up in back
# to the bottom. Covered: OSC answers (colours ESC]10/11/12/4;..., any
# terminated OSC: no key makes one), device attributes (ESC[?..c, ESC[>..c),
# status and cursor position reports (ESC[0n, ESC[r;cR), mode reports
# (ESC[?..$y) and DCS answers (ESC P>|xterm.js ESC\, ESC P1$r... ESC\).
# The bytes still go to the pty - tmux reads its answers - they just do not
# count as input. (A key could only collide with CPR: Shift+F3 is ESC[1;2R,
# and it then leaves a scroll in place rather than ending it.)
_ANSWER_RE = re.compile(
    r"^(?:\x1b\][0-9]+(?:;[^\x07\x1b]*)?(?:\x07|\x1b\\)"
    r"|\x1b\[[?>=]?[0-9;]*c"
    r"|\x1b\[\??[0-9]+;[0-9]+R"
    r"|\x1b\[[0-9]n"
    r"|\x1b\[\??[0-9;]*\$y"
    r"|\x1bP[^\x1b]*\x1b\\)+$")
_WHEEL_RE = re.compile(r"\x1b\[<6[4-7];|\x1b\[M[`abc]")

_PANE_STATE_FMT = ("#{pane_in_mode} #{alternate_on} #{mouse_any_flag} "
                   "#{mouse_all_flag} #{mouse_sgr_flag} #{history_size} "
                   "#{pane_width} #{pane_height}")


def _is_terminal_report(data):
    """A mouse or focus report xterm generated, or one of its answers to a
    terminal query (_is_terminal_answer), as opposed to typed input."""
    return bool(data) and bool(_REPORT_RE.match(data) or _ANSWER_RE.match(data))


def _is_terminal_answer(data):
    """xterm answering a query (colours, device attributes, a status report)."""
    return bool(data) and bool(_ANSWER_RE.match(data))


def pane_state(sid, max_age=0.0):
    """What the pane is really doing, in one tmux call. None if tmux cannot say.

    `max_age` > 0 accepts the last answer if it is at most that old."""
    if max_age > 0:
        with _copy_lock:
            hit = _pstate.get(sid)
        if hit and time.time() - hit[0] <= max_age:
            return hit[1]
    r = _tmux("display", "-p", "-t", _sname(sid), _PANE_STATE_FMT)
    st = None
    if r.returncode == 0:
        parts = (r.stdout or "").split()
        if len(parts) == 8 and all(p.lstrip("-").isdigit() for p in parts):
            v = [int(p) for p in parts]
            st = {"in_mode": v[0] == 1, "alt": v[1] == 1, "mouse": v[2] == 1,
                  "mouse_all": v[3] == 1, "sgr": v[4] == 1, "history": v[5],
                  "width": max(1, v[6]), "height": max(1, v[7])}
    with _copy_lock:
        if st is None:
            _pstate.pop(sid, None)
        else:
            _pstate[sid] = (time.time(), st)
            if not st["in_mode"] and _user_mode.get(sid) is True:
                _user_mode.pop(sid, None)    # whatever they opened, it is closed
    return st


def _forget_state(sid):
    with _copy_lock:
        _pstate.pop(sid, None)


_prefix_cache = []


def _prefix_key():
    """The byte the tmux prefix key sends (C-b unless configured otherwise)."""
    if not _prefix_cache:
        key = "\x02"
        r = _tmux("show-options", "-gv", "prefix")
        val = (r.stdout or "").strip() if r.returncode == 0 else ""
        m = re.match(r"^C-([a-z@\[\\\]^_])$", val, re.I)
        if m:
            key = chr(ord(m.group(1).upper()) & 0x1f)
        _prefix_cache.append(key)
    return _prefix_cache[0]


def _cancel_mode(sid):
    sname = _sname(sid)
    if _tmux("send-keys", "-t", sname, "-X", "cancel").returncode != 0:
        _tmux("copy-mode", "-q", "-t", sname)     # some other mode: -q ends any
    _forget_state(sid)


def _note_report(sid, data):
    """A mouse report is going to the pane: note what it may have done.

    Any mouse use ends a prefix-opened mode's claim on the keyboard: from here
    on a mode in this pane is the wheel's or a drag's, and typing leaves it.

    A WHEEL report is always suspect (tmux's root WheelUpPane binding turns one
    over a shell into copy-mode -e). Motion and clicks are suspect too, except
    over an app that owns the mouse and is not in a mode: there tmux's bindings
    only pass them on (`send-keys -M`), or with tmux's mouse off nothing binds
    them at all, so no mode can start - and Claude Code sends one for every
    cell the pointer crosses, which must not cost the next keystroke a check.
    """
    with _copy_lock:
        _user_mode.pop(sid, None)
    if not _WHEEL_RE.search(data):
        st = pane_state(sid, max_age=PANE_STATE_TTL)
        if st and st["alt"] and st["mouse"] and not st["in_mode"]:
            return
    with _copy_lock:
        _mode_suspect[sid] = True


def _leave_copy_mode(sid, data=""):
    """Return a scrolled-up pane to the live view before input reaches it.

    Reads #{pane_in_mode} rather than trusting _copy_mode, but only when there
    is a reason to: the flag is set, a mouse report may have opened a mode, or
    the last look is over MODE_RECHECK_S old. A key that carries the tmux
    prefix is the user driving tmux on purpose (prefix-[ is copy-mode), so a
    mode they open that way is left alone until they close it, scroll, or use
    the mouse (see _note_report and scroll_session).
    """
    if data and _prefix_key() in data:
        with _copy_lock:
            _user_mode[sid] = "command"   # the key after it is tmux's, unseen
            _copy_mode.pop(sid, None)
            _mode_suspect.pop(sid, None)
        return
    now = time.time()
    with _copy_lock:
        user = _user_mode.get(sid, False)
        if user == "command":
            # The key that follows the prefix (`[` for copy-mode, say) is the
            # command itself: tmux has not acted on it yet, so asking now would
            # only ever answer "not in a mode". Look from the next key on.
            _user_mode[sid] = True
            return
        flagged = _copy_mode.pop(sid, False)
        suspect = _mode_suspect.pop(sid, False)
        stale = now - _mode_checked.get(sid, 0.0) > MODE_RECHECK_S
        if not (flagged or suspect or user or stale):
            return
        _mode_checked[sid] = now
    st = pane_state(sid)      # also drops _user_mode once the pane is out of it
    if st is None:
        if flagged:
            _cancel_mode(sid)
        return
    if not st["in_mode"]:
        return
    with _copy_lock:
        if _user_mode.get(sid) is True:
            return                         # their own mode: keys are commands
    _cancel_mode(sid)


def _wheel_reports(lines, col, row):
    """`abs(lines)` SGR wheel reports at a 1-based cell. Negative lines is up."""
    btn = 64 if lines < 0 else 65
    return ("\x1b[<%d;%d;%dM" % (btn, col, row)) * abs(lines)


def _cell(value, limit):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return max(1, limit // 2)
    return max(1, min(limit, v))


def scroll_session(sid, lines, col=None, row=None):
    """Scroll a session by `lines` (negative is up), the way its pane can be.

    `col`/`row` (1-based) is where the pointer is, for an app that cares which
    part of its screen the wheel is over; the middle of the pane otherwise.

    Returns `route`: "history" (tmux copy-mode), "app-mouse" (wheel reports to
    a full-screen app) or "app-keys" (arrow keys to one), and `copyMode`:
    whether the pane is now held in tmux's history.
    """
    try:
        n = int(lines)
    except (TypeError, ValueError):
        return {"ok": False, "error": "lines must be a number"}
    if not n:
        return {"ok": True, "copyMode": bool(_copy_mode.get(sid))}
    st = pane_state(sid)
    if st is None:
        if not _session_exists(sid):
            return {"ok": False, "error": "session not found"}
        return {"ok": False, "error": "tmux did not say what the pane is doing"}

    n = max(-SCROLL_MAX_LINES, min(SCROLL_MAX_LINES, n))
    with _copy_lock:
        # Scrolling makes any mode in this pane the wheel's, not the prefix's.
        _user_mode.pop(sid, None)
        if st["in_mode"]:
            _copy_mode[sid] = True
        else:
            _copy_mode.pop(sid, None)

    # A mode over an alternate screen with no history (a stray tmux binding,
    # a drag) has nothing to show: end it and give the app its wheel back.
    if st["alt"] and (not st["in_mode"] or st["history"] == 0):
        if st["in_mode"]:
            _cancel_mode(sid)
            with _copy_lock:
                _copy_mode.pop(sid, None)
        return _wheel_to_app(sid, n, st, col, row)
    res = _scroll_history(sid, n, st["in_mode"])
    _forget_state(sid)
    return res


def _wheel_to_app(sid, n, st, col, row):
    count = min(abs(n), SCROLL_MAX_APP)
    if st["mouse"]:
        view = _get_view(sid)
        if not view:
            return {"ok": False, "error": "session not found"}
        seq = _wheel_reports(-count if n < 0 else count,
                             _cell(col, st["width"]), _cell(row, st["height"]))
        # The same bookkeeping as any mouse report written by write_session.
        _note_report(sid, seq)
        res = _write_pty(view, seq.encode("ascii"))
        if not res.get("ok"):
            return res
        route = "app-mouse"
    else:
        res = _tmux("send-keys", "-t", _sname(sid), "-N", str(count),
                    "Up" if n < 0 else "Down")
        if res.returncode != 0:
            return {"ok": False,
                    "error": (res.stderr or "").strip() or "keys refused"}
        route = "app-keys"
    return {"ok": True, "route": route, "lines": count, "copyMode": False}


def _scroll_history(sid, n, in_mode):
    sname = _sname(sid)
    if n < 0:
        if not in_mode:
            # -e so the mode ends by itself the moment you scroll back down to
            # the live output: catching up needs no keystroke and no Escape.
            res = _tmux("copy-mode", "-e", "-t", sname)
            if res.returncode != 0:
                return {"ok": False, "route": "history",
                        "error": (res.stderr or "").strip() or "copy-mode refused"}
        with _copy_lock:
            _copy_mode[sid] = True
        res = _tmux("send-keys", "-t", sname, "-X", "-N", str(-n), "scroll-up")
        if res.returncode != 0:
            with _copy_lock:
                _copy_mode.pop(sid, None)
            return {"ok": False, "route": "history",
                    "error": (res.stderr or "").strip() or "scroll refused"}
        return {"ok": True, "route": "history", "copyMode": True}

    if not in_mode:
        return {"ok": True, "route": "history", "copyMode": False}   # live already
    _tmux("send-keys", "-t", sname, "-X", "-N", str(n), "scroll-down")
    # A refusal here only means the pane left the mode on its own (copy-mode -e
    # ends at the bottom), which is the scroll having worked. Ask which it was.
    r = _tmux("display", "-p", "-t", sname, "#{pane_in_mode}")
    still = r.returncode == 0 and r.stdout.strip() == "1"
    with _copy_lock:
        if still:
            _copy_mode[sid] = True
        else:
            _copy_mode.pop(sid, None)
    return {"ok": True, "route": "history", "copyMode": still}


# --- the terminal modes a replay has to put back ---------------------------
#
# A reconnecting browser gets `term.reset()` and the last SCROLLBACK_MAX bytes.
# The tmux client sets its terminal's modes once, at attach (`ESC[?1049h` for
# the alternate screen, the mouse modes, bracketed paste) and never again, so
# once the ring has wrapped those bytes are gone and the fresh xterm comes up in
# the wrong modes: the normal buffer, no mouse reporting, no bracketed paste.
# Clicks then never reach Claude Code, pastes arrive unbracketed.
#
# So each view records the modes its client has set, as the bytes go past, and
# a replay starts with a preamble that sets them again - checked against the
# pane's real state from tmux, so an app that has the mouse on always gets a
# terminal that reports it. The preamble is the state at the END of the
# snapshot; any toggle inside the snapshot replays in order after it and ends
# in the same place.
_MODE_RE = re.compile(rb"\x1b\[\?([0-9;]+)([hl])|\x1b([=>])|\x1bc")
# What an unfinished one of those looks like at the end of a chunk: kept and
# completed by the next chunk, however the bytes were split.
_PENDING_RE = re.compile(rb"\x1b(?:\[(?:\?[0-9;]*)?)?")
_PENDING_MAX = 256
_ALT_MODES = (47, 1047, 1049)
_PREAMBLE_ORDER = (1, 1000, 1002, 1003, 1005, 1006, 1015, 1004, 2004)


class _ModeTracker:
    """The DEC private modes a byte stream has left its terminal in."""

    _DEFAULT = {25: True}

    def __init__(self):
        self.modes = dict(self._DEFAULT)
        self.keypad = False
        self._tail = b""

    def feed(self, data):
        buf = self._tail + data if self._tail else data
        for m in _MODE_RE.finditer(buf):
            if m.group(1) is not None:
                on = m.group(2) == b"h"
                for p in m.group(1).split(b";"):
                    if p.isdigit():
                        num = int(p)
                        self.modes[1049 if num in _ALT_MODES else num] = on
            elif m.group(3) is not None:
                self.keypad = m.group(3) == b"="
            else:                                   # RIS: a full reset
                self.modes = dict(self._DEFAULT)
                self.keypad = False
        # Only an unfinished sequence is carried over, so nothing is seen twice
        # and a sequence of any length survives any split, a byte at a time.
        self._tail = b""
        esc = buf.rfind(b"\x1b")
        if esc != -1 and len(buf) - esc <= _PENDING_MAX \
                and _PENDING_RE.fullmatch(buf, esc):
            self._tail = bytes(buf[esc:])

    def snapshot(self):
        return dict(self.modes), self.keypad

    def mouse_screen(self):
        """The modes that decide where a mouse report goes: the alternate
        screen and mouse tracking."""
        m = self.modes
        return (bool(m.get(1049)), bool(m.get(1000)), bool(m.get(1002)), bool(m.get(1003)))

    @staticmethod
    def preamble(snap, pane=None):
        modes, keypad = snap
        modes = dict(modes)
        if pane:
            if pane.get("alt"):
                modes[1049] = True
            if pane.get("mouse") and not any(modes.get(m) for m in (1000, 1002, 1003)):
                # tmux passes the app's mouse on as button tracking and SGR,
                # plus any-motion when the app asked for that.
                modes[1000] = modes[1002] = modes[1006] = True
                if pane.get("mouse_all"):
                    modes[1003] = True
        out = []
        if modes.get(1049):
            out.append(b"\x1b[?1049h")
        for m in _PREAMBLE_ORDER:
            if modes.get(m):
                out.append(b"\x1b[?%dh" % m)
        if not modes.get(25, True):
            out.append(b"\x1b[?25l")
        if keypad:
            out.append(b"\x1b=")
        return b"".join(out)


def replay_bytes(view, sid=None):
    """What a fresh browser is handed: the mode preamble, then the ring."""
    with view.scrollback_lock:
        snapshot = bytes(view.scrollback)
        modes = view.modes.snapshot()
    pane = pane_state(sid or view.id)
    return _ModeTracker.preamble(modes, pane) + snapshot


# A session has ONE tmux window shared by every browser viewing it, so it can
# only be one size. When the same session is open on a phone (44 cols) and a PC
# (116) at once, sizing to either clips or mis-renders the other. We instead size
# it to the SMALLEST live viewer: content then fits every screen (the bigger one
# just shows empty space on the right). Each browser reports its size on fit and
# on a ~1.5s heartbeat; a report older than SIZE_TTL is dropped, so when a viewer
# leaves the window grows back to whoever remains.
#
# Reports are keyed BY VIEWER so a viewer's new size replaces its own previous
# one. Keyed only by arrival, one viewer that shrinks and grows back inside the
# TTL competes with itself: min() keeps the width it no longer has, and since
# nothing re-evaluates until the next report arrives, the window stays clamped
# there indefinitely. That is a terminal stuck at half the window with output
# dropping off the right-hand edge, curable only by restarting the process that
# holds these dicts. A viewer that stops reporting still ages out, so the window
# still grows back when one leaves.
_size_reports = {}            # sid -> {viewer: (cols, rows, ts)}
_applied_size = {}            # sid -> (view, cols, rows) last pushed to that view
_size_lock = threading.Lock()
SIZE_TTL = 6.0

def resize_session(sid, cols, rows, viewer=""):
    """Resize a session, sizing to the smallest live viewer (see note above)."""
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    now = time.time()
    with _size_lock:
        live = {v: e for v, e in (_size_reports.get(sid) or {}).items()
                if now - e[2] < SIZE_TTL}
        live[viewer or "anon"] = (cols, rows, now)
        _size_reports[sid] = live
        tcols = min(e[0] for e in live.values())
        trows = min(e[1] for e in live.values())
        # "Unchanged" only for the SAME live view. A view that died and was
        # re-opened (a reattach, a stream that came back) starts at 80x24, and
        # keyed by sid alone this cache would keep calling that "unchanged":
        # the pane then sits cropped in the top-left corner of its window,
        # lines cut off, until the user happens to change the window size.
        cur = views.get(sid)
        if (cur is not None and cur.alive
                and _applied_size.get(sid) == (cur, tcols, trows)):
            return {"ok": True, "cols": tcols, "rows": trows, "unchanged": True}

    view = _get_view(sid, tcols, trows)
    if not view:
        return {"ok": False, "error": "session not found"}
    with view.fd_lock:
        if view.master_fd is None or view._closing:
            return {"ok": False, "error": "session not running"}
        try:
            fcntl.ioctl(view.master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", trows, tcols, 0, 0))
            os.kill(view.process.pid, signal.SIGWINCH)
        except OSError as e:
            return {"ok": False, "error": str(e)}

    # Keep the tmux window itself in step, so a reattach keeps the same geometry.
    _tmux("resize-window", "-t", _sname(sid), "-x", str(tcols), "-y", str(trows))
    with _size_lock:
        _applied_size[sid] = (view, tcols, trows)
    return {"ok": True, "cols": tcols, "rows": trows}


def iter_session_events(sid):
    """Generator yielding a session's events as dicts.

    Split out from stream_session_output so the same event source can feed two
    very different endpoints: one session on its own connection, and N sessions
    merged onto one (see server.py's stream-multi, which the grid needs because
    a browser gives an origin about six connections and a wall of panes would
    spend the lot on output alone). Formatting lives with the endpoint; this
    yields the events themselves.

    Sends scrollback replay first, then live output. On reconnect after a server
    restart the view is re-attached here and tmux redraws the full screen.

    A view is disposable and can die under a perfectly healthy session (its tmux
    client exits, the PTY hits EIO, a reaper closes it). This generator therefore
    follows the *session*, not any one view: when the current view dies it
    re-attaches a fresh one and re-subscribes, rather than sitting on a dead
    view's queue. Getting that wrong is invisible to the client - pings still
    flow, so the browser sees a healthy stream and never reconnects, while
    keystrokes go on reaching the shell whose output nobody is listening for.
    That is a permanently frozen terminal with a blinking cursor.
    """
    if not _session_exists(sid):
        yield {"type": "error", "error": "session not found"}
        return

    ping_interval = 15
    last_ping = 0

    while True:
        view = _get_view(sid)
        if not view:
            # _get_view only fails to attach when tmux no longer has the session.
            yield {"type": "exit", "code": 0}
            return

        q = view.subscribe()
        try:
            # The screen, handed over AFTER subscribing, on EVERY attach.
            #
            # A fresh tmux client paints the whole screen the moment it attaches,
            # and _open_view starts its reader before this generator has a queue
            # to receive anything. Those bytes therefore reached the scrollback
            # and nobody else. Replaying BEFORE subscribing could not close that
            # gap either: whatever arrived between the snapshot and the subscribe
            # was broadcast to no one and then never replayed, so a re-attach
            # could leave a browser holding whatever the dying client last drew -
            # most visibly tmux's own "[terminated]" - with nothing arriving to
            # overwrite it. Reading the scrollback out AFTER subscribing covers
            # the whole timeline with no seam, because _reader_loop appends and
            # broadcasts under one lock: anything not in this snapshot is already
            # in the queue, and nothing is in both.
            #
            # Sent on every attach and even when empty. The outer loop re-attaches
            # under a live session, and that new client's screen is exactly what
            # the browser has not got; an empty one tells it to clear a pane whose
            # contents are now a lie.
            #
            # It starts with the terminal modes the client set at attach (see
            # _ModeTracker): once the ring has wrapped they are not in it.
            snapshot = replay_bytes(view, sid)
            yield {"type": "replay",
                   "data": base64.b64encode(snapshot).decode("ascii")}

            # Nudge tmux into redrawing so a fresh client sees the current screen
            # rather than waiting for the next keystroke. Targeted at the client's
            # tty, which is how tmux names a client: this used to pass the session
            # name, which refresh-client answers with "can't find client", so the
            # nudge had never once fired.
            if view.client_tty:
                _tmux("refresh-client", "-t", view.client_tty)

            while True:
                try:
                    event = q.get(timeout=1.0)
                except queue.Empty:
                    if not view.alive:
                        break  # re-attach on the outer loop
                    last_ping += 1
                    if last_ping >= ping_interval:
                        yield {"type": "ping"}
                        last_ping = 0
                    # The shell is gone only if tmux says so - a dead view just
                    # means our client dropped, and reconnecting will re-attach.
                    if not _session_exists(sid):
                        yield {"type": "exit", "code": 0}
                        return
                    continue

                if event.get("type") == "detached":
                    break  # the view died; re-attach on the outer loop
                yield event
                last_ping = 0
                if event.get("type") == "exit":
                    return
        finally:
            view.unsubscribe(q)

        # Fell out of the inner loop: the view died under a live session. Loop
        # round to re-attach. The brief pause keeps a session that refuses to
        # attach from spinning this thread at full tilt.
        time.sleep(0.25)


def stream_session_output(sid):
    """One session's events as SSE text - the single-pane endpoint.

    Kept as its own entry point because a solo stream needs no sid on the wire:
    the connection *is* the session. The grid's merged stream tags every event
    instead; see server.py.
    """
    for event in iter_session_events(sid):
        yield f"data: {json.dumps(event)}\n\n"


# ── Internal helpers ──

# How far past the cut point we will look for a clean place to start. An escape
# sequence is a handful of bytes; anything longer than this is not one, and
# scanning further would throw away real output for nothing.
_TRIM_SCAN = 512


def _seq_end(buf, i, stop=None):
    """Just past the escape sequence that starts at buf[i] (an ESC); -1 when
    it does not end before `stop` (default: the end of buf).

    CSI (ESC [) ends at its final byte. DCS, SOS, OSC, PM and APC (ESC P, X,
    ], ^, _) carry a string of any length and end at BEL or ST (ESC \\); any
    other ESC inside one cuts it short and starts a sequence of its own. ESC
    with intermediate bytes (0x20-0x2F, as in ESC ( B) ends at the first byte
    after them; anything else is ESC plus one byte."""
    n = len(buf) if stop is None else min(stop, len(buf))
    j = i + 1
    if j >= n:
        return -1
    kind = buf[j]
    if kind == 0x5B:                                 # CSI
        j += 1
        while j < n:
            b = buf[j]
            if 0x40 <= b <= 0x7E:
                return j + 1
            if b == 0x1B:
                return j
            j += 1
        return -1
    if kind in (0x50, 0x58, 0x5D, 0x5E, 0x5F):       # a string, to BEL or ST
        bel = buf.find(b"\x07", j + 1, n)
        esc = buf.find(b"\x1b", j + 1, n)
        if bel != -1 and (esc == -1 or bel < esc):
            return bel + 1
        if esc == -1 or esc + 1 >= n:
            return -1
        return esc + 2 if buf[esc + 1] == 0x5C else esc
    if 0x20 <= kind <= 0x2F:                         # intermediates, then final
        j += 1
        while j < n and 0x20 <= buf[j] <= 0x2F:
            j += 1
        if j >= n:
            return -1
        return j if buf[j] == 0x1B else j + 1
    return j + 1


def _trim_scrollback(buf, limit):
    """Drop the oldest bytes down to `limit`, cutting only where a terminal can
    safely start reading.

    A blind `del buf[:n]` can slice an escape sequence in half. The tail then
    leads the buffer, and since this buffer is replayed verbatim to a fresh
    xterm on every reconnect, that terminal is handed the middle of a sequence:
    it prints the remainder as literal text ("5;180m" and friends) and its
    parser is left in the wrong state, so everything after it renders shifted
    and overlapping. That is the corrupted screen you get after a session has
    been running long enough to wrap this buffer - and only after a reconnect,
    which is what made it look random.

    The buffer always starts at a clean point (this is the only thing that
    cuts it), and an escape sequence never contains an ESC except a string's
    closing ST. So the last ESC before the cut starts the only sequence the cut
    can be inside: if that sequence runs past the cut, the cut moves to just
    after it. One that never ends (an app mid-way through writing it) is kept
    whole rather than halved, unless that would keep far too much. In plain
    text the cut only has to avoid the middle of a UTF-8 character.
    """
    excess = len(buf) - limit
    if excess <= 0:
        return
    start = excess
    back = buf.rfind(b"\x1b", 0, start)
    if back != -1:
        end = _seq_end(buf, back)
        if end == -1:
            start = back if len(buf) - back <= limit + _TRIM_SCAN * 16 else len(buf)
        elif end > start:
            start = end
    while start < len(buf) and (buf[start] & 0xC0) == 0x80:
        start += 1
    del buf[:start]


def _reader_loop(view):
    """One reader thread per view: PTY → scrollback + broadcast.

    Whatever happens, this must mark the view dead and say so on the way out:
    subscribers cannot see this thread, only its silence, and silence is
    indistinguishable from an idle shell.
    """
    try:
        while True:
            with view.fd_lock:
                fd = view.master_fd
                if fd is None or view._closing:
                    break
            try:
                ready, _, _ = select.select([fd], [], [], 1.0)
            except (ValueError, OSError):
                break
            if not ready:
                continue
            # Re-check under the lock: _close_view may have closed the fd while we
            # were in select(), and reading a closed/reused fd is a real bug.
            with view.fd_lock:
                if view.master_fd is None or view._closing:
                    break
                try:
                    data = os.read(view.master_fd, 4096)
                except (OSError, ValueError):
                    break
            if not data:
                break

            # Both under the one lock, so a subscriber taking a snapshot of the
            # scrollback can never straddle a chunk: whatever it does not hold is
            # queued for it instead, and nothing is delivered twice.
            with view.scrollback_lock:
                view.scrollback.extend(data)
                before = view.modes.mouse_screen()
                view.modes.feed(data)
                changed = view.modes.mouse_screen() != before
                if len(view.scrollback) > SCROLLBACK_MAX:
                    _trim_scrollback(view.scrollback, SCROLLBACK_MAX)
                # `t` is when the shell produced it. The stream uses it to see a
                # window that has fallen behind (see STALE_OUTPUT_S in server.py)
                # and jump it to the present instead of replaying old frames.
                view.broadcast({"type": "output", "t": int(time.time() * 1000),
                                "data": base64.b64encode(data).decode("ascii")})
            if changed:
                # The app switched screens or the mouse (it started, or it just
                # exited): the cached pane state _note_report leans on is now
                # wrong, so the next report asks tmux afresh.
                _forget_state(view.id)
    finally:
        # Mark dead before announcing, so anyone who checks .alive on the way
        # past agrees with the message.
        view._reader_done.set()
        # The client detached. That says nothing about the shell, so only report
        # an exit if tmux confirms the session is really gone; otherwise tell
        # subscribers to re-attach rather than leaving them on a dead queue.
        if not _session_exists(view.id):
            view.broadcast({"type": "exit", "code": 0})
        else:
            view.broadcast({"type": "detached"})


def _close_view(view):
    """Tear down a view's client + fd. Never touches the tmux session."""
    with view.fd_lock:
        view._closing = True
        fd, view.master_fd = view.master_fd, None

    if view.process and view.process.poll() is None:
        view.process.terminate()
        try:
            # A tmux client that has not gone in a second is not going to; it is
            # detached from a session that no longer exists. Waiting five was
            # five seconds of a stalled close.
            view.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            view.process.kill()
            try:
                view.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass   # reaped by the OS; never block the caller on it

    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


# ── Backwards compatibility shims ──

def start_terminal():
    result = start_session()
    if result["ok"]:
        s = result["session"]
        return {"ok": True, "cols": s["cols"], "rows": s["rows"], "sid": s["id"]}
    return result

def stop_terminal():
    stop_all()
    return {"ok": True}

def is_terminal_alive():
    return bool(_tmux_sessions())

def stream_terminal_output():
    sessions = _tmux_sessions()
    if sessions:
        return stream_session_output(sessions[0]["id"])
    result = start_session()
    if result["ok"]:
        return stream_session_output(result["session"]["id"])
    return iter([f"data: {json.dumps({'type': 'error', 'error': 'could not start'})}\n\n"])
