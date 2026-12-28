"""Prop-edge extractor — pure functions over a normalized BettingPros prop.

Translates one normalized prop (the shape `bettingpros.fetch_props` returns) into a
betting candidate carrying the detected signal, the side/line/book to bet, and the
canonical `primary_edge_type` (GLOSSARY.md). No I/O — fully table-testable.

Signals (slice 2 of #48):
- **Cross-Book Prop Gap** — the line on the side being bet beats THAT side's consensus by
  ≥ GAP_THRESHOLD units (lower for an over, higher for an under), at a price no more than
  MAX_JUICE_PP worse than consensus. The stale book offering that line is the bet target.
- **Prop Trend Confirmation** — the model's `projection.recommended_side` agrees with
  the gap side (a confirming bonus, not a standalone scheduled-run edge).
"""

GAP_THRESHOLD = 0.5
# A better line whose price is worse by more than this has already been paid for: the book
# repriced the juice instead of the number.
MAX_JUICE_PP = 0.02
# BettingPros bet_rating is 1–5; ≥4 is a strong model lean. Used only for a standalone
# prop_trend edge when no cross-book gap exists.
STRONG_RATING = 4


def _no_signal(prop):
    return {
        "market_id": prop.get("market_id"),
        "event_id": prop.get("event_id"),
        "player": prop.get("player"),
        "primary_edge_type": None,
        "side": None,
        "bet_line": None,
        "bet_book": None,
        "gap": 0.0,
        "ev": None,
        "trend_confirmed": False,
    }


def _implied(odds):
    return 100 / (odds + 100) if odds > 0 else -odds / (-odds + 100)


def side_gap(side_name, side):
    """How far this side's line beats its own consensus, or 0.0 if it is not a real gap.

    Each side is measured only against itself. The over's gap used to be applied to a bet
    on the under, whose line usually sat exactly on consensus, so most candidates were fake.
    """
    line, consensus = side.get("line"), side.get("consensus_line")
    odds, consensus_odds = side.get("odds"), side.get("consensus_odds")
    if None in (line, consensus) or not odds or not consensus_odds:
        return 0.0
    gap = round(consensus - line if side_name == "over" else line - consensus, 2)
    if gap < GAP_THRESHOLD:
        return 0.0
    # Books split between 1.5 and 2.5 are averaged into a consensus of 2 that nobody offers.
    if float(consensus).is_integer() and not float(line).is_integer() and gap < 1:
        return 0.0
    if _implied(odds) - _implied(consensus_odds) > MAX_JUICE_PP:
        return 0.0
    return gap


def extract_prop_edge(prop: dict) -> dict:
    """Return a candidate for `prop` (primary_edge_type None when nothing qualifies)."""
    over, under = prop.get("over", {}), prop.get("under", {})
    candidate = _no_signal(prop)
    if over.get("consensus_line") is None or over.get("line") is None:
        return candidate

    rec = (prop.get("projection") or {}).get("recommended_side")
    gaps = {"over": side_gap("over", over), "under": side_gap("under", under)}
    # The bigger gap wins; on a tie, the side the model recommends.
    side = max(gaps, key=lambda name: (gaps[name], name == rec))
    gap = gaps[side]
    if gap:
        chosen = over if side == "over" else under
        candidate.update(
            primary_edge_type="cross_book_gap",
            side=side,
            bet_line=chosen.get("line"),
            bet_book=chosen.get("book"),
            gap=gap,
            ev=chosen.get("ev"),
            # Prop Trend Confirmation: the model's pick agrees with the gap side.
            trend_confirmed=(rec == side),
        )
        return candidate

    # No cross-book gap. A strongly-rated projection stands alone as a prop_trend edge.
    chosen = over if rec == "over" else under if rec == "under" else None
    if chosen is not None and (chosen.get("bet_rating") or 0) >= STRONG_RATING:
        candidate.update(
            primary_edge_type="prop_trend",
            side=rec,
            bet_line=chosen.get("line"),
            bet_book=chosen.get("book"),
            ev=chosen.get("ev"),
            trend_confirmed=True,
        )
    return candidate


def select_edges(props):
    """Map a list of normalized props to the candidates that carry a signal,
    biggest cross-book gap first (then prop_trend). The skill's research entry point."""
    cands = [extract_prop_edge(p) for p in props]
    signalled = [c for c in cands if c["primary_edge_type"]]
    return sorted(signalled, key=lambda c: (c["gap"], c["trend_confirmed"]), reverse=True)


if __name__ == "__main__":
    import json
    import sys
    props = json.load(sys.stdin)
    json.dump(select_edges(props), sys.stdout, indent=1)
