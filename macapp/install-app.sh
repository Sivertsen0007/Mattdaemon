#!/usr/bin/env bash
# Put a built, signed Mattdaemon.app in place of the installed one, keeping the
# installed one rather than deleting it.
#
#   macapp/install-app.sh <new Mattdaemon.app> [--open if-running|always|never]
#
# build.sh --install and install-test.sh both use this, so there is one way an
# app gets replaced by hand, and it is the same as the in-app updater's:
#
#   1. the new bundle's signature is checked BEFORE anything is quit or moved,
#   2. a running copy is asked to quit (sessions live in tmux, on their own
#      `tmux -L mlsterm` server, which nothing here ever touches, so they are
#      all still there when the app starts again),
#   3. the installed app is MOVED into the updater's kept slot,
#      updates/Mattdaemon-previous.app, so Settings > About & updates offers
#      "Go back to v<that version>". A copy already in the slot (from an older
#      in-app update) is moved aside next to it first, never deleted,
#   4. the new one is copied in and checked again; if that fails, the old one
#      is moved straight back.
#
# Paths (tests point all of them at a scratch folder):
#   MATTDAEMON_INSTALL_DIR   where Mattdaemon.app lives  (~/Applications)
#   MATTDAEMON_UPDATES_DIR   the updater's folder        (~/Library/Application Support/MLSuiteTerminal/updates)
#   MATTDAEMON_QUIT_CMD      how to quit a running copy  (osascript, for the real ~/Applications only)
#   MATTDAEMON_OPEN_CMD      how to start it again       (open)
#   MATTDAEMON_QUIT_WAIT     half-seconds to wait for the quit (60)
set -euo pipefail

NEW="${1:-}"
OPEN_WHEN="if-running"
shift || true
while [[ $# -gt 0 ]]; do
    case "$1" in
        --open) OPEN_WHEN="${2:-}"; shift 2 ;;
        *) echo "usage: $0 <Mattdaemon.app> [--open if-running|always|never]" >&2; exit 2 ;;
    esac
done
case "$OPEN_WHEN" in if-running|always|never) ;; *) echo "!! --open takes if-running, always or never" >&2; exit 2 ;; esac
[[ -n "$NEW" && -d "$NEW/Contents" ]] || { echo "!! no app bundle at '${NEW}'" >&2; exit 2; }
NEW="$(cd "$NEW" && pwd)"

