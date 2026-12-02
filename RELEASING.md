# Releasing Mattdaemon

The checklist for cutting a release, written for 0.4.0 and good for the ones
after it. Every installed copy offers what is published, so publishing IS
shipping: go slowly, in this order, and stop at the first thing that looks
wrong.

## Where things live

| | |
|---|---|
| **Private branch** | `stability/v0.4` (and its `step/*` worktrees). Holds everything, including `box/` (the VPS engine copies), `.claude/` (test agents) and the audit reports. Never pushed to the public repo as is. |
| **Public repo** | `Sivertsen0007/Mattdaemon` on GitHub, local clone `~/Documents/Mattdaemon`, branch `main`. Gets one squashed commit per export. Releases are cut from here, and only from here. |
| **The two lists** | `scripts/public-paths`: the only paths the export takes (an allow-list), with every new file by its full path. `scripts/private-paths`: the paths that never go public; the export takes them out and writes them into the public `.gitignore`, and `release.sh` refuses a tree that has any of them. A path on neither list stops the export. |
| **The signing key** | "Mattdaemon Local Signing" in the login keychain of the release Mac. See `macapp/SIGNING.md`. |

## Before the release day

- [ ] The test build (v0.3.90 / v0.3.91, see `TESTING.md`) has been used for
      a few weeks, and the bug desk has nothing open that blocks the release
      (`bugdesk/pull.sh`).
- [ ] The signing key backup exists and was checked: two copies, in two
      places, as in the checklist in `macapp/SIGNING.md`. If the key is lost,
      every installed copy refuses every future update. Do not release without
      a backup you have checked.
- [ ] `RELEASE-NOTES-<version>.md` is written for users, in plain British
      English. It is what people read in the update box (shown as plain text,
      so no tables or HTML) and on the GitHub release page.

## 1. Export the private branch to the public clone

On the private branch, with everything committed:

```sh
cd ~/Documents/Mattdaemon-wt            # or wherever stability/v0.4 is checked out
scripts/export-public.sh                # dry run: changes nothing
```

It clones the public `main` into a temp folder and fills it with the branch's
committed HEAD. Only the paths in `scripts/public-paths` go through; the ones
in `scripts/private-paths` are taken out, and a path on neither list stops the
export ("new path X: add it to public-paths or private-paths"), so a new
top-level file is always a decision, never an accident. Every file that is new
against the public `main` is listed, and must be in `scripts/public-paths` by
its full path (or approved with `--approve-new` after you have read the list).
Every new or changed file is checked against the private files it took out
(`box/`, `.claude/`, ...): the same bytes, the same bytes but for whitespace,
or a shared block of 20+ lines refuses it, unless that content is already
public or the pair is a known sibling (`scripts/box-siblings`, private). Even a
sibling may take at most 50 box-only lines per export (`--sibling-lines N`
raises it once, after you have read them). A
`box/` or `.claude/` folder is taken out at any depth. Then it runs the secret
scan (tokens, Bearer values, private keys, literal `DASHBOARD_TOKEN` values,
passwords, e-mail addresses, `/Users/<name>` paths, and every symlink's
target) and the full test suite in that tree (the box tests skip there by
themselves), lists what would change against the public `main`, saves the
full diff to a file, and writes a draft commit message. The message holds
counts only: no private commit subject is ever copied into it. `--skip-tests`
exists for a quick look; never for the real export.

- [ ] The scan says **clean**. If not, fix the line on the branch, commit, and
      run it again. (A test that must carry a fake value can say
      `secretscan: allow` on that line.)
- [ ] The tests pass in the exported tree.

## 2. Review the diff

- [ ] Read the file list. Nothing under `box/`, `.claude/`,
      `audit/2026-11-27-*`, and no `test_scroll_vps_oldbox.py`.
- [ ] Open the full diff (`less <the path it printed>`) and read it once
      end to end: no personal paths, hostnames or notes that should not be
      public.
- [ ] Then apply it:

```sh
# edit the draft message it printed (say what changed, for the public), then:
scripts/export-public.sh --apply --message <the draft path it printed>
# or, to use the generated message as it is:
scripts/export-public.sh --apply --message-reviewed
```

That makes ONE commit on `~/Documents/Mattdaemon` `main`. The message is
secret-scanned again and keeps its `Exported-From: <sha>` line. It never
pushes. The public clone must be on `main` and clean, or it refuses.

- [ ] `git -C ~/Documents/Mattdaemon show --stat HEAD` looks like the dry run.
- [ ] `git -C ~/Documents/Mattdaemon push origin main`. This is the first
      thing that leaves the Mac. Undo before it: `git -C ~/Documents/Mattdaemon reset --hard HEAD~1`.

## 3. Tests, in the public clone

