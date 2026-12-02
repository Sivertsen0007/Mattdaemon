#!/usr/bin/env bash
# Try this branch as your real Mattdaemon, with a way back.
#
#   ./install-test.sh              dry run: prints every step, changes nothing
#   ./install-test.sh --go         does it
#   ./install-test.sh --rollback   puts back what the newest --go replaced
#                                  (add --go to do it; without, a dry run too)
#
# What --go does, in order:
#   1. builds this checkout as its VERSION (v0.3.91) into a temp folder (BELOW the coming
#      0.4.0, so the real release is still offered to you later) and checks the
#      signature, including that the installed app would accept it as an update;
#   2. makes a backup folder outside ~/Applications, ~/Mattdaemon-backups/<time>/:
#        Mattdaemon.app            a copy of the app you run now
#        kept-before/              the updater's old kept copy (the stale
#                                  v0.2.0), moved here, not deleted
#        claude/                   ~/.claude/hooks/webterm-state.sh,
#                                  webloop-stamp.py and ~/.claude/settings.json
#   3. quits Mattdaemon gracefully. Your shells and Claude sessions are tmux
#      sessions on `tmux -L mlsterm`; nothing here touches that server, so they
#      are all there when the app starts again;
#   4. swaps in the new app (macapp/install-app.sh): the app you ran is moved
#      into the updater's kept slot, so Settings > About & updates also offers
#      "Go back to v<it>";
#   5. installs the v0.4 status hooks (hooks/install.sh);
#   6. starts Mattdaemon again.
#
# Nothing is ever deleted: whatever is replaced is moved into the backup folder.
# --rollback puts the app and the two hook files back, and takes OUT of
# ~/.claude/settings.json only the hook entries the test install added; any
# other change made to it while testing stays (a copy of the file as it was
# just before the rollback is kept in the backup folder).
#
# Two runs at once are refused (a lock in the backup folder). Each step of a
# --go is written to the backup's manifest.txt as it happens, so --rollback
# also tidies up after a run that was interrupted half way.
#
# Paths can be pointed elsewhere (the test does, at a scratch HOME):
#   MATTDAEMON_INSTALL_DIR, MATTDAEMON_UPDATES_DIR, MATTDAEMON_BACKUP_ROOT,
#   MATTDAEMON_OPEN_CMD, MATTDAEMON_QUIT_CMD, and MATTDAEMON_TEST_BUNDLE (an
#   already built bundle to use instead of building).
set -euo pipefail
cd "$(dirname "$0")"
REPO="$(pwd)"

GO=0 MODE=install
for a in "$@"; do
    case "$a" in
        --go) GO=1 ;;
        --rollback) MODE=rollback ;;
        -h|--help) sed -n '2,33p' "$0"; exit 0 ;;
        *) echo "usage: $0 [--go] [--rollback]" >&2; exit 2 ;;
    esac
done

