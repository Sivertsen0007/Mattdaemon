#!/usr/bin/env python3
"""Test for "continue on this Mac" - the half of the lifeboat for a box that is DOWN.

The box is faked (its snapshot and its file endpoint), everything else is real:
a scratch HOME so the copied conversation lands in a throwaway ~/.claude, and
a real tmux session on a scratch socket for the continued session. It proves:

  a live box session's conversation is copied into the matching Mac project
  folder (path_map applied, Claude's folder naming),
  nothing is offered while the box answers,
  once the box has been silent long enough it is offered,
  continuing starts a local session with `--resume <same id>` in the mapped
  folder, and tells the page which old id became which.

The fake box answers with the REAL box's session shape. Today's box rows have
no `claude` field (its hook does not stamp @webclaude), so the first half proves
what really happens against it: nothing is copied and nothing is offered. The
second half adds `claude`, the shape a box with the stamp would send, and runs
the full copy / offer / continue path.

Run: python3 test_vps_mirror.py
"""
import copy
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
testenv.isolate("mirror")                    # never the live -L mlsterm
TMP = tempfile.mkdtemp(prefix="mts-mirror-")
os.environ["HOME"] = TMP                       # copies land in a throwaway ~/.claude
os.environ["MTS_CONFIG"] = os.path.join(TMP, "cfg", "mts-config.json")
os.makedirs(os.path.join(TMP, "cfg"))

import server  # noqa: E402

# One row of the real box's GET /api/terminal/sessions, key for key (captured
# shape, 2026-11-27: agent alive cmd cols created_at id loop name pid plan rows
# webfile webneed webstate worktree worktree_name). No `claude`, no `activity`.
BOX_ROW = {
    "id": "abc123", "name": "Box build", "agent": "claude", "alive": True,
    "cmd": "claude", "cols": 160, "rows": 50, "created_at": 1764230400,
    "loop": "", "pid": 41234, "plan": "", "webfile": "", "webneed": "",
    "webstate": "idle", "worktree": "", "worktree_name": "",
}
BOX_STATES = {"ok": True, "states": {"abc123": "idle"}, "needs": {},
              "plans": {}, "files": {}}

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def serve_box(row):
    """Make the poller see a box answering with exactly this session row."""
    def fake_get(path):
        if path == "/api/terminal/sessions":
            return {"ok": True, "sessions": [copy.deepcopy(row)]}
        if path == "/api/terminal/states":
            return copy.deepcopy(BOX_STATES)
        return None
    server._vps_get = fake_get
    server._vps_poll_once()


def box_goes_down():
    with server._vps_snap_lock:
        server._vps_snap["ts"] = time.time() - server._VPS_DOWN_AFTER - 5


