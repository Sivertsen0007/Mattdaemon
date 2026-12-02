#!/usr/bin/env python3
"""
Worktree groups - one isolated checkout, several sessions living inside it.

WHAT THIS IS FOR
    You press the worktree button, give it a name, a base branch and a number,
    and get one git worktree on its own branch with that many shells already
    sitting in it. The sidebar draws them as a folder. This module owns the git
    half; terminal_manager owns the tmux half and joins the two.

WHY THE ROOT IS OUTSIDE THE FOLDER
    Worktrees live in ~/.mattdaemon-worktrees, never inside the folder they were
    cut from. Underneath it, every checkout would show up as untracked noise in
    `git status` in your actual project - and the session diff view, which reads
    exactly that, would start reporting your worktrees back to you as changes
    you had made.

WHICH REPO
    Whichever repo the caller names, defaulting to the folder the app is set to.
    The caller passes it in, which keeps this module free of an import back into
    terminal_manager, and lets one app hold worktrees of several repos at once.

    Nothing records which repo a worktree came from, because it does not need to:
    a worktree's own .git is a FILE reading `gitdir: /path/to/repo/.git/worktrees/<id>`,
    so the checkout names its owner. That is why list and dispose work across every
    repo at once without a datastore that could drift from what is on disk.

THE DANGEROUS PART
    dispose() removes directories. Every path it touches is derived from a
    validated id and re-checked against the worktree root before anything is
    deleted - an id of '../../..' must not become an rm on your home folder.
    Nothing here goes through a shell, so it does its own checking rather than
    trusting anything else to.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

# MTS_WORKTREE_ROOT exists so the tests can redirect this at a temp dir.
# Nothing in the app sets it.
WORKTREE_ROOT = (os.environ.get("MTS_WORKTREE_ROOT")
                 or os.path.join(os.path.expanduser("~"), ".mattdaemon-worktrees"))

BRANCH_PREFIX = "wt/"

# Untracked files symlinked into a new checkout. `git worktree add` carries over
# TRACKED files only, so a fresh checkout of a project whose secrets live in a
# gitignored .env starts with no environment at all and every script in it fails
# on the first line that reads one. Symlink rather than copy: one source of
# truth, no second copy of the secrets on disk, and the path stays gitignored so
# the new checkout's own `git status` is clean from the first second.
#
# Deliberately config only. Runtime STATE (sqlite files, caches) is left out:
# symlinking one database into four parallel checkouts means four shells writing
# one file, which is a corruption bug waiting for a busy afternoon.
SEED_PATHS = ["shared/.env", ".env", ".env.local"]

# Deliberately strict: an id becomes both a directory name and a git branch, and
# the only ids we ever need are ones this module generated from a slug.
WT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# Ceiling on shells in one worktree. Not a technical limit - sessions are tmux
# panes and the dashboard colours them from one poll rather than a stream each,
# so the browser's ~6-connections-per-host cap never applies. It is a guard
# against a slip in the form turning into a wall of shells you did not want.
MAX_SESSIONS = 10


# Where to look for repos to offer in the picker. The folder the app is set to is
# always included on top of these, wherever it lives.
# MTS_REPO_ROOTS confines the scan - a colon-separated list. It exists so a test
# rig cannot reach the real checkouts on this machine: a sweep that offers to
# delete branches must only ever be offered the repos it was pointed at.
DEFAULT_ROOTS = ([p for p in os.environ.get("MTS_REPO_ROOTS", "").split(":") if p]
                 or ["~/Documents", "~/code", "~/dev", "~/src", "~/Projects",
                     "~/repos", "~/git"])
DISCOVER_DEPTH = 3
_SKIP_DIRS = {"node_modules", ".venv", "venv", "vendor", "Library", "build", "dist",
              ".next", "target", "Pods", ".Trash"}

GITHUB_API = "https://api.github.com"


class WorktreeError(RuntimeError):
    pass


def _git(*args, cwd=None, timeout=180):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=timeout)


def is_git_repo(repo):
    if not repo or not os.path.isdir(repo):
        return False
    r = _git("rev-parse", "--show-toplevel", cwd=repo, timeout=20)
    return r.returncode == 0


def _common_dir(path):
    """The .git a checkout actually shares, so its worktrees fold onto it."""
    r = _git("rev-parse", "--git-common-dir", cwd=path, timeout=10)
    if r.returncode != 0:
        return None
    p = (r.stdout or "").strip()
    if not p:
        return None
    if not os.path.isabs(p):
        p = os.path.join(path, p)
    return os.path.realpath(p)


def remote_slug(path):
    """owner/name from origin, or "" - the only stable name a repo has.

    A folder name is whatever someone typed the day they cloned it. This Mac has
    a checkout of mlsuite whose main copy sits inside AI-Hub under
    `dev-mlsuite-build`, so naming the picker after directories would offer you
    "dev-mlsuite-build" and hide the repo you were actually looking for.
    """
    r = _git("remote", "get-url", "origin", cwd=path, timeout=10)
    if r.returncode != 0:
        return ""
    url = (r.stdout or "").strip()
    m = re.search(r"[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    return "%s/%s" % (m.group(1), m.group(2)) if m else ""


def default_branch(repo):
    """The branch this repo calls home - main, master, whatever it actually is.

    Asked rather than assumed, because prefilling the form with the branch a
    checkout happens to be sitting on is how you quietly cut a new feature off
    somebody's half-finished one.
    """
    r = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=repo, timeout=10)
    name = (r.stdout or "").strip()
    if r.returncode == 0 and "/" in name:
        return name.split("/", 1)[1]
    for cand in ("main", "master"):
        if _git("rev-parse", "--verify", "--quiet", cand, cwd=repo, timeout=10).returncode == 0:
            return cand
    return current_branch(repo)


def _last_commit(path):
    """{'when': '3 days ago', 'at': 1712..., 'subject': '...'} for the tip."""
    r = _git("log", "-1", "--format=%cr\t%ct\t%s", cwd=path, timeout=10)
    if r.returncode != 0 or not (r.stdout or "").strip():
        return {"when": "", "at": 0, "subject": ""}
    parts = r.stdout.strip().splitlines()[0].split("\t", 2)
    when = parts[0].strip() if parts else ""
    try:
        at = int(parts[1])
    except (IndexError, ValueError):
        at = 0
    subject = parts[2].strip()[:90] if len(parts) > 2 else ""
    return {"when": when, "at": at, "subject": subject}


_repo_cache = {"at": 0.0, "roots": None, "repos": []}


def discover_repos(extra_roots=None, always=None, max_age=30.0):
    """Repos on this machine, ONE entry per repo. [{path, name, branch, worktrees}]

    A worktree is another checkout of a repo, not another repo - branching from
    one lands in exactly the same place as branching from its parent. This Mac
    has eight checkouts of four repos and the box has twenty of a handful, so a
    list of every directory with a .git in it would be a puzzle rather than a
    choice. Checkouts are folded onto the .git they share and the main one is
    what gets offered; the rest are counted, not listed.

    Our own worktree root is skipped outright: the folders this feature creates
    must never come back as things to create from.
    """
    roots = [os.path.expanduser(r) for r in (extra_roots or DEFAULT_ROOTS)]
    for a in (always or []):
        if a:
            roots.append(os.path.expanduser(a))
            roots.append(os.path.dirname(os.path.expanduser(a).rstrip(os.sep)))
    key = tuple(sorted(set(roots)))
    now = time.time()
    if _repo_cache["roots"] == key and (now - _repo_cache["at"]) < max_age:
        return list(_repo_cache["repos"])

    wt_root = os.path.realpath(WORKTREE_ROOT)
    seen_dirs, found = set(), {}

    def visit(d, depth):
        real = os.path.realpath(d)
        if real in seen_dirs or real == wt_root or real.startswith(wt_root + os.sep):
            return
        seen_dirs.add(real)
        if not os.path.isdir(real):
            return
        if os.path.exists(os.path.join(real, ".git")):
            common = _common_dir(real)
            if common:
                slot = found.setdefault(common, {"main": None, "seen": [], "others": 0})
                slot["seen"].append(real)
                # The main checkout is the one whose .git is a directory; every
                # worktree of it has a .git file instead.
                if os.path.isdir(os.path.join(real, ".git")):
                    slot["main"] = slot["main"] or real
                else:
                    slot["others"] += 1
                return          # never descend into a checkout
        if depth <= 0:
            return
        try:
            entries = os.listdir(real)
        except OSError:
            return
        for name in entries:
            if name.startswith(".") or name in _SKIP_DIRS:
                continue
            visit(os.path.join(real, name), depth - 1)

    for r in roots:
        visit(r, DISCOVER_DEPTH)

    out = []
    for common, slot in found.items():
        # Prefer the main checkout, then any checkout actually seen, and only
        # then the folder beside the shared .git - which is a real place but not
        # always one the user has ever opened.
        path = slot["main"] or (sorted(slot["seen"], key=len)[0] if slot["seen"]
                                else os.path.dirname(common.rstrip(os.sep)))
        if not os.path.isdir(path):
            continue
        slug = remote_slug(path)
        out.append({
            "path": path,
            "name": slug.split("/")[-1] if slug else os.path.basename(path.rstrip(os.sep)),
            "slug": slug,
            "branch": current_branch(path),
            "default_branch": default_branch(path),
            "worktrees": slot["others"],
            # What the repo IS, in the two facts that actually tell them apart:
            # when it last moved, and what the last thing done to it was. A name
            # on its own is a guess.
            "last": _last_commit(path),
        })
    # Several clones of one repo are several repos on disk and each is a real
    # choice - but "mlsuite" listed four times is not a choice, it is a coin
    # toss. So the one in active use keeps the plain name and the rest say which
    # folder they are. Active use = most worktrees hanging off it, then most
    # recently committed to; that is the working copy on any machine.
    by_name = {}
    for r in out:
        by_name.setdefault(r["name"], []).append(r)
    for name, group in by_name.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda r: (-r["worktrees"], -(r["last"] or {}).get("at", 0)))
        for r in group[1:]:
            leaf = os.path.basename(r["path"].rstrip(os.sep))
            if leaf != r["name"]:
                r["name"] = "%s (%s)" % (r["name"], leaf)

    out.sort(key=lambda r: r["name"].lower())
    _repo_cache.update({"at": now, "roots": key, "repos": out})
    return list(out)


# ── GitHub ──
# Only ever used to LIST what you could clone and to clone it. The token stays in
# this process: it is read from the OS credential store, used server-side, and
# never sent to the page - the same rule the app already applies to the VPS token.

GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")


def github_token():
    """The token git already uses for github.com, or "" if there is none.

    Read from the credential helper rather than asked for: pushes from this
    machine already authenticate, so there is a working token there and no
    reason to make anyone create a second one.
    """
    env = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if env:
        return env.strip()
    if sys.platform != "darwin":
        return ""
    try:
        r = subprocess.run(
            ["git", "-c", "credential.helper=osxkeychain", "credential", "fill"],
            input="host=github.com\nprotocol=https\n\n",
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in (r.stdout or "").splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return ""


def github_repos(limit=100):
    """Your repos, most recently touched first. Raises if there is no token."""
    tok = github_token()
    if not tok:
        raise WorktreeError(
            "No GitHub token on this machine. Pushes normally leave one in the "
            "keychain - sign in to GitHub from git once, and this fills itself in.")
    url = ("%s/user/repos?per_page=%d&sort=updated&affiliation=owner,collaborator,"
           "organization_member" % (GITHUB_API, max(1, min(int(limit), 100))))
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "mattdaemon-worktrees",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise WorktreeError("GitHub said %s. The token may not have repo access." % e.code)
    except Exception as e:
        raise WorktreeError("Could not reach GitHub: %s" % e)
    if not isinstance(data, list):
        raise WorktreeError("Unexpected answer from GitHub")
    return [{
        "full_name": d.get("full_name", ""),
        "name": d.get("name", ""),
        "private": bool(d.get("private")),
        "default_branch": d.get("default_branch", ""),
        "updated_at": d.get("updated_at", ""),
    } for d in data if d.get("full_name")]


def clone(full_name, dest_parent, name=None):
    """Clone one repo into dest_parent. Returns the new checkout's path.

    The URL is built here from a validated owner/name rather than taken from the
    caller, so nothing else can decide what gets fetched or where it lands. The
    token is NOT put in the URL - that would write it into .git/config, where it
    would sit in plain text long after this call. Git's own credential helper
    does the authenticating, exactly as it does for your pushes.
    """
    if not isinstance(full_name, str) or not GH_REPO_RE.match(full_name.strip()):
        raise WorktreeError("invalid repository %r - expected owner/name" % (full_name,))
    full_name = full_name.strip()
    parent = os.path.realpath(os.path.expanduser(dest_parent or ""))
    if not os.path.isdir(parent):
        raise WorktreeError("no such folder: %s" % parent)
    if os.path.realpath(WORKTREE_ROOT) == parent or parent.startswith(
            os.path.realpath(WORKTREE_ROOT) + os.sep):
        raise WorktreeError("that folder holds worktrees - clone somewhere else")

    leaf = (name or full_name.split("/", 1)[1]).strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,100}$", leaf) or leaf in (".", ".."):
        raise WorktreeError("invalid folder name %r" % (leaf,))
    dest = os.path.join(parent, leaf)
    if not os.path.realpath(dest).startswith(parent + os.sep):
        raise WorktreeError("refusing a path outside %s" % parent)
    if os.path.exists(dest):
        raise WorktreeError("%s already exists" % dest)

    url = "https://github.com/%s.git" % full_name
    args = ["clone", url, dest]
    if sys.platform == "darwin":
        args = ["-c", "credential.helper=osxkeychain"] + args
    r = _git(*args, cwd=parent, timeout=900)
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        # Never echo a URL that could carry a credential back to the browser.
        raise WorktreeError("git clone failed: %s" % err.replace(url, full_name))
    _repo_cache["at"] = 0.0        # the picker must see it immediately
    return dest


def validate_id(wt_id):
    if not isinstance(wt_id, str) or not WT_ID_RE.match(wt_id):
        raise WorktreeError(
            "invalid worktree id %r - must match %s. Rejected before it can "
            "become a path or a branch name." % (wt_id, WT_ID_RE.pattern))
    return wt_id


def validate_base(base):
    """A base ref is typed by a person and lands in a git argv slot.

    It cannot become a shell injection - no shell is involved - but a value like
    '--force' would be read by git as a FLAG rather than a commit-ish. Refusing a
    leading dash is the whole guard.
    """
    if not isinstance(base, str) or not base.strip():
        raise WorktreeError("base branch is required")
    base = base.strip()
    if base.startswith("-"):
        raise WorktreeError("invalid base %r - a ref cannot start with a dash" % base)
    if len(base) > 200 or any(c in base for c in "\n\r\t "):
        raise WorktreeError("invalid base %r" % base)
    return base


def slugify(name):
    """A human name becomes the id. Anything not [a-z0-9] becomes a dash.

    A leading "wt/" is the branch prefix typed by hand, not part of the name:
    "wt/foo" becomes id foo and branch wt/foo, not wt/wt-foo. index.html's
    wtSlug shows the same rule as a preview before Create (test_ui_final.py
    holds the two together)."""
    if not isinstance(name, str):
        raise WorktreeError("worktree name must be text")
    bare = re.sub(r"^(?:wt/+)+", "", name.strip().lower())
    slug = re.sub(r"[^a-z0-9]+", "-", bare).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:48].strip("-")
    if not slug:
        raise WorktreeError(
            "worktree name %r has no usable characters - give it a name with "
            "letters or numbers in it." % (name,))
    return validate_id(slug)


def worktree_path(wt_id):
    validate_id(wt_id)
    path = os.path.join(WORKTREE_ROOT, wt_id)
    # Belt and braces: even a validated id gets re-checked against the root, so a
    # future loosening of the regex cannot quietly become a path escape.
    real_root = os.path.realpath(WORKTREE_ROOT)
    real_path = os.path.realpath(path)
    if real_path != real_root and not real_path.startswith(real_root + os.sep):
        raise WorktreeError("refusing a path outside %s: %r" % (WORKTREE_ROOT, real_path))
    return path


def branch_name(wt_id):
    return BRANCH_PREFIX + validate_id(wt_id)


def _branch_exists(branch, repo):
    r = _git("rev-parse", "--verify", "--quiet", "refs/heads/" + branch,
             cwd=repo, timeout=20)
    return r.returncode == 0


def current_branch(repo):
    """The branch the folder is on, for prefilling the base field."""
    if not is_git_repo(repo):
        return ""
    r = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo, timeout=20)
    name = (r.stdout or "").strip()
    return name if r.returncode == 0 and name and name != "HEAD" else "HEAD"


def unique_id(name, repo):
    """Slug of the name, suffixed until it collides with nothing.

    Checks the directory AND the branch. dispose() keeps branches on purpose, so
    a leftover branch from a removed worktree would otherwise make the next one
    of the same name fail on `git worktree add -b`.
    """
    base = slugify(name)
    candidate = base
    n = 1
    while os.path.exists(os.path.join(WORKTREE_ROOT, candidate)) or \
            _branch_exists(BRANCH_PREFIX + candidate, repo):
        n += 1
        candidate = "%s-%d" % (base[:44].rstrip("-"), n)
        if n > 99:
            raise WorktreeError("too many worktrees named like %r" % base)
    return validate_id(candidate)


def seed(wt_id, repo):
    """Symlink in the untracked config a checkout needs. Returns what was linked.

    Never overwrites: a path already present (tracked, or linked by an earlier
    call) is left alone. Every destination is re-checked to be inside the
    worktree, so a SEED_PATHS entry can never write outside it.
    """
    path = worktree_path(wt_id)
    real_wt = os.path.realpath(path)
    linked = []
    for rel in SEED_PATHS:
        src = os.path.join(repo, rel)
        if not os.path.exists(src) or os.path.isdir(src):
            continue
        dest = os.path.join(path, rel)
        if not os.path.realpath(dest).startswith(real_wt + os.sep):
            continue
        if os.path.exists(dest) or os.path.islink(dest):
            continue
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.symlink(os.path.realpath(src), dest)
            linked.append(rel)
        except OSError:
            # A seed failure is not worth losing the worktree over. The shells
            # still work; they just start without that one file.
            pass
    return linked


SEED_EXCLUDE = "mts-seed-exclude"
_SEED_MARK = "# seeded by Mattdaemon (symlinks to the main checkout's config)"


def _seed_exclude_text(path, rels):
    """What our per-worktree exclude file holds: the user's own ignore file
    (which that setting replaces in this checkout), then our seeded paths."""
    lines = []
    g = _effective_excludes_file(path)
    if g:
        try:
            with open(g, encoding="utf-8", errors="replace") as fh:
                lines.append(fh.read().rstrip("\n"))
        except OSError:
            pass
    lines.append(_SEED_MARK)
    lines += ["/" + rel for rel in rels]
    return "\n".join(l for l in lines if l) + "\n"


def refresh_seed_exclude(path):
    """Bring the per-worktree exclude up to date with the user's ignore file.

    The user's patterns were copied in once, at create; edited afterwards
    (a new `*.log` in ~/.config/git/ignore), they never reached this
    checkout, because our setting replaces that file here. So on status and
    finish the copy is rebuilt and rewritten when it differs. Only a file we
    made, and that git is actually pointed at, is ever touched. Returns True
    when it was rewritten."""
    gd = _git("rev-parse", "--absolute-git-dir", cwd=path, timeout=10)
    gitdir = (gd.stdout or "").strip() if gd.returncode == 0 else ""
    excl = os.path.join(gitdir, SEED_EXCLUDE) if gitdir else ""
    if not excl or not os.path.isfile(excl):
        return False
    got = _git("config", "--worktree", "--get", "core.excludesFile", cwd=path, timeout=10)
    if (got.stdout or "").strip() != excl:
        return False
    # One refresh per repo at a time (status and finish can race, and so can
    # two engines): the same per-repo lock the config writes use.
    with _RepoConfigLock(_common_dir(path) or gitdir):
        try:
            with open(excl, encoding="utf-8", errors="replace") as fh:
                cur = fh.read()
        except OSError:
            return False
        if _SEED_MARK not in cur:
            return False
        # Our section is always the last one, and the user's own file (copied
        # in above it) may contain our marker line too: split at the LAST
        # marker, and only ever keep paths we seed.
        rels = [ln[1:] for ln in cur.rsplit(_SEED_MARK, 1)[1].splitlines()
                if ln.startswith("/") and ln[1:] in SEED_PATHS]
        want = _seed_exclude_text(path, rels)
        if want == cur:
            return False
        return _write_atomic(excl, want)


def _write_atomic(dest, text):
    """Write `text` to `dest` through a temp file of its own in the same
    folder (mkstemp: never a name another writer shares), then rename."""
    import tempfile
    try:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(dest) + ".",
                                   suffix=".tmp", dir=os.path.dirname(dest))
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, dest)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _effective_excludes_file(path):
    """The core.excludesFile git would use in `path` were it not for our own
    per-worktree one, or the default global ignore file, or "" when there is
    none. The worktree scope is skipped on purpose: once exclude_seeded has
    run, that setting points at our copy, and the copy is what we refresh
    FROM the user's file, never from itself."""
    f = ""
    for scope in ("--local", "--global", "--system"):
        r = _git("config", scope, "--includes", "--path", "--get", "core.excludesFile",
                 cwd=path, timeout=10)
        f = (r.stdout or "").strip() if r.returncode == 0 else ""
        if f:
            break
    if not f:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
            os.path.expanduser("~"), ".config")
        f = os.path.join(base, "git", "ignore")
    return f if os.path.isfile(f) else ""


