#!/usr/bin/env bash
# Mattdaemon status hook - the Mac half of the web-terminal status dots.
#
# Stamps @webstate on the tmux session so the app's poll can colour the dot from
# what Claude/Codex actually DID, instead of only from what its screen happens to
# say. The box has had this since 2026-08-26 (~/.claude/hooks/webterm-state.sh on
# the VPS); the Mac never got it, so local sessions ran on screen-scraping alone -
# which is why the VPS dots were right and the Mac's were not.
#
# Differences from the box's copy, on purpose:
#   - socket scope is `mlsterm` (Mattdaemon's tmux server), not `aihub-web`
#   - no Telegram push. The box owns pushes, and they are muted anyway; here the
#     dot IS the notification, since the app is on screen.
#   - the @webloop stamp is NOT delegated from here for the events where
#     settings.json already runs webloop-stamp.py on its own (PostToolUse +
#     Stop): calling it twice per event would just burn a python start. Only
#     SessionStart is delegated, which settings.json does not wire to it.
#
# Best-effort by design: never blocks Claude, always exits 0.
# Invoked from ~/.claude/settings.json as: webterm-state.sh <EventName>
EVENT="${1:-}"
JSON="$(cat 2>/dev/null)"

# Only inside a Mattdaemon tmux session. $TMUX is "<socket path>,<pid>,<idx>",
# and Mattdaemon's server is -L mlsterm, so its path carries that name. Any other
# Claude on this Mac - a plain terminal, the VS Code one, a farm worker - has no
# $TMUX or a different socket, and falls straight out here.
case "${TMUX:-}" in
  *mlsterm*) ;;
  *) exit 0 ;;
esac

TMUX_BIN="$(command -v tmux 2>/dev/null)"
[ -z "$TMUX_BIN" ] && TMUX_BIN="$HOME/.local/bin/tmux"
[ -x "$TMUX_BIN" ] || exit 0
tmuxb() { "$TMUX_BIN" "$@" 2>/dev/null; }

# Only the app's own sessions (web-<sid>). Anything else sharing the socket must
# not paint a dot that belongs to no row.
case "$(tmuxb display-message -p '#{session_name}')" in
  web-*) ;;
  *) exit 0 ;;
esac

# kind:epoch - the epoch is what lets classify_session age a `working` stamp out,
# so a session whose agent died mid-turn (never firing Stop) cannot sit yellow.
stamp() { tmuxb set-option "@webstate" "$1:$(date +%s)"; }

# @webneed is WHY this session wants you: `kind|epoch|headline`.
#
# The pane can tell you a box is open. Only the hook knows WHICH box, because it
# is handed the tool name and its input: a plan awaiting your go-ahead and a
# Bash permission draw nearly the same screen, and the headline the pane can
# scrape is whatever words happened to be above the options. So this is the
# precise half, and terminal_manager's _pane_reason stays as the floor for a
# session that was already waiting before the hook was installed.
#
# Pipes and tabs are stripped: the field is pipe-delimited, and a tab would
# break the tmux list-sessions format that carries it.
need() {
  _h="$(printf '%s' "$2" | tr '\n\t|' '   ' | cut -c1-90 | sed 's/ *$//')"
  tmuxb set-option "@webneed" "$1|$(date +%s)|${_h}"
}
need_clear() { tmuxb set-option -u "@webneed"; }

