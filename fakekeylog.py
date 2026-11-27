#!/usr/bin/env python3
"""A key logger for the transport tests: how input REACHES an app.

    python3 fakekeylog.py LOGFILE [--mouse]

Puts its terminal in raw mode, turns bracketed paste on (as Claude Code does)
and appends one JSON line per read() to LOGFILE: {"t": epoch seconds, "hex":
the bytes}. An app sees input exactly as its reads return it, so this is what
tells typed keys (one read each) from a paste (several characters in one read,
or inside ESC[200~ ... ESC[201~). --mouse also turns on button + any-motion
mouse reporting with SGR encoding, like Claude Code in fullscreen mode.
Ctrl-] (0x1d) quits. Prints KEYLOG-READY when set up.

Not a test itself (no test_ prefix) and not shipped in the app bundle.
"""
import json
import os
import sys
import termios
import time
import tty


def main():
    log = sys.argv[1]
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    out = sys.stdout
    out.write("\x1b[?2004h")
    if "--mouse" in sys.argv:
        out.write("\x1b[?1049h\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h")
    out.write("KEYLOG-READY\r\n")
    out.flush()
    try:
        with open(log, "a") as fh:
            while True:
                data = os.read(fd, 4096)
                if not data:
                    break
                fh.write(json.dumps({"t": time.time(), "hex": data.hex()}) + "\n")
                fh.flush()
                if b"\x1d" in data:
                    break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write("\x1b[?2004l\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?1006l\x1b[?1049l")
        out.flush()


def reads(log):
    """The reads a LOGFILE recorded, as [(t, bytes)]."""
    out = []
    try:
        with open(log) as fh:
            for ln in fh:
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                out.append((d["t"], bytes.fromhex(d["hex"])))
    except OSError:
        pass
    return out


if __name__ == "__main__":
    main()
