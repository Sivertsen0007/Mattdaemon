#!/usr/bin/env python3
"""First-run setup and per-user configuration for Mattdaemon.

The app used to be one person's: the working directory was hard-coded to
~/Documents/AI-Hub, and whatever Claude Code login happened to be on the machine
was simply used. That is fine for the machine it was written on and useless for
anyone else, so this module owns the two things a new user must supply before
the terminal is any use to them:

    1. a Claude Code login of their own (their subscription, not the author's), and
    2. the folder their sessions should open in.

Everything is per-user and lives outside the app bundle:

    ~/Library/Application Support/MLSuiteTerminal/mts-config.json   (macOS)
    ~/.config/mattdaemon/mts-config.json                            (elsewhere)

so the .app itself carries no configuration, no folder and no token, and can be
handed to someone else as-is. A mts-config.json sitting next to this file is
still read - that is the checkout/dev path - but it is only a *fallback*: the
per-user file wins key by key, and is the only file ever written to. Set
MTS_CONFIG to point the whole thing somewhere else (used by the selftest).

Auth is read from Claude Code itself (`claude auth status --json`) rather than
guessed at, with a Keychain probe as a fallback for builds too old to have that
subcommand. Nothing here ever handles a password or a token: signing in happens
inside a real terminal session running `claude auth login`, exactly as it would
in Terminal.app.

Stdlib only.
"""

import json
import re
import shlex
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# macOS application-support folder name. Kept as the original product name so an
# existing install keeps its config across this change - the app is user-facing
# as "Mattdaemon", but the directory is not.
APP_SUPPORT_NAME = "MLSuiteTerminal"

CONFIG_VERSION = 2

# `claude` is a userland install more often than a system one, and a
# Finder-launched .app gets launchd's minimal PATH, so which() alone finds
# nothing. Probe the places the installers actually use.
_CLAUDE_CANDIDATES = (
    "~/.local/bin/claude",
    "~/.claude/local/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    "/usr/bin/claude",
    "~/.bun/bin/claude",
    "~/.npm-global/bin/claude",
    "~/node_modules/.bin/claude",
)

_TMUX_CANDIDATES = (
    "/opt/homebrew/bin/tmux",
    "/usr/local/bin/tmux",
    "/usr/bin/tmux",
    "~/.local/bin/tmux",
)

# `claude auth status` spawns node and takes the better part of a second, and the
# setup screen polls while the user is signing in. Cache it, briefly - long
# enough that polling is free, short enough that a completed login shows up
# almost at once.
_AUTH_TTL = 6.0
_VERSION_TTL = 300.0
_cache_lock = threading.Lock()
_cache = {"auth": (0.0, None), "version": (0.0, None), "bin": (0.0, None)}


# ── config file ────────────────────────────────────────────────────────────

_SELFTEST_FLAGS = ("--selftest", "--selftest-multi", "--selftest-setup",
                   "--selftest-handover")


def is_test_run():
    """True when this process is a test: a test_*.py, pytest, a selftest, or MTS_TEST.

    The guards that keep tests off the user's real tmux server, logs and config
    key off this, so a test that forgets to isolate itself fails loudly instead
    of quietly working on the sessions the user is typing into.
    """
    if os.environ.get("MTS_TEST") or os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    # Under pytest the script is pytest itself (or pytest/__main__.py for
    # `python3 -m pytest`), never the test_*.py, so the name check below
    # misses it; pytest is imported before any test module is collected.
    if "pytest" in sys.modules or "_pytest" in sys.modules:
        return True
    argv = sys.argv or [""]
    base = os.path.basename(argv[0] or "")
    if base.startswith("test_") or base in ("pytest", "py.test"):
        return True
    if base == "__main__.py" and os.path.basename(os.path.dirname(argv[0])) == "pytest":
        return True
    return any(a in _SELFTEST_FLAGS for a in argv[1:])


def user_config_path():
    """The one file this app writes. Per-user, outside the bundle."""
    override = os.environ.get("MTS_CONFIG")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if is_test_run():
        raise RuntimeError("a test must set MTS_CONFIG: refusing to use the "
                           "real per-user config (see testenv.py)")
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/" + APP_SUPPORT_NAME)
    else:
        base = os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
            "mattdaemon")
    return os.path.join(base, "mts-config.json")


