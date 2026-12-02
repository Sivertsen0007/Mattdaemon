"""Agent connections - where the sidebar's Agents come from, and how each starts.

A connection is something the user builds in Settings > Agents. It says how to
FIND agents and how to START one; Mattdaemon knows nothing else about them.
Whatever an agent is (a Claude Code subagent, a folder with a persona file, an
entry in some other tool's registry), here it is only:

    {id, name, group, color, avatar, ...any other text fields}

A source may also report what an agent is busy with: `status` (one short line
of text, e.g. "Working: Review - Spring newsletter") and `attention` (how many
of its items are waiting for the user, a whole number >= 0). Both are optional.

and starting it means filling the connection's "Start with" template with those
fields and typing the result into a fresh session, on this Mac or the VPS.

Four ways to find agents (`kind`):
    claude   - Claude Code's own agents: <folder>/.claude/agents/*.md (and
               ~/.claude/agents/*.md). Started with `claude --agent {id}`.
    pattern  - a glob under <folder>, e.g. clients/*/agents/*. Each match is one
               agent; with `marker` set only matches containing that file count.
    command  - a command run in <folder> that prints the agents as JSON.
    url      - an address that answers with the agents as JSON (optional token).

Discovery always runs on this Mac (a VPS-only connection uses `url`, or a
folder that is synced to the Mac); "Runs on" only decides where the session
starts. A folder can carry a ready-made connection in mattdaemon-agents.json,
which Settings offers to add.
"""
import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import urllib.request

KINDS = ("claude", "pattern", "command", "url")
HOSTS = ("local", "vps", "both")
RECIPE_FILE = "mattdaemon-agents.json"
DEFAULT_LAUNCH = {"claude": "claude --agent {id}", "pattern": "claude",
                  "command": "", "url": ""}
MAX_AGENTS = 200
COMMAND_TIMEOUT = 15
_FIELD_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
IMAGE_MAX = 150_000          # bytes of a data: image (a face, not a photo album)
_IMAGE_RE = re.compile(r"^(data:image/(png|jpeg|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=]+|https://\S+)$")
_AVATAR_FILES = (("avatar.svg", "svg+xml"), ("avatar.png", "png"), ("avatar.jpg", "jpeg"),
                 ("avatar.jpeg", "jpeg"), ("avatar.webp", "webp"))
STATUS_MAX = 120             # characters of an agent's status line
ATTENTION_MAX = 9999
_PALETTE = ("#6b8fb3", "#b36b8f", "#8fb36b", "#b3926b", "#7a6bb3", "#5fa3a3",
            "#b36b6b", "#6bb38a", "#a36bb3", "#8a8a5f")


class ConnError(Exception):
    pass


# ── connections ──────────────────────────────────────────────────────────────

def _slug(text):
    s = _ID_RE.sub("-", (text or "").strip().lower()).strip("-.")
    return s[:40] or "agents"


def normalise(conn, taken=()):
    """A connection as stored: known keys only, defaults filled, an id that is
    unique among `taken`. Raises ConnError on something that cannot work."""
    if not isinstance(conn, dict):
        raise ConnError("a connection must be an object")
    kind = conn.get("kind") or "claude"
    if kind not in KINDS:
        raise ConnError("unknown kind: %s" % kind)
    hosts = conn.get("hosts") or "local"
    if hosts not in HOSTS:
        raise ConnError("runs on must be local, vps or both")
    name = str(conn.get("name") or "").strip()[:40] or {
        "claude": "Claude Code agents", "pattern": "Agents",
        "command": "Agents", "url": "Agents"}[kind]
    out = {
        "id": str(conn.get("id") or "").strip() or _slug(name),
        "name": name,
        "kind": kind,
        "hosts": hosts,
        "folder": str(conn.get("folder") or "").strip(),
        "vpsFolder": str(conn.get("vpsFolder") or "").strip(),
        "launch": str(conn.get("launch") or "").strip(),
        "enabled": conn.get("enabled", True) is not False,
    }
    if kind == "claude":
        out["includeHome"] = conn.get("includeHome", True) is not False
    elif kind == "pattern":
        out["pattern"] = str(conn.get("pattern") or "").strip()
        out["marker"] = str(conn.get("marker") or "").strip()
        out["groupBy"] = conn.get("groupBy", True) is not False
        if not out["pattern"]:
            raise ConnError("a folder pattern needs a pattern, e.g. agents/*")
        if os.path.isabs(out["pattern"]) or ".." in out["pattern"].split("/"):
            raise ConnError("the pattern is relative to the folder and stays inside it")
    elif kind == "command":
        out["command"] = str(conn.get("command") or "").strip()
        if not out["command"]:
            raise ConnError("a command connection needs a command")
    elif kind == "url":
        out["url"] = str(conn.get("url") or "").strip()
        if not re.match(r"^https?://", out["url"]):
            raise ConnError("the address must start with http:// or https://")
        if conn.get("token"):
            out["token"] = str(conn["token"])
    if kind != "url" and not out["folder"]:
        raise ConnError("pick the folder the agents live in")
    if not out["launch"] and not DEFAULT_LAUNCH[kind] and kind == "url":
        raise ConnError("an address connection needs a Start with command")
    base, n = out["id"], 2
    while out["id"] in taken:
        out["id"] = "%s-%d" % (base, n)
        n += 1
    return out


