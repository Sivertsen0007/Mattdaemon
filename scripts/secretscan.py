#!/usr/bin/env python3
"""Look for things that must never reach the public repo.

    python3 scripts/secretscan.py <tree> [--list FILE] [--private FILE]
    python3 scripts/secretscan.py --file FILE

Scans every text file under <tree> (or, with --list, the paths in FILE, one
per line, relative to <tree>) and prints one line per finding:

    path:line: rule: the matched text, mostly blanked out

--file scans one file wherever it is (export-public.sh uses it on the commit
message). It exits 1 when it found anything, 0 when clean. What it looks for:

  - private keys (any "-----BEGIN ... PRIVATE KEY-----" block),
  - GitHub, Anthropic, OpenAI, AWS, Slack and Telegram bot tokens,
  - "Authorization: Bearer <value>" with a literal value,
  - DASHBOARD_TOKEN given a literal value in any form (=, :, ["..."] = "...",
    setdefault("DASHBOARD_TOKEN", "...")),
  - token=, ?token= and &token= with a real-looking value, quoted or not,
  - "token"/"secret"/"password"/"api_key" fields, quoted or not (password: x),
  - e-mail addresses, except on reserved example domains (example.com,
    *.invalid, *.test, *.example),
  - home folder paths of a real person: /Users/<name>/..., and the same in
    the dashed form Claude Code uses for project folders (-Users-<name>-),
  - symlinks: an absolute target, a target outside the tree, or one into a
    private path (--private FILE, gitignore-style patterns) is refused, and
    the target text itself is scanned like a line.

A value that is entirely a placeholder is let through: a bare $NAME or
${NAME}, <placeholder words>, xxx, example, simtoken, dummy, "...". The rest
is looked inside: ${NAME:-default} is checked by its default, $(...) by what it
runs ($(cat ~/.config/token) passes, $(echo <a real token>) does not), and
<...> holding a random string is checked as that string. A line that really must carry a finding (a test that
plants a fake one, say) can say so with "secretscan: allow" on that line.
Binary files are skipped. Nothing here is specific to one person: the scanner
reads no names or addresses from anywhere, it flags every real-looking one.
"""
import fnmatch
import math
import os
import re
import sys

ALLOW_MARK = "secretscan: allow"

SAFE_USERS = {"x", "someone", "you", "me", "name", "user", "username", "example",
              "shared", "runner", "test", "tester", "jane", "john", "alice", "bob"}
SAFE_EMAIL_DOMAINS = re.compile(r"(^|\.)(example\.(com|org|net)|[a-z0-9-]+\.invalid|"
                                r"[a-z0-9-]+\.test|[a-z0-9-]+\.example|invalid|test|example)$", re.I)
# A value is let through only when it is ENTIRELY a placeholder. The plain
# ones: xxx, example, simtoken, dummy, "...". The shell and angle forms are
# looked inside (resolve() below): a bare $NAME or ${NAME} is a placeholder,
# but ${NAME:-default} is checked by its default, $(...) by what it runs, and
# <...> only passes when it holds placeholder words, not a random string.
PLACEHOLDER = re.compile(r"x{3,}|example|simtoken|dummy|\.{3,}", re.I)
# The shell and angle forms, captured whole by every value rule below.
SHELL = r"\$\([^)\n]*\)|\$\{[^}\n]*\}|<[^<>\n]*>|"

