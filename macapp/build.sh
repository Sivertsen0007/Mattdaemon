#!/usr/bin/env bash
# Build Mattdaemon.app from SPM output and bundle the Python engine so the
# .app is fully self-contained (double-click, no external files needed).
# (The executable inside stays MLSuiteTerminal - the SPM product name.)
set -euo pipefail

cd "$(dirname "$0")"

# Usage: ./build.sh [release|debug] [--install]
#   --install  also puts the app in ~/Applications (or $MATTDAEMON_INSTALL_DIR),
#              quitting a running copy first and starting it again after. The
#              app it replaces is kept as the updater's previous copy (see
#              install-app.sh), never deleted.
#   MATTDAEMON_BUILD_OUT=<path>/Mattdaemon.app puts the finished app there
#              instead of macapp/build/ (install-test.sh builds into a temp dir).
CONFIG="release"
INSTALL=0
for arg in "$@"; do
    case "$arg" in
        --install) INSTALL=1 ;;
        release|debug) CONFIG="$arg" ;;
        *) echo "usage: $0 [release|debug] [--install]" >&2; exit 2 ;;
    esac
done
echo "==> swift build -c $CONFIG"
swift build -c "$CONFIG"

BIN_PATH="$(swift build -c "$CONFIG" --show-bin-path)"
OUT="${MATTDAEMON_BUILD_OUT:-build/Mattdaemon.app}"
# It is rm -rf'd below before the copy, so it must name a Mattdaemon.app.
[[ "$(basename "$OUT")" == "Mattdaemon.app" ]] || { echo "!! MATTDAEMON_BUILD_OUT must end in /Mattdaemon.app" >&2; exit 2; }

# The bundle is assembled and signed in a temporary folder OUTSIDE the repo and
# only then copied to build/. A repo under ~/Desktop or ~/Documents is usually
# synced by iCloud, whose File Provider keeps putting its own attributes back on
# every file there - faster than any xattr -c can take them off - and codesign
# refuses such a bundle with "resource fork, Finder information, or similar
# detritus not allowed", leaving it unsigned. In a temp folder nothing touches
# it, and a signature made there stays valid when the finished app is copied in.
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/mattdaemon-build.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
APP="$STAGE/Mattdaemon.app"

echo "==> Assembling $OUT (staged in $STAGE)"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# 1. Native binary + Info.plist + app icon
cp "$BIN_PATH/MLSuiteTerminal" "$APP/Contents/MacOS/MLSuiteTerminal"
cp Resources/Info.plist "$APP/Contents/Info.plist"
# The version lives in one place, ../VERSION, which release.sh bumps. Stamped
# into the bundle here so Finder, About and the updater all agree on it.
# release.sh passes the version it is about to release as MATTDAEMON_VERSION,
# so ../VERSION is only written once that build has succeeded.
VERSION="${MATTDAEMON_VERSION:-$(tr -d '[:space:]' < ../VERSION)}"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "!! bad version '$VERSION'" >&2; exit 1; }
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $VERSION" "$APP/Contents/Info.plist"
echo "==> Version $VERSION"
cp Resources/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"

# 2. Python engine (lives one level up in mac-terminal/). Copied into the
#    bundle's Resources so the app carries its own server.
echo "==> Bundling Python engine into Contents/Resources"
cp ../server.py "$APP/Contents/Resources/server.py"
cp ../terminal_manager.py "$APP/Contents/Resources/terminal_manager.py"
cp ../terminal_worktree.py "$APP/Contents/Resources/terminal_worktree.py"
cp ../setup.py "$APP/Contents/Resources/setup.py"
cp ../lifeboat.py "$APP/Contents/Resources/lifeboat.py"
cp ../updater.py "$APP/Contents/Resources/updater.py"
cp ../bugreport.py "$APP/Contents/Resources/bugreport.py"
cp ../agentconn.py "$APP/Contents/Resources/agentconn.py"
cp ../collabrooms.py "$APP/Contents/Resources/collabrooms.py"
cp ../browserbridge.py "$APP/Contents/Resources/browserbridge.py"
# The browser agent (extension + bridge + MCP server). Code only: its audit
# log, skills and tunnel key live in Application Support, never in the bundle.
# ws (the bridge's one dependency) is not in git: npm ci installs exactly the
# version pinned in browser/package-lock.json.
if [[ ! -f ../browser/node_modules/ws/package.json ]]; then
    echo "==> Installing the browser agent's dependency (npm ci)"
    ( cd ../browser && npm ci --omit=dev --no-audit --no-fund ) || { echo "!! npm ci failed in browser/" >&2; exit 1; }