# Two worktree creates in one repo at once both wrote .git/config (turning on
# extensions.worktreeConfig, then the per-worktree excludesFile), and git
# refuses a second writer outright ("could not lock config file"), so one of
# them silently got no exclude and a plain `git add -A` in it committed the
# seeded .env symlink. Config writes for one repo are serialised: a thread
# lock within this engine and an flock on a file in the temp folder (keyed by
# the repo's common git dir, never written into the repo) across engines.
# Each write is retried while another writer (`git push -u` elsewhere, a cron)
# holds git's own lock, and the result is read back before it counts.
_CFG_LOCKS = {}
_CFG_LOCKS_GUARD = __import__("threading").Lock()


class _RepoConfigLock(object):
    def __init__(self, common_dir):
        import hashlib
        import tempfile
        key = hashlib.sha1(os.path.realpath(common_dir).encode("utf-8")).hexdigest()[:16]
        with _CFG_LOCKS_GUARD:
            self._t = _CFG_LOCKS.setdefault(key, __import__("threading").Lock())
        self._path = os.path.join(tempfile.gettempdir(), "mts-gitcfg-%d-%s.lock" % (os.getuid(), key))
        self._fh = None

    def __enter__(self):
        self._t.acquire()
        try:
            import fcntl
            self._fh = open(self._path, "a")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        except (OSError, ImportError):
            self._fh = None            # the thread lock still holds
        return self

    def __exit__(self, *exc):
        try:
            if self._fh is not None:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                self._fh.close()
        finally:
            self._t.release()
        return False


