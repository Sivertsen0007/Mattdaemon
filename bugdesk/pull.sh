#!/usr/bin/env bash
# Pull every bug report from the bug desk on the VPS and list the new ones.
#
#   bugdesk/pull.sh [--all]
#
# Reports are copied (never moved) over SSH into ~/Documents/Mattdaemon-bugs,
# one folder per month, and the ones not seen at the last pull are summarised.
# --all lists every report, not only the new ones. Needs the vps-root SSH host
# (MATTDAEMON_BUGS_HOST= set to empty copies from a local folder instead).
set -euo pipefail
HOST="${MATTDAEMON_BUGS_HOST-vps-root}"
REMOTE="${MATTDAEMON_BUGS_REMOTE:-/home/aihub/mattdaemon-bugs/}"
LOCAL="${MATTDAEMON_BUGS_LOCAL:-$HOME/Documents/Mattdaemon-bugs}"
ALL=0; [[ "${1:-}" == "--all" ]] && ALL=1

mkdir -p "$LOCAL"
SRC="$REMOTE"; [[ -n "$HOST" ]] && SRC="$HOST:$REMOTE"
rsync -a --exclude '.*.tmp' "$SRC" "$LOCAL/"

python3 - "$LOCAL" "$ALL" <<'PY'
import glob, json, os, sys
local, show_all = sys.argv[1], sys.argv[2] == "1"
seen_file = os.path.join(local, ".seen")
seen = set(open(seen_file).read().split()) if os.path.exists(seen_file) else set()
reports = []
for p in sorted(glob.glob(os.path.join(local, "*", "*.json"))):
    try:
        r = json.load(open(p))
    except ValueError:
        continue
    if not isinstance(r, dict):
        continue
    r["_path"] = p
    # A report without an id (hand-dropped, an older format) is still listed:
    # its file name stands in, so it is seen once and not again.
    r["_id"] = str(r.get("id") or os.path.splitext(os.path.basename(p))[0])
    reports.append(r)
new = [r for r in reports if r["_id"] not in seen]
shown = reports if show_all else new
print("%d reports in total, %d new since the last pull.\n" % (len(reports), len(new)))
for r in shown:
    m = r.get("meta")
    m = m if isinstance(m, dict) else {}    # a hand-dropped report may carry anything here
    print("-" * 72)
    print("%s  v%s  macOS %s  %s%s" % (r.get("received") or "?", r.get("version") or "?", m.get("macos") or "?",
                                     m.get("page") or "?", "  [screenshot]" if r.get("screenshot") else ""))
    if r.get("contact"):
        print("From: " + r["contact"])
    print(r.get("text") or "(no text)")
    if r.get("expected"):
        print("Expected: " + r["expected"])
    print(r["_path"])
with open(seen_file, "w") as f:
    f.write("\n".join(sorted(seen | {r["_id"] for r in reports})))
PY
