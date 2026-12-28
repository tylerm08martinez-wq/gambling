"""Closing lines for games that have already started, read back from the feed.

BettingPros stops updating a game's /offers at its scheduled start and keeps serving the
last quotes, months later. Every quote carries an `updated` stamp, so a close read after
the game can be proven pre-game instead of trusted. ADR 0012 has the evidence: against 76
exchange closes captured live, the frozen ones differ by a median 0.2 points, no bias.

That stamp is the whole safety argument, so `frozen_offers` is the only way in: a quote
stamped later than GRACE_MIN after the start, or with no stamp, is dropped.

Residential IP only (ADR 0006). Matching reuses clv_fetch / close_capture; nothing here
decides differently which game, player or line a bet is on. No unique match = Unmeasured.
"""

import copy
import re
import time
from datetime import datetime, timedelta, timezone

import close_capture as cc
import clv_fetch as cf

# The feed stamps its final update a little after the scheduled start (98% within 3
# minutes), and play starts later still. Anything beyond this could be an in-game price.
GRACE_MIN = 3
# Leave a game alone until its quotes have certainly stopped moving.
SETTLE_MIN = 30
# One request at a time, spaced out. Eight at once got this IP refused (403) within
# seconds on 2026-12-27, and the 9am picks run needs the same feed.
PAUSE_SEC = 0.25


class FeedRefused(Exception):
    """A request came back empty-handed. Never read as "no price": the pick or
    observation stays unmeasured and is tried again next time."""


class FeedStopped(Exception):
    """Two different requests in a row came back empty-handed: we are being refused."""


def polite(get_json, pause=None, sleep=time.sleep):
    """Space requests out, and give up after two refusals in a row.

    One refusal alone may be a single broken game, which must not block every other
    pick, so that game is skipped (and not asked for again) and the run goes on. A
    working /events page says nothing about /offers, so only /offers clears the count.
    """
    refused, streak = set(), [0]

    def get(url):
        game = re.search(r"/offers.*?event_id=(\d+)", url)
        key = game.group(1) if game else url
        if key in refused:
            raise FeedRefused(key)
        sleep(PAUSE_SEC if pause is None else pause)
        data = get_json(url)
        if data:
            if game:
                streak[0] = 0
            return data
        refused.add(key)
        streak[0] += 1
        if streak[0] >= 2:
            raise FeedStopped("BettingPros refused two requests in a row")
        raise FeedRefused(key)
    return get


