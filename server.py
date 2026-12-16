#!/usr/bin/env python3
"""
Standalone terminal server for the local macOS terminal app.

A tiny http.server that exposes ONLY the terminal - it replaces the AI-Hub
dashboard server (shared/server.py) for this app. The request/response shapes
mirror the dashboard's terminal routes exactly, so the same frontend talks to
either one unchanged. The tmux-backed session logic lives in the sibling
terminal_manager.py, which we import.

Local app => we bind to 127.0.0.1 ONLY, never 0.0.0.0. There is no auth here;
loopback is the boundary.

VPS aggregation (optional)
--------------------------
If a VPS is configured (base_url + token, see _load_vps_config), this server
also becomes a *proxy* for the :3333 dashboard's terminal API - which exposes
the byte-identical routes. Its sessions are merged into /sessions and /states
with their ids namespaced "vps:<id>", and any control call (stream, input,
resize, stop, rename, upload, start) whose sid carries that prefix is forwarded
to the box with a Bearer token. The token therefore stays on this machine and
never reaches the browser. When no VPS is configured, behaviour is unchanged.

Usage:
    python3 server.py [--port N] [--home DIR]
                      [--vps-url URL] [--vps-token TOKEN]
    python3 server.py --selftest      # round-trips a token through a real tmux
                                        # shell and prints VERIFY_OK / exits 1

Stdlib only. Requires tmux on PATH (terminal_manager talks to it).
"""

import argparse
import base64
import json
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# Name ourselves on every outbound request. The box's public door is the
# Cloudflare tunnel (https://hub.mlmediahub.com) since 2026-09-17, when :3333 was
# bound to localhost; Cloudflare's browser-integrity check answers urllib's default
# "Python-urllib/3.x" with 403 "error code: 1010" before the request ever reaches
# the box, so the app read the VPS as offline while curl, with its own agent, got
# straight through. Installed on the global opener so every urlopen here - JSON
# calls, the SSE stream, uploads - carries it, including ones added later.
_OPENER = urllib.request.build_opener()
_OPENER.addheaders = [("User-Agent", "Mattdaemon/1.0")]
urllib.request.install_opener(_OPENER)


# terminal_manager reads TERMINAL_HOME at import time to decide where new
# sessions start (its module-level START_DIR). So --home MUST be applied to the
# environment before that import happens - see main(). We therefore do NOT
# import terminal_manager at module top; it is imported after arg parsing.
terminal_manager = None  # bound in main()/_run_selftest once TERMINAL_HOME is set

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")

# First-run setup + the per-user config file. Safe to import at module level:
# setup.py touches neither TERMINAL_HOME nor terminal_manager on import.
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import setup  # noqa: E402  (must follow the sys.path line above)
import updater  # noqa: E402
import bugreport  # noqa: E402
# The status hooks bundled with this engine (hooks/ next to server.py, in a
# checkout and in the app's Resources alike) and the one module that checks
# and installs them (also behind hooks/install.sh and install-test.sh).
HOOKS_SRC = os.path.join(HERE, "hooks")
if HOOKS_SRC not in sys.path:
    sys.path.insert(1, HOOKS_SRC)
import hookinstall  # noqa: E402
import agentconn  # noqa: E402
import collabrooms  # noqa: E402
import browserbridge  # noqa: E402

# Content types for the handful of things we serve out of static/.
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
    # What term-show hands over, now that it opens in a browser: a type the
    # browser knows is the difference between showing the thing and downloading
    # it. A PDF report is the common one.
    ".pdf": "application/pdf",
    ".md": "text/plain; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
    ".webp": "image/webp",
    ".avif": "image/avif",
}


def _ctype_for(path):
    return _CONTENT_TYPES.get(os.path.splitext(path)[1].lower(),
                              "application/octet-stream")


# ── VPS aggregation ────────────────────────────────────────────────────────
# When configured, VPS session ids are namespaced with this prefix so they can
# never collide with a local tmux id and so the router knows where to send a
# control call. The frontend treats the whole thing as an opaque id.
SID_VPS_PREFIX = "vps:"

# Bound once in main()/_run_selftest via _load_vps_config(). Empty base = the
# proxy is off and this behaves exactly like the pre-VPS local-only server.
VPS_BASE = ""     # e.g. "http://192.0.2.10:3333" (no trailing slash)
VPS_TOKEN = ""    # dashboard Bearer token
VPS_TIMEOUT = 6   # seconds for non-streaming calls; the box is one hop away


# Where the config lives, how it merges and what may write it is setup.py's
# business - including the per-user file the settings panel writes at runtime.
# The CLI flags and env vars still win over all of it.
_cli_vps = {"url": None, "token": None}


def _load_vps_config(cli_url=None, cli_token=None):
    """Resolve the VPS base url + token, most-specific source winning:
    CLI flags > env (MTS_VPS_URL / MTS_VPS_TOKEN) > the "vps" block in the
    config (see setup.load_config). A base url with no token (or vice versa)
    leaves the proxy off - both are required. Sets the module globals and
    returns (base, token).

    Called again whenever the settings panel saves, so a VPS can be connected or
    disconnected without restarting the app.
    """
    global VPS_BASE, VPS_TOKEN, VPS_PATH_MAP

    if cli_url is not None:
        _cli_vps["url"] = cli_url
    if cli_token is not None:
        _cli_vps["token"] = cli_token

    vps = setup.load_config().get("vps")
    vps = vps if isinstance(vps, dict) else {}

    base = (_cli_vps["url"] or os.environ.get("MTS_VPS_URL", "")
            or vps.get("base_url", "") or vps.get("url", ""))
    token = (_cli_vps["token"] or os.environ.get("MTS_VPS_TOKEN", "")
             or vps.get("token", ""))
    path_map = vps.get("path_map")

    VPS_BASE = (base or "").rstrip("/")
    VPS_TOKEN = token or ""
    VPS_PATH_MAP = dict(path_map) if isinstance(path_map, dict) else {}
    _box_cache.update(at=0.0, answer=None)     # another box, another version
    return VPS_BASE, VPS_TOKEN


def _vps_enabled():
    return bool(VPS_BASE and VPS_TOKEN)


_box_cache = {"at": 0.0, "answer": None}
_BOX_TTL = 300.0


def box_version():
    """What engine version the box says it runs, for Settings > About.

    Read-only GETs, cached for five minutes. The box may not report a version
    at all (its dashboard has no such endpoint today): that is "not reported",
    never a guess. A box that does not answer is "unknown"."""
    if not _vps_enabled():
        return {"ok": True, "configured": False}
    now = time.time()
    if _box_cache["answer"] and now - _box_cache["at"] < _BOX_TTL:
        return _box_cache["answer"]
    reached = False
    version = None
    for path in ("/api/version", "/api/terminal/health"):
        status, raw, fail = _vps_call("GET", path, timeout=4)
        if fail:
            continue
        reached = True              # it answered, maybe just not with a version
        if not 200 <= status < 300:
            continue
        data = _json_or_none(raw)
        if isinstance(data, dict):
            v = data.get("version") or data.get("engineVersion")
            # deploy-box.sh stamps `X.Y.Z+<short git sha>` (and `.dirty` after
            # an uncommitted deploy): the release, plus which build of it.
            core, plus, build = (v or "").partition("+") if isinstance(v, str) else ("", "", "")
            if updater.parse_version(core) and (
                    not plus or re.fullmatch(r"[0-9A-Za-z.-]{1,40}", build)):
                version = v.strip().lstrip("v")
                break
    if version:
        ans = {"ok": True, "configured": True, "state": "reported", "version": version}
    elif reached:
        ans = {"ok": True, "configured": True, "state": "not reported", "version": None}
    else:
        ans = {"ok": True, "configured": True, "state": "unknown", "version": None}
    _box_cache.update(at=now, answer=ans)
    return ans


def _names():
    """terminal_manager, for its name cleaning, imported if nothing has yet
    (the setup selftest drives /start before anything else loads it)."""
    return terminal_manager if terminal_manager is not None else _import_manager()


def _split_sid(sid):
    """('vps', real_id) for a namespaced sid, else ('local', sid)."""
    if sid and sid.startswith(SID_VPS_PREFIX):
        return "vps", sid[len(SID_VPS_PREFIX):]
    return "local", sid


def _vps_headers():
    # The User-Agent is not decoration. The box is reached through a Cloudflare
    # tunnel, and the tunnel answers 403 to urllib's default
    # "Python-urllib/3.x" - every call, sessions and plans alike, with a token
    # that is perfectly good. The app then shows the box as simply offline,
    # which is the one explanation that is not true. Any ordinary product token
    # passes, so send one.
    return {"Authorization": "Bearer " + VPS_TOKEN,
            "User-Agent": "Mattdaemon/1.0 (macOS)"}


# ── The hop to the box: kept-alive connections ────────────────────────────
# Every call to the box used to be a fresh urllib request, and urllib sends
# "Connection: close": a new TCP connection and a new TLS handshake through the
# Cloudflare tunnel for every keystroke, scroll and poll. Measured from this
# Mac that is 45 ms of TCP and 108 ms of TLS on top of the 88 ms the request
# itself takes on a warm connection (p50 238 ms against 88). So calls share a
# small pool of kept-alive HTTP(S) connections instead.
#
# The edge keeps the Mac's connection alive whatever the box does (the box's
# own server is HTTP/1.0 and closes each one, but that is the edge's business),
# so the saving is real on the tunnel even though the box never reuses a
# socket itself.
#
# Thread-safe: a connection is used by one call at a time, taken from the idle
# list and given back after its response has been read in full. A kept-alive
# connection the far end has quietly closed fails on first use; that one call
# is retried once on a fresh connection, which is what every HTTP client does,
# because the request cannot have been read. Anything else is the caller's to
# judge (see _vps_call).
import http.client  # noqa: E402
import socket  # noqa: E402
import select  # noqa: E402

_STALE_ERRORS = (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                 http.client.BadStatusLine, BrokenPipeError, ConnectionResetError,
                 ConnectionAbortedError)


class _ConnectFailed(Exception):
    """The connection (TCP or TLS) could not be made: nothing was sent."""


class _BoxPool:
    MAX_IDLE = 16         # bounded: room for a warm connection per session in a
                          # full Focus wall and pop-outs (about 12), no more
    IDLE_S = 45.0         # idle longer than this and the edge may have dropped it

    def __init__(self):
        self._lock = threading.Lock()
        self._idle = []   # [(key, conn, last used)], warmest last
        self.opened = 0
        self.reused = 0

    @staticmethod
    def _key(base):
        u = urlparse(base)
        scheme = (u.scheme or "http").lower()
        return (scheme, u.hostname or "", u.port or (443 if scheme == "https" else 80),
                (u.path or "").rstrip("/"))

    def clear(self):
        with self._lock:
            idle, self._idle = self._idle, []
        for _, conn, _ in idle:
            conn.close()

    def stats(self):
        with self._lock:
            return {"opened": self.opened, "reused": self.reused, "idle": len(self._idle)}

    def _take(self, key):
        now = time.time()
        drop = []
        conn = None
        with self._lock:
            while self._idle:
                k, c, used = self._idle.pop()
                if k == key and now - used < self.IDLE_S and c.sock is not None \
                        and not self._closed_by_peer(c):
                    conn = c
                    self.reused += 1
                    break
                drop.append(c)
        for c in drop:
            c.close()
        return conn

    @staticmethod
    def _closed_by_peer(conn):
        """An idle kept-alive connection the far end has closed: it is readable
        (EOF, or junk that no request asked for). Caught here, before a request
        is written to it, so it never has to be retried after the fact."""
        try:
            ready, _, _ = select.select([conn.sock], [], [], 0)
            return bool(ready)
        except (OSError, ValueError):
            return True

    def _new(self, key, timeout):
        scheme, host, port, _ = key
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        with self._lock:
            self.opened += 1
        return conn

    def give(self, key, conn):
        with self._lock:
            if len(self._idle) < self.MAX_IDLE:
                self._idle.append((key, conn, time.time()))
                return
        conn.close()

    def open(self, method, path, body=None, headers=None, timeout=6.0, fresh=False,
             idempotent=None):
        """Send a request; returns (key, conn, response) with the body unread.

        A reused connection that fails is tried once more on a fresh one only
        when that cannot do anything twice: the request never got written, or
        it is idempotent (a GET, or a call the box deduplicates). A POST whose
        request went out may have been acted on: its failure is the caller's."""
        if idempotent is None:
            idempotent = method == "GET"
        key = self._key(VPS_BASE)
        for attempt in (0, 1):
            conn = None if (fresh or attempt) else self._take(key)
            reused = conn is not None
            if conn is None:
                conn = self._new(key, timeout)
            if conn.sock is None:
                try:
                    conn.connect()
                except Exception as e:
                    conn.close()
                    raise _ConnectFailed(str(e) or e.__class__.__name__)
            sent = False
            try:
                conn.timeout = timeout
                conn.sock.settimeout(timeout)
                conn.request(method, key[3] + path, body=body, headers=headers or {})
                sent = True
                # Kept before getresponse(): an answer marked "will close" (any
                # HTTP/1.0 one, the box's own, or Connection: close, the edge's
                # for a stream) makes http.client close the connection, which
                # sets conn.sock to None while the response goes on reading
                # the same socket. A stream needs it to set its read timeout
                # and to be aborted (see _vps_open_stream / _BoxStream).
                conn.md_sock = conn.sock
                return key, conn, conn.getresponse()
            except _STALE_ERRORS:
                conn.close()
                if reused and (not sent or idempotent):
                    continue
                raise
            except Exception:
                conn.close()
                raise

    def request(self, method, path, body=None, headers=None, timeout=6.0, idempotent=None):
        """(status, body bytes). Raises on a transport failure."""
        key, conn, resp = self.open(method, path, body, headers, timeout,
                                    idempotent=idempotent)
        try:
            data = resp.read()
        except Exception:
            conn.close()
            raise
        if resp.will_close:
            conn.close()
        else:
            self.give(key, conn)
        return resp.status, data


_box_pool = _BoxPool()


def _vps_call(method, path, body=None, timeout=None, idempotent=None):
    """One request to the box. Returns (status, raw body, failure).

    failure is None when the box (or the edge in front of it) answered,
    "unreachable" when no connection could be made (refused, no route, a name
    that does not resolve, a failed handshake: nothing was sent), "timeout"
    when it did not answer in time and "lost" when the connection broke after
    the request went out - in those two the box may or may not have acted."""
    headers = dict(_vps_headers())
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        status, raw = _box_pool.request(method, path, data, headers,
                                        timeout or VPS_TIMEOUT, idempotent=idempotent)
        return status, raw, None
    except _ConnectFailed as e:
        return 0, str(e).encode(), "unreachable"
    except socket.timeout as e:
        return 0, str(e).encode(), "timeout"
    except Exception as e:
        return 0, (str(e) or e.__class__.__name__).encode(), "lost"


def _json_or_none(raw):
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


def _vps_get_bytes(path, timeout=None):
    """GET raw bytes from the box (not JSON). None on any failure."""
    status, raw, fail = _vps_call("GET", path, timeout=timeout)
    return raw if not fail and 200 <= status < 300 else None


def _vps_get(path):
    """GET json from the box. Returns the decoded dict, or None on any failure -
    the caller degrades to local-only rather than erroring the whole request."""
    status, raw, fail = _vps_call("GET", path)
    return _json_or_none(raw) if not fail and 200 <= status < 300 else None


def _vps_get_full(path, timeout=None):
    """(status, decoded dict or None) for a GET. Status 0 = no answer at all,
    so "the box said 404" and "the box is unreachable" stay apart."""
    status, raw, fail = _vps_call("GET", path, timeout=timeout)
    if fail:
        return 0, None
    res = _json_or_none(raw) if 200 <= status < 300 else None
    return status, res


def _vps_post(path, body, timeout=None):
    """POST json to the box, return the decoded dict (or an error dict)."""
    status, raw, fail = _vps_call("POST", path, body, timeout)
    if fail:
        return {"ok": False, "error": "vps unreachable: %s" % raw.decode("utf-8", "replace"),
                "failure": fail}
    if not 200 <= status < 300:
        return {"ok": False, "error": "vps http %s" % status, "status": status}
    res = _json_or_none(raw)
    return res if isinstance(res, dict) else {"ok": False, "error": "vps sent no JSON"}


def _vps_post_full(path, body, timeout=None):
    """POST to the box and keep the BODY even on a non-2xx.

    _vps_post throws the body away on an HTTPError, which is fine for calls whose
    failures are all alike. It is not fine for a worktree removal: the box
    answers 409 with {"dirty": true}, and that flag is the whole reason the
    client knows to ask again with force. Losing it turns a refusal you can
    recover from into a dead end that just says "vps http 409".
    """
    status, raw, fail = _vps_call("POST", path, body, timeout)
    if fail:
        return 0, {"ok": False, "error": "vps unreachable: %s" % raw.decode("utf-8", "replace")}
    res = _json_or_none(raw)
    if not isinstance(res, dict):
        res = {"ok": False, "error": "vps http %s" % status}
    return status, res


_vps_agents_cache = (0.0, frozenset())


def _vps_agent_names():
    """The agent names the box can start, e.g. an extra Claude account that is
    also signed in there (~/.claude-<id> on the box). Cached for a minute; a box
    that is down or too old to answer has just the two built-in agents."""
    global _vps_agents_cache
    ts, names = _vps_agents_cache
    if time.time() - ts < 60:
        return names
    names = frozenset(("claude", "codex"))
    if _vps_enabled():
        res = _vps_get("/api/terminal/agents")
        if res and isinstance(res.get("agents"), list):
            names = frozenset(a.get("name") for a in res["agents"]
                              if isinstance(a, dict) and a.get("name"))
    _vps_agents_cache = (time.time(), names)
    return names


# ── agent connections (Settings > Agents; see agentconn.py) ─────────────────
AGENT_MARK = "\u25C6 "        # the start of every agent session's name
_roster_lock = threading.Lock()
_roster_cache = {"at": 0.0, "data": None}
ROSTER_TTL = 10                 # only folds near-simultaneous asks into one --list
_roster_fetch = threading.Lock()  # one --list in flight at a time


def agent_connections():
    """The user's connections; someone who never built one gets Claude Code's
    own agents for their working folder."""
    conns = setup.load_config().get("agentConnections")
    if not isinstance(conns, list):
        return agentconn.default_connections(terminal_manager.START_DIR)
    out = []
    for c in conns:
        try:
            out.append(agentconn.normalise(c, taken={x["id"] for x in out}))
        except agentconn.ConnError:
            continue
    return out


def _conn_vps_folder(conn):
    if conn.get("vpsFolder"):
        return conn["vpsFolder"]
    if conn.get("folder"):
        return _map_path_to_vps(os.path.expanduser(conn["folder"]))
    return None


def _conn_hosts(conn):
    return ["local", "vps"] if conn["hosts"] == "both" else [conn["hosts"]]


def agent_roster(refresh=False):
    """Every enabled connection's agents, with what the page needs to draw a
    row: a key to open it by, the hosts it may run on and its session name."""
    with _roster_lock:
        if not refresh and _roster_cache["data"] and \
                time.time() - _roster_cache["at"] < ROSTER_TTL:
            return _roster_cache["data"]
    asked = time.time()
    with _roster_fetch:
        # Someone else fetched while we waited: their answer is fresh enough.
        with _roster_lock:
            if _roster_cache["data"] and _roster_cache["at"] >= asked:
                return _roster_cache["data"]
        return _agent_roster_fetch()


