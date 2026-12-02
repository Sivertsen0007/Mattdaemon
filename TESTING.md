# Trying the new Mattdaemon before it is released

This puts the code from this checkout in place of the Mattdaemon you use every
day, so you can live with it for a while. It keeps everything it replaces, and
one command puts it all back.

Your shells and Claude sessions are safe throughout. They run in tmux (its own
server, `tmux -L mlsterm`), not in the app, and nothing here touches that
server. Quitting the app only closes the window onto them; they are all still
there when it opens again.

## 1. Install the test build

Open Terminal (Terminal.app is easiest, so you can watch it all the way; inside
Mattdaemon also works, the script carries on while the app restarts). Go to the
checkout you want to try:

```bash
cd ~/Documents/Mattdaemon-wt        # or wherever the branch to test is checked out
./install-test.sh
```

That is a dry run. It changes nothing; it prints what it would do, with the
real paths: which version you run now, which old copy the updater is holding,
and where the backups will go. Read it, and when it looks right:

```bash
./install-test.sh --go
```

It takes a few minutes (most of it is building the app). If macOS asks whether
`codesign` may use the "Mattdaemon Local Signing" key, allow it.

What `--go` does:

- builds the app as **v0.3.91**. That is lower than the coming 0.4.0 on
  purpose: when 0.4.0 is released, the app still offers it to you as an update;
- checks the build is signed with your certificate, and that your current app
  would accept it;
- makes a backup folder, `~/Mattdaemon-backups/<date-time>/`, holding a copy of
  the app you run now, the old v0.2.0 copy the updater was keeping (moved
  there, not deleted), and your two status hooks and `~/.claude/settings.json`;
- quits Mattdaemon, puts the new one in `~/Applications`, and keeps the old
  one where Settings can find it, so **Settings > About & updates** says
  "Go back to v0.3.1";
- installs the new status hooks (`hooks/install.sh`);
- starts Mattdaemon again.

Then restart your Claude Code sessions once, so they pick up the new hooks.

Check it worked: the version label at the bottom of the sidebar says
**v0.3.91**.

## 2. What to try

Use it as you normally would for a day or two. In particular:

- **Scrolling.** Scroll back in a fullscreen Claude session (mouse wheel and
  trackpad) and in plain shells. It should move smoothly, stop at the top and
  the bottom, and never jump or type stray characters.
- **The dots.** Green means done and waiting for you, yellow working or
  looping, red needs you, grey offline or ended. Watch them while Claude works,
  asks for permission, runs subagents and finishes. A session you `exit` should
  turn grey straight away.
- **Typing when something breaks.** If the header ever says "engine offline",
  anything you typed should say it was not sent, rather than vanish.
- **Worktrees.** New worktree: the form now shows the branch name before you
  press Create (typing `wt/foo` gives branch `wt/foo`).
- **Updates.** Settings > About & updates > **Check for updates**. It should
  answer within a few seconds, and say "You have the latest version" (there is
  no newer release yet).
- **A VPS session.** Open one and use it as above. Note: the fixes on the VPS
  side only arrive once the box is updated with `bash box/deploy-box.sh --apply`
  (run `bash box/deploy-box.sh` first to see what would change). That is your
  call; until then VPS sessions run the box's current code.

If something is wrong, use the **Report bug** button in the window: it sends
the details along with the version.

## 3. Going back

```bash
cd ~/Documents/Mattdaemon-wt
./install-test.sh --rollback          # shows what it would put back
./install-test.sh --rollback --go     # does it
```

That does three things, then starts Mattdaemon again:

- puts back the app you had before your first test install;
- puts back your two hook files (`webterm-state.sh`, `webloop-stamp.py`);
- takes **only the hook entries the test install added** out of
  `~/.claude/settings.json` (such as the new `SubagentStart` one). Anything
  else you changed in that file while testing, a setting or a hook of your
  own, stays exactly as you left it. It lists every entry it took out, and
  keeps a copy of the file as it was just before, in the backup folder.

Nothing is deleted: the test build becomes the app's kept copy ("Return to
v0.3.91" in Settings), and the newer hook files are moved into the backup
folder, each rollback into a folder of its own. Restart your Claude Code
sessions afterwards.

If an install was stopped half way (you pressed Ctrl-C, or closed the
window), `--rollback` still works: every step is noted in the backup folder as
it happens, so it undoes exactly what that run got to, and puts the updater's
kept copy back if the run had moved it.

Settings > About & updates > **Go back to v0.3.1** also swaps the app back on
its own, but leaves the new hooks in place, so the script is the better way.

If the test build will not even start, the script still works: it only needs
Terminal.

## Good to know

- Backups stay in `~/Mattdaemon-backups/` until you delete them yourself. Once
  you are happy (or have gone back), you can remove the old folders.
- Only one `install-test.sh` runs at a time; a second one says so and stops.
- `./install-test.sh --go` can be run again after more changes; each run makes
  a new backup folder. `--rollback` always goes back to the app you had
  before you started testing, not to an earlier test build.
- Never build a test copy as 0.4.0 or higher: the real 0.4.0 would then never
  be offered to you.