def _git_config_write(path, *args):
    """`git config <args>` in `path`, retried while git's own lock is held."""
    r = None
    for attempt in range(12):
        r = _git("config", *args, cwd=path, timeout=10)
        if r.returncode == 0:
            return r
        if "lock" not in ((r.stderr or "") + (r.stdout or "")).lower():
            return r
        time.sleep(0.05 * (attempt + 1))
    return r


def exclude_seeded(path, rels):
    """Make git itself ignore the seeded paths in this one worktree.

    So even a plain `git add -A && git commit` typed in the checkout (by a
    person, or by Claude) never commits them. A linked worktree does not read
    $GIT_DIR/info/exclude, and the shared .git/info/exclude would hide the real
    .env in the main checkout too, so it is a per-worktree core.excludesFile
    (extensions.worktreeConfig + `git config --worktree`) pointing at a file in
    this worktree's own git dir, which goes when the worktree does. That
    setting replaces the global ignore file in this checkout, so the global
    file's patterns are copied in first. The user's .git/info/exclude and global
    config are never written. Returns True when the exclude is in place.
    """
    if not rels:
        return False
    gd = _git("rev-parse", "--absolute-git-dir", cwd=path, timeout=10)
    gitdir = (gd.stdout or "").strip() if gd.returncode == 0 else ""
    if not gitdir or not os.path.isdir(gitdir):
        return False
    # Turning worktreeConfig on is only safe when the shared config does not
    # carry per-checkout keys (core.bare / core.worktree) that would then have
    # to move; leave such a repo alone (the status filter still applies).
    for key in ("core.bare", "core.worktree"):
        v = _git("config", "--local", "--get", key, cwd=path, timeout=10)
        if v.returncode == 0 and (v.stdout or "").strip() not in ("", "false"):
            return False
    excl = os.path.join(gitdir, SEED_EXCLUDE)
    try:
        with open(excl, "w", encoding="utf-8") as fh:
            fh.write(_seed_exclude_text(path, rels))
    except OSError:
        return False
    cd = _git("rev-parse", "--git-common-dir", cwd=path, timeout=10)
    common = (cd.stdout or "").strip() if cd.returncode == 0 else ""
    if common and not os.path.isabs(common):
        common = os.path.join(path, common)
    with _RepoConfigLock(common or gitdir):
        cur = _git("config", "--get", "extensions.worktreeConfig", cwd=path, timeout=10)
        if (cur.stdout or "").strip().lower() != "true":
            # Only written when not already on: the shared config is the file
            # every other writer in this repo contends for.
            on = _git_config_write(path, "extensions.worktreeConfig", "true")
            if on is None or on.returncode != 0:
                return False
        w = _git_config_write(path, "--worktree", "core.excludesFile", excl)
        if w is None or w.returncode != 0:
            return False
        # Read back: what counts is what git will use, not that a write said ok.
        got = _git("config", "--worktree", "--get", "core.excludesFile", cwd=path, timeout=10)
        ext = _git("config", "--get", "extensions.worktreeConfig", cwd=path, timeout=10)
        return ((got.stdout or "").strip() == excl
                and (ext.stdout or "").strip().lower() == "true")


