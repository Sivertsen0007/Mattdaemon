#!/usr/bin/env bash
# Build the public tree from this (private) branch, check it, and show what
# would change in the public repo. A dry run unless --apply.
#
#   scripts/export-public.sh [--public DIR] [--skip-tests] [--keep]
#   scripts/export-public.sh --apply (--message FILE | --message-reviewed) [--public DIR]
#
# What it does, in this order:
#   1. clones the public repo's main (DIR, default ~/Documents/Mattdaemon, or
#      $MATTDAEMON_PUBLIC_CLONE) into a temp folder, empties it, and fills it
#      with this branch's committed HEAD (git archive: tracked files only, so
#      nothing uncommitted or untracked can leak),
#   2. keeps ONLY what scripts/public-paths allows (an allow-list of top-level
#      paths, plus nested entries such as one file under audit/). What
#      scripts/private-paths names is taken out; anything that is on neither
#      list stops the export ("new path X: add it to public-paths or
#      private-paths"). The private list also goes into the public .gitignore,
#      and release.sh refuses any tree that has one of its paths,
#   2b. lists every file that is NEW against the public main: each must be in
#      scripts/public-paths by its full path, or --approve-new given after
#      reading the list,
#   2c. refuses any new or changed file that is a copy of a private one (box/,
#      .claude/, ...): same sha256, same once whitespace is gone, or a shared
#      block of 20+ non-trivial lines (scripts/fingerprint.py). Content that is
#      already public, and the known sibling pairs in scripts/box-siblings
#      (private), are let through. Run it from the private branch,
#   3. runs scripts/secretscan.py over every file that would be published, and
#      checks every symlink (no absolute targets, nothing outside the tree or
#      into a private path). Any finding stops the export,
#   4. runs ./run-tests.sh in the exported tree (the box tests skip by
#      themselves there, because box/ is gone). A failure stops the export,
#   5. shows the diff against the public main: a summary here, the full diff
#      in a file whose path it prints,
#   6. writes a neutral commit message (counts only: no private commit subjects
#      ever go public) to a file whose path it prints, and secret-scans it.
#
# --apply   puts the result on the public clone's main as ONE commit (a
#           fast-forward of DIR's main; DIR must be on main, clean, and at the
#           commit the export started from). It never pushes: review it, then
#           `git -C DIR push origin main` yourself. Undo before pushing:
#           `git -C DIR reset --hard HEAD~1`. It needs the message settled:
#   --message FILE      use FILE (edit the draft the dry run printed); it is
#                       secret-scanned, and gets the Exported-From line if it
#                       has none,
#   --message-reviewed  use the generated message as it is, after reading it.
# --approve-new  approve new files that are not in scripts/public-paths, after
#                reading the list the export prints.
# --sibling-lines N  how many lines one export may bring into a public
#                sibling file from its box copy (default 50; see fingerprint.py).
# --public DIR   the public clone to compare with (and, with --apply, write to).
# --skip-tests   leave out step 4 (for a quick look; never for a real export).
# --keep         keep the temp folder (the exported tree) and print its path.
#
# This script and both lists travel to the public repo too; they hold nothing
# private (the private list is the public .gitignore's last lines anyway).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$HERE/.." && pwd)"
PUB="${MATTDAEMON_PUBLIC_CLONE:-$HOME/Documents/Mattdaemon}"
APPLY=0 SKIP_TESTS=0 KEEP=0 MSG_FILE="" MSG_REVIEWED=0 APPROVE_NEW=0 SIBLING_LINES=50
USAGE="usage: $0 [--apply (--message FILE | --message-reviewed)] [--approve-new] [--sibling-lines N] [--public DIR] [--skip-tests] [--keep]"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --apply) APPLY=1; shift ;;
        --message) [[ $# -ge 2 ]] || { echo "$USAGE" >&2; exit 2; }; MSG_FILE="$2"; shift 2 ;;
        --message-reviewed) MSG_REVIEWED=1; shift ;;
        --public) [[ $# -ge 2 ]] || { echo "$USAGE" >&2; exit 2; }; PUB="$2"; shift 2 ;;
        --skip-tests) SKIP_TESTS=1; shift ;;
        --approve-new) APPROVE_NEW=1; shift ;;
        --sibling-lines) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || { echo "$USAGE" >&2; exit 2; }; SIBLING_LINES="$2"; shift 2 ;;
        --keep) KEEP=1; shift ;;
        -h|--help) sed -n '2,57p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "$USAGE" >&2; exit 2 ;;
    esac
