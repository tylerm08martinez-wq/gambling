#!/bin/bash
# capture-closes — snapshot two-way closing lines for picks about to start.
#
# Runs on a SHORT interval (every ~15 min) through the day, unlike the once-daily jobs.
# Each pass captures only picks inside the window and keeps whichever snapshot lands
# closest to first pitch, so games starting at 10:40am and 7:10pm are both caught
# without needing a schedule per game.
#
# HOME IP ONLY: BettingPros 403s datacenter IPs (ADR 0006), same constraint as the
# morning picks run.
#
# SCHEDULE: every 15 minutes, on the machine named in scripts/runner-host. On the Mac
# that is launchd (scripts/launchd/, installed by scripts/install-mac-jobs.sh); on the PC
# it is the crontab. The 08:00-21:59 AZ window below makes off-hours passes no-ops.
#
# Covers MLB, NBA and NFL player props (#107), MLB/NBA/NFL game lines and every V3
# observation (#109). Observation closes are written onto the rows of
# .agents/skills/bet-tracker/v3-observations.json, which the 09:00 run commits with
# the next day's scan; like closing_lines.json, this job never commits.
#
# Writes .agents/skills/bet-tracker/closing_lines.json locally and does NOT commit —
# at a 15-minute cadence that would be commit spam. The morning run picks the file up
# and commits it alongside the CLV backfill, which is also the only consumer (backfill
# is residential-only too, so nothing in the cloud needs this file).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR" || exit 1

if [ -f scripts/runner-host ] \
   && [ "$(grep -v '^#' scripts/runner-host | tr -d '[:space:]')" != "$(uname -s)" ]; then
  exit 0   # another machine has this job
fi

LOG="$PROJECT_DIR/scripts/.capture-closes.log"

# Only run during plausible game hours (AZ): 08:00 through 21:59, since `-gt 21` still
# lets hour 21 run. Outside them every pass is a guaranteed no-op that still costs a
# BettingPros round trip. 'MST7' not 'America/Phoenix' — git-bash ships no zoneinfo DB
# and named zones silently fall back to UTC.
HOUR=$(TZ='MST7' date +%H)
if [ "$HOUR" -lt 8 ] || [ "$HOUR" -gt 21 ]; then
  exit 0
fi

# Shared lock with run-daily-picks.sh, which at 09:00 (the same minute as a */15 pass)
# pulls with --autostash, backfills CLV and commits closing_lines.json. Writing that
# file mid-pull/commit would race it. Skip this pass rather than wait: the next one is
# 15 minutes away and the 45-minute window still covers the same games. A skip is not
# a failure, so it neither writes nor clears the .CAPTURE-FAILED sentinel. The lock is
# held until this script exits. perl because macOS has no flock(1) or timeout(1).
LOCK="$PROJECT_DIR/scripts/.tracker.lock"
exec 9>"$LOCK"
if ! perl -e 'use Fcntl ":flock"; open(my $f, ">&=", 9) or exit 1; exit(flock($f, LOCK_EX|LOCK_NB) ? 0 : 1)'; then
  echo "=== $(TZ='MST7' date '+%Y-%m-%d %H:%M') capture-closes skipped: scripts/.tracker.lock held (daily run pulling/committing) ===" >> "$LOG"
  exit 0
fi

out=$(perl -e 'alarm shift; exec @ARGV or exit 127' 300 python3 "$PROJECT_DIR/.agents/skills/bet-tracker/tracker.py" \
        capture-closes --window-minutes 45 --apply 2>&1)
rc=$?

# Log only when something happened or something broke. A quiet no-op pass every 15
# minutes for 13 hours a day would bury the signal in its own noise.
if [ $rc -ne 0 ] || echo "$out" | grep -q "📸"; then
  {
    echo "=== $(TZ='MST7' date '+%Y-%m-%d %H:%M') capture-closes (exit $rc) ==="
    echo "$out"
  } >> "$LOG"
fi

# A persistent failure here degrades CLV coverage silently — the exact class of
# slow-rotting breakage that hid the 53-day picks outage. Surface it through the same
# sentinel the session health check reads.
if [ $rc -ne 0 ]; then
  echo "capture-closes failed at $(TZ='MST7' date '+%Y-%m-%d %H:%M') (exit $rc) — CLV coverage will degrade. See scripts/.capture-closes.log" \
    > "$PROJECT_DIR/scripts/.CAPTURE-FAILED"
else
  rm -f "$PROJECT_DIR/scripts/.CAPTURE-FAILED"
fi

exit 0