def seeded_paths(wt_id):
    """The SEED_PATHS this checkout holds as our own symlinks, untracked.

    They are config we put there, not work: they must never make a fresh
    worktree read as dirty, and Finish must never commit them (a committed
    symlink pushes the absolute Mac path of the secrets file). Git has no
    per-worktree ignore file a linked checkout honours ($GIT_DIR/info/exclude
    is read from the shared repo only, and writing there would hide the real
    .env in the main checkout too), so they are left out by name instead.
    """
    path = worktree_path(wt_id)
    out = []
    for rel in SEED_PATHS:
        dest = os.path.join(path, rel)
        if not os.path.islink(dest):
            continue
        tracked = _git("ls-files", "--error-unmatch", "--", rel, cwd=path, timeout=20)
        if tracked.returncode != 0:
            out.append(rel)
    return out


def _porcelain(wt_id, path):
    """`git status --porcelain` lines, minus our own seeded symlinks.

    None when git could not answer. Untracked files are listed one by one
    (-uall), or `shared/.env` would show up as an opaque `?? shared/`."""
    r = _git("status", "--porcelain", "-uall", cwd=path, timeout=60)
    if r.returncode != 0:
        return None
    seeded = set(seeded_paths(wt_id))
    out = []
    for line in (r.stdout or "").splitlines():
        if not line.strip():
            continue
        if line.startswith("?? ") and line[3:].strip().strip('"') in seeded:
            continue
        out.append(line)
    return out


