#!/usr/bin/env python3
"""A stand-in for the Cloudflare edge between the Mac and the box, for tests.

The real hop is Mac -> TLS -> Cloudflare edge -> tunnel -> box :3333. The box
speaks HTTP/1.0 and closes every connection, but that never reaches the Mac:
the edge keeps the Mac's TLS connection alive and opens its own to the origin.
This does the same on loopback, so a Mac engine pointed at it sees what it sees
in real life:

  - HTTP/1.1 keep-alive towards the Mac (TLS optional, self-signed),
  - a fresh connection to the box for every request,
  - an optional round-trip delay per request and a set-up cost per new
    connection (TCP + TLS), to stand in for the tunnel,
  - a log of every request (path, JSON body, times) and a count of the
    connections the Mac opened,
  - `down()` / `up()` to play a box that has gone away, `missing` to play an
    older box without some route (404), `hold` / `hold_next()` to make the
    box slow on one route, `drop_after` to let the box act on a request and
    then cut the Mac's connection before the answer (a tunnel that broke),
    `frozen` for a silent drop (a Wi-Fi switch, a sleep): nothing answers
    and nothing closes; a request whose sender gives up and closes while
    frozen is lost, one still waiting is passed on when it thaws.

Streams (a response with no Content-Length, the SSE relay) are passed through
as they arrive, delayed by half the round trip, and end the connection.

Not a test itself (no test_ prefix), and not shipped in the app bundle.
"""
import json
import os
import select
import socket
import ssl
import subprocess
import tempfile
import threading
import time


def make_cert(folder):
    """A throwaway self-signed certificate for 127.0.0.1. Returns (cert, key)."""
    cert = os.path.join(folder, "edge.crt")
    key = os.path.join(folder, "edge.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-subj", "/CN=127.0.0.1", "-days", "1",
                    "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", key, "-out", cert],
                   check=True, capture_output=True, timeout=60)
    return cert, key


