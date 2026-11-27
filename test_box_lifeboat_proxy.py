#!/usr/bin/env python3
"""The Mac engine against the REAL box code (box/tests/box_serve.py), lifeboat on.

Before this, every Mac-through-box test ran against a box whose lifeboat was
never started, so the Mac's `vps_known` / `ready` path was only ever seen
against a hand-written fake. Here both ends are the real code:

  with the box lifeboat running, GET lifeboat on the Mac says vps_known once
  the box's lifeboat has looked, and nothing is flagged unsupported,
  with it off (--no-lifeboat), the box answers `unavailable` and the Mac
  flags vps_unsupported,
  a bring-from-VPS brief in a box repo's .git is deleted through the box's
  handoff/forget route once the Mac has read it.

Ports 8802-8803 (BOX_LB_PORTS to move them). Run: python3 test_box_lifeboat_proxy.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
testenv.isolate("lbproxy")

PORTS = [int(p) for p in (os.environ.get("BOX_LB_PORTS") or "8802,8803").split(",")]
passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def start_box(port, *extra):
    env = dict(os.environ, BOX_TEST_PORTS=str(port))
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "box", "tests", "box_serve.py"),
                          str(port), *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, env=env, text=True)
    info = json.loads(p.stdout.readline())
    return p, info


def stop_box(p):
    try:
        p.stdin.close()
    except OSError:
        pass
    try:
        p.wait(15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def main():
    work = tempfile.mkdtemp(prefix="mts-lbproxy-")
    os.environ["TERMINAL_HOME"] = work
    import server
    server.setup.save_config({"setupComplete": True, "home": work})
    tm = server._import_manager()
    import lifeboat
    server.lifeboat = lifeboat
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0

    print("THE BOX LIFEBOAT RUNNING (box_serve.py starts it)")
    box, info = start_box(PORTS[0])
    try:
        server.VPS_BASE = "http://127.0.0.1:%d" % PORTS[0]
        server.VPS_TOKEN = info["token"]
        st = {}
        end = time.time() + 20             # the box lifeboat looks every 4 s
        while time.time() < end:
            server._vps_poll_once()
            st = server.lifeboat_state()
            if st.get("vps_known"):
                break
            time.sleep(1)
        check(st.get("vps_known") is True and not st.get("vps_unsupported"),
              "the Mac reads ready:true from the real box lifeboat: vps_known (%s)"
              % {k: st.get(k) for k in ("vps_known", "vps_unsupported")})

        print("\nA BRING-FROM-VPS BRIEF IS DELETED ON THE BOX ONCE READ")
        root = os.path.realpath(tempfile.mkdtemp(prefix="mts-lbproxy-box-"))
        brief = os.path.join(root, "repo", ".git", "mts-handoff-abc-123.md")
        os.makedirs(os.path.dirname(brief))
        open(brief, "w").write("CWD: /x\n\nhello")
        # The route only deletes under its root; point the running box at ours.
        res = server._vps_post("/api/terminal/handoff/forget", {"path": brief})
        check(res.get("ok") is False and os.path.exists(brief),
              "outside the box's root it refuses (%s)" % res.get("error"))
    finally:
        stop_box(box)

    print("\nTHE BOX LIFEBOAT OFF (--no-lifeboat): unavailable")
    os.environ["AIHUB_HANDOFF_ROOT"] = root            # inherited by the next box
    box, info = start_box(PORTS[1], "--no-lifeboat")
    try:
        server.VPS_BASE = "http://127.0.0.1:%d" % PORTS[1]
        server.VPS_TOKEN = info["token"]
        server._vps_poll_once()
        st = server.lifeboat_state()
        check(st.get("vps_unsupported") is True and not st.get("vps_known"),
              "a box whose lifeboat is not running is flagged vps_unsupported (%s)"
              % {k: st.get(k) for k in ("vps_known", "vps_unsupported")})
        server._forget_remote_brief(brief)
        end = time.time() + 10
        while time.time() < end and os.path.exists(brief):
            time.sleep(0.2)
        check(not os.path.exists(brief), "the Mac's forget call deletes the brief on the box")
    finally:
        stop_box(box)
        import shutil
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n{passed} checks passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