def main():
    tm = server._import_manager()
    import lifeboat
    server.lifeboat = lifeboat
    # Nothing real is launched: "claude" echoes what it was asked to run.
    tm.AGENTS["claude"] = dict(tm.AGENTS["claude"], cmd="echo FAKECLAUDE")

    local_repo = os.path.join(TMP, "code", "AI-Hub")
    os.makedirs(local_repo)
    server.VPS_BASE, server.VPS_TOKEN = "http://box.invalid", "t"
    server.VPS_PATH_MAP.clear()
    server.VPS_PATH_MAP[local_repo] = "/home/aihub/AI-Hub"

    asked = []
    convo = b'{"type":"user","message":{"content":"hello"}}\n'
    server._vps_get_bytes = lambda path, timeout=None: (asked.append(path), convo)[1]
    dest = os.path.join(TMP, ".claude", "projects",
                        server._project_slug(local_repo), "conv-777.jsonl")

    try:
        print("the real box shape (no claude field)")
        serve_box(BOX_ROW)
        rows = server._vps_snapshot()["sessions"]
        check([r.get("id") for r in rows] == ["vps:abc123"] and "claude" not in rows[0],
              "the poller takes the box row as it is: namespaced, and without `claude`")
        server._mirror_once()
        check(asked == [] and not os.path.exists(dest),
              "so no transcript is fetched or copied (the box gives no conversation id)")
        box_goes_down()
        check(server._vps_continuable() == [],
              "and when the box goes quiet nothing can be offered to continue here")

        print("a box that stamps @webclaude (row carries claude)")
        server._mirror.clear()
        serve_box(dict(BOX_ROW, claude="conv-777|/home/aihub/AI-Hub"))
        server._mirror_once()
        want_remote = "/home/aihub/.claude/projects/-home-aihub-AI-Hub/conv-777.jsonl"
        check(any(want_remote in __import__("urllib.parse").parse.unquote(p) for p in asked),
              "the box's transcript is fetched from its Claude project folder")
        check(os.path.isfile(dest) and open(dest, "rb").read() == convo,
              "and written into the matching Mac project folder")
        check(server._vps_continuable() == [], "nothing is offered while the box answers")

        print("box goes down")
        box_goes_down()
        rows = server._vps_continuable()
        check([r["sid"] for r in rows] == ["vps:abc123"], "once silent, the box session is offered")

        print("continue here")
        res = server.lifeboat_restore(["vps:abc123"])
        new = res["moved"].get("vps:abc123")
        check(res["ok"] and new and not new.startswith("vps:"),
              "it becomes a local session, and the page is told the new id")
        pane = lambda: tm._tmux("capture-pane", "-p", "-t", tm._sname(new)).stdout or ""
        end = time.time() + 10
        while time.time() < end and "FAKECLAUDE --resume conv-777" not in pane():
            time.sleep(0.25)
        check("FAKECLAUDE --resume conv-777" in pane(), "running --resume with the same conversation")
        check(os.path.realpath(tm.session_cwd(new) or "") == os.path.realpath(local_repo),
              "in the mapped Mac folder")
        check(server._vps_continuable() == [], "and it is not offered twice")

        print("the box comes back: the Mac's turns are never overwritten")
        # The continued session writes to the same transcript (--resume appends).
        with open(dest, "ab") as f:
            f.write(b'{"type":"user","message":{"content":"MAC-ONLY TURN"}}\n')
        box_copy = b'{"type":"user","message":{"content":"box side, older"}}\n'
        server._vps_get_bytes = lambda path, timeout=None: (asked.append(path), box_copy)[1]
        # Usually it was the Mac that was offline: the box session never died.
        serve_box(dict(BOX_ROW, claude="conv-777|/home/aihub/AI-Hub"))
        with server._mirror_lock:
            for e in server._mirror.values():
                e["mirrored_at"] = 0        # due again, whatever the clock says
        server._mirror_once()
        check(b"MAC-ONLY TURN" in open(dest, "rb").read(),
              "after the box returns, the local transcript still has the Mac-only turn")
        box_goes_down()
        check(server._vps_continuable() == [],
              "and the same conversation is never offered for a second local Claude")

        print("a transcript changed on this Mac is kept, the box's copy goes beside it")
        server._mirror.clear()
        row2 = dict(BOX_ROW, id="def456", claude="conv-888|/home/aihub/AI-Hub")
        serve_box(row2)
        server._vps_get_bytes = lambda path, timeout=None: convo
        server._mirror_once()
        dest2 = os.path.join(os.path.dirname(dest), "conv-888.jsonl")
        check(open(dest2, "rb").read() == convo, "first copy written")
        with open(dest2, "ab") as f:
            f.write(b'{"local":"written here"}\n')
        server._vps_get_bytes = lambda path, timeout=None: box_copy
        with server._mirror_lock:
            server._mirror["def456"]["mirrored_at"] = 0
        serve_box(row2)
        server._mirror_once()
        check(b"written here" in open(dest2, "rb").read(),
              "a file that is not what we last wrote is never clobbered")
        check(os.path.isfile(dest2 + ".from-vps") and open(dest2 + ".from-vps", "rb").read() == box_copy,
              "the box's version is kept beside it (.from-vps)")
        # A second divergence of the same conversation (the entry let go and
        # back, a ghost, a continue-here racing a fetch) keeps the first copy.
        box_copy2 = b'{"type":"user","message":{"content":"box side, second"}}\n'
        server._vps_get_bytes = lambda path, timeout=None: box_copy2
        with server._mirror_lock:
            server._mirror["def456"].pop("continued_locally", None)
            server._mirror["def456"]["mirrored_at"] = 0
        serve_box(row2)
        server._mirror_once()
        asides = sorted(f for f in os.listdir(os.path.dirname(dest2))
                        if f.startswith("conv-888.jsonl.from-vps"))
        check(open(dest2 + ".from-vps", "rb").read() == box_copy,
              "a second .from-vps never overwrites the first (%s)" % asides)
        second = server._mirror["def456"].get("kept_aside") or ""
        check(second != dest2 + ".from-vps" and os.path.isfile(second)
              and open(second, "rb").read() == box_copy2,
              "the second goes to a name of its own (%s)" % os.path.basename(second))
        check(b"written here" in open(dest2, "rb").read()
              and not os.path.exists(dest2 + ".mts-tmp"),
              "the Mac's own file is still untouched, and no temp file is left")

        print("the Mac writes WHILE the box copy is being fetched (up to a minute)")
        server._mirror.clear()
        row3 = dict(BOX_ROW, id="ghi789", claude="conv-999|/home/aihub/AI-Hub")
        server._vps_get_bytes = lambda path, timeout=None: convo
        serve_box(row3)
        server._mirror_once()
        dest3 = os.path.join(os.path.dirname(dest), "conv-999.jsonl")

        def append_during_fetch(path, timeout=None):
            with open(dest3, "ab") as f:
                f.write(b'{"MAC-ONLY":1}\n')
            return b'{"box":1}\n{"box":2}\n'
        server._vps_get_bytes = append_during_fetch
        with server._mirror_lock:
            server._mirror["ghi789"]["mirrored_at"] = 0
        serve_box(row3)
        server._mirror_once()
        check(b"MAC-ONLY" in open(dest3, "rb").read(),
              "a turn written during the fetch is not replaced")
        check(os.path.isfile(dest3 + ".from-vps"), "the box's copy goes beside it instead")
        check(not os.path.exists(dest3 + ".mts-tmp"), "and no temp file is left behind")

        server._mirror.clear()
        os.remove(dest3)
        os.remove(dest3 + ".from-vps")
        server._vps_get_bytes = lambda path, timeout=None: convo
        serve_box(row3)
        server._mirror_once()

        def continue_during_fetch(path, timeout=None):
            with server._mirror_lock:
                server._mirror["ghi789"]["continued_locally"] = True
            with open(dest3, "ab") as f:
                f.write(b'{"CONTINUED-TURN":1}\n')
            return b'{"box":3}\n'
        server._vps_get_bytes = continue_during_fetch
        with server._mirror_lock:
            server._mirror["ghi789"]["mirrored_at"] = 0
        serve_box(row3)
        server._mirror_once()
        check(b"CONTINUED-TURN" in open(dest3, "rb").read(),
              "a continue-here that lands during the fetch is never overwritten")

        print("the box reboots: its session is missing for a while, then restored")
        server._mirror.clear()
        row4 = dict(BOX_ROW, id="jkl012", claude="conv-1212|/home/aihub/AI-Hub")
        server._vps_get_bytes = lambda path, timeout=None: convo
        serve_box(row4)
        server._mirror_once()
        dest4 = os.path.join(os.path.dirname(dest), "conv-1212.jsonl")
        check(server._mirror.get("jkl012", {}).get("mirrored_at"), "mirrored")
        def serve_rows(rows):
            def g(path):
                if path == "/api/terminal/sessions":
                    return {"ok": True, "sessions": copy.deepcopy(rows)}
                if path == "/api/terminal/states":
                    return copy.deepcopy(BOX_STATES)
            server._vps_get = g
            server._vps_poll_once()
        serve_rows([])
        server._mirror_once()
        check("jkl012" in server._mirror, "missing from one listing: the entry is kept")
        box_goes_down()
        check(server._vps_continuable() == [],
              "but a session missing from the box is not offered to continue here")
        grown = convo + b'{"box":"after the reboot"}\n'
        server._vps_get_bytes = lambda path, timeout=None: grown
        serve_box(row4)                     # the box's lifeboat restored it: same id, same cid
        with server._mirror_lock:
            server._mirror["jkl012"]["mirrored_at"] = 0
        server._mirror_once()
        e = server._mirror.get("jkl012", {})
        check(not e.get("continued_locally") and not e.get("kept_aside")
              and open(dest4, "rb").read() == grown,
              "restored under the same conversation it resumes mirroring (%s)"
              % {k: e.get(k) for k in ("continued_locally", "kept_aside")})
        box_goes_down()
        check([r["sid"] for r in server._vps_continuable()] == ["vps:jkl012"],
              "and is offered again when the box goes down")

        print("'let go' while the box is down (final sweep N2)")
        server._mirror.clear()
        row5 = dict(BOX_ROW, id="mno345", claude="conv-1313|/home/aihub/AI-Hub")
        server._vps_get_bytes = lambda path, timeout=None: convo
        serve_box(row5)
        server._mirror_once()
        dest5 = os.path.join(os.path.dirname(dest), "conv-1313.jsonl")
        box_goes_down()
        check([r["sid"] for r in server._vps_continuable()] == ["vps:mno345"], "offered while down")
        res = server.lifeboat_restore(["vps:mno345"], dismiss=True)
        check(res.get("ok") and server._vps_continuable() == [], "let go: no longer offered")
        server._vps_get_bytes = lambda path, timeout=None: grown
        serve_box(row5)                     # the box is back
        with server._mirror_lock:
            if "mno345" in server._mirror:
                server._mirror["mno345"]["mirrored_at"] = 0
        server._mirror_once()
        e = server._mirror.get("mno345", {})
        check(open(dest5, "rb").read() == grown and not e.get("continued_locally")
              and not os.path.exists(dest5 + ".from-vps"),
              "when the box is back it keeps mirroring (%s)"
              % {k: e.get(k) for k in ("continued_locally", "kept_aside", "dismissed_at")})
        box_goes_down()
        check([r["sid"] for r in server._vps_continuable()] == ["vps:mno345"],
              "and the next outage offers it again")

        print("a session missing for over a week is let go, but resumes if it comes back")
        server._mirror.clear()
        row6 = dict(BOX_ROW, id="pqr678", claude="conv-1414|/home/aihub/AI-Hub")
        server._vps_get_bytes = lambda path, timeout=None: convo
        serve_box(row6)
        server._mirror_once()
        dest6 = os.path.join(os.path.dirname(dest), "conv-1414.jsonl")
        serve_rows([])
        server._mirror_once()
        with server._mirror_lock:
            server._mirror["pqr678"]["missing_since"] = time.time() - server._MIRROR_GONE_AFTER - 60
        server._mirror_once()
        box_goes_down()
        check(bool(server._mirror.get("pqr678", {}).get("gone_at")) and server._vps_continuable() == [],
              "after a week it is let go (a ghost, never offered)")
        server._vps_get_bytes = lambda path, timeout=None: grown
        serve_box(row6)
        with server._mirror_lock:
            if "pqr678" in server._mirror:
                server._mirror["pqr678"]["mirrored_at"] = 0
        server._mirror_once()
        e = server._mirror.get("pqr678", {})
        check(open(dest6, "rb").read() == grown and not e.get("continued_locally")
              and not os.path.exists(dest6 + ".from-vps"),
              "when it reappears, our own copy is refreshed, not frozen (%s)"
              % {k: e.get(k) for k in ("continued_locally", "kept_aside", "gone_at")})

        print("continue here on the account the box session was started with")
        dt_dir = os.path.join(TMP, ".claude-dt")
        os.makedirs(dt_dir, exist_ok=True)
        server.setup.save_config({"setupComplete": True, "mainAccountLabel": "ML",
                                  "accounts": [{"id": "dt", "label": "DT", "dir": dt_dir}]})
        server._mirror.clear()
        asked.clear()
        server._vps_get_bytes = lambda path, timeout=None: (asked.append(path), convo)[1]
        row7 = dict(BOX_ROW, id="acc001", agent="claude-dt",
                    claude="conv-1515|/home/aihub/AI-Hub")
        serve_box(row7)
        server._mirror_once()
        unq = __import__("urllib.parse").parse.unquote
        check(asked and "/home/aihub/.claude-dt/projects/" in unq(asked[0]),
              "its transcript is looked for in the box's account folder first (%s)"
              % (unq(asked[0]) if asked else None))
        # F1 (r5): the DT folder here has no `projects` link (made before the
        # main ~/.claude/projects existed), so `CLAUDE_CONFIG_DIR=~/.claude-dt
        # claude --resume` looks in ~/.claude-dt/projects. That is where the
        # copy must be, not the main account's folder.
        slug = server._project_slug(local_repo)
        dt_dest = os.path.join(dt_dir, "projects", slug, "conv-1515.jsonl")
        main_dest7 = os.path.join(TMP, ".claude", "projects", slug, "conv-1515.jsonl")
        check(os.path.isfile(dt_dest) and open(dt_dest, "rb").read() == convo,
              "an unlinked account folder: the copy lands in <account dir>/projects")
        check(not os.path.exists(main_dest7),
              "and not in the main account's folder, where that Claude never looks")
        box_goes_down()
        res = server.lifeboat_restore(["vps:acc001"])
        new7 = res["moved"].get("vps:acc001")
        check(res.get("ok") and new7, "it is continued here (%s)" % res.get("failed"))
        pane7 = lambda: tm._tmux("capture-pane", "-p", "-J", "-t", tm._sname(new7)).stdout or ""
        end = time.time() + 10
        while time.time() < end and "FAKECLAUDE --resume conv-1515" not in pane7():
            time.sleep(0.25)
        check("CLAUDE_CONFIG_DIR=%s" % dt_dir in pane7() and "--resume conv-1515" in pane7(),
              "on the DT account: CLAUDE_CONFIG_DIR is that account's folder")
        check(tm._tmux("show-options", "-v", "-t", tm._sname(new7), "@webagent").stdout.strip()
              == "claude-dt", "and the session says it runs claude-dt")
        check(not res.get("warnings"), "with no fallback warning (%s)" % res.get("warnings"))

        server._mirror.clear()
        row8 = dict(BOX_ROW, id="acc002", agent="claude-gone",
                    claude="conv-1616|/home/aihub/AI-Hub")
        serve_box(row8)
        server._mirror_once()
        box_goes_down()
        res = server.lifeboat_restore(["vps:acc002"])
        new8 = res["moved"].get("vps:acc002")
        pane8 = lambda: tm._tmux("capture-pane", "-p", "-J", "-t", tm._sname(new8)).stdout or ""
        end = time.time() + 10
        while new8 and time.time() < end and "FAKECLAUDE --resume conv-1616" not in pane8():
            time.sleep(0.25)
        check(new8 and "--resume conv-1616" in pane8() and "CLAUDE_CONFIG_DIR" not in pane8(),
              "an account that is not on this Mac falls back to the main one")
        warn = " ".join(res.get("warnings") or [])
        check("GONE" in warn and "main account" in warn,
              "and says so (%r)" % warn)
        nts = res.get("notices") or []
        check(warn.startswith('"Box build": ') and len(nts) == 1 and nts[0]["name"] == "Box build"
              and nts[0]["sid"] == new8 and "GONE" in nts[0]["text"],
              "naming the session it is about (R5-3: %r)" % nts)

        print("an account folder linked back to the main one")
        lnk_dir = os.path.join(TMP, ".claude-lnk")
        os.makedirs(lnk_dir)
        os.makedirs(os.path.join(TMP, ".claude", "projects"), exist_ok=True)
        os.symlink(os.path.join(TMP, ".claude", "projects"), os.path.join(lnk_dir, "projects"))
        gone_dir = os.path.join(TMP, ".claude-vanished")      # never created
        server.setup.save_config({"setupComplete": True, "mainAccountLabel": "ML",
                                  "accounts": [{"id": "dt", "label": "DT", "dir": dt_dir},
                                               {"id": "lnk", "label": "LNK", "dir": lnk_dir},
                                               {"id": "vanished", "label": "Vanished",
                                                "dir": gone_dir}]})
        server._mirror.clear()
        serve_box(dict(BOX_ROW, id="acc003", agent="claude-lnk",
                       claude="conv-1717|/home/aihub/AI-Hub"))
        server._mirror_once()
        lnk_main = os.path.join(TMP, ".claude", "projects", slug, "conv-1717.jsonl")
        check(os.path.isfile(lnk_main) and not os.path.islink(os.path.join(lnk_dir, "projects", slug)),
              "the link is followed: the copy is in the main folder it points at")
        _, place, note = server._local_resume_place("claude-lnk")
        check(place == os.path.realpath(os.path.join(TMP, ".claude", "projects")) and not note,
              "and the resume place is the resolved folder, with no note (%s)" % place)

        print("an account whose folder is missing on this Mac")
        server._mirror.clear()
        serve_box(dict(BOX_ROW, id="acc004", agent="claude-vanished",
                       claude="conv-1818|/home/aihub/AI-Hub"))
        import io as _io
        import contextlib as _cl
        logged = _io.StringIO()
        with _cl.redirect_stderr(logged):
            for _ in range(3):       # three mirror passes, the entry made due each time
                server._mirror.get("acc004", {}).pop("mirrored_at", None)
                server._mirror_once()
            server._local_resume_place("claude-vanished")
        check(logged.getvalue().count("is missing on this Mac") == 1,
              "the missing folder is logged once, not every mirror pass (%d times)"
              % logged.getvalue().count("is missing on this Mac"))
        van_main = os.path.join(TMP, ".claude", "projects", slug, "conv-1818.jsonl")
        check(os.path.isfile(van_main) and not os.path.exists(gone_dir),
              "the copy goes to the main account's folder, and no account folder is made up")
        box_goes_down()
        res = server.lifeboat_restore(["vps:acc004"])
        new9 = res["moved"].get("vps:acc004")
        pane9 = lambda: tm._tmux("capture-pane", "-p", "-J", "-t", tm._sname(new9)).stdout or ""
        end = time.time() + 10
        while new9 and time.time() < end and "FAKECLAUDE --resume conv-1818" not in pane9():
            time.sleep(0.25)
        check(new9 and "--resume conv-1818" in pane9() and "CLAUDE_CONFIG_DIR" not in pane9(),
              "it continues on the main account, where the copy is")
        warn = " ".join(res.get("warnings") or [])
        check("missing" in warn and "main account" in warn and gone_dir in warn,
              "with a clear warning naming the folder (%r)" % warn)

        print("a box whose lifeboat is unavailable is flagged")
        serve_box(row6)
        real_full = server._vps_get_full
        server._vps_get_full = lambda path, timeout=None: (200, {"ok": True, "local": [],
                                                                  "unavailable": True})
        try:
            st = server.lifeboat_state()
        finally:
            server._vps_get_full = real_full
        check(st.get("vps_unsupported") is True and not st.get("vps_known"),
              "lifeboat 'unavailable' -> vps_unsupported (%s)"
              % {k: st.get(k) for k in ("vps_unsupported", "vps_known")})
        print("the box version carries the deploy's git sha (r5 F5)")
        real_call = server._vps_call
        for reported, want in (("0.3.1+93761da", "0.3.1+93761da"),
                               ("0.3.1+93761da.dirty", "0.3.1+93761da.dirty"),
                               ("0.3.1", "0.3.1"), ("0.3.1+", None), ("0.3.1+a b", None)):
            server._box_cache.update(at=0.0, answer=None)
            server._vps_call = (lambda r: lambda m, path, timeout=None: (
                200, __import__("json").dumps({"ok": True, "version": r}).encode(), None))(reported)
            got = server.box_version().get("version")
            check(got == want, "box reports %r -> shown as %r" % (reported, got))
        server._vps_call = real_call
        server._box_cache.update(at=0.0, answer=None)
    finally:
        tm._tmux("kill-server")
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\nAll {passed} checks passed." if not failed
          else f"\n{failed} of {passed + failed} checks FAILED.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
