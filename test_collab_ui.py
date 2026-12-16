#!/usr/bin/env python3
"""Agent collaboration in a real browser, against a real engine and a real box.

The engine runs in this process on 127.0.0.1:8876 with its own tmux socket and
config; its box is the box server run locally (box/tests/box_serve.py, :8877,
its own tmux socket too); the page is headless Chromium (debugging port 9376).
The room tool is a small script over files in a temp folder whose status JSON
carries each member's session and invited fields, the way an agent's own room
tool reports a room it opened. A fake agent stands in for Claude at its prompt
(an input box with a dim hint, a draft file, and a log of what Enter
submitted). It proves:

  the app has no way to open a room any more (no Work together item, dialog,
    room pane or open route),
  agents started from their rows carry MATTDAEMON_SESSION=<their sid>,
  agent rows say "talking with <Agent> (box|Mac)" while they are in a room,
  a box member is nudged while its pane is NOT on screen: the page keeps a
    hidden pane for it, exactly the line naming the sender is submitted, and
    the pane goes afterwards; a draft in the box's input box holds the nudge
    back and is never submitted; on a slow box (the line shows 2.5 s late)
    the page waits for the whole line before the Enter,
  a Mac member is nudged through the tmux:<name> its room tool recorded,
  an invited member (machine not known yet) with news and no session is a
    notice "<From> wrote to <Agent>" with a pick of where to open it; Open
    starts it there in the room, and the notice does not come back,
  the "talking with" line opens a read-only popover with the thread
    (sender, time, text as text, never HTML), and Close conversation runs the
    close command with the one-line summary,
  and the page raised no errors on the way.

Run: python3 test_collab_ui.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
SOCKET = testenv.isolate("collabui")


def _chromium():
    """Playwright's own Chromium (not imported from another test: importing
    one would point this process at that test's tmux socket)."""
    import glob
    pats = (os.path.expanduser("~/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                               "chrome-headless-shell-mac-*/chrome-headless-shell"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/"
                               "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"))
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return ""


ENGINE_PORT = int(os.environ.get("MTS_COLLAB_PORT", "8876"))
CDP_PORT = int(os.environ.get("MTS_COLLAB_CDP", "9376"))
BOX_PORT = int(os.environ.get("MTS_COLLAB_BOX", "8877"))
# The nudge names the latest sender and how to answer it.
FROM_ALPHA = ("Mattdaemon: alpha wrote to you - read it with collab.py read "
              "and answer with collab.py say alpha '...'")
FROM_BETA = FROM_ALPHA.replace("alpha", "beta")
ROOM = "c-ui-room-1"
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ " + label)
    else:
        failed += 1
        print("  ✗ " + label)


def call(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", ENGINE_PORT, timeout=30)
    hdr = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, json.dumps(body) if body is not None else None, hdr)
    r = conn.getresponse()
    raw = r.read()
    try:
        return r.status, json.loads(raw or b"null")
    except ValueError:
        return r.status, None


def write(p, data, mode=0o644):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as f:
        f.write(data)
    os.chmod(p + ".tmp", mode)
    os.replace(p + ".tmp", p)


def read(p):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return None


