#!/usr/bin/env python3
"""Fuzz a replay-ring trim (terminal_manager._trim_scrollback, Mac and box).

    import trimfuzz
    bad = trimfuzz.run(tm._trim_scrollback, rounds=400)   # [] when it holds

Builds random terminal output - text, UTF-8, CSI, ESC with intermediates
(ESC ( B), OSC ended by BEL or ST, long DCS/APC strings, strings cut short by
another ESC, a final unfinished sequence - and trims copies of it at many
limits. Each result must start where a terminal can begin reading, according
to a reference tokenizer written here independently of the engine: at the
start of a token, never inside a sequence or a UTF-8 character. And the trim
must not keep more than it has to: the cut is at or past the requested one,
except to keep a final unfinished sequence whole.

Not a test itself (no test_ prefix) and not shipped in the app bundle.
"""
import random

ESC = 0x1B
STRING_KINDS = (0x50, 0x58, 0x5D, 0x5E, 0x5F)     # DCS SOS OSC PM APC


def tokens(buf):
    """(start offsets of every token, start of a final unfinished sequence or None)."""
    starts, i, n = [], 0, len(buf)
    while i < n:
        starts.append(i)
        b = buf[i]
        if b != ESC:
            if b >= 0xF0:
                k = 4
            elif b >= 0xE0:
                k = 3
            elif b >= 0xC0:
                k = 2
            else:
                k = 1
            j = i + 1
            while j < n and j < i + k and (buf[j] & 0xC0) == 0x80:
                j += 1
            i = j
            continue
        if i + 1 >= n:
            return starts, i
        kind = buf[i + 1]
        j = i + 2
        if kind == 0x5B:
            while j < n and not (0x40 <= buf[j] <= 0x7E) and buf[j] != ESC:
                j += 1
            if j >= n:
                return starts, i
            i = j + 1 if buf[j] != ESC else j
        elif kind in STRING_KINDS:
            while j < n and buf[j] not in (0x07, ESC):
                j += 1
            if j >= n:
                return starts, i
            if buf[j] == 0x07:
                i = j + 1
            elif j + 1 >= n:
                return starts, i
            else:
                i = j + 2 if buf[j + 1] == 0x5C else j
        elif 0x20 <= kind <= 0x2F:
            while j < n and 0x20 <= buf[j] <= 0x2F:
                j += 1
            if j >= n:
                return starts, i
            i = j if buf[j] == ESC else j + 1
        else:
            i = i + 2
    return starts, None


def _piece(rnd):
    r = rnd.random()
    if r < 0.25:
        return "".join(rnd.choice("abc xyz\r\n") for _ in range(rnd.randint(1, 40))).encode()
    if r < 0.35:
        return "".join(rnd.choice("éø漢🙂") for _ in range(rnd.randint(1, 8))).encode()
    if r < 0.55:
        return b"\x1b[" + ";".join(str(rnd.randint(0, 255)) for _ in range(rnd.randint(0, 4))).encode() \
            + rnd.choice([b"m", b"H", b"J", b"K", b"?25h"[-1:]])
    if r < 0.62:
        return b"\x1b[?" + str(rnd.choice([25, 1049, 1000, 2004])).encode() + rnd.choice([b"h", b"l"])
    if r < 0.70:
        return b"\x1b" + rnd.choice([b"(", b")", b"#", b" "]) + rnd.choice([b"B", b"0", b"8", b"F"])
    if r < 0.78:
        return b"\x1b]0;" + b"t" * rnd.randint(0, 200) + rnd.choice([b"\x07", b"\x1b\\"])
    if r < 0.84:
        return b"\x1b" + rnd.choice([b"P", b"_", b"^", b"X"]) + b"q" * rnd.randint(100, 3000) + b"\x1b\\"
    if r < 0.88:
        return b"\x1b]2;" + b"cut" * rnd.randint(1, 50)     # aborted by whatever comes next
    if r < 0.94:
        return b"\x1b" + rnd.choice([b"=", b">", b"7", b"8", b"M"])
    return b"\x1b[" + b"1;2" * rnd.randint(0, 3)              # CSI cut short


def run(trim, rounds=300, seed=1234):
    """Failures as a list of strings; empty when every trim was clean."""
    rnd = random.Random(seed)
    bad = []
    for _ in range(rounds):
        buf = b"".join(_piece(rnd) for _ in range(rnd.randint(5, 120)))
        if rnd.random() < 0.2:
            buf += rnd.choice([b"\x1b", b"\x1b[12;", b"\x1b]0;half a title", b"\x1bP" + b"q" * 50])
        starts, unfinished = tokens(buf)
        ok_starts = set(starts) | {len(buf)}
        if unfinished is not None:
            ok_starts = {x for x in ok_starts if x <= unfinished} | {len(buf)}
        for _ in range(8):
            limit = rnd.randint(0, len(buf))
            b2 = bytearray(buf)
            trim(b2, limit)
            cut = len(buf) - len(b2)
            excess = len(buf) - limit
            if excess <= 0:
                want = {0}
            elif unfinished is not None and excess > unfinished:
                want = {unfinished, len(buf)}      # kept whole, or (huge) dropped
            else:
                want = {min(x for x in ok_starts if x >= excess)}
            if bytes(b2) != buf[cut:]:
                bad.append("did not keep a tail of the buffer")
            elif cut not in want:
                bad.append("cut at %d, wanted %s (limit %d of %d): %r"
                           % (cut, sorted(want), limit, len(buf),
                              buf[max(0, cut - 12):cut + 12]))
            if len(bad) > 5:
                return bad
    return bad
