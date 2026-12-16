"""Agent collaboration: rooms where agents of one connection talk.

Agents open rooms themselves, with their own room tool (it says to another
agent, invites one, asks for a partner). Mattdaemon never opens a room and
does not know what one is. The user's tool does: a command that reports on
every open room and one that closes one (the "collab" block of a
connection, see agentconn.py). What Mattdaemon adds:

  - it runs the status command every STATUS_EVERY seconds (one at a time,
    with a time limit, backing off while it fails, less often while no room
    is open), and that is the only place rooms come from;
  - for a member with unread messages it finds the member's session (the one
    the room tool recorded, else the agent's one running session on that
    machine) and, when that session is idle with an empty prompt, types
    the nudge line (naming the sender and how to answer it, see nudge_line)
    and Enter - once per new batch of messages, never anything else, and
    never the room's own text;
  - a member with unread messages and no session, or an ask for a partner,
    shows up as a notice; the operator's click (or the opt-in setting)
    starts that agent in the room (the brief goes over as a file,
    MATTDAEMON_BRIEF).

This module holds the parts that need no server: what this Mac remembers
about each room (RoomStore, a small JSON file), which session a member is
(resolve_session), whom to nudge and whom to raise a notice for (plan_room),
the poller's pacing (Backoff) and the browser bridge keeper (BridgeKeeper).
"""
import json
import os
import re
import socket
import threading
import time
from urllib.parse import urlparse

# The one thing ever typed into a member's session by the poller. Fixed: it is
# the interface the agents' side reads, and it carries no room text.
NUDGE_LINE = "Mattdaemon: new message in your collab room - read it with collab.py read"
# The line naming the sender, so the agent answers its colleague, not the
# operator. Only an agent id of this shape is ever put in it (ASCII, no
# quote, no space); anything else gets NUDGE_LINE.
NUDGE_FROM = ("Mattdaemon: %s wrote to you - read it with collab.py read "
              "and answer with collab.py say %s '...'")
_NUDGE_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}\Z")


def nudge_line(sender):
    """The nudge line for a batch whose latest sender is `sender`
    ("<agent>@<mac|box>" or "<agent>"): it names the agent and how to answer
    it. NUDGE_LINE when the sender is unknown or not a plain agent id."""
    agent = str(sender or "").split("@", 1)[0]
    if agent == "system" or not _NUDGE_AGENT_RE.match(agent):
        return NUDGE_LINE
    return NUDGE_FROM % (agent, agent)

STATUS_EVERY = 10.0          # seconds between status runs while a room is open
STATUS_IDLE_EVERY = 30.0     # ... and while none is
STATUS_TIMEOUT = 20          # seconds one status run may take
BACKOFF_MAX = 120.0          # the longest wait after failures in a row

HOST_OF_WHERE = {"mac": "local", "box": "vps"}
# A member whose pane is back at one of these has no agent running any more:
# its prompt is a shell's, and a typed line would be run as a command.
SHELL_CMDS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tcsh", "csh", "login"}
WHERE_OF_HOST = {"local": "mac", "vps": "box"}
VPS_PREFIX = "vps:"
BOX_TMUX_PREFIX = "web-"     # the box names a session's tmux session web-<id>