RULES = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b")),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Telegram bot token", re.compile(r"\b[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\b")),
]
# (rule, regex with the value in group "v", minimum length, must look random)
VALUE_RULES = [
    ("Bearer token", re.compile(r"(?i)\bbearer\s+(?P<v>" + SHELL + r"[A-Za-z0-9._~+/=-]{20,})"), 20, False),
    ("DASHBOARD_TOKEN with a literal value",
     re.compile(r"DASHBOARD_TOKEN[\"']?\s*\]?\s*(?:=|:|,)\s*[\"']?(?P<v>" + SHELL + r"[^\s\"'`,;)\]]+)"), 1, False),
    ("token in a URL", re.compile(r"[?&](?:access_)?token=(?P<v>" + SHELL + r"[^&\s\"'#<>$]+)"), 8, False),
    ("token= with a real-looking value",
     re.compile(r"(?i)\b[a-z_]*token\s*=\s*[\"']?(?P<v>" + SHELL + r"[A-Za-z0-9+/_=.-]{12,})"), 12, True),
    ("secret-looking value",
     re.compile(r"(?i)[\"']?\b(?:[a-z_]*token|secret|password|passwd|api[_-]?key)[\"']?\s*[=:]\s*"
                r"[\"'](?P<v>" + SHELL + r"[A-Za-z0-9+/_=.-]{20,})[\"']"), 20, True),
    ("password with a literal value",
     re.compile(r"(?i)\b(?:password|passwd|pwd)\b[\"']?\s*[:=]\s*[\"']?(?P<v>" + SHELL + r"[^\s\"',;)]{8,})"), 8, False),
]
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
HOME = re.compile(r"(?<![A-Za-z0-9])[/-]Users[/-]([A-Za-z0-9._]+)")
# Code, not a value: a name, an attribute, a call.
CODE_LIKE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*(\(|$)")


def entropy(s):
    counts = {}
    for c in s:
        counts[c] = counts.get(c, 0) + 1
    return -sum(n / len(s) * math.log2(n / len(s)) for n in counts.values())


def placeholder(value):
    return bool(PLACEHOLDER.fullmatch(value.strip("\"'")))


SHELL_VAR = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\}")
SHELL_DEFAULT = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?[-=+?](.*)\}", re.S)
SHELL_CMD = re.compile(r"\$\((.*)\)", re.S)
ANGLE = re.compile(r"<(.*)>", re.S)
ANGLE_WORDS = re.compile(r"[A-Za-z][A-Za-z _./-]{0,60}")


def resolve(value):
    """What a captured value really holds: [] for a placeholder, ["cmd", text]
    for a $(...) to look inside, else [value] (or the inner value)."""
    v = value.strip("\"'")
    if SHELL_VAR.fullmatch(v):
        return []
    m = SHELL_DEFAULT.fullmatch(v)
    if m:
        return resolve(m.group(1)) if m.group(1).strip("\"'") else []
    m = SHELL_CMD.fullmatch(v)
    if m:
        return ["cmd", m.group(1)]
    m = ANGLE.fullmatch(v)
    if m:
        inner = m.group(1).strip()
        return [] if not inner or ANGLE_WORDS.fullmatch(inner) else resolve(inner)
    return [v]


def command_leaks(text):
    """A $(...) leaks when what it runs carries a secret itself: a known token,
    or a random-looking word of 16+ characters (echo Zq8v...). Reading a file
    or a variable ($(cat ~/.config/token)) does not."""
    if scan_line(text):
        return True
    return any(looks_random(w.strip("\"'"), 16) for w in text.split())


def looks_random(value, min_len):
    """A value somebody could log in with, not a word or a variable."""
    if len(value) < min_len or placeholder(value):
        return False
    if not (re.search(r"[0-9]", value) and re.search(r"[A-Za-z]", value)):
        return False
    return entropy(value) >= 3.0


def looks_literal(value, min_len, quoted=False):
    """A literal value: long enough, not a placeholder, and (unless it is
    in quotes) not code: a name, an attribute or a call."""
    if len(value) < min_len or placeholder(value):
        return False
    if quoted:
        return True
    if len(re.findall(r"[A-Za-z0-9]", value)) < 3:     # sed's s/X=//p, a bare ':' ...
        return False
    m = CODE_LIKE.match(value)
    if m and (m.group(2) == "(" or not re.search(r"[0-9]", value)):
        return False
    return True


def blank(s):
    return s[:4] + "*" * max(3, min(len(s) - 4, 12)) if len(s) > 6 else "***"


