#!/usr/bin/env python3
"""Is the daily picks run still alive? Reads the date in scripts/.last-run-status.json.

A finished run writes and pushes that file even on a 0-pick day, so an old date means
the run did not finish, never "nothing worth betting".

  --max-age N   exit 1 when the last finished run is more than N days old
  --alarm       for the GitHub workflow: exit 1 on day 2 of an outage, then weekly.
                GitHub emails on each failure, and a daily email soon gets ignored.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

STATUS = Path(__file__).resolve().parent / ".last-run-status.json"
AZ = dt.timezone(dt.timedelta(hours=-7))


def age_days(status_path, today):
    """Days since the last finished run, or None if the file is missing or unreadable."""
    try:
        last = json.loads(Path(status_path).read_text(encoding="utf-8"))["date"]
        return (today - dt.date.fromisoformat(last)).days
    except (OSError, ValueError, KeyError, TypeError):
        return None


def alarm_due(age):
    return age is None or (age >= 2 and (age - 2) % 7 == 0)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-age", type=int, default=1)
    ap.add_argument("--alarm", action="store_true")
    ap.add_argument("--status", default=str(STATUS))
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
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