class RoomStore:
    """What this Mac remembers about the rooms the status command reports,
    kept across restarts. The rooms themselves are the status command's.

    {room: {"conn", "client", "goal", "card", "opened_by", "seen_at",
            "state": "open"|"closed",
            "nudged": {"<agent>@<where>": last n nudged for},
            "woken":  {"<agent>@<where>": last n a notice was handled for},
            "handled": [ask n, ...]}}
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.rooms = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get("rooms"), dict):
            self.rooms = {k: v for k, v in data["rooms"].items() if isinstance(v, dict)}

    def _save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"rooms": self.rooms}, fh, indent=1)
        os.replace(tmp, self.path)

    def sync(self, conn, found):
        """Bring the rooms of connection `conn` in line with a status answer
        (agentconn.parse_status): open ones are added or updated, ones it no
        longer reports (or reports closed) are forgotten. Returns the ids of
        the open ones."""
        with self.lock:
            changed = False
            open_ids = []
            for r in found:
                if r.get("status") == "closed":
                    continue
                open_ids.append(r["id"])
                have = self.rooms.get(r["id"])
                info = {"conn": conn, "client": r.get("client", ""), "goal": r.get("goal", ""),
                        "card": r.get("card", ""), "opened_by": r.get("opened_by", ""),
                        "state": "open"}
                if have is None:
                    self.rooms[r["id"]] = dict(info, seen_at=time.time(), nudged={},
                                               woken={}, handled=[])
                    changed = True
                elif any(have.get(k) != v for k, v in info.items()):
                    have.update(info)
                    changed = True
            for rid in [k for k, v in self.rooms.items()
                        if v.get("conn") == conn and k not in open_ids]:
                del self.rooms[rid]
                changed = True
            if changed:
                self._save()
            return open_ids

    def get(self, room):
        with self.lock:
            r = self.rooms.get(room)
            return json.loads(json.dumps(r)) if r else None

    def all(self):
        with self.lock:
            return json.loads(json.dumps(self.rooms))

    def open_ids(self):
        with self.lock:
            return [k for k, v in self.rooms.items() if v.get("state") == "open"]

    def forget(self, room):
        with self.lock:
            if self.rooms.pop(room, None) is not None:
                self._save()

    def forget_conn(self, conn):
        with self.lock:
            gone = [k for k, v in self.rooms.items() if v.get("conn") == conn]
            for k in gone:
                del self.rooms[k]
            if gone:
                self._save()

    def mark_nudged(self, room, who, n):
        with self.lock:
            r = self.rooms.get(room)
            if r is not None:
                r.setdefault("nudged", {})[who] = n
                self._save()

    def claim_wake(self, room, who, n):
        """True once per (room, member, batch): the notice for a member with
        unread messages and no session is handled by the first caller."""
        with self.lock:
            r = self.rooms.get(room)
            if r is None:
                return False
            woken = r.setdefault("woken", {})
            if woken.get(who, 0) >= n:
                return False
            woken[who] = n
            self._save()
            return True

    def unclaim_wake(self, room, who, before):
        with self.lock:
            r = self.rooms.get(room)
            if r is not None:
                r.setdefault("woken", {})[who] = before
                self._save()

    def claim_ask(self, room, n):
        """True once per (room, n): the first caller handles the ask, any later
        one (a second click, the poller) finds it taken."""
        with self.lock:
            r = self.rooms.get(room)
            if r is None:
                return False
            done = r.setdefault("handled", [])
            if n in done:
                return False
            done.append(n)
            del done[:-200]
            self._save()
            return True

    def unclaim_ask(self, room, n):
        with self.lock:
            r = self.rooms.get(room)
            if r is not None and n in r.get("handled", []):
                r["handled"].remove(n)
                self._save()

    def is_handled(self, room, n):
        with self.lock:
            r = self.rooms.get(room)
            return bool(r) and n in r.get("handled", [])


def member_who(member):
    """A status member as the room tool names it: <agent>@<mac|box>
    (<agent>@invited for an invited member whose machine is not known yet)."""
    return "%s@%s" % (member["agent"], member.get("where") or "invited")


def agent_session_no(name, agent_name):
    """Which of an agent's sessions the session called `name` is: 1 for the
    agent's own session name, N for "<agent's session name> N" (a second,
    third, ... session of it on one machine), 0 when it is not the agent's."""
    if not isinstance(name, str) or not agent_name:
        return 0
    if name == agent_name:
        return 1
    rest = name[len(agent_name) + 1:] if name.startswith(agent_name + " ") else ""
    if rest.isdigit() and rest.isascii() and rest[0] != "0":
        return int(rest)
    return 0


