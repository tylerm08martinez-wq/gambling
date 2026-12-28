#!/usr/bin/env python3
"""
Bet Tracker CLI
Usage:
  tracker.py stats
  tracker.py open
  tracker.py log --model <v1-trends|v2-sharp|v3-value> --sport <sport> --bet <bet> --line <line> --units <1-3> [--score <float>] [--edge <str>]
  tracker.py resolve <id> <win|loss|push|void> --final-score <str> --game-margin <int> --line-num <float> [--prop-result <str>]
"""

import json
import os
import sys
import re
import argparse
import math
import time
import unicodedata
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, NamedTuple


class MissingScoreError(RuntimeError):
    """A game reported Final but carried no usable score.

    Raised rather than defaulting to 0 so an upstream schema change surfaces as
    "unresolvable, leave the pick open" instead of a fabricated 0-0 final that
    grades every moneyline a push and every Under a win (ADR 0004 never-guess).
    """

# Force UTF-8 output on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).parent
PICKS_FILE = BASE_DIR / "picks.json"
ACTUAL_BETS_FILE = BASE_DIR / "actual_bets.json"
REJECTED_CANDIDATES_FILE = BASE_DIR / "rejected-candidates.json"
LEGACY_ACTUAL_BETS_FILE = BASE_DIR.parents[2] / ".claude" / "skills" / "bet-tracker" / "actual_bets.json"


# ── I/O ──────────────────────────────────────────────────────────────────────

def load_picks():
    if not PICKS_FILE.exists():
        return []
    with open(PICKS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_picks(picks):
    tmp = PICKS_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(picks, f, indent=2)
    tmp.replace(PICKS_FILE)

def load_json_list(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON list")
    return data

def save_json_list(path: Path, rows: list):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)
    tmp.replace(path)

def load_json_object(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data

def save_json_object(path: Path, rows: dict):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2)
        f.write("\n")
    tmp.replace(path)

def merge_actual_bets(canonical: dict, legacy: dict) -> dict:
    merged = dict(canonical)
    for key, legacy_value in legacy.items():
        if key == "_settings" and isinstance(legacy_value, dict):
            merged[key] = {**legacy_value, **merged.get(key, {})}
        elif key not in merged:
            merged[key] = legacy_value
        elif isinstance(legacy_value, dict) and isinstance(merged[key], dict):
            merged[key] = {**legacy_value, **merged[key]}
    return merged


# ── Validation ───────────────────────────────────────────────────────────────

CANONICAL_PRIMARY_EDGE_TYPES = {
    "cross_book_gap",
    "clv_value",
    "steam",
    "hard_rlm",
    "soft_rlm",
    "ats_trend",
    "quant_convergence",
    "pitching_edge",
    "prop_trend",
    "matchup_edge",
    "plus_money_start",
    "underdog_fade",
}
# Still canonical, so history keeps its label, but no new pick may use them (ADR 0013).
RETIRED_PRIMARY_EDGE_TYPES = {"steam"}
SCHEDULED_DAILY_PICK_CAP = 7  # 7 total across V1+V2+V3 (ADR 0007); per-model cap below
SCHEDULED_DAILY_MODEL_CAP = 3

# Model registry — the dashboard renders one card per entry and resolves labels here,
# so adding a model is a one-row data change, never a new conditional branch (#45).
MODELS = [
    {"id": "v1-trends", "name": "V1-Trends", "label": "V1-TRENDS", "short": "V1", "emoji": "🎯"},
    {"id": "v2-sharp",  "name": "V2-Sharp",  "label": "V2-SHARP",  "short": "V2", "emoji": "🔪"},
    {"id": "v3-value",  "name": "V3-Value",  "label": "V3-VALUE",  "short": "V3", "emoji": "💎"},
]

def normalize_key(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")
    return normalized or None

def parse_source_evidence(raw: str) -> list:
    if not raw:
        return []
    try:
        evidence = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"source evidence must be valid JSON: {e}") from e
    if not isinstance(evidence, list):
        raise ValueError("source evidence must be a JSON list")
    for idx, item in enumerate(evidence, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"source evidence item {idx} must be an object")
    return evidence

def validate_primary_edge(primary_edge_type: Optional[str], source_evidence: list) -> tuple[bool, list[str]]:
    edge_type = normalize_key(primary_edge_type)
    failures = []
    if edge_type and edge_type not in CANONICAL_PRIMARY_EDGE_TYPES:
        failures.append(f"unknown primary_edge_type: {edge_type}")

    if edge_type != "hard_rlm":
        return not failures, failures

    by_category: dict[str, list[dict]] = {}
    for item in source_evidence:
        category = normalize_key(item.get("category"))
        if category:
            by_category.setdefault(category, []).append(item)

    required = ["public_ticket_data", "line_movement_data"]
    for category in required:
        usable = [
            item for item in by_category.get(category, [])
            if normalize_key(item.get("status")) == "usable"
        ]
        if not usable:
            failures.append(f"missing usable {category}")

    return not failures, failures

def validate_scheduled_contract(primary_edge_type: Optional[str], source_evidence: list) -> list[str]:
    failures = []
    edge_type = normalize_key(primary_edge_type)
    if not edge_type:
        failures.append("scheduled run missing primary_edge_type")
    elif edge_type not in CANONICAL_PRIMARY_EDGE_TYPES:
        failures.append(f"unknown primary_edge_type: {edge_type}")

    usable_sources = [
        item for item in source_evidence
        if normalize_key(item.get("status")) == "usable"
        and str(item.get("source", "")).strip()
        and str(item.get("freshness", "")).strip()
    ]
    if not usable_sources:
        failures.append("scheduled run missing usable source evidence with source and freshness")

    return failures

def validate_scheduled_cap(picks: list, model: str, date: str) -> list[str]:
    todays_picks = [pick for pick in picks if pick.get("date") == date]
    model_picks = [pick for pick in todays_picks if pick.get("model") == model]
    failures = []
    if len(todays_picks) >= SCHEDULED_DAILY_PICK_CAP:
        failures.append(f"scheduled daily pick cap reached: {len(todays_picks)}/{SCHEDULED_DAILY_PICK_CAP}")
    if len(model_picks) >= SCHEDULED_DAILY_MODEL_CAP:
        failures.append(f"scheduled daily model cap reached for {model}: {len(model_picks)}/{SCHEDULED_DAILY_MODEL_CAP}")
    return failures

def normalize_bet_key(value: str) -> str:
    normalized = str(value or "").lower()
    normalized = normalized.replace("&", " and ")
    normalized = re.sub(r"\s[-+]\s", " ", normalized)
    normalized = re.sub(r"[^a-z0-9.+-]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()

def validate_scheduled_duplicate_market(picks: list, sport: str, bet: str, date: str) -> list[str]:
    sport_key = normalize_key(sport)
    bet_key = normalize_bet_key(bet)
    if not bet_key:
        return []
    for pick in picks:
        if pick.get("date") != date:
            continue
        if normalize_key(pick.get("sport")) != sport_key:
            continue
        if normalize_bet_key(pick.get("bet", "")) == bet_key:
            return [f"scheduled duplicate market already logged: {pick.get('id')}"]
    return []

def record_rejected_candidate(candidate: dict):
    rejected = load_json_list(REJECTED_CANDIDATES_FILE)
    rejected.append(candidate)
    save_json_list(REJECTED_CANDIDATES_FILE, rejected)


# ── Math ─────────────────────────────────────────────────────────────────────

def calc_units_won_lost(line_str: str, units: int, result: str) -> float:
    if result in {"push", "void"}:
        return 0.0
    if result == "loss":
        return float(-units)
    line = int(str(line_str).split("@")[0].strip().replace("+", ""))
    if line < 0:
        return round((100 / abs(line)) * units, 3)
    else:
        return round((line / 100) * units, 3)

def needed_to_cover(line_num: float) -> int:
    """Minimum whole-number margin needed to cover, for a FAVOURITE (line_num < 0).

    Kept for callers that only ever deal in favourites. Handicaps are signed (see
    determine_outcome), so prefer `cover_phrase` for anything user-facing: an
    underdog's requirement is not a margin of victory at all, and phrasing it as one
    printed "Needed 7+, won by -3" for a +6.5 dog that comfortably covered.
    """
    return math.ceil(abs(line_num))


def cover_phrase(line_num: float) -> str:
    """Human requirement for a SIGNED handicap: '-1.5' -> 'win by 2+',
    '+6.5' -> 'lose by 6 or less (or win)'."""
    if line_num < 0:
        return f"win by {math.ceil(abs(line_num))}+"
    if line_num > 0:
        tol = math.ceil(line_num) - 1 if float(line_num).is_integer() else math.floor(line_num)
        return f"lose by {tol} or less (or win)"
    return "win outright"

def american_to_implied_prob(line_str: str) -> float:
    """Convert American odds (e.g. '+120', '-110', '+120 @ FanDuel') to implied probability (0–1)."""
    raw = str(line_str).split("@")[0].strip().replace("+", "")
    line = int(raw)
    if line < 0:
        return abs(line) / (abs(line) + 100)
    return 100 / (line + 100)

def determine_outcome(bet_type: str, margin: int, line_num) -> str:
    """Pure function: derive win/push/loss from bet type, actual margin, and line.

    `line_num` for spreads and run lines is **SIGNED, as the bet reads**: a +6.5
    underdog is +6.5, a -1.5 favourite is -1.5. The bet covers when
    ``margin + line_num > 0`` and pushes when it lands exactly on a whole number.

    Previously this compared ``margin > line_num``, which is only correct if the
    favourite's spread is stored *unsigned* — the convention the CLI help text
    documented ("1.5 for -1.5 RL"). Under that scheme every winning underdog
    graded as a LOSS (a +1.5 dog losing by 1 covers, but -1 > 1.5 is False), while
    `needed_to_cover`/`build_context`/`build_cover_check` all independently used
    abs(). Three conventions, one field. Signed is now the single standard, is
    validated at log time, and matches how the bet is actually written.

    Safe to change: picks.json contains no true spread or run-line pick — the four
    `-rl` ids are totals/props misfiled by cmd_log's substring test (see there).
    """
    bt = (bet_type or "").lower()
    if "spread" in bt or "rl" in bt.split() or "run line" in bt:
        covered = margin + line_num
        if covered > 0:
            return "win"
        if covered == 0:                    # only reachable on whole-number lines
            return "push"
        return "loss"
    # Moneyline
    if margin > 0:
        return "win"
    if margin < 0:
        return "loss"
    return "push"


def calc_clv(bet_line: str, closing_line: str) -> float:
    """CLV in percentage POINTS: (closing_implied_prob - bet_implied_prob) * 100.
    Positive = you got a better price than the market settled at = good process.

    Vig-inclusive — the book's hold is baked into both probabilities. Cheap to compute
    from a ONE-SIDED close, which is why it stays the fallback metric. Stored as
    `clv_pct_pts`. See calc_clv_devig for the hold-free version.
    """
    return round((american_to_implied_prob(closing_line) - american_to_implied_prob(bet_line)) * 100, 2)


def calc_clv_devig(bet_line: str, close_two_way: dict, side: str,
                   market: str = "moneyline") -> Optional[float]:
    """CLV as a de-vigged RATIO in percent: (fair_prob / entry_prob - 1) * 100.

    The hold-free metric: `close_two_way` is {side: american_odds} for BOTH sides of
    the closing market, so the overround can be stripped before comparing. Returns
    None when the close isn't two-way or `side` is absent — de-vig is impossible from
    one side alone, and guessing is worse than Unmeasured. Stored as `clv_devig`.

    These two metrics are NOT interchangeable — the ratio form is systematically
    larger in magnitude. They used to share the single `clv` field (cmd_resolve wrote
    percentage points, cmd_backfill_clv wrote this), and clv_stats averaged them into
    one avg_clv, which made that number meaningless. They now live in separate fields
    and are never blended.

    Delegates the actual de-vig to value_engine so there is ONE implementation of the
    headline metric. A local copy here was always multiplicative while the engine
    dispatches power-vs-multiplicative by market (REFERENCE.md §2), so the two would
    have disagreed on exactly the spread/total markets where it matters most.
    """
    if not close_two_way or len(close_two_way) != 2 or side not in close_two_way:
        return None
    try:
        import clv_backfill
        return clv_backfill.realized_clv(close_two_way, side, bet_line, market)
    except Exception:
        return None


def parse_american(value) -> Optional[int]:
    """Best-effort American-odds parse; None when the value isn't odds.

    `closing_line` had no format validation, so free text was written straight into
    it — 'Mets ML +110', 'Spurs +6.5 -110', 'PHI ML -126 @ FanDuel'. Those are not
    parseable as a price, so any CLV derived from them is not reproducible.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        odds = int(value)
    else:
        raw = str(value).split("@")[0].strip().replace("+", "")
        if not re.fullmatch(r"-?\d+", raw):
            return None
        odds = int(raw)
    # American odds are >= 100 in magnitude by definition. Without this, `-11` (a
    # plausible typo for -110) passed validation and produced CLV from an implied
    # probability of 0.09 instead of 0.52 — then counted as a genuine measured close.
    return odds if abs(odds) >= 100 else None


# ── Formatting ────────────────────────────────────────────────────────────────

def fmt_net(n: float) -> str:
    return f"+{n:.3f}u" if n >= 0 else f"{n:.3f}u"

def fmt_roi(r: float) -> str:
    return f"+{r:.1f}%" if r >= 0 else f"{r:.1f}%"

def fmt_clv(c: float) -> str:
    """Format a CLV value (percentage points) with an explicit sign, e.g. '+2.50%'."""
    return f"+{c:.2f}%" if c >= 0 else f"{c:.2f}%"

def fmt_score(s) -> str:
    return f"{s:.1f}/10" if s is not None else "—"

def fmt_record(s: dict) -> str:
    base = f"{s['wins']}-{s['losses']}-{s['pushes']}"
    if s.get("voids"):
        return f"{base} ({s['voids']} void)"
    return base

RESULT_ICON = {"win": "✅ Win", "loss": "❌ Loss", "push": "➡️ Push", "void": "🚫 Void", None: "⏳ Open"}


# ── Context line (two-line Recent Picks format) ───────────────────────────────

def fmt_margin(m) -> str:
    """Render a prop margin for display: integer when whole (2, not 2.0),
    else its decimal (0.5). prop_margin is stored as int-or-1-decimal (see
    prop_margin()), so this just drops the trailing .0 on whole values."""
    return str(int(m)) if float(m).is_integer() else str(m)


def build_context(pick: dict) -> str:
    result = pick.get("result")
    final_score = pick.get("final_score") or ""
    game_margin = pick.get("game_margin")   # actual whole-number game margin (positive = we won)
    line_num = pick.get("line_num")         # the spread/RL number (e.g. 1.5 for -1.5 RL)
    prop_result = pick.get("prop_result")   # e.g. "3/9 from three"
    prop_margin = pick.get("prop_margin")   # actual - threshold (e.g. -1 if needed 4, got 3)
    bet = pick.get("bet", "").lower()

    if result is None:
        return "⏳ Pending"
    if result == "void":
        return prop_result or final_score or "Void / DNP"

    score_prefix = f"{final_score} — " if final_score else ""

    # ── Player prop ──
    if prop_result:
        m = prop_margin if prop_margin is not None else 0
        if result == "win":
            barely = " (barely!)" if abs(m) <= 1 else ""  # sub-1 incl. 0.5 = close call
            return f"Went {prop_result} — hit with {fmt_margin(m)} to spare ✅{barely}"
        else:
            near = " 🔥 Near miss!" if abs(m) <= 1 else ""
            return f"Went {prop_result} — {fmt_margin(abs(m))} short{near}"

    # ── Spread / Run Line ──
    is_spread = line_num is not None and abs(line_num) != 0 and "ml" not in bet
    if is_spread:
        req = cover_phrase(line_num)
        if result == "win":
            won_by = game_margin if game_margin is not None else "?"
            return f"{score_prefix}needed to {req}, finished {won_by:+} ✅" if isinstance(won_by, int) \
                   else f"{score_prefix}needed to {req} ✅"
        else:
            # "how far from covering" is margin + line_num under the signed convention,
            # which works for dogs and favourites alike.
            short_by = (game_margin + line_num) if game_margin is not None else None
            near = " 🔥 Near miss!" if short_by is not None and short_by >= -2 else ""
            finished = f", finished {game_margin:+}" if game_margin is not None else ""
            return f"{score_prefix}needed to {req}{finished}{near}"

    # ── Moneyline ──
    if result == "win":
        won_by = game_margin if game_margin is not None else "?"
        return f"{score_prefix}won outright by {won_by} ✅"
    else:
        lost_by = abs(game_margin) if game_margin is not None else "?"
        near = " 🔥 Near miss!" if game_margin is not None and game_margin >= -1 else ""
        return f"{score_prefix}lost by {lost_by}{near}"


def build_cover_check(pick: dict) -> str:
    result = pick.get("result")
    game_margin = pick.get("game_margin")
    line_num = pick.get("line_num")
    bet = pick.get("bet", "").lower()
    prop_result = pick.get("prop_result")

    if result == "void":
        return pick.get("prop_result") or "Void / DNP"

    if prop_result:
        if result == "win":
            return f"Hit — {pick['prop_result']}"
        return f"Miss — {pick['prop_result']}"

    is_spread = line_num is not None and abs(line_num) != 0 and "ml" not in bet
    if is_spread:
        req = cover_phrase(line_num)
        finished = f"{game_margin:+}" if game_margin is not None else "?"
        return f"Needed to {req}, finished {finished}"

    if result == "win":
        won_by = game_margin if game_margin is not None else "?"
        return f"ML — won outright by {won_by}"
    lost_by = abs(game_margin) if game_margin is not None else "?"
    return f"ML — lost by {lost_by}"


def extract_matchup(bet: str) -> str:
    """Pull 'Team A vs Team B' from bet description."""
    if " vs " in bet.lower():
        idx = bet.lower().index(" vs ")
        left = re.split(r"[\-\+]?\d", bet[:idx])[0].strip()
        right = bet[idx + 4:].strip()
        return f"{left} vs {right}"
    return bet[:38]


# ── Stats calculation ─────────────────────────────────────────────────────────

def model_stats(picks: list) -> dict:
    settled = [p for p in picks if p.get("result") in {"win", "loss", "push"}]
    voids = sum(1 for p in picks if p.get("result") == "void")
    wins = sum(1 for p in settled if p["result"] == "win")
    losses = sum(1 for p in settled if p["result"] == "loss")
    pushes = sum(1 for p in settled if p["result"] == "push")
    units_wagered = sum(p["units"] for p in settled)
    units_net = sum(p.get("units_won_lost") or 0 for p in settled)
    win_pct = (wins / (wins + losses) * 100) if (wins + losses) > 0 else 0.0
    roi = (units_net / units_wagered * 100) if units_wagered > 0 else 0.0
    scores = [p["score"] for p in picks if p.get("score") is not None]
    avg_score = sum(scores) / len(scores) if scores else None
    open_count = sum(1 for p in picks if p.get("result") is None)
    return dict(
        total=len(picks), settled=len(settled), voids=voids,
        wins=wins, losses=losses, pushes=pushes,
        units_wagered=units_wagered, units_net=units_net,
        win_pct=win_pct, roi=roi, avg_score=avg_score, open=open_count,
    )


def model_label(model_id: str, models: list = MODELS) -> str:
    """Short dashboard label for a model id ('v1-trends' -> 'V1'). Unknown ids echo
    back the id rather than being silently mislabeled (the old code defaulted to 'V2')."""
    for m in models:
        if m["id"] == model_id:
            return m["short"]
    return model_id or "?"


def dashboard_summaries(picks: list, models: list = MODELS) -> list:
    """Registry-driven per-model summary rows: each registry entry merged with its
    model_stats(). Order follows the registry; adding a model needs only a MODELS row."""
    rows = []
    for m in models:
        mp = [p for p in picks if p.get("model") == m["id"]]
        clv = clv_stats(mp)
        rows.append({**m, **model_stats(mp),
                     "clv_measured": clv["measured"],
                     "clv_plus_rate": clv["clv_plus_rate"],
                     "avg_clv": clv["avg_clv"]})
    return rows


def clv_value(pick: dict, metric: str = "preferred") -> Optional[float]:
    """Read one CLV metric off a pick. 'devig' | 'pct_pts' | 'preferred'.

    'preferred' = de-vigged when a two-way close was available, else percentage
    points. Callers that report an average MUST pass an explicit metric — mixing the
    two in one mean is the bug this schema exists to prevent.
    """
    if metric == "devig":
        return pick.get("clv_devig")
    if metric == "pct_pts":
        return pick.get("clv_pct_pts")
    dv = pick.get("clv_devig")
    return dv if dv is not None else pick.get("clv_pct_pts")


def is_measured_clv(pick: dict, metric: str = "preferred") -> bool:
    """Measured CLV requires a real fetched close AND a value under `metric`.

    Now also requires `closing_line` to PARSE as American odds. It previously only
    tested truthiness, so six picks carrying a hand-written clv of 0.0 beside
    unparseable free text ('Mets ML +110') counted as Measured — 18% of the measured
    denominator, dragging avg_clv toward zero. GLOSSARY.md already called a placeholder
    +0.00% Unmeasured; this makes the code agree.

    A genuine measured 0.00 (close fetched, price tied the close) IS measured.
    """
    return clv_value(pick, metric) is not None and parse_american(pick.get("closing_line")) is not None


def clv_stats(picks: list) -> dict:
    """CLV process metrics over Measured-CLV picks (Unmeasured excluded). The V3-Value
    model is judged by these, not short-run ROI: CLV+ rate (share that beat the close),
    average CLV, and a per-Primary-Edge-Type breakdown."""
    # Headline stats report the DE-VIGGED metric only. Averaging de-vig and
    # percentage-point values together (the old behaviour) produced a number that was
    # not either metric: the ratio form is systematically larger, so whichever writer
    # ran more often dominated the mean. `avg_clv_pct_pts` is reported alongside, over
    # its own denominator, so the wider-coverage fallback stays visible without
    # contaminating the headline.
    measured = [p for p in picks if is_measured_clv(p, "devig")]
    n = len(measured)
    by_edge: dict = {}
    for p in measured:
        et = p.get("primary_edge_type") or "(unclassified)"
        b = by_edge.setdefault(et, {"n": 0, "clv_plus": 0, "clv_sum": 0.0})
        b["n"] += 1
        b["clv_sum"] += p["clv_devig"]
        if p["clv_devig"] > 0:
            b["clv_plus"] += 1
    for b in by_edge.values():
        b["avg_clv"] = b["clv_sum"] / b["n"]
        b["plus_rate"] = b["clv_plus"] / b["n"] * 100
    clv_plus = sum(1 for p in measured if p["clv_devig"] > 0)
    pct_measured = [p for p in picks if is_measured_clv(p, "pct_pts")]
    return {
        "measured": n,
        "unmeasured": len(picks) - n,
        "clv_plus_rate": (clv_plus / n * 100) if n else None,
        "avg_clv": (sum(p["clv_devig"] for p in measured) / n) if n else None,
        "metric": "devig",
        "measured_pct_pts": len(pct_measured),
        "avg_clv_pct_pts": (sum(p["clv_pct_pts"] for p in pct_measured) / len(pct_measured))
                           if pct_measured else None,
        "by_edge_type": by_edge,
    }


# ── MLB Stats API ─────────────────────────────────────────────────────────────

def extract_bet_team(bet: str) -> str:
    """Extract the team we're betting on from a bet description."""
    parts = re.split(r'\s+(?:ML\b|[+-]?\d+\.?\d*\s+RL\b|[+-]?\d+\.?\d*\s+Spread\b)', bet, maxsplit=1, flags=re.IGNORECASE)
    team = parts[0].strip()
    if not team:
        team = re.split(r'\s+vs\s+', bet, flags=re.IGNORECASE)[0].strip()
    return team


# statsapi.mlb.com is a structured JSON source and is the durable resolution
# source (ADR 0004). Python-urllib's default User-Agent can be WAF-blocked (403)
# from datacenter egress IPs, so we always send a browser UA and retry with
# backoff. A persistent block returns None → the caller leaves the pick open.
_MLB_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _http_get_json(url: str, retries: int = 3, headers: Optional[dict] = None) -> Optional[dict]:
    """GET JSON with a browser User-Agent and exponential backoff. None on failure.

    `headers` are merged on top of the browser User-Agent — used to pass a public
    `x-api-key` to datacenter-tolerant APIs like BettingPros (ADR 0006). Existing
    callers pass nothing and are unaffected.
    """
    req_headers = {"User-Agent": _MLB_UA}
    if headers:
        req_headers.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))  # 1.5s, 3.0s backoff
    host = urllib.parse.urlparse(url).netloc or "API"
    print(f"⚠️  HTTP error from {host} after {retries} attempts: {last_err}", file=sys.stderr)
    return None


