"""Mattdaemon Browser Agent, inside Mattdaemon.

The browser agent (extension + localhost bridge + CLI + MCP server, in
./browser) ships inside the app. This module is the Mac side of it:

  install()   copies the agent's code out of the app into
              ~/Library/Application Support/MLSuiteTerminal/browser, where it
              can write its audit log, recorded skills and screenshots (the
              signed bundle must never be written to), and where Chrome can
              load the extension from a path that survives every app update.
              Only code is replaced; out/, skills/ and tunnel/config.json stay.
  start()     runs the bridge (node host/bridge.mjs) on 127.0.0.1:8777 unless
              something already listens there - a bridge started by hand is
              left alone and reported as running outside Mattdaemon. The bridge
              is its own process group, so it outlives an app restart the way
              the tmux sessions do.
  stop()      stops only a bridge this module started.
  status()    whether the bridge answers, which browsers are connected, and
              which agents (Codex, each Claude account) have its MCP server.
  connect()   registers the MCP server with Codex (shared by every Codex
              account through ~/.codex/config.toml) and with each Claude
              account (`claude mcp add -s user`). Only on the user's click.

Nothing here opens Chrome or touches its profile: loading the unpacked
extension is a one-time step the user does in chrome://extensions.
"""
import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time

import setup

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("BA_PORT", "8777"))
MCP_NAME = "mattdaemon-browser"
CODE_ITEMS = ("extension", "host", "node_modules", "package.json",
              "package-lock.json", "README.md", "TOOLS-ROADMAP.md")
TUNNEL_CODE = (".mjs", ".sh", "ba", "config.example.json")
_NODE_CANDIDATES = ("/opt/homebrew/bin/node", "/usr/local/bin/node",
                    "~/.local/node24/bin/node", "~/.volta/bin/node")


# ── where things are ─────────────────────────────────────────────────────────

def source_dir():
    """The agent's code: Resources/browser in the app, ./browser in the repo."""
    return os.path.join(HERE, "browser")


