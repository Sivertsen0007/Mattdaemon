"""Agent connections: discovery, templates and refusals. python3 test_agentconn.py"""
import json
import os
import tempfile

import agentconn as ac

fails = 0


def check(ok, what):
    global fails
    print(("ok   " if ok else "FAIL ") + what)
    fails += 0 if ok else 1


t = tempfile.mkdtemp()
os.makedirs(t + "/.claude/agents")
with open(t + "/.claude/agents/code-reviewer.md", "w") as f:
    f.write("---\nname: code-reviewer\ndescription: reviews code\n---\nbody")
for c in ("acme", "beta"):
    for a in ("seo", "ads"):
        os.makedirs("%s/clients/%s/agents/%s" % (t, c, a))
        with open("%s/clients/%s/agents/%s/AGENT.md" % (t, c, a), "w") as f:
            f.write("# %s for %s\n" % (a.upper(), c))
os.makedirs(t + "/clients/acme/agents/nomarker")

c = ac.normalise({"kind": "claude", "folder": t, "includeHome": False})
ags, err = ac.discover(c)
check(err is None and [a["id"] for a in ags] == ["code-reviewer"], "claude: finds .claude/agents")
check(ac.launch_line(c, ags[0], "").endswith("claude --agent code-reviewer"), "claude: default start")

c = ac.normalise({"kind": "pattern", "folder": t, "pattern": "clients/*/agents/*",
                  "marker": "AGENT.md", "launch": "claude --append-system-prompt-file {rel}/AGENT.md"})
ags, err = ac.discover(c)
check(err is None and len(ags) == 4, "pattern: marker filters, 4 agents")
check({a["group"] for a in ags} == {"acme", "beta"}, "pattern: grouped by the first *")
check(ags[0]["name"] == "ADS for acme", "pattern: name from the first heading")
check("clients/acme/agents/ads/AGENT.md" in ac.launch_line(c, ags[0], ""), "pattern: {rel}")
check(ac.launch_line(c, ags[0], "~/x y").startswith("clear; cd \"$HOME\"/'x y' && "),
      "cd keeps ~ for the remote machine and quotes")

cmd = "echo '%s'" % json.dumps([{"id": "a1", "name": "One", "client": "ml; rm -rf /"}])
c = ac.normalise({"kind": "command", "folder": t, "command": cmd, "launch": "run {id} {client}"})
ags, err = ac.discover(c)
check(err is None and ags[0]["client"] == "ml; rm -rf /", "command: extra fields kept")
check(ac.launch_line(c, ags[0], "").endswith("run a1 'ml; rm -rf /'"), "fields are shell-quoted")
check(ac.discover(ac.normalise({"kind": "command", "folder": t, "command": "exit 3"}))[1]
      .startswith("the command failed"), "command: failure is a sentence")

try:
    ac.fill("go {nope}", {"id": "a"})
    check(False, "unknown field refused")
except ac.ConnError:
    check(True, "unknown field refused")
for bad in ({"kind": "pattern", "folder": t, "pattern": "../*"}, {"kind": "zzz"},
            {"kind": "url", "url": "ftp://x"}, {"kind": "claude", "folder": ""}):
    try:
        ac.normalise(bad)
        check(False, "refused: %s" % bad)
    except ac.ConnError:
        check(True, "refused: %s" % bad)

with open(t + "/" + ac.RECIPE_FILE, "w") as f:
    json.dump({"name": "Team", "kind": "pattern", "pattern": "clients/*/agents/*", "token": "x"}, f)
r = ac.detect_recipe(t)
check(r and r["folder"] == t and "token" not in r, "recipe: found, folder filled, no token")
check(ac.normalise({"name": "Claude Code agents", "folder": t}, taken={"claude-code-agents"})["id"]
      == "claude-code-agents-2", "ids stay unique")

with open(t + "/clients/acme/agents/seo/avatar.svg", "w") as f:
    f.write('<svg xmlns="http://www.w3.org/2000/svg"/>')
c = ac.normalise({"kind": "pattern", "folder": t, "pattern": "clients/*/agents/*", "marker": "AGENT.md"})
ags = {a["group"] + "/" + a["id"]: a for a in ac.discover(c)[0]}
check(ags["acme/seo"].get("image", "").startswith("data:image/svg+xml;base64,"), "pattern: avatar.svg becomes the face")
check(not ags["acme/ads"].get("image"), "pattern: no avatar file, no image")
cmd = "echo '%s'" % json.dumps([{"id": "a", "image": "javascript:alert(1)"},
                                {"id": "b", "image": "data:image/png;base64,AAAA"},
                                {"id": "c", "image": "http://insecure.example/x.png"}])
ags = {a["id"]: a for a in ac.discover(ac.normalise({"kind": "command", "folder": t, "command": cmd}))[0]}
check(not ags["a"].get("image") and ags["b"].get("image") and not ags["c"].get("image"),
      "only data: images and https are kept")

long = "Working: Review - " + "x" * 400
cmd = "printf '%%s' '%s'" % json.dumps({"agents": [
    {"id": "a", "status": "  2 need you -\n QA: Spring  ", "attention": 2},
    {"id": "b", "status": long, "attention": "3"},
    {"id": "c", "status": "", "attention": -1},
    {"id": "d", "attention": "lots"},
    {"id": "e", "attention": 4.7},
    {"id": "f", "attention": True},
    {"id": "g"}]})
ags = {a["id"]: a for a in ac.discover(ac.normalise({"kind": "command", "folder": t, "command": cmd}))[0]}
check(ags["a"]["status"] == "2 need you - QA: Spring" and ags["a"]["attention"] == 2,
      "status: one line, attention kept as a number")
check(ags["b"]["attention"] == 3, "attention: text number becomes an int")
check(len(ags["b"]["status"]) == ac.STATUS_MAX and ags["b"]["status"].endswith("..."),
      "status: a long line is cut to STATUS_MAX")
check("status" not in ags["c"] and "attention" not in ags["c"], "empty status and negative attention dropped")
check("attention" not in ags["d"], "garbage attention dropped")
check(ags["e"]["attention"] == 4, "fractional attention rounds down")
check("attention" not in ags["f"] and "attention" not in ags["g"] and "status" not in ags["g"],
      "a bool or missing attention is absent")
c = ac.normalise({"kind": "pattern", "folder": t, "pattern": "clients/*/agents/*", "marker": "AGENT.md"})
check(all("status" not in a and "attention" not in a for a in ac.discover(c)[0]),
      "pattern agents carry no status/attention")

print("\n%s" % ("ALL OK" if not fails else "%d FAILED" % fails))
raise SystemExit(1 if fails else 0)
