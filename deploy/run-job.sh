#!/bin/bash
# Job wrapper: global lock + execution + log + state auto-commit.
# Usage: run-job.sh sync | campaign <cb_corpus sub-command...>
set -uo pipefail

JOB="${1:-}"; shift || true

SYNC_MODE="full"
if [ "$JOB" = "sync" ]; then
  if [ "${1:-}" = "full" ]; then
    shift
  elif [ -n "${SYNC_WINDOW_DAYS:-}" ]; then
    SYNC_MODE="window"
  fi
fi

# Sunday full sweep retries quarantined URLs; bounded nightly syncs do not.
# SYNC_MODE defaults to "full" regardless of JOB, so the guard must also
# require JOB="sync" -- otherwise a plain campaign run (JOB="campaign",
# SYNC_MODE left at its default) would incorrectly inherit the Sunday-only
# quarantine bypass too.
if [ "$JOB" = "sync" ] && [ "$SYNC_MODE" = "full" ]; then
  export QUARANTINE_RETRY=1
fi

APP_DIR="${CB_APP_DIR:-/app}"
DATA_DIR="${CB_DATA_DIR:-/app/data}"
LOCK="$DATA_DIR/.cb.lock"
LOG="$DATA_DIR/reports/nas_runs.log"
STATUS="$DATA_DIR/reports/last_run_status"
# Consecutive SKIPPED syncs (lock busy), reset by a sync that gets the lock.
SKIP_STREAK="$DATA_DIR/reports/.skipped_streak"

mkdir -p "$DATA_DIR/reports"
cd "$APP_DIR" || exit 1   # the crawler writes to ./data (relative)

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log() { echo "$(ts) [$JOB] $*" >> "$LOG"; }

# Push notification on failure/degraded — configured entirely via env
# (NTFY_URL like https://ntfy.example/topic). Absent env = silently skip, so
# the repo works unchanged for third parties. A curl failure is logged, not
# fatal: the caller (run_job failure branch, REFUSED path) has already
# decided its own exit code before calling this.
notify_fail() {
  local title="$1" body="$2"
  [ -n "${NTFY_URL:-}" ] || return 0
  curl -fsS -m 10 \
    -H "Title: ${title}" \
    -d "${body}" \
    "$NTFY_URL" >/dev/null 2>&1 \
    || log "NTFY FAILED (notification not delivered)"
}

