#!/usr/bin/env python3
"""The browser agent inside Mattdaemon: install, bridge, MCP, agent wiring.

Real node, the real bridge on a scratch port, a scratch data folder and a
scratch HOME (the real Application Support, ~/.codex and ~/.claude.json are
never touched). It proves:

  install copies the shipped code into the data folder, keeps the user's data
  (out/, skills/, tunnel/config.json) and copies nothing when nothing changed,
  start runs the bridge and stop stops it; a bridge Mattdaemon did not start
  is reported, never killed,
  the installed MCP server answers tools/list and reaches that bridge,
  the policy verbs stay the human's through MCP,
  agents_state sees which agents point at this copy.

Run: python3 test_browserbridge.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
testenv.isolate("browserbridge")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="mts-browser-"))
REAL_HOME = os.environ["HOME"]


def free_port():
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
        if p not in (8777, 8778, 8788):
            return p


PORT = free_port()
os.environ["BA_PORT"] = str(PORT)
os.environ["BA_NO_NOTIFY"] = "1"
os.environ["MTS_BROWSER_DIR"] = os.path.join(TMP, "data")
os.environ["MTS_CONFIG"] = os.path.join(TMP, "cfg", "mts-config.json")

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def mcp(lines, wait=4):
    import browserbridge as bb
    p = subprocess.run([bb.node_binary(), bb.mcp_script()],
                       input="\n".join(json.dumps(x) for x in lines) + "\n",
                       capture_output=True, text=True, timeout=30,
                       env=dict(os.environ, BA_URL="ws://127.0.0.1:%d" % PORT))
    out = {}
    for ln in p.stdout.splitlines():
        try:
            d = json.loads(ln)
            out[d.get("id")] = d
        except ValueError:
            pass
    return out


def main():
    import browserbridge as bb
    if not bb.node_binary():
        print("node is not installed - skipping")
        return 0
    if not os.path.isfile(os.path.join(bb.source_dir(), "node_modules", "ws", "package.json")):
        print("browser/node_modules is missing (run: cd browser && npm ci) - skipping")
        return 0
    os.environ["HOME"] = TMP
    try:
        print("INSTALL")
        r = bb.install()
        d = bb.data_dir()
        check(r.get("ok") and r.get("changed"), "the first install copies the code")
        check(os.path.isfile(os.path.join(d, "host", "mcp.mjs"))
              and os.path.isfile(os.path.join(d, "extension", "manifest.json"))
              and os.path.isfile(os.path.join(d, "node_modules", "ws", "package.json")),
              "bridge, MCP server, extension and ws are all there")
        check(not os.path.exists(os.path.join(d, "test")), "tests are not installed")
        os.makedirs(os.path.join(d, "skills"), exist_ok=True)
        with open(os.path.join(d, "skills", "mine.json"), "w") as f:
            f.write("{}")
        # The public tree ships no tunnel/ (it is private): a user's key still
        # lives there, so the test makes the folder as the user would.
        os.makedirs(os.path.join(d, "tunnel"), exist_ok=True)
        with open(os.path.join(d, "tunnel", "config.json"), "w") as f:
            f.write('{"key":"secret"}')
        check(bb.install().get("changed") is False, "an unchanged app copies nothing")
        r = bb.install(force=True)
        check(r.get("changed") and os.path.isfile(os.path.join(d, "skills", "mine.json"))
              and os.path.isfile(os.path.join(d, "tunnel", "config.json")),
              "a reinstall replaces code but keeps skills and the tunnel key")

        print("\nBRIDGE")
        check(not bb.status(browsers=False)["running"], "nothing runs before start")
        r = bb.start()
        check(r.get("ok") and r.get("started"), "start runs the bridge (%s)" % r)
        st = bb.status()
        check(st["running"] and st["managed"], "status: running, started by Mattdaemon")
        check(st["browsers"] == [], "no browser is connected in the test")
        r2 = bb.start()
        check(r2.get("ok") and not r2.get("started"), "a second start leaves the running one alone")

        print("\nMCP SERVER (INSTALLED COPY)")
        out = mcp([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "browser_browsers", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "browser_where", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "browser_cli", "arguments": {"args": ["resume"]}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "browser_cli", "arguments": {"args": ["policy", "mode=autopilot"]}}},
        ])
        names = [t["name"] for t in out.get(2, {}).get("result", {}).get("tools", [])]
        check(out.get(1, {}).get("result", {}).get("serverInfo", {}).get("name") == "mattdaemon-browser",
              "it introduces itself as mattdaemon-browser")
        check(len(names) >= 30 and "browser_navigate" in names and "browser_screenshot" in names,
              "it lists the browser tools (%d)" % len(names))
        txt = lambda i: out.get(i, {}).get("result", {}).get("content", [{}])[0].get("text", "")
        check('"ok": true' in txt(3), "browser_browsers reaches the bridge it was started with")
        check("no_extension_connected" in txt(4), "browser_where says plainly that no browser is connected")
        check("human" in txt(5) and "human" in txt(6), "resume and policy are refused: they are the human's")

        print("\nSELF-UPDATE OF THE EXTENSION")
        marker = os.path.join(bb.extension_dir(), "mattdaemon-install.json")
        check(json.load(open(marker)).get("dir") == bb.extension_dir(),
              "the managed copy carries its own folder in mattdaemon-install.json")
        shipped = bb.shipped_version()
        # A fake extension on the real bridge: one from OUR folder at an old
        # version, one old copy from elsewhere. Each logs the commands it gets.
        fake = os.path.join(TMP, "fake-ext.mjs")
        with open(fake, "w") as f:
            f.write("""
