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

A connection may also carry a "collab" block, for agent collaboration (agents
of one connection talking in rooms they open themselves, see collabrooms.py). Mattdaemon only runs the
commands it names; what a room is lives entirely in the user's own tool:

    statusCommand  prints every open room as JSON (see parse_status)
    openCommand    no longer used: agents open their own rooms (still accepted)
    closeCommand   closes one                                    (optional)
    readCommand    prints a room's thread as JSON lines          (optional)
    roomFile       or: where the thread file is, e.g. /srv/rooms/{room}.jsonl
    roomFileHost   "local" or "vps": which machine roomFile is on

Commands take no placeholders. The values (agents, client, goal, card; room,
summary) go to the command's stdin as one JSON object, so nothing typed in
Mattdaemon is ever part of a command line, here or on the far side of ssh.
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
_IMAGE_RE = re.compile(r"^(data:image/(png|jpeg|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=]+|https://\S+)\Z")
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
    if conn.get("collab"):
        out["collab"] = normalise_collab(conn["collab"], hosts)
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
            if isinstance(k, str) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\Z", k) \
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
        a["color"] = a.get("color") if re.match(r"^#[0-9A-Fa-f]{3,8}\Z", a.get("color") or "") \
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


# ── working together (collab rooms) ─────────────────────────────────────────

COLLAB_COMMANDS = ("statusCommand", "openCommand", "closeCommand", "readCommand")
COLLAB_MAX = 2000              # characters of one command
STDIN_MAX = 64 * 1024          # bytes of the JSON a command gets on stdin
# \Z, never $: "$" also matches before a trailing newline, so "abcdef\n" passed.
ROOM_RE = re.compile(r"^[a-z0-9-]{6,40}\Z")
# Anything that looks like a template placeholder, {name} or {name:mod}. A
# shell's own ${NAME} is not one.
_PLACEHOLDER_RE = re.compile(r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]*)(?::[A-Za-z]+)?\}")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*\Z")
VALUE_MAX = {"goal": 500, "summary": 4000, "card": 120, "client": 120, "agent": 80, "room": 40}
# What each command is given on stdin (it is never put into the command line).
STDIN_FIELDS = {"openCommand": ("agents", "client", "goal", "card"),
                "closeCommand": ("room", "summary"),
                "readCommand": ("room",)}