def fetch_mlb_schedule(date: str) -> list:
    """Return the list of MLB game dicts for `date` (empty list on failure)."""
    url = f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={date}&hydrate=linescore"
    data = _http_get_json(url)
    if not data:
        return []
    games = []
    for date_entry in data.get("dates", []):
        games.extend(date_entry.get("games", []))
    return games


_TEAM_ABBR_CACHE: Optional[dict] = None


def fetch_mlb_team_abbrevs() -> dict:
    """Map MLB team id → official abbreviation (e.g. 147 → 'NYY', 135 → 'SD').

    The schedule endpoint returns only team id + name, but picks name the opponent by
    abbreviation ("vs SD", "vs TOR"). One cheap /teams call gives the canonical abbrev;
    cached for the process since abbreviations are stable. Returns {} on failure, so the
    finder degrades to name-last-word matching rather than crashing."""
    global _TEAM_ABBR_CACHE
    if _TEAM_ABBR_CACHE is None:
        data = _http_get_json("https://statsapi.mlb.com/api/v1/teams?sportId=1")
        _TEAM_ABBR_CACHE = {
            tm["id"]: tm["abbreviation"]
            for tm in (data or {}).get("teams", [])
            if tm.get("id") and tm.get("abbreviation")
        }
    return _TEAM_ABBR_CACHE


def _game_result_dict(game: dict, team_lower: str) -> dict:
    """Build the standard result dict for a final game, oriented to `team_lower`."""
    home = game["teams"]["home"]["team"]["name"]
    away = game["teams"]["away"]["team"]["name"]
    # Absence must never look like 0. `.get("score", 0)` silently turned a missing
    # score into a real 0-0 final: determine_outcome('ml', 0, ...) -> "push" and
    # prop_outcome(0,'under',8.0) -> "win". An MLB Stats schema change or a dropped
    # hydrate would have graded, saved and pushed an entire slate of fabricated
    # results with no error. Raise instead; callers treat this as "not resolvable
    # yet" and leave the pick open, per the never-guess rule (ADR 0004).
    home_score = game["teams"]["home"].get("score")
    away_score = game["teams"]["away"].get("score")
    if home_score is None or away_score is None:
        raise MissingScoreError(
            f"final game {game.get('gamePk')} is missing a score "
            f"(home={home_score!r}, away={away_score!r}) — refusing to grade"
        )
    # Orient by whole-word match, consistent with the finder gate. Substring
    # orientation silently defaulted an unmatched team to AWAY, flipping the margin
    # sign. An ambiguous team token (e.g. bare "sox", which whole-word-matches both
    # "Boston Red Sox" and "Chicago White Sox") must not be guessed either.
    home_hit, away_hit = _whole_word_in(team_lower, home), _whole_word_in(team_lower, away)
    if home_hit == away_hit:
        raise MissingScoreError(
            f"team {team_lower!r} matches {'both' if home_hit else 'neither'} of "
            f"{away!r}/{home!r} — refusing to guess which side the bet is on"
        )
    our_is_home = home_hit
    our_score = home_score if our_is_home else away_score
    opp_score = away_score if our_is_home else home_score
    away_abbr = game["teams"]["away"]["team"].get("abbreviation", away[:3].upper())
    home_abbr = game["teams"]["home"]["team"].get("abbreviation", home[:3].upper())
    return {
        "home": home, "away": away,
        "our_score": our_score, "opp_score": opp_score,
        "margin": our_score - opp_score,
        "total_runs": home_score + away_score,
        "final_score": f"{away_abbr} {away_score}, {home_abbr} {home_score}",
        "status": game.get("status", {}).get("detailedState", ""),
        "game_pk": game.get("gamePk"),
    }