done

die() { echo "!! $*" >&2; exit 1; }
say() { echo "==> $*"; }

if [[ "$APPLY" == 1 && -z "$MSG_FILE" && "$MSG_REVIEWED" != 1 ]]; then
    die "--apply needs the commit message settled: --message FILE (the edited draft from the dry run) or --message-reviewed (the generated one, as it is)"
fi
[[ -z "$MSG_FILE" || -f "$MSG_FILE" ]] || die "--message $MSG_FILE: no such file"

PRIVATE_LIST="$SRC/scripts/private-paths"
PUBLIC_LIST="$SRC/scripts/public-paths"
[[ -f "$PRIVATE_LIST" ]] || die "scripts/private-paths is missing - it is the list of what stays private"
[[ -f "$PUBLIC_LIST" ]] || die "scripts/public-paths is missing - it is the list of what may go public"
PATTERNS=()
while IFS= read -r line; do
    line="${line%%#*}"; line="$(echo "$line" | tr -d '[:space:]')"
    [[ -n "$line" ]] && PATTERNS+=("$line")
done < "$PRIVATE_LIST"
[[ ${#PATTERNS[@]} -gt 0 ]] || die "scripts/private-paths lists nothing"

# ── the two repos ──────────────────────────────────────────────────────────
git -C "$SRC" rev-parse --git-dir >/dev/null 2>&1 || die "$SRC is not a git checkout"
[[ -d "$PUB" ]] && git -C "$PUB" rev-parse --git-dir >/dev/null 2>&1 \
    || die "the public clone $PUB is not a git checkout (pass --public DIR)"
PUB="$(cd "$PUB" && pwd)"
[[ "$(git -C "$PUB" rev-parse --show-toplevel)" != "$(git -C "$SRC" rev-parse --show-toplevel)" ]] \
    || die "the public clone and this checkout are the same folder"
git -C "$PUB" rev-parse -q --verify refs/heads/main >/dev/null || die "$PUB has no main branch"
SRC_SHA="$(git -C "$SRC" rev-parse HEAD)"
SRC_BRANCH="$(git -C "$SRC" symbolic-ref -q --short HEAD || true)"
SRC_NAME="${SRC_BRANCH:-detached HEAD} @ ${SRC_SHA:0:9}"
PUB_SHA="$(git -C "$PUB" rev-parse refs/heads/main)"
if ! git -C "$SRC" diff --quiet HEAD -- 2>/dev/null; then
    echo "   note: $SRC has uncommitted changes; only the committed HEAD is exported"
fi
if [[ "$APPLY" == 1 ]]; then
    [[ "$(git -C "$PUB" rev-parse --abbrev-ref HEAD)" == "main" ]] \
        || die "$PUB is not on main - check out main there first"
    [[ -z "$(git -C "$PUB" status --porcelain)" ]] \
        || die "$PUB has uncommitted or untracked files - commit, stash or move them first"
fi

say "Exporting $SRC_NAME against $PUB main @ ${PUB_SHA:0:9}"

T="${TMPDIR:-/tmp}"; WORK="$(mktemp -d "${T%/}/mattdaemon-export.XXXXXX")"
TREE="$WORK/tree"
cleanup() { if [[ "$KEEP" == 1 ]]; then echo "   kept: $TREE"; else rm -rf "$WORK"; fi; }
trap cleanup EXIT

# ── 1. the tree ────────────────────────────────────────────────────────────
git clone -q --no-checkout -b main "$PUB" "$TREE"
git -C "$TREE" checkout -q main
# Leave the clone's .git alone; everything else goes, then HEAD comes in.
find "$TREE" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
git -C "$SRC" archive --format=tar HEAD | tar -x -C "$TREE"

# ── 2. only what public-paths allows ──────────────────────────────────────
if ! python3 - "$TREE" "$PUBLIC_LIST" "$PRIVATE_LIST" > "$WORK/removed" 2> "$WORK/new" <<'PY'
import os, shutil, sys
sys.path.insert(0, os.path.join(os.path.dirname(sys.argv[2])))
import secretscan
tree, allow, private = sys.argv[1], secretscan.load_patterns(sys.argv[2]), secretscan.load_patterns(sys.argv[3])
allow_set = set(allow)
new = []

def walk(rel_dir):
    for name in sorted(os.listdir(os.path.join(tree, rel_dir))):
        if not rel_dir and name == ".git":
            continue
        rel = os.path.join(rel_dir, name) if rel_dir else name
        full = os.path.join(tree, rel)
        if rel in allow_set:
            continue
        if secretscan.is_private(rel, private, os.path.isdir(full) and not os.path.islink(full)):
            shutil.rmtree(full) if os.path.isdir(full) and not os.path.islink(full) else os.remove(full)
            print(rel)
        elif (os.path.isdir(full) and not os.path.islink(full)
              and any(a.startswith(rel + "/") for a in allow)):
            walk(rel)
            if not os.listdir(full):
                os.rmdir(full)
        else:
            new.append(rel)

walk("")
# Then a private name at any depth inside an allowed folder (static/.claude/,
# hooks/box/ ...): taken out as well.
for d, dirs, files in os.walk(tree):
    if d == tree:
        dirs[:] = [x for x in dirs if x != ".git"]
    for name in list(dirs) + files:
        full = os.path.join(d, name)
        rel = os.path.relpath(full, tree)
        isdir = os.path.isdir(full) and not os.path.islink(full)
        if secretscan.is_private(rel, private, isdir):
            shutil.rmtree(full) if isdir else os.remove(full)
            print(rel)
            if name in dirs:
                dirs.remove(name)
for rel in new:
    sys.stderr.write("new path %s: add it to scripts/public-paths or scripts/private-paths\n" % rel)
sys.exit(1 if new else 0)
PY
then
    sed 's/^/   /' "$WORK/new" >&2
    die "the branch has paths that are on neither list - nothing was exported"
fi
REMOVED="$(tr '\n' ' ' < "$WORK/removed" | sed 's/ *$//')"
say "Private paths removed: ${REMOVED:-none (none of them are on this branch)}"
{
    git -C "$SRC" show HEAD:.gitignore 2>/dev/null || true
    echo
    echo "# Private: VPS box engine copies, test agents and audit reports stay off the public repo"
    printf '%s\n' "${PATTERNS[@]}"
} > "$TREE/.gitignore"
git -C "$TREE" add -A
# Belt and braces: nothing private is in the index after all that (box/ and
# .claude/ at any depth included).
git -C "$TREE" ls-files > "$WORK/files"
left="$(python3 - "$PRIVATE_LIST" "$WORK/files" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(sys.argv[1])))
import secretscan
pats = secretscan.load_patterns(sys.argv[1])
for rel in open(sys.argv[2]).read().split("\n"):
    if rel and secretscan.is_private(rel, pats):
        print(rel)
PY
)"
[[ -z "$left" ]] || die "private files are still in the export:
$left"

# ── 2b. every NEW file is approved by name ─────────────────────────────────
# A file that public main does not have yet must be listed by its full path in
# scripts/public-paths, or the whole list approved with --approve-new after
# reading it. (--no-renames: a copy or a move is a new file, not a rename.)
git -C "$TREE" diff --cached --no-renames --name-only --diff-filter=A main > "$WORK/new-files"
if [[ -s "$WORK/new-files" ]]; then
    say "New files (not on the public main yet):"
    unlisted=()
    while IFS= read -r f; do
        if grep -qxF "$f" "$PUBLIC_LIST"; then echo "   $f"
        else echo "   $f   <- not in scripts/public-paths"; unlisted+=("$f"); fi
    done < "$WORK/new-files"
    if [[ ${#unlisted[@]} -gt 0 && "$APPROVE_NEW" != 1 ]]; then
        die "${#unlisted[@]} new file(s) above are not approved - add each to scripts/public-paths by its full path, or read them and pass --approve-new"
    fi
    [[ ${#unlisted[@]} -eq 0 ]] || echo "   (approved with --approve-new: ${unlisted[*]})"
fi

# ── 2c. no copy of a private file ─────────────────────────────────────────
# The files taken out (box/, .claude/, ...) as they are on the branch, against
# every new or changed file: same bytes, same bytes but for whitespace, or a
# shared block of 20+ lines refuses, unless that content is already public or
# the pair is a known sibling (scripts/box-siblings, private).
mkdir -p "$WORK/private" "$WORK/baseline"
if [[ -s "$WORK/removed" ]]; then
    # shellcheck disable=SC2046
    git -C "$SRC" archive --format=tar HEAD -- $(cat "$WORK/removed") | tar -x -C "$WORK/private"
else
    echo "   note: no private files on this branch to fingerprint against (run this from the private branch)"
fi
git -C "$TREE" archive --format=tar main | tar -x -C "$WORK/baseline"
git -C "$TREE" diff --cached --no-renames --name-only --diff-filter=AM main > "$WORK/changed"
SIBLINGS="$WORK/private/scripts/box-siblings"
if ! python3 "$SRC/scripts/fingerprint.py" "$TREE" --files "$WORK/changed" --private "$WORK/private" \
        --baseline "$WORK/baseline" --siblings "$SIBLINGS" --sibling-lines "$SIBLING_LINES" > "$WORK/copies"; then
    sed 's/^/   /' "$WORK/copies" >&2
    die "$(wc -l < "$WORK/copies" | tr -d ' ') exported file(s) above are copies of private ones, or bring too much from a box sibling - nothing was exported"
fi
say "Private-copy check of $(wc -l < "$WORK/changed" | tr -d ' ') new or changed files against $(find "$WORK/private" -type f | wc -l | tr -d ' ') private ones: clean"

# ── 3. secret scan, symlinks included ─────────────────────────────────────
say "Secret scan of $(wc -l < "$WORK/files" | tr -d ' ') files (and their symlink targets)"
if ! python3 "$SRC/scripts/secretscan.py" "$TREE" --list "$WORK/files" --private "$PRIVATE_LIST" > "$WORK/scan"; then
    sed 's/^/   /' "$WORK/scan" >&2
    die "the secret scan found $(wc -l < "$WORK/scan" | tr -d ' ') thing(s) above - nothing was exported. Fix them on the branch (or mark a line that really must stay with 'secretscan: allow')"
fi
echo "   clean"

# ── 4. tests ───────────────────────────────────────────────────────────────
if [[ "$SKIP_TESTS" == 1 ]]; then
    say "Tests skipped (--skip-tests)"
else
    say "Running ./run-tests.sh in the exported tree (box tests skip there)"
    if ! ( cd "$TREE" && ./run-tests.sh ) > "$WORK/tests.log" 2>&1; then
        sed -n '/=== summary ===/,$p' "$WORK/tests.log" | sed 's/^/   /' >&2
        KEEP=1
        die "the tests failed in the exported tree - nothing was exported (log: $WORK/tests.log)"
    fi
    sed -n '/=== summary ===/,$p' "$WORK/tests.log" | grep -E '^(passed|ISOLATION|SKIP)' | sed 's/^/   /'
    git -C "$TREE" diff --quiet || die "the tests changed tracked files in the export - nothing was exported"
fi

# ── 5. the diff ────────────────────────────────────────────────────────────
STAMP="$(date +%Y%m%d-%H%M%S)"
DIFF="${T%/}/mattdaemon-export-$STAMP.diff"
if git -C "$TREE" diff --cached --quiet main; then
    say "No difference from the public main: nothing to export."
    exit 0
fi
git -C "$TREE" diff --cached --binary main > "$DIFF"
say "Changes against the public main:"
git -C "$TREE" diff --cached --name-status main | sed 's/^/   /'
git -C "$TREE" diff --cached --shortstat main | sed 's/^/  /'
echo "   full diff: $DIFF"

# ── 6. the commit message ─────────────────────────────────────────────────
# Counts only. A private commit subject can name anything, so none is copied.
count() { git -C "$TREE" diff --cached --name-status main | grep -c "^$1" || true; }
DRAFT="${T%/}/mattdaemon-export-$STAMP.msg"
{
    echo "Public export: $(git -C "$TREE" diff --cached --name-only main | wc -l | tr -d ' ') files changed"
    echo
    git -C "$TREE" diff --cached --shortstat main | sed 's/^ *//'
    echo "$(count A) added, $(count M) modified, $(count D) deleted."
    echo
    echo "Exported-From: $SRC_SHA"
} > "$DRAFT"
MSG="$WORK/message"
if [[ -n "$MSG_FILE" ]]; then
    cp "$MSG_FILE" "$MSG"
    grep -q '^Exported-From: ' "$MSG" || printf '\nExported-From: %s\n' "$SRC_SHA" >> "$MSG"
else
    cp "$DRAFT" "$MSG"
fi
grep -q '[^[:space:]]' <(grep -v '^Exported-From: ' "$MSG") || die "the commit message is empty"
if ! python3 "$SRC/scripts/secretscan.py" --file "$MSG" > "$WORK/msgscan"; then
    sed "s|^$MSG|   message|" "$WORK/msgscan" >&2
    die "the commit message has the thing(s) above in it - nothing was exported"
fi

if [[ "$APPLY" != 1 ]]; then
    say "Dry run: $PUB is untouched. The commit message (draft: $DRAFT):"
    sed 's/^/   | /' "$MSG"
    echo "   Edit the draft if you like, then:"
    echo "     $0 --apply --message $DRAFT"
    echo "   or, to use it as it is: $0 --apply --message-reviewed"
    echo "   Either makes ONE commit on $PUB main and never pushes."
    exit 0
fi

# ── apply: one commit, fast-forwarded onto the public main ─────────────────
[[ "$(git -C "$PUB" rev-parse refs/heads/main)" == "$PUB_SHA" ]] \
    || die "$PUB main moved while the export ran - run it again"
ID=()
for k in user.name user.email; do
    v="$(git -C "$PUB" config "$k" || true)"; [[ -n "$v" ]] && ID+=(-c "$k=$v")
done
git -C "$TREE" ${ID[@]+"${ID[@]}"} commit -q -F "$MSG"
NEW="$(git -C "$TREE" rev-parse HEAD)"
git -C "$PUB" fetch -q "$TREE" "$NEW"
git -C "$PUB" merge -q --ff-only "$NEW" \
    || die "could not fast-forward $PUB main to the export - nothing was changed there"
say "Committed ${NEW:0:9} on $PUB main (not pushed)."
echo "   review:  git -C $PUB show --stat HEAD"
echo "   undo:    git -C $PUB reset --hard HEAD~1"
echo "   publish: git -C $PUB push origin main   (yours to run)"