def normalise_collab(raw, hosts="local"):
    """A connection's "collab" block as stored. Raises ConnError when it
    could not work: not an object, an unknown key, a missing status or open
    command, a line break, or a {placeholder} in a command. Values never go
    into a command line; each command gets them as JSON on its stdin."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ConnError("Agent collaboration must be JSON, e.g. {\"statusCommand\": \"...\"}")
    if not isinstance(raw, dict):
        raise ConnError("Agent collaboration must be an object")
    known = set(COLLAB_COMMANDS) | {"roomFile", "roomFileHost"}
    extra = sorted(k for k in raw if k not in known)
    if extra:
        raise ConnError("Agent collaboration has an unknown key: %s (known: %s)"
                        % (", ".join(extra), ", ".join(sorted(known))))
    out = {}
    for key in COLLAB_COMMANDS:
        val = raw.get(key)
        if val is None or str(val).strip() == "":
            continue
        if not isinstance(val, str):
            raise ConnError("Agent collaboration: %s must be text" % key)
        val = val.strip()
        if "\n" in val or "\r" in val or len(val) > COLLAB_MAX:
            raise ConnError("Agent collaboration: %s must be one line of at most %d characters"
                            % (key, COLLAB_MAX))
        m = _PLACEHOLDER_RE.search(val)
        if m:
            fields = STDIN_FIELDS.get(key)
            raise ConnError(
                "Agent collaboration: %s has a placeholder (%s). Commands take no placeholders: "
                "%s, so nothing typed in Mattdaemon is ever part of a command line. "
                "Remove it and have the command read stdin (e.g. collab.py open --stdin-json)"
                % (key, m.group(0),
                   "Mattdaemon writes %s to the command's stdin as one JSON object"
                   % ", ".join(fields) if fields else "this command is given nothing"))
        out[key] = val
    # Agents open their own rooms now: only the status command is needed. An
    # openCommand from an older block is still accepted (and unused).
    if "statusCommand" not in out:
        raise ConnError("Agent collaboration needs a statusCommand")
    rf = str(raw.get("roomFile") or "").strip()
    if rf:
        if "{room}" not in rf:
            raise ConnError("Agent collaboration: roomFile must contain {room}")
        if not (rf.startswith("/") or rf.startswith("~/")) or ".." in rf.split("/"):
            raise ConnError("Agent collaboration: roomFile must be an absolute path (or ~/...)")
        if any(m.group(0) != "{room}" for m in _PLACEHOLDER_RE.finditer(rf)):
            raise ConnError("Agent collaboration: roomFile can only use {room}")
        out["roomFile"] = rf
        host = raw.get("roomFileHost") or ("vps" if hosts in ("vps", "both") else "local")
        if host not in ("local", "vps"):
            raise ConnError("Agent collaboration: roomFileHost must be local or vps")
        out["roomFileHost"] = host
    return out


def clean_value(name, value):
    """A value as it goes to a command: text on one line, no control
    characters, cut to its length limit."""
    text = "" if value is None else str(value)
    text = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in text)
    text = " ".join(text.split())
    return text[:VALUE_MAX.get(name, 500)]


def stdin_json(key, values):
    """The bytes a collab command gets on stdin: its fields (STDIN_FIELDS) as
    one JSON object, UTF-8, one line. `agents` is a list of ids. Raises
    ConnError when a field is missing or the whole is over STDIN_MAX."""
    obj = {}
    for f in STDIN_FIELDS.get(key, ()):
        if f not in values:
            raise ConnError("%s needs %s" % (key, f))
        if f == "agents":
            obj[f] = [clean_value("agent", a) for a in values[f]]
        else:
            obj[f] = clean_value(f, values[f])
    data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > STDIN_MAX:
        raise ConnError("the values for %s are over %d KB" % (key, STDIN_MAX // 1024))
    return data


def room_file(collab, room):
    """The thread file of `room`, or None when the block names none."""
    if not collab.get("roomFile") or not ROOM_RE.match(room or ""):
        return None
    return collab["roomFile"].replace("{room}", room)


def parse_room_answer(raw):
    """The room id an openCommand printed: {"room": "<id>"} on some line, the
    last one wins. ConnError when there is none or it is not a room id."""
    room = None
    for line in (raw or "").splitlines()[::-1]:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("room"):
            room = str(data["room"])
            break
    if room is None:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("room"):
                room = str(data["room"])
        except ValueError:
            pass
    if room is None:
        raise ConnError("the open command did not print {\"room\": \"<id>\"}")
    if not ROOM_RE.match(room):
        raise ConnError("the open command printed a room id that is not one: %r" % room[:60])
    return room


def _int(v, default=0):
    try:
        if isinstance(v, bool):
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


# What a member's "session" may look like: a Mattdaemon sid (vps:<id> or a
# bare id) or "tmux:<session name>". Anything else is treated as not given.
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._@/+-]{0,119}\Z")   # the room tool's rule


def _where(v):
    return v if v in ("mac", "box") else None


def parse_status(raw):
    """The rooms a statusCommand printed, cleaned: ids that are room ids,
    members with a whole unread count, asks with a brief. Raises ConnError
    when it is not JSON with a list of rooms."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConnError("the status command did not answer with JSON")
    rooms = data.get("rooms") if isinstance(data, dict) else None
    if not isinstance(rooms, list):
        raise ConnError("the status command answered, but not with {\"rooms\": [...]}")
    out = []
    for r in rooms[:50]:
        if not isinstance(r, dict) or not ROOM_RE.match(str(r.get("id") or "")):
            continue
        members = []
        for m in (r.get("members") or [])[:20] if isinstance(r.get("members"), list) else []:
            # An invited member that has not joined yet has where null: its
            # machine is not known until it joins.
            if isinstance(m, dict) and m.get("agent") and (
                    _where(m.get("where")) or (m.get("where") is None and m.get("invited") is True)):
                # session and invited are newer: a room tool that does not send
                # them reads as "no session known" and "joined".
                sess = m.get("session")
                sess = sess if isinstance(sess, str) and sess.strip() else None
                if sess is not None and not _SESSION_RE.match(sess):
                    sess = None
                members.append({"agent": str(m["agent"])[:80], "where": _where(m.get("where")),
                                "unread": max(0, _int(m.get("unread"))),
                                "session": sess, "invited": m.get("invited") is True})
        asks = []
        for a in (r.get("asks") or [])[:20] if isinstance(r.get("asks"), list) else []:
            if isinstance(a, dict) and a.get("agent") and _where(a.get("on")) \
                    and _int(a.get("n"), -1) >= 0:
                asks.append({"n": _int(a["n"]), "from": str(a.get("from") or "")[:120],
                             "agent": str(a["agent"])[:80], "on": a["on"],
                             "brief": str(a.get("brief") or "")[:64000],
                             "at": a.get("at") if isinstance(a.get("at"), (int, float)) else None})
        out.append({"id": r["id"], "client": str(r.get("client") or "")[:120],
                    "goal": str(r.get("goal") or "")[:500],
                    "card": str(r.get("card") or "")[:120] if r.get("card") else "",
                    "status": "closed" if r.get("status") == "closed" else "open",
                    "opened_by": str(r.get("opened_by") or "")[:120],
                    "members": members, "asks": asks,
                    "last_n": max(0, _int(r.get("last_n")))})
    return out


THREAD_KINDS = ("say", "join", "leave", "invite", "ask-partner", "close")
THREAD_MAX = 500               # messages kept for the room pane


def parse_thread(raw):
    """A room's .jsonl as a list of messages, oldest first. Lines that are not
    a message are skipped, never fatal (a line half written is the newest)."""
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if not isinstance(m, dict) or _int(m.get("n"), -1) < 1:
            continue
        msg = {"n": _int(m["n"]), "at": m.get("at") if isinstance(m.get("at"), (int, float)) else None,
               "from": str(m.get("from") or "")[:120],
               "kind": m.get("kind") if m.get("kind") in THREAD_KINDS else "say",
               "text": str(m.get("text") or "")[:20000]}
        ask = m.get("ask")
        if msg["kind"] == "ask-partner" and isinstance(ask, dict) and _where(ask.get("on")):
            msg["ask"] = {"agent": str(ask.get("agent") or "")[:80], "on": ask["on"],
                          "brief": str(ask.get("brief") or "")[:64000]}
        out.append(msg)
    out.sort(key=lambda x: x["n"])
    return out[-THREAD_MAX:]


def with_env(line, env):
    """A launch line (from launch_line) with `export K=V ...;` put in front of
    the start, after the clear, so every command it runs sees them. Names
    must be shell names; values are shell-quoted."""
    if not env:
        return line
    parts = []
    for k in sorted(env):
        if not _ENV_NAME_RE.match(k):
            raise ConnError("not an environment variable name: %r" % k)
        parts.append("%s=%s" % (k, shlex.quote(str(env[k]))))
    head = "clear; "
    rest = line[len(head):] if line.startswith(head) else line
    return head + "export " + " ".join(parts) + "; " + rest