def fallback_config_path():
    """A config next to the source - the checkout/dev path. Read, never written.

    Suppressed when MTS_CONFIG names a file: pointing at a config explicitly
    means *that* config, which is what makes the selftest's throwaway config
    genuinely empty rather than quietly inheriting the developer's own.
    """
    if os.environ.get("MTS_CONFIG"):
        return ""
    return os.path.join(HERE, "mts-config.json")


def _read_json(path):
    if not path:
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config():
    """Merged view: the per-user file overrides the checkout fallback, key by
    key, with `vps` merged one level deeper so a user file that only sets `home`
    does not silently drop a dev checkout's VPS block."""
    cfg = dict(_read_json(fallback_config_path()))
    user = _read_json(user_config_path())
    for key, val in user.items():
        if key == "vps" and isinstance(val, dict) and isinstance(cfg.get("vps"), dict):
            merged = dict(cfg["vps"])
            merged.update(val)
            cfg["vps"] = merged
        else:
            cfg[key] = val
    return cfg


def save_config(patch):
    """Merge `patch` into the per-user config and write it atomically.

    A key whose value is None is removed - that is how the VPS block is cleared.
    The file can hold a dashboard token, so it is written 0600 and the temp file
    is created with the same mode rather than being chmod-ed after the fact.
    Returns the freshly merged full config.
    """
    path = user_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)

    data = _read_json(path)
    for key, val in (patch or {}).items():
        if val is None:
            data.pop(key, None)
        else:
            data[key] = val
    data["version"] = CONFIG_VERSION

    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return load_config()


# ── the two things setup collects ──────────────────────────────────────────

def configured_home(cfg=None):
    """The absolute working directory from config, or "" when unset."""
    cfg = load_config() if cfg is None else cfg
    raw = (cfg.get("home") or "").strip()
    return os.path.abspath(os.path.expanduser(raw)) if raw else ""


def validate_folder(raw):
    """(abs_path, "") for a usable folder, or ("", reason) for a bad one."""
    text = (raw or "").strip()
    if not text:
        return "", "Choose the folder your work lives in."
    path = os.path.abspath(os.path.expanduser(text))
    if not os.path.exists(path):
        return "", "There is no folder at %s." % path
    if not os.path.isdir(path):
        return "", "%s is a file, not a folder." % path
    if not os.access(path, os.R_OK | os.X_OK):
        return "", "No permission to open %s." % path
    return path, ""


def list_dirs(raw):
    """Sub-folders of `raw`, for the in-app folder browser (the no-build path,
    where there is no native picker). Hidden folders are skipped and the list is
    capped - this is a picker, not a file manager."""
    path, err = validate_folder(raw or "~")
    if err:
        return {"ok": False, "error": err}
    entries = []
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir(follow_symlinks=True):
                        entries.append({"name": e.name,
                                        "path": os.path.join(path, e.name)})
                except OSError:
                    continue
    except OSError as e:
        return {"ok": False, "error": str(e)}
    entries.sort(key=lambda d: d["name"].lower())
    parent = os.path.dirname(path)
    return {"ok": True, "path": path,
            "parent": parent if parent and parent != path else "",
            "dirs": entries[:400], "truncated": len(entries) > 400}


# ── Claude Code ────────────────────────────────────────────────────────────

