#!/usr/bin/env python3
"""Measure the vps: transport: a Mac engine relaying to a local box.

    python3 bench_vps.py [--src DIR] [--box-shared DIR] [--shape NAME ...]

Runs the box server.py locally (box/tests/box_serve.py), optionally behind
fakeedge.py (TLS, keep-alive towards the Mac, a fresh connection per request
to the box, like the Cloudflare edge), and a Mac engine in-process from --src
(default: this folder; point it at an older checkout to get "before" figures).
Then, per shape:

  call       a plain GET to the box through the engine's own helper
  type       "hello world" typed 35 ms apart through the Mac's /input, with the
             page's own queue rule (one request in flight; single characters
             typed meanwhile go together) - when each key reaches the app on
             the box, and in how many reads (one per key is typing; fewer is a
             paste)
  key        one key at a time, 400 ms apart: Mac ack and arrival at the app
  scroll     a 3-line wheel step through the Mac's /scroll: answer, and when
             the 3 wheel reports reach the fullscreen app on the box

Shapes: direct (Mac -> box over HTTP), edge (TLS edge, no added delay), real
(TLS edge with an 80 ms round trip and 150 ms per new connection, which is the
hop measured from this Mac to the real box: TCP 45 ms + TLS 108 ms, and 88 ms
for a request on a kept-alive connection).

Ports 8778 (box), 8779 (edge), 8780 (Mac engine). Its own tmux sockets
(testenv + the box harness), never the user's. Not a test (no test_ prefix).
"""
import argparse
import base64
import json
import os
import shlex
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BOX_PORT, EDGE_PORT, MAC_PORT = 8778, 8779, 8780
SHAPES = {"direct": None, "edge": (0.0, 0.0), "real": (0.080, 0.150)}