def _worktree_add(branch, path, base, repo):
    """`git worktree add -b`, retried once when git could not read .git/config.

    Another writer (a parallel create turning on worktreeConfig, `git push -u`
    in another checkout) replaces .git/config by rename, and a reader that
    lands in that moment fails with "failed to read .git/config" before it
    has created anything. One retry after a beat gets past it; anything that
    got as far as making the folder or the branch is never retried blind."""
    r = _git("worktree", "add", "-b", branch, path, base, cwd=repo)
    err = (r.stderr or "") + (r.stdout or "")
    # The same race on another create's half-made metadata: git lists the
    # worktrees before adding one, and a parallel add whose .git/worktrees/<id>
    # has no commondir yet fails it ("failed to read .git/worktrees/<id>/
    # commondir") after the branch is made but before the folder is.
    if r.returncode != 0 and ("failed to read .git/config" in err
                              or ("failed to read" in err and "commondir" in err)):
        time.sleep(0.3)
        if not os.path.exists(path):
            if _git("rev-parse", "--verify", "--quiet", "refs/heads/" + branch, cwd=repo).returncode == 0:
                r = _git("worktree", "add", path, branch, cwd=repo)
            else:
                r = _git("worktree", "add", "-b", branch, path, base, cwd=repo)
    return r


