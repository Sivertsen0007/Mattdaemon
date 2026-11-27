#!/usr/bin/env python3
"""A stand-in for a full-screen terminal app, for the scroll tests.

    python3 fakefullscreen.py LOGFILE [--no-mouse] [--flood BYTES]

Does what Claude Code does in fullscreen mode: switches to the alternate screen
and turns mouse reporting on (button + any-motion tracking, SGR encoding), then
appends every byte it receives, raw, to LOGFILE. So a test can count exactly
which wheel reports (ESC[<64;..M up, ESC[<65;..M down) or arrow keys reached
the app. --no-mouse leaves the mouse off, like less or vim.

--flood repaints the screen until about BYTES have been written, which is how a
test makes the engine's 32 KB replay ring wrap past the attach-time modes. An
"F" received later floods again; "Q" quits. Prints READY when set up.

Not a test itself (no test_ prefix) and not shipped in the app bundle.
"""
import os
import sys
import termios
import tty


def flood(nbytes):
    out = sys.stdout
    written, n = 0, 0
    while written < nbytes:
        n += 1
        chunk = "\x1b[H" + "".join(
            "\x1b[%d;1Hrepaint %06d row %02d %s" % (r, n, r, "." * 40)
            for r in range(1, 21))
        out.write(chunk)
        written += len(chunk)
    out.write("\x1b[22;1H\x1b[KREADY %d\r\n" % n)
    out.flush()


def main():
    log = sys.argv[1]
    mouse = "--no-mouse" not in sys.argv
    nflood = 0
    if "--flood" in sys.argv:
        nflood = int(sys.argv[sys.argv.index("--flood") + 1])
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        sys.stdout.write("\x1b[?1049h\x1b[2J")
        if mouse:
            sys.stdout.write("\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h")
        sys.stdout.flush()
        if nflood:
            flood(nflood)
        else:
            sys.stdout.write("\x1b[22;1HREADY\r\n")
            sys.stdout.flush()
        with open(log, "ab", buffering=0) as fh:
            while True:
                data = os.read(fd, 4096)
                if not data:
                    break
                fh.write(data)
                if b"Q" in data:
                    break
                if b"F" in data and nflood:
                    flood(nflood)
    finally:
        sys.stdout.write("\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


if __name__ == "__main__":
    main()
