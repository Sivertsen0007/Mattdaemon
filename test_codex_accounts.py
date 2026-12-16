#!/usr/bin/env python3
"""Codex accounts and continue-in (Claude <-> Codex), end to end on this Mac.

A scratch HOME (the real ~/.codex and ~/.claude are never touched), a fake
`codex` that answers `login status` per CODEX_HOME and records how it was
started, a fake `claude` that answers the handover prompt by writing a brief,
and real shells on a scratch tmux socket. It proves:

  a Codex account is a folder (~/.codex-<id>) with symlinks to the shared
  Codex set-up and its own login, names are checked, and remove deletes the
  folder but never the shared files,
  "+ New" lists every Codex account as its own agent,
  a session on an extra Codex account runs with that CODEX_HOME, and every
  Codex session can write the working folder and its Claude memory (--add-dir),
  continue-in asks the running Claude for a brief and opens Codex in the SAME
  folder on that brief, stamped as the Codex agent; the old session keeps
  running.

Run: python3 test_codex_accounts.py
"""
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("codexacc")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="mts-codexacc-"))
REAL_HOME = os.environ["HOME"]
os.environ["HOME"] = TMP
os.environ["MTS_CONFIG"] = os.path.join(TMP, "cfg", "mts-config.json")
WORK = os.path.join(TMP, "work folder")          # a space, on purpose
os.makedirs(WORK)
os.environ["TERMINAL_HOME"] = WORK
os.environ["HISTFILE"] = os.path.join(TMP, "bash_history")
BIN = os.path.join(TMP, "bin")
OUT = os.path.join(TMP, "out")
os.makedirs(BIN)
os.makedirs(OUT)

# Shared Codex set-up in the scratch ~/.codex, and a Claude memory folder for
# the working folder, as Claude names it.
CODEX = os.path.join(TMP, ".codex")
os.makedirs(os.path.join(CODEX, "skills"))
for f in ("config.toml", "AGENTS.md", "hooks.json"):
    with open(os.path.join(CODEX, f), "w") as fh:
        fh.write("# shared %s\n" % f)