def scan_line(line):
    """[(rule, matched text)] for one line of text."""
    if ALLOW_MARK in line:
        return []
    out = []
    for rule, rx in RULES:
        for m in rx.finditer(line):
            out.append((rule, m.group(0)))
    seen = set()
    for rule, rx, min_len, random in VALUE_RULES:
        for m in rx.finditer(line):
            v = m.group("v")
            quoted = m.start("v") > 0 and line[m.start("v") - 1] in "\"'"
            r = resolve(v)
            if not r:
                ok = False
            elif r[0] == "cmd" and len(r) == 2:
                ok = command_leaks(r[1])
            else:
                inner = r[0]
                quoted = quoted or inner != v.strip("\"'")
                ok = looks_random(inner, min_len) if random else looks_literal(inner, min_len, quoted)
            if ok and (m.start("v"), v) not in seen:
                seen.add((m.start("v"), v))
                out.append((rule, v))
    for m in EMAIL.finditer(line):
        if not SAFE_EMAIL_DOMAINS.search(m.group(1)):
            out.append(("e-mail address", m.group(0)))
    for m in HOME.finditer(line):
        name = m.group(1)
        if name.lower() not in SAFE_USERS and not name.startswith("."):
            out.append(("a real home folder (/Users/<name>)", m.group(0)))
    return out


def is_binary(path):
    try:
        with open(path, "rb") as f:
            return b"\0" in f.read(8192)
    except OSError:
        return True


def load_patterns(path):
    """gitignore-style patterns from a file, as written (comments dropped)."""
    out = []
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                out.append(line)
    return out


def is_private(rel, patterns, is_dir=False):
    """gitignore rules: a pattern with a slash before its end is rooted at the
    top ("/audit/x-*/"); one without ("box/", ".claude/") matches a folder of
    that name at ANY depth. A trailing slash means folders only."""
    parts = [p for p in rel.split("/") if p]
    for pat in patterns:
        dir_only = pat.endswith("/")
        core = pat.strip("/")
        rooted = pat.startswith("/") or "/" in core
        for i in range(1, len(parts) + 1):
            if dir_only and i == len(parts) and not is_dir:
                continue
            if rooted:
                if fnmatch.fnmatchcase("/".join(parts[:i]), core):
                    return True
            elif fnmatch.fnmatchcase(parts[i - 1], core):
                return True
    return False


def check_symlink(root, rel, private=()):
    """[(rule, text)] for one symlink in the tree."""
    full = os.path.join(root, rel)
    target = os.readlink(full)
    out = list(scan_line(target))
    if os.path.isabs(target):
        out.append(("symlink with an absolute target", target))
        return out
    real_root = os.path.realpath(root)
    dest = os.path.realpath(os.path.join(os.path.dirname(full), target))
    if dest != real_root and not dest.startswith(real_root + os.sep):
        out.append(("symlink pointing outside the tree", target))
    elif private and is_private(os.path.relpath(dest, real_root), private, os.path.isdir(dest)):
        out.append(("symlink into a private path", target))
    return out


def scan_tree(root, paths=None, private=()):
    """[(relpath, line number, rule, matched text)] for the whole tree."""
    if paths is None:
        paths = []
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x != ".git"]
            for f in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
                if f == ".git":          # a worktree's pointer file
                    continue
                paths.append(os.path.relpath(os.path.join(d, f), root))
    found = []
    for rel in sorted(set(paths)):
        full = os.path.join(root, rel)
        if os.path.islink(full):
            for rule, text in check_symlink(root, rel, private):
                found.append((rel, 0, rule, text))
            continue
        if not os.path.isfile(full) or is_binary(full):
            continue
        with open(full, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                for rule, text in scan_line(line):
                    found.append((rel, n, rule, text))
    return found


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 2
    if argv[0] == "--file":
        found = []
        with open(argv[1], encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, 1):
                found += [(argv[1], n, r, t) for r, t in scan_line(line)]
    else:
        root, paths, private = argv[0], None, ()
        args = argv[1:]
        while args:
            if args[0] == "--list" and len(args) > 1:
                with open(args[1]) as f:
                    paths = [l.rstrip("\n") for l in f if l.strip()]
            elif args[0] == "--private" and len(args) > 1:
                private = load_patterns(args[1])
            else:
                print("unknown argument %s" % args[0], file=sys.stderr)
                return 2
            args = args[2:]
        found = scan_tree(root, paths, private)
    for rel, n, rule, text in found:
        print("%s:%d: %s: %s" % (rel, n, rule, blank(text)))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