fi
rm -rf "$APP/Contents/Resources/browser"
rsync -a --exclude out --exclude skills --exclude test --exclude 'tunnel/config.json' \
    --exclude '*.log' ../browser/ "$APP/Contents/Resources/browser/"
if [[ ! -f "$APP/Contents/Resources/browser/node_modules/ws/package.json" ]]; then
    echo "!! browser/node_modules/ws is missing - run npm ci in browser/" >&2
    exit 1
fi
echo "$VERSION" > "$APP/Contents/Resources/VERSION"
rm -rf "$APP/Contents/Resources/static"
cp -R ../static "$APP/Contents/Resources/static"

# 2'. The status hooks travel with the app: both scripts, the installer and its
#     one implementation (hookinstall.py), plus a manifest of their hashes and
#     every older version of ours from git. The engine compares ~/.claude
#     against these on start and in Settings > About & updates, so an in-app
#     update that brings new hooks can offer "Update hooks" instead of leaving
#     the old ones in place for ever.
echo "==> Bundling the status hooks"
rm -rf "$APP/Contents/Resources/hooks"
mkdir -p "$APP/Contents/Resources/hooks"
for f in webterm-state.sh webloop-stamp.py install.sh hookinstall.py; do
    cp "../hooks/$f" "$APP/Contents/Resources/hooks/$f"
done
chmod 0755 "$APP/Contents/Resources/hooks/"*.sh "$APP/Contents/Resources/hooks/webloop-stamp.py"
# Fails the build when git cannot list the older versions (see hookinstall.py);
# MATTDAEMON_ALLOW_EMPTY_HOOK_HISTORY=1 builds anyway.
if ! python3 ../hooks/hookinstall.py manifest "$APP/Contents/Resources/hooks/manifest.json" --version "$VERSION"; then
    echo "!! the hooks manifest could not be written - refusing to build" >&2
    exit 1
fi

# 2a. The bundled engine must be able to import itself. A module added to the
#     project but forgotten in the copy list above is otherwise a crash on first
#     launch, and every step between here and there would have looked fine.
echo "==> Verifying the bundled engine imports"
if ! ( cd "$APP/Contents/Resources" && python3 -c "import sys; sys.path.insert(0, 'hooks'); import terminal_worktree, terminal_manager, setup, updater, bugreport, hookinstall; assert hookinstall.load_manifest('hooks')['version']" ); then
    echo "!! the bundled engine does not import - a module is missing from the copy list above" >&2
    exit 1
fi
# 2a'. The list above is hand-written too, so it can miss a new module just
#      like the copy list did (0.4.x shipped without collabrooms.py and the app
#      opened blank). Read every bundled .py, collect every module it imports
#      (top-level and inside functions), and fail when one of them is a project
#      module (../<name>.py) that is not in the bundle.
echo "==> Verifying every project module the engine imports is bundled"
if ! python3 - "$APP/Contents/Resources" .. <<'PY'
import ast, os, sys
res, src = sys.argv[1], sys.argv[2]
local = {f[:-3] for f in os.listdir(src) if f.endswith(".py")}
bundled = set()
for d in (res, os.path.join(res, "hooks")):
    if os.path.isdir(d):
        bundled |= {f[:-3] for f in os.listdir(d) if f.endswith(".py")}
