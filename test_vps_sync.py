#!/usr/bin/env python3
"""The Mac's half of talking to the box, against a fake box over real HTTP.

The fake box is a small HTTP server on 127.0.0.1 (a port in 8774-8777) that
answers the box's routes with the box's shapes and records every request it
gets, so "the box was never asked" is observed, not assumed. The Mac server is
the real one, in-process, on an ephemeral port. It proves:

  the 3 s poll cannot undo the write-through: a poll that was already in
  flight when a session was created (or stopped) does not drop (or bring
  back) that session,
  lifeboat restore through the box reports failures under the Mac's own
  vps: ids, and a box that cannot restore (404, unreachable) is a failure,
  never "Restored 0",
  the lifeboat says whether the box's own lifeboat has answered (vps_known),
  which the page waits for before letting go of a vps: session's folder,
  a bare "vps:" sid is refused, and never reaches the box (whose stream
  would start a shell for it),
  clipdebug for a vps: pane is logged on this Mac instead of 404ing on the box,
  stale wt/* branches on the box are listed (tagged host "vps") and their
  prune is sent to the box,
  send-to-vps puts its new box session into the listing at once and quotes
  the cd path; a worktree removal on the box takes its sessions out at once.

Run: python3 test_vps_sync.py
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("vpssync")
_WORK = os.path.realpath(tempfile.mkdtemp(prefix="mts-vpssync-"))
# Repo discovery stays inside the scratch folder: never this Mac's real repos.
os.environ["MTS_REPO_ROOTS"] = _WORK

PORTS = [int(p) for p in os.environ.get("MTS_FAKE_BOX_PORTS", "8774 8775 8776 8777").split()]

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


class Box:
    """State of the fake box, shared with its handler."""
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = []           # rows as the box lists them (box-local ids)
        self.delay = 0.0             # seconds a /sessions answer is held back
        self.seen = []               # (method, path, query or body)
        self.lifeboat = (200, {"ok": True, "local": [], "ready": True})
        self.restore = (200, {"ok": True, "restored": [], "failed": []})
        self.stale = {"ok": True, "repos": [], "total": 0}
        self.next_id = 0
        self.boot = "b1"
        self.list_delay = 0.0        # seconds /worktrees and /repos are held back
        self.groups = [{"id": "g1", "name": "G1", "sessions": ["s1"]}]

    def saw(self, method, path):
        with self.lock:
            return [s for s in self.seen if s[0] == method and s[1] == path]


BOX = Box()


class BoxHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        with BOX.lock:
            BOX.seen.append(("GET", u.path, parse_qs(u.query)))
        if u.path == "/api/terminal/sessions":
            with BOX.lock:
                rows = [dict(r) for r in BOX.sessions]      # the answer as of NOW
            time.sleep(BOX.delay)                          # ...delivered later
            self._send(200, {"ok": True, "sessions": rows, "boot": BOX.boot})
        elif u.path == "/api/terminal/states":
            self._send(200, {"ok": True, "states": {}, "needs": {}, "plans": {}, "files": {}})
        elif u.path == "/api/terminal/lifeboat":
            code, body = BOX.lifeboat
            self._send(code, body)
        elif u.path in ("/api/terminal/worktrees", "/api/terminal/repos"):
            time.sleep(BOX.list_delay)
            with BOX.lock:
                groups = [dict(g) for g in BOX.groups]
            if u.path.endswith("/repos"):
                self._send(200, {"ok": True, "repos": [{"path": "/home/aihub/AI-Hub"}],
                                 "default": "/home/aihub/AI-Hub"})
            else:
                self._send(200, {"ok": True, "worktrees": groups, "current_branch": "main",
                                 "folder": "/home/aihub/AI-Hub", "max_sessions": 6})
        elif u.path == "/api/terminal/worktree/stale":
            self._send(200, BOX.stale)
        elif u.path == "/api/terminal/stream":
            self._send(400, {"ok": False, "error": "fake box: no streams"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        with BOX.lock:
            BOX.seen.append(("POST", u.path, body))
        if u.path == "/api/terminal/start":
            with BOX.lock:
                BOX.next_id += 1
                row = {"id": "new%d" % BOX.next_id, "name": body.get("name") or "x",
                       "alive": True, "worktree": ""}
                BOX.sessions.append(row)
            self._send(200, {"ok": True, "session": dict(row)})
        elif u.path == "/api/terminal/stop":
            with BOX.lock:
                BOX.sessions = [r for r in BOX.sessions if r["id"] != body.get("sid")]
            self._send(200, {"ok": True})
        elif u.path == "/api/terminal/rename":
            with BOX.lock:
                row = next((r for r in BOX.sessions if r["id"] == body.get("sid")), None)
                if row:
                    row["name"] = body.get("name")
            self._send(200, {"ok": bool(row), "session": dict(row or {})})
        elif u.path == "/api/terminal/lifeboat/restore":
            code, res = BOX.restore
            self._send(code, res)
        elif u.path == "/api/terminal/lifeboat/dismiss":
            self._send(200, {"ok": True, "restored": [], "failed": []})
        elif u.path == "/api/terminal/worktree/remove":
            with BOX.lock:
                BOX.sessions = [r for r in BOX.sessions if r.get("worktree") != body.get("id")]
            self._send(200, {"ok": True, "closed": 2})
        elif u.path in ("/api/terminal/worktree/prune-branches", "/api/terminal/input"):
            self._send(200, {"ok": True, "deleted": body.get("branches", [])})
        else:
            self._send(404, {"error": "not found"})


def free_port(ports):
    for p in ports:
        s = socket.socket()
        # The fake box binds with SO_REUSEADDR (ThreadingHTTPServer), so the
        # probe must too: without it a port a previous run left in TIME_WAIT
        # reads as taken, and four such ports was "no free port".
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    raise SystemExit("no free port in %s" % ports)


def main():
    work = _WORK
    os.environ["TERMINAL_HOME"] = work
    import server
    server.setup.save_config({"setupComplete": True, "home": work})
    tm = server._import_manager()
    tm.START_DIR = work
    import lifeboat
    server.lifeboat = lifeboat
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0

    print("A PORT A PREVIOUS RUN LEFT IN TIME_WAIT IS STILL FREE")
    # A port of this check's own (8834-8837, never the fake box's): put it in
    # TIME_WAIT the way a previous run's fake box leaves it - the server side
    # closes first - then probe it as the fake box's port would be.
    tw_port = None
    for p in (8837, 8836, 8835, 8834):
        try:
            lst = socket.socket()
            lst.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            lst.bind(("127.0.0.1", p))
            lst.listen(1)
        except OSError:
            lst.close()
            continue
        cli = socket.create_connection(("127.0.0.1", p), timeout=5)
        acc, _ = lst.accept()
        acc.close()
        cli.recv(1)
        cli.close()
        lst.close()
        tw_port = p
        break
    try:
        got = free_port([tw_port]) if tw_port else None
    except SystemExit:
        got = None
    check(tw_port and got == tw_port,
          "the port probe takes a port in TIME_WAIT (SO_REUSEADDR) (%s)" % tw_port)

    box_port = free_port(PORTS)
    boxd = ThreadingHTTPServer(("127.0.0.1", box_port), BoxHandler)
    boxd.daemon_threads = True
    threading.Thread(target=boxd.serve_forever, daemon=True).start()
    server.VPS_BASE = "http://127.0.0.1:%d" % box_port
    server.VPS_TOKEN = "test-token"

    httpd = server._make_server(0)
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(method, path, obj=None):
        data = json.dumps(obj).encode() if obj is not None else None
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None

    def snap_ids():
        return sorted(r["id"] for r in server._vps_snapshot()["sessions"])

    try:
        print("THE POLL CANNOT UNDO THE WRITE-THROUGH")
        BOX.sessions = [{"id": "old1", "name": "Old", "alive": True, "worktree": ""}]
        server._vps_poll_once()
        check(snap_ids() == ["vps:old1"], "the poller sees the box's one session")
        BOX.delay = 0.8
        poll = threading.Thread(target=server._vps_poll_once)
        poll.start()
        time.sleep(0.25)              # the box has read its listing; the answer is on its way
        code, r = call("POST", "/api/terminal/start", {"host": "vps", "name": "Fresh"})
        new = (r.get("session") or {}).get("id")
        check(code == 200 and new == "vps:new1", "a session is created on the box (%s)" % new)
        check(new in snap_ids(), "and is in the listing at once (write-through)")
        poll.join()
        check(new in snap_ids(),
              "a poll that was in flight before the create does not drop it (%s)" % snap_ids())
        BOX.delay = 0.0
        server._vps_poll_once()
        check(snap_ids() == ["vps:new1", "vps:old1"], "the next poll agrees with the box")

        BOX.delay = 0.8
        poll = threading.Thread(target=server._vps_poll_once)
        poll.start()
        time.sleep(0.25)
        code, r = call("POST", "/api/terminal/stop", {"sid": "vps:new1"})
        check(r.get("ok") and "vps:new1" not in snap_ids(), "a stop takes it out at once")
        poll.join()
        check("vps:new1" not in snap_ids(),
              "a poll that was in flight before the stop does not bring it back (%s)" % snap_ids())
        BOX.delay = 0.0
        server._vps_poll_once()
        check(snap_ids() == ["vps:old1"] and not getattr(server, "_vps_ops", []),
              "a later poll confirms it, and the pending ops are let go")

        print("\nA RENAME SHOWS AT ONCE, AND NO IN-FLIGHT POLL UNDOES IT (final sweep N3)")
        names = lambda: {r["id"]: r.get("name") for r in server._vps_snapshot()["sessions"]}
        BOX.delay = 0.8
        poll = threading.Thread(target=server._vps_poll_once)
        poll.start()
        time.sleep(0.25)
        code, r = call("POST", "/api/terminal/rename", {"sid": "vps:old1", "name": "Renamed"})
        check(r.get("ok") and names().get("vps:old1") == "Renamed",
              "the snapshot has the new name as soon as the rename returns (%s)" % names())
        check((r.get("session") or {}).get("id") == "vps:old1",
              "and the reply names the session as the page knows it (%s)" % (r.get("session") or {}).get("id"))
        poll.join()
        check(names().get("vps:old1") == "Renamed",
              "a poll that was in flight before the rename does not flick it back (%s)" % names())
        BOX.delay = 0.0
        server._vps_poll_once()
        check(names().get("vps:old1") == "Renamed", "and the next poll agrees with the box")

        print("\n/worktrees AND /repos NEVER WAIT ON A SLOW BOX (final sweep, sessions #2)")
        server._vps_poll_once()
        call("GET", "/api/terminal/repos")    # warms the LOCAL repo scan (slow, cached 30 s)
        server._vps_cache_drop("/api/terminal/repos", "/api/terminal/worktrees")
        # Twice the Mac's 1.5 s first wait, and 3 s inside its 6 s request
        # timeout: 4 s left too little room on a loaded Mac, where the fetch
        # timed out and the cache held "nothing" instead of the box's answer.
        BOX.list_delay = 3.0
        t0 = time.time()
        code, r = call("GET", "/api/terminal/worktrees")
        t1 = time.time() - t0
        check(code == 200 and t1 < 3.0 and r["hosts"]["vps"].get("loading"),
              "the first ask answers within the short wait, marked loading (%.1f s)" % t1)
        t0 = time.time()
        code, r = call("GET", "/api/terminal/repos")
        t2 = time.time() - t0
        check(code == 200 and t2 < 3.0, "the same for /repos (%.1f s)" % t2)
        # The background fetch lands after the box's 3 s. Under load it can
        # take longer, so wait for it to have landed (each ask must still be
        # answered at once) rather than sleeping a fixed 4.5 s, then time one
        # more ask against the cache.
        vps_ids = lambda r: [g["id"] for g in r.get("worktrees", []) if g.get("host") == "vps"]
        end, slowest = time.time() + 20, 0.0
        time.sleep(2.5)
        while time.time() < end:
            t0 = time.time()
            code, r = call("GET", "/api/terminal/worktrees")
            slowest = max(slowest, time.time() - t0)
            if vps_ids(r) == ["vps:g1"]:
                break
            time.sleep(0.25)
        check(slowest < 3.0, "every ask while the fetch is out is answered within the short wait "
              "(slowest %.2f s)" % slowest)
        t0 = time.time()
        code, r = call("GET", "/api/terminal/worktrees")
        t3 = time.time() - t0
        check(t3 < 1.0 and [g["id"] for g in r.get("worktrees", []) if g.get("host") == "vps"] == ["vps:g1"],
              "then it is served from the cache at once (%.2f s, %s)"
              % (t3, [g["id"] for g in r.get("worktrees", [])]))
        time.sleep(server._VPS_CACHE_FRESH + 0.5)
        t0 = time.time()
        code, r = call("GET", "/api/terminal/worktrees")
        t4 = time.time() - t0
        check(t4 < 1.0 and "vps:g1" in [g["id"] for g in r.get("worktrees", [])],
              "a stale answer is still served at once while it refreshes (%.2f s)" % t4)
        BOX.list_delay = 0.0
        BOX.groups = [{"id": "g2", "name": "G2", "sessions": []}]
        code, r = call("POST", "/api/terminal/worktree/remove", {"id": "vps:g1"})
        # Fresh means the old g1 is never served again. Under load the first
        # ask may come back "loading" before the refetch lands; that is not
        # stale, so ask until g2 shows, and fail on any g1 seen on the way.
        seen, end = [], time.time() + 10
        while time.time() < end:
            code, r = call("GET", "/api/terminal/worktrees")
            seen.append(vps_ids(r))
            if "vps:g2" in seen[-1]:
                break
            time.sleep(0.2)
        check(seen and "vps:g2" in seen[-1] and not any("vps:g1" in x for x in seen),
              "a worktree change through here drops the cache: the next list is fresh (%s)"
              % seen[-3:])

        print("\nLIFEBOAT RESTORE THROUGH THE BOX")
        BOX.restore = (200, {"ok": False, "restored": [], "failed": [{"sid": "abc123", "error": "boom"}]})
        code, r = call("POST", "/api/terminal/lifeboat/restore", {"sids": ["vps:abc123"]})
        check([f.get("sid") for f in r.get("failed", [])] == ["vps:abc123"],
              "a failure comes back under the Mac's id vps:abc123 (%s)" % r.get("failed"))
        check(r.get("ok") is False, "and the answer is not ok")
        BOX.restore = (404, {"error": "not found"})
        code, r = call("POST", "/api/terminal/lifeboat/restore", {"sids": ["vps:abc123", "vps:def456"]})
        check(r.get("ok") is False and sorted(f["sid"] for f in r.get("failed", []))
              == ["vps:abc123", "vps:def456"],
              "a box with no lifeboat (404) fails every session sent (%s)" % r)
        BOX.restore = (200, {"ok": True, "restored": ["abc123"], "failed": []})
        code, r = call("POST", "/api/terminal/lifeboat/restore", {"sids": ["vps:abc123", "vps:def456"]})
        check(r.get("restored") == ["vps:abc123"] and [f["sid"] for f in r["failed"]] == ["vps:def456"],
              "one the box left out of its answer is a failure too (%s)" % r)
        saved = server.VPS_BASE
        server.VPS_BASE = "http://127.0.0.1:%d" % free_port([p for p in PORTS if p != box_port])
        code, r = call("POST", "/api/terminal/lifeboat/restore", {"sids": ["vps:abc123"]})
        server.VPS_BASE = saved
        check(r.get("ok") is False and r.get("failed") and r["failed"][0]["sid"] == "vps:abc123"
              and "unreachable" in r["failed"][0].get("error", ""),
              "an unreachable box is a failure, not 'Restored 0' (%s)" % r)
        BOX.restore = (200, {"ok": True, "restored": [], "failed": []})
        code, r = call("POST", "/api/terminal/lifeboat/dismiss", {"sids": ["vps:abc123"]})
        check(r.get("ok") is True and not r.get("failed"), "a dismiss the box accepts is ok")

        print("\nTHE PAGE KNOWS WHEN THE BOX'S LIFEBOAT HAS ANSWERED")
        server._vps_poll_once()
        BOX.lifeboat = (200, {"ok": True, "local": [], "ready": False})
        code, r = call("GET", "/api/terminal/lifeboat")
        check(r.get("vps_known") is False, "a box lifeboat that has not looked yet -> vps_known false")
        BOX.lifeboat = (200, {"ok": True, "local": [{"sid": "lost1", "name": "L"}], "ready": True})
        code, r = call("GET", "/api/terminal/lifeboat")
        check(r.get("vps_known") is True and [e["sid"] for e in r["vps"]] == ["vps:lost1"],
              "once it has, vps_known true and its lost sessions listed as vps: ids")
        BOX.lifeboat = (404, {"error": "not found"})
        code, r = call("GET", "/api/terminal/lifeboat")
        check(r.get("vps_known") is False and r.get("vps_unsupported") is True,
              "a box with no lifeboat says so (vps_unsupported), and never lets folders go")
        BOX.lifeboat = (200, {"ok": True, "local": []})
        code, r = call("GET", "/api/terminal/lifeboat")
        check(r.get("vps_known") is False, "nor does one that does not say `ready`")

        print("\nTHE BOX'S BOOT ID REACHES THE PAGE")
        BOX.boot = "b1700000000"
        server._vps_poll_once()
        code, r = call("GET", "/api/terminal/sessions")
        check(r.get("vps", {}).get("boot") == "b1700000000",
              "the sessions answer carries the box's boot id (%s)" % r.get("vps"))
        BOX.boot = "b1700009999"
        server._vps_poll_once()
        code, r = call("GET", "/api/terminal/sessions")
        check(r.get("vps", {}).get("boot") == "b1700009999", "and a reboot changes it")

        print("\nA BARE vps: SID")
        before = len(BOX.seen)
        code, r = call("POST", "/api/terminal/input", {"sid": "vps:", "data": "ls\r"})
        check(code == 400, "input for sid 'vps:' -> 400 (%s)" % code)
        code, r = call("GET", "/api/terminal/stream?sid=vps:")
        check(code == 400, "stream for sid 'vps:' -> 400 (%s)" % code)
        ev = list(server._session_event_source("vps:"))
        check(ev and ev[0].get("type") == "error", "the multi-stream source gives an error event")
        check(server._vps_open_stream("") is None, "and the relay refuses an empty id")
        check(len(BOX.seen) == before, "none of it reached the box (%s)" % BOX.seen[before:])

        print("\nCLIPDEBUG FOR A vps: PANE")
        code, r = call("POST", "/api/terminal/clipdebug", {"sid": "vps:old1", "step": "copy-probe-s07"})
        check(code == 200 and r.get("ok"), "answers ok")
        check(not BOX.saw("POST", "/api/terminal/clipdebug"), "and was not forwarded to the box")
        try:
            logged = "copy-probe-s07" in open(server.CLIP_LOG, encoding="utf-8").read()
        except OSError:
            logged = False
        check(logged, "it is in this Mac's clip log")

        print("\nSTALE BRANCHES ON THE BOX")
        BOX.stale = {"ok": True, "total": 1,
                     "repos": [{"repo": "/home/aihub/AI-Hub-autoloop", "name": "AI-Hub-autoloop",
                                "branches": ["wt/test"]}]}
        code, r = call("GET", "/api/terminal/worktree/stale")
        vrows = [x for x in r.get("repos", []) if x.get("host") == "vps"]
        check(r.get("ok") and vrows and vrows[0]["branches"] == ["wt/test"],
              "the box's empty branches are listed, tagged host vps (%s)" % r.get("repos"))
        check(r.get("total", 0) >= 1, "and counted in the total")
        code, r = call("POST", "/api/terminal/worktree/prune-branches",
                       {"repo": "/home/aihub/AI-Hub-autoloop", "branches": ["wt/test"], "host": "vps"})
        sent = BOX.saw("POST", "/api/terminal/worktree/prune-branches")
        check(sent and sent[-1][2] == {"repo": "/home/aihub/AI-Hub-autoloop", "branches": ["wt/test"]},
              "a prune for them goes to the box (%s)" % (sent[-1][2] if sent else None))

        print("\nSEND-TO-VPS AND WORKTREE REMOVAL")
        spaced = os.path.join(work, "my repo")
        os.makedirs(spaced)
        server.VPS_PATH_MAP.clear()
        server.VPS_PATH_MAP[spaced] = "/home/aihub/my repo"
        st = tm.start_session(name="Shell here", cwd=spaced)
        lsid = st["session"]["id"]
        time.sleep(0.5)
        res = server.send_local_to_vps(lsid, confirm=True)
        nid = (res.get("session") or {}).get("id")
        check(res.get("ok") and nid in snap_ids(),
              "the box session it made is listed at once (%s)" % (nid or res))
        typed = [b.get("data", "") for _, p, b in BOX.saw("POST", "/api/terminal/input")]
        check(any(t == "cd '/home/aihub/my repo'\r" for t in typed),
              "the cd into a path with a space is quoted (%r)" % typed[-1:])
        BOX.sessions = [{"id": "w1", "worktree": "feat", "alive": True},
                        {"id": "w2", "worktree": "feat", "alive": True},
                        {"id": "old1", "worktree": "", "alive": True}]
        server._vps_poll_once()
        BOX.delay = 0.0
        code, r = call("POST", "/api/terminal/worktree/remove", {"id": "vps:feat", "force": True})
        check(r.get("ok") and snap_ids() == ["vps:old1"],
              "a removed box worktree's sessions leave the listing at once (%s)" % snap_ids())
    finally:
        httpd.shutdown()
        boxd.shutdown()
        boxd.server_close()
        shutil.rmtree(work, ignore_errors=True)

    print(f"\n{passed} checks passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
