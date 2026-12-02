#!/usr/bin/env python3
"""scripts/export-public.sh and scripts/secretscan.py, on scratch repos.

A small "private branch" repo (with box/, .claude/, an audit folder and the
real scripts/) and a "public" clone of a bare origin are made in a temp folder;
the real ~/Documents/Mattdaemon is never touched. It proves:

  the scanner flags tokens, keys, Bearer values, literal DASHBOARD_TOKENs in
    every form, token= and ?token=, unquoted passwords, e-mail addresses and
    /Users/<name> paths, and lets the obvious placeholders through,
  a dry run changes nothing in the public clone,
  only the paths in scripts/public-paths go through: the private ones are
    taken out (and listed only when they were there), and a path on neither
    list stops the export, at the top level and under audit/,
  the private list ends up in the public .gitignore,
  a symlink that is absolute, points outside the tree or into a private path
    stops the export; one inside the public tree goes through,
  a failing test run stops the export,
  the commit message carries counts only, never a private commit subject; it
    is secret-scanned; --apply needs --message FILE or --message-reviewed,
  --apply makes exactly one commit on the public main and never pushes; a
    second export then finds nothing to do,
  --apply refuses a public clone with uncommitted files,
  a detached HEAD is named as such.

Run: python3 test_export_public.py
"""
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import testenv  # noqa: E402
testenv.isolate("export")
sys.path.insert(0, os.path.join(HERE, "scripts"))
import secretscan  # noqa: E402

passed = failed = 0


def check(cond, label):
    global passed, failed
    passed, failed = (passed + 1, failed) if cond else (passed, failed + 1)
    print(("  ✓ " if cond else "  ✗ ") + label)


G = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
FAKE_TESTS = '#!/bin/bash\necho "fake suite ran in $PWD" >> "$FAKE_LOG"\n' \
             '[ -n "${FAKE_TESTS_FAIL:-}" ] && { echo "================ summary ================"; ' \
             'echo "FAIL  test_x"; exit 1; }\necho "================ summary ================"\n' \
             'echo "passed 1   failed 0   skipped 0"\nexit 0\n'
# Planted values are put together at run time, so this file itself never
# carries one for the scan of the real tree to trip over.
TOK = "TOK" + "EN"
REAL = "9f3kD82hQm1xP0aZ7vB4"
PROBE = "Zq8vR2mK9pL4" + "xT7wN3bY6cH1"
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def box_text(tag, n=40):
    """A private file's worth of distinctive lines."""
    return "".join("%s_step_%02d = compute_%s(%d, 'value %d of the %s file')\n" % (tag, i, tag, i, i * 7, tag)
                   for i in range(n))


