#!/bin/bash
set -euo pipefail
fail() { echo "FAIL: $1" >&2; exit 1; }

# `python` stub: traces the args, exit code controllable via PY_EXIT.
STUB=$(mktemp -d)
cat > "$STUB/python" <<'EOF'
#!/bin/bash
echo "PYARGS:$*" >> "$PY_LOG"
echo "QRETRY:${QUARANTINE_RETRY:-unset}" >> "$PY_LOG"
echo "PYSTUB:$*"
if [ "$*" = "-m cb_corpus cadence-watch --write" ] && [ -n "${PY_CADENCE_STDERR:-}" ]; then
  echo "$PY_CADENCE_STDERR" >&2
fi
if [ "$*" = "-m cb_corpus list-banks" ]; then
  printf 'aa   Bank Aa                              aa.example\n'
  printf 'bb   Bank Bb                              bb.example  (verify domain)\n'
  printf 'cc   Bank Cc                              cc.example\n'
  printf '\n'
  printf '3 banks\n'
fi
case "$*" in
  *"${PY_HANG_MATCH:-@@none@@}"*) sleep 30 ;;
esac
case "$*" in
  *"${PY_SIGKILL_MATCH:-@@none@@}"*) kill -9 $$ ;;
esac
case "$*" in
  *"${PY_FAIL_MATCH:-@@none@@}"*) exit 1 ;;
esac
case "$*" in
  *"${PY_DEGRADE_MATCH:-@@none@@}"*) exit 3 ;;