def wait_for(fn, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.25)
    return fn()


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed")
        return 0
    work = os.path.realpath(tempfile.mkdtemp(prefix="mts-collabui-"))
    term, tool, out, binp = (os.path.join(work, d) for d in ("term", "tool", "out", "bin"))
    for d in (term, tool, out, binp):
        os.makedirs(d)
    rooms = os.path.join(tool, "rooms")
    os.makedirs(rooms)
    # The agent: where it started (room, session), then a stand-in for Claude at
    # its prompt. out/typed-<id> is the operator's draft in its input box; with
    # none, the box shows a dim hint with the cursor (inverse) on its first
    # letter. Enter submits the box to out/<id>.sent.
    write(os.path.join(binp, "fakeagent"),
          '#!/bin/sh\nprintf "id=%%s room=%%s session=%%s\\n" "$1" "$MATTDAEMON_ROOM" "$MATTDAEMON_SESSION"'
          ' > %s/"$1".tmp; mv %s/"$1".tmp %s/"$1".out\nexec %s %s/fakeclaude.py "$1"\n'
          % (out, out, out, sys.executable, binp), 0o755)
    write(os.path.join(binp, "fakeclaude.py"), r"""import os, select, sys, time, tty
aid, out = sys.argv[1], %r
fd = sys.stdin.fileno()
tty.setraw(fd)
buf = ""
late = []
def typed():
    try:
        return open(os.path.join(out, "typed-" + aid)).read()
    except OSError:
        return ""
while True:
    t = typed()
    if t == "ONECHAR" and not buf:          # one typed letter, the cursor on it, no dim hint
        shown = "\x1b[7my\x1b[27m"
    else:
        shown = t + buf if t or buf else "\x1b[7mT\x1b[0;2mry fix the tests\x1b[0m"
    rule = "─" * 40
    sys.stdout.write("\x1b[H\x1b[2J⏺ ready\r\n\r\n" + rule + "\r\n❯ " + shown + "\r\n"
                     + rule + "\r\n  ? for shortcuts\r\n")
    sys.stdout.flush()
    data = ""
    if select.select([fd], [], [], 0.3)[0]:
        got = os.read(fd, 4096).decode("utf-8", "replace")
        with open(os.path.join(out, aid + ".keys"), "a") as f:     # every key that reached it
            f.write(got)
        # out/slow-<id>: a box far away - what is typed shows (and acts) 2.5 s late.
        late.append((time.time() + (2.5 if os.path.exists(os.path.join(out, "slow-" + aid)) else 0), got))
    while late and late[0][0] <= time.time():
        data += late.pop(0)[1]
    if data:
        for ch in data:
            if ch == "\r":
                with open(os.path.join(out, aid + ".sent"), "a") as f:
                    f.write(t + buf + "\n")
                buf = ""
            elif ch in "\x7f\x08":
                buf = buf[:-1]
            elif ch >= " ":
                buf += ch
""" % out)
    write(os.path.join(binp, "roomtool"), "#!/usr/bin/env python3\nimport json, os, sys\n"
          "d = %r\nverb = sys.argv[1]\n"
          "open(os.path.join(d, verb + '.stdin'), 'wb').write(sys.stdin.buffer.read())\n"
          "if verb == 'status': print(open(os.path.join(d, 'status.json')).read())\n" % tool, 0o755)
    write(os.path.join(tool, "agents.json"), json.dumps(
        [{"id": i, "name": n, "group": "Team A", "client": "a"} for i, n in
         (("alpha", "Alpha"), ("beta", "Beta"), ("gamma", "Gamma"))]))

    def status(**room):
        r = {"id": ROOM, "client": "a", "status": "open", "members": [], "asks": [], "last_n": 0,
             "goal": "", "opened_by": "alpha@mac"}
        r.update(room)
        write(os.path.join(tool, "status.json"), json.dumps({"rooms": [r]}))
    write(os.path.join(tool, "status.json"), json.dumps({"rooms": []}))

    def thread(*msgs):
        write(os.path.join(rooms, ROOM + ".jsonl"), "".join(json.dumps(m) + "\n" for m in msgs))

    os.environ["PATH"] = binp + os.pathsep + os.environ.get("PATH", "")
    os.environ["TERMINAL_HOME"] = term
    os.environ["HISTFILE"] = os.path.join(work, "hist")
    benv = dict(os.environ, BOX_TEST_PORTS=str(BOX_PORT))
    box = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                            str(BOX_PORT), "--no-lifeboat"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=benv, text=True)
    udd = tempfile.mkdtemp(prefix="mts-collabui-chrome-")
    httpd = None
    try:
        info = json.loads(box.stdout.readline() or "{}")
        if not info.get("token"):
            print("FAIL: the local box did not start")
            return 1

        def box_tmux(*args):
            return subprocess.run(["tmux", "-L", info["socket"], *args], capture_output=True,
                                  text=True, timeout=10).stdout

        import server
        server.setup.save_config({
            "setupComplete": True, "home": term,
            "agentConnections": [{
                "id": "team", "name": "Team", "kind": "command", "hosts": "both",
                "folder": tool, "vpsFolder": tool,
                "command": "cat agents.json", "launch": "fakeagent {id}",
                "collab": {"statusCommand": "roomtool status",
                           "closeCommand": "roomtool close --stdin-json",
                           "roomFile": rooms + "/{room}.jsonl", "roomFileHost": "local"}}]})
        tm = server._import_manager()
        tm.START_DIR = term
        if tm.TMUX_SOCKET != SOCKET:
            print("FAIL: refusing to run against the real socket")
            return 1
        server.VPS_BASE = "http://127.0.0.1:%d" % BOX_PORT
        server.VPS_TOKEN = info["token"]
        # The fake agent's screen is Claude at rest; say so for the agents'
        # sessions, whatever the dot heuristics make of a python loop.
        ours = set()
        real_states = server._merged_states

        def states():
            r = real_states()
            r["states"] = dict(r.get("states") or {}, **{sid: "idle" for sid in ours})
            return r
        server._merged_states = states
        server._start_vps_poller()
        server._start_collab_poller()
        httpd = server._make_server(ENGINE_PORT)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % ENGINE_PORT
        roster = {a["id"]: a for a in call("GET", "/api/agents/roster")[1]["agents"]}

        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                udd, executable_path=_chromium() or None, headless=True,
                viewport={"width": 1400, "height": 900},
                args=["--remote-debugging-port=%d" % CDP_PORT])
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(base + "/", wait_until="domcontentloaded")
                page.wait_for_function("() => document.querySelectorAll('.ag-row').length === 3", timeout=20000)

                print("NO WAY TO OPEN A ROOM FROM THE APP")
                page.locator(".ag-row[title^='Alpha']").click(button="right")
                menu = page.locator("#agentCtx").inner_text()
                check("Work together" not in menu and page.locator("#workTogether").count() == 0
                      and page.locator(".room-tile").count() == 0,
                      "the agent menu has no Work together item; no dialog, no room pane")
                page.keyboard.press("Escape")
                st, _ = call("POST", "/api/collab/open", {"conn": "team", "goal": "x", "members": []})
                check(st == 404, "and the engine has no open route (%s)" % st)

                print("\nAGENTS STARTED FROM THEIR ROWS")
                _, ra = call("POST", "/api/agents/open", {"key": roster["alpha"]["key"], "host": "local"})
                _, rb = call("POST", "/api/agents/open", {"key": roster["beta"]["key"], "host": "vps"})
                check(ra.get("ok") and rb.get("ok"), "Alpha on the Mac, Beta on the box (%s %s)"
                      % (ra.get("error"), rb.get("error")))
                a_sid, b_sid = ra["session"]["id"], rb["session"]["id"]
                ours.update((a_sid, b_sid))
                breal = b_sid[len("vps:"):]
                a_out = wait_for(lambda: read(os.path.join(out, "alpha.out")), 15)
                b_out = wait_for(lambda: read(os.path.join(out, "beta.out")), 15)
                check(a_out == "id=alpha room= session=%s\n" % a_sid
                      and b_out == "id=beta room= session=%s\n" % b_sid,
                      "each carries MATTDAEMON_SESSION=<its sid> (%r, %r)" % (a_out, b_out))
                page.wait_for_function("s => sessions.some(x => x.id === s)", arg=b_sid, timeout=20000)
                check(not page.evaluate("s => tiles.includes(s) || !!panes[s]", b_sid),
                      "Beta's pane is not on screen, and the page holds none for it")
                wait_for(lambda: "❯" in box_tmux("capture-pane", "-p", "-t", "web-" + breal), 10)

                print("\nALPHA WRITES TO BETA: THE BOX MEMBER IS NUDGED OFF SCREEN")
                t0 = time.time()
                msgs = [{"n": 1, "at": t0, "from": "system", "kind": "invite", "text": "alpha invited beta"},
                        {"n": 2, "at": t0, "from": "alpha@mac", "kind": "say",
                         "text": "<img src=x onerror=alert(1)> beta, take the tracking part"}]
                thread(*msgs)
                status(last_n=2, members=[
                    {"agent": "alpha", "where": "mac", "unread": 0, "session": "tmux:" + tm._sname(a_sid),
                     "invited": False},
                    {"agent": "beta", "where": "box", "unread": 1, "session": "tmux:web-" + breal,
                     "invited": False}])
                page.wait_for_selector(".ag-row[title^='Alpha'] .ag-talk", timeout=30000)
                a_line = page.locator(".ag-row[title^='Alpha'] .ag-talk").inner_text()
                b_line = page.locator(".ag-row[title^='Beta'] .ag-talk").inner_text()
                check(a_line == "talking with Beta (box)" and b_line == "talking with Alpha (Mac)",
                      "the agent rows say who they are talking with (%r, %r)" % (a_line, b_line))
                seen_hidden, sent = [], None
                end = time.time() + 45
                while time.time() < end and not sent:
                    if page.evaluate("s => !!panes[s] && !panes[s].container.isConnected", b_sid):
                        seen_hidden.append(1)
                    sent = read(os.path.join(out, "beta.sent"))
                    page.wait_for_timeout(300)
                check(sent == FROM_ALPHA + "\n",
                      "Beta's box session got exactly the line naming Alpha and how to answer, and Enter (%r)" % sent)
                check(seen_hidden and not page.evaluate("s => tiles.includes(s)", b_sid),
                      "through a hidden pane: Beta was never put on screen")
                check(wait_for(lambda: page.evaluate("s => !panes[s] && !stream.sids.includes(s)", b_sid), 20),
                      "and the hidden pane is gone once the nudge is done")
                cols = box_tmux("display", "-p", "-t", "web-" + breal, "#{window_width}").strip()
                check(cols and int(cols) < 250, "the hidden pane never sized the box's window (%s columns)" % cols)

                print("\nA DRAFT IN THE BOX HOLDS THE NUDGE BACK")
                keys_before = read(os.path.join(out, "beta.keys"))
                write(os.path.join(out, "typed-beta"), "ONECHAR")
                status(last_n=3, members=[
                    {"agent": "alpha", "where": "mac", "unread": 0, "session": "tmux:" + tm._sname(a_sid),
                     "invited": False},
                    {"agent": "beta", "where": "box", "unread": 1, "session": "tmux:web-" + breal,
                     "invited": False}])
                # Long enough for two status runs and the page's look at the box.
                page.wait_for_timeout(22000)
                check(read(os.path.join(out, "beta.sent")) == FROM_ALPHA + "\n"
                      and read(os.path.join(out, "beta.keys")) == keys_before,
                      "a one-letter draft with the cursor on it (no dim hint): not a single key typed")
                write(os.path.join(out, "typed-beta"), "my draft")
                page.wait_for_timeout(8000)
                check(read(os.path.join(out, "beta.sent")) == FROM_ALPHA + "\n"
                      and read(os.path.join(out, "beta.keys")) == keys_before,
                      "nor with a longer draft there")
                os.remove(os.path.join(out, "typed-beta"))
                check(wait_for(lambda: read(os.path.join(out, "beta.sent")) == (FROM_ALPHA + "\n") * 2, 45),
                      "once the box is empty again, the batch is nudged (%r)" % read(os.path.join(out, "beta.sent")))

                print("\nBETA ANSWERS: THE MAC MEMBER IS NUDGED THROUGH ITS tmux NAME")
                msgs.append({"n": 3, "at": t0 + 60, "from": "beta@box", "kind": "say", "text": "on it & done"})
                thread(*msgs)
                status(last_n=4, members=[
                    {"agent": "alpha", "where": "mac", "unread": 1, "session": "tmux:" + tm._sname(a_sid),
                     "invited": False},
                    {"agent": "beta", "where": "box", "unread": 0, "session": "tmux:web-" + breal,
                     "invited": False}])
                check(wait_for(lambda: read(os.path.join(out, "alpha.sent")) == FROM_BETA + "\n", 30),
                      "Alpha got the line naming Beta (%r)" % read(os.path.join(out, "alpha.sent")))

                print("\nBETA INVITES GAMMA, WHICH IS NOT RUNNING")
                msgs += [{"n": 4, "at": t0 + 100, "from": "system", "kind": "invite", "text": "beta invited gamma"},
                         {"n": 5, "at": t0 + 120, "from": "beta@box", "kind": "say", "text": "gamma, check the logs"}]
                thread(*msgs)
                status(last_n=5, members=[
                    {"agent": "alpha", "where": "mac", "unread": 0, "session": "tmux:" + tm._sname(a_sid),
                     "invited": False},
                    {"agent": "beta", "where": "box", "unread": 0, "session": "tmux:web-" + breal,
                     "invited": False},
                    {"agent": "gamma", "where": None, "unread": 1, "session": None, "invited": True}])
                note = page.locator(".note", has_text="wrote to Gamma")
                page.wait_for_selector(".note:has-text('wrote to Gamma')", timeout=30000)
                title = note.locator(".note-title").inner_text()
                buttons = note.locator("button").all_inner_texts()
                check(title == "Beta wrote to Gamma", "a notice: %r" % title)
                check(buttons[:2] == ["Open on the box", "Open on the Mac"],
                      "its machine is not known: the operator picks, the box first while it is online (%s)" % buttons)
                check(not os.path.exists(os.path.join(out, "gamma.out")), "nothing started by itself")
                note.locator("button", has_text="Open on the Mac").click()
                g_out = wait_for(lambda: read(os.path.join(out, "gamma.out")), 20)
                check((g_out or "").startswith("id=gamma room=%s session=" % ROOM)
                      and "vps:" not in (g_out or ""),
                      "Open on the Mac started Gamma here, in the room (%r)" % g_out)
                page.wait_for_timeout(7000)
                check(page.locator(".note", has_text="wrote to Gamma").count() == 0,
                      "the notice is gone and does not come back")

                print("\nA SLOW BOX: THE LINE SHOWS 2.5 s AFTER IT IS TYPED")
                write(os.path.join(out, "slow-beta"), "1")
                msgs.append({"n": 6, "at": t0 + 180, "from": "gamma@mac", "kind": "say", "text": "logs are clean"})
                thread(*msgs)
                sent_before = read(os.path.join(out, "beta.sent"))
                status(last_n=6, members=[
                    {"agent": "alpha", "where": "mac", "unread": 0, "session": "tmux:" + tm._sname(a_sid),
                     "invited": False},
                    {"agent": "beta", "where": "box", "unread": 1, "session": "tmux:web-" + breal,
                     "invited": False},
                    {"agent": "gamma", "where": None, "unread": 0, "session": None, "invited": True}])
                from_gamma = FROM_ALPHA.replace("alpha", "gamma")
                check(wait_for(lambda: read(os.path.join(out, "beta.sent")) == sent_before + from_gamma + "\n", 45),
                      "the page waits for the line to show, then sends the Enter: submitted once, "
                      "naming Gamma (%r)" % (read(os.path.join(out, "beta.sent")) or "")[len(sent_before):])
                page.wait_for_timeout(4000)
                screen = box_tmux("capture-pane", "-p", "-t", "web-" + breal)
                check("Mattdaemon" not in screen and read(os.path.join(out, "beta.sent")) == sent_before + from_gamma + "\n",
                      "and nothing is left behind in the box")
                os.remove(os.path.join(out, "slow-beta"))

                print("\nTHE CONVERSATION POPOVER")
                page.locator(".ag-row[title^='Alpha'] .ag-talk").click()
                page.wait_for_selector("#convPop.open .conv-msg", timeout=15000)
                ttl = page.locator("#convPop .conv-title").inner_text()
                check("Beta (box)" in ttl and "Gamma" in ttl, "it opens on the conversation (%r)" % ttl)
                msg = page.locator("#convPop .conv-msg .txt").nth(1).inner_text()
                check("<img" in msg and page.locator("#convPop img").count() == 0,
                      "a message is shown as text, never as HTML (%r)" % msg)
                who = page.locator("#convPop .conv-msg .who").nth(1).inner_text()
                check(who.startswith("alpha@mac") and ":" in who, "with its sender and time (%r)" % who)
                check(page.locator("#convPop .conv-msg.sys").count() == 2, "invites read like joins")
                check(page.locator("#convPop textarea, #convPop [contenteditable]").count() == 0
                      and not page.locator("#convPop .conv-sum").is_visible(),
                      "read-only: nothing to write into it")
                page.screenshot(path=os.path.join(work, "collab.png"))

                print("\nCLOSE CONVERSATION")
                page.locator("#convPop .conv-close").click()
                page.locator("#convPop .conv-go").click()
                check(page.locator("#convPop.open").count() == 1 and not os.path.exists(
                    os.path.join(tool, "close.stdin")), "a summary is needed first")
                summary = "Done: tracking is \"shipped\" & $(nothing)"
                page.locator("#convPop .conv-sum input").fill(summary)
                page.locator("#convPop .conv-go").click()
                got = json.loads(wait_for(lambda: read(os.path.join(tool, "close.stdin")), 10) or "null")
                check(got == {"room": ROOM, "summary": summary},
                      "the close command got the room and the summary (%s)" % got)
                write(os.path.join(tool, "status.json"), json.dumps({"rooms": []}))   # what the tool says now
                check(wait_for(lambda: page.locator(".ag-talk").count() == 0, 30)
                      and page.locator("#convPop.open").count() == 0,
                      "the popover closes and no row is talking any more")
                check(not errors, "no page errors (%s)" % errors[:3])
            finally:
                ctx.close()
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        try:
            box.stdin.close()
            box.wait(15)
        except Exception:
            box.kill()
        page_png = os.path.join(work, "collab.png")
        if os.environ.get("MTS_KEEP_SHOT") and os.path.exists(page_png):
            shutil.copy(page_png, os.environ["MTS_KEEP_SHOT"])
        shutil.rmtree(udd, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