import { WebSocket } from "%s";
import { appendFileSync } from "node:fs";
const [, , name, install, version, log] = process.argv;
const ws = new WebSocket("ws://127.0.0.1:%d");
ws.on("open", () => ws.send(JSON.stringify({ type: "hello", role: "extension", version, install,
  instanceId: name, brand: name, label: name })));
ws.on("message", (raw) => {
  const c = JSON.parse(raw.toString());
  if (c.type === "ping") return ws.send(JSON.stringify({ type: "pong", id: c.id }));
  appendFileSync(log, name + " " + (c.type || c.command?.type) + "\\n");
  ws.send(JSON.stringify({ ok: true, type: "result", id: c.id }));
});
""" % (os.path.join(d, "node_modules", "ws", "wrapper.mjs"), PORT))
        log = os.path.join(TMP, "ext.log")
        procs = [subprocess.Popen([bb.node_binary(), fake, "ours", bb.extension_dir(), "0.1.0", log]),
                 subprocess.Popen([bb.node_binary(), fake, "oldcopy", "", "0.1.0", log])]
        try:
            for _ in range(40):
                if len(bb.status()["browsers"]) == 2:
                    break
                time.sleep(0.15)
            st = bb.status()
            by = {b["id"]: b for b in st["browsers"]}
            check(by.get("ours", {}).get("fromHere") and not by.get("oldcopy", {}).get("fromHere"),
                  "status tells our copy from an old copy loaded elsewhere")
            check(st["ready"] and not st["oldCopy"], "ready: a browser runs our copy")
            done = bb.update_extensions()
            time.sleep(0.5)
            got = open(log).read() if os.path.exists(log) else ""
            check(len(done) == 1 and done[0]["to"] == shipped and done[0]["ok"],
                  "the outdated managed copy is reloaded (%s)" % done)
            check("ours reload_extension" in got and "oldcopy reload_extension" not in got,
                  "only our copy gets reload_extension, never the old one (%r)" % got)
            check(bb.update_extensions() == [], "and only once per version")
        finally:
            for p_ in procs:
                p_.terminate()
                p_.wait(5)
        time.sleep(0.5)
        st = bb.status()
        check(not st["ready"], "with no browser connected it is not ready")

        print("\nAGENT WIRING")
        os.makedirs(os.path.join(TMP, ".codex"))
        with open(os.path.join(TMP, ".codex", "config.toml"), "w") as f:
            f.write('[mcp_servers.mattdaemon-browser]\ncommand = "node"\nargs = ["/old/place/mcp.mjs"]\n')
        a = {x["agent"]: x for x in bb.agents_state()}
        check(a["codex"]["stale"] and not a["codex"]["connected"], "Codex pointing at an old copy is shown as stale")
        with open(os.path.join(TMP, ".codex", "config.toml"), "w") as f:
            f.write('[mcp_servers.mattdaemon-browser]\ncommand = "node"\nargs = ["%s"]\n' % bb.mcp_script())
        with open(os.path.join(TMP, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"mattdaemon-browser": {"command": "node", "args": [bb.mcp_script()]}}}, f)
        a = {x["agent"]: x for x in bb.agents_state()}
        check(a["codex"]["connected"] and a["claude"]["connected"], "Codex and Claude pointing here are connected")

        print("\nSTOP")
        r = bb.stop()
        check(r.get("ok") and r.get("stopped") and not bb.port_open(), "stop stops the bridge it started")
        # A bridge Mattdaemon did not start: never killed.
        p = subprocess.Popen([bb.node_binary(), os.path.join(d, "host", "bridge.mjs")], cwd=d,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if bb.port_open():
                break
            time.sleep(0.15)
        st = bb.status(browsers=False)
        check(st["running"] and not st["managed"], "a bridge started elsewhere shows as not ours")
        r = bb.stop()
        check(not r.get("ok") and bb.port_open(), "and stop refuses to touch it")
        p.terminate()
        p.wait(5)
    finally:
        try:
            bb.stop()
        except Exception:
            pass
        os.environ["HOME"] = REAL_HOME
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\nAll {passed} checks passed." if not failed
          else f"\n{failed} of {passed + failed} checks FAILED.")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
