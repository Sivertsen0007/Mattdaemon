#!/usr/bin/env bash
# Cut a Mattdaemon release: bump VERSION, build, sign, zip, tag, publish.
#
#   ./release.sh patch|minor|major|X.Y.Z [--notes FILE] [--dry-run] [--allow-branch] [--skip-tests]
#   ./release.sh --publish-only [--notes FILE] [--allow-branch]
#
# Every copy of the app installed from a release checks GitHub for the newest
# one and offers it ("Update now"), so publishing here IS shipping to everyone.
#
# --notes FILE   the release notes people see in the update box. Without it the
#                notes are the commit subjects since the last tag - fine for a
#                quick release, but written notes read far better.
# --dry-run      build and zip into dist/ but change nothing: no commit, no tag,
#                no push, no GitHub release.
# --allow-branch release from a branch other than main.
# --skip-tests   do not run ./run-tests.sh first. Without it the whole suite
#                runs before anything is built, and a single failure stops the
#                release: every installed copy is offered what this publishes.
# --publish-only finish a release whose publish step failed half way (the
#                "Release vX" commit and tag are made, dist/ holds the zip):
#                creates or completes the GitHub release, pushes the tag, and
#                makes the release public. Safe to run again: a release that
#                is already public is left exactly as it is (its zip is never
#                uploaded again under copies that may be downloading it).
#
# Safe after a failure at any step:
#   - VERSION is written only once the build is signed and checked (the build
#     is told the new version through MATTDAEMON_VERSION), so a failed build
#     leaves the tree exactly as it was,
#   - a failure before anything is pushed takes the local commit and tag back,
#   - the GitHub release is made as a draft BEFORE the tag is pushed and is
#     made public only after, so a failed gh never leaves a tag on GitHub with
#     no release behind it (installed copies only ever see published releases),
#   - untracked files under static/ or hooks/, or untracked .py files, are
#     refused: build.sh copies all of static/, so they would ship in the zip
#     without being in the tag.
#
# Must run on the Mac that holds the "Mattdaemon Local Signing" certificate.
# Installed copies only accept an update signed by the same certificate as
# themselves, so a release signed with anything else (or ad-hoc) would be
# refused by every one of them - this script refuses to publish one.
set -euo pipefail
cd "$(dirname "$0")"

BUMP="" NOTES_FILE="" DRY=0 ALLOW_BRANCH=0 PUBLISH_ONLY=0 SKIP_TESTS=0
USAGE="usage: $0 patch|minor|major|X.Y.Z [--notes FILE] [--dry-run] [--allow-branch] [--skip-tests]"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --notes) NOTES_FILE="$2"; shift 2 ;;
        --dry-run) DRY=1; shift ;;
        --publish-only) PUBLISH_ONLY=1; shift ;;
        --allow-branch) ALLOW_BRANCH=1; shift ;;
        --skip-tests) SKIP_TESTS=1; shift ;;
        patch|minor|major) BUMP="$1"; shift ;;
        [0-9]*)
            # Installed copies compare plain X.Y.Z numbers only: a "0.4.0-rc1"
            # or "1.2" would never be offered, or be offered wrongly.
            [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
                || { echo "!! '$1' is not a version Mattdaemon can release: use three numbers, like 0.4.0 (no -rc, no v, no fourth part)" >&2; exit 2; }
            BUMP="$1"; shift ;;
        *) echo "$USAGE" >&2; exit 2 ;;
    esac
done
[[ -n "$BUMP" || "$PUBLISH_ONLY" == 1 ]] || { echo "$USAGE" >&2; exit 2; }

REPO="Sivertsen0007/Mattdaemon"
ASSET="Mattdaemon-macOS-arm64.zip"
SIGN_ID="${MATTDAEMON_SIGN_ID:-Mattdaemon Local Signing}"
# The build step. Tests point this at a stand-in; a release uses build.sh.
BUILD_CMD="${MATTDAEMON_BUILD_CMD:-./macapp/build.sh release}"
# The test gate. Tests point this at a stand-in; a release runs the full suite.
TEST_CMD="${MATTDAEMON_TEST_CMD:-./run-tests.sh}"

