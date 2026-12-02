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
# Safe to re-run: the scripts are copied when they differ (the repo is the
# source of truth), the settings wiring is skipped per entry if an identical one
# is already there, settings.json is backed up before it is touched and written
# atomically in its own indentation.
#
# The logic lives in hookinstall.py, next to this file: the app bundles the same
# module and uses it for Settings > About & updates > Update hooks, so there is
# exactly one implementation (install-test.sh runs this script).
set -euo pipefail

exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/hookinstall.py" install