def fetch_mlb_result(date: str, team_name: str) -> Optional[dict]:
    """
    Query MLB Stats API for a final game result on `date` involving `team_name`.
    Returns a result dict (incl. game_pk and total_runs) or None if not found / not final.
    """
    team_lower = team_name.lower()
    # Whole-word, not substring. The substring form matched "Sox" against BOTH Boston
    # and Chicago (first one in the schedule won) and "rays" inside "G-rays-on".
    # find_mlb_game_for_bet was hardened with _whole_word_in after that mis-resolution;
    # this moneyline/run-line finder was missed.
    matches = [g for g in fetch_mlb_schedule(date)
               if _whole_word_in(team_lower, g["teams"]["home"]["team"]["name"])
               or _whole_word_in(team_lower, g["teams"]["away"]["team"]["name"])]
    if not matches:
        return None
    # Doubleheader: the bet names only a team, so which game it refers to is genuinely
    # unknown. Resolving against whichever finished first is a guess — and grading a
    # bet against the wrong game is the failure class this module exists to prevent.
    # Leave it for manual resolution instead.
    if len(matches) > 1:
        print(f"⚠️  {len(matches)} games for {team_name!r} on {date} (doubleheader) — "
              f"cannot tell which the bet refers to; resolve manually", file=sys.stderr)
        return None
    game = matches[0]
    if "Final" not in game.get("status", {}).get("detailedState", ""):
        return None  # not final yet
    try:
        return _game_result_dict(game, team_lower)
    except MissingScoreError as e:
        print(f"⚠️  {e}", file=sys.stderr)
        return None


def fetch_mlb_boxscore(game_pk) -> Optional[dict]:
    """Fetch the boxscore JSON for a gamePk. None on failure."""
    return _http_get_json(f"https://statsapi.mlb.com/api/v1/game/{game_pk}/boxscore")


# ── Bet classification & prop resolution (ADR 0004) ─────────────────────────────

# stat keyword → (boxscore stat group, statKey). Pitcher strikeouts come from the
# pitching group, NOT batting.strikeOuts. Add new prop types here only.
PROP_STAT_MAP = {
    # Both singular and plural forms are listed because matching is whole-word
    # (\bstrikeout\b does NOT match "strikeouts"), see _stat_keyword_in.
    "strikeouts": ("pitching", "strikeOuts"),
    "strikeout": ("pitching", "strikeOuts"),
    # "Ks"/"K" shorthand. No pick in picks.json uses it today — they all spell
    # "strikeouts" — but the V1/V2 skills write "Under 5.5 Ks" in their own prose, so
    # the phrasing is one --bet away from classify_bet returning "ml" and the pick
    # being graded on GAME MARGIN instead of the pitcher's K total.
    "ks": ("pitching", "strikeOuts"),
    "k": ("pitching", "strikeOuts"),
    # Pitcher "outs recorded" (= innings pitched × 3). Whole-word matching means
    # \bouts\b never fires inside "strikeouts" (no boundary in "strike-outs"), and
    # "outs recorded" is checked before bare "outs" (keys sorted longest-first).
    "outs recorded": ("pitching", "outs"),
    "outs": ("pitching", "outs"),
    "total bases": ("batting", "totalBases"),
    "rbi": ("batting", "rbi"),
    "hits": ("batting", "hits"),
    "hit": ("batting", "hits"),
    # Walks map to the BATTING group: retail "walks" props are almost always batter
    # walks (e.g. "Mookie Betts Over 0.5 walks"). Pitcher-walk props are rare; if added
    # they need a distinct keyword mapping to ("pitching", "baseOnBalls").
    "walks": ("batting", "baseOnBalls"),
    "walk": ("batting", "baseOnBalls"),
    "stolen bases": ("batting", "stolenBases"),
    "stolen base": ("batting", "stolenBases"),
    "home runs": ("batting", "homeRuns"),
    "home run": ("batting", "homeRuns"),
    "doubles": ("batting", "doubles"),
    "double": ("batting", "doubles"),
    "runs": ("batting", "runs"),
    "run": ("batting", "runs"),
}

# NBA stat keyword → (boxscore stat group, statKey). Issues #24 (points) + #25
# (rebounds, assists, three-pointers made, steals, blocks, and the PRA combo).
# All group/key values are SYNTHETIC: the ESPN adapter (adapt_espn_nba_boxscore)
# produces the sport-agnostic shape stats["scoring"][<key>] from the parallel
# labels/stats arrays, so resolve_prop_value works unchanged. (ESPN's own
# statistics[].name is null; see adapter comment.) Everything is emitted under the
# single synthetic "scoring" group for simplicity — the key disambiguates the stat.
#
# COMBO (PRA): the stat_key is a TUPLE of component keys. resolve_prop_value sums
# the components (issue #25). It is NOT a separate boxscore key — there is no "PRA"
# column in ESPN's boxscore; PRA is defined as points+rebounds+assists summed.
# If ANY component is missing, resolve_prop_value returns a reason → pick left OPEN.
NBA_PROP_STAT_MAP = {
    "points": ("scoring", "points"),
    "point": ("scoring", "points"),
    "pts": ("scoring", "points"),
    "rebounds": ("scoring", "rebounds"),
    "rebound": ("scoring", "rebounds"),
    "reb": ("scoring", "rebounds"),
    "assists": ("scoring", "assists"),
    "assist": ("scoring", "assists"),
    "ast": ("scoring", "assists"),
    # Three-pointers made. ESPN's 3PT column is "made-attempted" (e.g. "7-12"); the
    # adapter parses the MADE integer (before the dash) and stores it here.
    "three pointers made": ("scoring", "threes"),
    "three pointers": ("scoring", "threes"),
    "three-pointers made": ("scoring", "threes"),
    "threes made": ("scoring", "threes"),
    "threes": ("scoring", "threes"),
    "3pm": ("scoring", "threes"),
    "3pt": ("scoring", "threes"),
    "steals": ("scoring", "steals"),
    "steal": ("scoring", "steals"),
    "stl": ("scoring", "steals"),
    "blocks": ("scoring", "blocks"),
    "block": ("scoring", "blocks"),
    "blk": ("scoring", "blocks"),
    # PRA combo — resolved by SUMMING the component keys (see resolve_prop_value).
    "points+rebounds+assists": ("scoring", ("points", "rebounds", "assists")),
    "pts+reb+ast": ("scoring", ("points", "rebounds", "assists")),
    "pra": ("scoring", ("points", "rebounds", "assists")),
}

# NFL stat keyword → (stat group, statKey), issue #107. Group/key names follow ESPN's NFL
# boxscore categories (passing / rushing / receiving), but NOTHING resolves NFL props
# yet: there is no NFL Player Prop Source, so this map is registered only for
# classification and close capture (see UNRESOLVED_PROP_STAT_MAPS), and auto-resolve
# still leaves every NFL prop open for manual grading.
#
# Keywords are deliberately multi-word ("passing yards", never bare "yards" or "rush"):
# matching is whole-word, and a bare "rush" would fire inside a name like Cooper Rush.
#
# COMBO: rushing + receiving yards is a summed tuple, like NBA PRA. It is mapped so the
# longest match wins — without it, "rushing + receiving yards" and "rushing and receiving
# yards" both contain the single-stat keyword "receiving yards", and the "and" phrasing
# would silently match the receiving-yards market.
NFL_PROP_STAT_MAP = {
    "passing yards": ("passing", "passingYards"),
    "passing yds": ("passing", "passingYards"),
    "pass yards": ("passing", "passingYards"),
    "pass yds": ("passing", "passingYards"),
    "passing attempts": ("passing", "passingAttempts"),
    "pass attempts": ("passing", "passingAttempts"),
    "passing completions": ("passing", "completions"),
    "pass completions": ("passing", "completions"),
    "completions": ("passing", "completions"),
    "rushing yards": ("rushing", "rushingYards"),
    "rushing yds": ("rushing", "rushingYards"),
    "rush yards": ("rushing", "rushingYards"),
    "rush yds": ("rushing", "rushingYards"),
    "rushing attempts": ("rushing", "rushingAttempts"),
    "rush attempts": ("rushing", "rushingAttempts"),
    "carries": ("rushing", "rushingAttempts"),
    "receiving yards": ("receiving", "receivingYards"),
    "receiving yds": ("receiving", "receivingYards"),
    "rec yards": ("receiving", "receivingYards"),
    "rec yds": ("receiving", "receivingYards"),
    "receptions": ("receiving", "receptions"),
    "rushing + receiving yards": ("scrimmage", ("rushingYards", "receivingYards")),
    "rushing+receiving yards": ("scrimmage", ("rushingYards", "receivingYards")),
    "rushing and receiving yards": ("scrimmage", ("rushingYards", "receivingYards")),
    "rush + rec yards": ("scrimmage", ("rushingYards", "receivingYards")),
    "rush+rec yards": ("scrimmage", ("rushingYards", "receivingYards")),
}


# ── Player Prop Source seam (GLOSSARY.md: "Player Prop Source") ───────────────────
# A per-sport adapter that supplies everything needed to settle a Player Prop from a
# finished game, behind one small interface. The resolver looks the source up by sport
# and runs ONE shared path regardless of sport — so adding a sport is registering a
# source, not adding a branch. ADR 0004/0005 (classify-before-resolve, never-guess,
# ESPN boxscore adaptation) all live BEHIND this seam, unchanged.
class ResolvedGame(NamedTuple):
    """A located final game for a bet. `ref` is an OPAQUE handle (MLB gamePk, NBA
    event id) — the resolver never inspects it; it hands `ref` straight back to the
    SAME source's fetch_boxscore. This is why the gamePk-vs-game_id difference never
    reaches shared code."""
    ref: object
    final_score: str


class PlayerPropSource(NamedTuple):
    """Per-sport Player Prop adapter.
      find_game(date, bet) -> ResolvedGame | None   (locate the final game)
      fetch_boxscore(ref)  -> boxscore | None        (sport-agnostic per-player shape:
                                  teams.<side>.players[*].{person.fullName, stats.<group>.<key>})
      stat_map: stat-keyword -> (group, key) for this sport
    On any failure the callables return None and the resolver leaves the pick OPEN."""
    find_game: object
    fetch_boxscore: object
    stat_map: dict


def _whole_word_in(phrase: str, text: str) -> bool:
    """
    True if `phrase` appears in `text` on word boundaries (case-insensitive).
    Plain substring matching silently collides with longer words — `walk` ⊂
    "Walker", `run` ⊂ "Bruno", `hit` ⊂ "White", and (the bug this guards) team
    last word `rays` ⊂ "Grayson". Word boundaries make `\\brays\\b` not match
    "grayson", so a Rays game can't masquerade as Grayson Rodriguez's game.
    """
    return re.search(rf'\b{re.escape(phrase)}\b', text, flags=re.IGNORECASE) is not None


def _stat_keyword_in(kw: str, text: str) -> bool:
    """Whole-word match for a stat keyword (see _whole_word_in for the why)."""
    return _whole_word_in(kw, text)


# A "+" joining stat WORDS ("Hits+Runs+RBIs", "Runs + RBIs") marks a COMBINED stat —
# a sum of components the single-stat resolver would silently grade as just one of
# them (a confident wrong result). The "N+" line form ("2+ Total Bases") is digit-
# then-plus, so it does NOT match (letter required on both sides of the "+").
_COMBINED_STAT_RE = re.compile(r'[a-z]\s*\+\s*[a-z]', re.IGNORECASE)


def _is_combined_stat(bet: str) -> bool:
    """True if `bet` names a combined (summed) stat the inline grader must not score
    as a single component. Such props are left OPEN for manual review, never guessed."""
    return bool(_COMBINED_STAT_RE.search(bet or ""))


