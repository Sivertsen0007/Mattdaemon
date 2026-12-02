#!/usr/bin/env python3
"""The one implementation of installing, checking and updating the status hooks.

Three callers, one code path:

  hooks/install.sh          (and install-test.sh, which runs it)
                            -> python3 hookinstall.py install
  the engine (server.py)    -> status() on start and for GET /api/hooks/status,
                               update() for POST /api/hooks/update
  macapp/build.sh           -> python3 hookinstall.py manifest <out>
                               (the bundled hooks' hashes, plus every older
                               version from git, so "an older one of ours" can
                               be told apart from "changed by the user")

What is installed: the two hook scripts into ~/.claude/hooks/ and their entries
in ~/.claude/settings.json. The settings wiring is additive and idempotent: an
identical command already there is left alone, the user's own entries are never
touched, the file is written atomically (temp file in the same folder, fsync,
os.replace) in its own indentation, and non-ASCII stays as it is.

States (status()["state"]):
  up_to_date      both scripts are the bundled ones and every entry is wired
  out_of_date     a script is an older version of ours, or missing while the
                  other is there, or an entry is missing from settings.json
  not_installed   neither script is there
  modified        a script is there that is neither the bundled one nor any
                  older one of ours: the user changed it. update() refuses
                  unless force=True is passed explicitly.
  error           settings.json is not valid JSON (nothing is written then)

Never silent: update() only runs when asked, backs the current files and
settings.json up first (timestamped, under Application Support), and reports
what changed.
"""
import datetime
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

FILES = ("webterm-state.sh", "webloop-stamp.py")
MANIFEST = "manifest.json"
SRC = os.path.dirname(os.path.abspath(__file__))
RESTART = "Restart your Claude sessions for the new hooks to take effect."


# ── paths ────────────────────────────────────────────────────────────────────

def home_dir(home=None):
    return home or os.environ.get("HOME") or os.path.expanduser("~")


def claude_dir(home=None):
    return os.path.join(home_dir(home), ".claude")


def hooks_dest(home=None):
    return os.path.join(claude_dir(home), "hooks")


def settings_path(home=None):
    return os.path.join(claude_dir(home), "settings.json")


def backups_root(home=None):
    override = os.environ.get("MATTDAEMON_HOOK_BACKUPS_DIR")
    if override and not home:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(home_dir(home), "Library", "Application Support",
                        "MLSuiteTerminal", "hook-backups")


def _real_home():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return None


def _guard_write(home):
    """A test (MTS_TEST, see testenv.py) never writes the user's real ~/.claude."""
    if os.environ.get("MTS_TEST"):
        real = _real_home()
        if real and os.path.realpath(home_dir(home)) == os.path.realpath(real):
            raise RuntimeError("a test must use a scratch HOME: refusing to write "
                               "the real ~/.claude")


def tilde(p, home=None):
    h = home_dir(home)
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


# ── what we want wired ───────────────────────────────────────────────────────

def wanted(dest):
    """Every event webterm-state.sh answers, plus the two the loop stamp needs:
    PostToolUse to see the booking, Stop to roll the deadline forward.
    webloop-stamp guards on $TMUX (outside tmux there is nothing to stamp) and
    ends `; true` so a failed stamp never fails the hook, so never blocks Claude."""
    state = '"%s/webterm-state.sh"' % dest
    loop = '[ -n "$TMUX" ] && python3 "$HOME/.claude/hooks/webloop-stamp.py"'
    return {
        "SessionStart":      [state + " SessionStart"],
        "UserPromptSubmit":  [state + " UserPromptSubmit"],
        "PreToolUse":        [state + " PreToolUse"],
        "PostToolUse":       [loop + " PostToolUse >/dev/null 2>&1; true", state + " PostToolUse"],
        "PermissionRequest": [state + " PermissionRequest"],
        "Notification":      [state + " Notification"],
        "SubagentStart":     [state + " SubagentStart"],
        "SubagentStop":      [state + " SubagentStop"],
        "Stop":              [loop + " Stop >/dev/null 2>&1; true", state + " Stop"],
    }


def _present(hooks, event):
    out = set()
    for e in (hooks.get(event) or []) if isinstance(hooks, dict) else []:
        for h in (e.get("hooks") or []) if isinstance(e, dict) else []:
            if isinstance(h, dict):
                out.add(h.get("command"))
    return out