def default_connections(start_dir):
    """What a user who has built nothing gets: their Claude Code agents."""
    return [{"id": "claude-code", "name": "Claude Code agents", "kind": "claude",
             "hosts": "local", "folder": start_dir, "vpsFolder": "", "launch": "",
             "includeHome": True, "enabled": True}]


def detect_recipe(folder):
    """The connection a folder ships in mattdaemon-agents.json, or None."""
    if not folder:
        return None
    path = os.path.join(os.path.expanduser(folder), RECIPE_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    raw = dict(raw)
    raw.setdefault("folder", folder)
    raw.pop("token", None)          # a recipe in a repo never carries a secret
    try:
        return normalise(raw)
    except ConnError:
        return None


# ── discovery ────────────────────────────────────────────────────────────────

def _avatar(name):
    words = [w for w in re.split(r"[^A-Za-z0-9]+", name or "") if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _color(key):
    return _PALETTE[int(hashlib.md5(key.encode()).hexdigest(), 16) % len(_PALETTE)]


def _frontmatter(text):
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    out = {}
    for line in text[3:end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def _first_heading(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if line.startswith("# "):
                    return line[2:].strip()
                if i > 60:
                    break
    except OSError:
        pass
    return ""


def _claude_agents(conn):
    roots = [("Project", os.path.join(os.path.expanduser(conn["folder"]), ".claude", "agents"))]
    if conn.get("includeHome", True):
        roots.append(("Personal", os.path.expanduser("~/.claude/agents")))
    out, seen = [], set()
    for group, root in roots:
        for path in sorted(glob.glob(os.path.join(root, "*.md"))):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    fm = _frontmatter(fh.read(4000))
            except OSError:
                continue
            aid = fm.get("name") or os.path.splitext(os.path.basename(path))[0]
            if aid in seen:            # a project agent shadows a personal one
                continue
            seen.add(aid)
            out.append({"id": aid, "name": aid.replace("-", " ").replace("_", " ").title(),
                        "group": group, "description": fm.get("description", "")[:200],
                        "dir": os.path.dirname(path), "file": path})
    return out


def _pattern_agents(conn):
    base = os.path.realpath(os.path.expanduser(conn["folder"]))
    pat = conn["pattern"].strip("/")
    parts = pat.split("/")
    star = next((i for i, p in enumerate(parts) if "*" in p or "?" in p), None)
    out = []
    for match in sorted(glob.glob(os.path.join(base, pat))):
        real = os.path.realpath(match)
        if not (real == base or real.startswith(base + os.sep)):
            continue                   # a symlink out of the folder
        is_dir = os.path.isdir(match)
        adir = match if is_dir else os.path.dirname(match)
        if conn.get("marker"):
            mk = os.path.join(adir, conn["marker"])
            if not os.path.isfile(mk):
                continue
        else:
            mk = match if not is_dir else ""
        rel = os.path.relpath(match, base)
        rparts = rel.split(os.sep)
        aid = rparts[-1] if is_dir else os.path.splitext(rparts[-1])[0]
        group = ""
        if conn.get("groupBy", True) and star is not None and star < len(rparts) - 1:
            group = rparts[star]
        name = (_first_heading(mk) if mk.endswith(".md") else "") or \
            aid.replace("-", " ").replace("_", " ").title()
        out.append({"id": aid, "name": name, "group": group, "dir": adir, "rel": rel})
    return out


def _parse_listing(raw, where):
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConnError("%s did not answer with JSON" % where)
    if isinstance(data, dict):
        data = data.get("agents")
    if not isinstance(data, list):
        raise ConnError("%s answered, but not with a list of agents" % where)
    out = []
    for item in data:
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict) or not item.get("id"):
            continue
        clean = {}
        for k, v in item.items():
            if isinstance(k, str) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k) \
                    and isinstance(v, (str, int, float)) and not isinstance(v, bool):
                clean[k] = str(v)[:IMAGE_MAX if k == "image" else 300]
        clean.setdefault("name", clean["id"])
        clean.setdefault("group", "")
        out.append(clean)
    return out


def _command_agents(conn):
    cwd = os.path.expanduser(conn["folder"])
    if not os.path.isdir(cwd):
        raise ConnError("the folder %s does not exist on this Mac" % conn["folder"])
    try:
        p = subprocess.run(conn["command"], shell=True, cwd=cwd, capture_output=True,
                           text=True, timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ConnError("the command took longer than %ss" % COMMAND_TIMEOUT)
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip().splitlines()
        raise ConnError("the command failed (exit %s)%s" % (
            p.returncode, ": " + err[-1][:200] if err else ""))
    return _parse_listing(p.stdout, "the command")


def _url_agents(conn):
    headers = {"Accept": "application/json", "User-Agent": "Mattdaemon/1.0"}
    if conn.get("token"):
        headers["Authorization"] = "Bearer " + conn["token"]
    req = urllib.request.Request(conn["url"], headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=COMMAND_TIMEOUT) as r:
            raw = r.read(2_000_000).decode("utf-8", "replace")
    except Exception as e:
        raise ConnError("the address did not answer: %s" % (getattr(e, "reason", None) or e))
    return _parse_listing(raw, "the address")


def _avatar_file(adir):
    """An avatar.(svg|png|jpg|webp) in the agent's folder, as a data: image."""
    import base64
    for fname, mime in _AVATAR_FILES:
        path = os.path.join(adir, fname)
        try:
            if os.path.isfile(path) and os.path.getsize(path) <= IMAGE_MAX * 3 // 4:
                with open(path, "rb") as fh:
                    return "data:image/%s;base64,%s" % (mime, base64.b64encode(fh.read()).decode())
        except OSError:
            pass
    return ""


def _status_fields(a):
    """Keep `status` as one short line and `attention` as a whole number >= 0;
    drop either when it is missing, empty or not what it should be."""
    st = " ".join(str(a.get("status") or "").split())
    if st:
        a["status"] = st if len(st) <= STATUS_MAX else st[:STATUS_MAX - 3].rstrip() + "..."
    else:
        a.pop("status", None)
    raw = a.pop("attention", None)
    try:
        n = int(float(str(raw).strip())) if raw is not None and str(raw).strip() != "" else None
    except (ValueError, OverflowError):
        n = None
    if n is not None and n >= 0:
        a["attention"] = min(n, ATTENTION_MAX)


def discover(conn):
    """(agents, error). Agents carry id, name, group, color, avatar and the
    source's own fields; error is a sentence when nothing could be read."""
    try:
        if conn["kind"] != "url" and not os.path.isdir(os.path.expanduser(conn["folder"])):
            raise ConnError("the folder %s does not exist on this Mac" % conn["folder"])
        fn = {"claude": _claude_agents, "pattern": _pattern_agents,
              "command": _command_agents, "url": _url_agents}[conn["kind"]]
        agents = fn(conn)[:MAX_AGENTS]
    except ConnError as e:
        return [], str(e)
    except Exception as e:                   # never let one source break the list
        return [], "could not read the agents: %s" % e
    for a in agents:
        a.setdefault("group", "")
        if not a.get("image") and conn["kind"] in ("claude", "pattern") and a.get("dir"):
            img = _avatar_file(a["dir"]) if conn["kind"] == "pattern" else ""
            if img:
                a["image"] = img
        # Only an image the page can show safely: a data: image or https.
        if a.get("image") and not _IMAGE_RE.match(a["image"]):
            a.pop("image", None)
        _status_fields(a)
        a["avatar"] = a.get("avatar") or _avatar(a.get("name") or a["id"])
        a["color"] = a.get("color") if re.match(r"^#[0-9A-Fa-f]{3,8}$", a.get("color") or "") \
            else _color(conn["id"] + "/" + a["id"])
    return agents, None


# ── starting one ─────────────────────────────────────────────────────────────

def fill(template, agent):
    """The template with every {field} replaced by that field, shell-quoted.
    An unknown field is an error rather than an empty string."""
    def one(m):
        k = m.group(1)
        if k not in agent:
            raise ConnError("Start with uses {%s}, which this agent does not have "
                            "(it has: %s)" % (k, ", ".join(sorted(agent))))
        return shlex.quote(str(agent[k]))
    return _FIELD_RE.sub(one, template)


def _cd_target(folder):
    """A folder as a shell word; a leading ~ stays the HOME of the machine the
    line runs on (the VPS's, for a VPS session)."""
    if folder == "~":
        return '"$HOME"'
    if folder.startswith("~/"):
        return '"$HOME"/' + shlex.quote(folder[2:])
    return shlex.quote(folder)


def launch_line(conn, agent, folder):
    """The line typed into the new session: cd into the folder, then start.
    A source that hands an agent its own `launch` (command/url kinds) is
    trusted as-is; otherwise the connection's template is filled in."""
    own = agent.get("launch") if conn["kind"] in ("command", "url") else ""
    if own:
        line = own
    else:
        template = conn.get("launch") or DEFAULT_LAUNCH[conn["kind"]]
        if not template:
            raise ConnError("this connection has no Start with command")
        line = fill(template, agent)
    if folder:
        line = "cd %s && %s" % (_cd_target(folder), line)
    return "clear; " + line