def classify_bet(pick: dict) -> str:
    """Return 'prop', 'total', 'spread', 'rl', or 'ml'. Uses bet_type when present,
    else infers from the bet text."""
    bt = (pick.get("bet_type") or "").lower()
    if bt in ("prop", "total", "spread", "rl", "ml"):
        return bt
    bet = pick.get("bet", "")
    low = bet.lower()
    if "rl" in low.split() or "run line" in low:
        return "rl"
    # Game total. Anchoring on `^(over|under)` alone missed every real game total in
    # picks.json (0 of 8 matched) — they read "Twins @ Cubs Under 8 (game total)",
    # "Padres @ Dodgers Under 8 runs", "CLE @ PHI Under 7.0". Those fell through to
    # the moneyline branch and were graded on game_margin, which is exactly the
    # ADR 0004 mis-resolution class. Match a matchup-style total too, but only when
    # no player-prop stat keyword is present so real props keep their own path.
    if re.match(r'^\s*(over|under)\b', low):
        return "total"
    if "game total" in low:                       # explicit marker wins outright
        return "total"
    # Otherwise the discriminator is WHERE the matchup separator sits relative to the
    # Over/Under. A game total names both teams first — "Padres @ Dodgers Under 8 runs".
    # A player prop names a person first and the matchup after — "Aaron Nola Under 4.5
    # Ks vs NYM". A plain stat-keyword test cannot tell these apart, because "runs" is
    # itself a stat: that is why 3 game totals were still landing on the prop path.
    # Parentheticals are stripped first so "(King vs Ohtani)" / "(PHI vs NYM)" colour
    # neither side.
    _depar = re.sub(r'\([^)]*\)', ' ', low)
    _ou = re.search(r'\b(over|under)\s*\d', _depar)
    if _ou and re.search(r'(\s@\s|\bvs\.?\b|/)', _depar[:_ou.start()]):
        return "total"
    # Player prop: a mapped stat keyword + a side (Over/Under or N+). Use the
    # sport-appropriate stat map so NBA points props classify as prop, not ml.
    # NOTE: classification reads the GLOBAL PROP_SOURCES (via _stat_map_for_sport),
    # not any `sources` registry injected into cmd_auto_resolve. In production these
    # are the same object, so there is no divergence; an injected source with a
    # non-standard stat_map would be honored for resolution but not classification.
    stat_map = _stat_map_for_sport(pick.get("sport", ""))
    if any(_stat_keyword_in(k, low) for k in stat_map) and re.search(r'\b(over|under)\b|\d+\+', low):
        return "prop"
    # Explicit moneyline marker beats any number in the text. Without this the spread
    # test below fires on the PRICE — "Yankees ML -150", "Mets ML +110" and
    # "Brewers ML (-125)" all classified as spread, and since cmd_log now PERSISTS
    # bet_type, that misclassification would have been baked into picks.json where it
    # can never be re-inferred.
    if re.search(r'\bml\b|\bmoneyline\b|\bmoney line\b', low):
        return "ml"
    # Point spread: a signed handicap attached to the side, e.g. "Spurs +6.5 vs OKC",
    # "Chiefs -3". There was no spread branch at all before, so these fell through to
    # `ml` — and determine_outcome's moneyline path ignores line_num entirely, so any
    # spread that covered without winning outright graded as a LOSS (and any favourite
    # that won without covering graded as a WIN).
    #
    # Parentheticals are dropped so a bare parenthesised price "(-125)" isn't read as a
    # handicap, and |value| must be < 100: real spreads/run lines are single- or
    # low-double-digit, while American odds are >= 100 by definition. That keeps a
    # stray unmarked price from manufacturing a spread.
    _nopar = re.sub(r'\([^)]*\)', ' ', bet)
    if not re.search(r'\b(over|under)\b', low):
        for m in re.finditer(r'(?<![\w.])([+-]\d+(?:\.\d+)?)\b', _nopar):
            if abs(float(m.group(1))) < 100:
                return "spread"
    return "ml"


def _model_abbrev(model: str) -> str:
    """Model tag for the pick id: 'v1-trends' -> 'v1', 'v3-value' -> 'v3'.

    Was `"v1" if "v1" in model else "v2"`, which stamped V3-Value picks as **v2**.
    Since the id is {date}-{sport}-{model}-{team}-{btype}, a V2 and a V3 pick on the
    same team/date/type collided on one id — and cmd_resolve takes the *first* match
    while clv_backfill keys by id, so the wrong pick got resolved and the CLV landed
    on the wrong row. Latent only because V3 is gated off (ADR 0007).
    """
    m = re.search(r'\bv(\d+)\b', (model or "").lower())
    return f"v{m.group(1)}" if m else "v1"


def clean_player_name(s: str) -> str:
    """
    Strip structural annotations from a raw prop player segment, BEFORE
    normalization. Pure: no I/O, no team-name list (those go stale seasonally).

    Removes:
      - parenthetical/bracketed segments: ``(...)`` and ``[...]``
      - sportsbook suffixes: everything from an ``@`` onward (e.g. ``@ FanDuel``)

    Whatever leading name tokens remain are returned (still un-normalized);
    callers pass the result through ``_normalize_name`` for matching.
    """
    s = re.sub(r'\([^)]*\)', ' ', s)   # parenthetical segments
    s = re.sub(r'\[[^\]]*\]', ' ', s)  # bracketed segments
    s = s.split('@')[0]                # drop sportsbook suffix and anything after
    return re.sub(r'\s+', ' ', s).strip()


