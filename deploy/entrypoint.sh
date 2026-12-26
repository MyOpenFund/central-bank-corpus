#!/bin/bash
# Stack cb-refresh: supercronic drives the scheduled jobs (crontab).
# -overlapping: every tick starts run-job.sh, even while the previous run of
# the same line still goes. Without it supercronic drops those ticks silently,
# so a wedged Monday-Saturday sync never logged SKIPPED and the repeated-skip
# alert first fired 8 to 13 days later (review 12-23, TASK-185). Two runs never
# work at once: run-job.sh takes an exclusive lock (sync skips, cadence waits).
set -euo pipefail
exec supercronic -overlapping -passthrough-logs /app/deploy/crontab