import re  # noqa: E402
MEM = os.path.join(TMP, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", WORK), "memory")
os.makedirs(MEM)

with open(os.path.join(BIN, "codex"), "w") as f:
    # login status: signed in only when CODEX_HOME holds auth.json.
    # logout: removes it. Anything else: record args, CODEX_HOME and cwd, sit.
    f.write('#!/bin/sh\nH="${CODEX_HOME:-$HOME/.codex}"\n'
            'if [ "$1" = login ] && [ "$2" = status ]; then\n'
            '  [ -f "$H/auth.json" ] && { echo "Logged in using ChatGPT"; exit 0; }\n'
            '  echo "Not logged in"; exit 1; fi\n'
            'if [ "$1" = logout ]; then rm -f "$H/auth.json"; exit 0; fi\n'
            'if [ "$1" = login ]; then echo "{}" > "$H/auth.json"; echo signed-in; exit 0; fi\n'
            'for a in "$@"; do printf "[%%s]" "$a"; done > %s/codex.args.tmp\n'
            'printf %%s "${CODEX_HOME:-main}" > %s/codex.home; pwd > %s/codex.cwd\n'
            'mv %s/codex.args.tmp %s/codex.args\n'
            'printf "\\342\\200\\272 \\n"; exec sleep 120\n'
            % ((OUT,) * 5))
os.chmod(os.path.join(BIN, "codex"), 0o755)

with open(os.path.join(BIN, "claude"), "w") as f:
    # Draws Claude's caret, then answers the handover prompt like the real one:
    # writes the brief to the path it was given, then says DONE. Node, so the
    # pane's foreground command is an agent runtime, as a real Claude's is.
    f.write("#!/usr/bin/env node\n"
            "process.stdout.write('\\u276f \\n');\n"
            "let buf='';\n"
            "process.stdin.on('data', d => { buf += d; const m = buf.match(/handoff brief to (\\S+) so/);\n"
            "  if (m && /\\r|\\n/.test(buf)) { require('fs').writeFileSync(m[1], 'Build the widget.\\tNext: tests. $(not run)\\n');\n"
            "    process.stdout.write('DONE\\n'); buf=''; } });\n")
os.chmod(os.path.join(BIN, "claude"), 0o755)
os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "")

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def wait_for(fn, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return fn()


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def main():
    import setup
    import server
    tm = server._import_manager()
    setup._cache.pop("codexbin", None); setup._cache["bin"] = (0.0, None)
    try:
        print("CODEX ACCOUNTS ARE FOLDERS")
        check(setup.codex_binary() == os.path.join(BIN, "codex"), "the fake codex is the one found")
        accs = setup.codex_accounts()
        check([a["agent"] for a in accs] == ["codex"], "a fresh install has just the main Codex")
        check(not setup.codex_auth_state(force=True)["loggedIn"], "main is not signed in yet")
        r = setup.add_codex_account("Acme Ltd")
        acc_dir = os.path.join(TMP, ".codex-acme-ltd")
        check(r.get("ok") and os.path.isdir(acc_dir), "adding one creates ~/.codex-acme-ltd")
        check(all(os.path.islink(os.path.join(acc_dir, f))
                  for f in ("config.toml", "AGENTS.md", "hooks.json", "skills")),
              "it links back to the shared config, instructions, hooks and skills")
        check(not os.path.exists(os.path.join(acc_dir, "auth.json")), "but has no login of its own yet")
        check(not setup.add_codex_account("acme ltd").get("ok"), "a duplicate name is refused")
        check(not setup.add_codex_account("  ").get("ok"), "an empty name is refused")
        cmd = setup.codex_login_command(codex_home=acc_dir)
        check(cmd.startswith("CODEX_HOME=") and cmd.endswith(" login"), "its login runs with its own CODEX_HOME (%s)" % cmd)

        print("\nSIGN-IN FROM SETTINGS SIGNS IN THAT ACCOUNT")
        res = server.setup_start_login(account_id="acme-ltd", provider="codex")
        check(res.get("ok"), "the Codex sign-in opens a session")
        ok = wait_for(lambda: os.path.isfile(os.path.join(acc_dir, "auth.json")), 10)
        check(ok, "and the login lands in that account's folder, not ~/.codex")
        check(not os.path.isfile(os.path.join(CODEX, "auth.json")), "main stays as it was")
        setup.forget_codex_auth_cache()
        st = {(a["provider"], a["id"]): a for a in setup.accounts_state(force=True)}
        check(st[("codex", "acme-ltd")]["loggedIn"] and not st[("codex", "main")]["loggedIn"],
              "Settings sees exactly which Codex account is signed in")
        check(("claude", "main") in st, "Claude accounts are listed next to them")
        tm._tmux("kill-session", "-t", tm._sname(res["sid"]))

        print("\n+ NEW LISTS EVERY CODEX ACCOUNT")
        names = [a["name"] for a in tm.agent_list()]
        check("codex" in names and "codex-acme-ltd" in names, "codex and codex-acme-ltd (%s)" % names)

        print("\nA CODEX SESSION GETS THE ACCOUNT, THE WORKING FOLDER AND THE MEMORY")
        s = tm.start_session(name="acme codex", cwd=WORK, autostart=True, agent="codex-acme-ltd",
                             brief="hello")
        args = wait_for(lambda: read(os.path.join(OUT, "codex.args")))
        check(read(os.path.join(OUT, "codex.home")) == acc_dir, "it runs with CODEX_HOME=%s" % acc_dir)
        check(args and "[--add-dir][%s]" % WORK in args and "[--add-dir][%s]" % MEM in args,
              "it may write the working folder and its Claude memory (%r)" % args)
        check(args and args.endswith("[--][hello]"), "the brief still comes after --")
        tm._tmux("kill-session", "-t", tm._sname(s["session"]["id"]))
        os.remove(os.path.join(OUT, "codex.args"))

        print("\nCONTINUE IN CODEX: SAME FOLDER, ON CLAUDE'S BRIEF")
        cl = tm.start_session(name="widget", cwd=WORK, autostart=True, agent="claude")
        csid = cl["session"]["id"]
        cmd_seen = wait_for(lambda: next((x.get("cmd") for x in tm.list_sessions()["sessions"]
                                          if x["id"] == csid and x.get("cmd") not in ("bash", "zsh", "sh", "")), None), 8)
        print("    (the fake claude shows as %r in the pane)" % cmd_seen)
        res = server.continue_in_agent(csid, "codex")
        check(res.get("ok") and res.get("briefed"), "continue-in returns a briefed session (%s)" % res.get("error"))
        args = wait_for(lambda: read(os.path.join(OUT, "codex.args")), 15) or ""
        check(read(os.path.join(OUT, "codex.cwd")).strip() == WORK, "Codex opens in the same folder")
        check("Build the widget.\tNext: tests. $(not run)" in args,
              "with Claude's brief, tab and $(...) intact")
        check("handed over from another session on this same Mac" in args, "and told where it came from")
        check(read(os.path.join(OUT, "codex.home")) == "main", "on the main Codex account")
        new = res["session"]["id"]
        sess = {x["id"]: x for x in tm.list_sessions()["sessions"]}
        check(sess.get(new, {}).get("agent") == "codex", "the new row is stamped as Codex")
        check(csid in sess, "the Claude session keeps running")
        check(not [f for f in os.listdir("/tmp") if f.startswith("mts-handoff-%s" % csid)],
              "no brief file is left in /tmp")
        bad = server.continue_in_agent(csid, "codex-nope")
        check(not bad.get("ok") and "unknown agent" in bad.get("error", ""), "an unknown account is refused")

        print("\nREMOVE")
        r = setup.remove_codex_account("acme-ltd")
        check(r.get("ok") and not os.path.exists(acc_dir), "remove deletes ~/.codex-acme-ltd")
        check(all(os.path.isfile(os.path.join(CODEX, f)) for f in ("config.toml", "AGENTS.md", "hooks.json")),
              "and the shared files it linked to are untouched")
        check(not setup.remove_codex_account("main").get("ok"), "the main Codex cannot be removed")
    finally:
        tm._tmux("kill-server")
        os.environ["HOME"] = REAL_HOME
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\nAll {passed} checks passed." if not failed
          else f"\n{failed} of {passed + failed} checks FAILED.")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
