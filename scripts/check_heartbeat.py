#!/usr/bin/env python3
"""Is the daily picks run still alive? Reads the date in scripts/.last-run-status.json.

A finished run writes and pushes that file even on a 0-pick day, so an old date means
the run did not finish, never "nothing worth betting".

  --max-age N   exit 1 when the last finished run is more than N days old
Also warns when closing lines stop arriving. In December 2026 that happened for three
weeks while the runs themselves looked fine.

  --alarm       for the nightly cloud routine, which alerts Tyler on exit 1: day 2 of an
                outage, then weekly. A nightly alert soon gets ignored.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

STATUS = Path(__file__).resolve().parent / ".last-run-status.json"
OBSERVATIONS = (Path(__file__).resolve().parent.parent
                / ".agents/skills/bet-tracker/v3-observations.json")
AZ = dt.timezone(dt.timedelta(hours=-7))


def age_days(status_path, today):
    """Days since the last finished run, or None if the file is missing or unreadable."""
    try:
        last = json.loads(Path(status_path).read_text(encoding="utf-8"))["date"]
        return (today - dt.date.fromisoformat(last)).days
    except (OSError, ValueError, KeyError, TypeError):
        return None


def closes_missing(path, today, days=7, least=10):
    """(with a close, total) for V3 candidates of the last `days` full days when fewer
    than half got one, else None. Skips the last two days: the morning run may not have
    filled them in yet. Fewer than `least` candidates says nothing either way."""
    lo, hi = (str(today - dt.timedelta(days=n)) for n in (days + 1, 2))
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))["observations"]
        recent = [o for o in rows if lo <= o["scan_date"] <= hi]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    got = sum(bool(o.get("close")) for o in recent)
    return (got, len(recent)) if len(recent) >= least and got * 2 < len(recent) else None


def trial_result(path, today):
    """The V3 trial's verdict once it has one (ADR 0014). Loaded here, and any failure
    ignored, so a problem with the trial can't stop the alarm about missing runs."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import v3_trial
        return v3_trial.finished_notice(path, today)
    except Exception:                                # noqa: BLE001
        return None


def alarm_due(age):
    return age is None or (age >= 2 and (age - 2) % 7 == 0)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-age", type=int, default=1)
    ap.add_argument("--alarm", action="store_true")
    ap.add_argument("--status", default=str(STATUS))
    ap.add_argument("--observations", default=str(OBSERVATIONS))
    ap.add_argument("--today", type=dt.date.fromisoformat, default=dt.datetime.now(AZ).date())
    args = ap.parse_args(argv)

    age = age_days(args.status, args.today)
    bad = alarm_due(age) if args.alarm else (age is None or age > args.max_age)
    if age is None:
        print("🚨 [gambling] the daily run heartbeat is missing or unreadable.")
    elif age > args.max_age:
        print(f"🚨 [gambling] daily picks last finished {age} days ago.")
    elif args.alarm:
        print(f"OK: daily picks last finished {age} day(s) ago.")
    missing = closes_missing(args.observations, args.today)
    if missing:
        print(f"🚨 [gambling] closing lines are not being recorded: only {missing[0]} of "
              f"{missing[1]} recent V3 candidates have one.")
        # Nightly alarm: Mondays only, for the same reason as above.
        bad = bad or not args.alarm or args.today.weekday() == 0
    trial = trial_result(args.observations, args.today)
    if trial:
        print(f"🚨 [gambling] {trial}")
        bad = bad or not args.alarm or args.today.weekday() == 0
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