die() { echo "!! $*" >&2; exit 1; }

gh_token() {
    if [[ -z "${GH_TOKEN:-}" ]]; then
        # git already talks to GitHub through the keychain; gh can borrow that token.
        GH_TOKEN="$(printf 'host=github.com\nprotocol=https\n\n' \
            | git -c credential.helper=osxkeychain credential fill 2>/dev/null \
            | sed -n 's/^password=//p')"
        export GH_TOKEN
    fi
}

# Draft first, tag second, public last. A draft creates no tag on GitHub and
# is invisible to installed copies (they read releases/latest), so until the
# last line nothing anybody runs can see a half-made release.
publish() {
    local ver="$1" notes="$2" sha
    local is_draft assets
    sha="$(git rev-parse "v$ver^{commit}")"
    gh_token
    if is_draft="$(gh release view "v$ver" -R "$REPO" --json isDraft -q .isDraft 2>/dev/null)"; then
        assets="$(gh release view "v$ver" -R "$REPO" --json assets -q '.assets[].name' 2>/dev/null || true)"
        if [[ "$is_draft" == "false" ]]; then
            # Already public: copies may be checking or downloading it right
            # now. A --clobber upload deletes and re-adds the asset (a window
            # with no zip, a 404 mid-download, a new sha256 under a copy that
            # read the old one), so a public release is never re-uploaded.
            if grep -qxF "$ASSET" <<<"$assets"; then
                echo "==> v$ver is already public with $ASSET on it - nothing uploaded or changed."
                return 0
            fi
            gh release upload "v$ver" "dist/$ASSET" -R "$REPO" \
                || die "v$ver is public but has no $ASSET, and the upload failed - fix it and run: $0 --publish-only"
            echo "==> v$ver was public without $ASSET; uploaded it."
            return 0
        fi
        gh release upload "v$ver" "dist/$ASSET" -R "$REPO" --clobber \
            || die "could not upload dist/$ASSET to the v$ver draft - fix it and run: $0 --publish-only"
    else
        gh release create "v$ver" "dist/$ASSET" -R "$REPO" --draft --target "$sha" \
            --title "Mattdaemon $ver" --notes-file "$notes" \
            || die "could not create the v$ver release on GitHub (no tag was pushed) - fix it and run: $0 --publish-only"
    fi
    git push origin "v$ver" \
        || die "the v$ver draft is on GitHub but the tag did not push - run: $0 --publish-only"
    gh release edit "v$ver" -R "$REPO" --draft=false --latest \
        || die "the v$ver tag is pushed but the release is still a draft - run: $0 --publish-only"
    echo "==> Published v$ver. Installed copies offer it at their next start, or within a day."
}

# ── preflight ──────────────────────────────────────────────────────────────
# Releases come from the PUBLIC repo only. The private branch (stability/*,
# with box/, .claude/ and the audit reports) is turned into the public tree by
# scripts/export-public.sh first; this refuses any tree that still holds one of
# the paths in scripts/private-paths, tracked or just lying on disk.
[[ -f scripts/private-paths ]] \
    || die "scripts/private-paths is missing - release from the public repo, made by scripts/export-public.sh"