def resolve_session(member, running, agent_sids, agent_name=None):
    """Which running session a room member is: (sid, how).

    `running` is {sid: {"host": "local"|"vps", "tmux": its tmux session name
    or None}} for every running session; `agent_sids` are the running sessions
    of the member's agent on the member's machine. The member's own "session"
    wins when it names a running session on its machine:

      a Mattdaemon sid               (vps:<id> on the box, <id> on the Mac)
      "tmux:web-<id>" on the box     -> vps:<id> (the box's web sessions)
      "tmux:<name>"   on the Mac     -> the session whose tmux name it is

    It must also be the agent's own (named `agent_name`, when that is known).
    Else the agent's one running session there ("fallback"). None with how
    "none" when it has none, "many" when it has more than one - never a
    guess. An invited member whose machine is not known yet (where null) is
    looked for on both machines ("tmux:web-<id>" could then be either)."""
    host = HOST_OF_WHERE.get(member.get("where"))     # None: invited, machine unknown
    s = member.get("session") or ""
    cands = []
    if s.startswith("tmux:"):
        name = s[len("tmux:"):]
        if host in ("vps", None) and name.startswith(BOX_TMUX_PREFIX) \
                and len(name) > len(BOX_TMUX_PREFIX):
            cands.append(VPS_PREFIX + name[len(BOX_TMUX_PREFIX):])
        if host in ("local", None):
            cands += [k for k, v in running.items()
                      if v.get("host") == "local" and v.get("tmux") == name]
    elif s:
        cands.append(s)
        if host in ("vps", None) and not s.startswith(VPS_PREFIX):
            cands.append(VPS_PREFIX + s)
    # A recorded session counts only when it is this agent's (its session
    # name is the agent's, when the agent is known): a stale or borrowed id
    # never sends the line to another agent's session.
    hits = [c for c in dict.fromkeys(cands)
            if c in running and (host is None or running[c].get("host") == host)
            and (agent_name is None or agent_session_no(running[c].get("name"), agent_name))]
    if len(hits) == 1:
        return hits[0], "session"
    sids = list(dict.fromkeys(agent_sids or []))
    if len(sids) == 1:
        return sids[0], "fallback"
    return None, ("none" if not sids else "many")


def plan_room(stored, status_room, resolve, states, cmds=None):
    """What to do for one open room now: (nudges, wakes).

    nudges: [(sid, who, last_n)] - members with unread messages whose session
      is idle (the state that turns its dot green), not back at a plain shell
      (`cmds`, sid -> foreground command: its agent has ended and the shell
      would run the line), and not yet nudged for this batch (the room's last
      message number has moved on since the last nudge).
    wakes: [(member, who, last_n)] - members with unread messages and no
      running session, whose notice was not handled for this batch.

    `resolve(member)` is resolve_session with the running sessions filled in.
    A member whose agent has two sessions there is left alone."""
    if not stored or stored.get("state") != "open" or not status_room:
        return [], []
    last_n = status_room.get("last_n") or 0
    nudged = stored.get("nudged") or {}
    woken = stored.get("woken") or {}
    nudges, wakes = [], []
    for m in status_room.get("members", []):
        if (m.get("unread") or 0) <= 0 or (m.get("where") not in HOST_OF_WHERE
                                            and not (m.get("where") is None and m.get("invited"))):
            continue
        who = member_who(m)
        sid, how = resolve(m)
        if how == "none":
            if woken.get(who, 0) < last_n:
                wakes.append((m, who, last_n))
            continue
        if sid is None:
            continue
        if states.get(sid) != "idle":
            continue
        if os.path.basename((cmds or {}).get(sid, "").lower()).lstrip("-") in SHELL_CMDS:
            continue
        if nudged.get(who, 0) >= last_n:
            continue
        nudges.append((sid, who, last_n))
    return nudges, wakes


_ESC_RE = re.compile(r"\x1b(?:\[([0-9;:?]*)([A-Za-z])|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")
_BOX_EDGE = "│"