# Is Claude's REAL input box on screen? The engine's _input_box, in awk: from
# the last drawn row up, only blank or indented rows (footer, agent rail) or
# the rail's own caret ("❯ ⏺ main") until a rule in column 0; above that,
# within 16 rows, the opening rule in column 0 with the ❯ input line straight
# under it (typed text, even a numbered list, is never a dialog; a question box has its last option below its closing rule, the input box never does). Claude hides this box while a
# permission, plan or question is open, so it is the positive proof that the
# prompt is back. A copy printed in the transcript is indented or has
# transcript below it, and does not count.
input_box_on_screen() {
  tmuxb capture-pane -p | awk '
    function rule(s) { return s ~ /^(╭|╰)?(─|━)(─|━)(─|━)(─|━)/ && s ~ /(─|━|╮|╯)[[:space:]]*$/ }
    { row[NR] = $0 }
    END {
      j = NR
      while (j > 0 && (row[j] ~ /^[[:space:]]*$/ || row[j] ~ /^[[:space:]]/ \
                       || row[j] ~ /^❯[[:space:]]+(⏺|◯|●|○)/)) j--
      if (j < 3 || !rule(row[j])) exit 1
      for (i = j - 1; i > 0 && i > j - 16; i--) {
        if (rule(row[i])) {
          if (i + 1 >= j || row[i + 1] !~ /^(❯|│[[:space:]]*>)([[:space:]]|$)/) exit 1
          for (k = j + 1; k <= NR && row[k] ~ /^[[:space:]]*$/; k++) ;
          if (k <= NR && row[k] ~ /^[[:space:]]*((❯|›|>)[[:space:]]*)?[0-9]+[.)][[:space:]]/) exit 1
          exit 0
        }
      }
      exit 1
    }'
}

# Clear @webneed unless it is `done` news, which outlives the turn on purpose.
need_clear_blocking() {
  case "$(tmuxb show-options -v "@webneed" 2>/dev/null)" in
    done\|*) : ;;
    *) need_clear ;;
  esac
}

# The headline for a finished turn: the first line Claude actually said last.
#
# Read from the transcript rather than from the pane, because by the time Stop
# fires the pane may already have scrolled the answer off, and because the
# transcript gives the TEXT - not the box-drawing, the spinner and the token
# counter that a capture would have to be stripped of.
#
# Deliberately quiet: no transcript, no jq, a half-written line - any of them
# just produces an empty headline, and an item with no headline still says which
# session finished. Bounded with tail so a transcript that has grown to tens of
# megabytes over a long session is not read end to end on every Stop.
last_said() {
  # Codex hands its last answer to Stop directly; Claude only gives a transcript.
  _la="$(printf '%s' "$JSON" | jq -r '.last_assistant_message // empty' 2>/dev/null \
         | grep -v '^[[:space:]]*$' | head -n 1)"
  [ -n "$_la" ] && { printf '%s\n' "$_la"; return 0; }
  _tp="$(printf '%s' "$JSON" | jq -r '.transcript_path // empty' 2>/dev/null)"
  [ -n "$_tp" ] && [ -r "$_tp" ] || return 0
  tail -n 400 "$_tp" 2>/dev/null \
    | jq -r 'select(.type=="assistant")
             | .message.content[]? | select(.type=="text") | .text' 2>/dev/null \
    | grep -v '^[[:space:]]*$' | tail -n 1
}

# Was this session working before it stopped?
#
# The difference between "the build you set off is ready for you" and "you
# pressed enter on an empty prompt". Only the first is news, and the strip is
# a list of things that want you - so a Stop that followed no work clears the
# stamp exactly as it always did.
was_working() {
  case "$(tmuxb show-options -v "@webstate" 2>/dev/null)" in
    working*) return 0 ;;
    *) return 1 ;;
  esac
}

msg="$(printf '%s' "$JSON" | jq -r '.message // empty' 2>/dev/null)"
tool="$(printf '%s' "$JSON" | jq -r '.tool_name // empty' 2>/dev/null)"