PRIVATE_HITS=""
while IFS= read -r pat; do
    pat="${pat%%#*}"; pat="$(echo "$pat" | tr -d '[:space:]')"
    [[ -n "$pat" ]] || continue
    rel="${pat#/}"; rel="${rel%/}"
    if [[ "$pat" != /* && "$rel" != */* ]]; then
        # No slash: a folder (or file) of that name at ANY depth, as in
        # .gitignore - box/ and .claude/ are refused wherever they sit.
        tracked="$(git ls-files -- ":(glob)**/$rel" ":(glob)**/$rel/**" | head -1)"
        found="$(find . \( -path ./.git -o -path ./macapp/.build -o -path ./macapp/build -o -path ./dist \) -prune \
                 -o -name "$rel" -print 2>/dev/null | head -1)"
        if [[ -n "$tracked" || -n "$found" ]]; then PRIVATE_HITS+=" ${tracked:-${found#./}}"; fi
        continue
    fi
    tracked="$(git ls-files -- ":(glob)$rel" ":(glob)$rel/**" | head -1)"
    # shellcheck disable=SC2206
    ondisk=( $rel )
    if [[ -n "$tracked" || -e "${ondisk[0]}" ]]; then PRIVATE_HITS+=" $rel"; fi
done < scripts/private-paths
[[ -z "$PRIVATE_HITS" ]] || die "this tree has private paths:$PRIVATE_HITS
releases are cut from the public clone (~/Documents/Mattdaemon), never from the
private branch: run scripts/export-public.sh on the private branch to bring the
changes over, then release from the public clone (see RELEASING.md)"
case "$(git rev-parse --abbrev-ref HEAD)" in
    stability/*|step/*) die "on the private branch $(git rev-parse --abbrev-ref HEAD) - releases come from the public repo's main (see RELEASING.md)" ;;
esac
git diff --quiet && git diff --cached --quiet || die "uncommitted changes - commit or stash them first"
UNTRACKED="$(git ls-files --others --exclude-standard -- static hooks '*.py')"
[[ -z "$UNTRACKED" ]] || die "untracked files would ship in the app but not be in the tag:
$UNTRACKED
add them to git or move them away first"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$BRANCH" != "main" && "$ALLOW_BRANCH" != 1 ]]; then
    die "on branch $BRANCH - releases come from main (or pass --allow-branch)"
fi
security find-identity -v -p codesigning 2>/dev/null | grep -qF "$SIGN_ID" \
    || die "signing identity \"$SIGN_ID\" is not on this Mac - releases must be signed with it"

CUR="$(tr -d '[:space:]' < VERSION)"
[[ "$CUR" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "VERSION says '$CUR', which is not X.Y.Z - fix the file first"

if [[ "$PUBLISH_ONLY" == 1 ]]; then
    git rev-parse -q --verify "refs/tags/v$CUR" >/dev/null \
        || die "no local tag v$CUR - nothing half-published to finish"
    [[ "$(git rev-parse "v$CUR^{commit}")" == "$(git rev-parse HEAD)" ]] \
        || die "HEAD is not the v$CUR release commit - --publish-only finishes the release just made"
    [[ -f "dist/$ASSET" ]] || die "dist/$ASSET is missing - build it again with: $0 $CUR (after deleting tag v$CUR)"
    ZVER="$(unzip -p "dist/$ASSET" "Mattdaemon.app/Contents/Info.plist" 2>/dev/null \
            | plutil -extract CFBundleShortVersionString raw -o - - 2>/dev/null || true)"
    [[ "$ZVER" == "$CUR" ]] || die "dist/$ASSET is version ${ZVER:-unknown}, not $CUR"
    NOTES="$(mktemp)"
    trap 'rm -f "$NOTES"' EXIT
    if [[ -n "$NOTES_FILE" ]]; then cp "$NOTES_FILE" "$NOTES"
    else git tag -l --format='%(contents)' "v$CUR" > "$NOTES"; fi
    git push origin "$BRANCH"
    publish "$CUR" "$NOTES"
    exit 0
fi
IFS=. read -r MA MI PA <<<"$CUR"
case "$BUMP" in
    patch) NEW="$MA.$MI.$((PA + 1))" ;;
    minor) NEW="$MA.$((MI + 1)).0" ;;
    major) NEW="$((MA + 1)).0.0" ;;
    *) NEW="$BUMP" ;;
esac
python3 - "$CUR" "$NEW" <<'EOF' || die "new version $NEW is not newer than $CUR"
import sys
a, b = (tuple(map(int, v.split("."))) for v in sys.argv[1:3])
sys.exit(0 if b > a else 1)
EOF
git rev-parse -q --verify "refs/tags/v$NEW" >/dev/null && die "tag v$NEW already exists"

PREV_TAG="$(git describe --tags --abbrev=0 2>/dev/null || true)"
NOTES="$(mktemp)"
trap 'rm -f "$NOTES"' EXIT
if [[ -n "$NOTES_FILE" ]]; then
    cp "$NOTES_FILE" "$NOTES"
else
    git log ${PREV_TAG:+"$PREV_TAG"..HEAD} --no-merges --format='- %s' > "$NOTES"
fi
[[ -s "$NOTES" ]] || die "release notes are empty"

echo "==> Mattdaemon $CUR -> $NEW (from $BRANCH, previous tag ${PREV_TAG:-none})"
echo "---- notes ----"; cat "$NOTES"; echo "---------------"

# ── tests ──────────────────────────────────────────────────────────────────
# Before anything is built: a release goes to every installed copy, so it goes
# out only from a tree whose tests all pass.
if [[ "$SKIP_TESTS" == 1 ]]; then
    echo "==> Tests skipped (--skip-tests)"
else
    echo "==> Running the tests first: $TEST_CMD (skip with --skip-tests)"
    $TEST_CMD || die "the tests failed - nothing was built, committed or published. Fix them, or pass --skip-tests if you are sure"
fi

# ── build ──────────────────────────────────────────────────────────────────
# VERSION in the tree is not touched yet: the build gets the new version from
# MATTDAEMON_VERSION, so a failed build (or a dry run) leaves nothing to undo.
MATTDAEMON_VERSION="$NEW" $BUILD_CMD
APP="macapp/build/Mattdaemon.app"
# -dvv: the Authority line only shows from the second level of detail. Read
# into a variable first so grep -q cannot cut codesign off under pipefail.
SIGINFO="$(codesign -dvv "$APP" 2>&1 || true)"
SIGREQ="$(codesign -d -r- "$APP" 2>&1 || true)"
[[ "$SIGINFO" == *"Authority=$SIGN_ID"* && "$SIGREQ" == *"certificate leaf"* ]] \
    || die "the build is not signed by \"$SIGN_ID\" - refusing to publish it"
[[ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "$APP/Contents/Info.plist")" == "$NEW" ]] \
    || die "the build does not carry version $NEW"

mkdir -p dist
rm -f "dist/$ASSET"
ditto -c -k --keepParent "$APP" "dist/$ASSET"
SHA="$(shasum -a 256 "dist/$ASSET" | cut -d' ' -f1)"
echo "==> dist/$ASSET  sha256 $SHA"

if [[ "$DRY" == 1 ]]; then
    echo "==> Dry run: nothing committed, tagged or published. VERSION is still $CUR."
    exit 0
fi

# ── publish ────────────────────────────────────────────────────────────────
# Until the branch is pushed, a failure takes the local commit and tag back,
# so the next run starts from the same tree as this one did.
START="$(git rev-parse HEAD)"
PUSHED=0
undo_local() {
    if [[ "$PUSHED" == 0 ]]; then
        git tag -d "v$NEW" >/dev/null 2>&1 || true
        if [[ "$(git rev-parse HEAD)" != "$START" ]]; then git reset -q --soft "$START"; fi
        git restore --staged VERSION 2>/dev/null || true
        echo "$CUR" > VERSION
        echo "!! nothing was pushed; the release commit and tag were taken back" >&2
    fi
    rm -f "$NOTES"
}
trap undo_local EXIT
echo "$NEW" > VERSION
git add VERSION
git commit -q -m "Release v$NEW"
git tag -a "v$NEW" -F "$NOTES"
git push origin "$BRANCH"
PUSHED=1
trap 'rm -f "$NOTES"' EXIT
publish "$NEW" "$NOTES"