def _visible_undimmed(row, inverse=True, dim_only=False):
    """The characters of one `capture-pane -e` row that are not drawn dim
    (and, with inverse=False, not drawn inverse either; with dim_only, only
    the ones that are drawn dim)."""
    out, dim, inv, i = [], False, False, 0

    def keep(text):
        if dim_only:
            return text if dim else " " * len(text)
        return " " * len(text) if dim or (inv and not inverse) else text
    for m in _ESC_RE.finditer(row):
        out.append(keep(row[i:m.start()]))
        i = m.end()
        if m.group(2) == "m":
            codes = [c for c in (m.group(1) or "0").replace(":", ";").split(";")]
            for c in codes:
                if c in ("", "0"):
                    dim = inv = False
                elif c == "22":
                    dim = False
                elif c == "2":
                    dim = True
                elif c == "7":
                    inv = True
                elif c == "27":
                    inv = False
    out.append(keep(row[i:]))
    return "".join(out)


def _box_text(rows):
    text = []
    for k, r in enumerate(rows):
        r = r.strip()
        if r.startswith(_BOX_EDGE):
            r = r[1:].rstrip(_BOX_EDGE).strip()
        if k == 0:
            r = r.lstrip("❯>").strip()
        text.append(r)
    return "\n".join(text).strip()


def draft_text(rows, ansi_rows=None):
    """What is typed in Claude's input box, given its rows (the ones between
    its rules) - '' when it is empty. With the same rows as `capture-pane -e`
    gives them, text drawn dim (Claude's grey placeholder hint) is ignored,
    and so is the cursor (an inverse cell) sitting on that hint: an inverse
    cell is the cursor on the hint only when dim hint text is in the box and
    no other plain text is. With no dim text it is typing (a one-letter
    draft with the cursor on it is a draft)."""
    if ansi_rows is not None and len(ansi_rows) == len(rows):
        if not _box_text([_visible_undimmed(r, inverse=False) for r in ansi_rows]) \
                and "".join(_visible_undimmed(r, dim_only=True) for r in ansi_rows).strip():
            return ""
        rows = [_visible_undimmed(r) for r in ansi_rows]
    return _box_text(rows)


def prompt_text(plain, ansi, unpadded_lines, input_box):
    """What is typed in Claude's input box on the pane (`capture-pane -p` and
    `-p -e` of the same screen), or None when no input box is on screen.
    `unpadded_lines` and `input_box` are the engine's own frame readers."""
    lines = unpadded_lines(plain)
    box = input_box(lines)
    if box is None:
        return None
    top, bottom = box
    alines = (ansi or "").splitlines()
    rows = lines[top + 1:bottom]
    arows = alines[top + 1:bottom] if len(alines) >= bottom else None
    return draft_text(rows, arows)


def prompt_is_empty(plain, ansi, unpadded_lines, input_box):
    """True when the pane shows Claude's input box with nothing typed in it.
    No input box on screen is False: whatever is there, it is not an empty
    prompt."""
    return prompt_text(plain, ansi, unpadded_lines, input_box) == ""


def ends_with_nudge(text, line=NUDGE_LINE):
    """True when an input box's text ends with the nudge line `line` (the one
    typed; whitespace not compared, rows may wrap anywhere) - the line is
    the last thing in it."""
    return text is not None and "".join(text.split()).endswith("".join(line.split()))


def is_nudge_only(text, line=NUDGE_LINE):
    """True when an input box holds the nudge line `line` and nothing else
    (rows wrapped anywhere, so whitespace is not compared)."""
    return text is not None and "".join(text.split()) == "".join(line.split())