def sh(cmd, cwd, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=300)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def test_scanner():
    print("\nTHE SECRET SCAN, LINE BY LINE")
    bad = {
        "GitHub token": "x = '%s'" % GHP,
        "private key": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "Anthropic key": "key = sk-" + "ant-api03-abcDEF123456ghiJKL789",
        "the dashboard token with =": "DASHBOARD_" + TOK + "=" + REAL,
        "e-mail": "mail me at " + "someone.real" + "@" + "gmail.com",
        "home folder": "open('/" + "Users/" + "jsmith/Documents/x')",
        "dashed home folder": "'/private/tmp/claude-501/-" + "Users-" + "jsmith-Documents-AI-Hub/'",
        "token field": '"token": "' + "Zx81Kq0pLm3Nw7Rt5Yv2Bc9Df4" + '"',
        "Bearer in code": 'curl -H "Authorization: Bear' + 'er abcdEFGH1234ijklMNOP5678" https://x',
        "Bearer in a comment": "# Authorization: Bear" + "er abcdEFGH1234ijklMNOP5678",
        'os.environ[the dashboard token] = "x"': 'os.environ["DASHBOARD_' + TOK + '"] = "x"',
        'setdefault(the dashboard token, "x")': 'env.setdefault("DASHBOARD_' + TOK + '", "x")',
        "unquoted token=": "tok" + "en=a8f9c2e1d4b7f6e5 python3 server.py",
        "?token= in a URL": "https://hub.example.org/api/sessions?tok" + "en=a8f9c2e1d4b7",
        "&token= in a URL": "https://hub.example.org/api?a=1&tok" + "en=Q81kz0aPLm",
        "password: unquoted": "pass" + "word: hunter2isme",
        # Only a value that is ALL placeholder is let through, not one that
        # merely contains a placeholder word.
        "a token containing 'example'": "DASHBOARD_" + TOK + "=example" + REAL,
        "a field containing 'fake'": '"token": "fake' + "Zx81Kq0pLm3Nw7Rt5Yv2Bc9" + '"',
        "a password containing 'xxx'": "pass" + "word: xxx-hunter22",
        "a Bearer containing 'dummy'": "Authorization: Bear" + "er dummy0aZ7vB4kD82hQm1xP",
        "a URL token containing 'simtoken'": "https://hub.example.org/?tok" + "en=simtoken9f3kD82h",
        # The verifier's probes: a shell or angle form with a literal inside.
        "${NAME:-literal}": 'DASHBOARD_' + TOK + '="${DASHBOARD_' + TOK + ':-' + PROBE + '}"',
        "$(echo literal)": "DASHBOARD_" + TOK + "=$(echo " + PROBE + ")",
        "Bearer $(echo literal)": 'curl -H "Authorization: Bear' + 'er $(echo ' + PROBE + ')"',
        "token=$(echo literal)": "tok" + "en=$(echo " + PROBE + ") python3 server.py",
        "?token=$(echo literal)": "https://hub.example.org/?tok" + "en=$(echo " + PROBE + ")",
        "api_key = \"<20+ random>\"": 'api_' + 'key = "<' + PROBE + '>"',
        "password: ${P:-literal}": "pass" + "word: ${P:-" + PROBE + "}",
    }
    for what, line in bad.items():
        check(secretscan.scan_line(line), "flags %s" % what)
    good = [
        '"token": "PUT_DASHBOARD_TOKEN_HERE",',
        "DASHBOARD_TOKEN=$DASHBOARD_TOKEN",
        "DASHBOARD_TOKEN=<your token>",
        "DASHBOARD_TOKEN=simtoken",
        'os.environ["DASHBOARD_TOKEN"] = "${DASHBOARD_TOKEN}"',
        'env.setdefault("DASHBOARD_TOKEN", "xxx")',
        'os.environ.get("DASHBOARD_TOKEN", "")',
        'return {"Authorization": "Bearer " + VPS_TOKEN}',
        "# Authorization: Bearer <token>",
        "Authorization: Bearer ${DASHBOARD_TOKEN}",
        "https://hub.example.org/api/sessions?token=<token>",
        "https://hub.example.org/api?token=${TOKEN}",
        "token=simtoken python3 server.py",
        "token = cfg.get('token')",
        "password: ${PASSWORD}",
        "DASHBOARD_TOKEN=$(cat ~/.config/token)",
        'DASHBOARD_TOKEN="${DASHBOARD_TOKEN}"',
        'DASHBOARD_TOKEN="${DASHBOARD_TOKEN:-}"',
        "Authorization: Bearer $(cat ~/.config/token)",
        "token=$(security find-generic-password -s mattdaemon -w) python3 server.py",
        'api_key = "<your api key>"',
        "DASHBOARD_TOKEN=dummy",
        "DASHBOARD_TOKEN=example",
        "DASHBOARD_TOKEN=$(cat ~/.secret)",
        "token=xxxx python3 server.py",
        "password: example",
        "password: <your password>",
        "user, password = base64.b64decode(auth[6:]).decode().split(':', 1)",
        "sed -n 's/^password=//p'",
        "git config user.email t@example.invalid",
        "contact ml@example.com",
        '["node", "/Users/x/.local/bin/claude"]',
        "~/Documents/Mattdaemon and /home/aihub/AI-Hub",
        "-----BEGIN CERTIFICATE-----",
        "x = '%s'  # secretscan: allow" % GHP,
    ]
    for line in good:
        check(not secretscan.scan_line(line), "lets through: %s" % line[:62])


