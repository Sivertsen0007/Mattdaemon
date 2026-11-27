#!/usr/bin/env bash
# Install the status-dot hooks into ~/.claude on this Mac.
#
# The dots are not drawn from the pane alone. A session that has stopped and a
# session that is waiting on a permission prompt can look identical on screen,
# and a /loop between iterations looks finished. These two hooks stamp what
# Claude actually DID onto the tmux session, and terminal_manager.py reads the
# stamps back:
#
#   webterm-state.sh   @webstate - the session's own account of itself, off
#                      SessionStart / Stop / PermissionRequest / Notification /
#                      PreToolUse / PostToolUse / SubagentStart / SubagentStop /
#                      UserPromptSubmit.
#   webloop-stamp.py   @webloop  - a looping session's deadline, taken from the
#                      loop's own ScheduleWakeup / CronCreate call, so a dead
#                      loop goes honestly green instead of sitting yellow.
#
# Without them the app falls back to screen-scraping and the dots are wrong in
# exactly the cases they exist for. That is why they ship here and not only in
# one person's home directory.
#
# Safe to re-run: the copy is unconditional (the repo is the source of truth),
# the settings wiring is skipped per entry if an identical one is already there,
# and settings.json is backed up before it is touched.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.claude/hooks"
SETTINGS="$HOME/.claude/settings.json"

mkdir -p "$DEST"
install -m 0755 "$SRC/webterm-state.sh" "$DEST/webterm-state.sh"
install -m 0755 "$SRC/webloop-stamp.py" "$DEST/webloop-stamp.py"
echo "==> Installed hooks into ${DEST/#$HOME/~}"

# The wiring. webloop-stamp guards on $TMUX because outside a tmux session there
# is nothing to stamp, and ends `; true` so a failed stamp never fails the hook
# and so never blocks Claude.
python3 - "$SETTINGS" "$DEST" <<'PY'
import json, io, os, re, shutil, sys, tempfile, time

settings, dest = sys.argv[1], sys.argv[2]
state = f'"{dest}/webterm-state.sh"'
loop  = f'[ -n "$TMUX" ] && python3 "$HOME/.claude/hooks/webloop-stamp.py"'

# Every event webterm-state.sh knows how to answer, plus the two the loop stamp
# needs: PostToolUse to see the booking, Stop to roll the deadline forward.
WANT = {
    "SessionStart":      [f"{state} SessionStart"],
    "UserPromptSubmit":  [f"{state} UserPromptSubmit"],
    "PreToolUse":        [f"{state} PreToolUse"],
    "PostToolUse":       [f"{loop} PostToolUse >/dev/null 2>&1; true", f"{state} PostToolUse"],
    "PermissionRequest": [f"{state} PermissionRequest"],
    "Notification":      [f"{state} Notification"],
    "SubagentStart":     [f"{state} SubagentStart"],
    "SubagentStop":      [f"{state} SubagentStop"],
    "Stop":              [f"{loop} Stop >/dev/null 2>&1; true", f"{state} Stop"],
}

d = {}
text = None
if os.path.exists(settings):
    with io.open(settings, encoding="utf-8") as f:
        text = f.read()
    d = json.loads(text)          # a broken settings.json should stop us, loudly
    shutil.copy2(settings, f"{settings}.bak-{time.strftime('%Y%m%d-%H%M%S')}")


def indent_of(text):
    """The file's own indentation, so the rewrite differs only where it must:
    a tab, N spaces, or None for a file written on one line. New files get 2."""
    if text is None:
        return 2
    m = re.search(r"\n([ \t]+)\S", text)
    if not m:
        return None if "\n" not in text.strip() else 2
    ws = m.group(1)
    return "\t" if ws.startswith("\t") else len(ws)


def write_atomic(path, data, like):
    """Temp file in the same folder, fsync, os.replace: a crash or a full disk
    leaves the old settings.json whole, never half a file Claude cannot read."""
    body = json.dumps(data, indent=indent_of(like), ensure_ascii=False)
    if like is None or like.endswith("\n"):
        body += "\n"
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass

hooks = d.setdefault("hooks", {})
added = 0
for event, cmds in WANT.items():
    entries = hooks.setdefault(event, [])
    present = {h.get("command") for e in entries for h in e.get("hooks", [])}
    new = [c for c in cmds if c not in present]
    if new:
        entries.append({"matcher": "", "hooks": [{"type": "command", "command": c} for c in new]})
        added += len(new)

if added or text is None:
    write_atomic(settings, d, text)

print(f"==> Wired {added} hook command(s) into {settings.replace(os.path.expanduser('~'), '~')}"
      if added else "==> Hooks already wired, settings.json unchanged in substance")
PY

echo "==> Done. Restart Claude Code sessions for the hooks to take effect."