```sh
cd ~/Documents/Mattdaemon
caffeinate -i ./run-tests.sh
```

- [ ] `failed 0`, and `ISOLATION: ok`. Box tests show as SKIP here; that is
      expected. `release.sh` runs the suite again before it builds.

## 4. Cut the release

```sh
cd ~/Documents/Mattdaemon
./release.sh 0.4.0 --notes RELEASE-NOTES-0.4.0.md --dry-run   # builds and zips, changes nothing
./release.sh 0.4.0 --notes RELEASE-NOTES-0.4.0.md
```

What `release.sh` does, in this order, stopping at the first failure:

1. **refuses** to run on the private branch, or in a tree that has any path
   from `scripts/private-paths` (tracked or just on disk), or with uncommitted
   or untracked files that would ship, or without the signing identity;
2. **tests**: the whole `./run-tests.sh`;
3. **build**: `macapp/build.sh release`, told the new version (VERSION in the
   tree is not touched yet);
4. **signature check**: the build must be signed by "Mattdaemon Local Signing"
   and carry 0.4.0, or it is never published;
5. zips to `dist/`, writes VERSION, makes the "Release v0.4.0" commit and the
   tag locally, pushes `main`;
6. **draft**: creates the GitHub release as a draft (invisible to installed
   copies);
7. **tag**: pushes the `v0.4.0` tag;
8. **publish**: makes the release public and latest. From here installed
   copies offer it at their next start, or within a day.

`test_release.py` proves that order on a scratch repo with stand-ins for
`gh`, `codesign`, `security` and the build.

- [ ] macOS asks whether `codesign` may use the key: allow it.
- [ ] On the release page the zip is there, and the notes read right.
- [ ] On your own Mac: Settings > About & updates > **Check for updates**
      offers 0.4.0 (`test_update_offer.py` checks the same for v0.3.1 and
      the v0.3.90 / v0.3.91 test builds). Update, and the sidebar says v0.4.0.
- [ ] Settings shows the status hooks as out of date: **Update hooks**, then
      restart your Claude Code sessions.

## 5. The box deploy

The VPS half is deployed from the private branch; its checklist is in
`RELEASING-PRIVATE.md` there.

## If something fails

| Where | What to do |
|---|---|
| Export: scan finding | Fix it on the private branch, commit, export again. Nothing was written. |
| Export: new file "not approved" | Read it. If it belongs in public, add its full path to `scripts/public-paths` and commit (or pass `--approve-new` once). |
| Export: "is a copy of the private ..." | A box or agent file found its way into a public folder: take it out. If it is a real sibling (the public engine and the box's copy of it), add the pair to `scripts/box-siblings`. |
| Export: "brings N lines that are only in its box sibling" | A fix made on both sides (the public engine and the box's copy) can do this; a box file pasted into its public sibling does too. Read those lines in the diff. If they are the shared fix, run the export again with `--sibling-lines <N or a little more>`, for that one export only. |
| Export: "new path X" | Decide: add X to `scripts/public-paths` (it goes public) or `scripts/private-paths` (it never does), commit, export again. |
| Export: the message has a finding | Edit the message file, run `--apply --message FILE` again. |
| Export: tests fail | Nothing was written. The log path is printed; fix on the branch. |
| Export: "main moved" or "not clean" | Pull or tidy `~/Documents/Mattdaemon`, run again. |
| After `--apply`, before the push | `git -C ~/Documents/Mattdaemon reset --hard HEAD~1` undoes it. |
| `release.sh`: tests or build fail | Nothing was committed, tagged or published; VERSION is unchanged. Fix and run again. |
| `release.sh`: "not signed by" | The key is missing or not trusted for code signing. Do not publish: restore it from the backup (`macapp/SIGNING.md`). Never make a new certificate; installed copies would refuse it. |
| `release.sh`: push of `main` fails | The local commit and tag are taken back by themselves. Fix the remote, run again. |
| `release.sh`: `gh` fails half way | The message says so. Run `./release.sh --publish-only --notes RELEASE-NOTES-0.4.0.md`: it creates or finishes the draft, pushes the tag, makes it public. Safe to run again; an already public release is left alone. |
| A bad release is public | Do not delete it while copies may be downloading. Mark it as a draft on GitHub (`gh release edit v0.4.0 --draft=true -R Sivertsen0007/Mattdaemon`) so no new copy is offered it, then fix and release 0.4.1. Copies that already took it can use Settings > **Go back to v...**. |

## Rolling back, for users

Settings > About & updates > **Go back to v0.3.1** (or whichever version the
update replaced) puts the previous app back; sessions keep running. Any
release can also be downloaded from the releases page and unzipped into
`~/Applications`. Testers on a v0.3.90 build use `./install-test.sh --rollback`
(`TESTING.md`).