def _stamp(ts):
    try:
        dt = datetime.fromisoformat((ts or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def frozen_offers(offers, start):
    """A copy of raw /offers rows holding only quotes provably from before play.

    Stamps inside the grace period are clamped to `start`, so downstream freshness
    checks measure age at the start of the game.
    """
    latest = start + timedelta(minutes=GRACE_MIN)
    clamp = start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    out = copy.deepcopy(offers or [])
    for off in out:
        for sel in off.get("selections") or []:
            for book in sel.get("books") or []:
                kept = []
                for ln in book.get("lines") or []:
                    at = _stamp(ln.get("updated"))
                    if at is None or at > latest:
                        continue
                    if at > start:
                        ln["updated"] = clamp
                    kept.append(ln)
                book["lines"] = kept
    return out


def has_settled(start, now):
    return start is not None and now - start >= timedelta(minutes=SETTLE_MIN)


# ── Picks ─────────────────────────────────────────────────────────────────────

def _at_logged_time(events, pick):
    """The events starting within 45 minutes of the pick's own start time."""
    logged = cc.parse_start(_clean_time(pick))
    return [] if logged is None else [
        e for e in events if abs(e["start"] - logged) <= timedelta(minutes=45)]


def _clean_time(pick):
    """game_time is sometimes logged as '6:00 PM AZ'."""
    return dict(pick, game_time=re.sub(r"\s*(AZ|MST)$", "", (pick.get("game_time") or "").strip()))


def close_for_pick(pick, *, events, offers, tracker, bp, now):
    """(close_info, None) for one pick, or (None, why not).

    `events` are the day's games ({"id", "start", "participants"}); `offers(event,
    market_id)` returns that game's frozen_offers rows.
    """
    sport = cc._sport_of(pick)
    kind = tracker.classify_bet(pick)
    events = [e for e in events if has_settled(e.get("start"), now)]
    # Only look at the games the bet names; a bet that names none is looked for in all.
    named = [e for e in events if cc.match_teams(pick.get("bet") or "", e.get("participants"))]
    # A doubleheader is settled by the logged time BEFORE looking at prices. If only the
    # other game is priced at the bet's number, that price is not this bet's close.
    if len(named) > 1:
        named = _at_logged_time(named, pick)
        if len(named) != 1:
            return None, "matches more than one game"
    pool = named or events
    hits = []

    if kind == "prop":
        stat_map = tracker.PROP_STAT_MAP if sport == "MLB" else tracker._stat_map_for_sport(sport)
        spec = cf.strict_extract_prop(tracker.extract_prop)(
            pick.get("bet", ""), pick.get("line_num"), stat_map)
        if not spec:
            return None, "could not parse player/stat/side/threshold"
        market_id = cf.market_for_spec(spec, sport=sport)
        if market_id is None:
            return None, "stat has no BettingPros market id"
        for ev in pool:
            rows = [o for o in offers(ev, market_id)
                    if tracker._normalize_name(((o.get("participants") or [{}])[0]).get("name") or "")
                    == spec["player"]]
            if len(rows) != 1:
                continue
            close, updated = _prop_close(rows[0], float(spec["threshold"]))
            # A quote abandoned days earlier is not a close. Game lines check this too.
            if close and cc.consensus_is_fresh(updated, ev["start"]):
                hits.append((ev, {"close": close, "side": spec["side"], "market": "prop",
                                  "quote_updated": updated}))
    elif kind in cc.GAME_LINE_KIND:
        for ev in pool:
            just_before = ev["start"] - timedelta(minutes=1)
            snaps, _ = cc.capture_game_lines(
                [dict(pick, result=None, game_time=None)], just_before, window_minutes=2,
                events_for=lambda _d, _ev=ev: [_ev],
                fetch_ladders=lambda _e, mk, _ev=ev: [
                    lad for lad in map(bp.game_line_ladder, offers(_ev, mk)) if lad],
                market_for_kind=cf.GAME_LINE_MARKET.get(sport, {}).get,
                classify_bet=tracker.classify_bet)
            if pick["id"] in snaps:
                hits.append((ev, snaps[pick["id"]]))
    else:
        return None, f"{kind} is not priced"

    if not hits:
        return None, "no pre-game two-way price at the bet's number"
    if len(hits) > 1:
        return None, "matches more than one game"
    ev, info = hits[0]
    return dict(info, event_id=ev["id"], captured_at=now.isoformat(), minutes_before_start=0.0,
                vintage="close", source="bettingpros_consensus", method="frozen"), None


def _prop_close(offer, threshold):
    """({'over': odds, 'under': odds}, stamp) from the consensus at exactly `threshold`."""
    import value_engine as ve
    parsed = ve.quotes_from_offer(offer, "prop")
    labels = [str(x).lower() for x in parsed["labels"] or ()]
    if sorted(labels) != ["over", "under"]:
        return None, None
    at_line = [q for q in parsed["quotes"] if q.get("book_id") == 0
               and cc._same_number(q.get("line"), threshold)]
    if len(at_line) != 1:
        return None, None
    q = at_line[0]
    if any(ve.is_placeholder_odds(q[k]) for k in ("odds_a", "odds_b")):
        return None, None
    return ({labels[0]: cf._fmt_odds(q["odds_a"]), labels[1]: cf._fmt_odds(q["odds_b"])},
            q.get("updated"))


def closes_for_picks(picks, *, tracker, bp, now=None, get_json=None, since=None):
    """Closes for settled picks that have no de-vigged CLV, newest first.

    Returns ({pick_id: close_info}, {pick_id: why not}, stopped), where `stopped` is None
    or the reason the feed ended the run early. `since` limits it to recent pick dates.
    """
    now = now or datetime.now(timezone.utc)
    get = polite(get_json or bp._live_get_json)
    todo = sorted((p for p in picks if p.get("result") in ("win", "loss", "push")
                   and p.get("clv_devig") is None and cc._sport_of(p) in cf.CLOSE_SPORTS
                   and (since is None or (p.get("date") or "") >= since)),
                  key=lambda p: p.get("date") or "", reverse=True)
    days, markets, closes, missed = {}, {}, {}, {}
    for pick in todo:
        sport, date = cc._sport_of(pick), pick.get("date")

        def offers(ev, market_id, sport=sport):
            key = (sport, ev["id"], market_id)
            if key not in markets:
                markets[key] = frozen_offers(
                    bp.fetch_raw_offers(ev["id"], market_id, sport=sport, get_json=get),
                    ev["start"])
            return markets[key]
        try:
            if (sport, date) not in days:
                days[(sport, date)] = _events(bp, sport, date, get)
            info, why = close_for_pick(pick, events=days[(sport, date)], offers=offers,
                                       tracker=tracker, bp=bp, now=now)
        except FeedStopped as e:
            return closes, missed, str(e)
        except FeedRefused:
            info, why = None, "the feed gave no answer for this game; retried next run"
        except Exception as e:                       # noqa: BLE001 - one bad row, one skip
            info, why = None, f"error: {type(e).__name__}: {e}"
        if info:
            closes[pick["id"]] = info
        else:
            missed[pick["id"]] = why
    return closes, missed, None


def _events(bp, sport, date, get):
    out = []
    for ev in bp.fetch_events(sport, date, get_json=get):
        start = cc._parse_scheduled(ev.get("scheduled"))
        if ev.get("id") is not None and start is not None:
            out.append({"id": ev["id"], "start": start,
                        "participants": ev.get("participants") or []})
    return out


# ── V3 observations ───────────────────────────────────────────────────────────

def closes_for_observations(store, *, bp, now=None, get_json=None, since=None):
    """(updates, stopped) for started observations missing either close.

    A close captured live is never replaced; only a missing one is filled, and each
    filled one says `"method": "frozen"`.
    """
    now = now or datetime.now(timezone.utc)
    get = polite(get_json or bp._live_get_json)
    markets, updates = {}, {}
    todo = [o for o in (store or {}).get("observations") or []
            if has_settled(cc._obs_start(o), now)
            and (since is None or (o.get("scan_date") or "") >= since)
            and not all((o.get("close") or {}).get(k) for k in ("retail_consensus", "exchange"))]
    for obs in sorted(todo, key=lambda o: o["start_utc"], reverse=True):
        start = cc._obs_start(obs)

        def fetch(sport, event_id, market_id, start=start):
            key = (sport, event_id, market_id)
            if key not in markets:
                markets[key] = frozen_offers(
                    bp.fetch_raw_offers(event_id, market_id, sport=sport, get_json=get), start)
            return markets[key]
        try:
            fetch(obs.get("sport"), obs.get("event_id"), obs.get("market_id"))
        except FeedStopped as e:
            return updates, str(e)
        except FeedRefused:
            continue
        have = obs.get("close") or {}
        # Judged one minute before the start, through the same code as a live capture.
        found, _ = cc.capture_observations({"observations": [dict(obs, close=None)]},
                                           start - timedelta(minutes=1), fetch_offers=fetch,
                                           window_minutes=2)
        new = (found.get(obs.get("id")) or {}).get("close") or {}
        fill = {k: dict(new[k], captured_at=now.isoformat(), minutes_before_start=0.0,
                        method="frozen")
                for k in ("retail_consensus", "exchange") if new.get(k) and not have.get(k)}
        if not fill:
            continue
        close = dict({"retail_consensus": None, "exchange": None, "side": obs.get("side"),
                      "captured_at": now.isoformat(), "minutes_before_start": 0.0}, **have)
        close.update(fill)
        fracs = {"exchange": "realized_clv_exchange_frac",
                 "retail_consensus": "realized_clv_retail_frac"}
        updates[obs["id"]] = dict({"close": close}, **{
            f: found[obs["id"]][f] if k in fill else obs.get(f) for k, f in fracs.items()})
    return updates, None