def p50(xs):
    return statistics.median(xs) if xs else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=HERE)
    ap.add_argument("--box-shared", default="")
    ap.add_argument("--shape", action="append")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    src = os.path.abspath(args.src)
    sys.path.insert(0, src)
    sys.path.insert(0, HERE)
    import testenv  # noqa: E402
    testenv.isolate("benchvps")
    import fakeedge  # noqa: E402
    import fakekeylog  # noqa: E402
    # The edge's certificate is self-signed; trust it for this process only.
    ssl._create_default_https_context = ssl._create_unverified_context

    workdir = tempfile.mkdtemp(prefix="mts-benchvps-")
    env = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    if args.box_shared:
        env["BOX_SHARED_DIR"] = os.path.abspath(args.box_shared)
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=env, text=True)
    info = json.loads(box.stdout.readline())
    os.environ["TERMINAL_HOME"] = workdir
    import server  # noqa: E402  (from --src)
    server.setup.save_config({"setupComplete": True, "home": workdir})
    server._import_manager()
    server.VPS_TOKEN = info["token"]
    httpd = server._make_server(MAC_PORT)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % MAC_PORT
    results = {}

    def post(path, obj, timeout=20):
        req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def box_tmux(*a):
        return subprocess.run(["tmux", "-L", info["socket"], *a],
                              capture_output=True, text=True, timeout=10)

    def wait_for(fn, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.02)
        return fn()

    edge = None
    try:
        for shape in (args.shape or ["direct", "edge", "real"]):
            if edge:
                edge.close()
                edge = None
            if SHAPES[shape] is None:
                server.VPS_BASE = "http://127.0.0.1:%d" % BOX_PORT
            else:
                rtt, cc = SHAPES[shape]
                edge = fakeedge.Edge(EDGE_PORT, BOX_PORT, rtt=rtt, connect_cost=cc, tls=True)
                server.VPS_BASE = edge.url
            pool = getattr(server, "_box_pool", None)
            if pool is not None:
                pool.clear()
            res = results[shape] = {}

            # call
            server._vps_get("/api/terminal/sessions")
            ts = []
            for _ in range(20):
                t0 = time.time()
                server._vps_get("/api/terminal/sessions")
                ts.append((time.time() - t0) * 1000)
            res["call_ms"] = round(p50(ts), 1)

            # a session on the box with a key logger in it, and a page's stream open
            r = post("/api/terminal/start", {"host": "vps", "name": "Bench", "autostart": False})
            sid = r["session"]["id"]
            stop = threading.Event()

            def hold_stream():
                try:
                    with urllib.request.urlopen(base + "/api/terminal/stream-multi?sids="
                                                + sid, timeout=120) as resp:
                        for _ in resp:
                            if stop.is_set():
                                return
                except Exception:
                    pass
            threading.Thread(target=hold_stream, daemon=True).start()
            wait_for(lambda: box_tmux("has-session", "-t", "web-" + sid[4:]).returncode == 0)
            time.sleep(1.0)
            log = os.path.join(workdir, "keys-%s.log" % shape)
            cmd = " ".join(shlex.quote(x) for x in [sys.executable, os.path.join(HERE, "fakekeylog.py"), log])
            post("/api/terminal/input", {"sid": sid, "data": cmd + "\r"})
            wait_for(lambda: "KEYLOG-READY" in box_tmux("capture-pane", "-p", "-t",
                                                         "web-" + sid[4:]).stdout, 15)
            time.sleep(0.3)

            # type: the page's queue rule, keys 35 ms apart
            def type_text(text, gap):
                q, lock = [], threading.Lock()
                state = {"busy": False}
                acks = []
                cv = threading.Condition(lock)
                solo = {"\r", "\n", "\x1b", "\x03", "\x04", "\t"}

                def next_write():
                    out = q.pop(0)
                    if len(out) != 1 or out in solo:
                        return out
                    while q and len(q[0]) == 1 and q[0] not in solo:
                        out += q.pop(0)
                    return out

                def worker():
                    while True:
                        with cv:
                            while not q:
                                if state.get("done"):
                                    return
                                cv.wait(0.05)
                            data = next_write()
                        t0 = time.time()
                        post("/api/terminal/input", {"sid": sid, "data": data})
                        acks.append((time.time() - t0) * 1000)
                th = threading.Thread(target=worker, daemon=True)
                th.start()
                typed = []
                for ch in text:
                    with cv:
                        q.append(ch)
                        typed.append(time.time())
                        cv.notify()
                    time.sleep(gap)
                with cv:
                    state["done"] = True
                th.join(30)
                return typed, acks

            def arrivals(text, start_count):
                def got():
                    rd = fakekeylog.reads(log)[start_count:]
                    return rd if sum(len(b) for _, b in rd) >= len(text) else None
                rd = wait_for(got, 30) or fakekeylog.reads(log)[start_count:]
                times = []
                for t, b in rd:
                    times.extend([t] * len(b))
                return rd, times

            lat, reads_n, acks_all = [], [], []
            for _ in range(3):
                n0 = len(fakekeylog.reads(log))
                typed, acks = type_text("hello world", 0.035)
                rd, times = arrivals("hello world", n0)
                reads_n.append(len(rd))
                acks_all += acks
                lat += [(a - t) * 1000 for a, t in zip(times, typed)]
                time.sleep(0.5)
            res["type_reads"] = reads_n
            res["type_chunks"] = [b.decode("utf-8", "replace") for _, b in rd]
            res["type_arrive_p50_ms"] = round(p50(lat), 1)
            res["type_arrive_max_ms"] = round(max(lat), 1)
            res["type_ack_p50_ms"] = round(p50(acks_all), 1)

            # key: one at a time
            lat, acks = [], []
            for i in range(15):
                n0 = len(fakekeylog.reads(log))
                t0 = time.time()
                post("/api/terminal/input", {"sid": sid, "data": "k"})
                acks.append((time.time() - t0) * 1000)
                rd = wait_for(lambda: fakekeylog.reads(log)[n0:], 10)
                if rd:
                    lat.append((rd[0][0] - t0) * 1000)
                time.sleep(0.4)
            res["key_ack_p50_ms"] = round(p50(acks), 1)
            res["key_arrive_p50_ms"] = round(p50(lat), 1)
            post("/api/terminal/input", {"sid": sid, "data": "\x1d"})
            time.sleep(0.5)

            # scroll: a fullscreen app on the same session
            app_log = os.path.join(workdir, "app-%s.log" % shape)
            open(app_log, "wb").close()
            cmd = " ".join(shlex.quote(x) for x in [sys.executable,
                                                     os.path.join(src, "fakefullscreen.py")
                                                     if os.path.exists(os.path.join(src, "fakefullscreen.py"))
                                                     else os.path.join(HERE, "fakefullscreen.py"),
                                                     app_log])
            post("/api/terminal/input", {"sid": sid, "data": cmd + "\r"})
            wait_for(lambda: "READY" in box_tmux("capture-pane", "-p", "-t",
                                                 "web-" + sid[4:]).stdout, 15)
            time.sleep(0.5)

            def ups():
                with open(app_log, "rb") as fh:
                    return fh.read().count(b"\x1b[<64;")
            answers, lat = [], []
            for _ in range(15):
                n0 = ups()
                t0 = time.time()
                post("/api/terminal/scroll", {"sid": sid, "lines": -3, "col": 5, "row": 5})
                answers.append((time.time() - t0) * 1000)
                if wait_for(lambda: ups() >= n0 + 3, 10):
                    lat.append((time.time() - t0) * 1000)
                time.sleep(0.3)
            res["scroll_answer_p50_ms"] = round(p50(answers), 1)
            res["scroll_arrive_p50_ms"] = round(p50(lat), 1)
            res["box_connections"] = edge.accepts if edge else None
            post("/api/terminal/input", {"sid": sid, "data": "Q"})
            stop.set()
            post("/api/terminal/stop", {"sid": sid})
            time.sleep(0.5)
            print(json.dumps({"shape": shape, "label": args.label, **res}), flush=True)
    finally:
        if edge:
            edge.close()
        httpd.shutdown()
        try:
            box.stdin.close()
            box.wait(timeout=15)
        except Exception:
            box.kill()
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)
    testenv.exit(0)


if __name__ == "__main__":
    main()
