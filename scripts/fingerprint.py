#!/usr/bin/env python3
"""Refuse exported files that are copies of private ones.

    python3 scripts/fingerprint.py <tree> --files LIST --private DIR
                                   [--baseline DIR] [--siblings FILE] [--sibling-lines N]

<tree> is the export, LIST the paths in it to check (one per line), DIR the
private files the export took out (box/, .claude/ and the rest, as they are on
the private branch). A checked file is refused when:

  - its sha256 is the sha256 of a private file,
  - its hash with all whitespace taken out is that of a private file, or
  - it shares a block of BLOCK (20) consecutive non-trivial lines with a
    private file. A line is non-trivial when it has at least 4 letters or
    digits once whitespace is collapsed ("}" or "fi" do not count).

Two things are not a leak and are let through:

  - content that is already public: a hash or a block that is in --baseline
    (the public main as it is now) anywhere,
  - a known sibling: --siblings lists "public/file  private-glob" pairs for the
    files that exist on both sides on purpose (terminal_manager.py and the
    box's copy of it, say). The overlap between exactly that pair is allowed;
    overlap with any other private file is still refused. And the allowance is
    capped: one export may add at most --sibling-lines (50) non-trivial lines
    to a sibling that are in its box copy but nowhere on the public main.
    A fix made on both sides at once can need more; raise it for that one
    export after reading the lines (the refusal gives the count).

Prints one line per refusal and exits 1 if there is any, else 0.
"""
import fnmatch
import hashlib
import os
import re
import sys

BLOCK = 20
SIBLING_LINES = 50    # most lines one export may bring into a public sibling from its box copy


def read(path):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    return data


def norm_lines(data):
    out = []
    for line in data.decode("utf-8", "replace").splitlines():
        s = " ".join(line.split())
        if len(re.sub(r"[\W_]", "", s)) >= 4:
            out.append(s)
    return out


def fingerprints(data):
    """(sha256, whitespace-free sha256, {block hash: first line number})."""
    sha = hashlib.sha256(data).hexdigest()
    ws = hashlib.sha256(re.sub(rb"\s+", b"", data)).hexdigest()
    lines = norm_lines(data) if b"\0" not in data[:8192] else []
    blocks = {}
    for i in range(len(lines) - BLOCK + 1):
        h = hashlib.sha1("\n".join(lines[i:i + BLOCK]).encode()).hexdigest()
        blocks.setdefault(h, i + 1)
    return sha, ws, blocks


def walk(root):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        for f in files:
            full = os.path.join(d, f)
            if not os.path.islink(full):
                yield os.path.relpath(full, root), full


def index(root):
    """{hash: [paths]} over everything under root, for all three kinds."""
    idx = {}
    if not root or not os.path.isdir(root):
        return idx
    for rel, full in walk(root):
        data = read(full)
        if data is None or not data.strip():
            continue
        sha, ws, blocks = fingerprints(data)
        for h in [("sha", sha), ("ws", ws)] + [("block", b) for b in blocks]:
            idx.setdefault(h, []).append(rel)
    return idx


def load_siblings(path):
    pairs = []
    if path and os.path.exists(path):
        for line in open(path):
            line = line.split("#", 1)[0].split()
            if len(line) >= 2:
                pairs.append((line[0], line[1:]))
    return pairs


def allowed(pub_rel, priv_rel, siblings):
    for pub, globs in siblings:
        if pub == pub_rel and any(fnmatch.fnmatchcase(priv_rel, g) for g in globs):
            return True
    return False


def line_set(root, rels=None):
    out = set()
    if not root or not os.path.isdir(root):
        return out
    for rel, full in walk(root):
        if rels is None or rel in rels:
            data = read(full)
            if data and b"\0" not in data[:8192]:
                out.update(norm_lines(data))
    return out


def check(tree, files, private_dir, baseline_dir=None, siblings=(), sibling_lines=SIBLING_LINES):
    priv = index(private_dir)
    base = index(baseline_dir)
    base_lines = None
    priv_rels = [rel for rel, _ in walk(private_dir)] if private_dir and os.path.isdir(private_dir) else []
    refused = []
    for rel in files:
        pairs = [p for p in priv_rels if allowed(rel, p, siblings)]
        data = read(os.path.join(tree, rel)) if pairs else None
        if not data:
            continue
        if base_lines is None:
            base_lines = line_set(baseline_dir)
        from_box = (set(norm_lines(data)) - base_lines) & line_set(private_dir, set(pairs))
        if len(from_box) > sibling_lines:
            refused.append("%s brings %d lines that are only in its box sibling (%s), not on the public "
                           "main; the limit for one export is %d (--sibling-lines N to raise it after "
                           "reading them)" % (rel, len(from_box), ", ".join(sorted(pairs)), sibling_lines))
    for rel in files:
        full = os.path.join(tree, rel)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        data = read(full)
        if data is None or not data.strip():
            continue
        sha, ws, blocks = fingerprints(data)
        kinds = [("sha", sha, "is a copy of"), ("ws", ws, "is a copy (whitespace aside) of")]
        for kind, h, what in kinds:
            if (kind, h) in base:
                continue
            hits = [p for p in priv.get((kind, h), []) if not allowed(rel, p, siblings)]
            if hits:
                refused.append("%s %s the private %s" % (rel, what, hits[0]))
                break
        else:
            for b, line in sorted(blocks.items(), key=lambda kv: kv[1]):
                if ("block", b) in base:
                    continue
                hits = [p for p in priv.get(("block", b), []) if not allowed(rel, p, siblings)]
                if hits:
                    refused.append("%s shares %d+ lines (from line %d) with the private %s"
                                   % (rel, BLOCK, line, hits[0]))
                    break
    return refused


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 2
    tree, opts = argv[0], {}
    args = argv[1:]
    while len(args) >= 2:
        opts[args[0]] = args[1]
        args = args[2:]
    if args or "--files" not in opts or "--private" not in opts:
        print("usage: fingerprint.py <tree> --files LIST --private DIR [--baseline DIR] [--siblings FILE] [--sibling-lines N]",
              file=sys.stderr)
        return 2
    files = [l.rstrip("\n") for l in open(opts["--files"]) if l.strip()]
    refused = check(tree, files, opts["--private"], opts.get("--baseline"),
                    load_siblings(opts.get("--siblings")),
                    int(opts.get("--sibling-lines", SIBLING_LINES)))
    for r in refused:
        print(r)
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