DEST_DIR="${MATTDAEMON_INSTALL_DIR:-$HOME/Applications}"
# Absolute, with no . or .. parts: the quit step below matches a process by
# its exact executable path, and a relative or dotted folder could name the
# real app under another spelling (or no app at all).
case "$DEST_DIR" in
    /*) ;;
    *) echo "!! the install folder must be an absolute path, not '$DEST_DIR' - nothing was changed" >&2; exit 2 ;;
esac
case "/$DEST_DIR/" in
    */./*|*/../*) echo "!! the install folder must not contain . or .. parts: '$DEST_DIR' - nothing was changed" >&2; exit 2 ;;
esac
DEST_DIR="$(printf '%s' "$DEST_DIR" | sed -E 's#/+#/#g; s#(.)/$#\1#')"     # one spelling: no // and no trailing /
DEST="$DEST_DIR/Mattdaemon.app"
UPD="${MATTDAEMON_UPDATES_DIR:-$HOME/Library/Application Support/MLSuiteTerminal/updates}"
KEPT="$UPD/Mattdaemon-previous.app"
OPEN_CMD="${MATTDAEMON_OPEN_CMD:-open}"
STAMP="$(date +%Y%m%d-%H%M%S)"

# A name nothing is using yet ("$1$2", else "$1-2$2", ...): a move aside never
# lands inside, or on top of, an earlier one.
fresh() { local p="$1$2" n=1; while [[ -e "$p" ]]; do n=$((n + 1)); p="$1-$n$2"; done; echo "$p"; }
plist_get() { /usr/libexec/PlistBuddy -c "Print $2" "$1/Contents/Info.plist" 2>/dev/null || true; }

# 1. The new bundle must be whole and signed before anything else happens.
codesign --verify --deep --strict "$NEW" \
    || { echo "!! $NEW fails its signature check - nothing was changed" >&2; exit 1; }
NEW_VER="$(plist_get "$NEW" CFBundleShortVersionString)"
BUNDLE_ID="$(plist_get "$NEW" CFBundleIdentifier)"

# 2. Quit a running copy. Only the real ~/Applications copy is ever asked by
#    bundle id (osascript): for any other folder that would quit the REAL app,
#    so there only the processes whose executable is exactly this bundle's
#    binary are sent TERM (by PID) instead.
# The PIDs whose executable is exactly this bundle's binary. Never a pattern
# match on whole command lines (pgrep/pkill with their full-command flag): a
# pattern can match the real app, or a shell or editor that only mentions it.
EXE="$DEST/Contents/MacOS/MLSuiteTerminal"
running() {
    ps -axo pid=,comm= 2>/dev/null | while read -r pid comm; do
        [[ "$comm" == "$EXE" ]] && echo "$pid"
    done
    return 0
}
REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
REAL_HOME="${REAL_HOME:-$HOME}"
WAS_RUNNING=0
if [[ -n "$(running)" ]]; then
    WAS_RUNNING=1
    echo "==> Quitting the running Mattdaemon (tmux sessions keep running)"
    if [[ -n "${MATTDAEMON_QUIT_CMD:-}" ]]; then
        bash -c "$MATTDAEMON_QUIT_CMD" >/dev/null 2>&1 || true
    elif [[ "$DEST" == "$REAL_HOME/Applications/Mattdaemon.app" && -n "$BUNDLE_ID" ]]; then
        osascript -e "if application id \"$BUNDLE_ID\" is running then tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
    else
        # shellcheck disable=SC2046
        kill -TERM $(running) 2>/dev/null || true
    fi
    for _ in $(seq 1 "${MATTDAEMON_QUIT_WAIT:-60}"); do [[ -z "$(running)" ]] && break; sleep 0.5; done
    if [[ -n "$(running)" ]]; then
        echo "!! Mattdaemon did not quit in time - nothing was changed. Quit it and run again." >&2
        exit 1
    fi
fi

# 3. Keep the installed app: into the updater's kept slot, never deleted.
mkdir -p "$DEST_DIR" "$UPD"
MOVED=0
if [[ -e "$DEST" ]]; then
    OLD_VER="$(plist_get "$DEST" CFBundleShortVersionString)"
    if [[ -e "$KEPT" ]]; then
        KV="$(plist_get "$KEPT" CFBundleShortVersionString)"
        ASIDE="$(fresh "$UPD/Mattdaemon-${KV:-unknown}-kept-$STAMP" .app)"
        mv "$KEPT" "$ASIDE" || { echo "!! could not move the kept copy aside - nothing was changed" >&2; exit 1; }
        echo "==> The older kept copy (v${KV:-?}) is now at $ASIDE"
    fi
    mv "$DEST" "$KEPT" || { echo "!! could not move the installed app aside - nothing was changed" >&2; exit 1; }
    MOVED=1
    echo "==> The installed v${OLD_VER:-?} is kept at $KEPT (Settings > About & updates > Go back)"
fi

# 4. The new one in. On any failure the old one goes straight back.
echo "==> Installing v${NEW_VER:-?} to $DEST"
if ditto --noextattr --noqtn "$NEW" "$DEST" \
        && { xattr -rd com.apple.FinderInfo "$DEST" 2>/dev/null || true; } \
        && codesign --verify --deep --strict "$DEST"; then
    :
else
    echo "!! the new copy could not be put in place or fails its signature check" >&2
    if [[ -e "$DEST" ]]; then mv "$DEST" "$(fresh "$UPD/Mattdaemon-failed-$STAMP" .app)" || true; fi
    if [[ "$MOVED" == 1 && -e "$KEPT" && ! -e "$DEST" ]]; then
        mv "$KEPT" "$DEST" && echo "!! the previous app was put back" >&2
    fi
    [[ "$WAS_RUNNING" == 1 && -e "$DEST" ]] && $OPEN_CMD "$DEST" || true
    exit 1
fi

if [[ "$OPEN_WHEN" == always || ( "$OPEN_WHEN" == if-running && "$WAS_RUNNING" == 1 ) ]]; then
    echo "==> Starting it again"
    $OPEN_CMD "$DEST" || true
fi
echo "==> Installed: $DEST (v${NEW_VER:-?})"
