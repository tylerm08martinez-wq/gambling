"""Does an NBA player prop beat the exchanges' fair price right now? (ADR 0015)

`tracker.py log` runs this on every scheduled NBA prop and rejects the pick unless the
answer is yes. The price is looked up here, never taken from the caller. Anything that
can't be checked (no exchange price, unreadable bet, feed down) is a no.

Residential IP only (ADR 0006). The fair price is V3's Exchange Benchmark (ADR 0011).
"""
from datetime import datetime, timezone

import clv_fetch as cf
import close_capture as cc
import value_engine as ve


def check(bet, line, line_num, date, *, tracker, bp, now=None, get_json=None):
    """{"ok", "reason"} plus, when a price was found, "fair_p", "entry_p", "clv_pct" and
    "operators". `clv_pct` is how far the price beats fair, in percent."""
    now = now or datetime.now(timezone.utc)
    get_json = get_json or bp._live_get_json

    def no(reason):
        return {"ok": False, "reason": f"exchange check: {reason}"}

    odds = tracker.parse_american(line)
    if odds is None:
        return no(f"can't read odds from {line!r}")
    spec = cf.strict_extract_prop(tracker.extract_prop)(
        bet, line_num, tracker._stat_map_for_sport("NBA"))
    market_id = cf.market_for_spec(spec, sport="NBA") if spec else None
    if market_id is None:
        return no("can't tell the player, stat, side and number from the bet text, "
                  "or this stat isn't covered")

    events = bp.fetch_events("NBA", date, get_json=get_json)
    if not events:
        return no("no NBA games came back from the feed")
    upcoming = [e for e in events
                if (cc._parse_scheduled(e.get("scheduled")) or now) > now]
    named = [e for e in upcoming if cc.match_teams(bet, e.get("participants") or [])]
    rows = [o for e in (named or upcoming)
            for o in bp.fetch_raw_offers(e["id"], market_id, sport="NBA", get_json=get_json)
            if tracker._normalize_name(((o.get("participants") or [{}])[0]).get("name") or "")
            == spec["player"]]
    if len(rows) != 1:
        return no(f"found {len(rows)} upcoming markets for this player and stat, need exactly 1")

    parsed = ve.quotes_from_offer(rows[0], "prop")
    labels = [str(x).lower() for x in parsed["labels"] or ()]
    if sorted(labels) != ["over", "under"]:
        return no("the market has no clear over and under")
    number = float(spec["threshold"])
    fair = ve.exchange_benchmark(parsed["quotes"], number, "prop", now)
    if fair is None:
        return no(f"no usable exchange price at {number:g} (needs 2 exchanges, updated "
                  "within the hour)")
    fair_p = fair["fair_a" if labels[0] == spec["side"] else "fair_b"]
    entry_p = ve.american_to_prob(odds)
    clv = ve.projected_clv(fair_p, entry_p)
    ok = clv > 0
    return {"ok": ok, "fair_p": round(fair_p, 4), "entry_p": round(entry_p, 4),
            "clv_pct": round(clv * 100, 2), "operators": fair["operators"],
            "reason": f"exchange check: {odds:+d} needs {entry_p:.1%}, exchanges say "
                      f"{fair_p:.1%} ({clv:+.1%})" + ("" if ok else ", so the price is not good enough")}