esac
if [ -n "${PY_CONC_DIR:-}" ]; then
  (
    flock 8
    n=$(( $(cat "$PY_CONC_DIR/cur" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$PY_CONC_DIR/cur"
    m=$(cat "$PY_CONC_DIR/max" 2>/dev/null || echo 0)
    if [ "$n" -gt "$m" ]; then echo "$n" > "$PY_CONC_DIR/max"; fi
  ) 8>"$PY_CONC_DIR/lock"
  sleep "${PY_SLEEP:-0.3}"
  (
    flock 8
    echo "$(( $(cat "$PY_CONC_DIR/cur") - 1 ))" > "$PY_CONC_DIR/cur"
  ) 8>"$PY_CONC_DIR/lock"
fi
exit "${PY_EXIT:-0}"
EOF
chmod +x "$STUB/python"

# `curl` stub: traces every invocation (title header + body), exit code
# controllable via CURL_EXIT -- used to verify notify_fail() (I3).
cat > "$STUB/curl" <<'EOF'
#!/bin/bash
echo "CURLARGS:$*" >> "${CURL_LOG:-/dev/null}"
exit "${CURL_EXIT:-0}"
EOF
chmod +x "$STUB/curl"

export PATH="$STUB:$PATH"
export CB_APP_DIR=/app

newdir() { D=$(mktemp -d); export CB_DATA_DIR="$D" PY_LOG="$D/py.log"; mkdir -p "$D/manifest"; echo '{}' > "$D/manifest/stub.jsonl"; }

# T1 — sync success: bis-sitemap, then repec, then per-bank native discover, in order.
newdir; export AUTOCOMMIT=0 DISCOVER_BANKS="us,ecb" DISCOVER_TYPES="A3" DISCOVER_ROUNDS=1
/app/deploy/run-job.sh sync
grep -q "PYARGS:-m cb_corpus bis-sitemap --download" "$PY_LOG" || fail "bis-sitemap not called"
grep -q "PYARGS:-m cb_corpus repec --download" "$PY_LOG" || fail "repec not called"
grep -q "PYARGS:-m cb_corpus discover --banks us --types A3 --rounds 1 --native-only --download" "$PY_LOG" \
  || fail "us native discover call wrong"
grep -q "PYARGS:-m cb_corpus discover --banks ecb --types A3 --rounds 1 --native-only --download" "$PY_LOG" \
  || fail "ecb native discover call wrong"
BIS_LINE=$(grep -n "bis-sitemap" "$PY_LOG" | cut -d: -f1 | head -1)
REPEC_LINE=$(grep -n "cb_corpus repec" "$PY_LOG" | cut -d: -f1 | head -1)
DISC_LINE=$(grep -n "cb_corpus discover" "$PY_LOG" | cut -d: -f1 | head -1)
[ "$BIS_LINE" -lt "$REPEC_LINE" ] && [ "$REPEC_LINE" -lt "$DISC_LINE" ] || fail "sync phases out of order"
grep -q "\[sync\] bis-sitemap OK" "$D/reports/nas_runs.log" || fail "bis-sitemap OK heartbeat not logged"
grep -q "\[sync\] catalogs OK" "$D/reports/nas_runs.log" || fail "catalogs OK not logged"
grep -q "\[sync\] OK 2/2" "$D/reports/nas_runs.log" || fail "native summary missing"
grep -q "OK 2/2 \[sync\]" "$D/reports/last_run_status" || fail "status summary missing"
grep -q "QRETRY:1" "$PY_LOG" || fail "default (full) sync must export QUARANTINE_RETRY=1"
DAY=$(date +%Y-%m-%d)
[ -f "$D/reports/discover/$DAY/us.log" ] || fail "per-bank log missing"
[ -f "$D/reports/discover/$DAY/catalogs.log" ] || fail "catalogs.log missing"
grep -q "PYSTUB:-m cb_corpus bis-sitemap --download" "$D/reports/discover/$DAY/catalogs.log" \
  || fail "catalogs.log missing bis-sitemap stub output"
grep -q "PYSTUB:-m cb_corpus repec --download" "$D/reports/discover/$DAY/catalogs.log" \
  || fail "catalogs.log missing repec stub output"
unset DISCOVER_BANKS DISCOVER_TYPES DISCOVER_ROUNDS

# T1b — bounded sync (SYNC_WINDOW_DAYS set): windowed years + incremental repec.
newdir; export DISCOVER_BANKS="us" SYNC_WINDOW_DAYS=90
/app/deploy/run-job.sh sync
Y1=$(date -u +%Y)
Y0=$(date -u -d "-90 days" +%Y)
grep -q "PYARGS:-m cb_corpus bis-sitemap --years ${Y0}-${Y1} --download" "$PY_LOG" \
  || fail "bounded sync must pass --years ${Y0}-${Y1}"
grep -q "PYARGS:-m cb_corpus repec --incremental --download" "$PY_LOG" \
  || fail "bounded sync must pass --incremental"
grep -q "\[sync\] START (window 90d)" "$D/reports/nas_runs.log" || fail "window START marker missing"
if grep -q "QRETRY:1" "$PY_LOG"; then fail "bounded (window) sync must NOT export QUARANTINE_RETRY=1"; fi
unset DISCOVER_BANKS SYNC_WINDOW_DAYS

# T1c — 'sync full' ignores the window: unbounded catalogs.
newdir; export DISCOVER_BANKS="us" SYNC_WINDOW_DAYS=90
/app/deploy/run-job.sh sync full
grep -q "PYARGS:-m cb_corpus bis-sitemap --download" "$PY_LOG" || fail "full sync must omit --years"
if grep -q "\-\-incremental" "$PY_LOG"; then fail "full sync must omit --incremental"; fi
grep -q "\[sync\] START (full)" "$D/reports/nas_runs.log" || fail "full START marker missing"
grep -q "QRETRY:1" "$PY_LOG" || fail "'sync full' must export QUARANTINE_RETRY=1"
unset DISCOVER_BANKS SYNC_WINDOW_DAYS

# T1d — window unset: sync behaves as full.
newdir; export DISCOVER_BANKS="us"
/app/deploy/run-job.sh sync
grep -q "PYARGS:-m cb_corpus bis-sitemap --download" "$PY_LOG" || fail "unset window must run full"
if grep -q "\-\-incremental" "$PY_LOG"; then fail "unset window must omit --incremental"; fi
grep -q "\[sync\] START (full)" "$D/reports/nas_runs.log" || fail "full START marker missing (unset window)"
grep -q "QRETRY:1" "$PY_LOG" || fail "unset-window (full) sync must export QUARANTINE_RETRY=1"
unset DISCOVER_BANKS

# T2 — catalog failure aborts sync: no native phase, FAILED status, non-zero exit,
# and autocommit must NOT run after a FAILED sync.
newdir; export DISCOVER_BANKS="us" PY_FAIL_MATCH="bis-sitemap"
export AUTOCOMMIT=1 AC_LOG="$D/ac.log"
cat > "$D/ac.sh" <<'EOF'
#!/bin/bash
echo "AC:$1" >> "$AC_LOG"
EOF
chmod +x "$D/ac.sh"; export AUTOCOMMIT_BIN="$D/ac.sh"
if /app/deploy/run-job.sh sync; then fail "sync must fail when a catalog phase fails"; fi
grep -q "FAILED \[sync\]" "$D/reports/last_run_status" || fail "status != FAILED (catalog)"
if grep -q "PYARGS:-m cb_corpus discover" "$PY_LOG"; then fail "native phase must not run after catalog failure"; fi
if [ -f "$AC_LOG" ]; then fail "autocommit must not run after FAILED sync"; fi
unset PY_FAIL_MATCH DISCOVER_BANKS AUTOCOMMIT_BIN AC_LOG; export AUTOCOMMIT=0

# T2b — repec failure (second catalog phase) also aborts: FAILED, no native phase.
newdir; export DISCOVER_BANKS="us" PY_FAIL_MATCH="cb_corpus repec"
if /app/deploy/run-job.sh sync; then fail "sync must fail when repec fails"; fi
grep -q "FAILED \[sync\]" "$D/reports/last_run_status" || fail "status != FAILED (repec)"
if grep -q "PYARGS:-m cb_corpus discover" "$PY_LOG"; then fail "native phase must not run after repec failure"; fi
unset PY_FAIL_MATCH DISCOVER_BANKS

# T3 — lock busy: second sync skips (exit 0), python never called.
newdir; export DISCOVER_BANKS="us"
( exec 9>"$D/.cb.lock"; flock 9; sleep 3 ) &
HOLDER=$!
sleep 0.5
/app/deploy/run-job.sh sync || fail "lock-busy sync must exit 0"
grep -q "\[sync\] SKIPPED (lock busy)" "$D/reports/nas_runs.log" || fail "SKIPPED not logged"
grep -q "SKIPPED \[sync\]" "$D/reports/last_run_status" || fail "SKIPPED status missing"
if [ -f "$PY_LOG" ] && grep -q PYARGS "$PY_LOG"; then fail "python should not have run"; fi
wait "$HOLDER"; unset DISCOVER_BANKS

# T4 — campaign waits for the lock then runs with its args (unchanged from before).
newdir
( exec 9>"$D/.cb.lock"; flock 9; sleep 2 ) &
HOLDER=$!
sleep 0.5
START=$(date +%s)
/app/deploy/run-job.sh campaign discover --banks fr --native-only --download
END=$(date +%s)
[ $((END - START)) -ge 1 ] || fail "campaign did not wait for the lock"
grep -q "PYARGS:-m cb_corpus discover --banks fr --native-only --download" "$PY_LOG" \
  || fail "incorrect campaign args"
grep -q "\[campaign\] WAITING (lock busy)" "$D/reports/nas_runs.log" || fail "WAITING not logged"
wait "$HOLDER"

# T4b — QUARANTINE_RETRY must never leak into campaign jobs. SYNC_MODE
# defaults to "full" regardless of JOB, so a guard keyed on SYNC_MODE alone
# (without also requiring JOB="sync") incorrectly exports
# QUARANTINE_RETRY=1 for a plain campaign run too -- the Sunday-only
# quarantine bypass has no business applying to an on-demand campaign.
newdir
/app/deploy/run-job.sh campaign discover --banks fr --native-only --download
grep -q "PYARGS:-m cb_corpus discover --banks fr --native-only --download" "$PY_LOG" \
  || fail "campaign call missing (T4b)"
if grep -q "QRETRY:1" "$PY_LOG"; then
  fail "QUARANTINE_RETRY must not be exported for a campaign job"
fi
grep -q "QRETRY:unset" "$PY_LOG" || fail "campaign job's QUARANTINE_RETRY must be unset"

# T5 — DISCOVER_BANKS unset: sync refused before any python call.
newdir
if /app/deploy/run-job.sh sync; then fail "sync without DISCOVER_BANKS should have failed"; fi
grep -q "FAILED \[sync\]" "$D/reports/last_run_status" || fail "status != FAILED (no DISCOVER_BANKS)"
if [ -f "$PY_LOG" ] && grep -q "cb_corpus discover" "$PY_LOG"; then
  fail "native discover should not run without DISCOVER_BANKS"
fi

# T5b — refusal happens BEFORE catalogs (cheap fail: no bis-sitemap either).
if [ -f "$PY_LOG" ] && grep -q "bis-sitemap" "$PY_LOG"; then
  fail "catalogs should not run without DISCOVER_BANKS"
fi

# T6 — all resolution via list-banks with footer filtered; full omits --types.
newdir; export DISCOVER_BANKS="all" DISCOVER_TYPES="full"
/app/deploy/run-job.sh sync
grep -q "PYARGS:-m cb_corpus list-banks" "$PY_LOG" || fail "list-banks not called"
grep -q "PYARGS:-m cb_corpus discover --banks aa --rounds 1 --native-only --download" "$PY_LOG" \
  || fail "aa call wrong (footer not filtered or --types not omitted)"
grep -q "\[sync\] OK 3/3" "$D/reports/nas_runs.log" || fail "OK 3/3 missing (footer leaked into totals)"
unset DISCOVER_BANKS DISCOVER_TYPES

# T7 — native partial failure: per the silent-failure doctrine this is
# degraded-but-completed (rc=3), NOT a clean success -- it must exit 3, land
# on the FAILED/notify path (rc != 0), and skip autocommit (only the rc=0
# branch autocommits). The PARTIAL summary text is still logged first.
newdir; export AUTOCOMMIT=1 AC_LOG="$D/ac.log"
cat > "$D/ac.sh" <<'EOF'
#!/bin/bash
echo "AC:$1" >> "$AC_LOG"
EOF
chmod +x "$D/ac.sh"; export AUTOCOMMIT_BIN="$D/ac.sh"
export DISCOVER_BANKS="aa,bb,cc" PY_FAIL_MATCH="--banks bb"
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "native partial failure must exit 3 (rc=$rc)"
grep -q "\[sync\] PARTIAL 2/3 FAILED: bb" "$D/reports/nas_runs.log" || fail "PARTIAL summary missing"
grep -q "\[sync\] FAILED rc=3" "$D/reports/nas_runs.log" || fail "FAILED rc=3 heartbeat missing"
grep -q "FAILED \[sync\] rc=3" "$D/reports/last_run_status" || fail "FAILED rc=3 status missing"
if [ -f "$AC_LOG" ]; then fail "autocommit must NOT run on a degraded (rc=3) sync"; fi
unset PY_FAIL_MATCH AUTOCOMMIT_BIN DISCOVER_BANKS; export AUTOCOMMIT=0

# T7b — a degraded (rc=3) catalog phase must not abort the remaining phases:
# bis-sitemap degrades, but repec AND native discover still run, and the
# overall sync still reports rc=3 (worst-outcome-wins), not the fatal path.
newdir; export DISCOVER_BANKS="us" PY_DEGRADE_MATCH="bis-sitemap"
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "degraded catalog phase must still exit 3 overall (rc=$rc)"
grep -q "PYARGS:-m cb_corpus repec --download" "$PY_LOG" \
  || fail "repec must still run after a degraded bis-sitemap phase"
grep -q "PYARGS:-m cb_corpus discover --banks us" "$PY_LOG" \
  || fail "native discover must still run after a degraded bis-sitemap phase"
grep -q "FAILED \[sync\] rc=3" "$D/reports/last_run_status" || fail "degraded-catalog status != rc=3"
grep -q "\[sync\] bis-sitemap DEGRADED" "$D/reports/nas_runs.log" || fail "degraded bis-sitemap not logged DEGRADED"
grep -q "\[sync\] catalogs DEGRADED" "$D/reports/nas_runs.log" || fail "degraded catalogs not logged DEGRADED"
! grep -q "bis-sitemap OK\|catalogs OK" "$D/reports/nas_runs.log" || fail "degraded catalog phase logged OK"
unset PY_DEGRADE_MATCH DISCOVER_BANKS

# T7c — a degraded (rc=3) repec phase must not abort native discover either.
newdir; export DISCOVER_BANKS="us" PY_DEGRADE_MATCH="cb_corpus repec"
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "degraded repec phase must still exit 3 overall (rc=$rc)"
grep -q "PYARGS:-m cb_corpus discover --banks us" "$PY_LOG" \
  || fail "native discover must still run after a degraded repec phase"
grep -q "\[sync\] bis-sitemap OK" "$D/reports/nas_runs.log" || fail "clean bis-sitemap must still log OK"
grep -q "\[sync\] catalogs DEGRADED" "$D/reports/nas_runs.log" || fail "degraded repec: catalogs not logged DEGRADED"
unset PY_DEGRADE_MATCH DISCOVER_BANKS

# T7d — windowed sync: a degraded bis-sitemap is logged DEGRADED there too.
newdir; export DISCOVER_BANKS="us" PY_DEGRADE_MATCH="bis-sitemap" SYNC_WINDOW_DAYS=30
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "windowed degraded bis-sitemap must exit 3 (rc=$rc)"
grep -q "\[sync\] bis-sitemap DEGRADED" "$D/reports/nas_runs.log" || fail "windowed degraded bis-sitemap not logged DEGRADED"
grep -q "\[sync\] catalogs DEGRADED" "$D/reports/nas_runs.log" || fail "windowed degraded catalogs not logged DEGRADED"
unset PY_DEGRADE_MATCH DISCOVER_BANKS SYNC_WINDOW_DAYS

# T8 — all native banks failed: FAILED, non-zero exit.
newdir; export DISCOVER_BANKS="aa,bb" PY_FAIL_MATCH="cb_corpus discover"
if /app/deploy/run-job.sh sync; then fail "all-native-failed sync must exit non-zero"; fi
grep -q "\[sync\] FAILED 0/2 banks: aa,bb" "$D/reports/nas_runs.log" || fail "all-failed summary missing"
grep -q "FAILED \[sync\]" "$D/reports/last_run_status" || fail "status != FAILED (all banks)"
unset PY_FAIL_MATCH DISCOVER_BANKS

# T9 — parallelism bounded by DISCOVER_WORKERS (concurrency counter in stub).
newdir; export DISCOVER_BANKS="b1,b2,b3,b4,b5,b6" DISCOVER_WORKERS=2
export PY_CONC_DIR="$D/conc" PY_SLEEP=0.3
mkdir -p "$PY_CONC_DIR"
/app/deploy/run-job.sh sync
MAXC=$(cat "$PY_CONC_DIR/max")
[ "$MAXC" -le 2 ] || fail "parallelism exceeded DISCOVER_WORKERS (max=$MAXC)"
[ "$MAXC" -ge 2 ] || fail "no parallelism observed (max=$MAXC)"
unset DISCOVER_BANKS DISCOVER_WORKERS PY_CONC_DIR PY_SLEEP

# T10 — DISCOVER_BANK_TIMEOUT kills a wedged bank; both timed out => FAILED.
newdir; export DISCOVER_BANKS="aa,bb" DISCOVER_BANK_TIMEOUT=1
export PY_CONC_DIR="$D/conc" PY_SLEEP=5
mkdir -p "$PY_CONC_DIR"
START=$(date +%s)
if /app/deploy/run-job.sh sync; then fail "all-timed-out sync must exit non-zero"; fi
END=$(date +%s)
[ $((END - START)) -lt 20 ] || fail "banks were not killed by DISCOVER_BANK_TIMEOUT"
grep -q "\[sync\] FAILED 0/2 banks: aa,bb" "$D/reports/nas_runs.log" || fail "timed-out banks not counted"
unset DISCOVER_BANKS DISCOVER_BANK_TIMEOUT PY_CONC_DIR PY_SLEEP

# T11 — retired job names are rejected.
newdir
for j in refresh discover bogus; do
  if /app/deploy/run-job.sh "$j"; then fail "job '$j' should be rejected"; fi
done

# T12 — empty volume: REFUSED (exit 3), python never called; override works.
D=$(mktemp -d); export CB_DATA_DIR="$D" PY_LOG="$D/py.log" DISCOVER_BANKS="us"
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "empty volume must exit 3 (rc=$rc)"
grep -q "REFUSED" "$D/reports/nas_runs.log" || fail "REFUSED not logged"
if [ -f "$PY_LOG" ] && grep -q PYARGS "$PY_LOG"; then fail "python must not run on empty volume"; fi
export CB_ALLOW_EMPTY_DATA=1
/app/deploy/run-job.sh sync || fail "CB_ALLOW_EMPTY_DATA=1 must allow it"
unset CB_ALLOW_EMPTY_DATA DISCOVER_BANKS

# T13 — DISCOVER_BANKS is whitespace-trimmed before splitting on commas.
# The trailing ",  " (comma + spaces, no bank code) is the discriminating
# bit: xargs's own word-splitting already hides plain boundary spaces
# around real codes, but a whitespace-only segment between/after commas
# survives sed's "/^$/d" (it isn't zero-length) unless tr -d strips it
# first — untrimmed, it inflates the bank total (2/3, not 2/2) even though
# no third discover call is ever made.
newdir; export DISCOVER_BANKS=" us , ecb ,  "
/app/deploy/run-job.sh sync
grep -q "PYARGS:-m cb_corpus discover --banks us --rounds 1 --native-only --download" "$PY_LOG" \
  || fail "trimmed 'us' bank not resolved"
grep -q "PYARGS:-m cb_corpus discover --banks ecb --rounds 1 --native-only --download" "$PY_LOG" \
  || fail "trimmed 'ecb' bank not resolved"
grep -q "\[sync\] OK 2/2" "$D/reports/nas_runs.log" \
  || fail "trimmed DISCOVER_BANKS must yield exactly 2 banks (whitespace-only segment must not inflate the total)"
unset DISCOVER_BANKS

# T14 — malformed SYNC_WINDOW_DAYS fails fast: before the lock, no python calls.
newdir; export DISCOVER_BANKS="us" SYNC_WINDOW_DAYS=90x
if /app/deploy/run-job.sh sync; then fail "malformed SYNC_WINDOW_DAYS should have failed"; fi
grep -q "FAILED (invalid SYNC_WINDOW_DAYS)" "$D/reports/nas_runs.log" || fail "invalid-window FAILED not logged"
grep -q "FAILED \[sync\]" "$D/reports/last_run_status" || fail "invalid-window status != FAILED"
if [ -f "$PY_LOG" ] && grep -q PYARGS "$PY_LOG"; then fail "python must not run with malformed SYNC_WINDOW_DAYS"; fi
unset DISCOVER_BANKS SYNC_WINDOW_DAYS

# T15 — autocommit failure: the AUTOCOMMIT_BIN stub exits 1, but that must
# NOT downgrade the job — sync still exits 0, "AUTOCOMMIT FAILED (local state
# intact" is logged, and last_run_status keeps the OK verdict (the audit-flagged
# `|| log "AUTOCOMMIT FAILED..."` branch was never exercised).
newdir; export AUTOCOMMIT=1 DISCOVER_BANKS="us"
cat > "$D/ac_fail.sh" <<'EOF'
#!/bin/bash
exit 1
EOF
chmod +x "$D/ac_fail.sh"; export AUTOCOMMIT_BIN="$D/ac_fail.sh"
/app/deploy/run-job.sh sync || fail "autocommit failure must not fail sync (exit 0 expected)"
grep -q "AUTOCOMMIT FAILED (local state intact" "$D/reports/nas_runs.log" \
  || fail "autocommit failure branch not logged"
grep -q "OK 1/1 \[sync\]" "$D/reports/last_run_status" \
  || fail "status must keep the OK verdict despite autocommit failure"
unset AUTOCOMMIT_BIN DISCOVER_BANKS; export AUTOCOMMIT=0

# T16 — campaign non-zero rc propagates: the wrapper's exit code must equal
# python's rc, and last_run_status must log FAILED [campaign] rc=<n>.
newdir; export PY_EXIT=1
set +e
/app/deploy/run-job.sh campaign discover --banks fr --native-only --download
RC=$?
set -e
[ "$RC" -eq 1 ] || fail "campaign exit code must equal python's rc (got $RC)"
grep -q "FAILED \[campaign\] rc=1" "$D/reports/last_run_status" || fail "FAILED [campaign] status missing"
unset PY_EXIT

echo "RUN_JOB_OK"

# T17 — cadence watchdog: runs cadence-watch --write, exits 0 on success.
# The stub emits a fake alert payload on stderr (mirroring cadence.py's real
# "NEW OVERDUE ..." / "cadence: N overdue (M new)" lines) so the test can
# confirm run-job.sh routes it into nas_runs.log (the operator surface, per
# deploy/README.md §4a) rather than leaving it stranded on the container
# console.
newdir
export AUTOCOMMIT=1 AC_LOG="$D/ac.log"
cat > "$D/ac.sh" <<'EOF'
#!/bin/bash
echo "AC:$1" >> "$AC_LOG"
EOF
chmod +x "$D/ac.sh"; export AUTOCOMMIT_BIN="$D/ac.sh"
export PY_CADENCE_STDERR="cadence: NEW OVERDUE fr D1 (last 2025-01-01, expected 2026-01-01, 30d late)
cadence: 1 overdue (1 new)"
/app/deploy/run-job.sh cadence
grep -q "PYARGS:-m cb_corpus cadence-watch --write" "$PY_LOG" \
  || fail "cadence watchdog must run cadence-watch --write"
grep -q "\[cadence\] OK" "$D/reports/nas_runs.log" || fail "cadence OK not logged"
grep -q "OK \[cadence\]" "$D/reports/last_run_status" || fail "cadence status missing"
grep -q "cadence: NEW OVERDUE fr D1" "$D/reports/nas_runs.log" \
  || fail "cadence NEW OVERDUE alert line missing from nas_runs.log"
grep -q "cadence: 1 overdue (1 new)" "$D/reports/nas_runs.log" \
  || fail "cadence summary line missing from nas_runs.log"
if [ -f "$AC_LOG" ]; then fail "autocommit must not run for the cadence job (gitignored-only output)"; fi
unset PY_CADENCE_STDERR AUTOCOMMIT_BIN AC_LOG; export AUTOCOMMIT=0

# T17b — cadence non-zero rc propagates.
newdir; export PY_EXIT=1
set +e
/app/deploy/run-job.sh cadence
RC=$?
set -e
[ "$RC" -eq 1 ] || fail "cadence exit code must equal python's rc (got $RC)"
grep -q "FAILED \[cadence\] rc=1" "$D/reports/last_run_status" || fail "cadence FAILED status missing"
unset PY_EXIT

echo "RUN_JOB_CADENCE_OK"

# T18 — notify_fail() (I3): NTFY_URL set, a FAILED run posts a notification
# with the job/rc in the title. Absent NTFY_URL, no curl call at all (T2/T5/
# T8/etc. above already run with NTFY_URL unset and never touch curl).
newdir; export DISCOVER_BANKS="us" PY_FAIL_MATCH="bis-sitemap"
export NTFY_URL="https://ntfy.example/topic" CURL_LOG="$D/curl.log"
if /app/deploy/run-job.sh sync; then fail "T18 setup: sync should still fail"; fi
grep -q "CURLARGS:.*Title: cb_corpus sync failed (rc=1)" "$CURL_LOG" \
  || fail "notify_fail not called on FAILED sync with NTFY_URL set"
unset PY_FAIL_MATCH DISCOVER_BANKS NTFY_URL CURL_LOG

# T19 — notify_fail() (I3) on the REFUSED path (empty volume): same factored
# function, called BEFORE the generic FAILED branch even runs (REFUSED exits
# 3 directly, bypassing run_job entirely).
D=$(mktemp -d); export CB_DATA_DIR="$D" PY_LOG="$D/py.log" DISCOVER_BANKS="us"
export NTFY_URL="https://ntfy.example/topic" CURL_LOG="$D/curl.log"
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "3" ] || fail "T19 setup: REFUSED must still exit 3"
grep -q "CURLARGS:.*Title: cb_corpus sync refused (rc=3)" "$CURL_LOG" \
  || fail "notify_fail not called on the REFUSED path with NTFY_URL set"
unset NTFY_URL CURL_LOG DISCOVER_BANKS

# T20 — a curl failure inside notify_fail is logged, never fatal: the job's
# own exit code is unaffected.
newdir; export DISCOVER_BANKS="us" PY_FAIL_MATCH="bis-sitemap"
export NTFY_URL="https://ntfy.example/topic" CURL_EXIT=1
set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
[ "$rc" = "1" ] || fail "curl failure inside notify_fail must not change the job's own rc (got $rc)"
grep -q "NTFY FAILED (notification not delivered)" "$D/reports/nas_runs.log" \
  || fail "NTFY FAILED not logged when curl fails"
unset PY_FAIL_MATCH DISCOVER_BANKS NTFY_URL CURL_EXIT

echo "RUN_JOB_NOTIFY_OK"

# T20 — a hung catalog phase is killed by CATALOG_TIMEOUT (TASK-86): the sync
# fails (no native phase, FAILED, ntfy), instead of holding the lock forever.
newdir; export DISCOVER_BANKS="us" CATALOG_TIMEOUT=1 PY_HANG_MATCH="bis-sitemap"
START=$(date +%s)
if /app/deploy/run-job.sh sync; then fail "a timed-out catalog must fail the sync"; fi
END=$(date +%s)
[ $((END - START)) -lt 20 ] || fail "bis-sitemap was not killed by CATALOG_TIMEOUT"
grep -q "\[sync\] bis-sitemap TIMEOUT after 1s" "$D/reports/nas_runs.log" || fail "bis-sitemap TIMEOUT not logged"
grep -q "FAILED \[sync\] rc=124" "$D/reports/last_run_status" || fail "timeout status missing"
if grep -q "cb_corpus discover" "$PY_LOG"; then fail "native phase must not run after a catalog timeout"; fi

# T20b — same for the repec phase.
newdir; export PY_HANG_MATCH="cb_corpus repec"
if /app/deploy/run-job.sh sync; then fail "a timed-out repec must fail the sync"; fi
grep -q "\[sync\] repec TIMEOUT after 1s" "$D/reports/nas_runs.log" || fail "repec TIMEOUT not logged"
unset PY_HANG_MATCH CATALOG_TIMEOUT

# T20c — CATALOG_TIMEOUT must be a positive integer ("0"/"00" = no timeout for
# `timeout`, refused too): rc 2 before any phase, logged.
for bad in soon 0 00 1234567890; do
  newdir; export CATALOG_TIMEOUT="$bad"
  set +e; /app/deploy/run-job.sh sync; rc=$?; set -e
  [ "$rc" -eq 2 ] || fail "CATALOG_TIMEOUT=$bad must exit 2 (got $rc)"
  grep -q "FAILED (invalid CATALOG_TIMEOUT)" "$D/reports/nas_runs.log" || fail "invalid CATALOG_TIMEOUT=$bad not logged"
  if [ -f "$PY_LOG" ] && grep -q "bis-sitemap" "$PY_LOG"; then fail "no phase may run with CATALOG_TIMEOUT=$bad"; fi
done
unset CATALOG_TIMEOUT

# T20d — a SIGKILL that is not the timeout (the OOM killer) is not logged as one.
newdir; export PY_SIGKILL_MATCH="bis-sitemap"
if /app/deploy/run-job.sh sync; then fail "a killed catalog must fail the sync"; fi
grep -q "\[sync\] bis-sitemap KILLED (SIGKILL after" "$D/reports/nas_runs.log" || fail "SIGKILL not logged as KILLED"
if grep -q "TIMEOUT" "$D/reports/nas_runs.log"; then fail "an early SIGKILL must not read as a TIMEOUT"; fi
unset PY_SIGKILL_MATCH

# T20e — after a timed-out sync the lock is free: the next sync runs.
newdir; export CATALOG_TIMEOUT=1 PY_HANG_MATCH="bis-sitemap"
/app/deploy/run-job.sh sync || true
unset PY_HANG_MATCH CATALOG_TIMEOUT
AUTOCOMMIT=0 /app/deploy/run-job.sh sync || fail "the sync after a timeout must get the lock and succeed"
grep -q "\[sync\] OK 1/1" "$D/reports/nas_runs.log" || fail "the sync after a timeout did not run"
unset DISCOVER_BANKS

# T21 — repeated SKIPPED alerts (TASK-86): one skip is normal (a long sync
# overlapping the next tick), SKIP_ALERT_AFTER (default 2) in a row is not.
newdir; export DISCOVER_BANKS="us" NTFY_URL="https://ntfy.example/topic" CURL_LOG="$D/curl.log"
( exec 9>"$D/.cb.lock"; flock 9; sleep 6 ) &
HOLDER=$!
sleep 0.5
/app/deploy/run-job.sh sync || fail "skip 1 must exit 0"
if [ -f "$CURL_LOG" ]; then fail "one skip must not alert"; fi
/app/deploy/run-job.sh sync || fail "skip 2 must exit 0"
grep -q "CURLARGS:.*Title: cb_corpus sync skipped 2 runs in a row (lock busy)" "$CURL_LOG" \
  || fail "two skips in a row must alert"
grep -q "\[sync\] SKIPPED (lock busy, 2 in a row)" "$D/reports/nas_runs.log" || fail "streak not logged"
wait "$HOLDER"
# a run that gets the lock resets the streak: the next skip is "1 in a row" again
AUTOCOMMIT=0 /app/deploy/run-job.sh sync || fail "the run after the skips must succeed"
rm -f "$CURL_LOG"
( exec 9>"$D/.cb.lock"; flock 9; sleep 3 ) &
HOLDER=$!
sleep 0.5
/app/deploy/run-job.sh sync || fail "skip after reset must exit 0"
if [ -f "$CURL_LOG" ]; then fail "the streak must reset after a run that got the lock"; fi
wait "$HOLDER"

# T21b — SKIP_ALERT_AFTER=3: two skips stay quiet, the third alerts; a damaged
# streak file starts over instead of aborting the script.
newdir; export SKIP_ALERT_AFTER=3 CURL_LOG="$D/curl.log"
mkdir -p "$D/reports"; echo "abc" > "$D/reports/.skipped_streak"
( exec 9>"$D/.cb.lock"; flock 9; sleep 6 ) &
HOLDER=$!
sleep 0.5
/app/deploy/run-job.sh sync || fail "skip with a damaged streak file must exit 0"
grep -q "\[sync\] SKIPPED (lock busy)$" "$D/reports/nas_runs.log" || fail "a damaged streak must restart at 1"
/app/deploy/run-job.sh sync || fail "skip 2 must exit 0"
if [ -f "$CURL_LOG" ]; then fail "two skips must not alert with SKIP_ALERT_AFTER=3"; fi
/app/deploy/run-job.sh sync || fail "skip 3 must exit 0"
grep -q "skipped 3 runs in a row" "$CURL_LOG" || fail "the third skip must alert with SKIP_ALERT_AFTER=3"
wait "$HOLDER"
unset DISCOVER_BANKS NTFY_URL CURL_LOG SKIP_ALERT_AFTER

# T22 — a hung autocommit (git over a dead ssh link) is bounded by
# AUTOCOMMIT_TIMEOUT (TASK-185): the lock is freed, the sync keeps its OK
# verdict and exit 0, the timeout is logged; a malformed value warns and uses
# the default.
newdir; export AUTOCOMMIT=1 DISCOVER_BANKS="us" AUTOCOMMIT_TIMEOUT=1
printf '#!/bin/bash\nsleep 30\n' > "$D/ac_hang.sh"
chmod +x "$D/ac_hang.sh"; export AUTOCOMMIT_BIN="$D/ac_hang.sh"
START=$(date +%s)
/app/deploy/run-job.sh sync || fail "a timed-out autocommit must not fail the sync"
END=$(date +%s)
[ $((END - START)) -lt 20 ] || fail "autocommit was not killed by AUTOCOMMIT_TIMEOUT"
grep -q "AUTOCOMMIT TIMEOUT after 1s (local state intact" "$D/reports/nas_runs.log" \
  || fail "autocommit timeout not logged"
grep -q "OK 1/1 \[sync\]" "$D/reports/last_run_status" || fail "status must stay OK after an autocommit timeout"
( exec 9>"$D/.cb.lock"; flock -n 9 ) || fail "lock still held after the autocommit timeout"
newdir; export AUTOCOMMIT_TIMEOUT=abc
printf '#!/bin/bash\nexit 0\n' > "$D/ac_ok.sh"
chmod +x "$D/ac_ok.sh"; export AUTOCOMMIT_BIN="$D/ac_ok.sh"
/app/deploy/run-job.sh sync || fail "a malformed AUTOCOMMIT_TIMEOUT must not fail the sync"
grep -q "WARNING: invalid AUTOCOMMIT_TIMEOUT=abc, using 1800" "$D/reports/nas_runs.log" \
  || fail "malformed AUTOCOMMIT_TIMEOUT not warned"
# more than 9 digits would wrap in shell arithmetic: refused the same way
newdir; export AUTOCOMMIT_TIMEOUT=12345678901234567890
/app/deploy/run-job.sh sync || fail "an overflowing AUTOCOMMIT_TIMEOUT must not fail the sync"
grep -q "WARNING: invalid AUTOCOMMIT_TIMEOUT=12345678901234567890, using 1800" "$D/reports/nas_runs.log" \
  || fail "overflowing AUTOCOMMIT_TIMEOUT not warned"
if grep -q "AUTOCOMMIT FAILED" "$D/reports/nas_runs.log"; then fail "autocommit must run with the default"; fi
# a SIGKILL well before the timeout (OOM killer) is a failure, not a timeout
newdir; export AUTOCOMMIT_TIMEOUT=600
printf '#!/bin/bash\nkill -9 $$\n' > "$D/ac_kill.sh"
chmod +x "$D/ac_kill.sh"; export AUTOCOMMIT_BIN="$D/ac_kill.sh"
/app/deploy/run-job.sh sync || fail "a killed autocommit must not fail the sync"
grep -q "AUTOCOMMIT FAILED" "$D/reports/nas_runs.log" || fail "an early SIGKILL must log AUTOCOMMIT FAILED"
if grep -q "AUTOCOMMIT TIMEOUT" "$D/reports/nas_runs.log"; then fail "an early SIGKILL is not a timeout"; fi
unset AUTOCOMMIT_BIN AUTOCOMMIT_TIMEOUT DISCOVER_BANKS; export AUTOCOMMIT=0

echo "RUN_JOB_TIMEOUT_OK"