def main():
    test_scanner()
    work = tempfile.mkdtemp(prefix="mts-export-")
    try:
        priv = os.path.join(work, "private")
        bare = os.path.join(work, "origin.git")
        pub = os.path.join(work, "public")
        log = os.path.join(work, "log")
        os.makedirs(priv)
        # The "public" history: what is on GitHub today.
        sh(["git", "init", "-q", "--bare", bare], work)
        seed = os.path.join(work, "seed")
        os.makedirs(seed)
        write(os.path.join(seed, "server.py"), "print('v1')\n")
        write(os.path.join(seed, ".gitignore"), "dist/\n")
        write(os.path.join(seed, "hooks", "install.sh"), "echo hooks\n")
        write(os.path.join(seed, "static", "index.html"), "<p>app</p>\n")
        write(os.path.join(seed, "macapp", "build.sh"), "echo build\n")
        sh(["git", "init", "-q", "-b", "main"], seed)
        sh(G + ["add", "-A"], seed)
        sh(G + ["commit", "-qm", "public start"], seed)
        sh(["git", "remote", "add", "origin", bare], seed)
        sh(["git", "push", "-q", "origin", "main"], seed)
        sh(["git", "clone", "-q", bare, pub], work)
        bare_head = sh(["git", "rev-parse", "main"], bare).stdout.strip()

        # The private branch: the same files, newer, plus the private ones.
        # The real scripts/ come along, so the real lists are what is tested.
        shutil.copytree(os.path.join(HERE, "scripts"), os.path.join(priv, "scripts"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        # The sibling list is private (not in the public tree): the scratch
        # branch gets its own, with the one pair this test relies on.
        write(os.path.join(priv, "scripts", "box-siblings"), "server.py   box/*shared/server.py\n")
        write(os.path.join(priv, "server.py"), "print('v2')\n")
        write(os.path.join(priv, ".gitignore"), "dist/\n")
        write(os.path.join(priv, "run-tests.sh"), FAKE_TESTS)
        os.chmod(os.path.join(priv, "run-tests.sh"), 0o755)
        write(os.path.join(priv, "hooks", "install.sh"), "echo hooks\n")
        write(os.path.join(priv, "static", "index.html"), "<p>app</p>\n")
        write(os.path.join(priv, "macapp", "build.sh"), "echo build\n")
        for f, tag in (("box/deploy-box.sh", "deploy"), ("box/shared/server.py", "srv"),
                       ("box/hooks/webterm-state.sh", "hook"), ("box/SOURCE.md", "src"),
                       ("box/README.md", "readme")):
            write(os.path.join(priv, f), box_text(tag, 80 if tag == "srv" else 40))
        write(os.path.join(priv, ".claude", "RULES.md"), box_text("rules"))
        write(os.path.join(priv, ".claude", "agents", "a.md"), "agent\n")
        write(os.path.join(priv, "audit", "2026-11-27-final-sweep", "r.md"), "report\n")
        write(os.path.join(priv, "audit", "2026-08-04-stability-audit.html"), "<p>public audit</p>\n")
        write(os.path.join(priv, "test_scroll_vps_oldbox.py"), "print('private test')\n")
        sh(["git", "init", "-q", "-b", "stability/v0.4"], priv)
        sh(G + ["add", "-A"], priv)
        sh(G + ["commit", "-qm", "server v2, see the box at vps-dev for SECRET-SUBJECT"], priv)
        env = dict(os.environ, FAKE_LOG=log, MATTDAEMON_PUBLIC_CLONE=pub,
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        script = os.path.join(priv, "scripts", "export-public.sh")

        def export(*args, **extra):
            return sh(["bash", script] + list(args), priv, dict(env, **extra))

        def pub_head():
            return sh(["git", "rev-parse", "HEAD"], pub).stdout.strip()

        def commit(msg="change"):
            sh(G + ["add", "-A"], priv)
            sh(G + ["commit", "-qm", msg], priv)

        def undo():
            sh(G + ["reset", "-q", "--hard", "HEAD~1"], priv)

        start = pub_head()

        print("\nA DRY RUN")
        r = export()
        out = r.stdout + r.stderr
        check(r.returncode == 0, "succeeds (%s)" % out.strip()[-200:])
        check(pub_head() == start and sh(["git", "status", "--porcelain"], pub).stdout == "",
              "the public clone is untouched")
        check("M\tserver.py" in out and "A\tscripts/export-public.sh" in out, "shows what changes")
        changed = [l.split("\t", 1)[1] for l in out.splitlines() if "\t" in l]
        check(changed and not any(c.startswith(("box/", ".claude/", "audit/2026-11-27"))
                                  or c == "test_scroll_vps_oldbox.py" for c in changed),
              "and no private path is in it (%s)" % changed)
        check("Private paths removed: .claude audit/2026-11-27-final-sweep box scripts/box-siblings test_scroll_vps_oldbox.py\n"
              in out, "it names the private paths it took out, only those that were there")
        check("audit/2026-08-04-stability-audit.html" in out, "the one public audit file still goes")
        check("M\t.gitignore" in out, "the .gitignore changes (it gains the private list)")
        check(os.path.exists(log) and "fake suite ran" in open(log).read(), "the test suite ran")
        check("on branch" not in out and "Exporting stability/v0.4 @ " in out, "it names the branch")
        check("Exported-From: " in out and "files changed" in out, "the commit message is shown")
        check("SECRET-SUBJECT" not in out and "vps-dev" not in out,
              "and carries no private commit subject")
        draft = [l.split("--message ", 1)[1].strip() for l in out.splitlines() if "--apply --message /" in l]
        check(draft and os.path.isfile(draft[0]), "the draft message is in a file it names")

        print("\nONLY WHAT public-paths ALLOWS")
        write(os.path.join(priv, "newthing.py"), "print('new')\n")
        commit()
        r = export("--skip-tests")
        check(r.returncode != 0 and "new path newthing.py: add it to scripts/public-paths or "
              "scripts/private-paths" in r.stderr, "a new top-level file stops it (%s)"
              % r.stderr.strip().splitlines()[:1])
        undo()
        write(os.path.join(priv, "audit", "2026-12-01-notes.md"), "notes\n")
        commit()
        r = export("--skip-tests")
        check(r.returncode != 0 and "new path audit/2026-12-01-notes.md" in r.stderr,
              "a new file under audit/ stops it too")
        undo()
        sh(G + ["rm", "-rq", ".claude"], priv)
        sh(G + ["commit", "-qm", "no agents"], priv)
        r = export("--skip-tests")
        check(r.returncode == 0 and "Private paths removed: audit/2026-11-27-final-sweep box "
              "scripts/box-siblings test_scroll_vps_oldbox.py\n" in r.stdout, "a private path that is not there is not listed")
        undo()

        print("\nEVERY NEW FILE IS APPROVED BY NAME")
        write(os.path.join(priv, "hooks", "extra.sh"), "echo a new public hook helper\n")
        commit()
        r = export("--skip-tests")
        check(r.returncode != 0 and "hooks/extra.sh   <- not in scripts/public-paths" in r.stdout
              and "not approved" in r.stderr, "a new file in an allowed folder is listed and refused")
        check("   scripts/fingerprint.py\n" in r.stdout, "the new files that are listed by name are shown too")
        r = export("--skip-tests", "--approve-new")
        check(r.returncode == 0 and "approved with --approve-new: hooks/extra.sh" in r.stdout,
              "--approve-new lets it through, after printing the list")
        undo()

        print("\nTHE VERIFIER'S FIVE-FILE BYPASS: BOX FILES COPIED INTO ALLOWED FOLDERS")
        bypass = (("scripts/helper_server.py", "box/shared/server.py"),
                  ("static/deploy.sh", "box/deploy-box.sh"),
                  ("hooks/webterm-state-box.sh", "box/hooks/webterm-state.sh"),
                  ("macapp/NOTES.md", "box/SOURCE.md"),
                  ("static/.claude/RULES.md", ".claude/RULES.md"))
        for dst, src in bypass:
            os.makedirs(os.path.dirname(os.path.join(priv, dst)), exist_ok=True)
            shutil.copy(os.path.join(priv, src), os.path.join(priv, dst))
        commit("five copies")
        r = export("--skip-tests")
        check(r.returncode != 0 and "nothing was exported" in r.stderr and pub_head() == start,
              "all five together: refused (%s)" % r.stderr.strip().splitlines()[-1:])
        r = export("--skip-tests", "--approve-new")
        out = r.stdout + r.stderr
        check(r.returncode != 0, "refused even with --approve-new")
        check("new path scripts/helper_server.py" in out or "helper_server.py is a copy" in out,
              "scripts/helper_server.py: refused (scripts/ takes only listed files)")
        undo()
        for dst, src in bypass[1:4]:
            os.makedirs(os.path.dirname(os.path.join(priv, dst)), exist_ok=True)
            shutil.copy(os.path.join(priv, src), os.path.join(priv, dst))
        commit("three copies")
        r = export("--skip-tests", "--approve-new")
        for dst, src in bypass[1:4]:
            check(r.returncode != 0 and ("%s is a copy of the private %s" % (dst, src)) in r.stderr,
                  "%s: refused as a copy of %s" % (dst, src))
        undo()
        os.makedirs(os.path.join(priv, "static", ".claude"), exist_ok=True)
        shutil.copy(os.path.join(priv, ".claude", "RULES.md"), os.path.join(priv, "static", ".claude", "RULES.md"))
        os.makedirs(os.path.join(priv, "hooks", "box"), exist_ok=True)
        write(os.path.join(priv, "hooks", "box", "x.sh"), "echo nested box\n")
        commit("nested private folders")
        r = export("--skip-tests", "--approve-new", "--keep")
        kept = [l.split("kept: ", 1)[1].strip() for l in r.stdout.splitlines() if "kept: " in l]
        check(r.returncode == 0 and "static/.claude" in r.stdout and "hooks/box" in r.stdout,
              "a .claude/ or box/ folder at any depth is taken out (%s)"
              % [l for l in r.stdout.splitlines() if "removed" in l])
        check(kept and not os.path.exists(os.path.join(kept[0], "static", ".claude"))
              and not os.path.exists(os.path.join(kept[0], "hooks", "box")), "and is not in the exported tree")
        if kept:
            shutil.rmtree(os.path.dirname(kept[0]), ignore_errors=True)
        undo()

        print("\nPART COPIES, WHITESPACE, AND WHAT IS ALLOWED")
        lines = box_text("srv", 80).splitlines(True)
        write(os.path.join(priv, "hooks", "part.py"), "# my own helper\nx = 1\n" + "".join(lines[5:30]) + "y = 2\n")
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode != 0 and "hooks/part.py shares 20+ lines" in r.stderr,
              "25 lines lifted out of a private file: refused (%s)" % r.stderr.strip().splitlines()[:1])
        undo()
        write(os.path.join(priv, "hooks", "reindented.py"), "".join("    " + l.replace(" = ", "=") for l in lines))
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode != 0 and "reindented.py is a copy (whitespace aside)" in r.stderr,
              "the same file re-indented: refused")
        undo()
        write(os.path.join(priv, "hooks", "few.py"), "".join(lines[:10]) + "z = 3\n")
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode == 0, "10 shared lines are not a block: let through")
        undo()
        write(os.path.join(priv, "server.py"), "print('v2')\n" + "".join(box_text("srv", 80).splitlines(True)[:30]))
        commit()
        r = export("--skip-tests")
        check(r.returncode == 0, "server.py taking 30 lines of its box sibling's code (scripts/box-siblings): "
              "let through (%s)" % r.stderr.strip()[-120:])
        undo()
        write(os.path.join(priv, "server.py"), "print('v2')\n" + box_text("srv", 80))
        commit()
        r = export("--skip-tests")
        check(r.returncode != 0 and "server.py brings 80 lines that are only in its box sibling" in r.stderr
              and "limit for one export is 50" in r.stderr,
              "the whole box server.py appended to server.py: refused, with the count (%s)"
              % r.stderr.strip().splitlines()[:1])
        r = export("--skip-tests", "--sibling-lines", "100")
        check(r.returncode == 0, "--sibling-lines 100, after reading them, lets that one export through")
        undo()
        write(os.path.join(priv, "terminal_manager.py"), box_text("srv"))
        write(os.path.join(seed, "terminal_manager.py"), "pass\n")
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode != 0 and "terminal_manager.py" in r.stderr and "box/shared/server.py" in r.stderr,
              "a sibling may share only with ITS pair, not with another private file")
        undo()

        print("\nSYMLINKS")
        for name, target, why in (("abs-link", "/etc/hosts", "absolute"),
                                  ("out-link", "../../outside.txt", "outside the tree"),
                                  ("box-link", "../box/deploy-box.sh", "a private path")):
            os.symlink(target, os.path.join(priv, "hooks", name))
            commit()
            r = export("--skip-tests", "--approve-new")
            check(r.returncode != 0 and "hooks/" + name in r.stderr and "nothing was exported" in r.stderr,
                  "a symlink into %s stops it (%s)" % (why, r.stderr.strip().splitlines()[:1]))
            undo()
        os.symlink("../" + "Users/" + "jsmith/x", os.path.join(priv, "hooks", "name-link"))
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode != 0 and "home folder" in r.stderr, "a symlink target is scanned like a line")
        undo()
        os.symlink("../server.py", os.path.join(priv, "hooks", "ok-link"))
        commit()
        r = export("--skip-tests", "--approve-new")
        check(r.returncode == 0, "a symlink to a public file inside the tree goes through")
        undo()

        print("\nTHE SCAN STOPS IT")
        for name, text in (("hooks/token.py", "T = '%s'\n" % GHP),
                           ("hooks/notes.md", "/" + "Users/" + "jsmith/Documents/thing\n"),
                           ("hooks/mail.txt", "ask " + "someone.real" + "@" + "gmail.com\n"),
                           ("hooks/curl.sh", "curl -H 'Authorization: Bear" + "er abcdEFGH1234ijklMNOP5678'\n")):
            write(os.path.join(priv, name), text)
            commit()
            r = export("--skip-tests", "--approve-new")
            check(r.returncode != 0 and name in r.stderr and "nothing was exported" in r.stderr,
                  "%s: refused, naming the file (%s)" % (name, r.stderr.strip().splitlines()[0][:70]))
            undo()
        write(os.path.join(priv, "box", "secret.env"), "DASHBOARD_" + TOK + "=" + REAL + "\n")
        commit("private secret")
        r = export("--skip-tests")
        check(r.returncode == 0, "a secret inside a private path is never exported, so never flagged")

        print("\nFAILING TESTS STOP IT")
        r = export(FAKE_TESTS_FAIL="1")
        check(r.returncode != 0 and "tests failed" in r.stderr, "refused (%s)" % r.stderr.strip()[-90:])
        check(pub_head() == start, "the public clone is untouched")

        print("\nTHE COMMIT MESSAGE")
        r = export("--apply", "--skip-tests")
        check(r.returncode != 0 and "--message-reviewed" in r.stderr and pub_head() == start,
              "--apply alone is refused: the message must be settled first")
        bad = os.path.join(work, "bad.msg")
        write(bad, "Public export\n\nWith the token %s for the box\n" % GHP)
        r = export("--apply", "--skip-tests", "--message", bad)
        check(r.returncode != 0 and "commit message" in r.stderr and pub_head() == start,
              "a message with a secret in it is refused (%s)" % r.stderr.strip()[-80:])

        print("\n--apply")
        write(os.path.join(pub, "stray.txt"), "x\n")
        r = export("--apply", "--skip-tests", "--message-reviewed")
        check(r.returncode != 0 and "untracked" in r.stderr, "refuses a public clone with stray files")
        os.remove(os.path.join(pub, "stray.txt"))
        good = os.path.join(work, "good.msg")
        write(good, "Release prep: scroll and dots fixes\n\nWritten for the public by hand.\n")
        r = export("--apply", "--skip-tests", "--message", good)
        check(r.returncode == 0, "succeeds with --message FILE (%s)" % (r.stderr.strip()[-200:]))
        n = sh(["git", "rev-list", "--count", start + "..HEAD"], pub).stdout.strip()
        check(n == "1", "exactly one new commit on the public main (%s)" % n)
        msg = sh(["git", "log", "-1", "--format=%B"], pub).stdout
        priv_head = sh(["git", "rev-parse", "HEAD"], priv).stdout.strip()
        check(msg.startswith("Release prep: scroll and dots fixes") and "Exported-From: " + priv_head in msg,
              "it carries the edited message, plus the Exported-From line")
        files = sh(["git", "ls-files"], pub).stdout.split()
        check("server.py" in files and not any(f.startswith(("box/", ".claude/", "audit/2026-11-27"))
                                               or f == "test_scroll_vps_oldbox.py" for f in files),
              "the private paths are not in it (%s)" % files)
        gi = open(os.path.join(pub, ".gitignore")).read()
        listed = [l.strip() for l in open(os.path.join(HERE, "scripts", "private-paths"))
                  if l.strip() and not l.startswith("#")]
        check(all(p in gi.splitlines() for p in listed) and "dist/" in gi,
              "the public .gitignore holds the branch's lines plus every private path")
        check(open(os.path.join(pub, "server.py")).read() == "print('v2')\n"
              and sh(["git", "status", "--porcelain"], pub).stdout == "",
              "the working dir has the new files and nothing is left uncommitted")
        check(sh(["git", "rev-parse", "main"], bare).stdout.strip() == bare_head, "nothing was pushed")
        r = export("--skip-tests")
        check(r.returncode == 0 and "No difference" in r.stdout, "a second export finds nothing to do")

        print("\nA DETACHED HEAD")
        write(os.path.join(priv, "server.py"), "print('v3')\n")
        commit("server v3")
        sh(["git", "checkout", "-q", "--detach"], priv)
        r = export("--skip-tests", "--apply", "--message-reviewed")
        sha = sh(["git", "rev-parse", "--short=9", "HEAD"], priv).stdout.strip()
        check(r.returncode == 0 and ("Exporting detached HEAD @ %s" % sha) in r.stdout,
              "is named as one (%s)" % r.stdout.splitlines()[:1])
        msg = sh(["git", "log", "-1", "--format=%B"], pub).stdout
        check(msg.startswith("Public export: 1 files changed") and "server v3" not in msg,
              "and --message-reviewed takes the counts-only message (%s)" % msg.splitlines()[:1])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\nAll %d checks passed." % passed if not failed
          else "\n%d of %d checks FAILED." % (failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