# Subagents. One SubagentStop says that ONE subagent finished, not that the
# session went quiet: with three running in parallel, the first to finish used
# to stamp idle while the other two (and the parent waiting on them) were still
# at work. So the running ones are counted per session in @websubs, as
# "0 <SubagentStart> <SubagentStop> <epoch of last change>" (the first field
# used to count PreToolUse Task/Agent and is kept, always 0, so old readers
# still find the fields where they were).
#
# Only SubagentStart counts a start. PreToolUse fires BEFORE the permission
# box: an Agent call the user refused ("No", Esc) or one that failed before
# its subagent ran fired PreToolUse but never SubagentStart or SubagentStop,
# so counting it there leaked one running agent for good - the session was
# stamped working by the next agent's tools and never went idle again.
# SubagentStart is wired by hooks/install.sh (Mac) and box/deploy-box.sh (box).
# idle is stamped only when the last one has stopped.
#
# Stop does NOT reset it: a background subagent outlives the turn that started
# it, and its SubagentStop may come after the next prompt. Only a fresh
# SessionStart (a new conversation) resets it, and a count that has not moved
# for 30 minutes is taken as gone astray (a subagent killed without a
# SubagentStop) and read as zero.
#
# A mkdir lock keeps parallel SubagentStops from losing a decrement. It is
# only ever taken over once it is more than 10 seconds old - never because its
# holder looked gone, and never merely because waiting took a while.
SUBS_TTL=1800
subs_lock() {
  _SUBS_LOCK="${TMPDIR:-/tmp}/webterm-subs-$(id -u)-$(printf '%s' "${TMUX%%,*}" | cksum | cut -d' ' -f1)-$(tmuxb display-message -p '#{session_name}').lock"
  # Given up on wall time, not on a count of rounds: each round also forks
  # stat and date, so 1500 rounds of "20 ms" took about 53 s, not 30.
  _t0="$(date +%s)"
  _wait="${SUBS_LOCK_WAIT:-30}"
  case "$_wait" in ''|*[!0-9]*) _wait=30 ;; esac
  until mkdir "$_SUBS_LOCK" 2>/dev/null; do
    # Taken over only when it is more than 10 s old (by the directory's own
    # mtime): a holder only ever keeps it for a few tmux calls. Never by pid -
    # a waiter that read a pid, saw it gone and removed the lock would remove
    # the NEXT owner's lock, and two would count at once.
    _mt="$(stat -c %Y "$_SUBS_LOCK" 2>/dev/null || stat -f %m "$_SUBS_LOCK" 2>/dev/null)"
    if [ -n "$_mt" ] && [ $(( $(date +%s) - _mt )) -gt 10 ]; then
      rm -rf "$_SUBS_LOCK"
      continue
    fi
    [ $(( $(date +%s) - _t0 )) -ge "$_wait" ] && return 1   # still held: give up, count nothing
    sleep 0.02
  done
  return 0
}
subs_unlock() { rm -rf "$_SUBS_LOCK" 2>/dev/null; }
subs_reset() { tmuxb set-option -u "@websubs"; }
# subs_add start|stop - count one event, print how many are still running.
subs_add() {
  if ! subs_lock; then printf '1\n'; return; fi
  read -r _p _s _x _t <<SUBS_EOF
$(tmuxb show-options -v "@websubs")
SUBS_EOF
  case "$_s" in ''|*[!0-9]*) _s=0 ;; esac
  case "$_x" in ''|*[!0-9]*) _x=0 ;; esac
  case "$_t" in ''|*[!0-9]*) _t=0 ;; esac
  _now="$(date +%s)"
  if [ $((_now - _t)) -gt "$SUBS_TTL" ]; then _s=0; _x=0; fi
  case "$1" in
    start) _s=$((_s + 1)) ;;
    stop) _x=$((_x + 1)) ;;
  esac
  _run=$((_s - _x))
  if [ "$_run" -le 0 ]; then
    _run=0; subs_reset
  else
    tmuxb set-option "@websubs" "0 $_s $_x $_now"
  fi
  subs_unlock
  printf '%s\n' "$_run"
}

# What the pending tool is actually about. Each tool keeps its subject in its
# own field, so the useful headline is per-tool rather than the tool's name -
# "rm -rf build" tells you what to decide; "Bash" does not.
tool_subject() {
  case "$tool" in
    Bash)        printf '%s' "$JSON" | jq -r '.tool_input.command // empty' 2>/dev/null ;;
    Edit|Write|Read|NotebookEdit)
                 printf '%s' "$JSON" | jq -r '(.tool_input.file_path // empty) | split("/") | last' 2>/dev/null ;;
    WebFetch)    printf '%s' "$JSON" | jq -r '.tool_input.url // empty' 2>/dev/null ;;
    Task|Agent)  printf '%s' "$JSON" | jq -r '.tool_input.description // empty' 2>/dev/null ;;
    AskUserQuestion)
                 printf '%s' "$JSON" | jq -r '.tool_input.questions[0].question // empty' 2>/dev/null ;;
    *)           printf '' ;;
  esac
}

# A new conversation (startup, /clear, resume) has none of the old one's
# session-only crons, so webloop-stamp.py forgets the loop it remembered and
# lets the dot go honestly idle. On the box this rides the delegation above.
case "$EVENT" in
  SessionStart)
    printf '%s' "$JSON" | python3 "$(dirname "$0")/webloop-stamp.py" "$EVENT" \
      >/dev/null 2>&1 || true ;;