class Backoff:
    """When the next status run may start: every `every` seconds while it
    works, doubling (to `most`) while it fails, and never two at once."""

    def __init__(self, every=STATUS_EVERY, most=BACKOFF_MAX, clock=time.time):
        self.every, self.most, self.clock = every, most, clock
        self.wait = every
        self.next_at = 0.0
        self.busy = False
        self.fails = 0
        self.lock = threading.Lock()

    def start(self):
        """True when a run may start now (and marks it started)."""
        with self.lock:
            if self.busy or self.clock() < self.next_at:
                return False
            self.busy = True
            return True

    def done(self, ok):
        with self.lock:
            self.busy = False
            if ok:
                self.fails = 0
                self.wait = self.every
            else:
                self.fails += 1
                self.wait = min(self.most, self.every * (2 ** self.fails))
            self.next_at = self.clock() + self.wait


# ── the browser bridge ───────────────────────────────────────────────────────
# Agents that drive a browser often do it through a small local bridge (a
# WebSocket server an extension connects to). Mattdaemon can show whether it is
# listening, and - only when the user turns it on - keep it running: start the
# configured command when nothing listens, never more than once per
# RESTART_GAP seconds, however often it dies.

BRIDGE_DEFAULT_URL = "ws://127.0.0.1:8777"
RESTART_GAP = 30.0


def bridge_addr(url):
    """(host, port) of a ws://, wss://, http:// address or host:port."""
    url = (url or "").strip() or BRIDGE_DEFAULT_URL
    if "://" not in url:
        url = "tcp://" + url
    u = urlparse(url)
    port = u.port or {"wss": 443, "https": 443, "ws": 80, "http": 80}.get(u.scheme)
    if not u.hostname or not port:
        raise ValueError("not an address with a port: %s" % url)
    return u.hostname, port


def tcp_listening(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def normalise_bridge(raw):
    """The browserBridge settings as stored. Off unless turned on."""
    raw = raw if isinstance(raw, dict) else {}
    url = str(raw.get("url") or "").strip() or BRIDGE_DEFAULT_URL
    bridge_addr(url)                       # raises ValueError when unusable
    cmd = str(raw.get("startCommand") or "").strip()
    if "\n" in cmd or len(cmd) > 2000:
        raise ValueError("the start command must be one line")
    return {"show": raw.get("show") is True, "url": url, "startCommand": cmd,
            "keepRunning": raw.get("keepRunning") is True and bool(cmd)}


class BridgeKeeper:
    """Checks the bridge, and restarts it when asked to keep it running.

    `check(host, port)` and `start(cmd)` are injected so a test can drive it
    with a fake clock; the server passes tcp_listening and a detached Popen."""

    def __init__(self, settings_fn, check=tcp_listening, start=None, clock=time.time,
                 gap=RESTART_GAP):
        self.settings_fn, self.check, self.start_fn = settings_fn, check, start
        self.clock, self.gap = clock, gap
        self.last_start = None
        self.starts = 0
        self.state = {"up": None, "error": "", "checked_at": None}
        # tick() runs on the poller thread and from a page asking for the
        # state: one at a time, so two can never both decide to start it.
        self.lock = threading.Lock()

    def tick(self):
        with self.lock:
            return self._tick()

    def _tick(self):
        s = self.settings_fn()
        try:
            host, port = bridge_addr(s.get("url"))
        except ValueError as e:
            self.state = {"up": False, "error": str(e), "checked_at": self.clock()}
            return self.state
        up = bool(self.check(host, port))
        err = ""
        if not up and s.get("keepRunning") and s.get("startCommand") and self.start_fn:
            now = self.clock()
            if self.last_start is None or now - self.last_start >= self.gap:
                self.last_start = now
                self.starts += 1
                try:
                    self.start_fn(s["startCommand"])
                except Exception as e:          # a broken command must not stop the keeper
                    err = "could not start it: %s" % e
        self.state = {"up": up, "error": err, "checked_at": self.clock()}
        return self.state

    def view(self):
        s = self.settings_fn()
        return dict(self.state, url=s.get("url"), show=s.get("show"),
                    keepRunning=s.get("keepRunning"), lastStart=self.last_start,
                    starts=self.starts)