# The test build's version is this checkout's VERSION (0.3.91 on the
# stability branch): below the coming 0.4.0, so 0.4.0 is still offered later.
TEST_VERSION="${MATTDAEMON_TEST_VERSION:-$(tr -d '[:space:]' < VERSION 2>/dev/null)}"
[[ "$TEST_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "!! VERSION says '$TEST_VERSION', not X.Y.Z" >&2; exit 2; }
SIGN_ID="${MATTDAEMON_SIGN_ID:-Mattdaemon Local Signing}"
DEST_DIR="${MATTDAEMON_INSTALL_DIR:-$HOME/Applications}"
case "$DEST_DIR" in /*) ;; *) echo "!! the install folder must be an absolute path, not '$DEST_DIR'" >&2; exit 2 ;; esac
case "/$DEST_DIR/" in */./*|*/../*) echo "!! the install folder must not contain . or .. parts: '$DEST_DIR'" >&2; exit 2 ;; esac
DEST_DIR="$(printf '%s' "$DEST_DIR" | sed -E 's#/+#/#g; s#(.)/$#\1#')"
DEST="$DEST_DIR/Mattdaemon.app"
UPD="${MATTDAEMON_UPDATES_DIR:-$HOME/Library/Application Support/MLSuiteTerminal/updates}"
KEPT="$UPD/Mattdaemon-previous.app"
BACKUP_ROOT="${MATTDAEMON_BACKUP_ROOT:-$HOME/Mattdaemon-backups}"
HOOKS_DIR="$HOME/.claude/hooks"
SETTINGS="$HOME/.claude/settings.json"
CLAUDE_FILES=("$HOOKS_DIR/webterm-state.sh" "$HOOKS_DIR/webloop-stamp.py" "$SETTINGS")
OPEN_CMD="${MATTDAEMON_OPEN_CMD:-open}"
export MATTDAEMON_INSTALL_DIR="$DEST_DIR" MATTDAEMON_UPDATES_DIR="$UPD" MATTDAEMON_OPEN_CMD="$OPEN_CMD"

die() { echo "!! $*" >&2; exit 1; }
say() { echo "==> $*"; }
step() { if [[ "$GO" == 1 ]]; then say "$*"; else echo "  [dry run] $*"; fi; }
ver() { /usr/libexec/PlistBuddy -c "Print CFBundleShortVersionString" "$1/Contents/Info.plist" 2>/dev/null || echo "?"; }
tilde() { echo "${1/#$HOME/~}"; }

# A folder name nothing is using yet: "$1", else "$1-2", "$1-3"... so a move
# aside never lands in (or on) an earlier one.
fresh() { local p="$1" n=1; while [[ -e "$p" ]]; do n=$((n + 1)); p="$1-$n"; done; echo "$p"; }
note() { echo "$*" >> "$BK/manifest.txt"; }      # each step, as it happens
has() { grep -qx "$1" "$2/manifest.txt" 2>/dev/null; }

# One run at a time: two at once would race over the same app and kept slot.
LOCK="$BACKUP_ROOT/.install-test.lock"
LOCKED=0
take_lock() {
    mkdir -p "$BACKUP_ROOT"
    if ! mkdir "$LOCK" 2>/dev/null; then
        local other; other="$(cat "$LOCK/pid" 2>/dev/null || true)"
        if [[ -n "$other" ]] && kill -0 "$other" 2>/dev/null; then
            die "another install-test.sh is running (pid $other) - wait for it to finish"
        fi
        echo "==> Taking over a lock left by a run that is no longer running (pid ${other:-?})"
        rm -f "$LOCK/pid"; rmdir "$LOCK" 2>/dev/null || true
        mkdir "$LOCK" 2>/dev/null || die "could not take the lock $LOCK"
    fi
    echo $$ > "$LOCK/pid"
    LOCKED=1
}
WORK=""
cleanup() {
    [[ -n "$WORK" ]] && rm -rf "$WORK"
    if [[ "$LOCKED" == 1 ]]; then rm -f "$LOCK/pid"; rmdir "$LOCK" 2>/dev/null || true; fi
}
trap cleanup EXIT
trap 'echo "!! interrupted - what was done so far is in the backup manifest; --rollback undoes it" >&2; exit 130' INT TERM HUP

case "$DEST" in *"/Applications/Mattdaemon.app"|*/Mattdaemon.app) ;; *) die "odd install path $DEST" ;; esac
case "$BACKUP_ROOT" in "$DEST_DIR"|"$DEST_DIR"/*) die "the backup folder must be outside $DEST_DIR" ;; esac

# Take out of settings.json only the hook commands the test install added.
#   unwire <current> <before or ""> <after-install or ""> <copy-to>
# Added = in the after-install snapshot but not before, plus any command naming
# webterm-state.sh / webloop-stamp.py that was not there before (covers a run
# interrupted before the snapshot). Everything else in the file is kept. The
# current file is copied to <copy-to> first, and written back atomically in
# its own indentation style.
unwire() {
    python3 - "$@" <<'PY'
import io, json, os, re, shutil, sys, tempfile
cur, before, after, copy_to = sys.argv[1:5]

def load(p):
    if not p or not os.path.exists(p):
        return None, None
    with io.open(p, encoding="utf-8") as f:
        t = f.read()
    return json.loads(t), t

def cmds(d):
    out = set()
    for ev, entries in ((d or {}).get("hooks") or {}).items():
        for e in entries or []:
            for h in (e or {}).get("hooks") or []:
                if isinstance(h, dict) and h.get("command"):
                    out.add((ev, h["command"]))
    return out

d, text = load(cur)
if d is None:
    print("   settings.json: not there, nothing to take out")
    sys.exit(0)
b, _ = load(before)
a, _ = load(after)
had = cmds(b)
added = (cmds(a) - had) | {(ev, c) for ev, c in cmds(d) - had
                           if "webterm-state.sh" in c or "webloop-stamp.py" in c}
hooks = d.get("hooks") if isinstance(d.get("hooks"), dict) else {}
before_events = set(((b or {}).get("hooks") or {}).keys())
removed = []
for ev in list(hooks.keys()):
    entries = hooks[ev] if isinstance(hooks[ev], list) else []
    keep = []
    for e in entries:
        hs = (e or {}).get("hooks") if isinstance(e, dict) else None
        if not isinstance(hs, list):
            keep.append(e)
            continue
        left = [h for h in hs if not (isinstance(h, dict) and (ev, h.get("command")) in added)]
        removed += [(ev, h.get("command")) for h in hs if h not in left]
        if left or len(left) == len(hs):
            if len(left) != len(hs):
                e = dict(e, hooks=left)
            keep.append(e)
    if keep:
        hooks[ev] = keep
    elif ev not in before_events:
        del hooks[ev]
    else:
        hooks[ev] = []
if "hooks" in d and not hooks and b is not None and "hooks" not in b:
    del d["hooks"]
if not removed:
    print("   settings.json: nothing the test install added is left in it; unchanged")
    sys.exit(0)
os.makedirs(os.path.dirname(copy_to), exist_ok=True)
shutil.copy2(cur, copy_to)

m = re.search(r"\n([ \t]+)\S", text)
indent = ("\t" if m.group(1).startswith("\t") else len(m.group(1))) if m else (None if "\n" not in text.strip() else 2)
body = json.dumps(d, indent=indent, ensure_ascii=False) + ("\n" if text.endswith("\n") else "")
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=os.path.dirname(cur))
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(body); f.flush(); os.fsync(f.fileno())
shutil.copymode(cur, tmp)
os.replace(tmp, cur)
print("   settings.json: took out %d hook command(s) the test install added:" % len(removed))
for ev, c in removed:
    print("     - %s: %s" % (ev, c))
print("   everything else in it is as you left it (the file as it was: %s)" % copy_to.replace(os.path.expanduser("~"), "~"))
PY
}

# ── rollback ───────────────────────────────────────────────────────────────
if [[ "$MODE" == rollback ]]; then
    [[ "$GO" == 1 ]] && take_lock
    # The newest backup that holds the app from BEFORE testing. A second --go
    # (over a test build) makes a backup of that test build; going back to it
    # would not be going back, so such backups are passed over (and marked as
    # done along with the one used). A run interrupted before its app copy was
    # complete changed nothing, and is passed over too.
    BK="" PASSED=()
    while IFS= read -r d; do
        [[ -f "$d/manifest.txt" ]] || continue
        [[ -e "$d/rolled-back" ]] && break          # everything older was dealt with then
        has "backup_app done" "$d" && [[ -d "$d/Mattdaemon.app" ]] || { PASSED+=("$d"); continue; }
        if [[ "$(sed -n 's/^replaced_version //p' "$d/manifest.txt")" == "$TEST_VERSION" ]]; then
            PASSED+=("$d"); continue
        fi
        BK="$d"; break
    done < <(ls -1d "$BACKUP_ROOT"/2*/ 2>/dev/null | sed 's:/$::' | sort -r)
    if [[ -z "$BK" ]]; then
        LAST="$(ls -1d "$BACKUP_ROOT"/2*/ 2>/dev/null | sed 's:/$::' | sort | tail -1 || true)"
        if [[ -n "$LAST" && -e "$LAST/rolled-back" ]]; then
            die "the newest backup ($(tilde "$LAST")) was already rolled back on $(cat "$LAST/rolled-back")"
        fi
        die "no backup found under $(tilde "$BACKUP_ROOT") - nothing to roll back to"
    fi
    echo "Rolling back from $(tilde "$BK"):"
    [[ ${#PASSED[@]} -eq 0 ]] || echo "  (passing over ${#PASSED[@]} newer backup(s): test builds or runs stopped before they changed anything)"
    has "state finished" "$BK" || echo "  (that run did not finish; undoing what it got to: $(grep -vE '^(made|replaced_version|test_version|branch|install_path) ' "$BK/manifest.txt" | tr '\n' ',' | sed 's/,$//'))"
    ASIDE="$(fresh "$BK/rolled-back-$(date +%Y%m%d-%H%M%S)")"

    # The app.
    if has "swapped yes" "$BK"; then
        echo "  app now: v$(ver "$DEST") at $(tilde "$DEST")  ->  back to v$(ver "$BK/Mattdaemon.app")"
        codesign --verify --deep --strict "$BK/Mattdaemon.app" || die "the backed-up app fails its signature check - not putting it back"
        step "quit Mattdaemon (tmux -L mlsterm sessions keep running), keep v$(ver "$DEST") as the updater's kept copy, put v$(ver "$BK/Mattdaemon.app") back"
        [[ "$GO" == 1 ]] && bash macapp/install-app.sh "$BK/Mattdaemon.app" --open never
    else
        echo "  the app was never swapped in that run: v$(ver "$DEST") stays as it is"
        KB="$(sed -n 's/^kept_before //p' "$BK/manifest.txt" | tail -1)"
        if [[ -n "$KB" && -e "$KB" && ! -e "$KEPT" ]]; then
            step "put the updater's kept copy (v$(ver "$KB")) back where it was: $(tilde "$KEPT")"
            [[ "$GO" == 1 ]] && { mkdir -p "$UPD"; mv "$KB" "$KEPT"; }
        fi
    fi

    # The two hook files: put back as they were, the current ones moved aside.
    if has "claude_backup done" "$BK"; then
        for f in "$HOOKS_DIR/webterm-state.sh" "$HOOKS_DIR/webloop-stamp.py"; do
            b="$BK/claude/$(basename "$f")"
            if [[ -e "$b" ]]; then
                if [[ -e "$f" ]] && cmp -s "$b" "$f"; then continue; fi
                step "put $(tilde "$f") back (the current one is moved to $(tilde "$ASIDE")/)"
                if [[ "$GO" == 1 ]]; then
                    mkdir -p "$ASIDE" "$(dirname "$f")"
                    [[ -e "$f" ]] && mv "$f" "$ASIDE/"
                    cp -p "$b" "$f"
                fi
            elif [[ -e "$f" ]]; then
                step "$(tilde "$f") did not exist before; moving it to $(tilde "$ASIDE")/"
                [[ "$GO" == 1 ]] && { mkdir -p "$ASIDE"; mv "$f" "$ASIDE/"; }
            fi
        done
        # settings.json: only the entries the test install added come out.
        step "take out of $(tilde "$SETTINGS") only the hook entries the test install added; keep everything else"
        if [[ "$GO" == 1 && -e "$SETTINGS" ]]; then
            B=""; [[ -e "$BK/claude/settings.json" ]] && B="$BK/claude/settings.json"
            A=""; [[ -e "$BK/claude/settings.after-install.json" ]] && A="$BK/claude/settings.after-install.json"
            unwire "$SETTINGS" "$B" "$A" "$ASIDE/settings.json"
        fi
    fi

    step "start Mattdaemon again"
    if [[ "$GO" == 1 ]]; then
        for d in "$BK" ${PASSED[@]+"${PASSED[@]}"}; do date '+%Y-%m-%d %H:%M:%S' > "$d/rolled-back"; done
        $OPEN_CMD "$DEST" || true
        say "Rolled back to v$(ver "$DEST"). Restart Claude Code sessions to pick up the old hooks."
    else
        echo; echo "Nothing was changed. Run again with --rollback --go to do it."
    fi
    exit 0
fi

# ── install ────────────────────────────────────────────────────────────────
[[ -f hooks/install.sh && -f macapp/install-app.sh ]] || die "run this from a Mattdaemon checkout"
[[ -d "$DEST" ]] || die "no installed app at $(tilde "$DEST") - this script replaces an installed copy, and keeps it"
[[ "$GO" == 1 ]] && take_lock
CUR_VER="$(ver "$DEST")"
STAMP="$(date +%Y%m%d-%H%M%S)"
BK="$(fresh "$BACKUP_ROOT/$STAMP")"      # never into an old one

echo "Mattdaemon test install of $(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?') @ $(git rev-parse --short HEAD 2>/dev/null || echo '?')"
echo "  installed now:     v$CUR_VER at $(tilde "$DEST")"
if [[ -e "$KEPT" ]]; then
    echo "  updater kept copy: v$(ver "$KEPT") at $(tilde "$KEPT")"
else
    echo "  updater kept copy: none"
fi
echo "  test build:        v$TEST_VERSION (below the coming 0.4.0, so 0.4.0 is still offered later)"
echo "  backups go to:     $(tilde "$BK")/"
echo

# 1. Build (or take the given bundle) and check it.
WORK="$(mktemp -d "${TMPDIR:-/tmp}/mattdaemon-test-install.XXXXXX")"
NEW="$WORK/Mattdaemon.app"
if [[ -n "${MATTDAEMON_TEST_BUNDLE:-}" ]]; then
    step "use the already built $(tilde "$MATTDAEMON_TEST_BUNDLE")"
    [[ "$GO" == 1 ]] && ditto "$MATTDAEMON_TEST_BUNDLE" "$NEW"
else
    step "build: MATTDAEMON_VERSION=$TEST_VERSION macapp/build.sh release, into a temp folder (a few minutes)"
    if [[ "$GO" == 1 ]]; then
        ( cd macapp && MATTDAEMON_VERSION="$TEST_VERSION" MATTDAEMON_BUILD_OUT="$NEW" ./build.sh release ) \
            || die "the build failed - nothing was changed"
    fi
fi
step "check the build: version $TEST_VERSION, signed by \"$SIGN_ID\", accepted by the installed app as an update"
if [[ "$GO" == 1 ]]; then
    [[ "$(ver "$NEW")" == "$TEST_VERSION" ]] || die "the build says v$(ver "$NEW"), not v$TEST_VERSION - nothing was changed"
    codesign --verify --deep --strict "$NEW" || die "the build fails its signature check - nothing was changed"
    SIGINFO="$(codesign -dvv "$NEW" 2>&1 || true)"
    [[ "$SIGINFO" == *"Authority=$SIGN_ID"* ]] || die "the build is not signed by \"$SIGN_ID\" - nothing was changed"
    DR="$(codesign -d -r- "$DEST" 2>&1 | sed -n 's/^designated => //p')"
    if [[ -n "$DR" ]]; then
        codesign --verify -R="$DR" "$NEW" 2>/dev/null \
            || die "the installed app would not accept this build (different certificate) - nothing was changed"
    fi
fi

# 2. Backups, before anything is replaced. The manifest comes first and each
#    step is noted in it as it happens, so --rollback knows how far a run got.
if [[ "$GO" == 1 ]]; then
    mkdir -p "$BK"
    {
        echo "made $STAMP by install-test.sh"
        echo "replaced_version $CUR_VER"
        echo "test_version $TEST_VERSION"
        echo "branch $(git rev-parse --abbrev-ref HEAD 2>/dev/null) $(git rev-parse --short HEAD 2>/dev/null)"
        echo "install_path $DEST"
        echo "state started"
    } > "$BK/manifest.txt"
fi
step "copy the installed v$CUR_VER to $(tilde "$BK")/Mattdaemon.app"
if [[ "$GO" == 1 ]]; then
    # Copied under a temporary name and renamed once whole and checked: a
    # half copy never looks like a backup.
    ditto "$DEST" "$BK/.Mattdaemon.app.partial"
    codesign --verify --deep --strict "$BK/.Mattdaemon.app.partial" \
        || die "the backup copy fails its signature check - stopped before changing anything (backup folder $BK)"
    mv "$BK/.Mattdaemon.app.partial" "$BK/Mattdaemon.app"
    note "backup_app done"
fi
if [[ -e "$KEPT" ]]; then
    step "move the updater's old kept copy (v$(ver "$KEPT")) to $(tilde "$BK")/kept-before/, so 'Go back' will mean v$CUR_VER"
    if [[ "$GO" == 1 ]]; then
        mkdir -p "$BK/kept-before"
        note "kept_before $BK/kept-before/$(basename "$KEPT")"     # noted BEFORE the move
        mv "$KEPT" "$BK/kept-before/"
    fi
fi
for f in "${CLAUDE_FILES[@]}"; do
    if [[ -e "$f" ]]; then
        step "copy $(tilde "$f") to $(tilde "$BK")/claude/"
        if [[ "$GO" == 1 ]]; then mkdir -p "$BK/claude"; cp -p "$f" "$BK/claude/"; fi
    else
        step "$(tilde "$f") does not exist yet (noted, so --rollback moves the new one aside)"
    fi
done
[[ "$GO" == 1 ]] && note "claude_backup done"

# 3 + 4. Quit, swap, keep the old one as the updater's kept copy.
step "quit Mattdaemon gracefully (tmux -L mlsterm keeps every session), move v$CUR_VER into $(tilde "$KEPT"), install v$TEST_VERSION"
if [[ "$GO" == 1 ]]; then
    if ! bash macapp/install-app.sh "$NEW" --open never; then
        # Nothing was swapped: put the old kept copy back where it was.
        OLDKEPT="$BK/kept-before/$(basename "$KEPT")"
        if [[ -e "$OLDKEPT" && ! -e "$KEPT" ]]; then mv "$OLDKEPT" "$KEPT"; note "kept_before_restored yes"; fi
        note "state stopped (the app did not quit or could not be swapped)"
        die "the swap did not happen (see above). Your backups are in $BK"
    fi
    note "swapped yes"
fi

# 5. Hooks.
step "install the v0.4 status hooks: bash hooks/install.sh (into $(tilde "$HOOKS_DIR"), settings.json wired)"
if [[ "$GO" == 1 ]]; then
    if bash hooks/install.sh; then
        [[ -e "$SETTINGS" ]] && cp -p "$SETTINGS" "$BK/claude/settings.after-install.json"
        note "hooks_installed yes"
    else
        echo "!! the hooks did not install - the app is in place; run: bash hooks/install.sh" >&2
    fi
fi

# 6. Start it.
step "start Mattdaemon again: $OPEN_CMD $(tilde "$DEST")"
if [[ "$GO" == 1 ]]; then
    note "state finished"
    $OPEN_CMD "$DEST" || true
    echo
    say "Installed v$(ver "$DEST") from $REPO."
    echo "    Backups:  $(tilde "$BK")/"
    echo "    Go back:  $0 --rollback --go   (app, hooks, and the hook entries in settings.json)"
    echo "    Restart Claude Code sessions for the new hooks to take effect."
else
    echo
    echo "Nothing was changed. Run again with --go to do it."
fi
