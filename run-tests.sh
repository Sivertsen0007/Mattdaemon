#!/bin/bash
# Run every Mattdaemon test and selftest, one at a time, and print a summary.
#
#   ./run-tests.sh            all of them
#   ./run-tests.sh scroll     only the ones whose name contains "scroll"
#
# Each test runs on a tmux server of its own (testenv.py / _selftest_isolate in
# server.py), never on the user's live `-L mlsterm`. This script checks that:
# it counts the live server's sessions before and after (read-only), and lists
# any test socket a run left behind. Each test gets a hard limit of 300 s
# (perl alarm: there is no `timeout` on macOS), and the whole run is wrapped in
# `caffeinate -i` so a sleeping Mac cannot pass for a hung test. One at a time
# on purpose: the Mac has 8 GB and the browser tests are heavy.
set -u
cd "$(dirname "$0")" || exit 2

if [ -z "${MTS_RUN_TESTS_AWAKE:-}" ] && command -v caffeinate >/dev/null 2>&1; then
  export MTS_RUN_TESTS_AWAKE=1
  exec caffeinate -i "$0" "$@"
fi

LIMIT=300
FILTER="${1:-}"
PY="${PYTHON:-python3}"
TMPBASE="${TMPDIR:-/tmp}"
LOGDIR="$(mktemp -d "${TMPBASE%/}/mts-run-tests.XXXXXX")"
SOCKDIR="${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)"

# Never inherit a socket or config from the shell this was started in.
unset MTS_TMUX_SOCKET MTS_CONFIG MTS_LOG_DIR

live_count() { tmux -L mlsterm ls 2>/dev/null | wc -l | tr -d ' '; }
test_sockets() { ls "$SOCKDIR" 2>/dev/null | grep -E '^mlsterm-(test|selftest)-' | sort; }

LIVE_BEFORE="$(live_count)"
SOCKS_BEFORE="$(test_sockets)"
echo "live tmux -L mlsterm sessions before: $LIVE_BEFORE"
echo "logs: $LOGDIR"
echo

RUNS=()
for t in test_*.py; do RUNS+=("$t"); done
RUNS+=("server.py --selftest" "server.py --selftest-multi"
       "server.py --selftest-setup" "server.py --selftest-handover")

pass=0; fail=0; skip=0
SUMMARY=()
for run in "${RUNS[@]}"; do
  if [ -n "$FILTER" ] && [[ "$run" != *"$FILTER"* ]]; then continue; fi
  log="$LOGDIR/$(echo "$run" | tr ' /' '__').log"
  # Tests that run the VPS box engine locally need box/, which lives only in
  # the private checkout (it is a copy of the box's own code). Without it they
  # are skipped, not failed.
  if [ ! -f box/tests/box_serve.py ] && grep -q 'box_serve.py' "${run%% *}" 2>/dev/null; then
    line=$(printf '%-4s  %-32s %4ss  %s' SKIP "$run" 0 "needs box/ (private checkout only)")
    echo "$line"; SUMMARY+=("$line"); skip=$((skip+1)); continue
  fi
  start=$(date +%s)
  # shellcheck disable=SC2086
  perl -e 'alarm shift; exec @ARGV' "$LIMIT" $PY $run >"$log" 2>&1
  rc=$?
  secs=$(( $(date +%s) - start ))
  # The line that says how many checks ran, whatever wording the test uses.
  what=$(grep -E 'checks? (passed|FAILED)|FAILED, [0-9]+ passed|VERIFY_OK|^SKIP' "$log" | tail -1)
  if [ $rc -eq 142 ]; then
    status=FAIL; what="killed after ${LIMIT}s"
  elif [ $rc -ne 0 ]; then
    status=FAIL; [ -z "$what" ] && what="exit $rc: $(tail -1 "$log")"
  elif grep -q '^SKIP' "$log"; then
    status=SKIP
  else
    status=PASS
  fi
  case $status in PASS) pass=$((pass+1));; FAIL) fail=$((fail+1));; SKIP) skip=$((skip+1));; esac
  line=$(printf '%-4s  %-32s %4ss  %s' "$status" "$run" "$secs" "$what")
  echo "$line"
  SUMMARY+=("$line")
done

LIVE_AFTER="$(live_count)"
LEFT="$(comm -13 <(echo "$SOCKS_BEFORE") <(test_sockets) | grep . || true)"

echo
echo "================ summary ================"
printf '%s\n' "${SUMMARY[@]}"
echo "-----------------------------------------"
echo "passed $pass   failed $fail   skipped $skip   (logs: $LOGDIR)"
echo "live tmux -L mlsterm sessions: before $LIVE_BEFORE, after $LIVE_AFTER"
iso=0
if [ "$LIVE_BEFORE" != "$LIVE_AFTER" ]; then
  echo "ISOLATION: the live session count changed. The tests never touch -L mlsterm,"
  echo "           so check whether a session was opened or closed by hand meanwhile."
  iso=1
fi
if [ -n "$LEFT" ]; then
  echo "ISOLATION: test sockets left behind:"; echo "$LEFT" | sed 's/^/  /'
  iso=1
fi
[ $iso -eq 0 ] && echo "ISOLATION: ok (live server untouched, no test sockets left behind)"

[ $fail -eq 0 ] && [ $iso -eq 0 ]