def create(name, base, repo):
    """One isolated checkout on its own branch. Returns {id, name, branch, path}."""
    if not is_git_repo(repo):
        raise WorktreeError(
            "%s is not a git repository, so there is nothing to branch from. "
            "Point the app at a repo in settings first." % (repo or "the folder"))
    base = validate_base(base)
    wt_id = unique_id(name, repo)
    path = worktree_path(wt_id)
    branch = branch_name(wt_id)

    if os.path.exists(path):
        raise WorktreeError("worktree already exists: %s" % path)
    os.makedirs(WORKTREE_ROOT, exist_ok=True)

    r = _worktree_add(branch, path, base, repo)
    if r.returncode != 0:
        raise WorktreeError("git worktree add failed: %s"
                            % (r.stderr or r.stdout).strip())
    seeded = seed(wt_id, repo)
    excluded = exclude_seeded(path, seeded)
    out = {
        "id": wt_id,
        "name": (name.strip() if isinstance(name, str) and name.strip() else wt_id),
        "branch": branch,
        "path": path,
        "base": base,
        "repo": repo,
        "seeded": seeded,
    }
    if seeded and not excluded:
        out["warning"] = ("git could not be told to ignore the seeded %s in this "
                          "worktree; do not `git add -A` here" % ", ".join(seeded))
    return out


def is_dirty(wt_id):
    """True when the checkout holds uncommitted work worth warning about.

    Deliberately not called from the sidebar's poll: `git status` on a large
    checkout is cheap once and expensive forty times a minute. Removal asks at
    the one moment the answer matters.
    """
    path = worktree_path(wt_id)
    if not os.path.isdir(path):
        return False
    lines = _porcelain(wt_id, path)
    if lines is None:
        # Cannot tell - answer "dirty" so the guard errs towards keeping work.
        return True
    return bool(lines)


def owner_repo(wt_id):
    """Which repo a worktree was cut from, read from the checkout itself.

    A worktree's .git is a FILE, not a directory, and it holds
    `gitdir: /path/to/repo/.git/worktrees/<id>`. So the checkout carries its own
    provenance and nothing has to remember it - which is what lets one app hold
    worktrees of several repos without a list that can go stale.

    Returns None for a directory that is not a worktree any more.
    """
    path = worktree_path(wt_id)
    dotgit = os.path.join(path, ".git")
    if not os.path.isfile(dotgit):
        return None
    try:
        with open(dotgit, "r") as fh:
            line = fh.read(4096).strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = line.split(":", 1)[1].strip()
    marker = os.sep + ".git" + os.sep + "worktrees" + os.sep
    if marker in gitdir:
        return gitdir.split(marker)[0]
    # A bare repo keeps worktrees under <repo>/worktrees/<id> with no .git level.
    marker2 = os.sep + "worktrees" + os.sep
    if marker2 in gitdir:
        return gitdir.split(marker2)[0]
    return None


def list_worktrees(repo=None, with_dirty=False):
    """Every live worktree, whichever repo it came from.

    Scans the root rather than asking one repo, because `git worktree list`
    answers for a single repo and the whole point here is that several can be in
    play at once. Pass `repo` to narrow it to one.
    """
    root = WORKTREE_ROOT
    if not os.path.isdir(root):
        return []
    want = os.path.realpath(repo) if repo else None
    out = []
    for wt_id in sorted(os.listdir(root)):
        if not WT_ID_RE.match(wt_id):
            continue        # something else living under the root; not ours
        path = os.path.join(root, wt_id)
        if not os.path.isdir(path):
            continue
        owner = owner_repo(wt_id)
        if want and (not owner or os.path.realpath(owner) != want):
            continue
        item = {"id": wt_id, "branch": branch_name(wt_id),
                "path": os.path.realpath(path), "repo": owner or "",
                "repo_name": os.path.basename(owner.rstrip(os.sep)) if owner else ""}
        if with_dirty:
            item["dirty"] = is_dirty(wt_id)
        out.append(item)
    return out


