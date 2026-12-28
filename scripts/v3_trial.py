#!/usr/bin/env python3
"""The second V3 trial: NBA player props, watched and never bet (ADR 0014).

    python3 scripts/v3_trial.py

Shows only progress while the trial runs. The result stays hidden until the end, so
nobody can stop it early on a good or bad week. The rules below were fixed before the
first trial day. Do not change them while it runs.
"""
import datetime as dt
import json
import sys
from pathlib import Path

OBSERVATIONS = (Path(__file__).resolve().parent.parent
                / ".agents/skills/bet-tracker/v3-observations.json")
START = "2026-12-29"        # first scan that counts
DEADLINE = "2027-02-28"     # last scan that counts
TARGET_BETS = 100           # ends on the day the 100th distinct bet appears
MIN_BETS = 60               # fewer than this at the deadline settles nothing
MIN_SCAN_DAYS = 0.80        # share of days with a scan that finished
MIN_COVERAGE = 0.50         # share of bets with an exchange close (64% before the trial)
PASS_SE = 2.0               # the average must be this many standard errors above zero
SETTLE_DAYS = 2             # wait this long after the last scan for closes to be filled in
OPEN = True                 # set to False once the verdict has been acted on


def distinct_bets(rows):
    """One row per game, stat, player and side: the first scan that found it, at the
    price that looked best then. The same bet at five books is one bet, not five."""
    best = {}
    for o in rows:
        if o.get("sport") != "NBA" or o.get("kind") != "prop":
            continue
        if not START <= o["scan_date"] <= DEADLINE:
            continue
        key = (o["event_id"], o["market_id"], o["participant"], o["side"])
        rank = (o["scan_date"], -o["projected_clv"])
        if key not in best or rank < best[key][0]:
            best[key] = (rank, o)
    return sorted((o for _, o in best.values()), key=lambda o: o["scan_date"])


def mean_and_se(pairs):
    """Mean of (game, value) pairs and its standard error, bets in one game counted
    as related."""
    n = len(pairs)
    mean = sum(v for _, v in pairs) / n
    games = {}
    for game, v in pairs:
        games[game] = games.get(game, 0.0) + v - mean
    return mean, sum(x * x for x in games.values()) ** 0.5 / n


def evaluate(store, today):
    """{"done": False, "bets": n} while running, else also the verdict and its numbers."""
    bets = distinct_bets(store["observations"])
    last = bets[TARGET_BETS - 1]["scan_date"] if len(bets) >= TARGET_BETS else DEADLINE
    bets = [b for b in bets if b["scan_date"] <= last]
    if today < dt.date.fromisoformat(last) + dt.timedelta(days=SETTLE_DAYS):
        return {"done": False, "bets": len(bets)}

    days = (dt.date.fromisoformat(last) - dt.date.fromisoformat(START)).days + 1
    scanned = {r["scan_date"] for r in store["runs"]
               if START <= r["scan_date"] <= last and r.get("status") != "failed"}
    values = [(b["event_id"], b.get("realized_clv_exchange_frac")) for b in bets]
    known = [v for _, v in values if v is not None]
    out = {"done": True, "bets": len(bets), "last": last, "scan_days": len(scanned) / days,
           "coverage": len(known) / len(bets) if bets else 0.0}
    if known:
        out["measured_mean"] = sum(known) / len(known)
        # A bet with no exchange close counts as zero, so gaps can only hurt V3.
        out["mean"], out["se"] = mean_and_se([(g, v or 0.0) for g, v in values])
    if len(bets) < MIN_BETS or out["scan_days"] < MIN_SCAN_DAYS or out["coverage"] < MIN_COVERAGE:
        out["verdict"] = "INCONCLUSIVE"
    elif out["measured_mean"] <= 0:
        out["verdict"] = "DROP"
    elif out["mean"] > PASS_SE * out["se"]:
        out["verdict"] = "PASS"
    else:
        out["verdict"] = "INCONCLUSIVE"
    return out


def describe(r):
    if not r["done"]:
        return (f"V3 trial running: {r['bets']} of {TARGET_BETS} NBA prop bets so far "
                f"(started {START}, ends by {DEADLINE}). Result hidden until it ends.")
    text = (f"V3 trial finished: {r['verdict']}. {r['bets']} bets through {r['last']}, "
            f"scans on {r['scan_days']:.0%} of days, exchange close on {r['coverage']:.0%}")
    if "mean" in r:
        text += (f", average value {r['mean']:+.1%} (standard error {r['se']:.1%}), "
                 f"{r['measured_mean']:+.1%} on measured bets only")
    return text + ". What it means: docs/adr/0014."


def finished_notice(path, today):
    """The one-line result for the nightly alarm, or None. Any problem reading the file is
    None too: this must never break the alarm about missing runs."""
    try:
        r = evaluate(json.loads(Path(path).read_text(encoding="utf-8")), today)
        return describe(r) if OPEN and r["done"] else None
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


if __name__ == "__main__":
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=-7))).date()
    print(describe(evaluate(json.loads(OBSERVATIONS.read_text(encoding="utf-8")), today)))
    sys.exit(0)