class Edge:
    def __init__(self, port, box_port, rtt=0.0, connect_cost=0.0, tls=False):
        self.port = port
        self.box_port = box_port
        self.rtt = rtt                    # seconds per request, both ways together
        self.connect_cost = connect_cost  # seconds for each new connection
        self.tls = tls
        self.accepts = 0
        self.log = []                     # dicts: path, body, t_in, t_box, status
        self.hold = {}                    # path -> extra seconds before the box sees it
        self.hold_once = {}               # path -> [seconds, ...] for the next requests
        self.missing = set()              # paths answered 404 here: an older box
        self.drop_after = {}              # path -> n: the box acts, the answer is lost
        self.frozen = False               # a silent drop: see the module notes
        self.lost = 0                     # requests a frozen edge never passed on
        self._lock = threading.Lock()
        self._conns = set()
        self._srv = None
        self._ctx = None
        self.cert = None
        if tls:
            self._dir = tempfile.mkdtemp(prefix="fakeedge-")
            self.cert, key = make_cert(self._dir)
            self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._ctx.load_cert_chain(self.cert, key)
        self.up()

    # ── control ──
    @property
    def url(self):
        return "%s://127.0.0.1:%d" % ("https" if self.tls else "http", self.port)

    def up(self):
        if self._srv is not None:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port))
        s.listen(64)
        s.settimeout(0.05)
        self._srv = s
        self._acceptor = threading.Thread(target=self._accept, args=(s,), daemon=True)
        self._acceptor.start()

    def down(self):
        """The box is gone: refuse new connections and cut the live ones.

        On macOS closing a listening socket from another thread does not wake
        a thread blocked in accept(), and the kernel keeps completing
        handshakes into its backlog: a "down" edge went on taking connections.
        So the acceptor polls, and it is the one that closes the socket; this
        waits for it, then the port really refuses."""
        s, self._srv = self._srv, None
        if s is not None and getattr(self, "_acceptor", None) is not None:
            self._acceptor.join(5)
        with self._lock:
            conns = list(self._conns)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass

    def close(self):
        self.down()

    def hold_next(self, path, seconds):
        with self._lock:
            self.hold_once.setdefault(path, []).append(seconds)

    def requests(self, path=None):
        with self._lock:
            return [r for r in self.log if path is None or r["path"] == path]

    def clear(self):
        with self._lock:
            del self.log[:]
            self.accepts = 0

    # ── plumbing ──
    def _accept(self, s):
        while True:
            if self._srv is not s:
                try:
                    s.close()
                except OSError:
                    pass
                return
            try:
                c, _ = s.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            c.settimeout(None)
            if self._srv is not s:          # went down while this one came in
                c.close()
                continue
            with self._lock:
                self.accepts += 1
                self._conns.add(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            if self.connect_cost:
                time.sleep(self.connect_cost)
            if self._ctx is not None:
                c = self._ctx.wrap_socket(c, server_side=True)
                with self._lock:
                    self._conns.add(c)
            f = c.makefile("rb")
            while True:
                head = self._read_head(f)
                if head is None:
                    return
                t_in = time.time()
                lines = head.split(b"\r\n")
                method, target, _ = (lines[0].decode("latin-1") + "  ").split(" ", 2)
                hdrs = []
                length = 0
                for ln in lines[1:]:
                    if not ln:
                        continue
                    k, _, v = ln.decode("latin-1").partition(":")
                    if k.strip().lower() == "content-length":
                        length = int(v.strip() or 0)
                    if k.strip().lower() in ("connection", "keep-alive"):
                        continue
                    hdrs.append("%s: %s" % (k.strip(), v.strip()))
                body = f.read(length) if length else b""
                path = target.split("?", 1)[0]
                try:
                    parsed = json.loads(body) if body else None
                except ValueError:
                    parsed = None
                if self.frozen:
                    gone = False
                    while self.frozen:
                        # The sender has no further request to make on this
                        # connection, so anything readable is it closing.
                        if select.select([c], [], [], 0.05)[0]:
                            gone = True
                            break
                    if gone:
                        with self._lock:
                            self.lost += 1
                        return
                with self._lock:
                    once = self.hold_once.get(path) or []
                    extra = once.pop(0) if once else 0.0
                time.sleep(self.rtt / 2 + self.hold.get(path, 0.0) + extra)
                if path in self.missing:
                    with self._lock:
                        self.log.append({"path": path, "target": target, "body": parsed,
                                         "t_in": t_in, "t_box": None, "status": 404})
                    msg = b'{"error": "not found"}'
                    time.sleep(self.rtt / 2)
                    c.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\n"
                              b"Content-Length: %d\r\nConnection: keep-alive\r\n\r\n" % len(msg) + msg)
                    continue
                rec = {"path": path, "target": target, "body": parsed,
                       "t_in": t_in, "t_box": time.time(), "status": None}
                with self._lock:
                    self.log.append(rec)
                with self._lock:
                    drop = self.drop_after.get(path, 0)
                    if drop:
                        self.drop_after[path] = drop - 1
                if drop:
                    class _Sink:
                        def sendall(self, data):
                            pass
                    self._forward(_Sink(), method, target, hdrs, body, rec)
                    rec["dropped"] = True
                    return
                keep = self._forward(c, method, target, hdrs, body, rec)
                if not keep:
                    return
        except (OSError, ssl.SSLError, ValueError):
            return
        finally:
            with self._lock:
                self._conns.discard(c)
            try:
                c.close()
            except OSError:
                pass

    @staticmethod
    def _read_head(f):
        buf = b""
        while not buf.endswith(b"\r\n\r\n"):
            ln = f.readline(65536)
            if not ln:
                return None
            if ln in (b"\r\n", b"\n") and not buf:
                continue
            buf += ln
        return buf[:-4]

    def _forward(self, c, method, target, hdrs, body, rec):
        up = socket.create_connection(("127.0.0.1", self.box_port), timeout=60)
        try:
            req = "%s %s HTTP/1.1\r\n%s\r\nConnection: close\r\n\r\n" % (
                method, target, "\r\n".join(hdrs + ["Host: 127.0.0.1:%d" % self.box_port]))
            up.sendall(req.encode("latin-1") + body)
            uf = up.makefile("rb")
            status_line = uf.readline()
            parts = status_line.decode("latin-1").split(" ", 2)
            rec["status"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            out_hdrs = []
            length = None
            sse = False
            while True:
                ln = uf.readline()
                if ln in (b"\r\n", b"\n", b""):
                    break
                k, _, v = ln.decode("latin-1").partition(":")
                kl = k.strip().lower()
                if kl == "content-length":
                    length = int(v.strip() or 0)
                if kl == "content-type" and "event-stream" in v:
                    sse = True
                if kl in ("connection", "keep-alive", "transfer-encoding"):
                    continue
                out_hdrs.append("%s: %s" % (k.strip(), v.strip()))
            reason = parts[2].strip() if len(parts) > 2 else "OK"
            if length is not None or not sse:
                # An HTTP/1.0 answer ends with its connection; the edge reads it
                # whole and hands it on with a length, keeping the Mac's alive.
                data = uf.read(length) if length is not None else uf.read()
                if length is None:
                    out_hdrs.append("Content-Length: %d" % len(data))
                time.sleep(self.rtt / 2)
                c.sendall(("HTTP/1.1 %d %s\r\n%s\r\nConnection: keep-alive\r\n\r\n" % (
                    rec["status"], reason, "\r\n".join(out_hdrs))).encode("latin-1") + data)
                return True
            # A stream: pass it on as it comes, then end the connection.
            c.sendall(("HTTP/1.1 %d %s\r\n%s\r\nConnection: close\r\n\r\n" % (
                rec["status"], reason, "\r\n".join(out_hdrs))).encode("latin-1"))
            up.settimeout(None)
            while True:
                chunk = uf.read1(65536) if hasattr(uf, "read1") else uf.read(1)
                if not chunk:
                    return False
                if self.rtt:
                    time.sleep(self.rtt / 2)
                c.sendall(chunk)
        finally:
            try:
                up.close()
            except OSError:
                pass