def missing_commands(data, dest):
    """[(event, command)] we want that settings.json does not have."""
    hooks = (data or {}).get("hooks") if isinstance(data, dict) else None
    hooks = hooks if isinstance(hooks, dict) else {}
    return [(ev, c) for ev, cmds in wanted(dest).items()
            for c in cmds if c not in _present(hooks, ev)]


# ── hashes and the manifest ──────────────────────────────────────────────────

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    try:
        with open(path, "rb") as f:
            return sha256_bytes(f.read())
    except OSError:
        return None


def _git_history(src, name, strict=False):
    """Hashes of every committed version of hooks/<name>, newest first.
    strict: raise instead of answering [] when git cannot say (the build)."""
    if strict:
        r = subprocess.run(["git", "-C", src, "log", "--format=%H", "--", name],
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0 or not r.stdout.split():
            raise RuntimeError("no git history for hooks/%s: %s"
                               % (name, (r.stderr.strip() or "not a git checkout, or never committed")))
    try:
        r = subprocess.run(["git", "-C", src, "log", "--format=%H", "--", name],
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return []
        out = []
        for commit in r.stdout.split():
            s = subprocess.run(["git", "-C", src, "show", "%s:./%s" % (commit, name)],
                               capture_output=True, timeout=20)
            if s.returncode == 0:
                h = sha256_bytes(s.stdout)
                if h not in out:
                    out.append(h)
        return out
    except Exception:
        return []


def build_manifest(src=SRC, version=None, strict=False):
    files, known = {}, {}
    for name in FILES:
        cur = sha256_file(os.path.join(src, name))
        files[name] = cur
        known[name] = [h for h in _git_history(src, name, strict) if h != cur]
    digest = sha256_bytes(json.dumps(files, sort_keys=True).encode())[:10]
    return {"version": version or "", "id": digest, "files": files, "known": known}


def load_manifest(src=SRC):
    """The bundled manifest when it describes the files next to it; otherwise
    (a checkout, or files edited after the build) worked out from the files and
    git, so the answer is never about some other copy."""
    try:
        with io.open(os.path.join(src, MANIFEST), encoding="utf-8") as f:
            m = json.load(f)
        if all(m.get("files", {}).get(n) == sha256_file(os.path.join(src, n)) for n in FILES):
            return m
    except (OSError, ValueError, AttributeError):
        pass
    return build_manifest(src)


# ── settings.json ────────────────────────────────────────────────────────────

def read_settings(path):
    """(data, text). text is None when there is no file. Raises ValueError on
    a broken file: a broken settings.json must stop us, loudly."""
    if not os.path.exists(path):
        return {}, None
    with io.open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as e:
        raise ValueError("%s is not valid JSON (%s)" % (path, e))
    if not isinstance(data, dict):
        raise ValueError("%s is not a JSON object" % path)
    return data, text


def indent_of(text):
    """The file's own indentation, so the rewrite differs only where it must:
    a tab, N spaces, or None for a file written on one line. New files get 2."""
    if text is None:
        return 2
    m = re.search(r"\n([ \t]+)\S", text)
    if not m:
        return None if "\n" not in text.strip() else 2
    ws = m.group(1)
    return "\t" if ws.startswith("\t") else len(ws)


def _fsync_dir(folder):
    try:
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def write_atomic(path, body, mode=None):
    """Temp file in the same folder, fsync, os.replace: a crash or a full disk
    leaves the old file whole, never half a file Claude cannot read."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        elif os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(folder)


def write_settings(path, data, like):
    body = json.dumps(data, indent=indent_of(like), ensure_ascii=False)
    if like is None or like.endswith("\n"):
        body += "\n"
    write_atomic(path, body.encode("utf-8"))


# ── status ───────────────────────────────────────────────────────────────────

def status(src=SRC, home=None):
    man = load_manifest(src)
    dest = hooks_dest(home)
    sp = settings_path(home)
    files = {}
    for name in FILES:
        h = sha256_file(os.path.join(dest, name))
        if h is None:
            st = "missing"
        elif h == man["files"].get(name):
            st = "current"
        elif h in (man.get("known") or {}).get(name, []):
            st = "old"
        else:
            st = "modified"
        files[name] = st
    err, missing = None, []
    try:
        data, _ = read_settings(sp)
        missing = missing_commands(data, dest)
    except (OSError, ValueError) as e:
        err = str(e).replace(home_dir(home), "~")
    vals = set(files.values())
    if err:
        state = "error"
    elif "modified" in vals:
        state = "modified"
    elif vals == {"missing"}:
        state = "not_installed"
    elif vals != {"current"} or missing:
        state = "out_of_date"
    else:
        state = "up_to_date"
    return {
        "state": state,
        "bundled": {"id": man.get("id", ""), "version": man.get("version", "")},
        "files": files,
        "modifiedFiles": [n for n, s in files.items() if s == "modified"],
        "missingEntries": len(missing),
        "missingEvents": sorted({ev for ev, _ in missing}),
        "settings": tilde(sp, home),
        "hooksDir": tilde(dest, home),
        "error": err,
    }


# ── install ──────────────────────────────────────────────────────────────────

def install(src=SRC, home=None, legacy_bak=True, log=None):
    """Copy both scripts and wire settings.json. Returns what changed.

    legacy_bak: also leave settings.json.bak-<time> next to it, as the shell
    installer always did (the app's update makes its own backup instead)."""
    _guard_write(home)
    say = log or (lambda *_: None)
    dest = hooks_dest(home)
    sp = settings_path(home)
    data, text = read_settings(sp)       # before anything changes: a broken file stops us here

    changed = []
    os.makedirs(dest, exist_ok=True)
    for name in FILES:
        with open(os.path.join(src, name), "rb") as f:
            body = f.read()
        target = os.path.join(dest, name)
        before = sha256_file(target)
        mode_ok = before is not None and (os.stat(target).st_mode & 0o777) == 0o755
        if before != sha256_bytes(body) or not mode_ok:
            write_atomic(target, body, mode=0o755)
            if before != sha256_bytes(body):
                changed.append("%s: %s" % (name, "installed" if before is None else "updated"))
    say("==> Installed hooks into %s" % tilde(dest, home))

    if text is not None and legacy_bak:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(sp, "%s.bak-%s" % (sp, stamp))

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("%s: \"hooks\" is not an object" % sp)
    added = []
    for event, cmds in wanted(dest).items():
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError("%s: hooks.%s is not a list" % (sp, event))
        present = _present(hooks, event)
        new = [c for c in cmds if c not in present]
        if new:
            entries.append({"matcher": "", "hooks": [{"type": "command", "command": c} for c in new]})
            added.extend((event, c) for c in new)
    if added or text is None:
        write_settings(sp, data, text)
    if added:
        changed.append("settings.json: wired %d hook command(s) (%s)"
                       % (len(added), ", ".join(sorted({e for e, _ in added}))))
        say("==> Wired %d hook command(s) into %s" % (len(added), tilde(sp, home)))
    else:
        say("==> Hooks already wired, settings.json unchanged in substance")
    return {"changed": changed, "added": len(added)}


def _fresh(path):
    p, n = path, 1
    while os.path.exists(p):
        n += 1
        p = "%s-%d" % (path, n)
    return p


def backup(home=None, root=None):
    """Copy the two installed scripts and settings.json (whichever exist) into
    <root>/<time>/. Returns the folder."""
    _guard_write(home)
    root = root or backups_root(home)
    folder = _fresh(os.path.join(root, datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    os.makedirs(folder)
    saved = []
    for p in [os.path.join(hooks_dest(home), n) for n in FILES] + [settings_path(home)]:
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(folder, os.path.basename(p)))
            saved.append(os.path.basename(p))
    with io.open(os.path.join(folder, "README.txt"), "w", encoding="utf-8") as f:
        f.write("Mattdaemon status hooks backup, made before an update.\n"
                "To go back, copy webterm-state.sh and webloop-stamp.py to ~/.claude/hooks/\n"
                "and settings.json to ~/.claude/settings.json.\n\nSaved: %s\n"
                % (", ".join(saved) or "nothing (none of the files existed)"))
    return folder, saved


_ERRNO_WORDS = {errno.EACCES: "permission denied", errno.EPERM: "not permitted",
                errno.EROFS: "the disk is read-only", errno.ENOSPC: "the disk is full",
                errno.EDQUOT: "the disk quota is used up", errno.ENOENT: "a folder is missing"}


def _friendly_failure(e, before, after, folder, home):
    """What a failed update means, in words: which folder could not be
    written and why, and whether anything changed. Never the errno text or
    the name of a temp file."""
    if isinstance(e, OSError):
        why = _ERRNO_WORDS.get(e.errno) or (e.strerror or "an error").lower()
        where = os.path.dirname(e.filename) if e.filename else ""
        what = "could not write %s (%s)" % (tilde(where, home), why) if where \
            else "could not write the hooks (%s)" % why
    else:
        what = str(e).replace(home_dir(home), "~")
    same = (before.get("files") == after.get("files")
            and before.get("missingEntries") == after.get("missingEntries"))
    if same:
        return what + "; nothing was changed"
    return what + "; some files may have been updated, the previous ones are backed up in " \
        + (tilde(folder, home) if folder else "the hook-backups folder")


def update(src=SRC, home=None, force=False, root=None):
    """The app's "Update hooks": refuse a user-modified hook without force,
    back up, install, report. One at a time (a lock file under the backups)."""
    try:
        _guard_write(home)
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}
    before = status(src, home)
    if before["state"] == "error":
        return {"ok": False, "error": before["error"], "status": before}
    if before["state"] == "up_to_date":
        return {"ok": True, "changed": [], "backup": None, "status": before,
                "message": "The status hooks are already up to date."}
    if before["state"] == "modified" and not force:
        return {"ok": False, "needsForce": True, "status": before,
                "error": "%s changed by you; not replaced without your say-so"
                         % " and ".join(before["modifiedFiles"])}
    root = root or backups_root(home)
    os.makedirs(root, exist_ok=True)
    import fcntl
    with open(os.path.join(root, ".lock"), "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"ok": False, "busy": True, "error": "another hooks update is running",
                    "status": status(src, home)}
        folder = None
        try:
            folder, saved = backup(home, root)
            rep = install(src, home, legacy_bak=False)
        except (OSError, ValueError, RuntimeError) as e:
            # The raw error (errno, temp file name) is for the log; the person
            # gets what it means and whether anything changed.
            print("hooks update failed: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
            after = status(src, home)
            return {"ok": False, "error": _friendly_failure(e, before, after, folder, home),
                    "status": after}
    after = status(src, home)
    return {"ok": after["state"] == "up_to_date", "changed": rep["changed"],
            "backup": tilde(folder, home), "backedUp": saved, "status": after,
            "message": RESTART,
            "error": None if after["state"] == "up_to_date" else "still %s after the update" % after["state"]}


# ── command line ─────────────────────────────────────────────────────────────

def main(argv):
    cmd = argv[1] if len(argv) > 1 else "install"
    if cmd == "install":
        try:
            install(SRC, log=print)
        except (ValueError, RuntimeError) as e:
            print("!! %s" % e, file=sys.stderr)
            return 1
        print("==> Done. Restart Claude Code sessions for the hooks to take effect.")
        return 0
    if cmd == "status":
        print(json.dumps(status(SRC), indent=2))
        return 0
    if cmd == "manifest" and len(argv) >= 3:
        # The build needs the older versions: without them every user still on
        # an older hook would be told "changed by you" instead of "out of date".
        # So no git history fails the build, unless explicitly allowed.
        allow = os.environ.get("MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY") == "1"
        version = argv[argv.index("--version") + 1] if "--version" in argv else None
        try:
            m = build_manifest(SRC, version, strict=not allow)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print("!! hooks manifest: %s (set MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY=1 to build anyway)"
                  % e, file=sys.stderr)
            return 1
        if not allow and not any(m["known"].values()):
            print("!! hooks manifest: git knows 0 older versions of the hooks; refusing "
                  "(set MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY=1 to build anyway)", file=sys.stderr)
            return 1
        with io.open(argv[2], "w", encoding="utf-8") as f:
            json.dump(m, f, indent=2)
            f.write("\n")
        print("==> Hooks manifest %s (%d older version(s) known)"
              % (m["id"], sum(len(v) for v in m["known"].values())))
        return 0
    print("usage: hookinstall.py [install | status | manifest <out> [--version V]]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
