#!/usr/bin/env python3
"""Worktree groups clean up after themselves, and never leak the seeded .env.

Throwaway repos in a temp folder, real shells on a scratch tmux socket. It
proves:

  the .env symlinks a new checkout is seeded with do not make it dirty, so an
  untouched group is removed without a "you will lose changes" refusal,
  Finish never commits them (the symlink would push the Mac path of the
  secrets file), and a commit that worked is reported when the push fails,
  removing a group whose folder was deleted by hand cleans git's metadata, so
  its branch is no longer "checked out" and can be pruned,
  the stale sweep never offers a branch the main checkout, or any worktree
  made by hand elsewhere, is on,
  a lifeboat restore of a session whose worktree folder is gone fails with a
  reason instead of starting the agent in the main checkout.

Run: python3 test_worktree_hygiene.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("wthygiene")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="mts-wthyg-"))
os.environ["MTS_WORKTREE_ROOT"] = os.path.join(TMP, "worktrees")
os.environ["MTS_REPO_ROOTS"] = TMP           # discovery never leaves the scratch folder
os.environ["TERMINAL_HOME"] = TMP

import terminal_manager as tm  # noqa: E402
import terminal_worktree as tw  # noqa: E402
import lifeboat  # noqa: E402

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)


def make_repo(name):
    repo = os.path.join(TMP, name)
    os.makedirs(os.path.join(repo, "shared"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    open(os.path.join(repo, "README"), "w").write("hi\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "initial")
    # Untracked config and NO .gitignore entry for it: the case that leaked.
    open(os.path.join(repo, ".env"), "w").write("TOKEN=secret\n")
    open(os.path.join(repo, "shared", ".env"), "w").write("OTHER=secret\n")
    return repo


GLOBAL_BEFORE = subprocess.run(["git", "config", "--global", "--list"],
                               capture_output=True, text=True).stdout


def main():
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0
    assert tm.TMUX_SOCKET == SOCKET
    repo = make_repo("demo")
    tm.START_DIR = repo
    try:
        print("SEEDED .env SYMLINKS ARE NOT WORK")
        r = tm.create_worktree_group("Leak", base="main", count=1)
        check(r.get("ok"), "a group is created (%s)" % r.get("error"))
        wid = r["worktree"]["id"]
        path = r["worktree"]["path"]
        check(sorted(r["worktree"]["seeded"]) == [".env", "shared/.env"],
              "both .env files are seeded (%s)" % r["worktree"]["seeded"])
        st = tm.worktree_status(wid)
        check(st.get("dirty") == 0, "a fresh group is not dirty (dirty=%s)" % st.get("dirty"))
        check(tw.is_dirty(wid) is False, "and the removal guard agrees")
        rm = tm.remove_worktree_group(wid)
        check(rm.get("ok") and not rm.get("dirty"),
              "an untouched group is removed without a 409 (%s)" % rm)

        print("\nA PLAIN git add -A IN THE WORKTREE")
        excl_before = open(os.path.join(repo, ".git", "info", "exclude")).read() \
            if os.path.exists(os.path.join(repo, ".git", "info", "exclude")) else None
        r = tm.create_worktree_group("Typed", base="main", count=1)
        wid, path = r["worktree"]["id"], r["worktree"]["path"]
        open(os.path.join(path, "mine.txt"), "w").write("typed by hand\n")
        git(path, "add", "-A")
        c = git(path, "commit", "-qm", "by hand")
        tree = git(path, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        check(c.returncode == 0 and "mine.txt" in tree and ".env" not in tree
              and "shared/.env" not in tree,
              "git add -A && git commit never takes the seeded .env (%s)" % tree)
        check(git(path, "status", "--porcelain").stdout.strip() == "",
              "and plain git status in the worktree is clean")
        check(git(repo, "status", "--porcelain").stdout.count(".env") >= 1,
              "the main checkout still shows its own untracked .env (nothing hidden there)")
        now_excl = open(os.path.join(repo, ".git", "info", "exclude")).read() \
            if os.path.exists(os.path.join(repo, ".git", "info", "exclude")) else None
        check(now_excl == excl_before, "the repo's .git/info/exclude is untouched")
        scopes = git(path, "config", "--list", "--show-scope").stdout
        glob_now = subprocess.run(["git", "config", "--global", "--list"],
                                  capture_output=True, text=True).stdout
        check("worktree\tcore.excludesfile=" in scopes and glob_now == GLOBAL_BEFORE,
              "the exclude is a per-worktree setting; global config is unchanged")
        tm.remove_worktree_group(wid, force=True)

        print("\nPARALLEL CREATES IN ONE REPO ALL GET THE EXCLUDE (final sweep N1)")
        import threading
        par = make_repo("par")
        made, errs = [], []

        def mk(i):
            try:
                made.append(tw.create("par %d" % i, "main", par))
            except Exception as e:      # noqa: BLE001
                errs.append(repr(e))
        th = [threading.Thread(target=mk, args=(i,)) for i in range(6)]
        [t.start() for t in th]
        [t.join() for t in th]
        dirty = [(w["id"], git(w["path"], "status", "--porcelain").stdout.strip()) for w in made]
        check(len(made) == 6 and not errs and all(not d for _, d in dirty)
              and not any(w.get("warning") for w in made),
              "6 parallel creates: every worktree's git status is clean (%s %s)"
              % ([d for d in dirty if d[1]], errs))
        locked = make_repo("locked")
        lockf = os.path.join(locked, ".git", "config.lock")
        open(lockf, "w").close()            # another writer holds git's config lock
        box = []
        t = threading.Thread(target=lambda: box.append(tw.create("lk", "main", locked)))
        t.start()
        time.sleep(0.5)
        os.remove(lockf)
        t.join(30)
        w = box[0] if box else {}
        check(w and not w.get("warning")
              and git(w["path"], "status", "--porcelain").stdout.strip() == "",
              "a config write that meets another writer's lock is retried, then verified (%s)"
              % (w.get("warning") if w else "no worktree"))


        # `git worktree add` that lands while .git/config is being replaced fails
        # with "failed to read .git/config": retried once.
        import types as _types
        real_git = tw._git
        hits = []

        def flaky(*a, **k):
            if a[:2] == ("worktree", "add") and not hits:
                hits.append(a)
                return _types.SimpleNamespace(returncode=128, stdout="",
                                              stderr="fatal: failed to read .git/config\n")
            return real_git(*a, **k)
        tw._git = flaky
        try:
            fw = tw.create("flaky add", "main", par)
        finally:
            tw._git = real_git
        check(hits and os.path.isdir(fw["path"]), "a worktree add that could not read .git/config is retried once and works")

        print("\nFINISH: NEVER THE SYMLINKS, AND AN HONEST PUSH FAILURE")
        r = tm.create_worktree_group("Work", base="main", count=1)
        wid, path = r["worktree"]["id"], r["worktree"]["path"]
        open(os.path.join(path, "feature.txt"), "w").write("real work\n")
        fin = tm.finish_worktree(wid, "add feature", open_pr=False)
        tree = git(path, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        check("feature.txt" in tree, "the real work is committed")
        check(".env" not in tree and "shared/.env" not in tree,
              "the seeded symlinks are not (%s)" % tree)
        check(fin.get("ok") is True and fin.get("committed") and fin.get("pushed") is False,
              "no origin: the commit is reported, pushed false (%s)" % {k: fin.get(k) for k in
                                                                        ("ok", "committed", "pushed")})
        check("committed" in (fin.get("warning") or "") and "push failed" in (fin.get("warning") or ""),
              "with a warning that says both halves (%r)" % (fin.get("warning") or fin.get("error")))
        origin = os.path.join(TMP, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", origin], capture_output=True)
        git(repo, "remote", "add", "origin", origin)
        fin = tm.finish_worktree(wid, open_pr=False)
        check(fin.get("ok") and fin.get("pushed") is True, "with an origin the branch is pushed")
        pushed = git(origin, "ls-tree", "-r", "--name-only", r["worktree"]["branch"]).stdout.split()
        check(pushed and ".env" not in pushed, "and what reached origin has no .env (%s)" % pushed)
        tm.remove_worktree_group(wid, force=True)

        print("\nTHE USER'S IGNORE FILE, EDITED AFTER CREATE, REACHES THE WORKTREE")
        # The user's ignore file is the repo's own core.excludesFile here, so
        # the real ~/.config/git/ignore and global config are never touched.
        ign_repo = make_repo("ign")
        user_ignore = os.path.join(TMP, "user-ignore")
        open(user_ignore, "w").write("*.log\n")
        git(ign_repo, "config", "core.excludesFile", user_ignore)
        w = tw.create("ign", "main", ign_repo)
        wpath = w["path"]
        open(os.path.join(wpath, "a.log"), "w").write("x\n")
        check(git(wpath, "status", "--porcelain").stdout.strip() == "",
              "a pattern there at create is honoured in the worktree")
        open(user_ignore, "a").write("*.tmp\n")
        open(os.path.join(wpath, "b.tmp"), "w").write("x\n")
        st = tw.status(w["id"])
        check(st.get("ok") and st.get("dirty") == 0,
              "after the file gains *.tmp, status counts b.tmp as nothing (dirty=%s)" % st.get("dirty"))
        check(git(wpath, "status", "--porcelain").stdout.strip() == "",
              "and a plain git status in the worktree agrees (re-copied on status)")
        excl = open(os.path.join(git(wpath, "rev-parse", "--absolute-git-dir").stdout.strip(),
                                 tw.SEED_EXCLUDE)).read()
        check("*.tmp" in excl and "/.env" in excl and "/shared/.env" in excl,
              "the copy has the new pattern and still the seeded paths")
        open(user_ignore, "a").write("*.bak\n")
        open(os.path.join(wpath, "c.bak"), "w").write("x\n")
        open(os.path.join(wpath, "real.txt"), "w").write("work\n")
        fin = tw.finish(w["id"], "work", open_pr=False)
        tree = git(wpath, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        check("real.txt" in tree and "c.bak" not in tree and "b.tmp" not in tree
              and "a.log" not in tree and ".env" not in tree,
              "finish re-copies it too: nothing the user ignores is committed (%s)" % tree)
        # The user's file may itself contain our marker line (copied from a
        # worktree's exclude, say): only our own last section is ours.
        gitdir = git(wpath, "rev-parse", "--absolute-git-dir").stdout.strip()
        open(user_ignore, "a").write(tw._SEED_MARK + "\n/secret.txt\n*.cache\n")
        tw.status(w["id"])
        excl = open(os.path.join(gitdir, tw.SEED_EXCLUDE)).read()
        ours = excl.rsplit(tw._SEED_MARK, 1)[1].split()
        check(sorted(ours) == ["/.env", "/shared/.env"] and "*.cache" in excl
              and excl.count("/secret.txt") == 1,
              "a marker line in the user's file is not taken for ours (ours=%s)" % ours)
        again = open(os.path.join(gitdir, tw.SEED_EXCLUDE)).read()
        tw.status(w["id"])
        check(open(os.path.join(gitdir, tw.SEED_EXCLUDE)).read() == again,
              "and a second refresh changes nothing")
        # Many refreshes at once, the user's file changing under them: each
        # writes through a temp file of its own, under the repo lock.
        import threading as _th
        errs = []

        def hammer(i):
            try:
                with open(user_ignore, "a") as fh:
                    fh.write("*.t%d\n" % i)
                tw.refresh_seed_exclude(wpath)
            except Exception as e:      # noqa: BLE001
                errs.append(repr(e))
        th = [_th.Thread(target=hammer, args=(i,)) for i in range(12)]
        [t.start() for t in th]
        [t.join() for t in th]
        tw.refresh_seed_exclude(wpath)
        final = open(os.path.join(gitdir, tw.SEED_EXCLUDE)).read()
        left = [f for f in os.listdir(gitdir) if f.startswith(tw.SEED_EXCLUDE) and f != tw.SEED_EXCLUDE]
        check(not errs and not left and all("*.t%d" % i in final for i in range(12))
              and sorted(final.rsplit(tw._SEED_MARK, 1)[1].split()) == ["/.env", "/shared/.env"],
              "12 refreshes at once: complete, no temp file left (%s %s)" % (errs[:1], left))
        tw.dispose(w["id"], ign_repo, force=True)

        print("\nA GROUP WHOSE FOLDER WAS DELETED BY HAND")
        r = tm.create_worktree_group("Hand Gone", base="main", count=1)
        wid, path, branch = r["worktree"]["id"], r["worktree"]["path"], r["worktree"]["branch"]
        shutil.rmtree(path)
        rm = tm.remove_worktree_group(wid)
        check(rm.get("ok"), "removing it answers ok (%s)" % rm)
        listed = git(repo, "worktree", "list", "--porcelain").stdout
        check(path not in listed and "prunable" not in listed,
              "git no longer registers it (%s)" % listed.replace("\n", " | "))
        stale = [b["name"] for b in tw.stale_branches(repo)]
        check(branch in stale, "its empty branch is offered as stale (%s)" % stale)
        res = tm.delete_worktree_branches(repo, [branch])
        check(res.get("deleted") == [branch], "and can be deleted (%s)" % res)

        print("\nMANY WORKTREES, ONE DELETED BY HAND, BRANCH DROPPED")
        ids = []
        for i in range(25):
            ids.append(tw.create("bulk %d" % i, "main", repo)["id"])
        shutil.rmtree(tw.worktree_path(ids[0]))
        t0 = time.time()
        stale = [b["name"] for b in tw.stale_branches(repo)]
        took = time.time() - t0
        check(not any(("wt/" + i) in stale for i in ids[1:]),
              "no live worktree's branch is stale (%.2fs for 25)" % took)
        tw.dispose(ids[0], keep_branch=False, force=True, candidates=[repo])
        check("prunable" not in git(repo, "worktree", "list", "--porcelain").stdout
              and not git(repo, "branch", "--list", "wt/" + ids[0]).stdout.strip(),
              "dispose of the hand-deleted one prunes it and drops its branch")
        for i in ids[1:]:
            tw.dispose(i, keep_branch=False, force=True)

        print("\nTHE STALE SWEEP NEVER OFFERS A BRANCH IN USE")
        git(repo, "checkout", "-q", "-b", "wt/manual")
        other = os.path.join(TMP, "elsewhere")
        git(repo, "worktree", "add", "-q", "-b", "wt/handmade", other, "main")
        git(repo, "branch", "wt/really-stale", "main")
        stale = [b["name"] for b in tw.stale_branches(repo)]
        check("wt/manual" not in stale, "not the branch the main checkout is on (%s)" % stale)
        check("wt/handmade" not in stale, "not one a hand-made worktree outside our root is on")
        check("wt/really-stale" in stale, "but a genuinely empty, unused one still is")
        git(repo, "checkout", "-q", "main")

        print("\nLIFEBOAT: A WORKTREE THAT IS GONE")
        r = tm.create_worktree_group("Lost Tree", base="main", count=1)
        wid, path = r["worktree"]["id"], r["worktree"]["path"]
        sid = r["sessions"][0]["id"]
        lb_path = os.path.join(TMP, "lb", "sessions.json")
        os.makedirs(os.path.dirname(lb_path))
        lifeboat._tm, lifeboat._path = tm, lb_path
        lifeboat.snapshot_once()
        tm._tmux("kill-server")                     # the "power cut"
        shutil.rmtree(path)
        with lifeboat._lock:
            lifeboat._seen_live.clear()
            for e in lifeboat._record.values():
                e["last_seen"] = 1.0                 # long before this boot
        lifeboat.snapshot_once()
        lost = [e["sid"] for e in lifeboat.lost()]
        check(sid in lost, "the session is offered as lost")
        res = lifeboat.restore([sid])
        check(not res.get("ok") and res.get("failed") and res["failed"][0]["sid"] == sid,
              "restoring it fails (%s)" % res)
        check("gone" in (res.get("failed") or [{}])[0].get("error", ""),
              "with the reason: its worktree folder is gone")
        check(not tm._session_exists(sid), "and nothing was started in the main checkout")
    finally:
        tm._tmux("kill-server")
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n{passed} checks passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    testenv.exit(main())