esac

# @webclaude is which conversation this session is having: `<session_id>|<cwd>`.
# It is the lifeboat's only link back: Claude already writes every message to
# disk, and with the id and the folder it was started in, `claude --resume`
# brings that conversation back after the tmux session itself is gone (Mac
# power cut, box reboot). Refreshed on every prompt, so /clear and /resume -
# which change the id - are followed within one turn.
case "$EVENT" in
  SessionStart|UserPromptSubmit)
    _cid="$(printf '%s' "$JSON" | jq -r '.session_id // empty' 2>/dev/null)"
    _cwd="$(printf '%s' "$JSON" | jq -r '.cwd // empty' 2>/dev/null)"
    [ -n "$_cid" ] && tmuxb set-option "@webclaude" "${_cid}|${_cwd}" ;;
esac

case "$EVENT" in
  PermissionRequest)
    stamp attention
    subj="$(tool_subject)"
    need approval "${subj:-${tool:-a permission}}" ;;
  Notification)
    # "Claude is waiting for your input" is just an idle prompt, not a decision
    # to make - leave it green (Stop already stamped idle). Everything else is
    # something that wants you.
    #
    # It is also the first word that a turn is over when no Stop came: Esc
    # mid-turn, or Esc / "No" on a permission box, plan or question, fires no
    # Stop and no PostToolUse, so the stamp stayed `attention` (red) or
    # `working` (yellow, then a "stopped mid-turn" item) until the next prompt.
    # The prompt has now sat idle for a minute, so a left-over stamp is
    # rewritten to idle - but only when Claude's real input box is positively
    # on screen, never merely because no box was found. Claude hides that box
    # while any permission, plan or question is open, so its presence proves
    # nothing is being asked.
    case "$msg" in
      *waiting*input*|*"waiting for your"*)
        case "$(tmuxb show-options -v "@webstate" 2>/dev/null)" in
          attention*|working*)
            if input_box_on_screen; then
              stamp idle; need_clear_blocking
            fi ;;
        esac ;;
      *) stamp attention; need question "${msg:-wants your input}" ;;
    esac ;;
  Stop)
    # Turn finished - whatever was asked has been answered. But a turn that did
    # real work and then stopped is the other thing the strip is for: "the build
    # finished, your move". So the stamp is not cleared, it is rewritten as
    # `done`, carrying the line Claude ended on.
    #
    # The order matters: was_working() reads @webstate, so it has to run BEFORE
    # the stamp is overwritten with idle.
    if was_working; then
      _said="$(last_said)"
      stamp idle
      need done "${_said:-finished}"
    else
      stamp idle
      need_clear
    fi ;;
  SubagentStart)
    subs_add start >/dev/null ;;
  SubagentStop)
    # Idle only once the last running subagent is back (see subs_add).
    [ "$(subs_add stop)" -eq 0 ] && stamp idle ;;
  UserPromptSubmit|PostToolUse)
    # Work is moving again, so any prompt got answered.
    stamp working
    need_clear ;;
  PreToolUse)
    # Two tools do not mean "work is moving" at all: they are the turn STOPPING
    # to ask you something, and PreToolUse is the only moment anyone knows which
    # it is. ExitPlanMode and a Bash permission put nearly the same box on the
    # pane, so without this the headline would be whatever text sat above the
    # options.
    case "$tool" in
      ExitPlanMode)
        stamp attention
        need plan "plan ready for your go-ahead" ;;
      AskUserQuestion)
        stamp attention
        subj="$(tool_subject)"
        need question "${subj:-a question for you}" ;;
      *)
        stamp working
        need_clear ;;
    esac ;;
  SessionStart)
    # A compaction (auto-compact mid-turn, or /compact) starts no new
    # conversation: the turn, and whatever it was waiting on, carries on, so the
    # stamp is left exactly as it is.
    case "$(printf '%s' "$JSON" | jq -r '.source // empty' 2>/dev/null)" in
      compact) : ;;
      *) stamp idle; need_clear; subs_reset ;;
    esac ;;
esac
exit 0