def _normalize_name(s: str) -> str:
    """Lowercase, strip accents and punctuation for name matching."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z\s]', '', s.lower()).strip()


# A side word followed by its threshold: "Over 11.5", "UNDER 7", "Under 8.5". The
# lookahead refuses a vulgar-fraction form ("Under 8½"), which would otherwise parse as
# 8.0, a different bet; such text has no threshold and the pick stays open.
_SIDE_THRESHOLD_RE = re.compile(r'\b(over|under)\s*(\d+(?:\.\d+)?)(?!\.?[\d½¼¾])', re.IGNORECASE)
_NPLUS_RE = re.compile(r'(\d+(?:\.\d+)?)\+')


def parse_bet_threshold(bet: str) -> Optional[dict]:
    """Side and threshold as the BET TEXT states them, or None if absent or ambiguous.

    Returns {side, threshold, start, accepts}: `start` is where the side/threshold
    token begins (the player segment is everything before it) and `accepts` is the set
    of `line_num` values that agree with this text.

    The bet text is the source of truth for the threshold, not `line_num`. The nightly
    resolver wrote odds and game margins into `line_num` on props and totals (issue
    #113: Ace Bailey "Over 11.5 Points" carries line_num -108), and grading against
    that value makes every Over a WIN and every Under a LOSS.

    "N+" means at least N, i.e. Over N-0.5, and accepts a line_num of N or N-0.5.
    Ambiguous means two different side/threshold pairs ("Under 5.5 ... (moved from
    Under 6.5)") or both an N+ and an Over/Under form; the caller then leaves the pick
    open rather than choosing one.
    """
    bet = bet or ""
    # An "N+" inside a parenthetical is commentary ("(steam at 3+ books)"), not the line.
    parens = [m.span() for m in re.finditer(r'\([^)]*\)', bet)]
    nplus_hits = [m for m in _NPLUS_RE.finditer(bet)
                  if not any(a <= m.start() < b for a, b in parens)]
    nplus = {float(m.group(1)) for m in nplus_hits}
    pairs = [(m.group(1).lower(), float(m.group(2)), m.start())
             for m in _SIDE_THRESHOLD_RE.finditer(bet)]
    if nplus and pairs:
        return None
    if nplus:
        if len(nplus) != 1:
            return None
        n = nplus.pop()
        return {"side": "over", "threshold": n - 0.5,
                "start": nplus_hits[0].start(), "accepts": (n, n - 0.5)}
    if len({(side, value) for side, value, _ in pairs}) != 1:
        return None
    side, value, start = pairs[0]
    return {"side": side, "threshold": value, "start": start, "accepts": (value,)}


def line_num_agrees(parsed: dict, line_num) -> bool:
    """True when `line_num` is absent or equals a threshold the bet text allows."""
    if line_num is None:
        return True
    try:
        ln = float(line_num)
    except (TypeError, ValueError):
        return False
    return any(abs(ln - a) < 1e-9 for a in parsed["accepts"])


def extract_prop(bet: str, line_num, stat_map: dict = PROP_STAT_MAP) -> Optional[dict]:
    """
    Parse a player prop. Returns {player, stat_group, stat_key, side, threshold}
    or None if any component can't be resolved (caller then skips — never guesses).

    The side and threshold come from the bet text (parse_bet_threshold). `line_num` is
    only a cross-check: when present it must equal the text's threshold, otherwise this
    returns None and the pick stays OPEN (issue #113). When absent, the text is used.

    `stat_map` is the sport's stat-keyword → (group, key) map, supplied by the pick's
    Player Prop Source (the resolver passes src.stat_map). Defaults to the MLB map for
    direct/unit-test callers; the resolution path always passes an explicit map.
    Return shape is unchanged so downstream callers are untouched.
    """
    low = bet.lower()
    # Side + threshold from the TEXT. "N+" means at least N → Over (N-0.5).
    parsed = parse_bet_threshold(bet)
    if parsed is None or not line_num_agrees(parsed, line_num):
        return None
    side, threshold = parsed["side"], parsed["threshold"]
    player_cut = bet[:parsed["start"]]
    # Stat: first mapped keyword present (check multiword keys before single).
    stat_group = stat_key = None
    matched_kw = None
    for kw in sorted(stat_map, key=len, reverse=True):
        if _stat_keyword_in(kw, low):
            stat_group, stat_key = stat_map[kw]
            matched_kw = kw
            break
    if not stat_key:
        return None
    # Combined-stat guard: a "+" joining stat words ("Hits+Runs+RBIs") is a SUM. If the
    # map resolved it to a proper combo (tuple stat_key, e.g. NBA PRA) we sum and resolve.
    # But if it resolved to a SINGLE component (str), grading it would be a confident wrong
    # result → refuse, so the caller leaves the pick OPEN for manual review.
    if _is_combined_stat(bet) and not isinstance(stat_key, (tuple, list)):
        return None
    # The stat keyword can appear BEFORE the side ("Aranda Total Bases Over 1.5"),
    # which leaves it inside the player segment. Strip it (whole-word, so a stat
    # that is a substring of a surname — walks⊂Walker — never damages the name).
    player_cut = re.sub(rf'\b{re.escape(matched_kw)}\b', ' ', player_cut, flags=re.IGNORECASE)
    # Strip structural annotations (parentheticals/brackets, @sportsbook suffix)
    # BEFORE accent/punctuation normalization so annotated props still match.
    player = _normalize_name(clean_player_name(player_cut))
    if not player:
        return None
    return {"player": player, "stat_group": stat_group, "stat_key": stat_key,
            "side": side, "threshold": threshold}


# Sentinel reason returned when a rostered player recorded NO stats in ANY group
# (a did-not-play / scratch). The caller voids the prop (stake refunded) instead of
# leaving it open forever. Distinct from "played another role", which is left open.
PROP_DNP = "player did not play (no stats recorded — void/refund)"


def resolve_prop_value(box: dict, player_norm: str, stat_group: str, stat_key):
    """
    Find `player_norm` (matched on last name) across both teams in the boxscore and
    return their stat value. Returns (value, None) on success, or (None, reason) on
    failure — including a same-last-name collision, which is skipped not guessed.
    A did-not-play returns (None, PROP_DNP) so the caller can void rather than skip.

    `stat_key` may be a single key (str) OR a tuple/list of component keys for a
    COMBO prop (e.g. NBA PRA = points+rebounds+assists). For a combo we SUM the
    component values; if ANY component is missing the pick is left OPEN (returns a
    reason), never partial-guessed. This keeps prop_outcome generic and unchanged.
    """
    target_last = player_norm.split()[-1]
    matches = []
    for side in ("away", "home"):
        for pdata in box.get("teams", {}).get(side, {}).get("players", {}).values():
            full = _normalize_name(pdata.get("person", {}).get("fullName", ""))
            if full and full.split()[-1] == target_last:
                matches.append((full, pdata))
    if not matches:
        return None, f"player '{player_norm}' not found in boxscore"
    if len(matches) > 1:
        # Disambiguate by full normalized name if exactly one is an exact match.
        exact = [m for m in matches if m[0] == player_norm]
        if len(exact) == 1:
            matches = exact
        else:
            return None, f"ambiguous last name '{target_last}' ({len(matches)} players)"
    pdata = matches[0][1]
    all_stats = pdata.get("stats", {})
    stats = all_stats.get(stat_group, {})
    if not stats:
        # Empty requested group. If EVERY group is empty the player didn't appear
        # (scratch/DNP) → void. If another group has data they played a different
        # role → leave open for manual review (a real game must never be voided).
        if not any(all_stats.values()):
            return None, PROP_DNP
        return None, f"no {stat_group} stats for player (played another role?)"
    # Combo prop: sum the component keys, leaving the pick OPEN if any are missing.
    if isinstance(stat_key, (tuple, list)):
        total = 0
        for key in stat_key:
            if key not in stats:
                return None, f"combo component {stat_group}.{key} missing (left open, not guessed)"
            total += stats[key]
        return total, None
    if stat_key not in stats:
        return None, f"no {stat_group}.{stat_key} stat for player (did not play that role?)"
    return stats[stat_key], None


def prop_outcome(actual, side: str, threshold: float) -> str:
    """win/loss/push for an Over/Under prop given the actual stat value."""
    if actual == threshold:
        return "push"
    if side == "over":
        return "win" if actual > threshold else "loss"
    return "win" if actual < threshold else "loss"


def prop_margin(value, threshold):
    """Signed margin (value - threshold) for a resolved prop.

    Returns an int when the difference is a whole number (e.g. 8 vs 6.0 -> 2),
    otherwise the difference rounded to one decimal (e.g. 28 vs 27.5 -> 0.5).
    The bug this replaces gated integer formatting on whether `value` was whole
    rather than whether the *difference* was whole, truncating a real 0.5 margin
    (28 vs 27.5) to 0.
    """
    diff = value - threshold
    if float(diff).is_integer():
        return int(diff)
    return round(diff, 1)


def find_mlb_game_for_bet(date: str, bet: str) -> Optional[dict]:
    """Find the final game on `date` whose home/away team appears in `bet`. None if
    none/not final. Matches on either the team-name last word ("Pirates", "Rockies")
    OR the official abbreviation ("vs SD", "vs TOR") — picks use both forms."""
    low = bet.lower()
    abbrevs = None  # fetched lazily, only when a team dict lacks an inline abbreviation
    for game in fetch_mlb_schedule(date):
        home_team = game["teams"]["home"]["team"]
        away_team = game["teams"]["away"]["team"]
        home = home_team["name"]
        away = away_team["name"]
        # Match keys: each team's distinctive last word + its official abbreviation.
        # Whole-word, not substring: "rays" must not match inside "Grayson" — a
        # substring match grabbed the wrong game (DET@TAM) and mis-resolved the prop.
        keys = [home.split()[-1], away.split()[-1]]
        for team in (home_team, away_team):
            abbr = team.get("abbreviation")
            if abbr is None:                    # real schedule omits it → use the id map
                if abbrevs is None:
                    abbrevs = fetch_mlb_team_abbrevs()
                abbr = abbrevs.get(team.get("id"))
            if abbr:
                keys.append(abbr)
        if any(_whole_word_in(k, low) for k in keys):
            # Do NOT keep scanning past a non-final game: on a doubleheader that would
            # silently resolve the bet against whichever game happened to finish first.
            # The bet names only teams, so the correct game is unknowable here.
            if "Final" not in game.get("status", {}).get("detailedState", ""):
                return None
            try:
                return _game_result_dict(game, home.lower())
            except MissingScoreError as e:
                print(f"⚠️  {e}", file=sys.stderr)
                return None
    return None


def _mlb_find_game(date: str, bet: str) -> Optional[ResolvedGame]:
    """MLB Player Prop Source `find_game`: locate the final MLB game for a bet and
    project it to the opaque-handle ResolvedGame the resolver consumes (ref = gamePk).
    The rich game-line finder (find_mlb_game_for_bet) is reused unchanged for the
    MLB game-line paths; here we keep only what a prop needs."""
    g = find_mlb_game_for_bet(date, bet)
    if g is None:
        return None
    return ResolvedGame(ref=g["game_pk"], final_score=g["final_score"])


def _nba_find_game(date: str, bet: str) -> Optional[ResolvedGame]:
    g = find_nba_game_for_bet(date, bet)
    if g is None:
        return None
    return ResolvedGame(ref=g["game_id"], final_score=g["final_score"])


# ── NBA Player Prop resolution (ADR 0005, ESPN hidden API) ──────────────────────
# Source: ESPN hidden API (site.api.espn.com) — no key, no special headers, reuses
# the shared _http_get_json client (browser UA + retry/backoff). A persistent block
# returns None → the caller leaves the pick OPEN (never guesses), identical to MLB.

def _espn_nba_scoreboard(date: str) -> list:
    """
    Return the list of ESPN NBA event dicts for `date` (YYYY-MM-DD).
    ESPN scoreboard expects YYYYMMDD (no dashes) — we convert. Empty list on failure.
    """
    espn_date = date.replace("-", "")
    url = (f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
           f"?dates={espn_date}")
    data = _http_get_json(url)
    if not data:
        return []
    return data.get("events", [])


def find_nba_game_for_bet(date: str, bet: str) -> Optional[dict]:
    """
    Find the final NBA game on `date` whose home/away team name appears in `bet`.
    Returns a result dict with `game_id` and `final_score`, or None if none found /
    not final. Analogous to find_mlb_game_for_bet.
    """
    low = bet.lower()
    for event in _espn_nba_scoreboard(date):
        comps = event.get("competitions", [])
        if not comps:
            continue
        competitors = comps[0].get("competitors", [])
        by_side = {}
        for c in competitors:
            team = c.get("team", {})
            by_side[c.get("homeAway")] = {
                "name": team.get("displayName", ""),
                "abbr": team.get("abbreviation", ""),
                # No "0" default — same never-guess rule as the MLB path. A missing
                # ESPN score must surface as absent, not be recorded as a real 0.
                "score": c.get("score"),
            }
        home, away = by_side.get("home"), by_side.get("away")
        if not home or not away:
            continue
        # Match on the distinctive last word of each team name (e.g. "celtics").
        home_hit = home["name"] and home["name"].split()[-1].lower() in low
        away_hit = away["name"] and away["name"].split()[-1].lower() in low
        if not (home_hit or away_hit):
            continue
        status = event.get("status", {}).get("type", {}).get("name", "")
        if status != "STATUS_FINAL":
            return None  # game not yet final
        # Render absence as "?" rather than a fabricated 0. This string is display-only
        # (NBA props resolve from the boxscore), so a missing score must look missing.
        _s = lambda v: "?" if v is None else v
        return {
            "game_id": event.get("id"),
            "final_score": f"{away['abbr']} {_s(away['score'])}, {home['abbr']} {_s(home['score'])}",
        }
    return None


def adapt_espn_nba_boxscore(summary: dict) -> dict:
    """
    Adapt an ESPN NBA summary response into the SAME sport-agnostic per-player shape
    the MLB resolver consumes — a `teams.<side>.players` map of records, each with
    `person.fullName` and `stats.<group>.<key>` — so resolve_prop_value / prop_outcome
    stay source-agnostic and shared across both sports.

    ESPN shape (self-annealed against the live endpoint 2026-05-30):
      summary["boxscore"]["players"]  → list of TWO team blocks
        block["statistics"][0]["labels"] → parallel label array, e.g.
          ["MIN","PTS","FG","3PT","FT","REB","AST","STL","BLK", ...]
        block["statistics"][0]["athletes"][i]["athlete"]["displayName"]
        block["statistics"][0]["athletes"][i]["stats"]  → parallel value array
      NOTE: ESPN's statistics[].name is null (NOT a real group name like "scoring"),
      so we do NOT key off it. We index the value array by each label's POSITION and
      emit values under the SYNTHETIC group "scoring" with keys NBA_PROP_STAT_MAP
      points at. DNP players have stats == [] and are skipped (empty stats group →
      resolve_prop_value returns a reason, never guesses).

    Label → synthetic key mapping (issues #24 + #25):
      PTS → points, REB → rebounds, AST → assists, STL → steals, BLK → blocks.
      3PT → threes: this column is "made-attempted" (e.g. "7-12"), NOT a bare int —
      we parse the MADE value (the integer before the dash). All others are bare ints.
      A label absent from a given boxscore simply omits that key for those players,
      so a prop on a missing stat is left OPEN by resolve_prop_value (never guessed).
    """
    # label → (synthetic key, is the value a "made-attempted" string?)
    LABEL_MAP = {
        "PTS": ("points", False),
        "REB": ("rebounds", False),
        "AST": ("assists", False),
        "STL": ("steals", False),
        "BLK": ("blocks", False),
        "3PT": ("threes", True),  # "made-attempted", parse the made integer
    }
    box = summary.get("boxscore", {})
    team_blocks = box.get("players", [])
    teams = {"away": {"players": {}}, "home": {"players": {}}}
    # ESPN lists home team first in boxscore.players; map index→side accordingly.
    # (Orientation does not affect resolution — resolve_prop_value scans both sides.)
    for idx, block in enumerate(team_blocks):
        side = "home" if idx == 0 else "away"
        stat_sets = block.get("statistics", [])
        if not stat_sets:
            continue
        stat_set = stat_sets[0]
        labels = stat_set.get("labels", [])
        # Resolve the column index of each label we care about that is present.
        col_idx = {}
        for label, (key, _made_att) in LABEL_MAP.items():
            try:
                col_idx[label] = labels.index(label)
            except ValueError:
                pass  # label absent → that stat omitted; prop on it left OPEN
        for i, ath in enumerate(stat_set.get("athletes", [])):
            full = ath.get("athlete", {}).get("displayName", "")
            vals = ath.get("stats", [])
            if not full or not vals:
                continue  # DNP / missing → leave out; resolver leaves pick open
            scoring = {}
            for label, pos in col_idx.items():
                if pos >= len(vals):
                    continue
                key, made_att = LABEL_MAP[label]
                raw = vals[pos]
                try:
                    if made_att:
                        # "7-12" → 7 (made). Take the integer before the dash.
                        scoring[key] = int(str(raw).split("-")[0])
                    else:
                        scoring[key] = int(raw)
                except (ValueError, TypeError):
                    continue  # unparseable cell → omit that key, never guess
            if not scoring:
                continue
            teams[side]["players"][f"{side}-{i}"] = {
                "person": {"fullName": full},
                "stats": {"scoring": scoring},
            }
    return {"teams": teams}


def fetch_nba_boxscore(game_id) -> Optional[dict]:
    """
    Fetch the ESPN NBA summary for `game_id` and adapt it into the sport-agnostic
    boxscore shape. None on failure (caller leaves the pick open).
    """
    url = (f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
           f"?event={game_id}")
    summary = _http_get_json(url)
    if summary is None:
        return None
    return adapt_espn_nba_boxscore(summary)


# Registry of Player Prop Sources, keyed by uppercase sport. MLB's fetch_boxscore is
# effectively identity — the MLB Stats API already returns the sport-agnostic
# teams.<side>.players[*].{person,stats} shape. NBA's source adapts ESPN's summary.
PROP_SOURCES = {
    "MLB": PlayerPropSource(
        find_game=_mlb_find_game,
        fetch_boxscore=fetch_mlb_boxscore,
        stat_map=PROP_STAT_MAP,
    ),
    "NBA": PlayerPropSource(
        find_game=_nba_find_game,
        fetch_boxscore=fetch_nba_boxscore,
        stat_map=NBA_PROP_STAT_MAP,
    ),
}


# Stat maps for sports whose props can be classified and closed (CLV) but NOT yet
# auto-resolved, because no Player Prop Source exists for them. A prop in one of these
# sports classifies as "prop", and cmd_auto_resolve then leaves it open ("no Player Prop
# Source") — it can never fall through to a game-line path. Issue #107.
UNRESOLVED_PROP_STAT_MAPS = {
    "NFL": NFL_PROP_STAT_MAP,
}


def _stat_map_for_sport(sport: str, sources: Optional[dict] = None) -> dict:
    """Stat-keyword map for a sport.

    Empty/blank sport defaults to MLB to preserve legacy MLB-style picks that omitted
    sport. The unknown-sport-defaults-to-MLB fallback has been removed: an
    unregistered sport now yields no stat keywords, so classify_bet cannot classify
    its bet as a prop. It routes to the game-line path, where non-MLB/NBA is skipped
    and left open — never mis-resolved against the MLB stat map.

    With the global registry (sources=None), a sport with no Player Prop Source falls
    back to UNRESOLVED_PROP_STAT_MAPS (NFL). An injected `sources` registry is honoured
    as given, with no fallback.
    """
    reg = PROP_SOURCES if sources is None else sources
    key = (sport or "").upper()
    if key == "":
        key = "MLB"
    src = reg.get(key)
    if src is not None:
        return src.stat_map
    return UNRESOLVED_PROP_STAT_MAPS.get(key, {}) if sources is None else {}


# ── Commands ──────────────────────────────────────────────────────────────────

def roi_emoji(roi: float) -> str:
    if roi > 0: return "🟢"
    if roi < 0: return "🔴"
    return "🟡"

def divider() -> str:
    return "━" * 34


def cmd_stats(_args):
    picks = load_picks()
    today = datetime.now().strftime("%B %d, %Y")

    summaries = dashboard_summaries(picks)
    cb = model_stats(picks)

    settled_all = [p for p in picks if p.get("result") in {"win", "loss", "push"}]
    open_picks = [p for p in picks if p.get("result") is None]
    void_picks = [p for p in picks if p.get("result") == "void"]

    # Leader = registered model with the highest net units; margin to the runner-up.
    ranked = sorted(summaries, key=lambda r: r["units_net"], reverse=True)
    top = ranked[0]
    runner_up_net = ranked[1]["units_net"] if len(ranked) > 1 else 0.0
    margin = top["units_net"] - runner_up_net
    leader = f"{top['name']} by {margin:.2f}u" if margin > 0 else "Tied"

    print(f"\n📊 BETTING TRACKER — {today}")
    void_label = f" · {len(void_picks)} void" if void_picks else ""
    print(f"{len(picks)} picks tracked · {cb['settled']} settled · {cb['open']} open{void_label}\n")
    print(divider())

    # ── Model cards (one per registered model) ──
    for st in summaries:
        avg = f"{st['avg_score']:.1f}/10" if st['avg_score'] is not None else "—"
        print(f"\n{st['emoji']} {st['label']}")
        print(f"Record: {fmt_record(st)} · Win %: {st['win_pct']:.1f}%")
        print(f"Net: {fmt_net(st['units_net'])} · ROI: {fmt_roi(st['roi'])} {roi_emoji(st['roi'])}")
        print(f"Avg score: {avg} · {st['open']} open")
        if st["clv_measured"]:
            print(f"CLV+: {st['clv_plus_rate']:.0f}% · avg {fmt_clv(st['avg_clv'])} · {st['clv_measured']} measured")
        else:
            print("CLV+: — no measured picks yet")

    print(f"\n📈 COMBINED")
    print(f"Record: {fmt_record(cb)} · Win %: {cb['win_pct']:.1f}%")
    print(f"Net: {fmt_net(cb['units_net'])} · ROI: {fmt_roi(cb['roi'])} {roi_emoji(cb['roi'])}")
    print(f"Units wagered: {cb['units_wagered']}u")

    print(f"\n🏆 Leading: {leader}")
    if cb['settled'] < 20:
        print(f"⚠️  Need 20+ settled picks for statistical significance ({cb['settled']} so far)")
    print(f"Breakeven win rate at −110: 52.4%")

    # ── CLV Calibration (V3-Value scorecard — judge by CLV, not short-run ROI) ──
    clv = clv_stats(picks)
    if clv["measured"]:
        print(f"\n{divider()}\n")
        print(f"💹 CLV CALIBRATION  ({clv['measured']} measured · {clv['unmeasured']} unmeasured excluded)")
        print(f"CLV+ rate: {clv['clv_plus_rate']:.0f}% · Avg CLV: {fmt_clv(clv['avg_clv'])}")
        if clv["by_edge_type"]:
            print("By edge type:")
            for et, b in sorted(clv["by_edge_type"].items(), key=lambda x: -x[1]["avg_clv"]):
                print(f"• {et}: {b['n']} · {b['plus_rate']:.0f}% CLV+ · avg {fmt_clv(b['avg_clv'])}")

    # ── Recent Picks ──
    recent = sorted(picks, key=lambda p: p["date"], reverse=True)[:10]
    print(f"\n{divider()}\n")
    print("📋 RECENT PICKS\n")
    for p in recent:
        mlabel = model_label(p["model"])
        result = p.get("result")
        icon = RESULT_ICON.get(result, "—").split()[0]
        date_short = p["date"][5:]  # MM-DD
        pl_str = "void" if result == "void" else fmt_net(p.get("units_won_lost") or 0) if result else "pending"
        bet_display = p["bet"][:38]
        print(f"{icon} {date_short} · {mlabel} · {bet_display} · {p['line']} · {p['units']}u · {pl_str}")
        ctx = build_context(p)
        if ctx != "⏳ Pending":
            print(f"   {ctx}")
    print()

    # ── Open Tonight ──
    if open_picks:
        print(divider())
        print(f"\n⏳ OPEN / PENDING\n")
        for p in open_picks:
            print(f"• {p['bet']} · {p['line']} · {p['units']}u  [{model_label(p['model'])}]")
        print()

    # ── Edge Breakdown ──
    if settled_all:
        edges: dict = {}
        for p in settled_all:
            raw_edge = p.get("primary_edge") or "Unknown"
            edge_key = raw_edge.split("—")[0].split("-")[0].strip().split()[0].upper()
            if edge_key not in edges:
                edges[edge_key] = {"picks": 0, "wins": 0, "wagered": 0.0, "net": 0.0}
            e = edges[edge_key]
            e["picks"] += 1
            e["wagered"] += p["units"]
            e["net"] += p.get("units_won_lost") or 0
            if p["result"] == "win":
                e["wins"] += 1

        print(divider())
        print(f"\n🔍 EDGE BREAKDOWN\n")
        for edge, e in sorted(edges.items(), key=lambda x: -x[1]["net"]):
            wp = e["wins"] / e["picks"] * 100
            roi = e["net"] / e["wagered"] * 100 if e["wagered"] else 0
            print(f"• {edge}: {e['picks']} picks · {wp:.0f}% W · {fmt_net(e['net'])} ({fmt_roi(roi)}) {roi_emoji(roi)}")
        print()

    # ── Sport Breakdown ──
    if settled_all:
        sports: dict = {}
        for p in settled_all:
            s = p.get("sport", "Unknown").upper()
            if s not in sports:
                sports[s] = {"picks": 0, "wins": 0, "wagered": 0.0, "net": 0.0}
            sp = sports[s]
            sp["picks"] += 1
            sp["wagered"] += p["units"]
            sp["net"] += p.get("units_won_lost") or 0
            if p["result"] == "win":
                sp["wins"] += 1

        print(divider())
        print(f"\n🏟️  BY SPORT\n")
        for sport, s in sorted(sports.items(), key=lambda x: -x[1]["net"]):
            wp = s["wins"] / s["picks"] * 100 if s["picks"] else 0
            roi = s["net"] / s["wagered"] * 100 if s["wagered"] else 0
            print(f"• {sport}: {s['picks']} picks · {wp:.0f}% W · {fmt_net(s['net'])} ({fmt_roi(roi)}) {roi_emoji(roi)}")
        print()

    # ── Score Calibration ──
    scored_settled = [p for p in settled_all if p.get("score") is not None] if settled_all else []
    if scored_settled:
        buckets = {"9-10": [], "7-8": [], "5-6": []}
        for p in scored_settled:
            sc = p["score"]
            if sc >= 9: buckets["9-10"].append(p)
            elif sc >= 7: buckets["7-8"].append(p)
            elif sc >= 5: buckets["5-6"].append(p)

        has_data = any(buckets[k] for k in buckets)
        if has_data:
            print(divider())
            print(f"\n🎯 SCORE CALIBRATION\n")
            for bucket, bpicks in buckets.items():
                if not bpicks:
                    continue
                wins = sum(1 for p in bpicks if p["result"] == "win")
                losses = sum(1 for p in bpicks if p["result"] == "loss")
                net = sum(p.get("units_won_lost") or 0 for p in bpicks)
                wp = wins / (wins + losses) * 100 if (wins + losses) > 0 else 0
                flag = " ⚠️" if wp < 52.4 and (wins + losses) >= 3 else ""
                print(f"• Score {bucket}: {len(bpicks)} picks · {wp:.0f}% W · {fmt_net(net)}{flag}")
            print()


def cmd_open(_args):
    """Print open picks as JSON for the skill to process."""
    picks = load_picks()
    open_picks = [p for p in picks if p.get("result") is None]
    if not open_picks:
        print("[]")
        return
    output = [
        {"id": p["id"], "date": p["date"], "bet": p["bet"],
         "sport": p["sport"], "line": p["line"], "units": p["units"]}
        for p in open_picks
    ]
    print(json.dumps(output, indent=2))


def cmd_migrate_actual_bets(_args):
    """Merge stale .claude My Bets data into the canonical .agents file."""
    canonical = load_json_object(ACTUAL_BETS_FILE)
    if not LEGACY_ACTUAL_BETS_FILE.exists():
        print(f"No legacy actual bets file found at {LEGACY_ACTUAL_BETS_FILE}")
        print(f"Canonical source of truth: {ACTUAL_BETS_FILE}")
        return

    legacy = load_json_object(LEGACY_ACTUAL_BETS_FILE)
    merged = merge_actual_bets(canonical, legacy)
    save_json_object(ACTUAL_BETS_FILE, merged)
    LEGACY_ACTUAL_BETS_FILE.unlink()
    print(f"Migrated {len(legacy)} legacy entries into {ACTUAL_BETS_FILE}")
    print(f"Removed stale file: {LEGACY_ACTUAL_BETS_FILE}")


def check_exchange_price(bet, line, line_num, date):
    """exchange_gate.check against the live feed (ADR 0015). A crash is a no."""
    try:
        import bettingpros
        import exchange_gate
        return exchange_gate.check(bet, line, line_num, date,
                                   tracker=sys.modules[__name__], bp=bettingpros)
    except Exception as e:                           # noqa: BLE001 - never log unchecked
        return {"ok": False, "reason": f"exchange check failed: {type(e).__name__}: {e}"}


def cmd_exchange_check(args):
    """Try the exchange check on a bet without logging anything."""
    date = args.date or datetime.now().strftime("%Y-%m-%d")
    found = check_exchange_price(args.bet, args.line, args.line_num, date)
    print(("✅ " if found["ok"] else "❌ ") + found["reason"])
    sys.exit(0 if found["ok"] else 1)


def cmd_log(args):
    picks = load_picks()
    date = datetime.now().strftime("%Y-%m-%d")
    checked_at = datetime.now().isoformat(timespec="seconds")
    try:
        source_evidence = parse_source_evidence(args.source_evidence_json)
    except ValueError as e:
        print(f"❌ Validation input error: {e}", file=sys.stderr)
        sys.exit(2)

    primary_edge_type = normalize_key(args.primary_edge_type)
    validation_passed, validation_notes = validate_primary_edge(primary_edge_type, source_evidence)
    run_type = normalize_key(args.run_type) or "manual"
    if run_type not in {"manual", "scheduled"}:
        print("❌ --run-type must be manual or scheduled", file=sys.stderr)
        sys.exit(2)
    if primary_edge_type in RETIRED_PRIMARY_EDGE_TYPES:
        validation_notes.append(f"{primary_edge_type} picks are retired (ADR 0013). Line movement "
                                "alone is not a pick; do not relabel it as another edge type")
    if run_type == "scheduled":
        validation_notes.extend(validate_scheduled_contract(primary_edge_type, source_evidence))
        validation_notes.extend(validate_scheduled_cap(picks, args.model, date))
        validation_notes.extend(validate_scheduled_duplicate_market(picks, args.sport, args.bet, date))
    override_reason = (args.override_validation or "").strip()
    if run_type == "scheduled" and override_reason:
        print("❌ Scheduled runs cannot override validation", file=sys.stderr)
        sys.exit(2)
    if override_reason and not validation_notes:
        print("❌ --override-validation is only allowed when validation fails", file=sys.stderr)
        sys.exit(2)

    sport_abbrev = re.sub(r"[^a-z]", "", args.sport.lower())[:3]
    team_raw = re.split(r"[\s\-\+]", args.bet)[0].lower()
    team_abbrev = re.sub(r"[^a-z]", "", team_raw)[:6]
    # Bet type for the id AND for persistence. This used to be substring tests, so
    # `"rl" in bet_lower` matched every bet naming the Ma-RL-ins: all four `-rl` ids in
    # picks.json are actually totals/props against Miami. Delegate to classify_bet so
    # the id, the stored bet_type, and the resolver can never disagree.
    # Bet type: declared beats inferred. Inference reads LLM-written prose and has
    # mis-graded real picks — game totals phrased "Twins @ Cubs Under 8" were graded on
    # game margin, and a moneyline written "Yankees ML -150" classified as a spread.
    # Since the type is now PERSISTED, a bad inference becomes permanent, so the source
    # is recorded alongside it: an `inferred` type is auditable after the fact, a
    # declared one is not a guess at all.
    # `--line` is the PRICE, not the bet. On 2026-07-01 four picks were logged with the
    # prop side in this field ('under 17.5 @ Underdog'), so their real odds were never
    # recorded — they were later paid out at an assumed -110, and they account for
    # +3.27u of a +4.06u book. The same rows crashed the CLV backfill for weeks
    # (value_engine._parse_odds on 'under 17.5'). Reject at the boundary: an
    # unrecoverable price is worse than a refused pick.
    if parse_american(args.line) is None:
        print(f"❌ --line {args.line!r} is not American odds. It must be the PRICE "
              f"(e.g. '-110', '+145 @ FanDuel'), not the bet side/number — that goes "
              f"in --bet and --line-num.", file=sys.stderr)
        sys.exit(1)

    inferred = classify_bet({"bet": args.bet, "sport": args.sport})
    if getattr(args, "bet_type", None):
        btype = args.bet_type
        bet_type_source = "declared"
        if inferred != btype:
            # Not fatal — the caller is authoritative — but a disagreement means the
            # bet text reads like something else, which is worth seeing at log time.
            print(f"ℹ️  --bet-type {btype!r} overrides inference {inferred!r} for "
                  f"{args.bet!r}", file=sys.stderr)
    else:
        btype = inferred
        bet_type_source = "inferred"
        print(f"⚠️  no --bet-type given; inferred {btype!r} from the bet text. Pass "
              f"--bet-type to remove the guess.", file=sys.stderr)
    model_abbrev = _model_abbrev(args.model)

    # Enforce the signed-handicap convention at the boundary. determine_outcome grades
    # spreads/RLs as `margin + line_num > 0`, so a sign flip here silently inverts the
    # result — the failure mode that made every winning underdog RL grade as a loss.
    # If the bet text carries an explicit signed handicap, it must agree with line_num.
    if btype in ("spread", "rl") and args.line_num is not None:
        _txt = re.sub(r'\([^)]*\)', ' ', args.bet)
        _hand = [float(m.group(1)) for m in re.finditer(r'(?<![\w.])([+-]\d+(?:\.\d+)?)\b', _txt)
                 if abs(float(m.group(1))) < 100]
        if _hand and (_hand[0] < 0) != (args.line_num < 0) and args.line_num != 0:
            print(f"❌ --line-num {args.line_num:+} disagrees with the handicap in the bet "
                  f"text ({_hand[0]:+}). line_num is SIGNED as the bet reads: -1.5 for a "
                  f"-1.5 favourite, +6.5 for a +6.5 underdog.", file=sys.stderr)
            sys.exit(1)
    pick_id = f"{date.replace('-','')}-{sport_abbrev}-{model_abbrev}-{team_abbrev}-{btype}"

    # ADR 0015. Last, so a pick already refused costs no requests.
    exchange = None
    if (run_type == "scheduled" and normalize_key(args.sport) == "nba" and btype == "prop"
            and not validation_notes):
        exchange = check_exchange_price(args.bet, args.line, args.line_num, date)
        if not exchange["ok"]:
            validation_notes.append(exchange["reason"])

    if validation_notes and not override_reason:
        rejected = {
            "id": pick_id,
            "date": date,
            "checked_at": checked_at,
            "run_type": run_type,
            "model": args.model,
            "sport": args.sport,
            "bet": args.bet,
            "line": args.line,
            "units": args.units,
            "score": args.score,
            "primary_edge": args.edge or "",
            "primary_edge_type": primary_edge_type,
            "source_evidence": source_evidence,
            "rejection_reason": "; ".join(validation_notes),
            "validation_status": "failed",
            "validation_notes": validation_notes,
        }
        record_rejected_candidate(rejected)
        print(f"❌ Rejected: {pick_id}", file=sys.stderr)
        print(f"Reason: {rejected['rejection_reason']}", file=sys.stderr)
        print(f"Recorded in: {REJECTED_CANDIDATES_FILE}", file=sys.stderr)
        sys.exit(1)

    validation_status = "not_required"
    if primary_edge_type:
        validation_status = "passed" if validation_passed else "overridden"
    if override_reason:
        validation_notes = [*validation_notes, f"override: {override_reason}"]

    pick = {
        "id": pick_id,
        "date": date,
        "model": args.model,
        "sport": args.sport,
        "bet": args.bet,
        # ADR 0004 specifies classifying "using the bet_type field when present,
        # inferring from bet text otherwise" — but cmd_log never wrote the field, so
        # only 6 of 87 picks had it (all hand-added) and fragile text inference was the
        # ONLY live classifier. Persisting it at log time pins each pick's type to what
        # the logger decided, instead of re-guessing it at resolution time.
        "bet_type": btype,
        # "declared" (caller passed --bet-type) or "inferred" (parsed from bet text).
        # Persisting the type without this would make a guess indistinguishable from a
        # fact once it is in picks.json.
        "bet_type_source": bet_type_source,
        "line": args.line,
        "units": args.units,
        "score": args.score,
        "primary_edge": args.edge or "",
        "primary_edge_type": primary_edge_type,
        "source_evidence": source_evidence,
        "validation_status": validation_status,
        "validation_notes": validation_notes,
        "exchange_check": exchange,
        "game_time": args.game_time or None,
        "result": None,
        "units_won_lost": None,
        "closing_line": None,
        # Two CLV metrics, never blended. clv_devig (hold-free, needs a two-way close)
        # is preferred; clv_pct_pts (vig-inclusive, works from one side) is the
        # wider-coverage fallback. `clv` mirrors whichever is preferred+available and
        # exists only so older readers (dashboard, notebooks) keep working.
        "clv": None,
        "clv_devig": None,
        "clv_pct_pts": None,
        "final_score": None,
        "game_margin": None,
        "line_num": args.line_num,
        "prop_result": None,
        "prop_margin": None,
    }
    picks.append(pick)
    save_picks(picks)
    print(f"✅ Logged: {pick_id}")
    print(json.dumps(pick, indent=2))


def cmd_auto_resolve(_args, sources=None):
    """Automatically resolve open picks using official APIs.

    `sources` is the Player Prop Source registry (sport → PlayerPropSource); it
    defaults to PROP_SOURCES and is injectable so tests can pass fake sources (the
    seam IS the test surface — no monkeypatching of module functions, no live HTTP)."""
    sources = PROP_SOURCES if sources is None else sources
    picks = load_picks()
    open_picks = [p for p in picks if p.get("result") is None]

    if not open_picks:
        print("✅ No open picks to resolve.")
        return

    resolved = []
    skipped = []

    for p in open_picks:
        sport = p.get("sport", "").upper()
        bet = p.get("bet", "")
        date = p.get("date", datetime.now().strftime("%Y-%m-%d"))
        line_num = p.get("line_num")

        kind = classify_bet(p)

        # ── Player Prop: resolve via the sport's Player Prop Source. Hard guard — ──
        # never fall through to a game-line path (ADR 0004). The source supplies the
        # game finder, boxscore fetcher, and stat map; the opaque `ref` is handed
        # straight back to the same source's fetch_boxscore.
        if kind == "prop":
            src = sources.get(sport)
            if src is None:
                skipped.append((p["id"], f"prop: no Player Prop Source for sport={sport} — resolve manually"))
                continue
            spec = extract_prop(bet, line_num, src.stat_map)
            if spec is None:
                # extract_prop refuses an un-summable combo (a "+" stat the map only
                # resolves to a single component); give that a clear reason vs. a plain
                # parse failure. A proper combo (NBA PRA → tuple) returns a spec and resolves.
                parsed = parse_bet_threshold(bet)
                if parsed is not None and not line_num_agrees(parsed, line_num):
                    # #113: line_num holds odds or a margin, not the threshold.
                    reason = (f"line_num {line_num!r} disagrees with the bet text's "
                              f"{parsed['threshold']:g} — left open, run migrate-line-num")
                elif _is_combined_stat(bet):
                    reason = "combined-stat (sum of components) — resolve manually"
                else:
                    reason = "could not parse player/stat/side/threshold — resolve manually"
                skipped.append((p["id"], f"prop: {reason}"))
                continue
            game = src.find_game(date, bet)
            if game is None:
                skipped.append((p["id"], f"prop: game not found or not final on {date}"))
                continue
            box = src.fetch_boxscore(game.ref)
            if box is None:
                skipped.append((p["id"], "prop: boxscore fetch failed (API blocked?) — left open"))
                continue
            value, reason = resolve_prop_value(box, spec["player"], spec["stat_group"], spec["stat_key"])
            if reason == PROP_DNP:
                # Player didn't appear → void (stake refunded), don't leave open.
                p["result"] = "void"
                p["units_won_lost"] = calc_units_won_lost(p["line"], p["units"], "void")
                p["final_score"] = game.final_score
                p["prop_result"] = "DNP"
                print(f"🚫 {p['id']}: VOID — player did not play → stake refunded")
                resolved.append(p["id"])
                continue
            if reason:
                skipped.append((p["id"], f"prop: {reason}"))
                continue
            outcome = prop_outcome(value, spec["side"], spec["threshold"])
            sk = spec["stat_key"]
            stat_label = "+".join(sk) if isinstance(sk, (tuple, list)) else sk
            p["result"] = outcome
            p["units_won_lost"] = calc_units_won_lost(p["line"], p["units"], outcome)
            p["final_score"] = game.final_score
            p["prop_result"] = f"{value} {stat_label}"
            p["prop_margin"] = prop_margin(value, spec["threshold"])
            sign = "+" if p["units_won_lost"] >= 0 else ""
            print(f"✅ {p['id']}: {outcome.upper()} — {value} {stat_label} vs {spec['side']} {spec['threshold']} → {sign}{p['units_won_lost']}u")
            resolved.append(p["id"])
            continue

        if sport != "MLB":
            skipped.append((p["id"], f"sport={sport} — only MLB/NBA auto-resolve (resolve manually)"))
            continue

        # ── Game total: orientation is symmetric, match game by either team name. ──
        if kind == "total":
            result_data = find_mlb_game_for_bet(date, bet)
            if result_data is None:
                skipped.append((p["id"], f"total: game not found or not final on {date}"))
                continue
            if line_num is None:
                skipped.append((p["id"], "total missing line_num — resolve manually"))
                continue
            # Side and threshold come from the bet text; line_num must agree (#113).
            # Real settled totals carry odds in line_num (-130 on "Under 8.5"), and the
            # side used to come from `^over`, which read "Angels @ Rangers Over 8" as
            # an Under.
            parsed = parse_bet_threshold(bet)
            if parsed is None or not line_num_agrees(parsed, line_num):
                skipped.append((p["id"], f"total: line_num {line_num} disagrees with the bet "
                                         f"text (or text ambiguous) — resolve manually"))
                continue
            total = result_data["total_runs"]
            side = parsed["side"]
            outcome = prop_outcome(total, side, parsed["threshold"])
            p["result"] = outcome
            p["units_won_lost"] = calc_units_won_lost(p["line"], p["units"], outcome)
            p["final_score"] = result_data["final_score"]
            p["prop_result"] = f"{total} total runs"
            sign = "+" if p["units_won_lost"] >= 0 else ""
            print(f"✅ {p['id']}: {outcome.upper()} — {total} runs vs {side} {line_num} → {sign}{p['units_won_lost']}u")
            resolved.append(p["id"])
            continue

        # ── Moneyline / run line: margin must be oriented to the team we bet on. ──
        team = extract_bet_team(bet)
        result_data = fetch_mlb_result(date, team) if team else None
        if result_data is None:
            skipped.append((p["id"], f"game not found or not final for '{team}' on {date}"))
            continue
        margin = result_data["margin"]
        # `spread` must be routed explicitly. It used to fall into the `else` and be
        # graded by the moneyline path, which ignores line_num entirely — so
        # "Dodgers -1.5" winning 3-2 (margin +1) graded a WIN when the run line lost.
        # Handicap bets are graded by determine_outcome's cover logic, never by margin
        # sign alone.
        if kind in ("rl", "spread"):
            if line_num is None:
                skipped.append((p["id"], f"{kind} pick missing line_num — resolve manually"))
                continue
            outcome = determine_outcome(kind, margin, line_num)
        else:
            outcome = determine_outcome("ml", margin, line_num)

        p["result"] = outcome
        p["units_won_lost"] = calc_units_won_lost(p["line"], p["units"], outcome)
        p["final_score"] = result_data["final_score"]
        p["game_margin"] = margin
        # CLV skipped — no automated closing line source

        sign = "+" if p["units_won_lost"] >= 0 else ""
        print(f"✅ {p['id']}: {outcome.upper()} — {result_data['final_score']} (margin {margin:+d}) → {sign}{p['units_won_lost']}u")
        resolved.append(p["id"])

    if resolved:
        save_picks(picks)

    if skipped:
        print(f"\n⏭️  Skipped {len(skipped)} pick(s):")
        for pick_id, reason in skipped:
            print(f"   • {pick_id}: {reason}")

    if not resolved:
        print("ℹ️  No picks were auto-resolved.")
        sys.exit(0)

    print(f"\n✅ Resolved {len(resolved)} pick(s). Run `stats` to see updated dashboard.")


def cmd_resolve(args):
    picks = load_picks()
    pick = next((p for p in picks if p["id"] == args.id), None)
    if not pick:
        print(f"❌ Pick not found: {args.id}", file=sys.stderr)
        sys.exit(1)

    # Issue #113: the nightly resolver passed --game-margin and --line-num on EVERY
    # resolve, writing a game margin onto props/totals and odds into line_num. Both are
    # validated before anything is mutated, so a refusal leaves the pick untouched.
    kind = classify_bet(pick)
    if kind in ("prop", "total"):
        if args.game_margin is not None:
            print(f"❌ --game-margin applies only to moneyline/spread/run-line bets; "
                  f"{args.id} is a {kind}. Pass --prop-result/--prop-margin instead.",
                  file=sys.stderr)
            sys.exit(1)
        if args.line_num is not None:
            parsed = parse_bet_threshold(pick.get("bet", ""))
            if parsed is None or not line_num_agrees(parsed, args.line_num):
                want = ("no unambiguous threshold in the bet text" if parsed is None
                        else f"the bet text says {parsed['threshold']:g}")
                print(f"❌ --line-num {args.line_num:g} disagrees with {args.id} ({want}). "
                      f"line_num is the bet's threshold, never odds or a margin; "
                      f"omit it rather than guess.", file=sys.stderr)
                sys.exit(1)

    pick["result"] = args.outcome
    pick["units_won_lost"] = calc_units_won_lost(pick["line"], pick["units"], args.outcome)
    if args.closing_line:
        # Validate before storing. closing_line had no format check, so free text
        # ('Mets ML +110') was accepted and then counted as a measured close.
        if parse_american(args.closing_line) is None:
            print(f"❌ --closing-line {args.closing_line!r} is not American odds "
                  f"(expected e.g. -110, +145). Refusing to store an unparseable close.",
                  file=sys.stderr)
            sys.exit(1)
        pick["closing_line"] = args.closing_line
        try:
            # One-sided close → percentage points only. cmd_backfill_clv fills
            # clv_devig when it has both sides of the market.
            pick["clv_pct_pts"] = calc_clv(pick["line"], args.closing_line)
        except (ValueError, ZeroDivisionError) as e:
            print(f"⚠️  CLV calc failed ({e}); stored closing_line but clv=null", file=sys.stderr)
            pick["clv_pct_pts"] = None
        pick["clv"] = clv_value(pick)
    if args.final_score:
        pick["final_score"] = args.final_score
    if args.game_margin is not None:
        pick["game_margin"] = args.game_margin
    if args.line_num is not None:
        pick["line_num"] = args.line_num
    if args.prop_result:
        pick["prop_result"] = args.prop_result
    if args.prop_margin is not None:
        pm = args.prop_margin
        pick["prop_margin"] = int(pm) if float(pm).is_integer() else round(pm, 1)

    save_picks(picks)
    sign = "+" if pick["units_won_lost"] >= 0 else ""
    print(f"✅ {args.id}: {args.outcome.upper()} ({sign}{pick['units_won_lost']}u)")


def cmd_backfill_clv(args):
    """Fill realized CLV on settled picks, and closes on V3 observations, that have none
    (residential IP only, ADR 0006).

    A close captured before the game wins. Otherwise the close is read back from the
    feed's frozen quotes, each proven pre-game by its timestamp (frozen_close, ADR 0012).
    A measured value is never overwritten without --force. No usable close = Unmeasured."""
    import bettingpros
    import clv_backfill
    import close_capture
    import frozen_close
    import v3_scan

    since = args.date or None
    if args.days:
        since = (datetime.now(close_capture.AZ).date() - timedelta(days=args.days)).isoformat()
    picks = load_picks()
    # Settled only: an open pick's snapshot may still be replaced by a later, better one,
    # and a measured value is never revisited.
    pool = [p for p in picks if p.get("result") in ("win", "loss", "push")
            and (not args.date or p.get("date") == args.date)
            and (since is None or (p.get("date") or "") >= since)]

    snaps = close_capture.load_snapshots()
    todo = {p["id"]: p for p in pool if args.force or p.get("clv_devig") is None}
    n = clv_backfill.backfill_picks([p for i, p in todo.items() if i in snaps], snaps, force=True)
    print(f"ℹ️  {n} pick(s) filled from closes captured before the game.")

    frozen, missed, stopped = frozen_close.closes_for_picks(
        pool, tracker=sys.modules[__name__], bp=bettingpros)
    # force: a pick can carry a hand-typed closing_line with no de-vigged CLV. The
    # two-sided close replaces it; closes_for_picks never returns a measured pick.
    n += clv_backfill.backfill_picks([p for p in pool if p["id"] in frozen], frozen, force=True)
    # Some early picks have odds nobody can parse, so even a good close gives no CLV.
    for pid in [i for i in frozen if todo[i].get("clv_devig") is None]:
        del frozen[pid]
        missed[pid] = "the pick's own odds can't be read"
    for pid, info in frozen.items():
        pick = todo[pid]
        print(f"  {pid}: close {pick['closing_line']} → CLV {fmt_clv(pick['clv'])}")
    for pid, why in missed.items():
        print(f"  ·  {pid}: unmeasured — {why}")

    updates = {}
    obs_path = close_capture.OBSERVATIONS_FILE
    if stopped is None and not args.date and os.path.exists(obs_path):
        updates, stopped = frozen_close.closes_for_observations(
            v3_scan.load_store(obs_path), bp=bettingpros, since=since)
        print(f"ℹ️  {len(updates)} V3 observation(s) got a missing close.")
    if stopped:
        print(f"⚠️  Stopped early: {stopped}. The rest is retried next run.")

    if not args.apply:
        print(f"\n[dry-run] would backfill {n} pick(s). Re-run with --apply to write.")
        return
    if updates:
        close_capture.save_observation_closes(obs_path, updates)
    if n:
        # Reading the feed can take minutes, and capture-closes or a session may have
        # written meanwhile. Put only our CLV fields onto what is on disk now.
        done = {i: p for i, p in todo.items() if p.get("clv_devig") is not None}
        latest = load_picks()
        for p in latest:
            if p["id"] in done:
                p.update({k: done[p["id"]].get(k) for k in
                          ("closing_line", "clv", "clv_devig", "clv_pct_pts")})
        # Keep where each close came from next to the captured ones.
        close_capture.save_snapshots({**frozen, **close_capture.load_snapshots()})
        save_picks(latest)
        print(f"\n✅ Backfilled {n} pick(s) — picks.json written.")


def cmd_capture_closes(args):
    """Snapshot the two-way market for picks about to start (residential IP only).

    Run this on a short schedule through the day — each pass captures whatever is inside
    its window, keeping the snapshot closest to first pitch. This is what makes CLV
    measurable: backfilling after the game finds the market gone (22% coverage) and,
    when it finds anything, cannot tell a true close from a stale line.
    """
    import close_capture

    picks = load_picks()
    snaps, report = close_capture.capture_live(picks, window_minutes=args.window_minutes)
    picks_captured = any(r[1] == "captured" for r in report)
    # V3 observations (#109): their closes live on the observation rows, not in
    # closing_lines.json. A failure here must not cost the picks' captures, so it is
    # reported and turned into a nonzero exit (the .CAPTURE-FAILED alarm) at the end.
    obs_failed = None
    try:
        obs_updates, obs_report = close_capture.capture_observations_live(
            window_minutes=args.window_minutes)
    except Exception as e:                       # noqa: BLE001 - corrupt file / feed
        obs_failed, obs_updates, obs_report = e, {}, []
        print(f"  ⚠️  v3 observations: capture failed: {e}", file=sys.stderr)
    report = list(report) + list(obs_report)

    captured = [r for r in report if r[1] == "captured"]
    errors = [r for r in report if r[1] == "error"]
    for pid, status, detail in captured:
        print(f"  📸 {pid}: {detail}")
    for pid, status, detail in errors:
        print(f"  ⚠️  {pid}: {detail}", file=sys.stderr)
    if args.verbose:
        for pid, status, detail in report:
            if status in ("skip", "keep"):
                print(f"  ·  {pid}: {status} — {detail}")

    if not captured:
        print(f"ℹ️  No picks inside the {args.window_minutes}m capture window.")
    if args.apply and captured:
        if picks_captured:
            close_capture.save_snapshots(snaps)
        if obs_updates:
            close_capture.save_observation_closes(close_capture.OBSERVATIONS_FILE, obs_updates)
        print(f"\n✅ Captured {len(captured)} close(s) → {close_capture.SNAPSHOT_FILE}"
              + (f" + {close_capture.OBSERVATIONS_FILE}" if obs_updates else ""))
    elif captured:
        print(f"\n[dry-run] would capture {len(captured)}. Re-run with --apply to write.")
    if obs_failed is not None:
        sys.exit(1)


def cmd_migrate_clv_schema(args):
    """One-shot: split the legacy single `clv` field into clv_devig + clv_pct_pts.

    The legacy field holds values written under TWO incompatible conventions —
    cmd_resolve wrote percentage points, cmd_backfill_clv wrote a de-vigged ratio —
    with nothing recording which. Rather than trust the stored number, this recomputes
    percentage-point CLV from each pick's own (line, closing_line), which is fully
    reproducible. Picks whose closing_line is not parseable American odds (the six
    hand-written 0.0 placeholders) are reset to Unmeasured.

    clv_devig is NOT reconstructed: de-vig needs both sides of the closing market and
    only the bet side was ever stored. Those values return on the next backfill run.
    Dry-run by default; --apply writes.
    """
    picks = load_picks()
    recomputed = demoted = skipped = 0
    rows = []
    for p in picks:
        legacy = p.get("clv")
        if legacy is None and p.get("closing_line") is None:
            skipped += 1
            continue
        close = parse_american(p.get("closing_line"))
        if close is None:
            rows.append((p["id"], p.get("closing_line"), legacy, None, "→ Unmeasured (unparseable close)"))
            p["clv_pct_pts"] = None
            p["clv_devig"] = None
            p["clv"] = None
            demoted += 1
            continue
        try:
            pct = calc_clv(p["line"], p["closing_line"])
        except (ValueError, ZeroDivisionError, TypeError):
            rows.append((p["id"], p.get("closing_line"), legacy, None, "→ Unmeasured (unparseable entry line)"))
            p["clv_pct_pts"] = p["clv_devig"] = p["clv"] = None
            demoted += 1
            continue
        # Recover which writer produced the legacy value. cmd_resolve computed it as
        # calc_clv(line, closing_line), so a legacy value that still reproduces exactly
        # is percentage points; one that does NOT is the backfill's de-vigged ratio.
        # Keeping those in clv_devig preserves de-vig coverage instead of zeroing it
        # until the next backfill re-fetches two-way closes.
        was_devig = legacy is not None and abs(legacy - pct) >= 0.005
        note = "  (legacy de-vig preserved → clv_devig)" if was_devig else ""
        rows.append((p["id"], p.get("closing_line"), legacy, pct, note))
        p["clv_pct_pts"] = pct
        if was_devig:
            p["clv_devig"] = legacy
        else:
            p.setdefault("clv_devig", None)
        p["clv"] = clv_value(p)
        recomputed += 1

    for pid, close, legacy, pct, note in rows:
        lg = "null" if legacy is None else f"{legacy:+.2f}"
        nw = "null" if pct is None else f"{pct:+.2f}"
        print(f"  {pid[:34]:36} close={str(close)[:16]:18} {lg:>8} → {nw:>8}{note}")
    print(f"\n  recomputed: {recomputed}   demoted to Unmeasured: {demoted}   untouched: {skipped}")
    if args.apply:
        save_picks(picks)
        print("✅ picks.json written.")
    else:
        print("[dry-run] re-run with --apply to write picks.json.")


# Issue #113: rows whose `final_score` TEXT is wrong although the result is right
# (re-checked against ESPN box scores). The result and units are not touched.
FINAL_SCORE_CORRECTIONS = {
    "20261023-nba-v1-jayson-prop": "BOS 107, NY 103",
    "20260919-nfl-v1-jonath-prop": "KC 33, IND 30 OT",
}


def _money_columns(picks: list) -> list:
    return [(p.get("id"), p.get("result"), p.get("units"), p.get("units_won_lost"), p.get("line"))
            for p in picks]


def cmd_migrate_line_num(args):
    """One-shot repair of the game-line fields the nightly resolver wrote onto props and
    totals (issue #113). Dry-run by default; --apply writes.

      - `game_margin` is removed from every prop and total (classify_bet), any date.
      - `line_num` is restored from the bet text where the text states exactly one
        Over/Under threshold. Every other disagreeing row (no threshold, two different
        thresholds, or an "N+" bet, whose line_num convention is N or N-0.5) is listed
        and left alone.
      - the `final_score` strings in FINAL_SCORE_CORRECTIONS are fixed.

    It never changes `result`, `units`, `units_won_lost` or `line`: those columns are
    compared before and after, and any difference aborts without writing.
    """
    picks = load_picks()
    money_before = _money_columns(picks)
    changes = []      # (id, field, old, new)
    left_alone = []   # (id, line_num, why)
    for p in picks:
        pid = p.get("id")
        fixed_score = FINAL_SCORE_CORRECTIONS.get(pid)
        if fixed_score is not None and p.get("final_score") != fixed_score:
            changes.append((pid, "final_score", p.get("final_score"), fixed_score))
            p["final_score"] = fixed_score
        if classify_bet(p) not in ("prop", "total"):
            continue
        if p.get("game_margin") is not None:
            changes.append((pid, "game_margin", p["game_margin"], None))
            del p["game_margin"]
        ln = p.get("line_num")
        if ln is None:
            continue
        parsed = parse_bet_threshold(p.get("bet", ""))
        if parsed is not None and line_num_agrees(parsed, ln):
            continue
        if parsed is None:
            left_alone.append((pid, ln, "bet text has no single unambiguous threshold"))
        elif len(parsed["accepts"]) != 1:
            left_alone.append((pid, ln, "N+ bet: line_num could mean N or N-0.5"))
        else:
            changes.append((pid, "line_num", ln, parsed["threshold"]))
            p["line_num"] = parsed["threshold"]

    if _money_columns(picks) != money_before:   # cannot happen; refuse rather than trust it
        print("❌ result/units columns changed during migration — aborting, nothing written.",
              file=sys.stderr)
        sys.exit(1)

    for field in ("game_margin", "line_num", "final_score"):
        rows = [c for c in changes if c[1] == field]
        print(f"\n{field}: {len(rows)} row(s)")
        for pid, _, old, new in rows:
            print(f"  {pid:40} {old!r} → {new!r}")
    print(f"\nleft alone (line_num disagrees, not restorable): {len(left_alone)} row(s)")
    for pid, ln, why in left_alone:
        print(f"  {pid:40} line_num={ln!r}  ({why})")
    print(f"\n  changed rows: {len({c[0] for c in changes})}   field edits: {len(changes)}   "
          f"result/units changed: 0")
    if args.apply:
        save_picks(picks)
        print("✅ picks.json written.")
    else:
        print("[dry-run] re-run with --apply to write picks.json.")


# ── CLI wiring ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Bet Tracker CLI")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("stats", help="Show full performance dashboard")
    sub.add_parser("open", help="Print open picks as JSON")
    sub.add_parser("auto-resolve", help="Auto-resolve open MLB picks via MLB Stats API")
    sub.add_parser("migrate-actual-bets", help="Merge stale .claude My Bets data into .agents")

    cap_p = sub.add_parser("capture-closes",
                           help="Snapshot two-way closes for picks about to start (residential IP)")
    cap_p.add_argument("--window-minutes", type=int, default=45,
                       help="Capture picks starting within this many minutes (default 45)")
    cap_p.add_argument("--apply", action="store_true", help="Write closing_lines.json (default: dry-run)")
    cap_p.add_argument("--verbose", action="store_true", help="Show skipped picks and why")

    mig_p = sub.add_parser("migrate-clv-schema",
                           help="One-shot: split legacy `clv` into clv_devig + clv_pct_pts")
    mig_p.add_argument("--apply", action="store_true", help="Write picks.json (default: dry-run)")

    mln_p = sub.add_parser("migrate-line-num",
                           help="One-shot (#113): clear game_margin on props/totals, restore "
                                "line_num from the bet text, fix two final_score strings")
    mln_p.add_argument("--apply", action="store_true", help="Write picks.json (default: dry-run)")

    log_p = sub.add_parser("log", help="Log a new pick")
    log_p.add_argument("--model", required=True, choices=[m["id"] for m in MODELS])
    log_p.add_argument("--sport", required=True)
    log_p.add_argument("--bet", required=True, help="Full bet description incl. opponent")
    log_p.add_argument("--line", required=True, help="Odds (e.g. -110, +146)")
    log_p.add_argument("--units", type=int, required=True, choices=[1, 2, 3])
    log_p.add_argument("--score", type=float, default=None)
    log_p.add_argument("--edge", default="", help="Primary edge type")
    log_p.add_argument("--primary-edge-type", default="",
                       help="Structured primary edge type, e.g. hard_rlm")
    log_p.add_argument("--source-evidence-json", default="",
                       help="JSON list of source evidence objects for validation")
    log_p.add_argument("--run-type", default="manual", choices=["manual", "scheduled"],
                       help="manual allows reasoned override; scheduled cannot override")
    log_p.add_argument("--override-validation", default="",
                       help="Manual override reason when validation fails")
    log_p.add_argument("--bet-type", default=None,
                       choices=["prop", "total", "spread", "rl", "ml"],
                       help="Declare the bet type instead of inferring it from the bet "
                            "text. STRONGLY preferred: inference reads LLM-written prose "
                            "and has mis-graded real picks. Omitting it logs an inferred "
                            "type flagged bet_type_source=inferred.")
    log_p.add_argument("--line-num", type=float, default=None,
                       help="Spread/RL number, SIGNED as the bet reads: -1.5 for a "
                            "-1.5 favourite, +6.5 for a +6.5 underdog, 0 for ML. "
                            "For a total, the total (e.g. 8.5).")
    log_p.add_argument("--game-time", default="",
                       help="Game start time in Arizona time, e.g. '5:10 PM' or '1:05 PM'")

    ex_p = sub.add_parser("exchange-check",
                          help="Does an NBA prop beat the exchanges' fair price? Logs nothing (ADR 0015)")
    ex_p.add_argument("--bet", required=True)
    ex_p.add_argument("--line", required=True, help="the price, e.g. '-110 @ DraftKings'")
    ex_p.add_argument("--line-num", type=float, required=True)
    ex_p.add_argument("--date", default="", help="YYYY-MM-DD (default today)")

    bf_p = sub.add_parser("backfill-clv",
                          help="Fill missing closes on settled picks and V3 observations (residential IP)")
    bf_p.add_argument("--apply", action="store_true", help="write picks.json back (default: dry-run)")
    bf_p.add_argument("--force", action="store_true", help="also re-apply closes captured before the game to picks already measured")
    bf_p.add_argument("--date", default="", help="only backfill picks on this date (YYYY-MM-DD); "
                      "picks only, not V3 observations")
    bf_p.add_argument("--days", type=int, default=0,
                      help="only the last N days, V3 observations included (the daily run "
                      "uses this); default is all history")

    res_p = sub.add_parser("resolve", help="Record a result for an open pick")
    res_p.add_argument("id", help="Pick ID")
    res_p.add_argument("outcome", choices=["win", "loss", "push", "void"])
    res_p.add_argument("--closing-line", default="",
                       help="American odds at close, e.g. '-110' or '+105'. Used to compute CLV.")
    res_p.add_argument("--final-score", default="", help="e.g. 'ARI 6, TOR 3'")
    res_p.add_argument("--game-margin", type=int, default=None,
                       help="Moneyline/spread/run line ONLY: actual game margin (positive = "
                            "our team won by X). Refused on props and totals.")
    res_p.add_argument("--line-num", type=float, default=None,
                       help="Spread/RL: the handicap, SIGNED as the bet reads (0 for ML). "
                            "Prop/total: the bet's threshold, and it must match the bet "
                            "text. Never odds or a margin.")
    res_p.add_argument("--prop-result", default="", help="e.g. '3/9 from three'")
    res_p.add_argument("--prop-margin", type=float, default=None,
                       help="actual - threshold, e.g. -5.5 (negative = short)")

    args = parser.parse_args()

    if args.command == "stats" or args.command is None:
        cmd_stats(args)
    elif args.command == "open":
        cmd_open(args)
    elif args.command == "auto-resolve":
        cmd_auto_resolve(args)
    elif args.command == "capture-closes":
        cmd_capture_closes(args)
    elif args.command == "migrate-clv-schema":
        cmd_migrate_clv_schema(args)
    elif args.command == "migrate-line-num":
        cmd_migrate_line_num(args)
    elif args.command == "migrate-actual-bets":
        cmd_migrate_actual_bets(args)
    elif args.command == "log":
        cmd_log(args)
    elif args.command == "resolve":
        cmd_resolve(args)
    elif args.command == "exchange-check":
        cmd_exchange_check(args)
    elif args.command == "backfill-clv":
        cmd_backfill_clv(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