# Anti-overwrite guard: a volume without manifests means a missing seed or a
# wrong dataset path. We refuse to crawl (and thus to commit a partial state
# over the real one). CB_ALLOW_EMPTY_DATA=1 for a deliberate bootstrap.
if [ "${CB_ALLOW_EMPTY_DATA:-0}" != "1" ]; then
  if ! ls "$DATA_DIR"/manifest/*.jsonl >/dev/null 2>&1; then
    log "REFUSED (volume without manifests — missing seed? CB_ALLOW_EMPTY_DATA=1 to force)"
    echo "$(ts) REFUSED [$JOB]" > "$STATUS"
    notify_fail "cb_corpus ${JOB} refused (rc=3)" \
      "REFUSED: volume without manifests (missing seed? CB_ALLOW_EMPTY_DATA=1 to force)"
    exit 3
  fi
fi

case "$JOB" in
  sync|campaign|cadence) ;;
  *) echo "run-job: unknown job '$JOB'" >&2; exit 2 ;;
esac

# Cheap fail: a malformed SYNC_WINDOW_DAYS must not reach the lock or spawn
# any python — caught here, before the lock is taken.
if [ "$SYNC_MODE" = "window" ]; then
  case "$SYNC_WINDOW_DAYS" in
    *[!0-9]*|'')
      log "FAILED (invalid SYNC_WINDOW_DAYS)"
      echo "$(ts) FAILED [$JOB] rc=2" > "$STATUS"
      exit 2 ;;
  esac
fi

# Same cheap fail for CATALOG_TIMEOUT (TASK-86): the wall-clock bound of each
# catalog phase (bis-sitemap, repec), in seconds, default 6 h. A hung phase
# used to hold the lock for good, and every later sync only logged SKIPPED
# (every one since supercronic runs with -overlapping, TASK-185).
CATALOG_TIMEOUT="${CATALOG_TIMEOUT:-21600}"
if [ "$JOB" = "sync" ]; then
  case "$CATALOG_TIMEOUT" in
    # more than 9 digits would wrap in shell arithmetic (TASK-185)
    *[!0-9]*|''|??????????*) bad_timeout=1 ;;
    *) if [ "$((10#$CATALOG_TIMEOUT))" -eq 0 ]; then bad_timeout=1; else bad_timeout=0; fi ;;
  esac
  if [ "$bad_timeout" -eq 1 ]; then
    # "0"/"00" would mean no timeout at all for `timeout`: refused too.
    log "FAILED (invalid CATALOG_TIMEOUT)"
    echo "$(ts) FAILED [$JOB] rc=2" > "$STATUS"
    notify_fail "cb_corpus ${JOB} failed (rc=2)" "invalid CATALOG_TIMEOUT=${CATALOG_TIMEOUT}"
    exit 2
  fi
  CATALOG_TIMEOUT=$((10#$CATALOG_TIMEOUT))
fi
# SKIP_ALERT_AFTER: a positive integer, else the default 2 (logged once a run).
SKIP_ALERT_AFTER="${SKIP_ALERT_AFTER:-2}"
case "$SKIP_ALERT_AFTER" in
  *[!0-9]*|'') log "WARNING: invalid SKIP_ALERT_AFTER=${SKIP_ALERT_AFTER}, using 2"
               SKIP_ALERT_AFTER=2 ;;
  *) if [ "$((10#$SKIP_ALERT_AFTER))" -eq 0 ]; then
       log "WARNING: invalid SKIP_ALERT_AFTER=${SKIP_ALERT_AFTER}, using 2"; SKIP_ALERT_AFTER=2
     else SKIP_ALERT_AFTER=$((10#$SKIP_ALERT_AFTER)); fi ;;
esac
# AUTOCOMMIT_TIMEOUT (TASK-185): wall-clock bound of autocommit.sh (git clone,
# pull, push over ssh), seconds, default 1800. It runs under the lock, so a
# dead link must not hold it. A positive integer, else the default (logged).
AUTOCOMMIT_TIMEOUT="${AUTOCOMMIT_TIMEOUT:-1800}"
case "$AUTOCOMMIT_TIMEOUT" in
  *[!0-9]*|''|??????????*) log "WARNING: invalid AUTOCOMMIT_TIMEOUT=${AUTOCOMMIT_TIMEOUT}, using 1800"
               AUTOCOMMIT_TIMEOUT=1800 ;;
  *) if [ "$((10#$AUTOCOMMIT_TIMEOUT))" -eq 0 ]; then
       log "WARNING: invalid AUTOCOMMIT_TIMEOUT=${AUTOCOMMIT_TIMEOUT}, using 1800"; AUTOCOMMIT_TIMEOUT=1800
     else AUTOCOMMIT_TIMEOUT=$((10#$AUTOCOMMIT_TIMEOUT)); fi ;;
esac

# ---- discover: parallel per-bank fan-out ------------------------------------
# One bank = one process = one host: the per-host politeness throttle (0.5s; 5s
# for the ECB and Banca d'Italia, Config.host_min_delay_seconds) is untouched,
# and manifest/raw writes normally target one bank per process.
# They are NOT fully disjoint though: any Storage init's torn-manifest loader
# may repair another bank's torn tail (a leftover from a killed prior run), so
# it can touch any bank file, not just the one this process is discovering.
# Appenders and rewriters (Storage._append(), the repair path,
# apply_row_updates()) all take an exclusive fcntl flock on the per-bank
# SIDECAR lock file (.<bank>.jsonl.lock — stable inode across os.replace),
# so a same-host append/repair/rewrite race is safe.
# data/discovery_errors.jsonl and data/download_errors.jsonl are each shared
# across banks: O_APPEND line-sized writes, accepted limitation.

resolve_banks() {
  if [ "$DISCOVER_BANKS" = "all" ]; then
    # list-banks output ends with a blank line and an "N banks" footer
    # (cb_corpus/cli.py); real bank codes are 2-4 lowercase letters, so
    # filter on that shape to keep the footer out of the bank list. The
    # {2,4} POSIX interval is mawk-version-dependent (older mawk builds
    # treat it literally instead of as a repeat count), so this is spelled
    # out letter-by-letter instead -- identical accept/reject sets, no
    # dependency on interval support.
    python -m cb_corpus list-banks | awk 'NF && $1 ~ /^[a-z][a-z][a-z]?[a-z]?$/ {print $1}'
  else
    echo "$DISCOVER_BANKS" | tr -d '[:space:]' | tr ',' '\n' | sed '/^$/d'
  fi
}

discover_one() {
  bank="$1"
  set -- python -m cb_corpus discover --banks "$bank"
  if [ "$DISCOVER_TYPES" != "full" ]; then
    set -- "$@" --types "$DISCOVER_TYPES"
  fi
  set -- "$@" --rounds "$DISCOVER_ROUNDS" --native-only --download
  # Per-bank wall-clock bound so one wedged bank cannot hold the global lock
  # forever: SIGTERM at DISCOVER_BANK_TIMEOUT, SIGKILL 60s later if still alive.
  if timeout -k 60 "${DISCOVER_BANK_TIMEOUT:-10800}" "$@" > "$DISCOVER_LOG_DIR/$bank.log" 2>&1; then
    echo "$bank" >> "$DISCOVER_LOG_DIR/.ok"
  else
    echo "$bank" >> "$DISCOVER_LOG_DIR/.failed"
  fi
  return 0   # one failing bank must not abort the batch
}
export -f discover_one

JOB_SUMMARY=""

run_discover() {
  export DISCOVER_TYPES="${DISCOVER_TYPES:-full}"
  export DISCOVER_ROUNDS="${DISCOVER_ROUNDS:-1}"
  export DISCOVER_BANK_TIMEOUT="${DISCOVER_BANK_TIMEOUT:-10800}"
  # DISCOVER_LOG_DIR is set (and created) by the caller (run_sync), before
  # the catalog phases, so their tee'd output lands in the same directory.
  rm -f "$DISCOVER_LOG_DIR/.ok" "$DISCOVER_LOG_DIR/.failed"

  local banks total ok failed
  banks=$(resolve_banks)
  if [ -z "$banks" ]; then
    echo "run-job: empty bank list" >&2
    return 2
  fi
  echo "$banks" | xargs -n1 -P "${DISCOVER_WORKERS:-6}" bash -c 'discover_one "$1"' _

  total=$(echo "$banks" | wc -l | tr -d ' ')
  ok=0
  if [ -f "$DISCOVER_LOG_DIR/.ok" ]; then ok=$(wc -l < "$DISCOVER_LOG_DIR/.ok" | tr -d ' '); fi
  failed=$(sort "$DISCOVER_LOG_DIR/.failed" 2>/dev/null | paste -sd, - || true)
  if [ "$ok" -eq "$total" ]; then
    JOB_SUMMARY="OK $ok/$total"
    return 0
  elif [ "$ok" -gt 0 ]; then
    # Per the silent-failure doctrine, some banks failed/degraded -> the
    # overall run is degraded-but-completed (rc=3), never a clean 0. The
    # PARTIAL summary text is unchanged; only the exit code reflects reality.
    JOB_SUMMARY="PARTIAL $ok/$total FAILED: $failed"
    return 3
  else
    JOB_SUMMARY="FAILED 0/$total banks: $failed"
    return 1
  fi
}

# One catalog phase, bounded by CATALOG_TIMEOUT (SIGTERM, SIGKILL 60 s later),
# tee'd to catalogs.log. Returns the phase's rc (124/137 on a timeout, logged).
run_catalog() {
  local name="$1" rc started=$SECONDS
  shift
  timeout -k 60 "$CATALOG_TIMEOUT" python -m cb_corpus "$@" 2>&1 \
    | tee -a "$DISCOVER_LOG_DIR/catalogs.log"
  rc=$?
  # 124: timeout's SIGTERM ended it. 137 is a SIGKILL: timeout's own -k only
  # once the bound has passed; before that it was something else (the OOM
  # killer), logged as such.
  if [ "$rc" -eq 124 ] || { [ "$rc" -eq 137 ] && [ $((SECONDS - started)) -ge "$CATALOG_TIMEOUT" ]; }; then
    log "$name TIMEOUT after ${CATALOG_TIMEOUT}s"
  elif [ "$rc" -eq 137 ]; then
    log "$name KILLED (SIGKILL after $((SECONDS - started))s, before the timeout)"
  fi
  return "$rc"
}

run_sync() {
  if [ -z "${DISCOVER_BANKS:-}" ]; then
    echo "run-job: DISCOVER_BANKS not set — refusing an implicit all-banks sync" >&2
    return 2
  fi
  # Container-LOCAL date (TZ=Europe/Paris in prod; UTC in the test image
  # where TZ is unset): a UTC date here would make Monday-01:00-CEST
  # resolve to Sunday's dir and clobber the Sunday full-sweep logs.
  export DISCOVER_LOG_DIR="$DATA_DIR/reports/discover/$(date +%Y-%m-%d)"
  mkdir -p "$DISCOVER_LOG_DIR"   # created up front: the catalog phases tee here too.
  # Sync-wide degraded flag: rc 3 (degraded-but-completed) from any phase
  # must NOT abort the remaining phases -- every phase still runs, and the
  # worst outcome wins (0 clean < 3 degraded). Only rc 1 (fatal) or rc 2
  # (usage) aborts the sync immediately, same as before.
  local degraded=0
  local rc
  # Phase 1+2: shared catalogs, read once for all banks (the whole point:
  # per-bank discover no longer re-walks them — see the 2026-07-15 spec).
  # Tee'd to disk (catalogs.log) so a Dockge Update mid-run can no longer
  # erase the only copy of a catalog traceback.
  if [ "$SYNC_MODE" = "window" ]; then
    # Bound the WALK only — identity/dedup stays on stable keys.
    local y0 y1
    y0=$(date -u -d "-${SYNC_WINDOW_DAYS} days" +%Y)
    y1=$(date -u +%Y)
    run_catalog bis-sitemap bis-sitemap --years "${y0}-${y1}" --download
    rc=$?
    if [ "$rc" -eq 3 ]; then degraded=3; elif [ "$rc" -ne 0 ]; then return "$rc"; fi
    if [ "$rc" -eq 3 ]; then log "bis-sitemap DEGRADED"; else log "bis-sitemap OK"; fi
    run_catalog repec repec --incremental --download
    rc=$?
    if [ "$rc" -eq 3 ]; then degraded=3; elif [ "$rc" -ne 0 ]; then return "$rc"; fi
  else
    run_catalog bis-sitemap bis-sitemap --download
    rc=$?
    if [ "$rc" -eq 3 ]; then degraded=3; elif [ "$rc" -ne 0 ]; then return "$rc"; fi
    if [ "$rc" -eq 3 ]; then log "bis-sitemap DEGRADED"; else log "bis-sitemap OK"; fi
    run_catalog repec repec --download
    rc=$?
    if [ "$rc" -eq 3 ]; then degraded=3; elif [ "$rc" -ne 0 ]; then return "$rc"; fi
  fi
  if [ "$degraded" -eq 3 ]; then log "catalogs DEGRADED"; else log "catalogs OK"; fi
  # Phase 3: native bank-site fan-out (unchanged mechanics from PR #3).
  run_discover
  rc=$?
  if [ "$rc" -eq 3 ]; then degraded=3; elif [ "$rc" -ne 0 ]; then return "$rc"; fi
  [ "$degraded" -eq 0 ] || return 3
  return 0
}

run_job() {
  case "$JOB" in
    sync)     run_sync ;;
    campaign) python -m cb_corpus "$@" ;;
    # cadence-watch's alert payload (NEW OVERDUE lines + the "cadence: N
    # overdue (M new)" summary, see cb_corpus/cadence.py) goes to stderr by
    # design (CLI concern, kept out of the pure computation). Route it into
    # $LOG so it reaches the operator surface (nas_runs.log) per README §4a
    # instead of only the container console.
    cadence)  python -m cb_corpus cadence-watch --write 2>> "$LOG" ;;
  esac
}

exec 9>"$LOCK"
case "$JOB" in
  campaign|cadence)
    # a campaign or cadence watchdog waits its turn (sync or another job in progress);
    # log once, visibly, before blocking so an operator watching
    # nas_runs.log isn't left guessing why nothing is happening.
    flock -n 9 || { log "WAITING (lock busy)"; flock 9; } ;;
  *)
    if ! flock -n 9; then
      # One skip is normal (a long sync overlapping the next tick); several
      # in a row mean a run is wedged on the lock (TASK-86): alert from
      # SKIP_ALERT_AFTER (default 2) consecutive skips. Exit stays 0.
      prev=$(cat "$SKIP_STREAK" 2>/dev/null || true)
      case "$prev" in *[!0-9]*|'') prev=0 ;; esac     # missing or damaged: start over
      streak=$(( 10#$prev + 1 ))
      echo "$streak" > "$SKIP_STREAK" 2>/dev/null \
        || log "WARNING: cannot write $SKIP_STREAK (SKIPPED streak not kept)"
      if [ "$streak" -gt 1 ]; then
        log "SKIPPED (lock busy, $streak in a row)"
      else
        log "SKIPPED (lock busy)"
      fi
      echo "$(ts) SKIPPED [$JOB]" > "$STATUS"
      if [ "$streak" -ge "$SKIP_ALERT_AFTER" ]; then
        notify_fail "cb_corpus ${JOB} skipped ${streak} runs in a row (lock busy)" \
          "$(grep -E 'START' "$LOG" 2>/dev/null | tail -n 1 | head -c 300)"
      fi
      exit 0
    fi
    rm -f "$SKIP_STREAK" ;;
esac

if [ "$JOB" = "sync" ]; then
  if [ "$SYNC_MODE" = "window" ]; then
    log "START (window ${SYNC_WINDOW_DAYS}d)"
  else
    log "START (full)"
  fi
else
  log "START"
fi
if run_job "$@"; then
  log "${JOB_SUMMARY:-OK}"
  echo "$(ts) ${JOB_SUMMARY:-OK} [$JOB]" > "$STATUS"
  # cadence writes only gitignored files (data/cadence.jsonl,
  # data/cadence_state.jsonl -- see .gitignore) -- there is nothing for
  # autocommit to push, so skip it: no gratuitous Sunday clone and no
  # AUTOCOMMIT-FAILED noise surface for a job with no state to commit.
  if [ "${AUTOCOMMIT:-1}" = "1" ] && [ "$JOB" != "cadence" ]; then
    ac_rc=0 ac_started=$SECONDS
    timeout -k 60 "$AUTOCOMMIT_TIMEOUT" "${AUTOCOMMIT_BIN:-/app/deploy/autocommit.sh}" "$JOB" \
      >> "$LOG" 2>&1 || ac_rc=$?
    # 124: SIGTERM at the timeout; 137 after it: timeout's own SIGKILL 60 s
    # later (an earlier SIGKILL, the OOM killer, is a plain failure).
    if [ "$ac_rc" -eq 124 ] || { [ "$ac_rc" -eq 137 ] \
         && [ $((SECONDS - ac_started)) -ge "$AUTOCOMMIT_TIMEOUT" ]; }; then
      log "AUTOCOMMIT TIMEOUT after ${AUTOCOMMIT_TIMEOUT}s (local state intact, will retry on next run)"
    elif [ "$ac_rc" -ne 0 ]; then
      log "AUTOCOMMIT FAILED (local state intact, will retry on next run)"
    fi
  fi
  exit 0
else
  rc=$?
  if [ -n "$JOB_SUMMARY" ]; then log "$JOB_SUMMARY"; fi
  log "FAILED rc=$rc"
  echo "$(ts) FAILED [$JOB] rc=$rc" > "$STATUS"
  summary="$(tail -n 1 "$DATA_DIR/runs.jsonl" 2>/dev/null | head -c 500)"
  notify_fail "cb_corpus ${JOB} failed (rc=${rc})" "${summary:-no run-report available}"
  exit "$rc"
fi