def data_dir():
    override = os.environ.get("MTS_BROWSER_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    cfg = os.path.dirname(setup.user_config_path())
    return os.path.join(cfg, "browser")


def extension_dir():
    return os.path.join(data_dir(), "extension")


def mcp_script():
    return os.path.join(data_dir(), "host", "mcp.mjs")


def _pid_file():
    return os.path.join(data_dir(), "bridge.pid")


def _log_file():
    return os.path.join(data_dir(), "bridge.log")


def node_binary():
    found = shutil.which("node") or ""
    if not found:
        for cand in _NODE_CANDIDATES:
            p = os.path.expanduser(cand)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                found = p
                break
    return found


# ── install ──────────────────────────────────────────────────────────────────

def _tree_hash(root):
    """A hash over the code we ship, so an unchanged app copies nothing."""
    h = hashlib.sha256()
    for item in sorted(CODE_ITEMS) + ["tunnel"]:
        p = os.path.join(root, item)
        if os.path.isfile(p):
            files = [p]
        elif os.path.isdir(p):
            files = []
            for d, dirs, names in os.walk(p):
                dirs.sort()
                for n in sorted(names):
                    if item == "tunnel" and not (n.endswith(TUNNEL_CODE) or n in TUNNEL_CODE):
                        continue
                    files.append(os.path.join(d, n))
        else:
            continue
        for f in files:
            h.update(os.path.relpath(f, root).encode())
            try:
                with open(f, "rb") as fh:
                    h.update(fh.read())
            except OSError:
                pass
    return h.hexdigest()


def install(force=False):
    """Copy the shipped code into the data folder when it changed. Keeps data."""
    src, dst = source_dir(), data_dir()
    if not os.path.isdir(os.path.join(src, "host")):
        return {"ok": False, "error": "this build carries no browser agent (%s)" % src}
    want = _tree_hash(src)
    stamp = os.path.join(dst, ".installed-hash")
    try:
        with open(stamp) as f:
            have = f.read().strip()
    except OSError:
        have = ""
    if have == want and not force:
        return {"ok": True, "changed": False, "dir": dst}
    os.makedirs(dst, exist_ok=True)
    for item in CODE_ITEMS:
        s, d = os.path.join(src, item), os.path.join(dst, item)
        if not os.path.exists(s):
            continue
        tmp = d + ".new"
        shutil.rmtree(tmp, ignore_errors=True)
        if os.path.isdir(s):
            shutil.copytree(s, tmp, symlinks=True)
        else:
            shutil.copy2(s, tmp)
        if os.path.isdir(d) and not os.path.islink(d):
            shutil.rmtree(d)
        elif os.path.lexists(d):
            os.unlink(d)
        os.replace(tmp, d)
    tsrc, tdst = os.path.join(src, "tunnel"), os.path.join(dst, "tunnel")
    if os.path.isdir(tsrc):
        os.makedirs(tdst, exist_ok=True)
        for n in os.listdir(tsrc):
            if n.endswith(TUNNEL_CODE) or n in TUNNEL_CODE:
                shutil.copy2(os.path.join(tsrc, n), os.path.join(tdst, n))
    for sub in ("out", "skills"):
        os.makedirs(os.path.join(dst, sub), exist_ok=True)
    _write_marker()
    with open(stamp, "w") as f:
        f.write(want)
    return {"ok": True, "changed": True, "dir": dst}


def shipped_version():
    try:
        with open(os.path.join(source_dir(), "extension", "manifest.json")) as f:
            return json.load(f).get("version", "")
    except (OSError, ValueError):
        return ""


def _write_marker():
    """mattdaemon-install.json in the managed extension: the extension reads it
    and reports the folder in its hello, which is how an extension loaded from
    THIS copy (updated and reloaded by Mattdaemon) is told from an old one."""
    ext = extension_dir()
    if os.path.isdir(ext):
        with open(os.path.join(ext, "mattdaemon-install.json"), "w") as f:
            json.dump({"dir": ext, "version": shipped_version()}, f)


# ── the bridge process ───────────────────────────────────────────────────────

def port_open(port=PORT, host="127.0.0.1", timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _our_pid():
    try:
        with open(_pid_file()) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start():
    """Run the bridge unless one already answers on the port."""
    if port_open():
        return {"ok": True, "started": False, "external": _our_pid() is None,
                "note": "a bridge is already running on port %d" % PORT}
    node = node_binary()
    if not node:
        return {"ok": False, "error": "Node.js is not installed - the browser "
                "agent needs it (brew install node)"}
    inst = install()
    if not inst.get("ok"):
        return inst
    d = data_dir()
    env = dict(os.environ, BA_PORT=str(PORT))
    log = open(_log_file(), "ab")
    try:
        p = subprocess.Popen([node, os.path.join("host", "bridge.mjs")], cwd=d,
                             env=env, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        log.close()
    with open(_pid_file(), "w") as f:
        f.write(str(p.pid))
    for _ in range(40):
        if port_open():
            return {"ok": True, "started": True, "pid": p.pid}
        if p.poll() is not None:
            break
        time.sleep(0.15)
    return {"ok": False, "error": "the bridge did not come up - see %s" % _log_file()}


def stop():
    pid = _our_pid()
    if not pid:
        if port_open():
            return {"ok": False, "error": "the running bridge was not started by "
                    "Mattdaemon - stop it where it was started"}
        return {"ok": True, "stopped": False}
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(30):
        if not port_open():
            break
        time.sleep(0.1)
    try:
        os.remove(_pid_file())
    except OSError:
        pass
    return {"ok": True, "stopped": True}


def _cli(*args, timeout=6):
    node = node_binary()
    cli = os.path.join(data_dir(), "host", "cli.mjs")
    if not (node and os.path.isfile(cli)):
        return None
    try:
        r = subprocess.run([node, cli] + list(args), capture_output=True,
                           text=True, timeout=timeout,
                           env=dict(os.environ, BA_URL="ws://127.0.0.1:%d" % PORT,
                                    BA_TIMEOUT_MS=str(timeout * 1000 - 500)))
        return json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


# ── which agents have it ─────────────────────────────────────────────────────

def _codex_has():
    """(registered, points_here) for the Codex config every account shares."""
    path = os.path.expanduser("~/.codex/config.toml")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False, False
    head = "[mcp_servers.%s]" % MCP_NAME
    if head not in text:
        return False, False
    block = text.split(head, 1)[1].split("\n[", 1)[0]
    return True, mcp_script() in block


def _claude_json(acc_dir):
    p = os.path.join(acc_dir or os.path.expanduser("~"), ".claude.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _claude_has(acc_dir):
    srv = (_claude_json(acc_dir).get("mcpServers") or {}).get(MCP_NAME)
    if not isinstance(srv, dict):
        return False, False
    return True, mcp_script() in (srv.get("args") or [])


def agents_state():
    out = []
    reg, here = _codex_has()
    out.append({"agent": "codex", "label": "Codex (all accounts)",
                "connected": reg and here, "stale": reg and not here,
                "installed": bool(setup.codex_binary())})
    for a in setup.accounts():
        reg, here = _claude_has(a["dir"] or None)
        out.append({"agent": a["agent"], "label": "Claude (%s)" % a["label"],
                    "connected": reg and here, "stale": reg and not here,
                    "installed": bool(setup.claude_binary())})
    return out


def connect():
    """Register the MCP server with Codex and every Claude account."""
    inst = install()
    if not inst.get("ok"):
        return inst
    node = node_binary()
    if not node:
        return {"ok": False, "error": "Node.js is not installed"}
    done, errors = [], []
    cx = setup.codex_binary()
    if cx:
        env = setup._codex_path_env(cx)
        subprocess.run([cx, "mcp", "remove", MCP_NAME], capture_output=True,
                       timeout=30, env=env)
        r = subprocess.run([cx, "mcp", "add", MCP_NAME, "--", node, mcp_script()],
                           capture_output=True, text=True, timeout=30, env=env)
        (done if r.returncode == 0 else errors).append(
            "Codex" if r.returncode == 0 else "Codex: %s" % (r.stderr or r.stdout).strip()[:200])
    cl = setup.claude_binary()
    if cl:
        for a in setup.accounts():
            env = dict(os.environ)
            if a["dir"]:
                env["CLAUDE_CONFIG_DIR"] = a["dir"]
            subprocess.run([cl, "mcp", "remove", "-s", "user", MCP_NAME],
                           capture_output=True, timeout=30, env=env,
                           cwd=os.path.expanduser("~"))
            r = subprocess.run([cl, "mcp", "add", "-s", "user", MCP_NAME, "--",
                                node, mcp_script()], capture_output=True, text=True,
                               timeout=30, env=env, cwd=os.path.expanduser("~"))
            name = "Claude (%s)" % a["label"]
            (done if r.returncode == 0 else errors).append(
                name if r.returncode == 0 else "%s: %s" % (name, (r.stderr or r.stdout).strip()[:200]))
    return {"ok": not errors, "connected": done, "errors": errors,
            "note": "Restart running sessions to pick it up."}


# ── status ───────────────────────────────────────────────────────────────────

def status(browsers=True):
    running = port_open()
    ours = _our_pid()
    st = {"ok": True, "port": PORT, "running": running,
          "managed": bool(ours and running), "pid": ours,
          "node": node_binary(), "dataDir": data_dir(),
          "extensionDir": extension_dir(),
          "installed": os.path.isfile(mcp_script()),
          "shipped": os.path.isdir(os.path.join(source_dir(), "host")),
          "autoStart": setup.load_config().get("browserAutoStart", True) is not False,
          "agents": agents_state(), "browsers": []}
    st["version"] = shipped_version()
    cfg = setup.load_config()
    st["setupHidden"] = bool(cfg.get("browserSetupHidden"))
    # A test engine never nudges: the start-up notice would land on top of
    # whatever notice the test is looking at.
    st["testRun"] = setup.is_test_run()
    st["updates"] = list(_updates)
    if running and browsers:
        r = _cli("browsers")
        if isinstance(r, dict) and r.get("ok"):
            st["browsers"] = [_browser_state(b, st["version"]) for b in (r.get("browsers") or [])]
        else:
            st["browsersError"] = (r or {}).get("reason") or "no answer"
    ok = [b for b in st["browsers"] if b["fromHere"]]
    st["ready"] = bool(running and ok)
    st["oldCopy"] = bool(st["browsers"]) and not ok
    return st


def _browser_state(b, shipped):
    b = dict(b)
    b["fromHere"] = os.path.realpath(b.get("install") or "/nonexistent") == \
        os.path.realpath(extension_dir())
    b["current"] = (b.get("version") or "") == shipped
    return b


# ── keeping the extension up to date ─────────────────────────────────────────
#
# An unpacked extension runs from its folder, and install() has already put the
# new code there, so updating a browser is one chrome.runtime.reload() - the
# extension's own reload_extension command. Only for a browser running the copy
# Mattdaemon manages (an old copy from elsewhere would just reload old code),
# and once per (browser, version), so a reload that does not take is reported
# instead of retried forever.

_updates = []          # [{browser, from, to, at, ok}] since the engine started
_tried = set()


def update_extensions():
    """Reload every connected browser that runs our copy at an older version."""
    shipped = shipped_version()
    r = _cli("browsers")
    if not (isinstance(r, dict) and r.get("ok")):
        return []
    todo = [_browser_state(b, shipped) for b in (r.get("browsers") or [])]
    todo = [b for b in todo if b["fromHere"] and not b["current"]
            and (b["id"], shipped) not in _tried]
    done = []
    for b in todo:
        _tried.add((b["id"], shipped))
        if len(r.get("browsers") or []) > 1:
            _cli("use-browser", b["id"])
        res = _cli("reload-ext") or {}
        done.append({"browser": b.get("label") or b.get("brand") or b["id"],
                     "from": b.get("version") or "?", "to": shipped,
                     "at": int(time.time()), "ok": bool(res.get("ok"))})
    if todo and len(r.get("browsers") or []) > 1:
        _cli("use-browser", "auto")
    _updates.extend(done)
    return done


def _start_updater(interval=30):
    import threading

    def loop():
        while True:
            try:
                if port_open():
                    for u in update_extensions():
                        print("browser agent: extension in %s %s -> %s (%s)"
                              % (u["browser"], u["from"], u["to"],
                                 "reloaded" if u["ok"] else "reload failed"))
            except Exception:
                pass
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="browser-updater").start()


def open_chrome_extensions():
    """chrome://extensions in the user's own Chrome (where Load unpacked is)."""
    for app in ("Google Chrome", "Google Chrome Beta", "Chromium", "Brave Browser"):
        r = subprocess.run(["open", "-a", app, "chrome://extensions/"],
                           capture_output=True, timeout=15)
        if r.returncode == 0:
            return {"ok": True, "app": app}
    return {"ok": False, "error": "Could not find Chrome. Open chrome://extensions yourself."}


def hide_setup(on=True):
    setup.save_config({"browserSetupHidden": bool(on)})
    return {"ok": True}


def set_auto_start(on):
    setup.save_config({"browserAutoStart": bool(on)})
    return {"ok": True, "autoStart": bool(on)}


def boot():
    """Engine start: install the code, then start the bridge if wanted."""
    if setup.is_test_run():
        return "browser agent: not started (test run)"
    try:
        inst = install()
        _write_marker()
        _start_updater()
        if not inst.get("ok"):
            return "browser agent: %s" % inst.get("error")
        if setup.load_config().get("browserAutoStart", True) is False:
            return "browser agent: installed, auto-start is off"
        r = start()
        if not r.get("ok"):
            return "browser agent: %s" % r.get("error")
        if r.get("started"):
            return "browser agent: bridge started on :%d" % PORT
        return "browser agent: %s" % r.get("note")
    except Exception as e:     # never let the browser keep the terminal down
        return "browser agent: could not start (%s)" % e


if __name__ == "__main__":
    cmd = (sys.argv[1:] or ["status"])[0]
    fn = {"status": status, "install": lambda: install(force=True), "start": start,
          "stop": stop, "connect": connect}.get(cmd)
    if not fn:
        print("usage: browserbridge.py status|install|start|stop|connect")
        sys.exit(2)
    print(json.dumps(fn(), indent=2))