missing = {}
for d in (res, os.path.join(res, "hooks")):
    if not os.path.isdir(d):
        continue
    for f in sorted(os.listdir(d)):
        if not f.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(d, f), encoding="utf-8").read(), f)
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module.split(".")[0]]
            for n in names:
                if n in local and n not in bundled:
                    missing.setdefault(n, set()).add(f)
for n, users in sorted(missing.items()):
    print(f"!! {n}.py is imported by {', '.join(sorted(users))} but not copied into the app", file=sys.stderr)
sys.exit(1 if missing else 0)
PY
then
    echo "!! add the missing module(s) to the copy list in step 2 - refusing to build" >&2
    exit 1
fi
# 2a''. Last line of defence: start the bundled engine for real and require it
#       to get past its imports (a syntax error or any other import-time crash
#       is a blank app too). --help exits right after argparse, after imports.
if ! ( cd "$APP/Contents/Resources" && python3 server.py --help >/dev/null ); then
    echo "!! the bundled server.py crashes on start - refusing to build" >&2
    exit 1
fi

# 2b. Nothing personal travels with the app. mts-config.json holds the working
#     folder and, when one is connected, a VPS token - per-user state that lives
#     in Application Support and must never end up in a bundle somebody else
#     will hold. Fail the build rather than ship one.
if [[ -e "$APP/Contents/Resources/mts-config.json" ]]; then
    echo "!! mts-config.json ended up inside the app - refusing to build" >&2
    exit 1
fi

# 3. Codesign, so Gatekeeper lets a locally-built app launch.
#
#    With a signing identity if this Mac has one, and that is not cosmetic: an
#    ad-hoc signature gives macOS nothing to identify the app by except the hash
#    of the binary, so every rebuild reads as a brand new app and every privacy
#    permission you granted - Documents, Desktop, Full Disk Access - is thrown
#    away. Signed with a stable identity, the permissions you grant once keep
#    working for every build after it.
#
#    Run ./make-signing-cert.sh once to create one. Without it this falls back
#    to ad-hoc, which still builds and still runs - it just forgets.
#
#    Quarantine and other attributes copied in with the sources are stripped
#    first; codesign rejects a bundle carrying Finder info or a resource fork.
xattr -cr "$APP" 2>/dev/null || true

SIGN_ID="${MATTDAEMON_SIGN_ID:-Mattdaemon Local Signing}"
if security find-identity -v -p codesigning 2>/dev/null | grep -qF "$SIGN_ID"; then
    echo "==> Codesigning as \"$SIGN_ID\""
    codesign --force --deep --sign "$SIGN_ID" "$APP"
else
    echo "==> Ad-hoc codesigning (no signing identity found)"
    echo "    Privacy permissions will be forgotten on every rebuild."
    echo "    Run ./make-signing-cert.sh once to stop that."
    codesign --force --deep --sign - "$APP"
fi

codesign --verify --deep --strict "$APP"

# 4. Hand the signed app over to build/. ditto keeps the signature intact.
rm -rf "$OUT"
mkdir -p "$(dirname "$OUT")"
ditto "$APP" "$OUT"
codesign --verify --deep "$OUT"

echo "==> Done: $OUT"

if [[ "$INSTALL" != 1 ]]; then
    echo "Run with: open $OUT   (or: $OUT/Contents/MacOS/MLSuiteTerminal for console logs)"
    echo "Or rebuild with --install to put it in ~/Applications."
    exit 0
fi

# 5. Install, through install-app.sh: the new bundle is checked first, a
#    running copy is quit (tmux sessions survive), and the installed app is
#    MOVED into the updater's kept slot instead of deleted, so Settings offers
#    "Go back to v<it>" and nothing is lost. Installed from the clean staged
#    bundle, never from build/: a repo in an iCloud folder hands its
#    attributes on to anything copied out of it.
./install-app.sh "$APP" --open if-running