def _agent_roster_fetch():
    conns = [c for c in agent_connections() if c["enabled"]]
    results = [None] * len(conns)

    def run(i, c):
        results[i] = agentconn.discover(c)
    threads = [threading.Thread(target=run, args=(i, c), daemon=True)
               for i, c in enumerate(conns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(agentconn.COMMAND_TIMEOUT + 5)

    agents, info, seen_names = [], [], {}
    for c, res in zip(conns, results):
        found, err = res if res else ([], "did not answer in time")
        info.append({"id": c["id"], "name": c["name"], "kind": c["kind"],
                     "hosts": _conn_hosts(c), "count": len(found), "error": err,
                     "collab": bool(c.get("collab"))})
        for a in found:
            key = "%s/%s/%s" % (c["id"], a.get("group", ""), a["id"])
            agents.append({"key": key, "conn": c["id"], "connName": c["name"],
                           "id": a["id"], "name": a.get("name") or a["id"],
                           "group": a.get("group", ""), "color": a["color"],
                           "avatar": a["avatar"], "image": a.get("image", ""),
                           "displayName": a.get("displayName", "")[:40],
                           "description": a.get("description") or a.get("domain") or "",
                           "status": a.get("status", ""),
                           "attention": a.get("attention", 0),
                           "hosts": _conn_hosts(c), "_agent": a})
            seen_names[agents[-1]["name"]] = seen_names.get(agents[-1]["name"], 0) + 1
    for a in agents:
        # Two agents with one name (one per client, say) keep apart by group.
        a["session"] = AGENT_MARK + a["name"] + (
            " (%s)" % (a["group"] or a["connName"]) if seen_names[a["name"]] > 1 else "")
    data = {"ok": True, "connections": info, "agents": agents}
    with _roster_lock:
        _roster_cache.update(at=time.time(), data=data)
    return data


def _public_roster(data):
    return {"ok": data["ok"], "connections": data["connections"],
            "agents": [{k: v for k, v in a.items() if k != "_agent"} for a in data["agents"]]}


def _is_agent_sess(a, name):
    """True when the session called `name` is one of agent `a`'s: its own
    session name, or that name numbered ("<name> 2") - unless another agent
    of the roster is called exactly that."""
    if not collabrooms.agent_session_no(name, a["session"]):
        return False
    if name == a["session"]:
        return True
    return name not in _other_agent_sessions(a)


def _other_agent_sessions(a):
    """The session names of the roster's other agents (the cached roster)."""
    with _roster_lock:
        agents = (_roster_cache["data"] or {}).get("agents") or []
    return {x["session"] for x in agents if x.get("key") != a.get("key")}


def _agent_session_name(name, host, others=()):
    """The name for one more session of an agent on `host`: its own name when
    none runs there yet, else the name with the lowest free number after it
    ("<name> 2", "<name> 3", ...). Each is its own session, so several tasks
    run side by side and closing one leaves the others alone. `others` are
    names that stay free anyway (other agents' own session names)."""
    if host == "vps":
        rows = _vps_snapshot().get("sessions") or []
    else:
        rows = terminal_manager.list_sessions().get("sessions") or []
    taken = {str(r.get("name") or "") for r in rows} | set(others)
    if name not in taken:
        return name
    n = 2
    while "%s %d" % (name, n) in taken:
        n += 1
    return "%s %d" % (name, n)


def agent_open(key, host, env=None, brief=None):
    """Start the agent `key` as its own session on `host` ("local" or "vps"):
    a plain shell that cds into the connection's folder and runs its Start
    with line. The session is named AGENT_MARK + the agent's name, which is
    how the page keeps it on the agent's row and out of the session lists.

    `env` ({NAME: value}) is exported in front of the start (a room member
    gets MATTDAEMON_ROOM), and MATTDAEMON_SESSION=<the new session's sid>
    always: the session exists before the start is typed, so its id is known,
    and an agent's room tool records it so its nudges find this session.
    `brief`, when given, is written to a file on the
    machine the agent runs on - the same safe path as the handover brief: an
    O_EXCL 0600 file here, base64 typed with history off on the box - and its
    path goes over as MATTDAEMON_BRIEF. The text itself is never typed."""
    env = dict(env or {})
    if brief is not None:
        big = _brief_too_big(brief)
        if big:
            return big
    data = agent_roster()
    a = next((x for x in data["agents"] if x["key"] == key), None)
    if a is None:
        data = agent_roster(refresh=True)
        a = next((x for x in data["agents"] if x["key"] == key), None)
    if a is None:
        return {"ok": False, "error": "that agent is not in any connection any more"}
    if host not in a["hosts"]:
        return {"ok": False, "error": "this connection does not run on %s" % (
            "the VPS" if host == "vps" else "this Mac")}
    conn = next((c for c in agent_connections() if c["id"] == a["conn"]), None)
    if conn is None:
        return {"ok": False, "error": "the connection is gone"}
    try:
        name = _names().clean_name(a["session"])
    except _names().BadName as e:
        return {"ok": False, "error": str(e)}
    name = _agent_session_name(name, host, _other_agent_sessions(a) - {name})
    if host == "vps":
        if not _vps_enabled():
            return {"ok": False, "error": "no VPS configured"}
        folder = _conn_vps_folder(conn)
        if conn["kind"] != "url" and not folder:
            return {"ok": False, "error": "set the VPS folder for %s in Settings > Agents"
                    % conn["name"]}
        try:
            line = agentconn.launch_line(conn, a["_agent"], folder)
        except agentconn.ConnError as e:
            return {"ok": False, "error": str(e)}
        res = _vps_start(name, False, None)
        if not (res.get("ok") and res.get("session")):
            return res
        real = res["session"]["realid"]
        env["MATTDAEMON_SESSION"] = res["session"]["id"]
        if brief is not None:
            remote = "/tmp/mts-collab-brief-%s.md" % _new_nonce()
            put = _vps_input_wait(real, _type_file_script(remote, brief), timeout=30)
            if not (put and put.get("ok")):
                # Half typed, the base64 chunks (or the brief) may be there: our
                # own fresh shell, nothing started in it yet, so tidy up.
                _vps_input_wait(real, "\x03rm -f %s %s\r" % (
                    shlex.quote(remote + ".b64"), shlex.quote(remote)), timeout=10)
                return {"ok": False, "error": "started the session but could not write "
                        "the brief on the box", "session": res["session"]}
            env["MATTDAEMON_BRIEF"] = remote
            # The file script switched history off; the start turns it back on.
            # And the brief deletes itself once the agent has had time to read
            # it, whether or not it does (nohup: it outlives the shell).
            # (The reaper ends in "&", which separates it from what follows.)
            line = line.replace("clear; ", "clear; set -o history 2>/dev/null; %s " % (
                _brief_reaper(remote),), 1)
        line = agentconn.with_env(line, env)
        if brief is not None:
            typed = _vps_input_wait(real, line + "\r", timeout=30)
            ok = bool(typed and typed.get("ok"))
            why = "box did not take it"
        else:
            status, raw, fail = _vps_call("POST", "/api/terminal/input",
                                          {"sid": real, "data": line + "\r"}, timeout=15)
            ok = not fail and 200 <= status < 300
            why = "box %s" % (fail or status)
        if not ok:
            return {"ok": False, "error": "started the session but could not start the agent "
                    "(%s)" % why, "session": res["session"]}
        return res
    folder = os.path.expanduser(conn.get("folder") or "") or terminal_manager.START_DIR
    try:
        line = agentconn.launch_line(conn, a["_agent"], folder)
    except agentconn.ConnError as e:
        return {"ok": False, "error": str(e)}
    bpath = None
    if brief is not None:
        bpath = os.path.join(BRIEF_DIR, "mts-collab-brief-%s.md" % _new_nonce())
        try:
            fd = os.open(bpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(brief)
        except OSError as e:
            return {"ok": False, "error": "could not write the brief: %s" % e}
        env["MATTDAEMON_BRIEF"] = bpath
        _collab["briefs"].append((bpath, time.time()))
    try:
        agentconn.with_env(line, dict(env, MATTDAEMON_SESSION="x"))   # names checked first
    except agentconn.ConnError as e:
        if bpath:
            _drop_file(bpath)
        return {"ok": False, "error": str(e)}
    res = terminal_manager.start_session(
        name, cwd=folder if os.path.isdir(folder) else None)
    if not res.get("ok"):
        if bpath:
            _drop_file(bpath)
        return res
    env["MATTDAEMON_SESSION"] = res["session"]["id"]
    line = agentconn.with_env(line, env)
    sname = terminal_manager._sname(res["session"]["id"])
    terminal_manager._tmux("send-keys", "-t", sname, line, "Enter")
    res["session"]["host"] = "local"
    return res


def agent_connections_view():
    """The connections for Settings, tokens left out (only whether one is
    set), plus a ready-made connection the working folder offers."""
    conns = agent_connections()
    view = []
    for c in conns:
        v = {k: val for k, val in c.items() if k != "token"}
        if c["kind"] == "url":
            v["hasToken"] = bool(c.get("token"))
        v["vpsFolderShown"] = _conn_vps_folder(c) or ""
        view.append(v)
    recipe = agentconn.detect_recipe(terminal_manager.START_DIR)
    if recipe and any(c.get("folder") and os.path.realpath(os.path.expanduser(c["folder"]))
                      == os.path.realpath(os.path.expanduser(recipe["folder"]))
                      and c["kind"] == recipe["kind"] for c in conns):
        recipe = None
    return {"ok": True, "connections": view, "recipe": recipe,
            "custom": isinstance(setup.load_config().get("agentConnections"), list),
            "kinds": list(agentconn.KINDS)}


def save_agent_connections(items):
    """Store the list from Settings. A url connection whose token field came
    back empty keeps the token it had."""
    if not isinstance(items, list) or len(items) > 30:
        return {"ok": False, "error": "send a list of connections"}
    old = {c["id"]: c for c in agent_connections()}
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("kind") == "url" and not item.get("token"):
            prev = old.get(item.get("id"))
            if prev and prev.get("token"):
                item = dict(item, token=prev["token"])
        try:
            out.append(agentconn.normalise(item, taken={x["id"] for x in out}))
        except agentconn.ConnError as e:
            return {"ok": False, "error": "%s: %s" % (
                (item.get("name") if isinstance(item, dict) else None) or "connection", e)}
    setup.save_config({"agentConnections": out})
    with _roster_lock:
        _roster_cache.update(at=0.0, data=None)
    return dict(agent_connections_view(), ok=True)


def test_agent_connection(item):
    """Find a connection's agents without saving it, for the Test button."""
    if isinstance(item, dict) and item.get("kind") == "url" and not item.get("token"):
        prev = next((c for c in agent_connections() if c["id"] == item.get("id")), None)
        if prev and prev.get("token"):
            item = dict(item, token=prev["token"])
    try:
        conn = agentconn.normalise(item)
    except agentconn.ConnError as e:
        return {"ok": False, "error": str(e)}
    found, err = agentconn.discover(conn)
    if err:
        return {"ok": False, "error": err}
    sample = found[0] if found else None
    example = ""
    if sample is not None:
        try:
            example = agentconn.launch_line(conn, sample, "")[len("clear; "):]
        except agentconn.ConnError as e:
            return {"ok": False, "error": str(e), "count": len(found)}
    return {"ok": True, "count": len(found),
            "agents": [{"id": a["id"], "name": a.get("name"), "group": a.get("group", "")}
                       for a in found[:40]],
            "fields": sorted(sample.keys()) if sample else [],
            "example": example}


# ── Agent collaboration: collab rooms (see collabrooms.py) ──────────────────
# Agents of a connection with a "collab" block open rooms themselves, with
# their own room tool. Everything a room IS belongs to the user's own
# commands; this side watches the rooms (the status command is the only place
# they come from), nudges idle members with the one fixed line, and turns a
# member that has news but no session - or an ask for a partner - into a
# notice the operator opens.
_collab_lock = threading.Lock()
_collab = {"store": None, "status": {}, "backoff": {}, "threads": {}, "keeper": None,
           "auto": {}, "wanted": {}, "notices": {}, "enter": {}, "briefs": []}


def _collab_store():
    with _collab_lock:
        if _collab["store"] is None:
            path = os.path.join(os.path.dirname(setup.user_config_path()), "collab-rooms.json")
            _collab["store"] = collabrooms.RoomStore(path)
        return _collab["store"]


def collab_settings():
    """The agent collaboration and browser bridge settings, defaults filled."""
    cfg = setup.load_config()
    c = cfg.get("collab") if isinstance(cfg.get("collab"), dict) else {}
    try:
        bridge = collabrooms.normalise_bridge(cfg.get("browserBridge"))
    except ValueError:
        bridge = collabrooms.normalise_bridge({})
    return {"autoOpenPartners": c.get("autoOpenPartners") is True, "browserBridge": bridge}


def save_collab_settings(data):
    if not isinstance(data, dict):
        return {"ok": False, "error": "send the settings"}
    patch = {}
    if "autoOpenPartners" in data:
        patch["collab"] = {"autoOpenPartners": data.get("autoOpenPartners") is True}
    if "browserBridge" in data:
        try:
            patch["browserBridge"] = collabrooms.normalise_bridge(data.get("browserBridge"))
        except ValueError as e:
            return {"ok": False, "error": "browser bridge: %s" % e}
    setup.save_config(patch)
    return dict(collab_settings(), ok=True)


def _collab_conn(conn_id):
    """The enabled connection `conn_id`, when it has a collab block."""
    return next((c for c in agent_connections()
                 if c["id"] == conn_id and c["enabled"] and c.get("collab")), None)


def _collab_run(conn, key, values=None, timeout=collabrooms.STATUS_TIMEOUT):
    """Run the collab block's command `key` in the connection's folder on this
    Mac. The command line is the user's own, exactly as saved - no value is
    ever put into it. The values go to its stdin as one JSON object
    (agentconn.stdin_json); a command that takes none gets an empty stdin.
    The values are never logged. Its stdout, or ConnError with the last line
    it complained with."""
    cmd = conn["collab"][key]
    data = agentconn.stdin_json(key, values) if key in agentconn.STDIN_FIELDS else b""
    cwd = os.path.expanduser(conn.get("folder") or "")
    if not os.path.isdir(cwd):
        cwd = terminal_manager.START_DIR if terminal_manager else None
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, input=data,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise agentconn.ConnError("the command took longer than %ss" % timeout)
    except OSError as e:
        raise agentconn.ConnError("the command could not run: %s" % e)
    out = (p.stdout or b"")[:4_000_000].decode("utf-8", "replace")
    if p.returncode != 0:
        err = ((p.stderr or b"").decode("utf-8", "replace") or out).strip().splitlines()
        raise agentconn.ConnError("the command failed (exit %s)%s" % (
            p.returncode, ": " + err[-1][:200] if err else ""))
    return out


def _agent_client(a):
    """What "client" means for a roster agent: its own `client` field, else
    its group."""
    return str(a["_agent"].get("client") or a.get("group") or "")


def _find_roster_agent(conn_id, agent_id, client, refresh=True):
    """The roster agent `agent_id` of connection `conn_id`: the one of the
    room's client, else the only one with that id. Looked up again with a
    fresh roster (when `refresh`) before it is given up on."""
    for again in ((False, True) if refresh else (False,)):
        mine = [a for a in agent_roster(refresh=again)["agents"]
                if a["conn"] == conn_id and a["id"] == agent_id]
        hit = next((a for a in mine if client and _agent_client(a) == client), None)
        if hit is None and len(mine) == 1:
            hit = mine[0]
        if hit is not None:
            return hit
    return None


def collab_close(room, summary):
    """Close a room with the connection's closeCommand (the summary goes to
    it as JSON on stdin) and forget it here."""
    store = _collab_store()
    stored = store.get(room)
    if stored is None:
        return {"ok": False, "error": "no such room here"}
    summary = agentconn.clean_value("summary", summary)
    if not summary:
        return {"ok": False, "error": "write a short summary of what the conversation did"}
    conn = _collab_conn(stored["conn"])
    if conn is None or not conn["collab"].get("closeCommand"):
        return {"ok": False, "error": "this connection has no closeCommand (Settings > Agents)"}
    try:
        _collab_run(conn, "closeCommand", {"room": room, "summary": summary})
    except agentconn.ConnError as e:
        return {"ok": False, "error": "could not close the conversation: %s" % e}
    store.forget(room)
    _collab["threads"].pop(room, None)
    _collab["backoff"].pop(stored["conn"], None)      # look again soon
    if not store.open_ids():
        _sweep_briefs(everything=True)      # no room left: no partner still to start
    return {"ok": True, "closed": True}


def _status_room(stored, room):
    st = _collab["status"].get(stored["conn"]) or {}
    return (st.get("rooms") or {}).get(room)


def _wanted_all():
    return {sid: w for per in _collab["wanted"].values() for sid, w in per.items()}


def collab_view():
    """The open rooms the status commands report, with each member's unread
    count, the notices waiting for the operator (a member with news and no
    session, an ask for a partner), the box nudges the page is asked to
    check, and any status error."""
    store = _collab_store()
    out = []
    for rid, r in sorted(store.all().items(), key=lambda kv: kv[1].get("seen_at", 0)):
        if r.get("state") != "open":
            continue
        st = _collab["status"].get(r["conn"]) or {}
        sr = (st.get("rooms") or {}).get(rid) or {}
        members = [dict(m, host=collabrooms.HOST_OF_WHERE.get(m["where"]))
                   for m in sr.get("members", [])]
        out.append({"id": rid, "conn": r["conn"], "client": r.get("client", ""),
                    "goal": r.get("goal", ""), "card": r.get("card", ""),
                    "opened_by": r.get("opened_by", ""), "state": "open",
                    "members": members, "last_n": sr.get("last_n", 0),
                    "error": st.get("error", ""), "checked_at": st.get("at")})
    errors = {c: st["error"] for c, st in _collab["status"].items() if st.get("error")}
    rooms = store.all()

    def pending(n):
        if n["kind"] == "ask":
            return not store.is_handled(n["room"], n["n"])
        woken = (rooms.get(n["room"]) or {}).get("woken") or {}
        return woken.get(n["who"], 0) < n["n"]
    notices = [n for per in _collab["notices"].values() for n in per if pending(n)]
    return {"ok": True, "rooms": out, "notices": notices, "errors": errors,
            "settings": collab_settings(),
            "nudgeWanted": [{"sid": w["sid"], "n": w["n"]} for w in _wanted_all().values()],
            "nudgeLine": collabrooms.NUDGE_LINE}


def _read_room_raw(conn, room):
    c = conn["collab"]
    if c.get("readCommand"):
        return _collab_run(conn, "readCommand", {"room": room})
    path = agentconn.room_file(c, room)
    if not path:
        raise agentconn.ConnError("set readCommand or roomFile in the collab block")
    if c.get("roomFileHost") == "vps":
        status, data, fail = _vps_call("GET", "/api/terminal/file?path=" + urllib.request.quote(path))
        if status == 404 and not fail:
            return ""                     # not written yet: an empty thread
        if fail or not 200 <= status < 300:
            raise agentconn.ConnError("the room file is unreachable on the box (%s)" % (fail or status))
        text = (data or b"").decode("utf-8", "replace")
        # The box answers a missing file with a JSON error object, not lines.
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and "error" in obj and "n" not in obj:
                return ""
        except ValueError:
            pass
        return text
    try:
        with open(os.path.expanduser(path), encoding="utf-8", errors="replace") as fh:
            return fh.read(8_000_000)
    except FileNotFoundError:
        return ""
    except OSError as e:
        raise agentconn.ConnError("could not read the room file: %s" % e)


THREAD_STALE = 30.0          # re-read at most this often while no status says why
THREAD_BACKOFF_MAX = 120.0


def _thread_fresh(stored, conn, room):
    """The room's cached thread, read again only when worth it:

      - the last good status run gave a last_n the cache does not have, or
      - no status says anything (box down, status backing off, not run yet)
        and the cache is older than THREAD_STALE.

    A failed read (or one that finds nothing) is cached too, and a room whose
    reads keep failing waits 8, 16, ... up to THREAD_BACKOFF_MAX seconds
    before the next one, however often room panes ask. One read per room at a
    time; a second asker gets the cache."""
    now = time.time()
    st = _collab["status"].get(stored["conn"]) or {}
    sr = (st.get("rooms") or {}).get(room) if not st.get("error") else None
    last_n = sr.get("last_n") if sr else None
    with _collab_lock:
        have = _collab["threads"].setdefault(room, {"msgs": None, "last_n": None, "at": 0.0,
                                                    "fails": 0, "next_at": 0.0, "error": "",
                                                    "busy": False})
        good = have["msgs"] is not None
        if good and last_n is not None and have["last_n"] == last_n:
            want = False
        elif good and last_n is None and now - have["at"] < THREAD_STALE:
            want = False
        else:
            want = now >= have["next_at"]
        if not want or have["busy"]:
            return dict(have)
        have["busy"] = True
    try:
        msgs = agentconn.parse_thread(_read_room_raw(conn, room))
        err = ""
    except agentconn.ConnError as e:
        msgs, err = None, str(e)
    with _collab_lock:
        have["busy"] = False
        have["at"] = time.time()
        if msgs is None:
            have["fails"] += 1
            have["error"] = err
            have["next_at"] = have["at"] + min(THREAD_BACKOFF_MAX, 4.0 * 2 ** have["fails"])
        else:
            have.update(msgs=msgs, last_n=last_n, fails=0, error="", next_at=0.0)
        return dict(have)


def collab_thread(room, after=0):
    """The room's messages after number `after`. Read again only when the
    last status run says the room has moved on (or nothing is known yet), so
    a room pane polling it costs nothing while the room is quiet."""
    stored = _collab_store().get(room)
    if stored is None:
        return {"ok": False, "error": "no such room here"}
    conn = _collab_conn(stored["conn"])
    if conn is None:
        return {"ok": False, "error": "the connection is gone or has no collab block"}
    have = _thread_fresh(stored, conn, room)
    if have.get("msgs") is None:
        return {"ok": False, "error": have.get("error") or "the room could not be read"}
    try:
        after = int(after)
    except (TypeError, ValueError):
        after = 0
    handled = set(stored.get("handled", []))
    msgs = [dict(m, handled=m["n"] in handled) if m["kind"] == "ask-partner" else m
            for m in have["msgs"] if m["n"] > after]
    return {"ok": True, "room": room, "messages": msgs, "error": have.get("error", "")}


def _find_ask(stored, room, n):
    sr = _status_room(stored, room) or {}
    ask = next((a for a in sr.get("asks", []) if a["n"] == n), None)
    if ask is None:      # not in the last status: the thread may have it
        have = _collab["threads"].get(room) or {}
        m = next((m for m in have.get("msgs") or [] if m["n"] == n and m.get("ask")), None)
        if m:
            ask = dict(m["ask"], n=n, **{"from": m["from"]})
    return ask


def collab_ask_open(room, n):
    """Start the partner a member asked for, on the host it asked for, in the
    room, with the ask's brief as MATTDAEMON_BRIEF. Once per ask: a second
    click (or the poller) finds it handled."""
    store = _collab_store()
    stored = store.get(room)
    if stored is None or stored.get("state") != "open":
        return {"ok": False, "error": "that room is not open here"}
    try:
        n = int(n)
    except (TypeError, ValueError):
        return {"ok": False, "error": "which ask?"}
    ask = _find_ask(stored, room, n)
    if ask is None:
        return {"ok": False, "error": "that ask is not pending"}
    if not store.claim_ask(room, n):
        return {"ok": False, "error": "that ask was already opened", "handled": True}
    a = _find_roster_agent(stored["conn"], ask["agent"], stored.get("client"))
    host = collabrooms.HOST_OF_WHERE.get(ask["on"])
    if a is None:
        store.unclaim_ask(room, n)
        return {"ok": False, "error": "%s is not one of this connection's agents" % ask["agent"]}
    res = agent_open(a["key"], host, env={"MATTDAEMON_ROOM": room},
                     brief=ask.get("brief") or None)
    if not (res.get("ok") and res.get("session")):
        # A session that was started but could not be set up stays the ask's
        # one session (the operator can see it and fix it there): the ask stays
        # handled, so no retry ever starts a second one. Only a launch that
        # started nothing gives the ask back.
        if res.get("session"):
            if host == "vps":
                _vps_snap_add([res["session"]])
        else:
            store.unclaim_ask(room, n)
        return res
    if host == "vps":
        _vps_snap_add([res["session"]])
    return res


def _running_sessions(sessions=None):
    """{sid: {"host", "tmux", "name"}} for every running session, here and on
    the box. A Mac session's tmux name is the engine's own; a box session's
    is not needed (tmux:web-<id> maps to vps:<id> without it)."""
    rows = sessions if sessions is not None else _merged_sessions().get("sessions", [])
    out = {}
    for r in rows:
        sid = str(r.get("id") or "")
        if not sid:
            continue
        host = "vps" if sid.startswith(SID_VPS_PREFIX) else "local"
        out[sid] = {"host": host, "name": str(r.get("name") or ""),
                    "tmux": terminal_manager._sname(sid) if host == "local" and terminal_manager
                    else None}
    return out


def _agent_running(conn_id, client, agent_id, host, running):
    """The running sessions of a room member's agent on `host`: sessions named
    as the agent's row names them (AGENT_MARK + its name)."""
    a = _find_roster_agent(conn_id, agent_id, client, refresh=False)
    if a is None:
        return []
    return [sid for sid, r in running.items()
            if (host is None or r["host"] == host) and _is_agent_sess(a, r["name"])]


def _member_resolver(conn_id, client, running):
    def resolve(m):
        host = collabrooms.HOST_OF_WHERE.get(m.get("where"))
        a = _find_roster_agent(conn_id, m["agent"], client, refresh=False)
        return collabrooms.resolve_session(
            m, running, _agent_running(conn_id, client, m["agent"], host, running),
            agent_name=a["session"] if a else None)
    return resolve


def _default_host(a):
    """Where an agent whose machine is not known yet starts: the box when it
    may run there and the box is online, else this Mac."""
    if a is None:
        return None
    if "vps" in a["hosts"] and _vps_enabled() and _vps_snapshot()["online"]:
        return "vps"
    return "local" if "local" in a["hosts"] else a["hosts"][0]


def collab_wake(room, agent, where, host=None):
    """Start a room member that has news but no session, on its machine, in
    the room (MATTDAEMON_ROOM). An invited member whose machine is not known
    yet (where null) starts on `host`, the operator's pick, else on the box
    when it can run there and the box is online, else here. Once per batch
    of messages: a second click, or the poller, finds it handled. Refused
    when the member has a session after all (it is nudged instead)."""
    store = _collab_store()
    stored = store.get(room)
    if stored is None or stored.get("state") != "open":
        return {"ok": False, "error": "that conversation is not open"}
    sr = _status_room(stored, room) or {}
    where = where if where in collabrooms.HOST_OF_WHERE else None
    m = next((x for x in sr.get("members", [])
              if x["agent"] == str(agent or "") and x["where"] == where), None)
    if m is None:
        return {"ok": False, "error": "that agent is not in the conversation"}
    who = collabrooms.member_who(m)
    _, how = _member_resolver(stored["conn"], stored.get("client"), _running_sessions())(m)
    if how != "none":
        return {"ok": False, "error": "%s is already running" % m["agent"], "running": True}
    a = _find_roster_agent(stored["conn"], m["agent"], stored.get("client"))
    if a is None:
        return {"ok": False, "error": "%s is not one of this connection's agents" % m["agent"]}
    if m["where"]:
        host = collabrooms.HOST_OF_WHERE[m["where"]]
    elif host not in ("local", "vps"):
        host = _default_host(a)
    n = sr.get("last_n") or 0
    before = (stored.get("woken") or {}).get(who, 0)
    if not store.claim_wake(room, who, n):
        return {"ok": False, "error": "it was already opened", "handled": True}
    res = agent_open(a["key"], host, env={"MATTDAEMON_ROOM": room})
    if res.get("session") and host == "vps":
        _vps_snap_add([res["session"]])
    if not res.get("session"):
        store.unclaim_wake(room, who, before)
    return res


AUTO_OPEN_TRIES = 3


def _auto_open(key, fn=None, now=None):
    """Open a notice by itself (the opt-in setting): an ask (key (room, n))
    or a member with news and no session (key ("wake", room, who, n), `fn`
    starts it). A launch that keeps failing waits 30, 60 s between tries and
    is given up after AUTO_OPEN_TRIES; the notice with Open stays for the
    operator. Neither path ever starts a second session for one notice."""
    now = time.time() if now is None else now
    t = _collab["auto"].setdefault(key, {"tries": 0, "next_at": 0.0})
    if t["tries"] >= AUTO_OPEN_TRIES or now < t["next_at"]:
        return None
    t["tries"] += 1
    res = fn() if fn is not None else collab_ask_open(key[0], key[1])
    if not res.get("ok"):
        t["next_at"] = now + 30.0 * 2 ** (t["tries"] - 1)
    return res


def collab_ask_dismiss(room, n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return {"ok": False, "error": "which ask?"}
    _collab_store().claim_ask(room, n)
    return {"ok": True}


def _collab_type(sid, text, enter=True):
    """Type `text` into a session, then - after _SUBMIT_DELAY, as its own
    keystroke, because Claude takes a burst as a paste - Enter.

    Returns "sent" (line and Enter), "typed" (the line only) or "" (nothing
    landed). On this Mac the pane is read again just before the Enter: unless
    the input box holds exactly `text` - the operator typed into it meanwhile,
    say - the Enter is not sent, so their draft is never submitted. A box
    session (enter=False) gets the line only; the page that draws it checks
    the box the same way and asks for the Enter (collab_nudge_enter)."""
    host, real = _split_sid(sid)
    if host == "vps":
        r = _vps_input_wait(sid, text, timeout=15)
        if not (r and r.get("ok")):
            return ""
        if not enter:
            return "typed"
        time.sleep(_SUBMIT_DELAY)
        r = _vps_input_wait(sid, "\r", timeout=15)
        return "sent" if r and r.get("ok") else "typed"
    sname = terminal_manager._sname(real)
    r = terminal_manager._tmux("send-keys", "-t", sname, "-l", text)
    if r.returncode != 0:
        return ""
    time.sleep(_SUBMIT_DELAY)
    now = _local_prompt_text(real)
    if not collabrooms.is_nudge_only(now, text):
        # The operator typed meanwhile, so no Enter. When our line is still
        # the last thing in the box, take exactly it back out (backspaces as
        # many as its characters) and let the batch be tried again later;
        # when they typed after it, the box is theirs and is left alone.
        if collabrooms.ends_with_nudge(now, text):
            terminal_manager._tmux("send-keys", "-t", sname, *(["BSpace"] * len(text)))
            return ""
        return "typed"
    ok = terminal_manager._tmux("send-keys", "-t", sname, "Enter").returncode == 0
    return "sent" if ok else "typed"


BRIEF_KEEP = 600        # seconds a partner's brief file lives: read at start, then gone


def _brief_reaper(path):
    """Shell text (ours, typed before the agent starts) that deletes `path`
    BRIEF_KEEP seconds from now, in the background, surviving the shell."""
    return ("nohup sh -c 'sleep %d; rm -f \"$1\"' sh %s >/dev/null 2>&1 &"
            % (BRIEF_KEEP, shlex.quote(path)))


def _sweep_briefs(now=None, everything=False):
    """Delete this Mac's partner briefs once BRIEF_KEEP has passed (all of
    them with `everything`), plus any left in BRIEF_DIR by an earlier run:
    only our own regular files named mts-collab-brief-*.md, never a link."""
    now = time.time() if now is None else now
    keep = []
    for path, at in _collab["briefs"]:
        if everything or now - at >= BRIEF_KEEP:
            _drop_file(path)
        else:
            keep.append((path, at))
    _collab["briefs"][:] = keep
    mine = {p for p, _ in keep}
    try:
        names = os.listdir(BRIEF_DIR)
    except OSError:
        return
    for name in names:
        if not (name.startswith("mts-collab-brief-") and name.endswith(".md")):
            continue
        path = os.path.join(BRIEF_DIR, name)
        if path in mine:
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        import stat as _stat
        if _stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() \
                and (everything or now - st.st_mtime >= BRIEF_KEEP):
            _drop_file(path)


def _local_prompt_text(sid):
    """What is typed in this Mac's session `sid`'s Claude input box, or None
    (no input box on screen, or the pane cannot be read)."""
    tm = terminal_manager
    sname = tm._sname(sid)
    plain = tm._tmux("capture-pane", "-p", "-t", sname)
    ansi = tm._tmux("capture-pane", "-p", "-e", "-t", sname)
    if plain.returncode != 0 or ansi.returncode != 0:
        return None
    return collabrooms.prompt_text(plain.stdout or "", ansi.stdout or "",
                                   tm._unpadded_lines, tm._input_box)


def _local_prompt_empty(sid):
    """True only when this Mac's session `sid` shows Claude's input box with
    nothing typed in it (a dim placeholder hint counts as empty). A draft of
    the operator's would be submitted by the nudge's Enter, so anything else -
    text in the box, no input box on screen, a pane that cannot be read - is
    False, and the member is nudged on a later poll."""
    return _local_prompt_text(sid) == ""


def collab_nudge(sid, n):
    """The page saw box member `sid`'s input box empty: nudge it, if the
    poller still wants that (same batch, still idle)."""
    w = _wanted_all().get(str(sid or ""))
    try:
        n = int(n)
    except (TypeError, ValueError):
        return {"ok": False, "error": "which batch?"}
    if not w or w["n"] != n:
        return {"ok": False, "error": "no nudge is due for that session"}
    if _merged_states().get("states", {}).get(w["sid"]) != "idle":
        return {"ok": False, "error": "the session is not idle any more"}
    store = _collab_store()
    stored = store.get(w["room"])
    if not stored or (stored.get("nudged") or {}).get(w["who"], 0) >= n:
        return {"ok": False, "error": "already nudged"}
    for per in _collab["wanted"].values():
        per.pop(w["sid"], None)
    line = w.get("line") or collabrooms.NUDGE_LINE
    if not _collab_type(w["sid"], line, enter=False):
        return {"ok": False, "error": "could not type into the session"}
    before = (stored.get("nudged") or {}).get(w["who"], 0)
    store.mark_nudged(w["room"], w["who"], n)
    _collab["enter"][w["sid"]] = {"n": n, "at": time.time(), "room": w["room"],
                                  "who": w["who"], "before": before, "line": line}
    # The page reads the box again against exactly this line before the Enter.
    return {"ok": True, "typed": True, "line": line}


NUDGE_ENTER_WINDOW = 20.0


def collab_nudge_undo(sid, n):
    """The page found the operator typed into the box member's input box
    before our line went in, and the line is still the last thing there:
    take exactly it back out (one backspace per character) and mark the
    batch not nudged, so it is tried again once the box is empty."""
    sid = str(sid or "")
    try:
        n = int(n)
    except (TypeError, ValueError):
        return {"ok": False, "error": "which batch?"}
    e = _collab["enter"].get(sid)
    if not e or e["n"] != n:
        return {"ok": False, "error": "no nudge to take back for that session"}
    _collab["enter"].pop(sid, None)
    if time.time() - e["at"] > NUDGE_ENTER_WINDOW:
        return {"ok": False, "error": "too late to take it back"}
    r = _vps_input_wait(sid, "\x7f" * len(e.get("line") or collabrooms.NUDGE_LINE), timeout=15)
    if not (r and r.get("ok")):
        return {"ok": False, "error": "could not reach the session"}
    _collab_store().mark_nudged(e["room"], e["who"], e["before"])
    return {"ok": True}


def collab_nudge_enter(sid, n):
    """The page read the box member's input box again after the nudge line
    went in, and it holds that line and nothing else: send the Enter. Once,
    and only within NUDGE_ENTER_WINDOW of the typing."""
    sid = str(sid or "")
    try:
        n = int(n)
    except (TypeError, ValueError):
        return {"ok": False, "error": "which batch?"}
    e = _collab["enter"].get(sid)
    if not e or e["n"] != n:
        return {"ok": False, "error": "no Enter is due for that session"}
    _collab["enter"].pop(sid, None)
    if time.time() - e["at"] > NUDGE_ENTER_WINDOW:
        return {"ok": False, "error": "too late for that Enter"}
    r = _vps_input_wait(sid, "\r", timeout=15)
    return {"ok": bool(r and r.get("ok"))}


def _last_sender(stored, conn, room, who):
    """Who last wrote in the room other than `who` ("" when the thread
    cannot be read): the notice says "<From> wrote to <Agent>"."""
    try:
        have = _thread_fresh(stored, conn, room)
    except Exception:
        return ""
    for m in reversed(have.get("msgs") or []):
        if m.get("kind") in ("say", "ask-partner") and m.get("from") and m["from"] != who \
                and m["from"] != "system":
            return m["from"]
    return ""


def collab_poll_once(states=None, cmds=None, sessions=None):
    """One look at every connection with a collab block: run its status
    command (one at a time, paced by its Backoff: every STATUS_EVERY s while
    it has an open room, STATUS_IDLE_EVERY s while it has none), take the
    rooms it reports as the rooms there are, nudge idle members with unread
    messages, and raise notices for members with news and no session and for
    asks for a partner. `states`, `cmds` and `sessions` are the tests'."""
    store = _collab_store()
    conns = [c for c in agent_connections() if c["enabled"] and c.get("collab")]
    ids = {c["id"] for c in conns}
    for cid in {r.get("conn") for r in store.all().values()} - ids:
        store.forget_conn(cid)                 # its collab block is gone
        _collab["wanted"].pop(cid, None)
        _collab["notices"].pop(cid, None)
        _collab["status"].pop(cid, None)
    auto = None
    running = None
    for conn in conns:
        conn_id = conn["id"]
        bo = _collab["backoff"].setdefault(conn_id, collabrooms.Backoff())
        if not bo.start():
            continue
        ok = False
        try:
            found = agentconn.parse_status(_collab_run(conn, "statusCommand"))
            ok = True
        except agentconn.ConnError as e:
            prev = _collab["status"].get(conn_id) or {}
            _collab["status"][conn_id] = dict(prev, error=str(e), at=time.time())
        finally:
            bo.done(ok)
        if not ok:
            continue
        open_ids = store.sync(conn_id, found)
        _collab["status"][conn_id] = {"rooms": {r["id"]: r for r in found},
                                      "error": "", "at": time.time()}
        if not open_ids:
            bo.next_at = time.time() + collabrooms.STATUS_IDLE_EVERY
            _collab["wanted"][conn_id] = {}
            _collab["notices"][conn_id] = []
            continue
        if running is None:
            running = _running_sessions(sessions)
        if states is None:
            states = _merged_states().get("states", {})
        if cmds is None:
            cmds = {sid: str(r.get("cmd") or "") for sid, r in (
                (x.get("id"), x) for x in (sessions if sessions is not None
                                           else _merged_sessions().get("sessions", [])))}
        if auto is None:
            auto = collab_settings()["autoOpenPartners"]
        wanted, notices = {}, []
        for rid in open_ids:
            sr = _collab["status"][conn_id]["rooms"][rid]
            stored = store.get(rid)
            resolve = _member_resolver(conn_id, stored.get("client"), running)
            nudges, wakes = collabrooms.plan_room(stored, sr, resolve, states, cmds)
            for sid, who, n in nudges:
                # Named after the latest sender, so the agent answers them.
                line = collabrooms.nudge_line(_last_sender(stored, conn, rid, who))
                if sid.startswith(SID_VPS_PREFIX):
                    # The engine cannot read a box pane; the page can, and it
                    # keeps one (hidden when it is not on screen) for every box
                    # member a nudge is due for. It checks the prompt is empty
                    # and asks for the nudge.
                    wanted[sid] = {"sid": sid, "room": rid, "who": who, "n": n, "line": line}
                elif _local_prompt_empty(sid):
                    # Typed at all, the batch is done: the line is never typed twice.
                    if _collab_type(sid, line):
                        store.mark_nudged(rid, who, n)
            for m, who, n in wakes:
                host = collabrooms.HOST_OF_WHERE.get(m["where"])
                if host is None:          # invited, machine not known: the operator picks
                    ra = _find_roster_agent(conn_id, m["agent"], stored.get("client"), refresh=False)
                    hosts, host = (ra["hosts"], _default_host(ra)) if ra else ([], None)
                else:
                    hosts = [host]
                notices.append({"kind": "wake", "key": "wake:%s:%s:%d" % (rid, who, n),
                                "room": rid, "conn": conn_id, "goal": sr.get("goal", ""),
                                "agent": m["agent"], "where": m["where"], "who": who,
                                "host": host, "hosts": hosts, "n": n,
                                "unread": m["unread"],
                                "from": _last_sender(stored, conn, rid, who)})
                if auto:
                    _auto_open(("wake", rid, who, n),
                               lambda r=rid, a=m["agent"], w=m["where"]: collab_wake(r, a, w))
            for a in sr.get("asks", []):
                if store.is_handled(rid, a["n"]):
                    continue
                notices.append({"kind": "ask", "key": "ask:%s:%d" % (rid, a["n"]),
                                "room": rid, "conn": conn_id, "goal": sr.get("goal", ""),
                                "agent": a["agent"], "where": a["on"],
                                "host": collabrooms.HOST_OF_WHERE[a["on"]], "n": a["n"],
                                "from": a["from"], "brief": a["brief"]})
                if auto:
                    _auto_open((rid, a["n"]))
        _collab["wanted"][conn_id] = wanted
        _collab["notices"][conn_id] = notices


def _bridge_log_dir():
    """The app's own log folder for the bridge's output: <log dir>/Mattdaemon,
    made 0700, and refused when it is a symlink or not ours."""
    d = os.path.join(_log_dir(), "Mattdaemon")
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    import stat as _stat
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError("the log folder %s is not a folder of ours" % d)
    if st.st_mode & 0o077:
        os.chmod(d, 0o700)
    return d


def _open_bridge_log():
    """An fd appending to browser-bridge.log, never through a symlink."""
    path = os.path.join(_bridge_log_dir(), "browser-bridge.log")
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)


def _bridge_start(cmd):
    """Start the browser bridge's command, detached from this process."""
    old = _collab.get("bridge_proc")
    if old is not None:
        old.poll()                     # reap one that died
    fd = _open_bridge_log()
    try:
        _collab["bridge_proc"] = subprocess.Popen(
            cmd, shell=True, cwd=os.path.expanduser("~"), stdin=subprocess.DEVNULL,
            stdout=fd, stderr=fd, start_new_session=True)
    finally:
        os.close(fd)


def _bridge_keeper():
    with _collab_lock:
        if _collab["keeper"] is None:
            _collab["keeper"] = collabrooms.BridgeKeeper(
                lambda: collab_settings()["browserBridge"], start=_bridge_start)
        return _collab["keeper"]


def bridge_view():
    k = _bridge_keeper()
    s = collab_settings()["browserBridge"]
    if s["show"] or s["keepRunning"]:
        if k.state.get("checked_at") is None:
            k.tick()
    return dict(k.view(), ok=True)


def _start_collab_poller():
    def loop():
        n = 0
        while True:
            try:
                collab_poll_once()
            except Exception:
                pass          # one bad answer must not end the watching
            if n % 30 == 0:
                try:
                    _sweep_briefs()
                except Exception:
                    pass
            try:
                s = collab_settings()["browserBridge"]
                if n % 5 == 0 and (s["show"] or s["keepRunning"]):
                    _bridge_keeper().tick()
            except Exception:
                pass
            n += 1
            time.sleep(1.0)
    threading.Thread(target=loop, daemon=True, name="collab-poller").start()


def _vps_start(name=None, autostart=False, agent=None):
    """Start a session on the box and namespace the id it returns, so the
    frontend switches straight to the new vps: pane.

    `agent` goes over as-is: the box runs the same registry this side does, and
    it answers for a name it does not know rather than starting the wrong agent.
    """
    # Cleaned here too: the box may be one without the cleaning of its own.
    try:
        name = _names().clean_name(name)
    except _names().BadName as e:
        return {"ok": False, "error": str(e)}
    res = _vps_post("/api/terminal/start",
                    {"name": name, "autostart": autostart, "agent": agent})
    if res and res.get("ok") and res.get("session"):
        sess = res["session"]
        sess["realid"] = sess.get("id", "")
        sess["id"] = SID_VPS_PREFIX + sess.get("id", "")
        sess["host"] = "vps"
    return res


class _BoxStream:
    """A box SSE response being read: iterate it for lines, close() when done.

    abort() may be called from ANOTHER thread to unblock one stuck reading it:
    it shuts the socket down, so the blocked read returns at once instead of
    waiting out its 45 s timeout. That is how a relay thread lets go the moment
    the window it was feeding has gone."""

    def __init__(self, conn, resp, sock=None):
        self.conn = conn
        self.resp = resp
        # The socket the response reads. NOT conn.sock: http.client sets that
        # to None as soon as an answer is marked "will close", which a stream
        # through the edge (Connection: close) or straight from the box
        # (HTTP/1.0) always is - and abort() used to find None and do nothing.
        self.sock = sock if sock is not None else conn.sock
        self.aborted = False

    def __iter__(self):
        return iter(self.resp)

    def abort(self):
        self.aborted = True
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        try:
            self.resp.close()
        except Exception:
            pass
        self.conn.close()


# A box stream's read timeout. The box pings every 15 s (BOX_PING_S), so this
# is three missed pings: never reached on a healthy idle stream, short enough
# that a dead one (a Mac that slept) is let go and re-opened promptly.
BOX_PING_S = 15.0
STREAM_READ_S = 45.0


def _vps_open_stream(real_id):
    """Open the box's SSE stream for a session; returns a _BoxStream (the
    caller pumps it) or None.

    The read timeout is the only thing that unblocks this socket when the box
    becomes unreachable without closing the connection - which is exactly what a
    Mac waking from sleep leaves behind, since the TCP connection it slept on is
    gone but nobody told either end. The box pings every 15s, so 45s is three
    missed pings: long enough never to fire on a healthy idle stream, short
    enough that the relay dies and the frontend reconnects promptly. It used to
    be 120s, which left a woken Mac staring at a frozen terminal for two
    minutes.

    It takes a warm connection from the pool when there is one (no new TLS
    handshake for a reopen) and never gives it back: a stream ends its
    connection. Connecting gets VPS_TIMEOUT, not the 45 s.

    An empty id is refused here: the box answers a stream with no sid by
    STARTING a session, and a reconnect loop would start one per retry."""
    if not real_id:
        return None
    try:
        _, conn, resp = _box_pool.open(
            "GET", "/api/terminal/stream?sid=" + urllib.request.quote(real_id),
            headers=_vps_headers(), timeout=VPS_TIMEOUT)
    except Exception:
        return None
    if resp.status != 200:
        conn.close()
        return None
    # On the socket the response really reads (see _BoxPool.open): conn.sock
    # is None by now for every stream answer marked "will close", and with the
    # 45 s skipped the stream kept the 6 s request timeout. The box pings
    # every 15 s, so every idle vps: pane timed out, re-attached and replayed
    # its whole screen about every 6.5 s.
    sock = getattr(conn, "md_sock", None) or conn.sock
    if sock is not None:
        sock.settimeout(STREAM_READ_S)
    _box_reconnected()
    return _BoxStream(conn, resp, sock)


# How long a vps: pane keeps trying to reach the box before it gives up and says
# so. Three quarters of the box's own stream read timeout is not the unit here:
# what matters is surviving a restart (seconds) and a short network sulk without
# surviving a box that is simply gone.
_RELAY_PATIENCE = 90.0


# Output older than this when it is about to be sent means the window reading
# the stream has fallen behind (paused by macOS, mostly), so the stream is
# reset to the present instead of delivering a backlog. See _stream_multi.
STALE_OUTPUT_S = 2.5


def _session_event_source(sid, stop=None, hold=None):
    """One session's events as dicts, wherever the shell actually lives.

    A local session comes straight from terminal_manager. A vps: one is relayed
    from the box, whose stream is already events of this same shape - we only
    have to parse its SSE lines back into events so the merged stream can tag
    and interleave them. The box's own `session` event carries a box-local id
    that would be wrong here, so it is dropped: the caller knows which sid it
    asked for.

    `stop` (an Event) ends a vps: relay between attempts and `hold` (a dict)
    is told the upstream being read, as hold["up"], so the merged stream can
    abort() it when its window goes: neither a reconnect loop nor a blocked
    read then outlives the client.
    """
    host, real = _split_sid(sid)
    if host != "vps":
        yield from terminal_manager.iter_session_events(sid)
        return

    if not _vps_enabled():
        yield {"type": "error", "error": "vps not configured"}
        return
    if not real:
        yield {"type": "error", "error": "no session id"}
        return

    # The relay reconnects itself, the way the local path re-attaches a dead
    # view. Anything that ends the box's stream - it restarts (several times a
    # day, since that is how it is deployed), the Mac sleeps, the network blips -
    # used to end this generator, and with it the pane. In a wall of four that is
    # invisible: the other three keep the merged response open, and the browser
    # only ever reconnects when the whole response ends, so the dead pane sat
    # there showing the last thing it drew - most often tmux's own "[terminated]"
    # from the client the box killed on its way down. Reconnecting instead gets
    # the pane a fresh attach, and the box replays the screen on every attach, so
    # it repaints rather than resuming mid-sentence.
    #
    # The patience is measured from the last event that actually arrived, not
    # from the start: a box that is answering keeps its pane for as long as it
    # keeps answering, and one that has genuinely gone releases it.
    if not real:
        yield {"type": "error", "error": "no such session"}
        return
    stop = stop or threading.Event()
    hold = hold if hold is not None else {}
    deadline = time.time() + _RELAY_PATIENCE
    delay = 0.5
    while not stop.is_set():
        upstream = _vps_open_stream(real)
        if upstream is not None:
            hold["up"] = upstream
            if stop.is_set():
                upstream.close()
                return
            delay = 0.5
            try:
                for raw in upstream:  # HTTPResponse yields one SSE line at a time
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data: "):
                        continue
                    try:
                        event = json.loads(line[6:])
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind == "session":
                        continue
                    _vps_track(sid, event)
                    if kind == "exit":
                        _vps_forget(sid)
                    yield event
                    if kind == "exit":
                        return   # the shell is gone; there is nothing to re-open
                    deadline = time.time() + _RELAY_PATIENCE
            except Exception:
                pass  # a dead relay is a dropped connection, not a dead app
            finally:
                hold.pop("up", None)
                upstream.close()
        if stop.is_set():
            return
        if time.time() >= deadline:
            yield {"type": "error", "error": "vps stream lost"}
            return
        if stop.wait(delay):
            return
        delay = min(delay * 2, 5.0)


# ── The box's sessions, kept off the request path ──────────────────────────
# Asking the box inside a /sessions or /states request makes every local answer
# wait on a network hop - up to VPS_TIMEOUT of it. The page polls states every
# few seconds, so a slow or unreachable box meant those polls piling up on top
# of each other, each holding one of the browser's ~6 connections per origin.
# Once they are all held, everything else the page wants to do - a keystroke, a
# resize, closing a session, uploading a file - simply queues behind them. That
# is an app that gets stickier the longer it runs and stops responding to
# buttons, while the sessions behind it are perfectly healthy.
#
# So a background thread asks the box on its own clock and leaves the answer
# here. Requests read this and return at local speed, always.
_vps_snap = {"ts": 0.0, "sessions": [], "states": {}, "needs": {},
             "plans": {}, "files": {}, "boot": ""}
_vps_snap_lock = threading.Lock()
_VPS_REFRESH = 3.0     # how often the poller asks the box
_VPS_STALE = 25.0      # older than this and we stop calling the box online


def _vps_snapshot():
    """The background poller's last answer about the box, as a dict.

    A dict rather than a tuple because the box's half keeps growing a member -
    states, then plans, then files, now needs - and every one of those grew a
    `_st, _pl, _fi` at six call sites that do not care. A key the caller does
    not read costs it nothing.

    Keys: online, sessions, states, needs, plans, files.
    """
    with _vps_snap_lock:
        snap = dict(_vps_snap)
    snap["online"] = bool(snap["ts"]) and (time.time() - snap["ts"]) < _VPS_STALE
    return snap


# The write-through below and the poller race. The poller fetches the box's
# listing with no lock held (it is a network hop), then replaces the snapshot
# wholesale, so a session created or closed in between was undone by an
# answer the box gave BEFORE it: a new pane vanished and a closed one came
# back. Every add or drop therefore bumps a generation and is kept in
# _vps_ops; a poll notes the generation it started at, and when it lands,
# every op newer than that is applied again on top of its (older) answer.
# Ops a poll started after are already in the box's answer and are dropped.
_vps_gen = 0
_vps_ops = []          # [(gen, "add"|"drop"|"rename", row | sid | (sid, name), at)]
_VPS_OP_KEEP = 120.0   # an op no poll has confirmed this long is let go


def _vps_apply_ops(rows, since_gen):
    """rows with every write-through newer than since_gen applied on top."""
    rows = list(rows)
    for gen, op, what, _at in _vps_ops:
        if gen <= since_gen:
            continue
        if op == "add":
            if not any(r.get("id") == what.get("id") for r in rows):
                rows.append(dict(what))
        elif op == "rename":
            sid, name = what
            rows = [dict(r, name=name) if r.get("id") == sid else r for r in rows]
        else:
            rows = [r for r in rows if r.get("id") != what]
    return rows


def _vps_poll_once():
    asked = time.time()
    with _vps_snap_lock:
        started_gen = _vps_gen
    sessions = _vps_get("/api/terminal/sessions")
    if not (sessions and sessions.get("ok")):
        return   # leave the last good snapshot alone; it ages out on its own
    states = _vps_get("/api/terminal/states") or {}
    rows = []
    for s in sessions.get("sessions", []):
        s = dict(s)
        s["realid"] = s.get("id", "")
        s["id"] = SID_VPS_PREFIX + s.get("id", "")
        s["host"] = "vps"
        rows.append(s)
    pre = lambda d: {SID_VPS_PREFIX + k: v for k, v in (d or {}).items()}
    with _vps_snap_lock:
        now = time.time()
        rows = _vps_apply_ops(rows, started_gen)
        _vps_ops[:] = [o for o in _vps_ops
                       if o[0] > started_gen and now - o[3] < _VPS_OP_KEEP]
        _vps_snap.update({
            "ts": now, "sessions": rows,
            # The box's boot id: a reboot fast enough never to look "offline"
            # still shows as a new value here.
            "boot": str(sessions.get("boot") or ""),
            "states": pre(states.get("states")), "needs": pre(states.get("needs")),
            "plans": pre(states.get("plans")), "files": pre(states.get("files")),
        })
    # What the Mac kept for sessions that have gone (closed on the box, or
    # from the dashboard) goes with them.
    _vps_prune([r["id"] for r in rows], asked)
    # Keep the worktree answer warm (the page polls it), so its list never
    # waits. /repos is only asked when the create form opens.
    _vps_cached_get("/api/terminal/worktrees", wait=False)


def _vps_snap_add(rows):
    """Put sessions the box has just created into the snapshot at once.

    Every listing this app serves for the box is read out of the poller's
    snapshot, which is up to _VPS_REFRESH seconds old. So a session created
    through here was invisible for as much as three seconds AFTER the call that
    made it had already returned its id: no row in the sidebar, a pane titled
    with a raw sid, and a click that had in fact worked reading as a click that
    hung. The answer to the create is the fresher fact, so it goes straight in
    rather than waiting to be discovered.
    """
    global _vps_gen
    fresh = [dict(r) for r in (rows or []) if r.get("id")]
    if not fresh:
        return
    with _vps_snap_lock:
        for r in fresh:
            _vps_gen += 1
            _vps_ops.append((_vps_gen, "add", dict(r), time.time()))
        have = {s.get("id") for s in _vps_snap["sessions"]}
        _vps_snap["sessions"] = _vps_snap["sessions"] + [
            r for r in fresh if r.get("id") not in have]
        # `ts` is deliberately not touched: this is one row we happen to know,
        # not a poll, and moving it would tell a box that has gone quiet that it
        # is still answering.


def _vps_snap_drop(sids):
    """Take sessions the box has just closed out of the snapshot at once.

    The same blind window as _vps_snap_add, in reverse: a shell you closed
    stayed in the list, with a live-looking dot, until the next poll.
    """
    global _vps_gen
    gone = {s for s in (sids or []) if s}
    if not gone:
        return
    with _vps_snap_lock:
        for sid in gone:
            _vps_gen += 1
            _vps_ops.append((_vps_gen, "drop", sid, time.time()))
        _vps_snap["sessions"] = [s for s in _vps_snap["sessions"]
                                 if s.get("id") not in gone]


def _vps_snap_rename(sid, name):
    """A box session renamed through here shows its new name at once.

    Without it the page's refresh right after the rename read the snapshot
    (or a poll already in flight) with the OLD name and drew it back, until
    the next poll up to 8 s later."""
    global _vps_gen
    if not sid or not isinstance(name, str):
        return
    with _vps_snap_lock:
        _vps_gen += 1
        _vps_ops.append((_vps_gen, "rename", (sid, name), time.time()))
        _vps_snap["sessions"] = [dict(r, name=name) if r.get("id") == sid else r
                                 for r in _vps_snap["sessions"]]


def _start_vps_poller():
    def loop():
        while True:
            try:
                if _vps_enabled():
                    _vps_poll_once()
            except Exception:
                pass   # a poller that dies takes the VPS section with it
            time.sleep(_VPS_REFRESH)
    threading.Thread(target=loop, daemon=True, name="vps-poller").start()


# How long a worktree call to the box may take. Not VPS_TIMEOUT: these three
# wait on git against a whole checkout, not on a tmux round-trip.
_WT_TIMEOUTS = {
    "/api/terminal/worktree/create": 180,
    "/api/terminal/worktree/add-session": 60,
    "/api/terminal/worktree/remove": 120,
}


# /worktrees and /repos used to call the box on the request path (a 6 s timeout
# each), so a slow or half-up box held the page's worktree list and the
# create form for seconds. They are served from a small cache instead: an
# answer is always what the box last said, refreshed in the background once
# it is _VPS_CACHE_FRESH old. Only the very first ask waits, and only for
# _VPS_CACHE_FIRST_WAIT; after that the request never waits on the box. A
# write that changes what the box would say (a worktree created or removed)
# drops the entry, so the page's refresh right after it sees the new state.
_VPS_CACHE_FRESH = 5.0
_VPS_CACHE_FIRST_WAIT = 1.5
_vps_cache = {}                # path -> {"ts", "res", "busy", "gen", "ev"}
_vps_cache_lock = threading.Lock()
_VPS_PENDING = object()        # nothing heard yet: the box is being asked


def _vps_cached_get(path, wait=True):
    """The box's last answer for `path` (or _VPS_PENDING), never waiting long.
    wait=False only starts a refresh when one is due (the poller primes)."""
    with _vps_cache_lock:
        ent = _vps_cache.setdefault(path, {"ts": 0.0, "res": None, "busy": False,
                                           "gen": 0, "ev": None})
        if not ent["busy"] and time.time() - ent["ts"] > _VPS_CACHE_FRESH:
            ent["busy"] = True
            ev = ent["ev"] = threading.Event()
            gen = ent["gen"]

            def fetch():
                res = None
                try:
                    res = _vps_get(path)
                finally:
                    with _vps_cache_lock:
                        if ent["gen"] == gen:
                            ent.update({"ts": time.time(), "res": res, "busy": False})
                    ev.set()
            threading.Thread(target=fetch, daemon=True, name="mts-vps-cache").start()
        have, ev = ent["ts"] > 0, ent["ev"]
    if not wait:
        return None
    if not have and ev is not None:
        ev.wait(_VPS_CACHE_FIRST_WAIT)
    with _vps_cache_lock:
        return ent["res"] if ent["ts"] > 0 else _VPS_PENDING


def _vps_cache_drop(*paths):
    """Forget the box's answers for `paths`: the next ask fetches afresh, and a
    fetch already in flight (which may predate the change) is not kept."""
    with _vps_cache_lock:
        for path in paths:
            ent = _vps_cache.get(path)
            if ent:
                ent["gen"] += 1
                ent.update({"ts": 0.0, "busy": False})


def _merged_repos():
    """What each machine can cut a worktree from.

    Two separate lists, never pooled: a path on the box means nothing here and
    the other way round, so mixing them would offer you a folder that does not
    exist on the machine you picked.
    """
    local = terminal_manager.list_repos()
    hosts = {"local": {"repos": local.get("repos", []),
                       "default": local.get("default", ""), "online": True}}

    online = _vps_snapshot()["online"]
    vps_online = bool(_vps_enabled() and online)
    hosts["vps"] = {"repos": [], "default": "", "online": vps_online}
    if vps_online:
        remote = _vps_cached_get("/api/terminal/repos")
        if remote is _VPS_PENDING:
            hosts["vps"]["loading"] = True
        elif remote and remote.get("ok"):
            hosts["vps"]["repos"] = remote.get("repos", [])
            hosts["vps"]["default"] = remote.get("default", "")
        else:
            hosts["vps"]["online"] = False
            hosts["vps"]["unsupported"] = True
    # Cloning reaches the credential store of the machine the app runs on, so it
    # is offered for this Mac only. The box has no token of its own yet.
    return {"ok": True, "hosts": hosts, "can_clone": {"local": True, "vps": False}}


def _merged_worktrees(with_dirty=False):
    """Local worktree groups, then the box's - group ids and member sids namespaced.

    A group id becomes the argument of every later call (add a session, remove
    the worktree), so a local "email-fix" and a box "email-fix" must not share
    one: without the prefix, the + on one folder would open a shell in the other.
    Same `vps:` convention the session ids already use.

    Each host answers for itself in `hosts`. The two are rarely on the same
    branch - this Mac follows one checkout, the box another - so the form asks
    the machine it is about to create on rather than assuming one global answer.
    """
    local = terminal_manager.list_worktree_groups(with_dirty=with_dirty)
    groups = []
    for g in local.get("worktrees", []):
        g = dict(g)
        g["host"] = "local"
        groups.append(g)

    hosts = {"local": {
        "current_branch": local.get("current_branch", ""),
        "folder": local.get("folder", ""),
        "is_repo": local.get("is_repo", True),
        "max_sessions": local.get("max_sessions", 6),
        "online": True,
    }}

    online = _vps_snapshot()["online"]
    vps_online = bool(_vps_enabled() and online)
    hosts["vps"] = {"current_branch": "", "folder": "", "is_repo": True,
                    "max_sessions": 6, "online": vps_online}
    if vps_online:
        remote = _vps_cached_get("/api/terminal/worktrees")
        if remote is _VPS_PENDING:
            hosts["vps"]["loading"] = True
        elif remote and remote.get("ok"):
            for g in remote.get("worktrees", []):
                g = dict(g)
                g["realid"] = g.get("id", "")
                g["id"] = SID_VPS_PREFIX + g.get("id", "")
                g["sessions"] = [SID_VPS_PREFIX + s for s in (g.get("sessions") or [])]
                g["host"] = "vps"
                groups.append(g)
            hosts["vps"].update({
                "current_branch": remote.get("current_branch", ""),
                "folder": remote.get("folder", ""),
                # An older box does not send is_repo. Assume it is a repo rather
                # than greying out the option on a box that works perfectly well.
                "is_repo": remote.get("is_repo", True),
                "max_sessions": remote.get("max_sessions", 6),
            })
        else:
            # Reachable but this endpoint is not there: an older box, still
            # serving sessions. Say so instead of offering a button that 404s.
            hosts["vps"]["online"] = False
            hosts["vps"]["unsupported"] = True

    return {
        "ok": True, "worktrees": groups, "hosts": hosts,
        "vps": {"enabled": _vps_enabled(), "online": vps_online,
                "host": urlparse(VPS_BASE).netloc if VPS_BASE else ""},
        # Kept flat as well, for a client that has not learned about hosts yet.
        "current_branch": hosts["local"]["current_branch"],
        "is_repo": hosts["local"]["is_repo"],
        "folder": hosts["local"]["folder"],
        "max_sessions": hosts["local"]["max_sessions"],
    }


def _merged_stale():
    """Empty wt/* branches on this Mac and, when it answers, on the box.

    The box's rows are tagged host "vps" (and named so), so the page sends
    their prune back to the machine that has them."""
    out = terminal_manager.stale_worktree_branches()
    out = dict(out, repos=[dict(r, host="local") for r in out.get("repos", [])])
    if _vps_enabled() and _vps_snapshot()["online"]:
        res = _vps_get("/api/terminal/worktree/stale")
        if res and res.get("ok"):
            for r in res.get("repos", []) or []:
                if not (isinstance(r, dict) and r.get("branches")):
                    continue
                r = dict(r, host="vps")
                r["name"] = "%s (VPS)" % (r.get("name") or os.path.basename(
                    str(r.get("repo", "")).rstrip("/")) or "repo")
                out["repos"].append(r)
    out["total"] = sum(len(r.get("branches", [])) for r in out["repos"])
    return out


def _merged_sessions():
    """Local sessions first (host=local), then the box's (host=vps, id namespaced).
    Always ok:true; a `vps` block tells the frontend whether the box is
    configured and currently reachable, so it can show the section as offline."""
    res = terminal_manager.list_sessions()
    out = []
    for s in res.get("sessions", []):
        s = dict(s)
        s["host"] = "local"
        out.append(s)

    snap = _vps_snapshot()
    online, vps_sessions = snap["online"], snap["sessions"]
    vps_info = {"enabled": _vps_enabled(), "online": _vps_enabled() and online,
                "boot": snap.get("boot", ""),
                "host": urlparse(VPS_BASE).netloc if VPS_BASE else ""}
    if vps_info["online"]:
        out.extend(dict(s) for s in vps_sessions)
    return {"ok": True, "sessions": out, "vps": vps_info}


def _merged_states():
    """Local states, plus the box's states re-keyed under the vps: prefix.

    `plans` and `files` ride along on the same poll: they carry each session's
    @webplan and @webfile stamps, which is how a plan written by /farm and a
    file shown with term-show get opened in the browser."""
    res = terminal_manager.all_states()
    states = dict(res.get("states", {}))
    needs = dict(res.get("needs", {}))
    plans = dict(res.get("plans", {}))
    files = dict(res.get("files", {}))
    snap = _vps_snapshot()
    if _vps_enabled() and snap["online"]:
        states.update(snap["states"])
        # A box running an older build sends no `needs` at all, and that is the
        # degradation this half is designed around: its sessions keep their
        # dots, and the strip falls back to a generic "needs you" off the dot
        # colour. So the Mac can ship before the box does.
        needs.update(snap.get("needs") or {})
        plans.update(snap["plans"])
        files.update(snap["files"])
    res["states"] = states
    res["needs"] = needs
    res["plans"] = plans
    res["files"] = files
    return res


# ── Send a local session to the box ────────────────────────────────────────
# A running process cannot be moved between machines - its memory, fds and tty
# are Mac-local - so "send to VPS" is a *handoff*, not a migration: the local
# Claude writes a brief of what it is doing, and a fresh session on the box is
# started with that brief as its opening task. The local session is left alone.

# Local path prefix -> box path prefix; longest match wins. Comes entirely from
# the "path_map" key in the vps config block - there is no built-in default,
# because one machine's folder layout is nobody else's.
VPS_PATH_MAP = {}

# The brief goes to a temp path, never into the repo - a file in the working
# tree would show up in git status and could be committed by accident.
BRIEF_DIR = "/tmp"
BRIEF_TIMEOUT = 300     # the session may be mid-task; the typed prompt queues
BRIEF_POLL = 2


def _map_path_to_vps(local_path):
    """Translate a Mac path to its counterpart on the box, or None if the
    directory has no known equivalent there (better to refuse than to drop the
    session into an unrelated folder)."""
    if not local_path:
        return None
    best_local, best_remote = "", None
    for loc, rem in VPS_PATH_MAP.items():
        loc = os.path.expanduser(loc).rstrip("/")
        if (local_path == loc or local_path.startswith(loc + "/")) \
                and len(loc) > len(best_local):
            best_local, best_remote = loc, rem.rstrip("/")
    if best_remote is None:
        return None
    return best_remote + local_path[len(best_local):]


def _git_dirty(cwd):
    """Uncommitted paths in cwd's repo, or [] when clean / not a repo. The box
    works from its own clone, so a dirty tree means the two would disagree."""
    try:
        r = subprocess.run(["git", "status", "--porcelain"], cwd=cwd,
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    return [ln for ln in (r.stdout or "").splitlines() if ln.strip()]


def _brief_path(sid, nonce=None):
    """Where a brief for `sid` goes. Each attempt names its own file (`nonce`),
    so a file a failed or timed-out attempt left behind - or one its Claude
    finished writing after we gave up - can never be taken for a new brief."""
    if nonce:
        return os.path.join(BRIEF_DIR, "mts-handoff-%s-%s.md" % (sid, nonce))
    return os.path.join(BRIEF_DIR, "mts-handoff-%s.md" % sid)


def _new_nonce():
    return uuid.uuid4().hex[:10]


def _drop_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


# A brief is a page or two of prose. One far bigger than this is almost
# certainly a mistake (a pasted log, a whole file), and typing it into a shell
# as base64 would take minutes of keystrokes, so it is refused with a reason.
BRIEF_MAX = 256 * 1024


def _brief_too_big(text):
    """An error dict when the brief is over BRIEF_MAX, else None."""
    n = len((text or "").encode("utf-8"))
    if n <= BRIEF_MAX:
        return None
    return {"ok": False, "error":
            "the handover brief is %d KB, over the %d KB limit - ask the session "
            "for a shorter brief (no logs or whole files) and try again"
            % (n // 1024, BRIEF_MAX // 1024)}


def _type_file_script(path, text):
    """Shell lines that write `text` to `path` exactly, whatever it holds.

    Typed into an interactive shell, so it must survive readline: a tab in a
    heredoc body is taken for completion (eaten, or replaced by a filename), so
    the text travels as base64, which is only [A-Za-z0-9+/=]. Chunked over
    several short lines so no single line is huge. Paths are shell-quoted.

    History is switched off first, so none of the brief (not even as base64)
    lands in the shell's history file; the shell is a fresh one made for the
    handover, and the line that starts Claude turns it back on."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    tmp = path + ".b64"
    q, qt = shlex.quote(path), shlex.quote(tmp)
    # umask 077 only in subshells: set in the shell itself it stayed set for
    # the Claude started next, which then made every file 0600.
    lines = [_BASH_ONLY % "set +o history" + "(umask 077; : > %s)" % qt]
    for i in range(0, len(b64), 2000):
        lines.append("printf %%s %s >> %s" % (b64[i:i + 2000], qt))
    lines.append("(umask 077; base64 -d < %s > %s); rm -f %s" % (qt, q, qt))
    return "\n".join(lines) + "\n"


# History on/off is a bash `set -o` option. zsh (the Mac's login shell) has
# no option called "history", and in zsh an unknown option to the special
# builtin `set` aborts the WHOLE command line, not just itself: 2>/dev/null
# hides the message, and everything after it - `claude -- "$B"` - silently
# never runs. A VPS -> Mac handover then left a bare shell at its prompt.
# So the switch only runs where $BASH_VERSION says the shell is bash.
_BASH_ONLY = '[ -n "${BASH_VERSION:-}" ] && %s; '


def _open_claude_on(path, cd=None, cmd="claude"):
    """The line that reads a brief file into Claude and deletes the file.

    Every value is shlex-quoted and nothing is ever interpolated into a
    double-quoted string: a path with backticks, $(...), quotes or a trailing
    backslash stays a path. With `cd`, Claude only starts once the cd has
    worked; a folder that is not there says so in the pane instead of starting
    Claude empty in the home folder while the call reports success.

    `--` ends Claude's options (its parser honours it, as `claude mcp get --
    --x` shows), so a brief that starts with "-" - front matter, or
    "--dangerously-skip-permissions" steered in by a prompt injection - is
    always the prompt and never a flag.

    `cmd` is the agent's own command line (agent_spec), so a handover lands
    on the Claude account the session was started with: for an extra account
    it carries that account's CLAUDE_CONFIG_DIR, already shell-quoted."""
    q = shlex.quote(path)
    line = 'B="$(cat %s)"; rm -f %s; ' % (q, q) + _BASH_ONLY % "set -o history"
    if cd:
        qc = shlex.quote(cd)
        line += ("if cd %s; then %s -- \"$B\"; else printf '%%s\\n' %s %s; fi"
                 % (qc, cmd, shlex.quote("Mattdaemon: could not open the handover folder:"), qc))
    else:
        line += '%s -- "$B"' % cmd
    return line + "\r"


# Claude Code treats a burst of input as a paste, and a carriage return inside
# a paste is a line break, not "submit" - send the text and the Enter together
# and the prompt just sits in the input box forever. So the return goes as its
# own keystroke, after a beat. (Deliberately no Ctrl-C to clear a stray draft
# first: on an idle Claude a double Ctrl-C quits it, which would destroy the
# very session we are trying to hand over.)
_SUBMIT_DELAY = 0.9


def _request_brief(sid, path, vps_cwd):
    """Type the brief request into the local session, then submit it."""
    prompt = (
        "Write a handoff brief to %s so another Claude on our VPS can continue "
        "this exact work: what we are building, what is done, what is next, the "
        "key files with their paths, and any decisions or gotchas it must know. "
        "That machine has the repo at %s instead of the local path. Do not ask "
        "me anything first - if this session has little context, say so in the "
        "file instead of asking. Write the file, then reply DONE."
        % (path, vps_cwd)
    )
    res = terminal_manager.write_session(sid, prompt)
    if not (res and res.get("ok")):
        return res
    time.sleep(_SUBMIT_DELAY)
    return terminal_manager.write_session(sid, "\r")


def _await_brief(path, timeout=BRIEF_TIMEOUT, since=None):
    """Wait for the brief to appear and stop growing, so a half-written file is
    never shipped. Returns its text, or None on timeout. A file older than
    `since` (the moment the brief was asked for) is never taken."""
    deadline = time.time() + timeout
    last_size, stable = -1, 0
    while time.time() < deadline:
        try:
            st = os.stat(path)
            size = st.st_size
            if since is not None and st.st_mtime < since - 1:
                raise OSError("left over from before the request")
        except OSError:
            time.sleep(BRIEF_POLL)
            continue
        stable = stable + 1 if size == last_size and size > 0 else 0
        last_size = size
        if stable >= 2:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                # Blank lines off the ends only: a leading tab is content.
                return text.strip("\r\n") if text.strip() else None
            except OSError:
                return None
        time.sleep(BRIEF_POLL)
    return None


def _seed_vps_session(vps_real_id, vps_cwd, brief, nonce=None):
    """Plant the brief on the box and open Claude on it.

    The brief goes over as base64 (see _type_file_script): no expansion, no
    delimiter to defang, and no tab for readline to complete away. The cd is
    quoted, and Claude only starts once it has worked, so a folder that is not
    there never starts Claude empty in the home folder."""
    big = _brief_too_big(brief)
    if big:
        return big
    remote = "/tmp/mts-handoff-%s-%s.md" % (vps_real_id, nonce or _new_nonce())
    script = _type_file_script(remote, brief)
    # Through the session's ordered queue, so it never overtakes (or is
    # overtaken by) keys the page is sending to the same pane.
    res = _vps_input_wait(vps_real_id, script, timeout=30)
    if not (res and res.get("ok")):
        return {"ok": False, "error": "could not write the brief on the box"}
    # Read the brief into a variable and delete the file before Claude starts,
    # so a handoff never leaves project context lying around in the box's /tmp.
    time.sleep(0.6)
    return _vps_input_wait(vps_real_id, _open_claude_on(remote, vps_cwd), timeout=30)


def send_local_to_vps(sid, confirm=False, name=None):
    """Hand a local session's work over to a new session on the box."""
    if not _vps_enabled():
        return {"ok": False, "error": "vps not configured"}

    sessions = {s["id"]: s for s in
                terminal_manager.list_sessions().get("sessions", [])}
    sess = sessions.get(sid)
    if not sess:
        return {"ok": False, "error": "no such local session"}

    cwd = terminal_manager.session_cwd(sid)
    vps_cwd = _map_path_to_vps(cwd)
    if not vps_cwd:
        return {"ok": False, "error":
                "no VPS path is mapped for %s - add one under vps.path_map"
                % (cwd or "this session")}

    dirty = _git_dirty(cwd)
    if dirty and not confirm:
        return {"ok": False, "needs_confirm": True, "cwd": cwd,
                "vps_cwd": vps_cwd, "dirty": dirty[:40],
                "dirty_total": len(dirty)}

    # A plain shell has no conversation to hand over; only ask for a brief when
    # Claude is actually running in the pane. Claude Code renames its process to
    # its version number, so tmux reports the foreground command as e.g.
    # "2.1.199" rather than "claude" - terminal_manager already knows that shape,
    # so reuse its test instead of matching on the name.
    cmd = (sess.get("cmd") or "").strip().lower()
    running_claude = (cmd in terminal_manager._AMBIGUOUS_RUNTIME
                      or terminal_manager._looks_like_version(cmd))
    brief = None
    # A fresh file for this attempt only, and the old fixed-name one from
    # before versioning gone too: nothing an earlier attempt wrote is reused.
    nonce = _new_nonce()
    bpath = _brief_path(sid, nonce)
    _drop_file(_brief_path(sid))
    _drop_file(bpath)
    if running_claude:
        asked_at = time.time()
        typed = _request_brief(sid, bpath, vps_cwd)
        if not (typed and typed.get("ok")):
            return {"ok": False, "error": "could not prompt the local session"}
        brief = _await_brief(bpath, timeout=BRIEF_TIMEOUT, since=asked_at)
        if not brief:
            # Its Claude may still write it later; that file is this attempt's
            # alone and is never read again, but do not leave it lying about.
            _drop_file(bpath)
            return {"ok": False, "error":
                    "the local session did not produce a brief within %ds - it "
                    "may be mid-task or waiting on a permission prompt"
                    % BRIEF_TIMEOUT}
        _drop_file(bpath)
        big = _brief_too_big(brief)
        if big:
            return big

    started = _vps_start(name or ("%s (from Mac)" % sess.get("name", "session")))
    if not (started and started.get("ok") and started.get("session")):
        _drop_file(bpath)
        return {"ok": False, "error": "could not start a session on the box"}
    new = started["session"]
    real = new.get("realid") or ""
    _vps_snap_add([new])

    if brief:
        seeded = _seed_vps_session(real, vps_cwd, brief, nonce)
        if not (seeded and seeded.get("ok")):
            # The session exists and is usable, so report it rather than
            # stranding the user with a pane they cannot find. The brief is
            # put back (under this attempt's own name) so it can be pasted by
            # hand; no later attempt ever reads that name.
            try:
                fd = os.open(bpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(brief)
                where = "it is at %s on this Mac" % bpath
            except OSError:
                where = "and it could not be kept on this Mac either"
            return {"ok": True, "session": new, "vps_cwd": vps_cwd,
                    "warning": "session started, but the brief did not land - "
                               + where}
    else:
        _vps_input_wait(real, "cd %s\r" % shlex.quote(vps_cwd), timeout=15)

    return {"ok": True, "session": new, "vps_cwd": vps_cwd,
            "briefed": bool(brief)}


# ── Continue a session in another agent (Claude <-> Codex) ─────────────────
# The same handover as send-to-vps, without the trip: same Mac, same folder,
# same files, so there is nothing to sync and no path to map. The running agent
# writes a brief, a fresh session opens in the same folder on the agent you
# picked (Codex, Claude, or another account of either), and that agent starts
# on the brief. Both agents get the same instructions (CLAUDE.md, which Codex
# reads as its project doc), the same memory, MCP servers, skills and browser,
# so the new one can carry straight on.

def _agent_word(name):
    return "Codex" if (name or "").startswith("codex") else "Claude"


def _request_local_brief(sid, path, target):
    """Ask the session's agent for a handover brief for `target`, then submit."""
    prompt = (
        "Write a handoff brief to %s so %s can continue this exact work in a new "
        "session on this same Mac, in this same folder: what we are building, "
        "what is done, what is next, the key files with their paths, the exact "
        "commands to run or test it, and any decisions or gotchas it must know. "
        "Do not ask me anything first - if this session has little context, say "
        "so in the file instead of asking. Write the file, then reply DONE."
        % (path, target))
    res = terminal_manager.write_session(sid, prompt)
    if not (res and res.get("ok")):
        return res
    time.sleep(_SUBMIT_DELAY)
    return terminal_manager.write_session(sid, "\r")


def continue_in_agent(sid, agent, name=None):
    """Carry a local session's work on in a new local session on `agent`."""
    host, _real = _split_sid(sid)
    if host != "local":
        return {"ok": False, "error": "continue-in works on sessions on this Mac; "
                "bring a VPS session here first"}
    spec = terminal_manager.agent_spec(agent)
    if spec is None:
        return {"ok": False, "error": "unknown agent %r - add the account under "
                "Settings > Accounts" % agent}
    sessions = {s["id"]: s for s in
                terminal_manager.list_sessions().get("sessions", [])}
    sess = sessions.get(sid)
    if not sess:
        return {"ok": False, "error": "no such local session"}
    cwd = terminal_manager.session_cwd(sid)
    if not cwd or not os.path.isdir(cwd):
        return {"ok": False, "error": "could not work out the session's folder"}

    cmd = (sess.get("cmd") or "").strip().lower()
    running_agent = (cmd in terminal_manager._AMBIGUOUS_RUNTIME
                     or terminal_manager._looks_like_version(cmd))
    from_agent = sess.get("agent") or ("claude" if running_agent else "")
    target = _agent_word(spec["name"])
    if spec.get("label") and spec["label"] != target:
        target = spec["label"]

    brief = None
    nonce = _new_nonce()
    bpath = _brief_path(sid, nonce)
    _drop_file(bpath)
    if running_agent:
        asked_at = time.time()
        typed = _request_local_brief(sid, bpath, target)
        if not (typed and typed.get("ok")):
            return {"ok": False, "error": "could not prompt the session"}
        brief = _await_brief(bpath, timeout=BRIEF_TIMEOUT, since=asked_at)
        _drop_file(bpath)
        if not brief:
            return {"ok": False, "error":
                    "the session did not produce a brief within %ds - it may be "
                    "mid-task or waiting on a permission prompt" % BRIEF_TIMEOUT}
        big = _brief_too_big(brief)
        if big:
            return big

    try:
        old_name = terminal_manager.clean_name(sess.get("name") or "session",
                                               allow_none=False)
    except terminal_manager.BadName:
        old_name = "session"
    label = name or ("%s (%s)" % (old_name, target))

    if not brief:
        # A plain shell has no conversation: just open the agent in its folder.
        started = terminal_manager.start_session(label, cwd=cwd, autostart=True,
                                                 agent=spec["name"])
        if not (started and started.get("ok")):
            return {"ok": False, "error": (started or {}).get("error")
                    or "could not start the session"}
        return {"ok": True, "session": started.get("session"), "cwd": cwd,
                "briefed": False}

    started = terminal_manager.start_session(label, cwd=cwd)
    if not (started and started.get("ok") and started.get("session")):
        return {"ok": False, "error": (started or {}).get("error")
                or "could not start a local session"}
    new = started["session"]
    opening = (
        "This work is handed over from another session on this same Mac (\"%s\", "
        "running %s). You are in the same folder, %s, with the same files, "
        "instructions, memory, MCP servers and browser it had. Pick up where it "
        "left off.\n\nThe brief follows.\n\n---\n\n%s"
        % (old_name, _agent_word(from_agent) if from_agent else "an agent", cwd, brief))
    seeded = _seed_local_session(new["id"], opening, cmd=spec["cmd"])
    if not (seeded and seeded.get("ok")):
        return {"ok": True, "session": new, "cwd": cwd, "briefed": False,
                "warning": "session started, but the brief did not land"}
    terminal_manager._tmux("set-option", "-t", terminal_manager._sname(new["id"]),
                           "@webagent", spec["name"])
    return {"ok": True, "session": dict(new, agent=spec["name"]), "cwd": cwd,
            "briefed": True}


# ── Bring the box's work back to this Mac ──────────────────────────────────
# The mirror of send-to-vps, and the same kind of thing - a process still
# cannot move between machines - with one part that the outbound direction
# does not need: the files. Going out, the box already has its own clone and
# only wants to know what to do. Coming back, the Mac's clone is behind by
# whatever the box has been building, so the handover is worthless unless the
# work is committed, pushed, and actually pulled down here first. That is the
# order below, and the local session is not opened until the commit the box
# named is present on this Mac.
#
# Reading the brief back off the box goes through its own file endpoint, which
# serves paths under the folder its dashboard was started on. The brief is
# written into the repo's .git directory: inside that folder, and invisible to
# git status, so a handover never leaves a stray file in the working tree.

PULL_WAIT = 120         # how long to keep fetching for the box's commit
PULL_POLL = 4
_HEADER_KEYS = ("CWD", "BRANCH", "COMMIT", "PUSHED")


def _map_path_from_vps(remote_path):
    """Translate a box path to its counterpart on this Mac, or None when the
    folder has no known equivalent here. The exact inverse of
    _map_path_to_vps, longest match and all."""
    if not remote_path:
        return None
    best_remote, best_local = "", None
    for loc, rem in VPS_PATH_MAP.items():
        rem = rem.rstrip("/")
        if (remote_path == rem or remote_path.startswith(rem + "/")) \
                and len(rem) > len(best_remote):
            best_remote = rem
            best_local = os.path.expanduser(loc).rstrip("/")
    if best_local is None:
        return None
    return best_local + remote_path[len(best_remote):]


def _vps_session_place(real_id):
    """(cwd, repo) for a session on the box.

    Its sessions API does not carry a working directory, but its diff endpoint
    does - it has to resolve one to run git there - so that is where this comes
    from rather than from a command typed into the pane, which would be
    impossible anyway while Claude owns the prompt."""
    res = _vps_get("/api/terminal/diff?sid=" + urllib.request.quote(real_id))
    if not (res and res.get("ok")):
        return "", ""
    return (res.get("cwd") or "").rstrip("/"), (res.get("repo") or "").rstrip("/")


def _remote_brief_path(repo, cwd, real_id, nonce=None):
    """Where the box should write its brief. Inside .git when there is a repo -
    under the served folder, and git never looks at it. `nonce` gives every
    attempt a file of its own, so a brief an earlier bring left there (a box
    without the handoff/forget route keeps it) is never read as this one's."""
    base = ("mts-handoff-%s-%s.md" % (real_id, nonce) if nonce
            else "mts-handoff-%s.md" % real_id)
    return "%s/.git/%s" % (repo, base) if repo else "%s/.%s" % (cwd, base)


def _forget_remote_brief(remote_file):
    """Ask the box to delete a brief we have read (or given up on), in the
    background. Every bring names a new file in the box repo's .git, so
    without this they piled up there. A box without the route (404) just
    keeps the file, as before."""
    def run():
        try:
            _vps_post("/api/terminal/handoff/forget", {"path": remote_file}, timeout=10)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True, name="mts-forget-brief").start()


def _request_remote_brief(real_id, remote_file):
    """Ask the box's Claude to push its work and write a handoff brief.

    The header is fixed and machine-read: this end needs the commit to wait
    for, and asking for it in a known shape is more reliable than parsing prose.
    """
    prompt = (
        "Hand this work over to a Claude on my Mac. Do it in this order.\n\n"
        "1. Get the work off this machine: commit anything uncommitted with a "
        "clear message and push the current branch to origin. If there is "
        "nothing to commit, push what is already there. If pushing is not "
        "possible - no remote, no permission, detached HEAD - carry on anyway "
        "and say so.\n\n"
        "2. Write a handoff brief to %s. It must START with exactly these four "
        "lines, then a blank line:\n\n"
        "CWD: <absolute path of the working directory>\n"
        "BRANCH: <current git branch, or - >\n"
        "COMMIT: <full sha now on origin, or - >\n"
        "PUSHED: <yes or no>\n\n"
        "3. Below that, the brief itself: what we are building, what is done, "
        "what is next, the key files, and any decisions or gotchas it must "
        "know. The Mac has its own clone of this repo at a different path, so "
        "write file paths relative to the repo root where you can.\n\n"
        "Do not ask me anything first - if this session has little context, say "
        "so in the brief instead of asking. Write the file, then reply DONE."
        % remote_file
    )
    res = _vps_input_wait(real_id, prompt, timeout=30)
    if not (res and res.get("ok")):
        return res
    time.sleep(_SUBMIT_DELAY)
    return _vps_input_wait(real_id, "\r", timeout=30)


def _read_remote_file(remote_file):
    """The file's text off the box, or None while it is not there yet.

    The endpoint answers a missing file with a JSON error body and a 200, so
    "did I get bytes" is not enough of a test - a brief never starts with a
    JSON object, which is what tells the two apart."""
    data = _vps_get_bytes(
        "/api/terminal/file?path=" + urllib.request.quote(remote_file))
    if not data:
        return None
    head = data.lstrip()[:1]
    if head == b"{" and b'"error"' in data[:200]:
        return None
    return data.decode("utf-8", "replace")


def _await_remote_brief(remote_file, timeout=BRIEF_TIMEOUT):
    """Wait for the brief to appear and stop growing, so a half-written file is
    never acted on. Returns its text, or None on timeout."""
    deadline = time.time() + timeout
    last_len, stable = -1, 0
    while time.time() < deadline:
        text = _read_remote_file(remote_file)
        if text is None:
            time.sleep(BRIEF_POLL)
            continue
        stable = stable + 1 if len(text) == last_len else 0
        last_len = len(text)
        if stable >= 2:
            return text.strip() or None
        time.sleep(BRIEF_POLL)
    return None


def _parse_handoff_header(text):
    """(header dict, body) from a brief. A missing header is not fatal - the
    prose is still worth having - so anything absent comes back empty."""
    header, lines = {}, text.splitlines()
    body_from = 0
    for i, line in enumerate(lines[:8]):
        if not line.strip():
            if header:
                body_from = i + 1
                break
            continue
        key, sep, val = line.partition(":")
        key = key.strip().upper()
        if sep and key in _HEADER_KEYS:
            val = val.strip()
            header[key] = "" if val in ("-", "<none>", "none") else val
            body_from = i + 1
    return header, "\n".join(lines[body_from:]).strip()


def _git(cwd, *args, timeout=180):
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _pull_box_work(local_cwd, branch, sha):
    """Fetch until the box's commit is here, then fast-forward if it is safe.

    Two separate things, deliberately. Fetching is always safe and is what
    actually brings the files across, so it happens whatever state the tree is
    in. Merging is not: a dirty tree or a different branch means the user has
    something of their own here, and quietly moving their HEAD would be the
    kind of help nobody asked for. So that case fetches, says so, and leaves
    the decision to the session that is about to open.

    Returns a sentence describing what happened, for the brief and the UI."""
    if not os.path.isdir(local_cwd):
        return "%s does not exist on this Mac, so nothing was pulled." % local_cwd

    inside = _git(local_cwd, "rev-parse", "--is-inside-work-tree", timeout=20)
    if not (inside and inside.returncode == 0):
        return "%s is not a git repo, so nothing was pulled." % local_cwd

    fetched = _git(local_cwd, "fetch", "--all", "--prune")
    if not (fetched and fetched.returncode == 0):
        return "git fetch failed here (%s) - the box's work is not on this Mac yet." % (
            (fetched.stderr or "").strip().splitlines()[-1] if fetched and fetched.stderr
            else "no network?")

    if not sha:
        return ("Fetched. The box named no commit, so nothing was merged - "
                "check what is on the branch before trusting the file list.")

    # The push and this fetch are two machines racing; give the commit a while
    # to turn up rather than declaring it missing on the first miss.
    deadline = time.time() + PULL_WAIT
    have = False
    while True:
        probe = _git(local_cwd, "cat-file", "-e", sha + "^{commit}", timeout=20)
        have = bool(probe and probe.returncode == 0)
        if have or time.time() > deadline:
            break
        time.sleep(PULL_POLL)
        _git(local_cwd, "fetch", "--all", "--prune")

    if not have:
        return ("Commit %s never arrived here within %ds - the box may not have "
                "finished pushing. Run git fetch and check before relying on "
                "the files." % (sha[:12], PULL_WAIT))

    dirty = _git(local_cwd, "status", "--porcelain", timeout=30)
    dirty_n = len([l for l in (dirty.stdout or "").splitlines() if l.strip()]) \
        if dirty else 0
    head = _git(local_cwd, "rev-parse", "--abbrev-ref", "HEAD", timeout=20)
    here = (head.stdout or "").strip() if head else ""

    if dirty_n:
        return ("Commit %s is on this Mac, but the local tree has %d "
                "uncommitted path(s), so it was NOT merged. The files are in "
                "git - merge or check them out when you have dealt with those."
                % (sha[:12], dirty_n))
    if branch and here and branch != here:
        return ("Commit %s is on this Mac. This clone is on %s, not %s, so it "
                "was not merged - switch branch if that is where the work "
                "should land." % (sha[:12], here, branch))

    merged = _git(local_cwd, "merge", "--ff-only", sha, timeout=120)
    if merged and merged.returncode == 0:
        return "Fast-forwarded %s to %s - the box's files are here." % (
            here or "this clone", sha[:12])
    return ("Commit %s is on this Mac but would not fast-forward (%s), so the "
            "working tree is unchanged." % (
                sha[:12],
                (merged.stderr or "").strip().splitlines()[-1] if merged and merged.stderr
                else "diverged"))


def _seed_local_session(sid, brief, cmd="claude"):
    """Plant the brief on this Mac and open Claude on it.

    Same shape as the outbound seed and for the same reason: the text goes to a
    file and the shell reads it, so prose full of quotes and backticks is never
    parsed by anything."""
    big = _brief_too_big(brief)
    if big:
        return big
    path = _brief_path(sid, _new_nonce())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(brief)
    except OSError as e:
        return {"ok": False, "error": "could not write the brief locally: %s" % e}
    res = terminal_manager.write_session(sid, _open_claude_on(path, cmd=cmd))
    if not (res and res.get("ok")):
        _drop_file(path)
    return res


def _local_account_for(box_agent):
    """(agent name, note) for carrying on a box session on this Mac.

    The box stamps @webagent with what it started (`claude`, or `claude-<id>`
    for an extra account, ~/.claude-<id> there). The Mac names its accounts
    the same way (setup.accounts: `claude-<id>`), so the same name is the same
    account; failing that, one whose label slugs to that id, and the note
    names the account used. Only when the account is gone from this Mac does
    it fall back to the main one, and the note says so, so nobody finds their
    work on the wrong subscription without being told."""
    name = (box_agent or "").strip().lower()
    if not name.startswith("claude-"):
        return "claude", ""
    tm = terminal_manager or _import_manager()
    if tm.agent_spec(name) is not None:
        return name, ""
    acc_id = name[len("claude-"):]
    try:
        accs = setup.accounts()
    except Exception:
        accs = []
    for a in accs:
        if not a.get("main") and setup._slug(a.get("label", "")) == acc_id \
                and tm.agent_spec(a["agent"]) is not None:
            # Matched by its name, not its id: say which one it landed on.
            return a["agent"], ("The box session ran on Claude account %s; on this "
                                "Mac it continues on the account named %s (%s), "
                                "matched by name." % (acc_id.upper(), a.get("label"),
                                                      a["agent"]))
    main = next((a.get("label") for a in accs if a.get("main")), "") or "main"
    return "claude", ("The Claude account it ran on (%s) is not set up on this "
                      "Mac, so it continues on the main account (%s)."
                      % (acc_id.upper(), main))


def bring_vps_to_local(sid, confirm=False, name=None):
    """Hand a box session's work over to a new session on this Mac."""
    if not _vps_enabled():
        return {"ok": False, "error": "vps not configured"}

    host, real = _split_sid(sid)
    if host != "vps":
        return {"ok": False, "error": "that session is already on this Mac"}

    snap = _vps_snapshot()
    online, vps_sessions = snap["online"], snap["sessions"]
    sess = next((s for s in vps_sessions if s.get("realid") == real), None)
    if not sess:
        return {"ok": False, "error": "no such session on the box"}
    if not online:
        return {"ok": False, "error": "the box is not answering"}

    vps_cwd, vps_repo = _vps_session_place(real)
    if not vps_cwd:
        return {"ok": False, "error":
                "could not work out where that session is on the box"}
    local_cwd = _map_path_from_vps(vps_cwd)
    if not local_cwd:
        return {"ok": False, "error":
                "no local path is mapped for %s - add one under "
                "Settings -> VPS -> Folder mapping" % vps_cwd}

    # A local tree with uncommitted work cannot be fast-forwarded onto, so say
    # so before spending a minute of the box's Claude on a brief.
    dirty = _git_dirty(local_cwd)
    if dirty and not confirm:
        return {"ok": False, "needs_confirm": True, "cwd": local_cwd,
                "vps_cwd": vps_cwd, "dirty": dirty[:40],
                "dirty_total": len(dirty)}

    # Only ask for a brief when Claude actually owns the prompt over there; a
    # plain shell has no conversation to hand over, just a folder.
    cmd = (sess.get("cmd") or "").strip().lower()
    running_claude = (cmd in terminal_manager._AMBIGUOUS_RUNTIME
                      or terminal_manager._looks_like_version(cmd))

    header, body, sync = {}, "", ""
    if running_claude:
        remote_file = _remote_brief_path(vps_repo, vps_cwd, real, _new_nonce())
        typed = _request_remote_brief(real, remote_file)
        if not (typed and typed.get("ok")):
            return {"ok": False, "error": "could not prompt the box's session"}
        text = _await_remote_brief(remote_file, timeout=BRIEF_TIMEOUT)
        _forget_remote_brief(remote_file)
        if not text:
            return {"ok": False, "error":
                    "the box's session did not produce a brief within %ds - it "
                    "may be mid-task, waiting on a permission prompt, or its "
                    "folder may be outside what its terminal can serve"
                    % BRIEF_TIMEOUT}
        big = _brief_too_big(text)
        if big:
            return big
        header, body = _parse_handoff_header(text)
        if header.get("CWD"):
            # Trust the session over the diff endpoint: it knows where it is.
            mapped = _map_path_from_vps(header["CWD"].rstrip("/"))
            if mapped:
                local_cwd = mapped
        sync = _pull_box_work(local_cwd, header.get("BRANCH", ""),
                              header.get("COMMIT", ""))
    else:
        sync = _pull_box_work(local_cwd, "", "")

    if not os.path.isdir(local_cwd):
        return {"ok": False, "error": "%s does not exist on this Mac" % local_cwd}

    # The Claude account the box session was started on, not always the main;
    # the same fallback as continue-here (an account gone from this Mac, or
    # one whose folder is missing, continues on the main one, and says so).
    agent, _projects, account_note = _local_resume_place(sess.get("agent"))
    spec = terminal_manager.agent_spec(agent) or terminal_manager.agent_spec("claude")
    # The box's name goes into a brief Claude reads: cleaned the same way as
    # any name entered here (no hidden tag text, no control characters).
    try:
        box_name = terminal_manager.clean_name(sess.get("name") or "session",
                                               allow_none=False)
    except terminal_manager.BadName:
        box_name = "session"

    started = terminal_manager.start_session(
        name or ("%s (VPS handover)" % box_name),
        cwd=local_cwd)
    if not (started and started.get("ok") and started.get("session")):
        return {"ok": False, "error": started.get("error") if started
                else "could not start a local session"}
    new = started["session"]

    if body:
        opening = (
            "This work was handed over from a session on our VPS (\"%s\").\n\n"
            "On the box it lives at %s; on this Mac it is %s, which is where "
            "you are.\n\nGit: %s\n\nThe brief follows.\n\n---\n\n%s"
            % (box_name, vps_cwd, local_cwd, sync, body))
        seeded = _seed_local_session(new["id"], opening, cmd=spec["cmd"])
        if not (seeded and seeded.get("ok")):
            return {"ok": True, "session": new, "cwd": local_cwd, "sync": sync,
                    "briefed": False,
                    "warning": "session started, but the brief did not land"}
        # It runs that agent now: the rail says so, and the lifeboat brings
        # it back on the same account.
        terminal_manager._tmux("set-option", "-t", terminal_manager._sname(new["id"]),
                               "@webagent", spec["name"])
        new = dict(new, agent=spec["name"])
    else:
        terminal_manager.write_session(new["id"], "cd %s\r" % shlex.quote(local_cwd))

    out = {"ok": True, "session": new, "cwd": local_cwd, "vps_cwd": vps_cwd,
           "sync": sync, "briefed": bool(body), "agent": spec["name"],
           "pushed": (header.get("PUSHED", "") or "").lower().startswith("y")}
    if body and account_note:
        # A notice of its own (sticky on the page), never in place of the
        # "box could not push" one: both are worth reading.
        out["account_warning"] = account_note
        out["notices"] = [{"sid": new["id"], "name": box_name, "text": account_note}]
    return out


# ── First-run setup ────────────────────────────────────────────────────────
# The app ships with no folder, no login and no VPS. Everything below is what
# the setup screen (and later the settings panel) drives to fill that in, so a
# copy of the .app handed to someone else starts as *their* app.

def apply_home(path):
    """Point new sessions at `path` immediately, no restart.

    terminal_manager fixes START_DIR at import time from TERMINAL_HOME, so both
    are set: the env var for anything imported later, the attribute for the copy
    already in memory.
    """
    os.environ["TERMINAL_HOME"] = path
    if terminal_manager is not None:
        terminal_manager.START_DIR = path


def setup_save_folder(raw):
    """Validate and store the working directory, and start using it."""
    path, err = setup.validate_folder(raw)
    if err:
        return {"ok": False, "error": err}
    setup.save_config({"home": path})
    apply_home(path)
    return {"ok": True, "state": setup.state()}


def setup_start_login(switch=False, account_id=None, provider="claude"):
    """Open a real session and run `claude auth login` in it.

    Deliberately the same flow as signing in from Terminal.app: this server
    never sees an email, a password or a token - it types a command into a shell
    and the browser handshake happens between Claude Code and Anthropic. The
    session it returns is the one the setup screen attaches its terminal to, and
    the one the user keeps working in afterwards.

    The command is typed from a thread after a short beat, because a login shell
    that is still drawing its prompt eats input written the instant it is born.
    """
    codex = provider == "codex"
    acc = None
    if account_id and account_id != "main":
        pool = setup.codex_accounts() if codex else setup.accounts()
        acc = next((a for a in pool if a["id"] == account_id), None)
        if not acc:
            return {"ok": False, "error": "No such account."}
    if codex:
        cmd = setup.codex_login_command(switch=switch,
                                        codex_home=acc["dir"] if acc else None)
        if not cmd:
            return {"ok": False, "error": "Codex is not installed on this Mac "
                    "(npm install -g @openai/codex)."}
    else:
        cmd = setup.login_command(switch=switch, config_dir=acc["dir"] if acc else None)
        if not cmd:
            return {"ok": False,
                    "error": "Claude Code is not installed on this Mac."}

    if codex:
        title = ("Sign in: Codex %s" % acc["label"]) if acc else (
            "Switch Codex account" if switch else "Sign in to Codex")
    else:
        title = ("Sign in: %s" % acc["label"]) if acc else (
            "Switch account" if switch else "Sign in to Claude")
    started = terminal_manager.start_session(title)
    if not started.get("ok"):
        return started
    sid = started["session"]["id"]
    setup.forget_auth_cache()   # so the next poll asks Claude Code, not the cache
    setup.forget_codex_auth_cache()

    def _type_command():
        time.sleep(0.7)
        terminal_manager.write_session(sid, cmd + "\r")

    threading.Thread(target=_type_command, daemon=True).start()
    return {"ok": True, "sid": sid, "session": started["session"]}


def setup_complete(login_sid=None):
    """Finish setup. Refuses unless there is a usable folder and a real login -
    the whole point is that the app runs on the user's own subscription.

    A session that was opened to sign in is kept, renamed after the folder: it is
    already sitting in the right directory with Claude authenticated, so it
    becomes the user's first working session rather than a leftover.
    """
    st = setup.state(force_auth=True)
    if not st["home"]["valid"]:
        return {"ok": False, "error": "Choose a folder first.", "state": st}
    if not st["claude"]["loggedIn"]:
        return {"ok": False, "error": "Sign in to Claude first.", "state": st}

    setup.save_config({"setupComplete": True})
    if login_sid:
        terminal_manager.rename_session(login_sid, st["home"]["name"] or "Session")
    return {"ok": True, "state": setup.state()}


def _vps_url_problem(base):
    """Why `base` is not a usable dashboard address, or "" when it is."""
    if any(c.isspace() or ord(c) < 32 for c in base):
        return "That address has spaces or other characters a web address cannot have."
    try:
        u = urlparse(base)
        port = u.port          # raises on a port that is not a number
    except ValueError:
        return "That address has a port that is not a number."
    if u.scheme not in ("http", "https") or not u.hostname:
        return "That is not a web address. It should look like https://hub.example.com."
    return ""


def _vps_reach_error(base, e):
    """A plain sentence for a failed connection; the details go to the log."""
    host = urlparse(base).hostname or base
    reason = getattr(e, "reason", e)
    text = str(reason).lower()
    if isinstance(reason, socket.timeout) or "timed out" in text:
        why = "it did not answer in time"
    elif isinstance(reason, socket.gaierror) or "nodename" in text or "name or service" in text:
        why = "that name could not be found"
    elif isinstance(reason, ConnectionRefusedError) or "refused" in text:
        why = "nothing is listening there"
    elif "ssl" in text or "certificate" in text:
        why = "its secure connection could not be checked"
    else:
        why = "the connection failed"
    return "Could not reach %s: %s. Check the address and that the dashboard is running." % (host, why)


def _probe_vps(base, token):
    """(True, "") if `base` answers the dashboard terminal API with this token."""
    try:
        req = urllib.request.Request(base + "/api/terminal/sessions",
                                     headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, "The dashboard rejected that token."
        return False, "The dashboard answered HTTP %s." % e.code
    except Exception as e:
        # The page gets a sentence; the exception goes to the engine's log.
        print("vps probe %s failed: %r" % (base, e), file=sys.stderr, flush=True)
        return False, _vps_reach_error(base, e)
    if not (isinstance(data, dict) and data.get("ok")):
        return False, "That address answered, but not like an AI-Hub dashboard."
    return True, ""


def setup_save_vps(base_url, token, path_map):
    """Connect, re-point or disconnect the optional VPS aggregation.

    An empty base url disconnects. A blank token means "keep the one you have",
    because the token is never sent to the page and so cannot be echoed back by
    the form. Nothing is stored until the box actually answers with it.
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        setup.save_config({"vps": None})
        _load_vps_config()
        return {"ok": True, "state": setup.state()}

    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    bad = _vps_url_problem(base)
    if bad:
        return {"ok": False, "error": bad}

    tok = (token or "").strip()
    if not tok:
        current = setup.load_config().get("vps")
        tok = (current or {}).get("token", "") if isinstance(current, dict) else ""
    if not tok:
        return {"ok": False, "error": "A dashboard token is required."}

    ok, err = _probe_vps(base, tok)
    if not ok:
        return {"ok": False, "error": err}

    pm = {str(k): str(v) for k, v in path_map.items()} \
        if isinstance(path_map, dict) else {}
    setup.save_config({"vps": {"base_url": base, "token": tok, "path_map": pm}})
    _load_vps_config()
    return {"ok": True, "state": setup.state()}


# ── How the app is behaving, in numbers ────────────────────────────────────
# "It gets buggy after an hour and I am not sure what makes it happen" is not a
# thing you can fix by reading code harder. These are the figures that would
# have answered it: how long the polls are actually taking, and what this
# process is holding open while they do.
_STARTED = time.time()
_timings = {}
_timings_lock = threading.Lock()
_TIMING_KEEP = 120


def _note_timing(kind, secs):
    with _timings_lock:
        series = _timings.setdefault(kind, [])
        series.append(secs)
        if len(series) > _TIMING_KEEP:
            del series[:len(series) - _TIMING_KEEP]


def _timing_summary():
    out = {}
    with _timings_lock:
        snapshot = {k: list(v) for k, v in _timings.items()}
    for kind, series in snapshot.items():
        if not series:
            continue
        ordered = sorted(series)
        out[kind] = {
            "n": len(ordered),
            "p50": round(ordered[len(ordered) // 2], 3),
            "p95": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 3),
            "max": round(ordered[-1], 3),
        }
    return out


def health():
    stats = terminal_manager.view_stats() if terminal_manager else {}
    snap = _vps_snapshot()
    online, vps_sessions = snap["online"], snap["sessions"]
    with _vps_snap_lock:
        age = time.time() - _vps_snap["ts"] if _vps_snap["ts"] else None
    return {
        "ok": True,
        "uptime": round(time.time() - _STARTED, 1),
        "held": stats,
        "timings": _timing_summary(),
        "vps": {"enabled": _vps_enabled(), "online": online,
                "sessions": len(vps_sessions),
                "snapshot_age": round(age, 1) if age is not None else None},
    }


def _log_dir():
    """Where the clip and latency logs go: ~/Library/Logs, or MTS_LOG_DIR.

    A test never writes to the user's real logs: without MTS_LOG_DIR it gets a
    throwaway folder of its own."""
    d = os.environ.get("MTS_LOG_DIR")
    if not d and setup.is_test_run():
        import tempfile
        d = tempfile.mkdtemp(prefix="mts-test-logs-")
        os.environ["MTS_LOG_DIR"] = d
    return d or os.path.join(os.path.expanduser("~"), "Library", "Logs")


CLIP_LOG = os.path.join(_log_dir(), "mattdaemon-clip.log")
_CLIP_LOG_MAX = 512 * 1024


def _clip_debug(data):
    """Append one copy-attempt event. Truncates rather than rotates: this is a
    breadcrumb trail for the last failure, not an archive."""
    try:
        if os.path.getsize(CLIP_LOG) > _CLIP_LOG_MAX:
            os.remove(CLIP_LOG)
    except OSError:
        pass
    os.makedirs(os.path.dirname(CLIP_LOG), exist_ok=True)
    with open(CLIP_LOG, "a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (time.strftime("%H:%M:%S"),
                              json.dumps(data, ensure_ascii=False)[:2000]))


SCROLL_LOG = os.path.join(_log_dir(), "mattdaemon-scroll.log")
_SCROLL_LOG_MAX = 256 * 1024


def _scroll_log(req, res):
    """One line per scroll that did not work. The page shows a small hint, and
    this is what is left to read afterwards. Truncates like the clip log."""
    try:
        if os.path.getsize(SCROLL_LOG) > _SCROLL_LOG_MAX:
            os.remove(SCROLL_LOG)
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(SCROLL_LOG), exist_ok=True)
        with open(SCROLL_LOG, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(
                {"sid": req.get("sid", ""), "lines": req.get("lines"),
                 "error": res.get("error", ""),
                 **({"why": res["why"]} if res.get("why") else {})},
                ensure_ascii=False)[:1000]))
    except OSError:
        pass


# A vps: pane is scrolled by the box's own /api/terminal/scroll, which reads
# the box pane and routes the wheel the same way scroll_session does here.
#
# An OLD box has no such route (404). For that case only, the Mac keeps a record
# of the terminal modes each vps: stream has set (the same _ModeTracker, fed
# from the relayed output), and falls back to SGR wheel reports through the
# box's /api/terminal/input - but only when that pane's terminal really reports
# the mouse on the alternate screen, which is a fullscreen app that will read
# them. Anything else is answered as a failure the page shows, never "ok" for
# reports that go nowhere. The 404 is remembered for a while so a gesture on an
# old box costs one hop, not two.
# A missing route is looked for again after _VPS_RECHECK_S, and at once after
# any box stream (re)opens - a reconnect is what a box restart, and so a box
# deploy, looks like from here. (It used to be ten minutes, which kept a freshly
# updated box on the old fallback for that long.)
_VPS_RECHECK_S = 30.0
_VPS_SCROLL_RECHECK_S = _VPS_RECHECK_S
_vps_scroll_missing = {"since": 0.0}
_vps_batch_missing = {"since": 0.0}     # the box's /api/terminal/input-batch
_vps_modes = {}                 # "vps:<id>" -> _ModeTracker of the relayed stream
_vps_born = {}                  # "vps:<id>" -> when this Mac first saw it
_vps_modes_lock = threading.Lock()


def _box_reconnected():
    """A box stream just opened: ask again about routes the box lacked."""
    _vps_scroll_missing["since"] = 0.0
    _vps_batch_missing["since"] = 0.0


def _vps_track(sid, event):
    """Feed one relayed vps: event to that pane's mode record."""
    kind = event.get("type")
    if kind not in ("output", "replay") or not event.get("data"):
        return
    try:
        raw = base64.b64decode(event["data"])
    except Exception:
        return
    tm = terminal_manager or _import_manager()
    with _vps_modes_lock:
        t = _vps_modes.get(sid)
        if t is None or kind == "replay":
            # A replay is a whole new screen from a fresh xterm.reset().
            t = _vps_modes[sid] = tm._ModeTracker()
            _vps_born.setdefault(sid, time.time())
        t.feed(raw)


def _vps_track_line(sid, raw_line):
    line = raw_line.decode("utf-8", "replace").strip() if isinstance(raw_line, bytes) else raw_line
    if not line.startswith("data: "):
        return
    try:
        _vps_track(sid, json.loads(line[6:]))
    except ValueError:
        pass


def _vps_forget(sid, hard=True):
    """A vps: session has ended: drop what this Mac kept about it.

    hard=False is the poller's tidy-up of sessions the box no longer lists. It
    leaves alone anything that may still matter: a queue with keys waiting, and
    records made after `hard` was decided (a session started a moment ago that
    the box's list did not have yet)."""
    with _vps_modes_lock:
        _vps_modes.pop(sid, None)
        _vps_born.pop(sid, None)
    with _vps_inputs_lock:
        q = _vps_inputs.get(sid)
        if q is not None and (hard or q.idle()):
            _vps_inputs.pop(sid, None)
            q.close()
    with _vps_size_cv:
        _vps_sizes.pop(sid, None)
    with _vps_scroll_lock:
        g = _vps_scroll_gate.get(sid)
        if g is not None and not g["busy"]:
            _vps_scroll_gate.pop(sid, None)


def _vps_prune(live_sids, since):
    """The poller saw the box's whole session list, asked for at `since`."""
    with _vps_modes_lock:
        known = {s for s, t in _vps_born.items() if t < since}
    with _vps_inputs_lock:
        known |= {s for s, q in _vps_inputs.items() if q.born < since}
    with _vps_size_cv:
        known |= {s for s, st in _vps_sizes.items() if st["born"] < since}
    for sid in known - set(live_sids):
        _vps_forget(sid, hard=False)


# ── Telling a window what happened to its input ───────────────────────────
# A merged stream registers a listener per vps: pane it carries. Something the
# page must hear about that is not output - typing that never reached the box -
# goes to every window showing that session.
_vps_listeners = {}             # sid -> [callable(event)]
_vps_listen_lock = threading.Lock()


def _vps_listen(sid, fn):
    with _vps_listen_lock:
        _vps_listeners.setdefault(sid, []).append(fn)


def _vps_unlisten(sid, fn):
    with _vps_listen_lock:
        fns = _vps_listeners.get(sid) or []
        if fn in fns:
            fns.remove(fn)
        if not fns:
            _vps_listeners.pop(sid, None)


def _vps_notify(sid, event):
    """True when at least one window was told."""
    with _vps_listen_lock:
        fns = list(_vps_listeners.get(sid) or [])
    told = False
    for fn in fns:
        try:
            told = fn(dict(event, sid=sid)) is not False or told
        except Exception:
            pass
    return told


# ── Typing into a vps: pane ────────────────────────────────────────────────
# The page sends a key the moment it is typed and holds back only what is
# typed while that request is out (see flushInput in index.html). On loopback
# that is a millisecond, so keys travel one per write, as typed keys. Relayed
# synchronously to the box it was the tunnel's round trip, a quarter of a
# second: keys typed meanwhile went out together, and an app reads several
# characters in one read as a PASTE ("h", "ello w", "orld" for "hello world"),
# which is where `!` stops opening bash mode and Enter stops submitting.
#
# So a vps: keystroke is acknowledged here at once and forwarded by one worker
# per session, strictly in order. Each chunk the page sent stays a chunk:
#   - to a box with /api/terminal/input-batch, everything waiting goes in one
#     request and the box writes the chunks to the pane one at a time, a few
#     milliseconds apart, so the app reads them as the separate keys they were;
#     a sequence number makes a retry after a timeout safe (the box drops a
#     batch it has already written);
#   - to an older box, one chunk per request, in order. Slower when typing
#     fast, never a paste.
# Pointer motion (Claude Code turns on any-motion tracking, so a sweep across
# the pane is one report per cell) is collapsed to the newest position while
# it waits, and wheel reports waiting together are merged into one write.
#
# A chunk the box does not take is retried - a box restart, a tunnel blip -
# for up to _INPUT_RETRY_S, each try with its own _INPUT_TIMEOUT, so the Mac
# never gives up on keys while a request of its own is still waiting on them.
# Then the page is told:
#   - the box could not be reached at all, or refused (no such session): the
#     keys certainly did not land. They are reported together with everything
#     queued behind them, which is dropped: typing that lands seconds late and
#     out of context is worse than typing that visibly did not land.
#   - a request went out and its answer never came: the keys MAY have landed.
#     They are reported as such, and the keys behind them still go, in order.
#     Their higher sequence number (or, with nothing behind them, an empty
#     fence batch) makes the box drop the stalled request if it shows up late.
#     To an older box, without sequence numbers, the same is reported.
import collections  # noqa: E402

_INPUT_RETRY_S = 6.0             # how long a batch keeps trying
_INPUT_TIMEOUT = 2.0             # one try; well inside _INPUT_RETRY_S
_INPUT_FENCE_S = 60.0            # how long a fence after a stall keeps trying
_INPUT_HOLD_S = 60.0             # how long a batch the box may have keeps its place
_INPUT_BATCH_MAX = 64            # chunks per request
_INPUT_BATCH_BYTES = 64 * 1024
_INPUT_GAP_MS = 6                # how far apart the box writes them
_INPUT_IDLE_S = 30.0             # a quiet worker thread lets go after this
_ENGINE_EPOCH = os.urandom(6).hex()    # names this engine's resize viewer
# Ctrl-C keeps what it means on a tty: typing that has not gone out yet is
# thrown away (and the page is told), and the Ctrl-C itself goes next, right
# after whatever batch is already on its way - never ahead of it, since that
# batch may be the very command it is meant to stop. Esc and Ctrl-D are
# ordinary keys and keep their place (vim's `ihello<Esc>`, Esc before a
# queued prompt).
_INTERRUPT = "\x03"
_SGR_SEQ = re.compile(r"^(?:\x1b\[<\d+;\d+;\d+[Mm])+$")
_SGR_REPORT = re.compile(r"\x1b\[<(\d+);\d+;\d+([Mm])")
_WHEEL_MERGE_MAX = 120
_PASTE_CHARS = 16               # an unmarked chunk longer than this is a paste


def _typed_keys(keys, data):
    """How many typed keys the page says a chunk is (its `keys` field, set
    when it joined single keys typed while a request was out), or 0."""
    try:
        n = int(keys or 0)
    except (TypeError, ValueError):
        return 0
    return n if 1 < n <= len(data) else 0


def _mouse_kind(data):
    """('motion', code) or ('wheel', code) for a chunk of SGR mouse reports
    that may be collapsed or merged; None for anything else."""
    if not data or not data.startswith("\x1b[<") or not _SGR_SEQ.match(data):
        return None
    reps = _SGR_REPORT.findall(data)
    codes = {int(b) for b, _ in reps}
    if len(codes) != 1:
        return None
    b = codes.pop()
    if b & 64 and not b & 128 and all(f == "M" for _, f in reps):
        return ("wheel", b)
    if b & 32 and not b & 64 and len(reps) == 1:
        return ("motion", b)
    return None


def _is_interrupt(data):
    """A chunk that is only Ctrl-C (one or a few presses)."""
    return bool(data) and len(data) <= 8 and all(c == _INTERRUPT for c in data)


def _is_report(data):
    tm = terminal_manager or _import_manager()
    return tm._is_terminal_report(data)


def _input_result(status, raw, fail, idempotent):
    if fail == "unreachable":
        return {"ok": False, "retry": True, "error": "the box could not be reached"}
    if fail == "timeout":
        return {"ok": False, "retry": idempotent, "maybe": True,
                "error": "the box did not answer in time"}
    if fail == "lost":
        return {"ok": False, "retry": idempotent, "maybe": True,
                "error": "the connection to the box broke"}
    if status in (502, 503, 504) or 520 <= status <= 530:
        # The edge answering for a box that is not there (Cloudflare: 502, 530).
        return {"ok": False, "retry": True, "error": "the box is not answering (http %d)" % status}
    if not 200 <= status < 300:
        return {"ok": False, "retry": False, "error": "vps http %d" % status}
    res = _json_or_none(raw)
    if not isinstance(res, dict):
        return {"ok": False, "retry": False, "error": "the box sent no answer"}
    if res.get("ok"):
        return {"ok": True}
    return {"ok": False, "retry": False, "stale": bool(res.get("stale")),
            "error": str(res.get("error") or "the box refused it")}


class _VpsInput:
    """One vps: session's typing, on its way to the box in order."""

    def __init__(self, sid):
        self.sid = sid
        self.real = sid[len(SID_VPS_PREFIX):]
        self.q = collections.deque()      # [mouse kind or None, data, waiter]
        self.cv = threading.Condition()
        self.thread = None
        self.busy = False
        self.closed = False
        # Every queue counts from its own epoch: a queue made again for the same
        # session (after the poller tidied an idle one away) must never reuse
        # numbers the box has already seen, or the box drops real keys as
        # repeats.
        self.epoch = os.urandom(8).hex()
        self.seq = 0
        self.fence_until = 0.0            # a stalled batch may still turn up
        self.born = time.time()
        self.unreported = None            # (chunks, error) no window has heard of
        self.held = False                 # the last batch was held, then given up
        self.stale = False                # the last batch was refused as stale
        self.stats = {"chunks": 0, "requests": 0, "collapsed": 0, "failed": 0}

    def idle(self):
        with self.cv:
            return not self.q and not self.busy

    def close(self):
        with self.cv:
            self.closed = True
            dropped = list(self.q)
            self.q.clear()
            self.cv.notify_all()
        for item in dropped:
            _settle(item, False, "the session has ended")

    def put(self, data, waiter=None, keys=None):
        kind = None if waiter else _mouse_kind(data)
        if kind is None and waiter is None and _typed_keys(keys, data) > 1:
            # Single keys the page joined while its request was out: typing,
            # counted as keys (only ever read for the Ctrl-C notice).
            kind = ("keys", _typed_keys(keys, data))
        if waiter is None and _is_interrupt(data):
            return self._put_interrupt(data)
        with self.cv:
            if self.closed:
                _settle([None, data, waiter], False, "the session has ended")
                return (1, "the session has ended")
            self.stats["chunks"] += 1
            last = self.q[-1] if self.q else None
            if (kind and kind[0] in ("motion", "wheel") and last is not None
                    and last[0] == kind) and (
                    kind[0] == "motion"
                    or last[1].count("\x1b[<") + data.count("\x1b[<") <= _WHEEL_MERGE_MAX):
                # Waiting behind something already: only the newest pointer
                # position matters, and wheel notches add up.
                last[1] = data if kind[0] == "motion" else last[1] + data
                self.stats["collapsed"] += 1
            else:
                self.q.append([kind, data, waiter])
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True,
                                               name="vps-input " + self.sid)
                self.thread.start()
            self.cv.notify()
            note, self.unreported = self.unreported, None
        return note

    def _put_interrupt(self, data):
        """Ctrl-C: drop what is queued and not yet sent, then queue the Ctrl-C
        first in line. A batch already in a request is left alone: the worker
        sends the Ctrl-C only once that one has resolved, so it never overtakes
        it and the box never writes it into the middle of it."""
        with self.cv:
            if self.closed:
                return (1, "the session has ended")
            self.stats["chunks"] += 1
            # Earlier Ctrl-Cs still waiting stay, in order: pressed twice to
            # quit Claude, it must arrive twice. The engine's own typing (with
            # a waiter) stays too. Only the user's ordinary typing goes.
            intr = [it for it in self.q if it[0] == ("interrupt",)]
            dropped = [it for it in self.q if it[2] is None and it[0] != ("interrupt",)]
            kept = [it for it in self.q if it[2] is not None]
            self.q.clear()
            self.q.extend(intr)
            self.q.append([("interrupt",), data, None])
            self.q.extend(kept)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True,
                                               name="vps-input " + self.sid)
                self.thread.start()
            self.cv.notify_all()
            note, self.unreported = self.unreported, None
        typed = [it for it in dropped if not _is_report(it[1])]
        if typed:
            # Counted as what was typed, not as characters or chunks (r5 R5-6):
            # one key is one (an arrow's escape sequence included), keys the
            # page joined are as many keys as it says, and a paste is only a
            # bracketed paste or one chunk longer than _PASTE_CHARS.
            keys = pastes = 0
            for kind, data, _ in typed:
                if kind and kind[0] == "keys":
                    keys += kind[1]
                elif data.startswith("\x1b[200~") or len(data) > _PASTE_CHARS:
                    pastes += 1
                elif data.startswith("\x1b") or len(data) == 1:
                    keys += 1
                else:
                    keys += len(data)
            parts = []
            if keys:
                parts.append("%d queued key%s" % (keys, "" if keys == 1 else "s"))
            if pastes:
                parts.append("%d queued paste%s" % (pastes, "" if pastes == 1 else "s"))
            n = keys + pastes
            self.stats["discarded"] = self.stats.get("discarded", 0) + n
            ev = {"type": "input-failed", "count": n, "discarded": True,
                  "uncertain": False,
                  "error": "%s %s discarded by Ctrl-C"
                           % (" and ".join(parts), "was" if n == 1 else "were")}
            _vps_notify(self.sid, ev)
        return note

    def _take(self):
        """What goes in the next request (called with the lock held). A Ctrl-C
        always travels alone."""
        if self.q and self.q[0][0] == ("interrupt",):
            return [self.q.popleft()]
        if not _vps_batch_ok():
            return [self.q.popleft()]
        out, size = [], 0
        while self.q and len(out) < _INPUT_BATCH_MAX:
            if self.q[0][0] == ("interrupt",):
                break
            n = len(self.q[0][1].encode("utf-8", "replace"))
            if out and size + n > _INPUT_BATCH_BYTES:
                break
            out.append(self.q.popleft())
            size += n
        return out

    def _run(self):
        while True:
            with self.cv:
                end = time.time() + _INPUT_IDLE_S
                while not self.q and not self.closed:
                    if self.fence_until:
                        break
                    left = end - time.time()
                    if left <= 0:
                        break
                    self.cv.wait(left)
                if self.closed or (not self.q and not self.fence_until):
                    self.thread = None
                    return
                batch = self._take() if self.q else []
                self.busy = True
            if not batch:
                self._fence()
                with self.cv:
                    self.busy = False
                continue
            self.held = self.stale = False
            once = batch[0][0] == ("interrupt",)
            try:
                ok, err, sure = self._deliver([d for _, d, _ in batch], once=once)
            except Exception as e:      # never let the worker die with keys queued
                ok, err, sure = False, "the engine failed to send it (%s)" % e, True
            behind = []
            with self.cv:
                self.busy = False
                # A batch held past _INPUT_HOLD_S takes the keys behind it
                # with it, as a sure failure does: the user re-types a run,
                # never a word with one character silently missing.
                if not ok and (sure or self.held) and not self.stale and not self.closed:
                    behind = list(self.q)
                    self.q.clear()
            for item in batch:
                _settle(item, ok, err)
            for item in behind:
                _settle(item, False, err)
            if ok or self.closed:
                continue
            # What the page is told counts typing; a lost pointer or focus
            # report is nothing anyone would miss.
            typed = [d for _, d, _ in batch + behind if not _is_report(d)]
            if typed and once:
                # Said plainly: the interrupt itself is what may be missing.
                after = len(typed) - 1
                msg = ("Ctrl-C did not reach the session (%s)" if sure
                       else "Ctrl-C may not have arrived (%s)") % err
                if after:
                    msg += "; %d key%s typed after it %s not sent" % (
                        after, "" if after == 1 else "s", "was" if after == 1 else "were")
                self._report(len(typed), msg, uncertain=not sure, plain=True)
            elif typed:
                self._report(len(typed), err, uncertain=not sure)

    def _deliver(self, chunks, once=False):
        """(ok, error, sure): sure is False when a request went out and its
        answer never came, so the box may have written the keys after all.

        Such a batch is NOT given up after the retry window. The box knows it by
        its number, so it is safe to send again: it keeps its place at the head
        of the queue, with the same number, and the keys typed behind it wait
        until the box has answered for it (written now, or a repeat of one it
        had). Giving it up and sending the rest used to drop one key out of the
        middle of a word after a silent network drop: "abdef" for "abcdef".
        The page is told once that the box is slow (input-failed, held), and
        only after _INPUT_HOLD_S does the batch go, taking the keys behind it
        along (self.held).

        once=True is a Ctrl-C. It is held and retried with its own number
        like any batch: the box writes a number once, so a resend can never
        be a second Ctrl-C (two quit Claude), and nothing with a higher number
        - the keys typed after it, a fence - goes until the box has answered
        for it or it has been given up. It used to be sent once and then
        fenced at once: a Ctrl-C held over 2 s in the tunnel was overtaken by
        the fence or the next keys on another connection, and the box dropped
        it as a repeat when it turned up (r5 R1). To an older box, without
        numbers, a Ctrl-C that may have gone out is never sent again."""
        self.seq += 1
        seq = self.seq
        # When this batch was first sent. The box refuses a batch from another
        # epoch that is older than typing it has already written (a stalled
        # request from a queue made before this one, turning up late).
        at = round(time.time(), 3)
        pending = list(chunks)
        start = time.time()
        deadline = start + _INPUT_RETRY_S
        delay = 0.15
        maybe_sent = False
        told = False
        while True:
            t0 = time.time()
            res, done = self._send(pending, seq, at)
            _note_input("vps", time.time() - t0)
            pending = pending[done:]
            if res.get("ok") and not pending:
                self.fence_until = 0.0 if not maybe_sent else self.fence_until
                if told:
                    # The page shows "your typing is waiting" for as long as
                    # it is held (r5 R5-2): this is what clears it.
                    _vps_notify(self.sid, {"type": "input-delivered", "held": True})
                return True, None, True
            if res.get("ok"):
                continue
            if res.get("maybe"):
                maybe_sent = True
            batched = res.get("batched", False)
            if self.closed or not res.get("retry") or time.time() + delay > deadline:
                if (maybe_sent and batched and res.get("retry") and not self.closed
                        and time.time() + delay <= start + _INPUT_HOLD_S):
                    if not told:
                        told = True
                        typed = [d for d in pending if not _is_report(d)]
                        if typed:
                            self._report(len(typed), "the box has not answered %syet; "
                                         "still trying, and what you type next waits for it"
                                         % ("for Ctrl-C " if once else ""),
                                         uncertain=True, held=True)
                    with self.cv:
                        self.cv.wait(delay)
                    delay = min(delay * 2, 1.0)
                    continue
                if maybe_sent:
                    # Keep the box from writing a stalled copy later on: the next
                    # batch's higher number does it, or a fence when none comes.
                    self.fence_until = time.time() + _INPUT_FENCE_S
                self.held = told
                # Refused as older than typing the box already has from another
                # epoch: only this batch is out of date, not what is behind it.
                self.stale = bool(res.get("stale"))
                return False, res.get("error") or "not delivered", not maybe_sent
            with self.cv:
                self.cv.wait(delay)       # close() wakes it
            delay = min(delay * 2, 1.0)

    def _send(self, chunks, seq, at=None):
        """(result, how many chunks the box took)."""
        self.stats["requests"] += 1
        if _vps_batch_ok():
            status, raw, fail = _vps_call("POST", "/api/terminal/input-batch", {
                "sid": self.real, "keys": chunks, "gap": _INPUT_GAP_MS,
                "seq": seq, "epoch": self.epoch, "at": at or round(time.time(), 3)},
                timeout=_INPUT_TIMEOUT, idempotent=True)
            if fail or status != 404:
                res = _input_result(status, raw, fail, idempotent=True)
                res["batched"] = True
                if res.get("ok"):
                    self.fence_until = 0.0    # a newer number is on the box now
                return res, (len(chunks) if res.get("ok") else 0)
            _vps_batch_missing["since"] = time.time()   # an older box
        # One chunk per request: the box writes each in one go, as typed.
        status, raw, fail = _vps_call("POST", "/api/terminal/input",
                                      {"sid": self.real, "data": chunks[0]},
                                      timeout=_INPUT_TIMEOUT)
        res = _input_result(status, raw, fail, idempotent=False)
        return res, (1 if res.get("ok") else 0)

    def _fence(self):
        """After a stall: an empty batch with the next number, so the box drops
        the stalled one if it arrives late. Tried quietly, once a second."""
        if not _vps_batch_ok() or time.time() > self.fence_until:
            self.fence_until = 0.0
            return
        self.seq += 1
        status, raw, fail = _vps_call("POST", "/api/terminal/input-batch", {
            "sid": self.real, "keys": [], "seq": self.seq, "epoch": self.epoch,
            "at": round(time.time(), 3)},
            timeout=_INPUT_TIMEOUT, idempotent=True)
        res = _input_result(status, raw, fail, idempotent=True)
        if res.get("ok") or status == 404 or (not fail and not res.get("retry")):
            self.fence_until = 0.0
            return
        with self.cv:
            self.cv.wait(1.0)

    def _report(self, count, err, uncertain=False, held=False, plain=False):
        if not held:
            self.stats["failed"] += count
        if uncertain and not held and not plain:
            err = "%s; it may still have arrived" % err
        ev = {"type": "input-failed", "count": count, "error": err, "uncertain": uncertain}
        if held:
            ev["held"] = True
        if plain:
            ev["interrupt"] = True        # the page shows the text as it is
        if not _vps_notify(self.sid, ev) and not held:
            with self.cv:
                prev = self.unreported[0] if self.unreported else 0
                self.unreported = (prev + count, err)


def _settle(item, ok, err):
    """Tell whoever waits on a queued chunk (an engine call, not a page)."""
    waiter = item[2] if len(item) > 2 else None
    if waiter is not None:
        waiter["result"] = {"ok": True} if ok else {"ok": False, "error": err or "not delivered"}
        waiter["done"].set()


_vps_inputs = {}                # sid -> _VpsInput
_vps_inputs_lock = threading.Lock()


def _vps_batch_ok():
    return time.time() - _vps_batch_missing["since"] > _VPS_RECHECK_S


def _vps_input(full_sid, data, keys=None):
    """Queue typing for a vps: pane; the answer the page gets at once.
    keys: how many typed keys the page joined into this chunk, if it did."""
    if not full_sid[len(SID_VPS_PREFIX):]:
        return {"ok": False, "error": "no such session"}
    if not isinstance(data, str) or not data:
        return {"ok": True}
    with _vps_inputs_lock:
        q = _vps_inputs.get(full_sid)
        if q is None or q.closed:
            q = _vps_inputs[full_sid] = _VpsInput(full_sid)
    note = q.put(data, keys=keys)
    res = {"ok": True, "queued": True}
    if note:
        res.update(undelivered=note[0], error=note[1])
    return res


def _vps_input_wait(full_sid, data, timeout=30.0):
    """Type into a vps: pane from the engine itself (a brief, a prompt, the
    old-box wheel fallback) through the SAME ordered queue as the page's keys,
    and wait until the box has it. Returns {"ok": ...} like _vps_post did."""
    if not full_sid.startswith(SID_VPS_PREFIX):
        full_sid = SID_VPS_PREFIX + full_sid
    if not full_sid[len(SID_VPS_PREFIX):]:
        return {"ok": False, "error": "no such session"}
    waiter = {"done": threading.Event(), "result": None}
    with _vps_inputs_lock:
        q = _vps_inputs.get(full_sid)
        if q is None or q.closed:
            q = _vps_inputs[full_sid] = _VpsInput(full_sid)
    q.put(data, waiter=waiter)
    if not waiter["done"].wait(timeout):
        return {"ok": False, "error": "the box did not take it in time"}
    return waiter["result"]


# ── Sizing a vps: pane ─────────────────────────────────────────────────────
# Every visible pane reports its size: on change, and every 4 s otherwise so
# the box (which forgets a report after 6 s) keeps sizing the window to it.
# Relayed one for one, that was a tunnel round trip per pane every 4 s, and the
# page waited on each. Now the Mac answers at once and keeps the reports
# itself; the box hears the smallest of this Mac's viewers when that changes,
# and otherwise only the refresh that keeps its own report alive. An unchanged
# heartbeat is not forwarded.
_VPS_SIZE_TTL = 6.0              # the box's SIZE_TTL; a Mac viewer lasts as long
_VPS_SIZE_REFRESH = 4.5          # under the box's TTL, with room for the hop
_vps_sizes = {}                  # sid -> {"viewers": {v: (cols, rows, ts)}, "sent", "at", "born"}
_vps_size_cv = threading.Condition()
_vps_size_thread = [None]
_vps_size_stats = {"reports": 0, "forwarded": 0}


def _vps_size_want(st, now):
    live = [(c, r) for c, r, ts in st["viewers"].values() if now - ts < _VPS_SIZE_TTL]
    if not live:
        return None
    return (min(c for c, _ in live), min(r for _, r in live))


def _vps_resize(full_sid, cols, rows, viewer=""):
    try:
        cols = max(1, int(cols))
        rows = max(1, int(rows))
    except (TypeError, ValueError):
        return {"ok": False, "error": "cols and rows must be numbers"}
    now = time.time()
    with _vps_size_cv:
        _vps_size_stats["reports"] += 1
        st = _vps_sizes.get(full_sid)
        if st is None:
            st = _vps_sizes[full_sid] = {"viewers": {}, "sent": None, "at": 0.0, "born": now}
        st["viewers"][str(viewer or "-")] = (cols, rows, now)
        want = _vps_size_want(st, now)
        if want != st["sent"]:
            _vps_size_cv.notify()
        if _vps_size_thread[0] is None:
            _vps_size_thread[0] = threading.Thread(target=_vps_size_run, daemon=True,
                                                   name="vps-resize")
            _vps_size_thread[0].start()
    return {"ok": True, "queued": True, "cols": want[0], "rows": want[1]}


def _vps_size_run():
    """Decides what each pane's box window should hear; one forward per pane
    at a time, each on its own thread, so a pane whose hop stalls never holds
    up another pane's resize."""
    quiet_since = time.time()
    while True:
        jobs = []
        with _vps_size_cv:
            now = time.time()
            for sid, st in list(_vps_sizes.items()):
                want = _vps_size_want(st, now)
                if want is None:
                    if not st.get("inflight"):
                        _vps_sizes.pop(sid, None)    # nobody is looking any more
                    continue
                if st.get("inflight") or now < st.get("retry_at", 0.0):
                    continue
                if want != st["sent"] or now - st["at"] >= _VPS_SIZE_REFRESH:
                    st["sent"], st["at"], st["inflight"] = want, now, True
                    jobs.append((sid, want))
            if not jobs:
                if not _vps_sizes and now - quiet_since > 30:
                    _vps_size_thread[0] = None
                    return
                _vps_size_cv.wait(0.25)
                continue
            quiet_since = now
        for sid, want in jobs:
            threading.Thread(target=_vps_size_forward, args=(sid, want), daemon=True,
                             name="vps-resize " + sid).start()


def _vps_size_forward(sid, want):
    cols, rows = want
    res = _vps_post("/api/terminal/resize", {
        "sid": sid[len(SID_VPS_PREFIX):], "cols": cols, "rows": rows,
        "viewer": "mattdaemon-" + _ENGINE_EPOCH})
    with _vps_size_cv:
        _vps_size_stats["forwarded"] += 1
        st = _vps_sizes.get(sid)
        if st is not None:
            st["inflight"] = False
            if not res.get("ok"):
                # Not taken: try again soon, not at the next 4.5 s refresh.
                st["sent"] = None
                st["retry_at"] = time.time() + 0.5
        _vps_size_cv.notify()


# ── Scrolling a vps: pane ──────────────────────────────────────────────────
# One request in flight per pane, here as in the page: a gesture that arrives
# while one is out (another window, a page that did not wait) is added to the
# next one rather than queued behind it as a request of its own.
_vps_scroll_gate = {}           # sid -> {"busy", "lines", "body"}
_vps_scroll_lock = threading.Lock()


def _vps_scroll(full_sid, body):
    try:
        n = int(body.get("lines", 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "lines must be a number"}
    with _vps_scroll_lock:
        g = _vps_scroll_gate.get(full_sid)
        if g is None:
            g = _vps_scroll_gate[full_sid] = {"busy": False, "lines": 0, "body": None}
        if g["busy"]:
            if g["lines"] and (g["lines"] > 0) != (n > 0):
                g["lines"] = 0          # turning round starts afresh
            g["lines"] += n
            g["body"] = body
            return {"ok": True, "merged": True, "lines": abs(n)}
        g["busy"] = True
    try:
        res = _vps_scroll_once(full_sid, body)
    except Exception:
        with _vps_scroll_lock:
            g["busy"] = False
        raise
    # What arrived meanwhile goes next, as one request, without holding up
    # this answer (the page waits on it before its own next scroll).
    with _vps_scroll_lock:
        if not g["lines"]:
            g["busy"] = False
            return res
    threading.Thread(target=_vps_scroll_drain, args=(full_sid, g), daemon=True).start()
    return res


def _vps_scroll_drain(full_sid, g):
    while True:
        with _vps_scroll_lock:
            more, b2 = g["lines"], g["body"]
            g["lines"], g["body"] = 0, None
            if not more:
                g["busy"] = False     # in the same hold as the look: nothing strands
                return
        try:
            _vps_scroll_once(full_sid, dict(b2, lines=more))
        except Exception:
            pass


# What a scroll that did not reach the box says on the pane. It used to show
# the socket's own words ("vps unreachable: [Errno 61] Connection refused");
# those stay in the answer as `detail`, for the scroll log.
_VPS_SCROLL_FAIL = {
    "unreachable": "the VPS could not be reached",
    "timeout": "the VPS did not answer in time",
    "lost": "the connection to the VPS broke",
}


def _vps_scroll_friendly(res):
    if res.get("ok"):
        return res
    why = _VPS_SCROLL_FAIL.get(res.get("failure"))
    status = res.get("status") or 0
    if why is None and (status in (502, 503, 504) or 520 <= status <= 530):
        why = "the VPS is not answering (http %s)" % status
    if why is None:
        return res
    return dict(res, error=why, detail=res.get("error"))


def _vps_scroll_once(full_sid, body):
    if time.time() - _vps_scroll_missing["since"] > _VPS_SCROLL_RECHECK_S:
        res = _vps_post("/api/terminal/scroll", body)
        if res.get("ok") or "http 404" not in str(res.get("error", "")):
            return _vps_scroll_friendly(res)
        _vps_scroll_missing["since"] = time.time()
    # An old box, without the route.
    try:
        n = int(body.get("lines", 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "lines must be a number"}
    if not n:
        return {"ok": True, "copyMode": False}
    with _vps_modes_lock:
        t = _vps_modes.get(full_sid)
        modes = dict(t.modes) if t else {}
    srow = None
    if _vps_modes_verdict(modes) is None:
        srow = _vps_row_for_scroll(full_sid)
    decision = _vps_old_box_wheel(modes, srow)
    if not decision["wheel"]:
        return {"ok": False, "why": decision["why"],
                "error": "the box is too old to scroll this pane "
                         "(no /api/terminal/scroll); deploy the box update"}
    tm = terminal_manager or _import_manager()
    n = max(-tm.SCROLL_MAX_APP, min(tm.SCROLL_MAX_APP, n))
    col = tm._cell(body.get("col"), 999) if body.get("col") is not None else 40
    row = tm._cell(body.get("row"), 999) if body.get("row") is not None else 12
    # Behind any typing still on its way, never ahead of it.
    res = _vps_input(full_sid, tm._wheel_reports(n, col, row))
    if res.get("ok"):
        return {"ok": True, "route": "app-mouse", "lines": abs(n),
                "copyMode": False, "via": "input (old box)", "why": decision["why"]}
    return res


# An old box sends no mode preamble with its replay, so once its 32 KB ring has
# wrapped past the app's ESC[?1049h / ESC[?1000h a reconnected Mac has seen no
# modes at all for the pane, and refusing on that alone left every fullscreen
# Claude on such a box unscrollable. What the Mac does still have is the box's
# own row for the session: tmux's foreground command. Claude Code is a
# fullscreen app with the mouse on, so for it the wheel goes in as wheel
# reports, as it would with the modes in hand. Modes that ARE known always win:
# a stream that showed the normal screen, or the mouse turned off, is refused
# whatever the row says. Codex is refused: it runs inline on the normal screen
# (its transcript view takes arrows, not the mouse), so wheel reports would land
# in its input as text. So would they in a shell, an editor or anything else.
_VPS_ROW_FETCH_TIMEOUT = 4.0


def _vps_modes_verdict(modes):
    """True: the relayed stream shows an app that owns the mouse. False: it
    shows one that does not (the normal screen, or the mouse off). None: it
    has not said - an old box's wrapped ring, or no stream yet."""
    alt = modes.get(1049)
    mouse = [modes.get(m) for m in (1000, 1002, 1003)]
    mouse_on = any(mouse)
    if alt and mouse_on:
        return True
    if alt is False or (not mouse_on and any(v is False for v in mouse)):
        return False
    return None


def _vps_cmd_is_claude(cmd):
    """tmux's foreground command is Claude Code: `claude`, or the version number
    it renames its process to (e.g. "2.1.199"). A bare `node` is not enough: it
    is as often a build or a dev server as a Claude install."""
    cmd = (cmd or "").strip().lower()
    if not cmd:
        return False
    tm = terminal_manager or _import_manager()
    return cmd == "claude" or tm._looks_like_version(cmd)


def _vps_old_box_wheel(modes, row):
    """Whether an old box's pane gets the wheel as SGR wheel reports through
    /input: {"wheel": bool, "why": str}. Pure; the caller fetches `row` (the
    box's session row) and only needs to when the modes have not said."""
    known = _vps_modes_verdict(modes)
    if known is True:
        return {"wheel": True, "why": "modes: alternate screen with the mouse on"}
    if known is False:
        return {"wheel": False, "why": "modes: normal screen or mouse off"}
    if not row:
        return {"wheel": False, "why": "modes unknown and no session row"}
    cmd = (row.get("cmd") or "").strip()
    if _vps_cmd_is_claude(cmd):
        return {"wheel": True, "why": "modes unknown; foreground is Claude (cmd=%s, agent=%s)"
                                      % (cmd, row.get("agent") or "-")}
    return {"wheel": False, "why": "modes unknown; foreground cmd=%s is not Claude"
                                   % (cmd or "-")}


def _vps_row_for_scroll(full_sid):
    """The box's row for a vps: session, as fresh as it can be had.

    The poller's snapshot while it is current. Once that has gone stale (no
    answer for _VPS_STALE) its foreground command may no longer be true, so
    the box is asked again: it has just answered /scroll with a 404, so it is
    there to ask. None if the row cannot be had."""
    snap = _vps_snapshot()
    if snap["online"]:
        for r in snap["sessions"]:
            if r.get("id") == full_sid:
                return r
    status, res = _vps_get_full("/api/terminal/sessions", timeout=_VPS_ROW_FETCH_TIMEOUT)
    if not (status == 200 and isinstance(res, dict) and res.get("ok")):
        return None
    real = full_sid[len(SID_VPS_PREFIX):] if full_sid.startswith(SID_VPS_PREFIX) else full_sid
    for r in res.get("sessions") or []:
        if r.get("id") == real:
            return dict(r, realid=real, id=full_sid, host="vps")
    return None


# ── Typing latency, logged for a week's look-back ──────────────────────────
# "Sometimes I type and nothing shows, then it all lands at once" happens on Mac
# and box sessions alike, and nothing on screen says where the time went: the
# page, this process, the hop to the box, or the Mac paging the lot out to swap.
# So each open page reports a minute of figures and this appends them, with this
# process's own side and the Mac's memory state, one JSON line per minute.
# `server.py --latency-report` reads it back.
LAT_LOG = os.path.join(_log_dir(), "mattdaemon-latency.log")
_LAT_LOG_MAX = 20 * 1024 * 1024      # then rotate once to .1 - about a month
_input_window = {"local": [], "vps": []}   # this minute's input-call seconds
_input_window_lock = threading.Lock()
_mem_last = {"pageins": None, "swapins": None}


def _note_input(host, secs):
    """One input call's time in this process, for health and for the log."""
    _note_timing("input_" + host, secs)
    with _input_window_lock:
        w = _input_window[host]
        if len(w) < 5000:
            w.append(secs)


def _lat_stats(values, scale=1.0):
    """p50/p95/max/n plus how many crossed 1s and 3s, in ms."""
    vals = sorted(v * scale for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    return {"n": len(vals),
            "p50": round(vals[len(vals) // 2]),
            "p95": round(vals[min(len(vals) - 1, int(len(vals) * 0.95))]),
            "max": round(vals[-1]),
            "over1s": sum(1 for v in vals if v >= 1000),
            "over3s": sum(1 for v in vals if v >= 3000)}


def _mem_snapshot():
    """Swap in use and how much paging happened since the last line. Cheap:
    two sysctl/vm_stat calls a minute. Empty off macOS."""
    out = {}
    try:
        sw = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True,
                            text=True, timeout=3).stdout
        m = re.search(r"used = ([\d.]+)M", sw)
        if m:
            out["swap_used_mb"] = round(float(m.group(1)))
        lvl = subprocess.run(["sysctl", "-n", "kern.memorystatus_level"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        if lvl.isdigit():
            out["mem_free_pct"] = int(lvl)
        vs = subprocess.run(["vm_stat"], capture_output=True, text=True,
                            timeout=3).stdout
        for key, label in (("pageins", "Pageins"), ("swapins", "Swapins")):
            m = re.search(label + r":\s+(\d+)", vs)
            if not m:
                continue
            now = int(m.group(1))
            if _mem_last[key] is not None:
                out[key + "_per_min"] = max(0, now - _mem_last[key])
            _mem_last[key] = now
    except Exception:
        pass
    return out


def record_latency(data):
    """Append one minute from one page. Never raises."""
    try:
        with _input_window_lock:
            server_in = {h: _lat_stats(v, 1000.0) for h, v in _input_window.items()}
            for v in _input_window.values():
                v.clear()
        line = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "page": str(data.get("page", "main"))[:20],
            "focus": bool(data.get("focus")),
            "panes": int(data.get("panes") or 0),
            "keys": int(data.get("keys") or 0),
            "echo": {h: _lat_stats((data.get("echo") or {}).get(h) or [])
                     for h in ("local", "vps")},
            "post": {h: _lat_stats((data.get("post") or {}).get(h) or [])
                     for h in ("local", "vps")},
            "server_input": server_in,
            "loop_lag_max": round(float(data.get("lagMax") or 0)),
            "stream": {k: int((data.get("stream") or {}).get(k) or 0)
                       for k in ("stalls", "reconnects", "desyncs", "ended", "noecho", "stale")},
            "mem": _mem_snapshot(),
        }
        try:
            if os.path.getsize(LAT_LOG) > _LAT_LOG_MAX:
                os.replace(LAT_LOG, LAT_LOG + ".1")
        except OSError:
            pass
        os.makedirs(os.path.dirname(LAT_LOG), exist_ok=True)
        with open(LAT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, separators=(",", ":")) + "\n")
    except Exception:
        pass


def latency_report(days=7, path=None):
    """Read the log back: per day, then the worst minutes and what the Mac was
    doing in them. Returns the text."""
    path = path or LAT_LOG
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S",
                           time.localtime(time.time() - days * 86400))
    rows = []
    for p in (path + ".1", path):
        try:
            with open(p, encoding="utf-8") as fh:
                for raw in fh:
                    try:
                        r = json.loads(raw)
                    except ValueError:
                        continue
                    if r.get("ts", "") >= cutoff:
                        rows.append(r)
        except OSError:
            continue
    if not rows:
        return "No latency data in the last %d days (%s)." % (days, path)

    def pool(rs, *keys):
        """Re-pool per-minute stats: n-weighted p50, worst p95/max, summed counts."""
        stats = [s for s in (_dig(r, keys) for r in rs) if s]
        if not stats:
            return None
        n = sum(s["n"] for s in stats)
        return {"n": n,
                "p50": round(sum(s["p50"] * s["n"] for s in stats) / n),
                "p95": max(s["p95"] for s in stats),
                "max": max(s["max"] for s in stats),
                "over1s": sum(s.get("over1s", 0) for s in stats),
                "over3s": sum(s.get("over3s", 0) for s in stats)}

    def fmt(s):
        if not s:
            return "-"
        return "p50 %4dms  p95 %5dms  max %6dms  >1s %3d  >3s %3d  (n %d)" % (
            s["p50"], s["p95"], s["max"], s["over1s"], s["over3s"], s["n"])

    out = ["Mattdaemon typing latency - last %d days, %d minutes logged" % (days, len(rows)), ""]
    by_day = {}
    for r in rows:
        by_day.setdefault(r["ts"][:10], []).append(r)
    for day in sorted(by_day):
        rs = by_day[day]
        out.append(day)
        out.append("  echo  mac   " + fmt(pool(rs, "echo", "local")))
        out.append("  echo  vps   " + fmt(pool(rs, "echo", "vps")))
        out.append("  post  mac   " + fmt(pool(rs, "post", "local")))
        out.append("  post  vps   " + fmt(pool(rs, "post", "vps")))
        out.append("  server vps  " + fmt(pool(rs, "server_input", "vps")))
        lag = [r.get("loop_lag_max", 0) for r in rs]
        swap = [(r.get("mem") or {}).get("swap_used_mb", 0) for r in rs]
        st = {k: sum((r.get("stream") or {}).get(k, 0) for r in rs)
              for k in ("stalls", "reconnects", "desyncs", "ended", "noecho", "stale")}
        out.append("  page froze >1s: %d min   worst freeze %dms   swap max %dMB"
                   % (sum(1 for x in lag if x >= 1000), max(lag or [0]), max(swap or [0])))
        out.append("  stream: %(stalls)d stalls, %(reconnects)d reconnects, "
                   "%(desyncs)d desyncs, %(ended)d sources ended, %(noecho)d deaf panes healed, "
                   "%(stale)d stale backlogs skipped" % st)
        out.append("")

    # The minutes that felt bad, and what else was true in them. This is the
    # part that says whether to fix the app or close the dev server.
    def worst_echo(r):
        return max(((r.get("echo") or {}).get(h) or {}).get("max", 0)
                   for h in ("local", "vps"))
    bad = sorted((r for r in rows if worst_echo(r) >= 1000),
                 key=worst_echo, reverse=True)
    out.append("Slow minutes (an echo over 1s): %d of %d" % (len(bad), len(rows)))
    if bad:
        froze = sum(1 for r in bad if r.get("loop_lag_max", 0) >= 1000)
        paging = sum(1 for r in bad if (r.get("mem") or {}).get("swapins_per_min", 0) >= 1000)
        restream = sum(1 for r in bad if sum((r.get("stream") or {}).values()) > 0)
        slowpost = sum(1 for r in bad
                       if max((((r.get("post") or {}).get(h) or {}).get("max", 0))
                              for h in ("local", "vps")) >= 1000)
        out.append("  of those: page itself froze %d, heavy swapping %d, "
                   "stream re-opened %d, input POST slow %d"
                   % (froze, paging, restream, slowpost))
        out.append("")
        out.append("  worst 10:")
        for r in bad[:10]:
            mem = r.get("mem") or {}
            out.append("   %s  echo %6dms  freeze %5dms  swapins/min %6s  post-max %s  stream %s"
                       % (r["ts"], worst_echo(r), r.get("loop_lag_max", 0),
                          mem.get("swapins_per_min", "?"),
                          max((((r.get("post") or {}).get(h) or {}).get("max", 0))
                              for h in ("local", "vps")),
                          sum((r.get("stream") or {}).values())))
    return "\n".join(out)


def _dig(d, keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


class TerminalHandler(BaseHTTPRequestHandler):
    # Quiet by default; the request log is noise for a local app.
    def log_message(self, fmt, *args):
        pass

    # ── who may call ──

    def _untrusted(self, state_changing):
        """Why this request may not go ahead, or None if it may.

        Loopback is the only boundary this server has, and a browser lets any
        web page send requests to 127.0.0.1. So: the Host must be a loopback
        name (a DNS-rebound page carries its own), and a request that changes
        state must come from one of this app's own pages - an Origin naming a
        port this process listens on - or from no page at all (the native app,
        curl). A no-cors GET carries no Origin, so for those Sec-Fetch-Site
        (and the Referer, for a same-site page on another local port) decide.
        """
        host = _host_name(self.headers.get("Host"))
        if host and host not in _LOOPBACK_NAMES:
            return "host %s is not this machine" % host
        if not state_changing:
            return None
        own = _own_origins(self.server.server_address[1])
        origin = self.headers.get("Origin")
        if origin is not None:
            return None if origin.strip().rstrip("/").lower() in own else (
                "origin %s is not this app" % origin)
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site == "cross-site":
            return "a request from another site"
        if site == "same-site":
            ref = urlparse(self.headers.get("Referer") or "")
            if ("%s://%s" % (ref.scheme, ref.netloc)).lower() not in own:
                return "a request from another local page"
        # No Origin and no Sec-Fetch-Site (an older WebKit, a plain form or
        # link from a page): a Referer is then the only word on who sent it,
        # and one naming any other page is refused. No Referer at all is
        # still the native app or curl.
        if not site and self.headers.get("Referer"):
            ref = urlparse(self.headers.get("Referer"))
            if ("%s://%s" % (ref.scheme, ref.netloc)).lower() not in own:
                return "a request from another page"
        return None

    def _refused(self, state_changing):
        """True (and a 403 already sent) when _untrusted says no."""
        why = self._untrusted(state_changing)
        if why is None:
            return False
        self._json(403, {"ok": False, "error": "forbidden: " + why})
        return True

    # ── response helpers ──

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, filepath, content_type):
        try:
            with open(filepath, "rb") as f:
                content = f.read()
        except (FileNotFoundError, IsADirectoryError):
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _blocked_by_setup(self):
        """True (and a 403 already sent) when setup has not been finished.

        The page gates itself, so this is the backstop: nothing may open a shell
        on this machine until a folder has been chosen and a Claude login has
        been established. The sign-in session itself is started server-side by
        /api/setup/login, which is why that route bypasses this.
        """
        if setup.is_complete():
            return False
        self._json(403, {"ok": False, "needsSetup": True,
                         "error": "Finish setting up Mattdaemon first."})
        return True

    def _discard_body(self):
        left = min(int(self.headers.get("Content-Length", 0) or 0), 64 * 1024 * 1024)
        while left > 0:
            chunk = self.rfile.read(min(left, 65536))
            if not chunk:
                break
            left -= len(chunk)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_error(400, "Invalid JSON")
            return None
        # Every route reads its fields with data.get(...): a list, a number or
        # a string is a bad request, not a crash in the handler.
        if not isinstance(data, dict):
            self._json(400, {"ok": False, "error": "the body must be a JSON object"})
            return None
        return data

    # ── GET ──

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if self._refused(state_changing=path in _STATE_GETS):
            return

        if path == "/":
            self._serve_file(os.path.join(STATIC_DIR, "index.html"),
                             "text/html; charset=utf-8")
            return

        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return

        # The AI-Hub agents for the sidebar's Agents panel, from the box.
        if path == "/api/agents/roster":
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, _public_roster(agent_roster(qs.get("refresh", ["0"])[0] == "1")))
            return
        if path == "/api/agents/connections":
            self._json(200, agent_connections_view())
            return
        if path == "/api/collab/rooms":
            self._json(200, collab_view())
            return
        if path == "/api/collab/thread":
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, collab_thread(qs.get("room", [""])[0], qs.get("after", ["0"])[0]))
            return
        if path == "/api/collab/bridge":
            self._json(200, bridge_view())
            return

        if path == "/api/window/port":
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, window_port(qs.get("sid", [""])[0]))
            return

        # ── updates ── (before the setup gate: a half-set-up copy may still update)
        if path == "/api/update/status":
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, updater.status(force=qs.get("force", ["0"])[0] == "1",
                                           cached=qs.get("cached", ["0"])[0] == "1"))
            return
        if path == "/api/update/box":
            self._json(200, box_version())
            return
        # The status hooks in ~/.claude against the ones this app carries.
        if path == "/api/browser/status":
            self._json(200, browserbridge.status())
            return
        if path == "/api/hooks/status":
            try:
                self._json(200, hookinstall.status(HOOKS_SRC))
            except Exception as e:
                self._json(200, {"state": "error", "error": str(e)})
            return

        if path == "/api/setup/state":
            qs = parse_qs(urlparse(self.path).query)
            force = qs.get("force", [""])[0] in ("1", "true", "yes")
            self._json(200, setup.state(force_auth=force))
            return
        if path == "/api/setup/browse":
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, setup.list_dirs(qs.get("path", ["~"])[0]))
            return

        if path == "/api/terminal/stream":
            self._stream_terminal()
            return
        if path == "/api/terminal/stream-multi":
            self._stream_multi()
            return
        if path == "/api/terminal/sessions":
            t0 = time.time()
            payload = _merged_sessions()
            _note_timing("sessions", time.time() - t0)
            self._json(200, payload)
            return
        if path == "/api/terminal/lifeboat":
            self._json(200, lifeboat_state())
            return
        if path == "/api/terminal/agents":
            agents = terminal_manager.agent_list()
            box = _vps_agent_names()
            for a in agents:
                a["onVps"] = a["name"] in box
            self._json(200, {"ok": True, "agents": agents})
            return
        if path == "/api/terminal/states":
            t0 = time.time()
            payload = _merged_states()
            _note_timing("states", time.time() - t0)
            self._json(200, payload)
            return
        if path == "/api/terminal/health":
            self._json(200, health())
            return
        if path == "/api/terminal/worktrees":
            # dirty=1 costs a `git status` per worktree, so the sidebar's poll
            # leaves it off and only a deliberate check asks for it.
            qs = parse_qs(urlparse(self.path).query)
            want_dirty = (qs.get("dirty", [""])[0] or "") == "1"
            self._json(200, _merged_worktrees(with_dirty=want_dirty))
            return
        if path == "/api/terminal/worktree/status":
            qs = parse_qs(urlparse(self.path).query)
            wid = (qs.get("id", [""])[0] or "").strip()
            if wid.startswith(SID_VPS_PREFIX):
                if not _vps_enabled():
                    self._json(404, {"ok": False, "error": "vps not configured"})
                    return
                self._json(200, _vps_get("/api/terminal/worktree/status?id=%s"
                                         % _split_sid(wid)[1]) or
                           {"ok": False, "error": "vps unreachable"})
                return
            self._json(200, terminal_manager.worktree_status(wid))
            return
        if path == "/api/terminal/worktree/stale":
            self._json(200, _merged_stale())
            return
        if path == "/api/terminal/repos":
            self._json(200, _merged_repos())
            return
        if path == "/api/terminal/github/repos":
            # This Mac's credential store only. Nothing of the token reaches the
            # page - it is read, used, and dropped inside this process.
            self._json(200, terminal_manager.github_repos())
            return
        if path == "/api/terminal/plan":
            self._serve_plan()
            return
        if path == "/api/terminal/file":
            self._serve_artifact()
            return

        self._json(404, {"error": "not found"})

    def _serve_artifact(self):
        """Serve a file a session produced, for the browser to show.

        The path arrives either from a session's @webfile stamp (shared/term-show)
        or from a term-link URL clicked in the terminal. Either way the page
        hands this URL to your default browser rather than opening it itself. A local file must resolve
        inside the repo the app was started on - the terminal can reach the whole
        disk, but this endpoint has no reason to. A vps: session's file lives on
        the box, so that one is fetched from the box's own endpoint, which also
        keeps its auth token out of the page."""
        qs = parse_qs(urlparse(self.path).query)
        rel = (qs.get("path", [""])[0] or "").strip()

        if qs.get("host", [""])[0] == "vps":
            data = _vps_get_bytes(
                "/api/terminal/file?path=" + urllib.request.quote(rel))
            if data is None:
                self._json(502, {"ok": False, "error": "file unreachable on the box"})
                return
            self.send_response(200)
            self.send_header("Content-Type", _ctype_for(rel))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        root = os.path.realpath(terminal_manager.START_DIR)
        # An absolute path wins the join, which is what @webfile stamps carry.
        target = os.path.realpath(os.path.join(root, rel))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            self._json(404, {"ok": False, "error": "no such file under " + root})
            return
        self._serve_file(target, _ctype_for(target))

    def _serve_plan(self):
        """Serve a visual-plan HTML file, for the browser to show.

        The path comes from a session's @webplan stamp, written by
        shared/term-plan when /farm produces a plan, and is restricted to
        *.html under the repo's plans/ directory. A vps: session's plan lives
        on the box, so that one is fetched from the same endpoint there rather
        than looked for locally - the Mac clone may not have it at all."""
        qs = parse_qs(urlparse(self.path).query)
        rel = (qs.get("path", [""])[0] or "").strip()

        if qs.get("host", [""])[0] == "vps":
            data = _vps_get_bytes(
                "/api/terminal/plan?path=" + urllib.request.quote(rel))
            if data is None:
                self._json(502, {"ok": False, "error": "plan unreachable on the box"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        root = terminal_manager.START_DIR
        plans_root = os.path.realpath(os.path.join(root, "plans"))
        target = os.path.realpath(os.path.join(root, rel))
        if (not target.startswith(plans_root + os.sep)
                or not target.endswith(".html")
                or not os.path.isfile(target)):
            self._json(404, {"ok": False, "error": "not a plan file"})
            return
        self._serve_file(target, "text/html; charset=utf-8")

    def _serve_static(self, rel):
        # Path-traversal-safe: the resolved file must stay under static/.
        target = os.path.realpath(os.path.join(STATIC_DIR, rel))
        root = os.path.realpath(STATIC_DIR)
        if not (target == root or target.startswith(root + os.sep)):
            self._json(404, {"error": "not found"})
            return
        if not os.path.isfile(target):
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"not found")
            return
        self._serve_file(target, _ctype_for(target))

    def _stream_terminal(self):
        """Stream a session's output as Server-Sent Events.

        Mirrors the dashboard: if no sid is given, a fresh session is started
        and its id is announced as the first event so the client knows what it
        got. X-Accel-Buffering: no keeps any reverse proxy from buffering the
        stream (harmless when there is none)."""
        qs = parse_qs(urlparse(self.path).query)
        sid = qs.get("sid", [None])[0]

        # A vps: sid streams from the box; we just relay its bytes.
        host, real = _split_sid(sid)
        if host == "vps":
            if not real:
                self._json(400, {"ok": False, "error": "no session id"})
                return
            self._stream_vps(real, sid)
            return

        if not sid:
            if self._blocked_by_setup():
                return
            result = terminal_manager.start_session()
            if not result.get("ok"):
                self._json(500, result)
                return
            sid = result["session"]["id"]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            self.wfile.write(
                f"data: {json.dumps({'type': 'session', 'sid': sid})}\n\n".encode())
            self.wfile.flush()
            for chunk in terminal_manager.stream_session_output(sid):
                self.wfile.write(chunk.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client went away; the tmux session stays alive

    # How many sessions one merged connection will carry. The grid tops out at
    # four panes; the slack is for a pop-out window's session still being listed
    # while the grid rearranges itself around its absence.
    MULTI_MAX = 8

    def _stream_multi(self):
        """Stream several sessions down one connection, each event tagged.

        The grid shows up to four sessions at once and a browser gives an origin
        about six connections in total. One stream per pane would spend nearly
        all of them on output, leaving the polls and - worse - the per-keystroke
        POSTs queued behind them, which reads as a terminal that lags while you
        type. Pop-out windows make it certain rather than likely: they are more
        pages against the same cap. So the panes share one connection.

        Each session gets its own pump thread rather than being read round-robin,
        because the per-session generators block: one quiet session would
        otherwise hold up every busy one behind it.
        """
        qs = parse_qs(urlparse(self.path).query)
        raw = qs.get("sids", [""])[0]
        sids, seen = [], set()
        for sid in (raw.split(",") if raw else []):
            sid = sid.strip()
            # Dedupe: the same session in two panes would mean two views of one
            # shell competing over its size.
            if sid and sid not in seen:
                seen.add(sid)
                sids.append(sid)
        sids = sids[:self.MULTI_MAX]
        if not sids:
            self._json(400, {"error": "no sids"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        merged = queue.Queue(maxsize=1024)
        stop = threading.Event()
        holds = {sid: {} for sid in sids}   # sid -> {"up": the box stream a relay reads}
        listeners = []

        def pump(sid):
            """One session into the shared queue until told to stop."""
            source = _session_event_source(sid, stop=stop, hold=holds[sid])
            try:
                for event in source:
                    if stop.is_set():
                        break
                    # A relayed vps: event has no birth time of its own; the
                    # moment it reached this Mac is the closest thing to one.
                    if event.get("type") == "output" and "t" not in event:
                        event = dict(event, t=int(time.time() * 1000))
                    # Never block for good on a full queue: if the client has
                    # gone, `stop` is the only thing that will ever free it.
                    while not stop.is_set():
                        try:
                            merged.put((sid, event), timeout=0.5)
                            break
                        except queue.Full:
                            continue
            except Exception:
                pass
            finally:
                source.close()
                try:
                    merged.put((sid, None), timeout=0.5)
                except queue.Full:
                    pass

        for sid in sids:
            threading.Thread(target=pump, args=(sid,), daemon=True,
                             name="stream-pump " + sid).start()
            if _split_sid(sid)[0] == "vps":
                # Typing that did not reach the box is told to this window.
                def tell(event, s=sid):
                    try:
                        merged.put_nowait((s, event))
                        return True
                    except queue.Full:
                        return False
                _vps_listen(sid, tell)
                listeners.append((sid, tell))

        live = set(sids)
        try:
            # Say what we actually attached to. The client asked for a set and a
            # cap may have trimmed it, and it needs to know which panes are now
            # its responsibility to leave blank.
            self.wfile.write(
                f"data: {json.dumps({'type': 'attached', 'sids': sids})}\n\n".encode())
            self.wfile.flush()
            while live:
                try:
                    sid, event = merged.get(timeout=1.0)
                except queue.Empty:
                    # Quiet panes write nothing, so a window that has gone would
                    # only be noticed at the next ping, up to 15 s on - and the
                    # relays would keep dialling the box for nobody till then.
                    if self._client_gone():
                        break
                    continue
                if event is None:
                    # Say so. While any other pane is still live the response
                    # stays open, so a browser has no way to notice that one of
                    # its panes has gone quiet for good: it keeps a healthy
                    # connection and a frozen screen. Told, it can re-open the
                    # stream and get that pane a fresh attach.
                    live.discard(sid)
                    self.wfile.write(
                        f"data: {json.dumps({'type': 'source-ended', 'sid': sid})}\n\n".encode())
                    self.wfile.flush()
                    continue
                if (event.get("type") == "output"
                        and time.time() * 1000 - event.get("t", 1e18) > STALE_OUTPUT_S * 1000):
                    # The window has fallen behind. macOS pauses a pop-out that
                    # sits behind other windows; while it slept its output piled
                    # up here (and in the socket), and on waking it would play
                    # every old frame before the one showing what you just typed
                    # - seconds, sometimes a minute, of "typing does not show".
                    # Throw the pile away and tell the window to re-open: a fresh
                    # attach replays the screen as it is NOW.
                    dropped = 0
                    while True:
                        try:
                            merged.get_nowait()
                            dropped += 1
                        except queue.Empty:
                            break
                    self.wfile.write(
                        f"data: {json.dumps({'type': 'desync', 'reason': 'stale', 'dropped': dropped})}\n\n".encode())
                    self.wfile.flush()
                    break
                self.wfile.write(
                    f"data: {json.dumps(dict(event, sid=sid))}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client went away; the tmux sessions stay alive
        finally:
            # Releases the pump threads, and with them the views they subscribe
            # to. A thread parked inside a session generator notices on that
            # generator's next yield, so a quiet session can take up to a ping
            # interval to let go - harmless, since a view tolerates subscribers
            # coming and going. A vps: relay blocked reading the box is cut
            # loose at once (abort), so it never outlives its window.
            stop.set()
            for sid, fn in listeners:
                _vps_unlisten(sid, fn)
            for h in holds.values():
                up = h.get("up")
                if up is not None:
                    up.abort()

    def _client_gone(self):
        """True when the client has closed its end (EOF waiting to be read)."""
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            if not ready:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _stream_vps(self, real_id, full_sid):
        """Relay the box's SSE stream for a vps: session straight through. The
        box already emits the same data: lines the frontend parses (output,
        replay, exit, ping); we forward them line by line so nothing buffers.
        The upstream's own `session` event carries the box-local id, which the
        frontend ignores, so no rewriting is needed."""
        if not _vps_enabled():
            self._json(404, {"error": "vps not configured"})
            return
        if not real_id:
            self._json(400, {"ok": False, "error": "no such session"})
            return
        upstream = _vps_open_stream(real_id)
        if upstream is None:
            self._json(502, {"ok": False, "error": "vps stream unreachable"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            # Announce our namespaced id first (matches the local path's shape).
            self.wfile.write(
                f"data: {json.dumps({'type': 'session', 'sid': full_sid})}\n\n".encode())
            self.wfile.flush()
            for raw in upstream:  # HTTPResponse yields one SSE line at a time
                _vps_track_line(full_sid, raw)
                self.wfile.write(raw)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # browser tab closed / switched away
        except Exception:
            pass  # box dropped the stream; the frontend reconnects on focus
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    # ── POST ──

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        # JSON only. A page on another site can send text/plain (or a form)
        # without a CORS preflight; it cannot send application/json.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        why = self._untrusted(state_changing=True)
        if why is not None or ctype != "application/json":
            self._discard_body()   # read it, so the refusal is not a reset
            if why is not None:
                self._json(403, {"ok": False, "error": "forbidden: " + why})
            else:
                self._json(415, {"ok": False,
                                 "error": "send Content-Type: application/json"})
            return
        data = self._read_json_body()
        if data is None:
            return  # _read_json_body already sent a 400

        if path == "/api/agents/connections":
            self._json(200, save_agent_connections(data.get("connections")))
            return
        if path == "/api/agents/test":
            self._json(200, test_agent_connection(data.get("connection")))
            return
        if path == "/api/collab/settings":
            self._json(200, save_collab_settings(data))
            return
        if path in ("/api/collab/close", "/api/collab/wake",
                    "/api/collab/ask/open", "/api/collab/ask/dismiss", "/api/collab/nudge",
                    "/api/collab/nudge/enter", "/api/collab/nudge/undo"):
            if self._blocked_by_setup():
                return
            room = str(data.get("room") or "")
            if path == "/api/collab/close":
                res = collab_close(room, data.get("summary"))
            elif path == "/api/collab/wake":
                res = collab_wake(room, data.get("agent"), data.get("where"), data.get("host"))
            elif path == "/api/collab/ask/open":
                res = collab_ask_open(room, data.get("n"))
            elif path == "/api/collab/nudge":
                res = collab_nudge(data.get("sid"), data.get("n"))
            elif path == "/api/collab/nudge/enter":
                res = collab_nudge_enter(data.get("sid"), data.get("n"))
            elif path == "/api/collab/nudge/undo":
                res = collab_nudge_undo(data.get("sid"), data.get("n"))
            else:
                res = collab_ask_dismiss(room, data.get("n"))
            self._json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/agents/open":
            if self._blocked_by_setup():
                return
            res = agent_open(str(data.get("key") or ""), data.get("host"))
            if res.get("ok") and res.get("session", {}).get("host") == "vps":
                _vps_snap_add([res["session"]])
            self._json(200 if res.get("ok") else 400, res)
            return

        # ── setup ──
        # These are the only POSTs that work before setup is finished; they are
        # what finishes it.
        if path == "/api/update/apply":
            self._json(200, updater.apply_update())
            return
        if path == "/api/update/skip":
            self._json(200, updater.skip_version(str(data.get("version", ""))))
            return
        if path == "/api/update/rollback":
            self._json(200, updater.rollback())
            return
        if path == "/api/update/ack":
            self._json(200, updater.ack_updated())
            return
        # Only ever on the user's click (Settings > Update hooks): backs up,
        # installs, reports. A hook the user changed needs force=true.
        if path == "/api/hooks/update":
            res = hookinstall.update(HOOKS_SRC, force=data.get("force") is True)
            self._json(200 if res.get("ok") else 409 if (res.get("needsForce") or res.get("busy"))
                       else 500, res)
            return
        # A bug report works before setup too: a broken first run is exactly
        # the kind of thing worth hearing about.
        if path == "/api/bug/report":
            self._json(200, bugreport.submit(data, _bug_session_counts()))
            return

        if path == "/api/browser/start":
            self._json(200, browserbridge.start())
            return
        if path == "/api/browser/stop":
            self._json(200, browserbridge.stop())
            return
        if path == "/api/browser/connect":
            self._json(200, browserbridge.connect())
            return
        if path == "/api/browser/autostart":
            self._json(200, browserbridge.set_auto_start(bool(data.get("on"))))
            return
        if path == "/api/browser/open-chrome":
            self._json(200, browserbridge.open_chrome_extensions())
            return
        if path == "/api/browser/update":
            self._json(200, {"ok": True, "updated": browserbridge.update_extensions()})
            return
        if path == "/api/browser/hide-setup":
            self._json(200, browserbridge.hide_setup(bool(data.get("on", True))))
            return
        if path == "/api/browser/copy-path":
            # The folder for Load unpacked, on the clipboard (Cmd+Shift+G, paste).
            browserbridge.install()
            subprocess.run(["pbcopy"], input=browserbridge.extension_dir().encode(),
                           timeout=10)
            self._json(200, {"ok": True, "dir": browserbridge.extension_dir()})
            return
        if path == "/api/browser/reveal":
            # Finder at the unpacked extension, for chrome://extensions > Load unpacked.
            browserbridge.install()
            # -R: Finder opens on the parent with the folder SELECTED, ready to
            # drag onto chrome://extensions (no file dialog to get lost in).
            subprocess.run(["open", "-R", browserbridge.extension_dir()], timeout=10)
            self._json(200, {"ok": True, "dir": browserbridge.extension_dir()})
            return
        if path == "/api/setup/folder":
            self._json(200, setup_save_folder(data.get("path", "")))
            return
        if path == "/api/setup/login":
            self._json(200, setup_start_login(switch=bool(data.get("switch")),
                                              account_id=data.get("account"),
                                              provider=data.get("provider") or "claude"))
            return
        if path == "/api/setup/account/add":
            # Create the account, then go straight to signing it in: a name with
            # no login behind it is not an account you can use yet.
            codex = data.get("provider") == "codex"
            res = (setup.add_codex_account if codex else setup.add_account)(
                data.get("label", ""))
            if res.get("ok"):
                login = setup_start_login(account_id=res["account"]["id"],
                                          provider="codex" if codex else "claude")
                res.update({"sid": login.get("sid"), "loginError": login.get("error")})
            self._json(200, res)
            return
        if path == "/api/setup/account/rename":
            fn = (setup.rename_codex_account if data.get("provider") == "codex"
                  else setup.rename_account)
            self._json(200, fn(data.get("id", ""), data.get("label", "")))
            return
        if path == "/api/setup/account/remove":
            fn = (setup.remove_codex_account if data.get("provider") == "codex"
                  else setup.remove_account)
            self._json(200, fn(data.get("id", "")))
            return
        if path == "/api/setup/complete":
            self._json(200, setup_complete(data.get("sid") or None))
            return
        if path == "/api/setup/vps":
            self._json(200, setup_save_vps(data.get("base_url", ""),
                                           data.get("token", ""),
                                           data.get("path_map")))
            return
        if path == "/api/setup/reset":
            # Hand the app to someone else, or just re-run setup: the folder and
            # any VPS block stay put, only the "finished" flag is dropped. The
            # Claude login is Claude Code's own and is never touched from here.
            setup.save_config({"setupComplete": False})
            self._json(200, {"ok": True, "state": setup.state()})
            return

        if path in ("/api/terminal/lifeboat/restore", "/api/terminal/lifeboat/dismiss"):
            self._json(200, lifeboat_restore(
                data.get("sids") or [], dismiss=path.endswith("/dismiss")))
            return

        # /start has no sid yet, so it routes on an explicit host field; every
        # other control call routes on its sid's vps: prefix.
        if path == "/api/terminal/start":
            if self._blocked_by_setup():
                return
            # autostart is whatever the caller asked for, and callers who say
            # nothing get a plain shell. The button in the UI asks for claude;
            # the selftests and the handover want a shell they can type into,
            # and a default of ON silently broke both.
            auto = bool(data.get("autostart"))
            agent = data.get("agent") if auto else None
            try:
                name = _names().clean_name(data.get("name"))
            except _names().BadName as e:
                self._json(400, {"ok": False, "error": str(e)})
                return
            if data.get("host") == "vps":
                res = _vps_start(name, auto, agent)
                if res.get("ok") and res.get("session"):
                    _vps_snap_add([res["session"]])
                self._json(200, res)
                return
            # A name we do not know is the caller's mistake, and the only
            # failure here that is: everything else start_session can refuse is
            # a state of this machine, which it has always answered 200 with.
            if auto and terminal_manager.agent_spec(agent) is None:
                self._json(400, {"ok": False,
                                 "error": "unknown agent: %s" % agent})
                return
            self._json(200, terminal_manager.start_session(
                name, autostart=auto, agent=agent))
            return

        if path == "/api/terminal/github/clone":
            # Local only: cloning uses this machine's git credentials, and the
            # box has none of its own.
            if self._blocked_by_setup():
                return
            result = terminal_manager.clone_repo(
                data.get("repo", ""), data.get("dest"), data.get("name"))
            self._json(200 if result.get("ok") else 400, result)
            return

        # Worktree calls route on a host, like /start does, and are handled
        # before the vps: sid split below because they carry a worktree id
        # rather than a session id. A create says which machine outright; add
        # and remove carry a namespaced group id, so the prefix answers for them
        # even if the client forgot to say.
        if path == "/api/terminal/worktree/finish":
            wid = str(data.get("id") or "")
            if wid.startswith(SID_VPS_PREFIX) or data.get("host") == "vps":
                if not _vps_enabled():
                    self._json(404, {"ok": False, "error": "vps not configured"})
                    return
                body = dict(data); body.pop("host", None)
                body["id"] = _split_sid(wid)[1]
                code, res = _vps_post_full(path, body, timeout=900)
                self._json(code or 502, res)
                return
            result = terminal_manager.finish_worktree(
                wid, data.get("message"), bool(data.get("pr", True)))
            self._json(200 if result.get("ok") else 400, result)
            return
        if path == "/api/terminal/worktree/prune-branches":
            if data.get("host") == "vps":
                if not _vps_enabled():
                    self._json(404, {"ok": False, "error": "vps not configured"})
                    return
                body = {"repo": data.get("repo", ""),
                        "branches": data.get("branches") or []}
                code, res = _vps_post_full(path, body, timeout=60)
                self._json(code or 502, res)
                return
            result = terminal_manager.delete_worktree_branches(
                data.get("repo", ""), data.get("branches") or [])
            self._json(200 if result.get("ok") else 400, result)
            return

        if path in ("/api/terminal/worktree/create",
                    "/api/terminal/worktree/add-session",
                    "/api/terminal/worktree/remove"):
            wid = str(data.get("id") or "")
            host = data.get("host") or ("vps" if wid.startswith(SID_VPS_PREFIX) else "local")

            if host == "vps":
                if not _vps_enabled():
                    self._json(404, {"ok": False, "error": "vps not configured"})
                    return
                body = dict(data)
                body.pop("host", None)
                if wid:
                    body["id"] = _split_sid(wid)[1]   # the box knows its own id
                # VPS_TIMEOUT is six seconds, which is right for a keystroke and
                # far too short for git. `git worktree add` on a twelve-thousand
                # file checkout takes tens of seconds, and a client that gives up
                # first does NOT stop the box: it finishes, and you are left with
                # a worktree and its shells that nothing on this side asked to
                # keep. Removal has the same shape - it kills sessions and
                # deletes a checkout before it can answer.
                if "name" in body:
                    try:
                        body["name"] = _names().clean_name(
                            body["name"], allow_none=path.endswith("/add-session"))
                    except _names().BadName as e:
                        self._json(400, {"ok": False, "error": str(e)})
                        return
                closing = []
                if path.endswith("/remove") and body.get("id"):
                    closing = [r["id"] for r in _vps_snapshot()["sessions"]
                               if r.get("worktree") == body["id"]]
                code, res = _vps_post_full(path, body, timeout=_WT_TIMEOUTS[path])
                _vps_cache_drop("/api/terminal/worktrees")
                if path.endswith("/remove") and res.get("ok"):
                    _vps_snap_drop(closing)
                # Namespace whatever came back, so the frontend can switch
                # straight to the new pane and match it to the merged listing.
                if res.get("ok"):
                    if res.get("worktree", {}).get("id"):
                        res["worktree"] = dict(res["worktree"])
                        res["worktree"]["realid"] = res["worktree"]["id"]
                        res["worktree"]["id"] = SID_VPS_PREFIX + res["worktree"]["id"]
                        res["worktree"]["host"] = "vps"
                    for s in res.get("sessions", []) or []:
                        s["realid"] = s.get("id", "")
                        s["id"] = SID_VPS_PREFIX + s.get("id", "")
                        s["host"] = "vps"
                    if res.get("session"):
                        res["session"] = dict(res["session"])
                        res["session"]["realid"] = res["session"].get("id", "")
                        res["session"]["id"] = SID_VPS_PREFIX + res["session"].get("id", "")
                        res["session"]["host"] = "vps"
                    # The box holds these shells NOW. Without this the frontend
                    # opens a pane on a session its own listing will not admit
                    # exists for another poll or two, which is most of what
                    # "adding a session to a worktree is slow" was.
                    _vps_snap_add(res.get("sessions") or
                                  ([res["session"]] if res.get("session") else []))
                self._json(code if code else 502, res)
                return

            if path == "/api/terminal/worktree/create":
                if self._blocked_by_setup():
                    return
                result = terminal_manager.create_worktree_group(
                    data.get("name", ""), data.get("base"), data.get("count", 1),
                    bool(data.get("autostart")), data.get("repo"),
                    data.get("agent"))
                self._json(200 if result.get("ok") else 400, result)
                return
            if path == "/api/terminal/worktree/add-session":
                if self._blocked_by_setup():
                    return
                result = terminal_manager.add_session_to_worktree(
                    wid, data.get("name"), bool(data.get("autostart")),
                    data.get("agent"))
                self._json(200 if result.get("ok") else 400, result)
                return
            # A removal refusal is a 409, not a 400: the request was well formed
            # and the client is expected to ask again with force.
            result = terminal_manager.remove_worktree_group(wid, bool(data.get("force")))
            code = 200 if result.get("ok") else (409 if result.get("dirty") else 400)
            self._json(code, result)
            return

        if path == "/api/diag/latency":
            record_latency(data)
            self._json(200, {"ok": True})
            return

        # Handing a local session over to the box is neither a local nor a
        # proxied call - it drives both - so it is routed before the sid split.
        # Slow by nature (it waits on the local Claude); ThreadingHTTPServer
        # keeps that off the other requests.
        if path == "/api/terminal/send-to-vps":
            sid = data.get("sid", "")
            if _split_sid(sid)[0] == "vps":
                self._json(400, {"ok": False,
                                 "error": "that session is already on the box"})
                return
            self._json(200, send_local_to_vps(
                sid, confirm=bool(data.get("confirm")), name=data.get("name")))
            return

        # Same Mac, another agent: waits on the running agent's brief.
        if path == "/api/terminal/continue-in":
            self._json(200, continue_in_agent(data.get("sid", ""),
                                              data.get("agent", ""),
                                              name=data.get("name")))
            return

        # The same in reverse, and routed here for the same reason: it drives
        # both machines, and it waits - on the box's Claude, then on git.
        if path == "/api/terminal/bring-from-vps":
            self._json(200, bring_vps_to_local(
                data.get("sid", ""), confirm=bool(data.get("confirm")),
                name=data.get("name")))
            return

        if path == "/api/terminal/clipdebug":
            # A copy that fails leaves nothing behind to look at: the toast is
            # gone in three seconds and the page's console dies with the window.
            # This writes one line per step of a copy attempt to a file, so a
            # report of "it still does not work" can be answered by reading
            # rather than by guessing. Always this Mac's log, whichever machine
            # the pane's session lives on: the box has no such route (it 404s),
            # and the copy happened here, in this window.
            try:
                _clip_debug(data)
            except Exception:
                pass
            self._json(200, {"ok": True})
            return

        raw_sid = data.get("sid", "")
        if raw_sid is not None and not isinstance(raw_sid, str):
            self._json(400, {"ok": False, "error": "sid must be text"})
            return
        host, real = _split_sid(raw_sid or "")
        if host == "vps":
            if not _vps_enabled():
                self._json(404, {"ok": False, "error": "vps not configured"})
                return
            if not real:
                # "vps:" alone. Forwarded, it becomes an empty sid on the box,
                # and its stream would start a shell for it.
                self._json(400, {"ok": False, "error": "no session id"})
                return
            if path == "/api/terminal/input":
                # Answered at once; one worker per session forwards it in order.
                self._json(200, _vps_input(raw_sid, data.get("data", ""), data.get("keys")))
                return
            if path == "/api/terminal/resize":
                self._json(200, _vps_resize(raw_sid, data.get("cols", 80),
                                            data.get("rows", 24), data.get("viewer", "")))
                return
            body = dict(data)
            body["sid"] = real          # the box knows its own un-namespaced id
            body.pop("host", None)
            if path == "/api/terminal/rename":
                try:
                    body["name"] = _names().clean_name(
                        body.get("name"), allow_none=False)
                except _names().BadName as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
            # uploads carry up to 5MB of base64 - give the hop more time.
            tmo = 30 if path == "/api/terminal/upload" else None
            if path == "/api/terminal/scroll":
                res = _vps_scroll(data.get("sid", ""), body)
                if not res.get("ok"):
                    _scroll_log(data, res)
                self._json(200, res)
                return
            res = _vps_post(path, body, timeout=tmo)
            if path in ("/api/terminal/stop", "/api/terminal/start"):
                _vps_cache_drop("/api/terminal/worktrees")   # group membership moved
            if path == "/api/terminal/stop" and res.get("ok"):
                _vps_snap_drop([data.get("sid", "")])
                _vps_forget(data.get("sid", ""))
            if path == "/api/terminal/rename" and res.get("ok"):
                sess = res.get("session") if isinstance(res.get("session"), dict) else {}
                _vps_snap_rename(data.get("sid", ""), sess.get("name") or body.get("name"))
                # The box answers with its own id; the page knows it as vps:<id>.
                if sess.get("id") and not str(sess["id"]).startswith(SID_VPS_PREFIX):
                    res = dict(res, session=dict(sess, id=SID_VPS_PREFIX + str(sess["id"])))
            self._json(200, res)
            return

        if path == "/api/terminal/input":
            t0 = time.time()
            res = terminal_manager.write_session(data.get("sid", ""), data.get("data", ""))
            _note_input("local", time.time() - t0)
            self._json(200, res)
            return
        if path == "/api/terminal/scroll":
            # Negative lines is up. The engine reads what the pane is doing and
            # scrolls it the way it can be scrolled - tmux history, or wheel
            # reports to a full-screen app - see scroll_session.
            res = terminal_manager.scroll_session(
                data.get("sid", ""), data.get("lines", 0),
                data.get("col"), data.get("row"))
            if not res.get("ok"):
                _scroll_log(data, res)
            self._json(200, res)
            return
        if path == "/api/terminal/resize":
            self._json(200, terminal_manager.resize_session(
                data.get("sid", ""), data.get("cols", 80), data.get("rows", 24),
                data.get("viewer", "")))
            return
        if path == "/api/terminal/stop":
            res = terminal_manager.stop_session(data.get("sid", ""))
            if lifeboat:
                lifeboat.forget(data.get("sid", ""))
            self._json(200, res)
            return
        if path == "/api/terminal/rename":
            self._json(200, terminal_manager.rename_session(
                data.get("sid", ""), data.get("name", "")))
            return
        if path == "/api/terminal/upload":
            self._json(200, terminal_manager.save_upload(
                data.get("sid", ""), data.get("name", ""),
                data.get("mime", ""), data.get("b64", "")))
            return

        self._json(404, {"error": "not found"})


# Every port this process listens on (main window, pop-outs, tests): a page
# served from any of them is this app's own page.
_OWN_PORTS = set()
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
# GETs that do something, so they get the same origin check as a POST: a stream
# attaches a view (and with no sid starts a shell), a window port opens a
# listener, and force=1 sends the update and sign-in checks out.
_STATE_GETS = frozenset(("/api/window/port", "/api/terminal/stream",
                         "/api/terminal/stream-multi", "/api/update/status",
                         "/api/update/box", "/api/hooks/status",
                         "/api/setup/state", "/api/agents/roster",
                         "/api/agents/connections"))


def _host_name(value):
    """'127.0.0.1:8722' -> '127.0.0.1', '[::1]:8722' -> '[::1]', lower case."""
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v[:v.find("]") + 1]
    return v.rsplit(":", 1)[0]


def _own_origins(this_port):
    ports = _OWN_PORTS | {this_port}
    return {"http://%s:%d" % (h, p) for h in ("127.0.0.1", "localhost") for p in ports}


def _make_server(port):
    """A loopback-only threaded HTTP server. Threaded so an open SSE stream
    never blocks other requests (input/resize/stop must land while streaming)."""
    httpd = ThreadingHTTPServer(("127.0.0.1", port), TerminalHandler)
    _OWN_PORTS.add(httpd.server_address[1])
    return httpd


# ── a port of its own for each pop-out window ──────────────────────────────
# WebKit allows about six connections per host:port, and every window in the
# app shares that budget. Each window holds one output stream open for good,
# so seven pop-outs plus the main window left NO connection for anything else:
# keystrokes typed into a pop-out sat in WebKit's queue for 30-56s (the latency
# log, 2026-11-09 11:31), and the windows looked frozen and slow.
#
# The budget is per host:port, so each pop-out is served from its own extra
# listener on a free port - same handler, same engine, its own six. A session
# that pops out again gets the port it had, and the number of listeners is
# capped; past the cap the oldest one is shared, which is no worse than before.
_WINDOW_PORTS_MAX = 16
_window_ports = {}            # sid -> port
_window_servers = []          # [(port, server)], oldest first
_window_lock = threading.Lock()


def window_port(sid):
    with _window_lock:
        port = _window_ports.get(sid)
        if port:
            return {"ok": True, "port": port}
        if len(_window_servers) < _WINDOW_PORTS_MAX:
            try:
                httpd = _make_server(0)
            except OSError as e:
                return {"ok": False, "error": str(e)}
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            _window_servers.append((port, httpd))
        else:
            # Hand out the port given out longest ago.
            port = _window_servers[0][0]
            _window_servers.append(_window_servers.pop(0))
        _window_ports[sid] = port
        return {"ok": True, "port": port}


# ── the lifeboat ──────────────────────────────────────────────────────────
# Local sessions: lifeboat.py keeps the record and restores them on this Mac.
# Box sessions: the box runs the same module for its own reboots, and this
# side only proxies to it. The one thing the box cannot do for itself is help
# while it is DOWN - so this Mac keeps a copy of each box session's
# conversation, and when the box stops answering it offers to continue them
# here.

lifeboat = None
_VPS_HOME = "/home/aihub"
_MIRROR_EVERY = 60.0            # seconds between copies of one transcript
_VPS_DOWN_AFTER = 60.0          # box silent this long = offer "continue here"
_mirror_lock = threading.Lock()
_mirror = {}                    # realid -> entry (persisted)
_APP_STARTED = time.time()


def _lifeboat_dir():
    return os.path.dirname(setup.user_config_path())


def _mirror_path():
    return os.path.join(_lifeboat_dir(), "vps-sessions.json")


def _project_slug(path):
    """Claude's folder name for a project: every non-alphanumeric becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path.rstrip("/"))


def _save_mirror():
    tmp = _mirror_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"sessions": list(_mirror.values())}, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _mirror_path())


_MIRROR_GONE_AFTER = 7 * 24 * 3600   # a box session missing this long is let go
_MIRROR_GHOST_FOR = 90 * 24 * 3600   # ...but what we last wrote is remembered this long
# What a let-go entry keeps: enough to know the local transcript is still the
# one WE wrote, so a session that reappears resumes mirroring instead of being
# taken for "continued on this Mac" and frozen.
_GHOST_KEYS = ("realid", "claude_id", "local_stamp", "mirrored_at", "local_cwd",
               "name", "agent", "box_cwd", "missing_since")


def _mirror_once():
    """Copy the conversation of every live box session that has moved on."""
    snap = _vps_snapshot()
    if not snap["online"]:
        return
    now = time.time()
    live = set()
    for s in snap["sessions"]:
        cid, _, ccwd = (s.get("claude") or "").partition("|")
        if not cid or not ccwd:
            continue
        real = s.get("realid") or ""
        live.add(real)
        with _mirror_lock:
            e = _mirror.get(real) or {"realid": real}
            e.update({"name": s.get("name", ""), "agent": s.get("agent", ""),
                      "box_cwd": ccwd, "last_seen": now})
            e.pop("missing_since", None)
            e.pop("gone_at", None)
            # "Let go" while the box was down only hides the offer for that
            # outage: the box answering again is the moment to take it back,
            # so mirroring carries on and the next outage offers it again.
            e.pop("dismissed_at", None)
            # Continued on this Mac: from then on the Mac's copy is the one
            # being written to, and the box's must never be copied over it.
            # A conversation the box has since moved to a NEW id is a new
            # conversation, and mirroring it again is safe.
            if e.get("continued_locally") and e.get("claude_id") == cid:
                _mirror[real] = e
                continue
            if e.get("claude_id") != cid:
                e.pop("continued_locally", None)
                e.pop("continued_sid", None)
                e.pop("local_stamp", None)
            due = (e.get("claude_id") != cid
                   or now - e.get("mirrored_at", 0) >= _MIRROR_EVERY)
            e["claude_id"] = cid
            _mirror[real] = e
            stamp = e.get("local_stamp")
            mirrored_before = bool(e.get("mirrored_at"))
        if not due:
            continue
        local_cwd = _map_path_from_vps(ccwd)
        if not local_cwd or not os.path.isdir(local_cwd):
            continue                # no folder here to continue it in
        # Where the account it will continue on looks for it: an extra
        # account's own projects folder unless that links back to the main one.
        _agent, projects, _note = _local_resume_place(s.get("agent", ""))
        dest_dir = os.path.join(projects, _project_slug(local_cwd))
        dest = os.path.join(dest_dir, cid + ".jsonl")
        # A file that is not exactly what we last wrote has been written to on
        # this Mac (a `claude --resume` here appends to the same file). Never
        # clobber it: the box's copy goes beside it and mirroring stops.
        before = _file_stamp(dest)
        if stamp is not None:
            clobber_risk = before is not None and before != stamp
        else:
            # No stamp: either an entry from before stamps (we wrote that file,
            # so it is ours to refresh), or one we never mirrored, in which
            # case a file already there is somebody else's.
            clobber_risk = before is not None and not mirrored_before
        # A session on an extra account keeps its transcript in that
        # account's folder on the box (~/.claude-<id>); the main one's is the
        # fallback (an account folder that links projects back to it).
        data = None
        for cfg_dir in _box_config_dirs(s.get("agent", "")):
            remote = "%s/%s/projects/%s/%s.jsonl" % (
                _VPS_HOME, cfg_dir, _project_slug(ccwd), cid)
            # A long conversation is megabytes; give it more than a control call.
            data = _vps_get_bytes("/api/terminal/file?path=" + urllib.request.quote(remote),
                                  timeout=60)
            if data and data.lstrip()[:1] == b"{" and b'"error"' not in data[:40]:
                break
            data = None
        if not data:
            continue
        os.makedirs(dest_dir, exist_ok=True)
        # The fetch can take a minute, and a session continued here in the
        # meantime writes to `dest` (or was just tombstoned). So the new copy
        # goes to a temp file first, and only then - with the file and the
        # tombstone checked again, as late as possible - replaces `dest`. Any
        # change at all since the first look is the clobber case.
        tmp = dest + ".mts-tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        with _mirror_lock:
            e = _mirror.get(real) or {}
            tomb = bool(e.get("continued_locally"))
            if not (clobber_risk or tomb) and _file_stamp(dest) == before:
                os.replace(tmp, dest)
                e.update({"mirrored_at": now, "local_cwd": local_cwd,
                          "local_stamp": _file_stamp(dest)})
                _mirror[real] = e
                continue
        aside = _keep_aside(tmp, dest)
        with _mirror_lock:
            if real in _mirror:
                _mirror[real].update({"continued_locally": True,
                                      "kept_aside": aside, "local_cwd": local_cwd})
    with _mirror_lock:
        # A box session missing from the listing while the box answers may be
        # closed there - or the box just rebooted, and its lifeboat will bring
        # it back under the same id and conversation. So it is only marked,
        # never offered to continue here while missing, and let go after a week.
        for real in list(_mirror):
            if real in live:
                continue
            e = _mirror[real]
            e.setdefault("missing_since", now)
            if e.get("gone_at"):
                if now - e["gone_at"] > _MIRROR_GHOST_FOR:
                    _mirror.pop(real)
            elif now - e["missing_since"] > _MIRROR_GONE_AFTER:
                # Let go, but as a ghost that remembers what we last wrote.
                ghost = {k: e[k] for k in _GHOST_KEYS if k in e}
                ghost["gone_at"] = now
                _mirror[real] = ghost
        _save_mirror()


def _box_config_dirs(agent):
    """The box's Claude folders a session's transcript may be in, best first:
    `.claude-<id>` for an extra account (claude-<id>), then `.claude`."""
    m = re.fullmatch(r"claude-([a-z0-9][a-z0-9-]{0,19})", (agent or "").strip().lower())
    return ([".claude-" + m.group(1)] if m else []) + [".claude"]


_missing_acct_logged = set()     # (agent, folder) already logged as missing


def _local_resume_place(box_agent):
    """(agent, projects folder, note) for continuing a box session on this Mac.

    `claude --resume` looks for the transcript in <CLAUDE_CONFIG_DIR>/projects,
    so the mirror must write it exactly there for the account the session
    will continue on. For the main account that is ~/.claude/projects; for an
    extra one it is <account dir>/projects, followed through the link to the
    main folder when Settings made one (os.path.realpath), and the account's
    own folder when it has one. An extra account whose folder is gone from
    this Mac cannot be resumed on at all (Claude would start signed out in an
    empty folder), so it falls back to the main account, and the note says so.
    """
    agent, note = _local_account_for(box_agent)
    main_projects = os.path.join(os.path.expanduser(setup.MAIN_DIR), "projects")
    if agent == "claude" or not agent.startswith("claude-"):
        return agent, main_projects, note
    try:
        acc = setup.account_for_agent(agent)
    except Exception:
        acc = None
    acc_dir = (acc or {}).get("dir") or ""
    if not acc_dir or not os.path.isdir(acc_dir):
        label = (acc or {}).get("label") or agent
        warn = ("The folder of Claude account %s (%s) is missing on this Mac, so the "
                "session continues on the main account instead."
                % (label, acc_dir or "no folder set"))
        # The mirror asks every pass (once a minute): logged once per account
        # and folder for the life of the app, not every time.
        key = (agent, acc_dir)
        if key not in _missing_acct_logged:
            _missing_acct_logged.add(key)
            print("lifeboat: %s" % warn, file=sys.stderr, flush=True)
        return "claude", main_projects, (note + " " + warn).strip()
    return agent, os.path.realpath(os.path.join(acc_dir, "projects")), note


def _keep_aside(tmp, dest):
    """Move the box's copy in `tmp` beside `dest` under a name nothing has:
    `<dest>.from-vps`, then `.from-vps.2`, `.3`... An earlier copy kept aside
    is the box's side of an earlier divergence and is never overwritten. A
    hard link claims the name atomically (it fails on a name that exists,
    where a rename would replace it), then the temp file goes. Returns the
    path used."""
    n = 1
    while True:
        aside = dest + ".from-vps" + ("" if n == 1 else ".%d" % n)
        try:
            os.link(tmp, aside)
        except FileExistsError:
            n += 1
            continue
        except OSError:
            # No hard links here: claim the name with O_EXCL and copy into it.
            try:
                fd = os.open(aside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                n += 1
                continue
            with os.fdopen(fd, "wb") as out, open(tmp, "rb") as src:
                shutil.copyfileobj(src, out)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return aside


def _file_stamp(path):
    """[size, mtime_ns] of a file, or None when it is not there."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _vps_down_for():
    """Seconds the box has been silent, or 0 while it answers / is not set up."""
    if not _vps_enabled():
        return 0.0
    with _vps_snap_lock:
        ts = _vps_snap["ts"]
    # Never heard from since this app started - the Mac came back while the box
    # was still down, which is exactly when "continue here" matters most.
    return time.time() - (ts or _APP_STARTED)


def _vps_continuable():
    """Box sessions that can be carried on here because the box is down."""
    if _vps_down_for() < _VPS_DOWN_AFTER:
        return []
    with _mirror_lock:
        rows = [dict(e) for e in _mirror.values()
                if e.get("mirrored_at") and not e.get("continued_locally")
                and not e.get("missing_since") and not e.get("dismissed_at")
                and not e.get("gone_at")]
    for e in rows:
        e["sid"] = SID_VPS_PREFIX + e["realid"]
        e["host"] = "vps"
        e["resumable"] = True
    return rows


def _continue_vps_here(realid):
    # The tombstone goes down BEFORE the local Claude starts writing to the
    # transcript, under the lock the mirror checks it under, so a mirror pass
    # already in flight can never replace the file under the continued session.
    # A tombstone, not a removal: the box may well come back with this very
    # session (it is usually the Mac that was offline), and a fresh entry would
    # copy the box's transcript over the one being continued here.
    with _mirror_lock:
        e = dict(_mirror.get(realid) or {})
        if not e.get("mirrored_at"):
            return {"ok": False, "error": "no copy of that conversation on this Mac"}
        if e.get("continued_locally"):
            return {"ok": False, "error": "that conversation is already continued on this Mac"}
        _mirror[realid].update({"continued_locally": True, "continued_at": time.time()})
        _save_mirror()
    # The account the box session was started on (its @webagent, kept in
    # the mirror entry), falling back to the main one only when it is gone.
    agent, _projects, note = _local_resume_place(e.get("agent"))
    res = terminal_manager.start_session(
        (e.get("name") or "VPS session") + " (from VPS)",
        cwd=e.get("local_cwd"), autostart=True, agent=agent,
        resume=e["claude_id"],
        brief=lifeboat.INTERRUPTED_NOTE.replace(
            "the machine this session ran on went down mid-turn",
            "the VPS went down, and this is your conversation continued on the Mac"),
        send_brief=False)
    with _mirror_lock:
        if realid in _mirror:
            if res.get("ok"):
                _mirror[realid]["continued_sid"] = (res.get("session") or {}).get("id", "")
            else:                       # nothing started: offer it again
                _mirror[realid].pop("continued_locally", None)
                _mirror[realid].pop("continued_at", None)
        _save_mirror()
    if res.get("ok") and note:
        res = dict(res, warning=note, warning_name=e.get("name") or "VPS session")
    return res


def lifeboat_state():
    """Everything that can be brought back, for the bar in the sidebar."""
    out = {"ok": True, "local": lifeboat.lost() if lifeboat else [],
           "vps": [], "vps_down": _vps_continuable()}
    if _vps_enabled() and _vps_snapshot()["online"]:
        code, res = _vps_get_full("/api/terminal/lifeboat")
        # The page holds on to a vps: session's folder and place until the box's
        # own lifeboat has answered: `vps_known` says it has. Only an explicit
        # ready:true counts. A box too old to have a lifeboat (404) or to say
        # `ready` never lets the page prune folders: keeping a folder entry too
        # long costs nothing, losing one is what the lifeboat promises not to.
        out["vps_known"] = bool(code == 200 and (res or {}).get("ok")
                                and (res or {}).get("ready") is True)
        # 404: a box too old to have a lifeboat; `unavailable`: one whose
        # lifeboat failed to start. Either way the page says so.
        if code == 404 or (code == 200 and (res or {}).get("unavailable")):
            out["vps_unsupported"] = True
        for e in (res or {}).get("local", []) if (res or {}).get("ok") else []:
            e = dict(e)
            e["realid"] = e["sid"]
            e["sid"] = SID_VPS_PREFIX + e["sid"]
            e["host"] = "vps"
            out["vps"].append(e)
    return out


def lifeboat_restore(sids, dismiss=False):
    """Restore (or let go of) lost sessions, wherever they belong."""
    local, vps = [], []
    for sid in sids or []:
        host, real = _split_sid(sid)
        (vps if host == "vps" else local).append(real)
    out = {"ok": True, "restored": [], "failed": [], "moved": {}}
    if local and lifeboat:
        res = lifeboat.dismiss(local) if dismiss else lifeboat.restore(local)
        out["restored"] += res.get("restored", [])
        out["failed"] += res.get("failed", [])
    if not vps:
        return out
    if _vps_down_for() >= _VPS_DOWN_AFTER:
        # The box is down: these are continued on this Mac under a new id;
        # `moved` tells the page which old id became which, for its folders.
        for real in vps:
            if dismiss:
                # Hidden until the box is next seen, never forgotten: dropping
                # the entry lost what we last wrote, so when the box came back
                # the local copy looked like somebody else's and mirroring of
                # that conversation stopped for good.
                with _mirror_lock:
                    if real in _mirror:
                        _mirror[real]["dismissed_at"] = time.time()
                    _save_mirror()
                continue
            res = _continue_vps_here(real)
            if res.get("ok"):
                out["moved"][SID_VPS_PREFIX + real] = res["session"]["id"]
                if res.get("warning"):
                    # Named: with several restored at once, which one moved
                    # to another account is the whole point of the warning.
                    nm = res.get("warning_name") or "VPS session"
                    out.setdefault("warnings", []).append('"%s": %s' % (nm, res["warning"]))
                    out.setdefault("notices", []).append(
                        {"sid": res["session"]["id"], "name": nm, "text": res["warning"]})
            else:
                out["failed"].append({"sid": SID_VPS_PREFIX + real,
                                      "error": res.get("error", "")})
    else:
        res = _vps_post("/api/terminal/lifeboat/" + ("dismiss" if dismiss else "restore"),
                        {"sids": vps}, timeout=30) or {}
        restored = [r for r in res.get("restored", []) or [] if isinstance(r, str)]
        out["restored"] += [SID_VPS_PREFIX + r for r in restored]
        # The page sent vps: ids and matches failures against them, so they go
        # back under the same names.
        failed = []
        for f in res.get("failed", []) or []:
            f = dict(f) if isinstance(f, dict) else {"sid": str(f)}
            if f.get("sid") and not str(f["sid"]).startswith(SID_VPS_PREFIX):
                f["sid"] = SID_VPS_PREFIX + str(f["sid"])
            failed.append(f)
        # No answer, or one that names neither outcome (a 404 from a box with
        # no lifeboat, a transport error): nothing was restored, and every
        # session sent is a failure - never a silent "Restored 0".
        answered = {f.get("sid") for f in failed} | {SID_VPS_PREFIX + r for r in restored}
        if "restored" in res or "failed" in res:
            if not dismiss:
                # Answered, but left some out: those were not restored either.
                for real in vps:
                    if SID_VPS_PREFIX + real not in answered:
                        failed.append({"sid": SID_VPS_PREFIX + real,
                                       "error": "the box did not restore it"})
        elif not (dismiss and res.get("ok") is True):
            why = res.get("error") or "the box did not answer"
            for real in vps:
                failed.append({"sid": SID_VPS_PREFIX + real, "error": why})
        out["failed"] += failed
    out["ok"] = not out["failed"]
    return out


def _start_lifeboat():
    global lifeboat
    import lifeboat as lb
    lifeboat = lb
    lb.start(terminal_manager, os.path.join(_lifeboat_dir(), "sessions.json"))
    try:
        with open(_mirror_path(), encoding="utf-8") as f:
            for e in json.load(f).get("sessions", []):
                if e.get("realid"):
                    _mirror[e["realid"]] = e
    except (OSError, ValueError):
        pass

    def loop():
        while True:
            try:
                if _vps_enabled():
                    _mirror_once()
            except Exception:
                pass
            time.sleep(15)
    threading.Thread(target=loop, daemon=True, name="vps-mirror").start()


def _import_manager():
    """Import terminal_manager from this directory, after TERMINAL_HOME is set."""
    global terminal_manager
    if terminal_manager is not None:
        return terminal_manager
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import terminal_manager as tm
    terminal_manager = tm
    return tm


def _selftest_isolate():
    """Point a selftest at a tmux server, logs and config of its own.

    Called before terminal_manager is imported. A selftest starts, types into
    and stops sessions, so on the user's live -L mlsterm server it would be
    working on their real ones: an explicit MTS_TMUX_SOCKET=mlsterm is refused,
    and with none set the run gets a unique socket that is killed at exit.
    """
    import atexit
    import tempfile
    sock = os.environ.get("MTS_TMUX_SOCKET") or ""
    if sock == "mlsterm":
        print("selftest REFUSED: MTS_TMUX_SOCKET=mlsterm is the live server; "
              "unset it or name a scratch socket", file=sys.stderr)
        return False
    if not sock:
        sock = "mlsterm-selftest-%d" % os.getpid()
        os.environ["MTS_TMUX_SOCKET"] = sock

        def _kill():
            tm = terminal_manager
            if tm is not None and tm.TMUX_SOCKET == sock:
                tm._tmux("kill-server")
            try:
                os.remove(os.path.join(os.environ.get("TMUX_TMPDIR") or "/tmp",
                                       "tmux-%d" % os.getuid(), sock))
            except OSError:
                pass
        atexit.register(_kill)
    if not os.environ.get("MTS_LOG_DIR"):
        os.environ["MTS_LOG_DIR"] = tempfile.mkdtemp(prefix="mts-selftest-logs-")
    global LAT_LOG, CLIP_LOG, SCROLL_LOG
    LAT_LOG = os.path.join(os.environ["MTS_LOG_DIR"], "mattdaemon-latency.log")
    CLIP_LOG = os.path.join(os.environ["MTS_LOG_DIR"], "mattdaemon-clip.log")
    SCROLL_LOG = os.path.join(os.environ["MTS_LOG_DIR"], "mattdaemon-scroll.log")
    if not os.environ.get("MTS_CONFIG"):
        os.environ["MTS_CONFIG"] = os.path.join(
            tempfile.mkdtemp(prefix="mts-selftest-cfg-"), "mts-config.json")
    for var, sub in (("MATTDAEMON_UPDATES_DIR", "updates"),
                     ("MATTDAEMON_BUGS_DIR", "bugs"),
                     ("MTS_WORKTREE_ROOT", "worktrees")):
        os.environ.setdefault(var, os.path.join(os.environ["MTS_LOG_DIR"], sub))
    return True


def _run_selftest():
    """Prove the whole path works against a real tmux shell.

    Boots the actual HTTP server on an ephemeral loopback port, then drives it
    exactly as the browser would: start a session, open the SSE stream, type
    `echo farm-ok-token`, and assert the token comes back base64-decoded from
    the stream (i.e. out of the real shell). Prints VERIFY_OK / exits 0 on
    success, exits 1 on any failure or timeout."""
    import base64
    import tempfile
    import time
    import urllib.request

    # Opening a shell is gated on setup being finished, so the selftest gets a
    # throwaway config that says it is. It is never the machine's real one, and
    # the folder it names is this test's own.
    workdir = tempfile.mkdtemp(prefix="mts-selftest-")
    os.environ["MTS_CONFIG"] = os.path.join(workdir, "mts-config.json")
    setup.save_config({"setupComplete": True, "home": workdir})
    os.environ["TERMINAL_HOME"] = workdir

    tm = _import_manager()
    tm.START_DIR = workdir
    if not tm._tmux_available():
        print("selftest FAIL: tmux not available", file=sys.stderr)
        return 1

    httpd = _make_server(0)  # bind 127.0.0.1:0 -> kernel picks a free port
    host, port = httpd.server_address
    base = f"http://{host}:{port}"
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    TOKEN = "farm-ok-token"
    sid = None
    found = threading.Event()

    def _post(pth, obj):
        req = urllib.request.Request(
            base + pth, data=json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def _reader():
        # Read the SSE stream, base64-decode output/replay events, watch for the
        # token. Runs until the token appears or the connection is closed.
        try:
            with urllib.request.urlopen(base + f"/api/terminal/stream?sid={sid}",
                                        timeout=20) as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") in ("output", "replay") and ev.get("data"):
                        try:
                            decoded = base64.b64decode(ev["data"]).decode(
                                "utf-8", "replace")
                        except (ValueError, TypeError):
                            continue
                        if TOKEN in decoded:
                            found.set()
                            return
        except Exception:
            pass  # stream closed / errored; found stays unset -> failure below

    ok = False
    try:
        started = _post("/api/terminal/start", {"name": "selftest"})
        if not started.get("ok"):
            print(f"selftest FAIL: start_session: {started}", file=sys.stderr)
            return 1
        sid = started["session"]["id"]

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()
        time.sleep(1.0)  # let the stream attach and the shell settle

        typed = _post("/api/terminal/input", {"sid": sid, "data": "echo %s\n" % TOKEN})
        if not typed.get("ok"):
            print(f"selftest FAIL: write_session: {typed}", file=sys.stderr)
            return 1

        ok = found.wait(timeout=15)
        if not ok:
            print("selftest FAIL: token never round-tripped from the shell",
                  file=sys.stderr)
    finally:
        if sid:
            try:
                _post("/api/terminal/stop", {"sid": sid})
            except Exception:
                pass
        httpd.shutdown()

    if ok:
        print("VERIFY_OK")
        return 0
    return 1


def _run_multi_selftest():
    """Prove the grid's transport: two shells, one connection, no crossed wires.

    The merged stream is the thing the whole grid rests on, and the failure that
    matters is not "no output" - it is output arriving under the wrong sid, which
    on screen looks like one session typing into another's pane. So this drives
    two real tmux shells at once down a single connection and asserts each token
    comes back tagged with the session that produced it, and never with the other.
    """
    import base64
    import tempfile
    import time
    import urllib.request

    workdir = tempfile.mkdtemp(prefix="mts-multitest-")
    os.environ["MTS_CONFIG"] = os.path.join(workdir, "mts-config.json")
    setup.save_config({"setupComplete": True, "home": workdir})
    os.environ["TERMINAL_HOME"] = workdir

    tm = _import_manager()
    tm.START_DIR = workdir
    if not tm._tmux_available():
        print("multi-selftest FAIL: tmux not available", file=sys.stderr)
        return 1

    httpd = _make_server(0)
    host, port = httpd.server_address
    base = f"http://{host}:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def _post(pth, obj):
        req = urllib.request.Request(
            base + pth, data=json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    TOKENS = {}                      # sid -> the token only that shell prints
    hits = {}                        # sid -> set of sids it was seen tagged with
    done = threading.Event()
    sids = []

    def _reader():
        try:
            url = base + "/api/terminal/stream-multi?sids=" + ",".join(sids)
            with urllib.request.urlopen(url, timeout=30) as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") not in ("output", "replay") or not ev.get("data"):
                        continue
                    tagged = ev.get("sid")
                    try:
                        text = base64.b64decode(ev["data"]).decode("utf-8", "replace")
                    except (ValueError, TypeError):
                        continue
                    for owner, token in TOKENS.items():
                        if token in text:
                            hits.setdefault(owner, set()).add(tagged)
                    if all(hits.get(s) for s in sids):
                        done.set()
                        return
        except Exception:
            pass

    ok = False
    try:
        for n in (1, 2):
            started = _post("/api/terminal/start", {"name": f"multitest{n}"})
            if not started.get("ok"):
                print(f"multi-selftest FAIL: start_session: {started}", file=sys.stderr)
                return 1
            sid = started["session"]["id"]
            sids.append(sid)
            TOKENS[sid] = f"multi-ok-{n}-token"

        threading.Thread(target=_reader, daemon=True).start()
        time.sleep(1.2)  # let both views attach and the shells settle

        for sid, token in TOKENS.items():
            typed = _post("/api/terminal/input", {"sid": sid, "data": "echo %s\n" % token})
            if not typed.get("ok"):
                print(f"multi-selftest FAIL: write_session: {typed}", file=sys.stderr)
                return 1

        if not done.wait(timeout=25):
            print(f"multi-selftest FAIL: tokens never both arrived (got {hits})",
                  file=sys.stderr)
            return 1

        # The real assertion: each token arrived tagged with its own session and
        # with nothing else. A merge that mislabels is worse than one that drops.
        ok = True
        for owner in sids:
            seen = hits.get(owner, set())
            if seen != {owner}:
                print(f"multi-selftest FAIL: {owner} output tagged {seen or 'nothing'}",
                      file=sys.stderr)
                ok = False
    finally:
        for sid in sids:
            try:
                _post("/api/terminal/stop", {"sid": sid})
            except Exception:
                pass
        httpd.shutdown()

    if ok:
        print("VERIFY_OK")
        return 0
    return 1


def _run_setup_selftest():
    """Drive the first-run setup API exactly as the setup screen does.

    Runs against a throwaway config (MTS_CONFIG), so the machine's real one is
    never touched, and needs neither tmux nor a network: it proves the gate, the
    folder validation, the config round-trip and the VPS save path. Whether the
    final "complete" call succeeds depends on this machine actually having a
    Claude login, so both outcomes are asserted, each against what it must mean.
    Prints VERIFY_OK / exits 0 on success.
    """
    import shutil
    import tempfile
    import urllib.request

    tmpdir = tempfile.mkdtemp(prefix="mts-setup-test-")
    os.environ["MTS_CONFIG"] = os.path.join(tmpdir, "config", "mts-config.json")
    workdir = os.path.join(tmpdir, "MyProject")
    os.makedirs(os.path.join(workdir, "sub"))
    setup.save_config({"setupComplete": False, "home": "", "vps": None})

    httpd = _make_server(0)
    host, port = httpd.server_address
    base = f"http://{host}:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    failures = []

    def check(cond, label):
        if not cond:
            failures.append(label)
        print(("  ok   " if cond else "  FAIL ") + label)

    def get(pth):
        with urllib.request.urlopen(base + pth, timeout=15) as r:
            return json.loads(r.read())

    def post(pth, obj):
        req = urllib.request.Request(
            base + pth, data=json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        st = get("/api/setup/state")
        check(st.get("needsSetup") is True, "a fresh install needs setup")
        check(st["home"]["valid"] is False, "no folder is configured yet")

        code, body = post("/api/terminal/start", {})
        check(code == 403 and body.get("needsSetup") is True,
              "opening a shell is refused until setup is finished")

        _, body = post("/api/setup/folder", {"path": os.path.join(tmpdir, "nope")})
        check(body.get("ok") is False, "a folder that does not exist is rejected")

        _, body = post("/api/setup/folder", {"path": workdir})
        check(body.get("ok") is True, "a real folder is accepted")
        check(body["state"]["home"]["path"] == workdir, "the folder is stored")
        check(body["state"]["home"]["name"] == "MyProject", "its name is derived")
        check(os.environ.get("TERMINAL_HOME") == workdir,
              "new sessions are pointed at it without a restart")

        listing = get("/api/setup/browse?path=" + urllib.request.quote(workdir))
        check([d["name"] for d in listing.get("dirs", [])] == ["sub"],
              "the folder browser lists sub-folders")

        _, body = post("/api/setup/vps",
                       {"base_url": "http://127.0.0.1:9", "token": "x"})
        check(body.get("ok") is False, "a VPS that does not answer is not saved")
        check(not (setup.load_config().get("vps") or {}).get("base_url"),
              "and nothing was written for it")

        _, body = post("/api/setup/vps", {"base_url": "", "token": ""})
        check(body.get("ok") is True and body["state"]["vps"]["configured"] is False,
              "an empty address disconnects the VPS")

        signed_in = get("/api/setup/state")["claude"]["loggedIn"]
        _, body = post("/api/setup/complete", {})
        if signed_in:
            check(body.get("ok") is True, "setup completes once folder + login are in")
            check(get("/api/setup/state")["needsSetup"] is False,
                  "and the app stops asking")
            # Routed at the box (which is not configured, so it fails fast) -
            # this proves the gate opened without spawning a real shell.
            code, body = post("/api/terminal/start", {"host": "vps"})
            check(code != 403 and body.get("needsSetup") is None,
                  "the shell gate is open afterwards")
            _, body = post("/api/setup/reset", {})
            check(get("/api/setup/state")["needsSetup"] is True,
                  "reset puts the app back to first-run")
        else:
            check(body.get("ok") is False and "Sign in" in (body.get("error") or ""),
                  "setup refuses to finish without a Claude login")

        mode = os.stat(setup.user_config_path()).st_mode & 0o777
        check(mode == 0o600, "the config file is private (0600), it can hold a token")
    finally:
        httpd.shutdown()
        shutil.rmtree(tmpdir, ignore_errors=True)

    if failures:
        print("setup selftest FAIL: %d check(s) failed" % len(failures),
              file=sys.stderr)
        return 1
    print("VERIFY_OK")
    return 0


def _run_handover_selftest():
    """Prove the VPS -> Mac handover's own logic, without a VPS.

    The parts that can be wrong quietly are the ones tested here: the path map
    read backwards, the brief's header, telling a real file on the box from its
    endpoint's JSON "not found", and - the one that actually moves work between
    two machines - the git step. That last one runs against real repositories
    created for the test, so "fetched", "fast-forwarded" and "refused to merge
    into a dirty tree" are observed, not assumed. No tmux, no network.
    """
    import shutil
    import tempfile

    global VPS_PATH_MAP
    failures = []

    def check(cond, label):
        if not cond:
            failures.append(label)
        print(("  ok   " if cond else "  FAIL ") + label)

    tmpdir = tempfile.mkdtemp(prefix="mts-handover-test-")
    saved_map = VPS_PATH_MAP
    try:
        # ── the path map, read backwards ──
        VPS_PATH_MAP = {"~/Documents/AI-Hub": "/home/aihub/AI-Hub",
                        "~/Documents/AI-Hub/clients": "/home/aihub/clients"}
        home = os.path.expanduser("~")
        check(_map_path_from_vps("/home/aihub/AI-Hub") == home + "/Documents/AI-Hub",
              "a mapped box folder resolves to its Mac folder")
        check(_map_path_from_vps("/home/aihub/AI-Hub/shared/x.py")
              == home + "/Documents/AI-Hub/shared/x.py",
              "a file below a mapped folder keeps its tail")
        check(_map_path_from_vps("/home/aihub/clients/rm")
              == home + "/Documents/AI-Hub/clients/rm",
              "the longest matching prefix wins, not the first")
        check(_map_path_from_vps("/srv/elsewhere") is None,
              "an unmapped folder is refused rather than guessed at")
        # The inverse of the outbound map, or a session could round-trip into a
        # different folder than it started in.
        VPS_PATH_MAP = {"~/Documents/AI-Hub": "/home/aihub/AI-Hub"}
        there = _map_path_to_vps(home + "/Documents/AI-Hub/shared")
        check(_map_path_from_vps(there) == home + "/Documents/AI-Hub/shared",
              "out and back lands in the folder it started in")

        # ── the brief's header ──
        header, body = _parse_handoff_header(
            "CWD: /home/aihub/AI-Hub\nBRANCH: feat/x\nCOMMIT: abc123\n"
            "PUSHED: yes\n\nWe are building the thing.\n\nNext: ship it.")
        check(header.get("CWD") == "/home/aihub/AI-Hub"
              and header.get("BRANCH") == "feat/x"
              and header.get("COMMIT") == "abc123"
              and header.get("PUSHED") == "yes",
              "the four header lines are read")
        check(body.startswith("We are building") and "COMMIT" not in body,
              "the body starts after the header, not inside it")
        header, body = _parse_handoff_header(
            "CWD: /home/aihub/AI-Hub\nBRANCH: -\nCOMMIT: -\nPUSHED: no\n\nNo repo here.")
        check(header.get("BRANCH") == "" and header.get("COMMIT") == "",
              "a dash means 'nothing', not the string '-'")
        header, body = _parse_handoff_header("Just prose, no header at all.")
        check(header == {} and body.startswith("Just prose"),
              "a brief with no header is still a brief")

        # ── where the box is told to write ──
        check(_remote_brief_path("/home/aihub/AI-Hub", "/home/aihub/AI-Hub/x", "abc")
              == "/home/aihub/AI-Hub/.git/mts-handoff-abc.md",
              "the brief goes inside .git, where git never looks")
        check(_remote_brief_path("", "/home/aihub/scratch", "abc")
              == "/home/aihub/scratch/.mts-handoff-abc.md",
              "with no repo it is a dotfile in the folder instead")

        # ── git: the part that actually moves the work ──
        def git(cwd, *a):
            return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)

        origin = os.path.join(tmpdir, "origin.git")
        box = os.path.join(tmpdir, "box")
        mac = os.path.join(tmpdir, "mac")
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", origin],
                       capture_output=True)
        subprocess.run(["git", "clone", "-q", origin, box], capture_output=True)
        for repo in (box,):
            git(repo, "config", "user.email", "test@example.com")
            git(repo, "config", "user.name", "Test")
        open(os.path.join(box, "README.md"), "w").write("one\n")
        git(box, "add", "-A"); git(box, "commit", "-qm", "first")
        git(box, "push", "-q", "origin", "main")
        subprocess.run(["git", "clone", "-q", origin, mac], capture_output=True)
        git(mac, "config", "user.email", "test@example.com")
        git(mac, "config", "user.name", "Test")

        # The box builds something and pushes it, exactly as the handover asks.
        open(os.path.join(box, "feature.py"), "w").write("print('built on the box')\n")
        git(box, "add", "-A"); git(box, "commit", "-qm", "work from the box")
        git(box, "push", "-q", "origin", "main")
        sha = git(box, "rev-parse", "HEAD").stdout.strip()

        check(not os.path.exists(os.path.join(mac, "feature.py")),
              "the Mac has not got the box's file yet")
        sync = _pull_box_work(mac, "main", sha)
        check("Fast-forwarded" in sync, "a clean clone fast-forwards: " + sync)
        check(os.path.exists(os.path.join(mac, "feature.py")),
              "and the box's file is now really on the Mac")

        # Now the same thing into a tree the user has been working in.
        open(os.path.join(box, "second.py"), "w").write("print('more')\n")
        git(box, "add", "-A"); git(box, "commit", "-qm", "more work")
        git(box, "push", "-q", "origin", "main")
        sha2 = git(box, "rev-parse", "HEAD").stdout.strip()
        open(os.path.join(mac, "mine.txt"), "w").write("my own uncommitted work\n")

        sync = _pull_box_work(mac, "main", sha2)
        check("NOT be merged" in sync or "NOT merged" in sync,
              "a dirty tree is fetched but not merged: " + sync)
        have = git(mac, "cat-file", "-e", sha2 + "^{commit}")
        check(have.returncode == 0, "the commit is on the Mac all the same")
        check(not os.path.exists(os.path.join(mac, "second.py")),
              "and the working tree was left exactly as the user had it")
        check(open(os.path.join(mac, "mine.txt")).read().startswith("my own"),
              "the user's own uncommitted file is untouched")

        # A commit that was never pushed must be reported, not waited on for ever.
        saved_wait = globals()["PULL_WAIT"]
        globals()["PULL_WAIT"] = 0
        try:
            sync = _pull_box_work(mac, "main", "0" * 40)
            check("never arrived" in sync, "an unpushed commit is reported: " + sync)
        finally:
            globals()["PULL_WAIT"] = saved_wait

        sync = _pull_box_work(os.path.join(tmpdir, "not-a-repo"), "main", sha)
        check("does not exist" in sync, "a missing local folder is reported")
    finally:
        VPS_PATH_MAP = saved_map
        shutil.rmtree(tmpdir, ignore_errors=True)

    if failures:
        print("handover selftest FAIL: %d check(s) failed" % len(failures),
              file=sys.stderr)
        return 1
    print("VERIFY_OK")
    return 0


def _run_needs_dump():
    """Print the dot and the reason for every live session, and change nothing.

    The reason is the half of Focus mode that can be WRONG - a dot is one of
    four colours and is years old, a headline is a sentence scraped or stamped
    about a specific prompt, and a card that misreads the question costs trust
    the first time it happens. So this exists to be read against the real screens
    rather than asserted against fixtures: run it, look at the sessions, and
    judge whether each line is what that session would say about itself.

    Read-only. It attaches no view, types nothing, and reports no size, so it
    cannot disturb the sessions it is describing.
    """
    res = terminal_manager.all_states()
    states, needs = res.get("states", {}), res.get("needs", {})
    if not states:
        print("no live sessions")
        return 0
    rows = terminal_manager.list_sessions().get("sessions", [])
    name_of = {r.get("id"): r.get("name", "") for r in rows}
    width = max((len(name_of.get(sid, sid)) for sid in states), default=10)
    print(f"{'session'.ljust(width)}  {'dot'.ljust(9)}  {'kind'.ljust(9)}  source  headline")
    for sid, st in sorted(states.items(), key=lambda kv: name_of.get(kv[0], kv[0])):
        n = needs.get(sid) or {}
        print(f"{name_of.get(sid, sid).ljust(width)}  {st.ljust(9)}  "
              f"{(n.get('kind') or '-').ljust(9)}  "
              f"{(n.get('source') or '-').ljust(6)}  {n.get('headline') or ''}")
    print(f"\n{len(needs)} of {len(states)} sessions want you.")
    return 0


def _bug_session_counts():
    """How many sessions, nothing about them - names and folders stay here."""
    out = {"vps": bool(_vps_enabled())}
    try:
        tm = _import_manager()
        out["local"] = len(tm.list_sessions()) if tm else None
    except Exception:
        out["local"] = None
    return out


def main():
    parser = argparse.ArgumentParser(description="Standalone local terminal server")
    parser.add_argument("--port", type=int, default=8722)
    parser.add_argument("--home", default=None,
                        help="directory new terminal sessions start in")
    parser.add_argument("--vps-url", default=None,
                        help="base url of the :3333 dashboard to aggregate "
                             "(e.g. http://192.0.2.10:3333)")
    parser.add_argument("--vps-token", default=None,
                        help="dashboard Bearer token for --vps-url")
    parser.add_argument("--selftest", action="store_true",
                        help="round-trip a token through a real tmux shell, then exit")
    parser.add_argument("--selftest-setup", action="store_true",
                        help="exercise the first-run setup API against a throwaway "
                             "config, then exit (no tmux, no network)")
    parser.add_argument("--selftest-multi", action="store_true",
                        help="drive two real shells down one merged stream and "
                             "assert each one's output is tagged with its own "
                             "session, then exit")
    parser.add_argument("--selftest-needs", action="store_true",
                        help="print what every live session wants, and where "
                             "that answer came from, then exit (read-only)")
    parser.add_argument("--selftest-handover", action="store_true",
                        help="exercise the VPS -> Mac handover's path map, brief "
                             "header and git step against real throwaway repos, "
                             "then exit (no tmux, no network)")
    parser.add_argument("--latency-report", nargs="?", const=7, type=int,
                        metavar="DAYS",
                        help="summarise the typing-latency log (default: last 7 "
                             "days), then exit (read-only)")
    args = parser.parse_args()
    if (args.selftest or args.selftest_multi or args.selftest_setup
            or args.selftest_handover):
        if not _selftest_isolate():
            sys.exit(2)
    if args.latency_report is not None:
        print(latency_report(args.latency_report))
        sys.exit(0)

    # Set TERMINAL_HOME BEFORE importing terminal_manager: it reads the env var
    # at import time to fix where new sessions are created. The flag wins, then
    # the folder the user picked during setup; with neither (a fresh install,
    # about to run setup) fall back to the home directory rather than to
    # whatever folder the app happens to be installed in.
    home = (os.path.abspath(os.path.expanduser(args.home)) if args.home
            else setup.configured_home())
    os.environ["TERMINAL_HOME"] = home or os.path.expanduser("~")

    if args.selftest:
        sys.exit(_run_selftest())
    if args.selftest_multi:
        sys.exit(_run_multi_selftest())
    if args.selftest_setup:
        sys.exit(_run_setup_selftest())
    if args.selftest_needs:
        _import_manager()
        sys.exit(_run_needs_dump())
    if args.selftest_handover:
        _import_manager()
        sys.exit(_run_handover_selftest())

    # Resolve the optional VPS proxy (flags > env > the config's vps block).
    base, _tok = _load_vps_config(args.vps_url, args.vps_token)
    if _vps_enabled():
        print(f"Aggregating VPS sessions from {base}")

    _import_manager()
    _start_vps_poller()
    _start_collab_poller()
    _start_lifeboat()
    bugreport.start_background_flush()
    print(browserbridge.boot())
    # Said once, never acted on: updating the hooks is the user's click.
    try:
        hs = hookinstall.status(HOOKS_SRC)
        print("Status hooks: %s%s" % (hs["state"].replace("_", " "),
                                       "" if hs["state"] == "up_to_date"
                                       else " (Settings > About & updates)"))
    except Exception as e:
        print("Status hooks: could not check (%s)" % e)

    if setup.is_complete():
        print(f"Working directory: {os.environ['TERMINAL_HOME']}")
    else:
        print("First run: the app will ask for a Claude login and a folder.")

    httpd = _make_server(args.port)
    print(f"Terminal server on http://127.0.0.1:{args.port}  (Ctrl-C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        terminal_manager.stop_all()
        httpd.server_close()


if __name__ == "__main__":
    main()
