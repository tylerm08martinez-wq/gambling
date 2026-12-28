# Moving the scheduled betting jobs between machines

The jobs run on one machine at a time, named in `scripts/runner-host`. It must be on a home internet connection (ADR 0006).

## To the Mac

1. Set `scripts/runner-host` to `Darwin`, commit, push.
2. `bash scripts/run-daily-picks.sh --check` (every line should be ✅)
3. `bash scripts/install-mac-jobs.sh`

## To the PC (Ubuntu under WSL)

1. **Pull first.** The PC's cron still runs whatever version it has on disk, and versions before 2026-12-27 ignore `runner-host` and would double-post.
2. `bash scripts/run-daily-picks.sh --check` (the first line fails until step 3, the rest should be ✅)
3. Set `scripts/runner-host` to `Linux`, commit, push.
4. Confirm the crontab has `run-daily-picks.sh` at 09:00 and `capture-closes.sh` every 15 minutes, Arizona time.

The Mac's jobs can stay installed; they stand down.