def claude_binary():
    """Absolute path to the `claude` CLI, or "" if it is not installed."""
    with _cache_lock:
        ts, val = _cache["bin"]
        if val is not None and time.time() - ts < _AUTH_TTL:
            return val

    found = shutil.which("claude") or ""
    if not found:
        for cand in _CLAUDE_CANDIDATES:
            p = os.path.expanduser(cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                found = p
                break

    with _cache_lock:
        _cache["bin"] = (time.time(), found)
    return found


def tmux_binary():
    """Absolute path to tmux, or "". Defers to terminal_manager's resolver when
    that module is already loaded so both agree on which binary is in play."""
    tm = sys.modules.get("terminal_manager")
    if tm is not None and hasattr(tm, "_resolve_tmux"):
        try:
            return tm._resolve_tmux() or ""
        except Exception:
            pass
    found = shutil.which("tmux") or ""
    if not found:
        for cand in _TMUX_CANDIDATES:
            p = os.path.expanduser(cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                found = p
                break
    return found


def _run(cmd, timeout, cwd=None, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return r


def claude_version():
    binp = claude_binary()
    if not binp:
        return ""
    with _cache_lock:
        ts, val = _cache["version"]
        if val is not None and time.time() - ts < _VERSION_TTL:
            return val
    r = _run([binp, "--version"], 10)
    ver = (r.stdout or "").strip().splitlines()[0] if r and r.stdout else ""
    with _cache_lock:
        _cache["version"] = (time.time(), ver)
    return ver


def _keychain_has_login():
    """Fallback probe: does Claude Code have credentials stored on this machine?

    Metadata only - deliberately no `-w`, so the secret is never requested and
    macOS never puts up a Keychain prompt. Used only when the installed CLI is
    too old for `claude auth status`.
    """
    if sys.platform != "darwin":
        return os.path.isfile(os.path.expanduser("~/.claude/.credentials.json"))
    r = _run(["security", "find-generic-password", "-s", "Claude Code-credentials"], 8)
    return bool(r and r.returncode == 0)


def _parse_auth_json(out):
    """`claude auth status --json` prints JSON, occasionally after a line of
    update chatter - so parse from the first brace rather than the first byte."""
    if not out:
        return None
    start = out.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(out[start:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def auth_state(force=False, config_dir=None):
    """Who, if anyone, this machine's Claude Code is signed in as.

    {"loggedIn": bool, "email": str, "method": str, "plan": str, "source": str}
    `source` is "cli" when Claude Code answered for itself and "keychain" when we
    had to fall back - worth surfacing, because the fallback cannot say *who* is
    signed in, only that someone is.
    """
    key = "auth" if not config_dir else "auth:" + config_dir
    with _cache_lock:
        ts, val = _cache.get(key, (0.0, None))
        if val is not None and not force and time.time() - ts < _AUTH_TTL:
            return val

    state = {"loggedIn": False, "email": "", "method": "", "plan": "", "source": ""}
    binp = claude_binary()
    if binp:
        # Run it from the user's home rather than the project folder: the answer
        # should be about this machine's login, not about whatever a particular
        # repo's settings do. Home always exists, which "" cannot promise.
        r = _run([binp, "auth", "status", "--json"], 30,
                 cwd=os.path.expanduser("~"), env=_account_env(config_dir))
        data = _parse_auth_json(r.stdout) if r else None
        if data is not None:
            state.update({
                "loggedIn": bool(data.get("loggedIn")),
                "email": data.get("email") or "",
                "method": data.get("authMethod") or "",
                "plan": data.get("subscriptionType") or "",
                "source": "cli",
            })
        elif not config_dir:
            state["loggedIn"] = _keychain_has_login()
            state["source"] = "keychain" if state["loggedIn"] else ""

    with _cache_lock:
        _cache[key] = (time.time(), state)
    return state


def forget_auth_cache():
    """Drop the cached auth answer so the next read hits Claude Code again.
    Called the moment a login session is started, so the wizard sees the result
    of a sign-in without waiting out the TTL."""
    with _cache_lock:
        for k in [k for k in _cache if k == "auth" or k.startswith("auth:")]:
            _cache[k] = (0.0, None)


def login_command(switch=False, config_dir=None):
    """The command to type into a session to sign in.

    Absolute path: the tmux shell inherits the .app's PATH, which may not have
    the userland bin directory that `claude` lives in. `--claudeai` is the
    subscription flow (as opposed to console/API billing), which is what this
    app is for. Signing in as someone else needs the current login dropped
    first, or the CLI just reports that it is already signed in.
    """
    binp = claude_binary()
    if not binp:
        return ""
    quoted = "'%s'" % binp.replace("'", "'\\''")
    if config_dir:
        # An extra account: the same CLI, pointed at that account's folder.
        quoted = "CLAUDE_CONFIG_DIR=%s %s" % (shlex.quote(config_dir), quoted)
    if switch:
        return "%s auth logout; %s auth login --claudeai" % (quoted, quoted)
    return "%s auth login --claudeai" % quoted


# ── Claude accounts ────────────────────────────────────────────────────────
#
# One Mac, several Claude subscriptions signed in at once (e.g. one per
# company). Claude Code keeps everything about a login in its config folder,
# and CLAUDE_CONFIG_DIR picks the folder - so an account is just a folder.
# The main one is ~/.claude; each extra one is ~/.claude-<id>, holding its own
# login and symlinks back to ~/.claude for everything else (settings, hooks,
# skills, plugins, memory), so all accounts work in the same set-up and only
# who pays differs. In the app an extra account is the agent `claude-<id>`.

MAX_ACCOUNTS = 5
SHARED_ITEMS = ("settings.json", "keybindings.json", "statusline.py", "hooks",
                "skills", "commands", "plugins", "projects", "plans", "tools",
                "terminal-status")
MAIN_DIR = "~/.claude"


def _account_env(config_dir):
    if not config_dir:
        return None
    env = dict(os.environ)
    env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


def accounts(cfg=None):
    """[{id, label, dir, agent, main}] - the main account first, always there."""
    cfg = load_config() if cfg is None else cfg
    out = [{"id": "main", "label": cfg.get("mainAccountLabel") or "Main",
            "dir": "", "agent": "claude", "main": True}]
    for a in cfg.get("accounts") or []:
        if isinstance(a, dict) and a.get("id") and a.get("dir"):
            out.append({"id": a["id"], "label": a.get("label") or a["id"],
                        "dir": os.path.expanduser(a["dir"]),
                        "agent": "claude-" + a["id"], "main": False})
    return out


def account_for_agent(agent):
    """The account an agent name runs on, or None when it is not one of ours."""
    for a in accounts():
        if a["agent"] == agent:
            return a
    return None


def _slug(label):
    return re.sub(r"[^a-z0-9]+", "-", (label or "").strip().lower()).strip("-")[:20]


def _link_shared(path):
    """Point everything but the login back at the main ~/.claude."""
    main = os.path.expanduser(MAIN_DIR)
    os.makedirs(path, exist_ok=True)
    for item in SHARED_ITEMS:
        src, dst = os.path.join(main, item), os.path.join(path, item)
        if os.path.exists(src) and not os.path.lexists(dst):
            os.symlink(src, dst)


def add_account(label):
    """Create an account folder and register it. The login is a separate step."""
    label = (label or "").strip()
    sid = _slug(label)
    if not sid:
        return {"ok": False, "error": "Give the account a name, e.g. the company it is for."}
    have = accounts()
    if len(have) >= MAX_ACCOUNTS:
        return {"ok": False, "error": "You can have up to %d accounts." % MAX_ACCOUNTS}
    if sid == "main" or any(a["id"] == sid or a["label"].lower() == label.lower() for a in have):
        return {"ok": False, "error": "There is already an account called %s." % label}
    path = os.path.expanduser("~/.claude-" + sid)
    try:
        _link_shared(path)
    except OSError as e:
        return {"ok": False, "error": "Could not create %s: %s" % (path, e)}
    extra = [a for a in (load_config().get("accounts") or []) if isinstance(a, dict)]
    extra.append({"id": sid, "label": label, "dir": "~/.claude-" + sid})
    save_config({"accounts": extra})
    return {"ok": True, "account": account_for_agent("claude-" + sid)}


def rename_account(acc_id, label):
    label = (label or "").strip()
    if not label:
        return {"ok": False, "error": "A name cannot be empty."}
    if acc_id == "main":
        save_config({"mainAccountLabel": label})
        return {"ok": True}
    extra = [a for a in (load_config().get("accounts") or []) if isinstance(a, dict)]
    for a in extra:
        if a.get("id") == acc_id:
            a["label"] = label
            save_config({"accounts": extra})
            return {"ok": True}
    return {"ok": False, "error": "No such account."}


def remove_account(acc_id):
    """Sign the account out and delete its folder. Never the main one.

    The folder only ever holds this account's own login state plus symlinks, so
    deleting it cannot touch the shared settings - unlink removes a link, never
    what it points at. Signing out first clears its Keychain entry too.
    """
    if acc_id == "main":
        return {"ok": False, "error": "The main account cannot be removed."}
    acc = next((a for a in accounts() if a["id"] == acc_id), None)
    if not acc:
        return {"ok": False, "error": "No such account."}
    binp = claude_binary()
    if binp:
        _run([binp, "auth", "logout"], 30, cwd=os.path.expanduser("~"),
             env=_account_env(acc["dir"]))
    path = acc["dir"]
    if os.path.basename(path).startswith(".claude-") and os.path.isdir(path):
        for name in os.listdir(path):
            p = os.path.join(path, name)
            if os.path.islink(p) or os.path.isfile(p):
                os.unlink(p)
            else:
                shutil.rmtree(p, ignore_errors=True)
        os.rmdir(path)
    extra = [a for a in (load_config().get("accounts") or [])
             if isinstance(a, dict) and a.get("id") != acc_id]
    save_config({"accounts": extra})
    forget_auth_cache()
    return {"ok": True}


def accounts_state(force=False):
    """Each account with who it is signed in as - for the settings panel.
    Claude accounts first, then Codex; `provider` says which is which."""
    out = []
    for a in accounts():
        auth = auth_state(force=force, config_dir=a["dir"] or None)
        out.append(dict(a, provider="claude", loggedIn=bool(auth["loggedIn"]),
                        email=auth["email"], plan=auth["plan"]))
    for a in codex_accounts():
        auth = codex_auth_state(force=force, codex_home=a["dir"] or None)
        out.append(dict(a, loggedIn=bool(auth["loggedIn"]), email=auth["email"],
                        plan=auth["plan"]))
    return out


# ── Codex ──────────────────────────────────────────────────────────────────
#
# The same idea as the Claude accounts, on Codex's own switch: CODEX_HOME picks
# the folder Codex keeps its login in. The main account is ~/.codex; an extra
# one is ~/.codex-<id>, holding its own auth.json and its own session history,
# with symlinks back to ~/.codex for the set-up (config.toml with its MCP
# servers and sandbox, AGENTS.md, hooks.json, skills, rules), so every Codex
# account works the same way and only who pays differs. In the app an extra
# account is the agent `codex-<id>`.

_CODEX_CANDIDATES = (
    "~/.npm-global/bin/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
    "~/.local/bin/codex",
)
CODEX_MAIN_DIR = "~/.codex"
CODEX_SHARED_ITEMS = ("config.toml", "AGENTS.md", "hooks.json", "skills",
                      "rules", "prompts", "plugins")


def codex_binary():
    """Absolute path to the `codex` CLI, or "" if it is not installed."""
    with _cache_lock:
        ts, val = _cache.get("codexbin", (0.0, None))
        if val is not None and time.time() - ts < _AUTH_TTL:
            return val
    found = shutil.which("codex") or ""
    if not found:
        for cand in _CODEX_CANDIDATES:
            p = os.path.expanduser(cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                found = p
                break
    with _cache_lock:
        _cache["codexbin"] = (time.time(), found)
    return found


def codex_version():
    binp = codex_binary()
    if not binp:
        return ""
    with _cache_lock:
        ts, val = _cache.get("codexver", (0.0, None))
        if val is not None and time.time() - ts < _VERSION_TTL:
            return val
    r = _run([binp, "--version"], 10, env=_codex_path_env(binp))
    ver = (r.stdout or "").strip().splitlines()[0] if r and r.stdout else ""
    with _cache_lock:
        _cache["codexver"] = (time.time(), ver)
    return ver


def _codex_path_env(binp, codex_home=None):
    """Codex ships as a node shim, so `node` has to be findable next to it even
    when the .app was started with launchd's bare PATH."""
    env = dict(os.environ)
    extra = [os.path.dirname(binp), "/opt/homebrew/bin", "/usr/local/bin"]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "/usr/bin:/bin")])
    if codex_home:
        env["CODEX_HOME"] = codex_home
    return env


def _codex_identity(codex_home=None):
    """(email, plan) from the login's id_token claims, or ("", "").

    Only the JWT's public payload is read, for the two display fields; no token
    leaves this function and nothing is logged."""
    path = os.path.join(os.path.expanduser(codex_home or CODEX_MAIN_DIR), "auth.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        tok = ((data.get("tokens") or {}).get("id_token") or "")
        part = tok.split(".")[1]
        part += "=" * (-len(part) % 4)
        import base64
        claims = json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except Exception:
        return "", ""
    auth = claims.get("https://api.openai.com/auth") or {}
    return claims.get("email") or "", auth.get("chatgpt_plan_type") or ""


def codex_auth_state(force=False, codex_home=None):
    """Who this Codex folder is signed in as. Same shape as auth_state()."""
    key = "codexauth:" + (codex_home or "")
    with _cache_lock:
        ts, val = _cache.get(key, (0.0, None))
        if val is not None and not force and time.time() - ts < _AUTH_TTL:
            return val
    state = {"loggedIn": False, "email": "", "method": "", "plan": "", "source": ""}
    binp = codex_binary()
    if binp:
        r = _run([binp, "login", "status"], 30, cwd=os.path.expanduser("~"),
                 env=_codex_path_env(binp, codex_home))
        text = ((r.stdout or "") + (r.stderr or "")) if r else ""
        if r and r.returncode == 0 and "logged in" in text.lower():
            email, plan = _codex_identity(codex_home)
            state.update({"loggedIn": True, "email": email, "plan": plan,
                          "method": "chatgpt" if "chatgpt" in text.lower() else "api key",
                          "source": "cli"})
    with _cache_lock:
        _cache[key] = (time.time(), state)
    return state


def forget_codex_auth_cache():
    with _cache_lock:
        for k in [k for k in _cache if k.startswith("codexauth:")]:
            _cache[k] = (0.0, None)


def codex_login_command(switch=False, codex_home=None):
    """The command to type into a session to sign Codex in (ChatGPT login)."""
    binp = codex_binary()
    if not binp:
        return ""
    quoted = shlex.quote(binp)
    if codex_home:
        quoted = "CODEX_HOME=%s %s" % (shlex.quote(codex_home), quoted)
    if switch:
        return "%s logout; %s login" % (quoted, quoted)
    return "%s login" % quoted


def codex_accounts(cfg=None):
    """[{id, label, dir, agent, main, provider}] - the main Codex first."""
    cfg = load_config() if cfg is None else cfg
    out = [{"id": "main", "label": cfg.get("mainCodexLabel") or "Main",
            "dir": "", "agent": "codex", "main": True, "provider": "codex"}]
    for a in cfg.get("codexAccounts") or []:
        if isinstance(a, dict) and a.get("id") and a.get("dir"):
            out.append({"id": a["id"], "label": a.get("label") or a["id"],
                        "dir": os.path.expanduser(a["dir"]),
                        "agent": "codex-" + a["id"], "main": False,
                        "provider": "codex"})
    return out


def codex_account_for_agent(agent):
    for a in codex_accounts():
        if a["agent"] == agent:
            return a
    return None


def _link_codex_shared(path):
    main = os.path.expanduser(CODEX_MAIN_DIR)
    os.makedirs(path, exist_ok=True)
    for item in CODEX_SHARED_ITEMS:
        src, dst = os.path.join(main, item), os.path.join(path, item)
        if os.path.exists(src) and not os.path.lexists(dst):
            os.symlink(src, dst)


def add_codex_account(label):
    label = (label or "").strip()
    sid = _slug(label)
    if not sid:
        return {"ok": False, "error": "Give the account a name, e.g. the company it is for."}
    have = codex_accounts()
    if len(have) >= MAX_ACCOUNTS:
        return {"ok": False, "error": "You can have up to %d Codex accounts." % MAX_ACCOUNTS}
    if sid == "main" or any(a["id"] == sid or a["label"].lower() == label.lower() for a in have):
        return {"ok": False, "error": "There is already a Codex account called %s." % label}
    path = os.path.expanduser("~/.codex-" + sid)
    try:
        _link_codex_shared(path)
    except OSError as e:
        return {"ok": False, "error": "Could not create %s: %s" % (path, e)}
    extra = [a for a in (load_config().get("codexAccounts") or []) if isinstance(a, dict)]
    extra.append({"id": sid, "label": label, "dir": "~/.codex-" + sid})
    save_config({"codexAccounts": extra})
    return {"ok": True, "account": codex_account_for_agent("codex-" + sid)}


def rename_codex_account(acc_id, label):
    label = (label or "").strip()
    if not label:
        return {"ok": False, "error": "A name cannot be empty."}
    if acc_id == "main":
        save_config({"mainCodexLabel": label})
        return {"ok": True}
    extra = [a for a in (load_config().get("codexAccounts") or []) if isinstance(a, dict)]
    for a in extra:
        if a.get("id") == acc_id:
            a["label"] = label
            save_config({"codexAccounts": extra})
            return {"ok": True}
    return {"ok": False, "error": "No such account."}


def remove_codex_account(acc_id):
    """Sign the account out and delete its folder. Never the main ~/.codex.
    The folder holds only this account's own login and history plus symlinks,
    so removing it cannot touch the shared config."""
    if acc_id == "main":
        return {"ok": False, "error": "The main Codex account cannot be removed."}
    acc = next((a for a in codex_accounts() if a["id"] == acc_id), None)
    if not acc:
        return {"ok": False, "error": "No such account."}
    binp = codex_binary()
    if binp:
        _run([binp, "logout"], 30, cwd=os.path.expanduser("~"),
             env=_codex_path_env(binp, acc["dir"]))
    path = acc["dir"]
    if os.path.basename(path).startswith(".codex-") and os.path.isdir(path):
        for name in os.listdir(path):
            p = os.path.join(path, name)
            if os.path.islink(p) or os.path.isfile(p):
                os.unlink(p)
            else:
                shutil.rmtree(p, ignore_errors=True)
        os.rmdir(path)
    extra = [a for a in (load_config().get("codexAccounts") or [])
             if isinstance(a, dict) and a.get("id") != acc_id]
    save_config({"codexAccounts": extra})
    forget_codex_auth_cache()
    return {"ok": True}


def any_account_for_agent(agent):
    """The Claude or Codex account an agent name runs on, or None."""
    return account_for_agent(agent) or codex_account_for_agent(agent)


# ── setup state ────────────────────────────────────────────────────────────

def is_complete(cfg=None):
    """True when the app may show the terminal instead of the setup screen.

    Deliberately *not* conditional on being signed in right now. Setup demands a
    login to finish, but a token that expires later should surface as a warning
    in Settings, not as the whole app reverting to a wizard on top of live
    sessions.
    """
    cfg = load_config() if cfg is None else cfg
    if not cfg.get("setupComplete"):
        return False
    home = configured_home(cfg)
    return bool(home) and os.path.isdir(home)


def state(force_auth=False):
    """Everything the setup screen and the settings panel need, in one call."""
    cfg = load_config()
    home = configured_home(cfg)
    tmux = tmux_binary()
    binp = claude_binary()
    auth = auth_state(force=force_auth)
    vps = cfg.get("vps") if isinstance(cfg.get("vps"), dict) else {}

    return {
        "ok": True,
        "needsSetup": not is_complete(cfg),
        "platform": sys.platform,
        "configPath": user_config_path(),
        "home": {
            "path": home,
            "name": os.path.basename(home.rstrip(os.sep)) if home else "",
            "valid": bool(home) and os.path.isdir(home),
            "default": os.path.expanduser("~"),
        },
        "tmux": {"installed": bool(tmux), "path": tmux},
        "claude": {
            "installed": bool(binp),
            "path": binp,
            "version": claude_version(),
            "loggedIn": bool(auth["loggedIn"]),
            "email": auth["email"],
            "method": auth["method"],
            "plan": auth["plan"],
            "source": auth["source"],
        },
        "codex": {
            "installed": bool(codex_binary()),
            "path": codex_binary(),
            "version": codex_version(),
        },
        "accounts": accounts_state(force=force_auth),
        "maxAccounts": MAX_ACCOUNTS,
        "vps": {
            "configured": bool(vps.get("base_url") and vps.get("token")),
            "base_url": vps.get("base_url") or "",
            "path_map": vps.get("path_map") or {},
            # The token itself is never sent to the page - only whether one is held.
            "hasToken": bool(vps.get("token")),
        },
    }