def status(wt_id, base=None):
    """What a worktree holds that you would lose. {dirty, ahead, base, branch}

    Asked on demand, never on a poll: `git status` on a large checkout is cheap
    once and expensive forty times a minute, and this is a number you look at
    when you are deciding something, not one you watch all day.
    """
    out = {"id": wt_id, "dirty": 0, "ahead": 0, "base": base or "",
           "branch": branch_name(wt_id), "ok": False}
    path = worktree_path(wt_id)
    if not os.path.isdir(path):
        return out
    repo = owner_repo(wt_id)
    out["base"] = base or (default_branch(repo) if repo else "")
    refresh_seed_exclude(path)          # before git status reads it
    lines = _porcelain(wt_id, path)
    if lines is not None:
        out["dirty"] = len(lines)
    if out["base"]:
        # Commits this branch has that the base does not. Counted against the
        # LOCAL base, so it still answers when the box is offline.
        c = _git("rev-list", "--count", "%s..HEAD" % out["base"], cwd=path, timeout=60)
        if c.returncode == 0:
            try:
                out["ahead"] = int((c.stdout or "0").strip())
            except ValueError:
                pass
    out["ok"] = True
    return out


def github_pr(slug, head, base, title, body=""):
    """Open a pull request. Returns its url, or the url of the one already open.

    A second PR for the same branch is not an error worth stopping on - GitHub
    answers 422, and the useful reply is a link to the one that exists.
    """
    tok = github_token()
    if not tok:
        raise WorktreeError("No GitHub token on this machine, so the branch was "
                            "pushed but no PR was opened.")
    if not GH_REPO_RE.match(slug or ""):
        raise WorktreeError("cannot tell which GitHub repo %r is" % (slug,))
    payload = json.dumps({"title": title, "head": head, "base": base,
                          "body": body}).encode()
    req = urllib.request.Request(
        "%s/repos/%s/pulls" % (GITHUB_API, slug), data=payload, method="POST",
        headers={"Authorization": "Bearer " + tok,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "mattdaemon-worktrees"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace")).get("html_url", "")
    except urllib.error.HTTPError as e:
        body_text = ""
        try:
            body_text = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        if e.code == 422:
            existing = _find_open_pr(slug, head, tok)
            if existing:
                return existing
            raise WorktreeError("GitHub refused the pull request: %s"
                                % (json.loads(body_text or "{}").get("message", "422")))
        raise WorktreeError("GitHub said %s when opening the pull request." % e.code)
    except Exception as e:
        raise WorktreeError("Could not reach GitHub: %s" % e)


def _find_open_pr(slug, head, tok):
    owner = slug.split("/")[0]
    url = "%s/repos/%s/pulls?state=open&head=%s:%s" % (GITHUB_API, slug, owner, head)
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json",
        "User-Agent": "mattdaemon-worktrees"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode("utf-8", "replace"))
        return rows[0].get("html_url", "") if rows else ""
    except Exception:
        return ""


def finish(wt_id, message=None, open_pr=True):
    """Commit what is here, push the branch, open a pull request.

    The last manual step of the round trip, and the only one that reaches off
    this machine - so it is never taken without being asked for. Each stage
    reports separately: a push that worked and a PR that did not is a useful
    answer, not a failure.
    """
    path = worktree_path(wt_id)
    if not os.path.isdir(path):
        raise WorktreeError("that worktree is gone")
    repo = owner_repo(wt_id)
    if not repo:
        raise WorktreeError("cannot tell which repo this worktree belongs to")
    branch = branch_name(wt_id)
    # status() refreshes the per-worktree exclude too; done here as well so
    # the `git add -A` below never runs against a stale copy.
    refresh_seed_exclude(path)
    st = status(wt_id)
    result = {"committed": 0, "pushed": False, "pr": "", "branch": branch,
              "warning": ""}

    if st["dirty"]:
        # Everything except the seeded symlinks, which are ours and not work.
        spec = ["."] + [":(exclude)%s" % rel for rel in seeded_paths(wt_id)]
        _git("add", "-A", "--", *spec, cwd=path, timeout=120)
        msg = (message or "").strip() or "wip: %s" % wt_id
        c = _git("commit", "-m", msg, cwd=path, timeout=120)
        if c.returncode != 0:
            raise WorktreeError("commit failed: %s" % (c.stderr or c.stdout).strip())
        result["committed"] = st["dirty"]
        h = _git("rev-parse", "--short", "HEAD", cwd=path, timeout=20)
        result["commit"] = (h.stdout or "").strip() if h.returncode == 0 else ""

    p = _git("push", "-u", "origin", branch, cwd=path, timeout=600)
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip()
        if not result["committed"]:
            raise WorktreeError("push failed: %s" % err)
        # The commit is real and on this machine. Saying only "push failed"
        # would read as "nothing happened", so both halves are reported.
        result["push_error"] = err
        result["warning"] = ("committed %s, but the push failed: %s"
                             % (result.get("commit") or "the changes", err))
        return result
    result["pushed"] = True

    if not open_pr:
        return result
    slug = remote_slug(path)
    base = st["base"] or default_branch(repo)
    try:
        result["pr"] = github_pr(slug, branch, base,
                                 title=wt_id.replace("-", " "),
                                 body="Opened from a worktree group.")
    except WorktreeError as e:
        # The branch is up; that is the part that mattered.
        result["warning"] = str(e)
    return result


def stale_branches(repo):
    """wt/* branches that hold nothing you would miss.

    Nothing unique in them compared with the repo's home branch, and no live
    worktree using them. Anything with its own commits is left alone - the whole
    reason removal keeps branches is that commits are the part worth keeping.
    """
    if not is_git_repo(repo):
        return []
    home = default_branch(repo)
    # Every branch any checkout of this repo is on: the main checkout, our
    # worktrees, worktrees made by hand anywhere else, and ones whose folder
    # is gone but git still holds (it would refuse to delete those anyway).
    live = checked_out_branches(repo)
    live |= {branch_name(w["id"]) for w in list_worktrees(repo)}
    r = _git("for-each-ref", "--format=%(refname:short)", "refs/heads/" + BRANCH_PREFIX,
             cwd=repo, timeout=30)
    if r.returncode != 0:
        return []
    out = []
    for name in (r.stdout or "").split():
        if not name.startswith(BRANCH_PREFIX) or name in live:
            continue
        c = _git("rev-list", "--count", "%s..%s" % (home, name), cwd=repo, timeout=30)
        try:
            ahead = int((c.stdout or "0").strip())
        except ValueError:
            continue
        if ahead == 0:
            out.append({"name": name, "ahead": 0})
    return out


def checked_out_branches(repo):
    """Short names of the branches every worktree of `repo` has checked out."""
    r = _git("worktree", "list", "--porcelain", cwd=repo, timeout=30)
    out = set()
    if r.returncode != 0:
        return out
    for line in (r.stdout or "").splitlines():
        if line.startswith("branch refs/heads/"):
            out.add(line[len("branch refs/heads/"):].strip())
    return out


def admin_owner(path, candidates):
    """The repo among `candidates` that still registers a worktree at `path`.

    Used when the folder is gone, so the checkout can no longer name its own
    owner: each repo's .git/worktrees/<name>/gitdir names the checkout it
    belongs to, and that is matched instead."""
    want = os.path.join(os.path.realpath(os.path.dirname(path)),
                        os.path.basename(path), ".git")
    want_raw = os.path.join(path, ".git")
    for repo in candidates or []:
        common = _common_dir(repo) if repo and os.path.isdir(repo) else None
        if not common:
            continue
        admin = os.path.join(common, "worktrees")
        try:
            names = os.listdir(admin)
        except OSError:
            continue
        for n in names:
            try:
                with open(os.path.join(admin, n, "gitdir")) as fh:
                    gd = fh.read().strip()
            except OSError:
                continue
            if gd in (want, want_raw):
                return repo
    return None


def delete_branches(repo, names):
    """Delete named wt/* branches. Refuses anything that is not provably stale.

    The caller hands back a list it was given, so the list is recomputed here
    rather than trusted: a branch that grew a commit between the two calls must
    not be deleted because a page still thinks it is empty.
    """
    safe = {b["name"] for b in stale_branches(repo)}
    deleted, refused = [], []
    for name in names or []:
        if name in safe and name.startswith(BRANCH_PREFIX):
            r = _git("branch", "-D", name, cwd=repo, timeout=30)
            (deleted if r.returncode == 0 else refused).append(name)
        else:
            refused.append(name)
    return {"deleted": deleted, "refused": refused}


def exists(wt_id):
    try:
        return os.path.isdir(worktree_path(wt_id))
    except WorktreeError:
        return False


def dispose(wt_id, repo=None, keep_branch=True, force=False, candidates=None):
    """Remove a worktree. Never touches your folder or the branch it is on.

    force is what the second confirm asks for. The default refusal is the point:
    a checkout with uncommitted work is the only copy of that work.

    keep_branch defaults to TRUE. The checkout is scratch and rebuildable; the
    branch holds commits. Pruning dead branches is a decision, not a side effect
    of closing a group of terminals.
    """
    path = worktree_path(wt_id)          # validates + re-checks the root
    branch = branch_name(wt_id)
    # Ask the checkout which repo owns it rather than trusting the caller to
    # remember: `git worktree remove` only works from the repo it is registered
    # to, and handing it the wrong one silently leaves the worktree registered.
    repo = owner_repo(wt_id) or repo
    if not repo and not os.path.isdir(path):
        # The folder was deleted by hand, so it cannot say who owns it. Find the
        # repo that still registers it, or its metadata and branch stay behind
        # for good: "prunable" in `git worktree list`, and a branch git refuses
        # to delete because it is "checked out" in a worktree that is gone.
        repo = admin_owner(path, candidates)

    if repo and os.path.realpath(path) == os.path.realpath(repo):
        raise WorktreeError("refusing to dispose of the folder itself")

    if not force and is_dirty(wt_id):
        raise WorktreeError(
            "worktree %s has uncommitted changes. Commit them, or remove it "
            "again with force to throw them away." % wt_id)

    if is_git_repo(repo):
        _git("worktree", "remove", "--force", path, cwd=repo)
    # `git worktree remove` leaves the directory behind if it was never
    # registered (a half-created worktree). Clean up only inside the root.
    if os.path.isdir(path):
        real_root = os.path.realpath(WORKTREE_ROOT)
        if os.path.realpath(path).startswith(real_root + os.sep):
            shutil.rmtree(path, ignore_errors=True)
    if is_git_repo(repo):
        _git("worktree", "prune", cwd=repo)
        if not keep_branch and branch.startswith(BRANCH_PREFIX):
            # Only ever reached when a caller explicitly asks, and prefix-guarded
            # so it can never resolve to anything but wt/*.
            _git("branch", "-D", branch, cwd=repo)
    return True
