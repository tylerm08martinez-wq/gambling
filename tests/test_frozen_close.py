"""Closes read back after the game (ADR 0012). The silent failures worth pinning:
an in-game price taken as the close, a close from another game or player, a refused
request recorded as "no price", and a measured value being overwritten.
"""
import copy
import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_DIR = Path(__file__).parent.parent / ".agents" / "skills" / "bet-tracker"
sys.path.insert(0, str(_DIR))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bp, tracker, cc, fz = map(_load, ("bettingpros", "tracker", "close_capture", "frozen_close"))

START = datetime(2026, 12, 16, 0, 30, tzinfo=timezone.utc)      # 5:30 PM Arizona, 12-15
NOW = START + timedelta(days=3)


def at(minutes, start=START):
    return (start + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def book(bid, line, cost, stamp):
    return {"id": bid, "lines": [{"line": line, "cost": cost, "updated": stamp, "active": True}]}


def prop(player, line=9.5, over=100, under=-125, stamp=None, books=(0,)):
    stamp = stamp or at(1)
    return {"participants": [{"name": player}], "selections": [
        {"label": "Over", "selection": "over", "books": [book(b, line, over, stamp) for b in books]},
        {"label": "Under", "selection": "under", "books": [book(b, line, under, stamp) for b in books]}]}


def team(abbr, name, city):
    return {"id": abbr, "name": name, "team": {"city": city, "abbreviation": abbr}}


DAL, BKN = team("DAL", "Mavericks", "Dallas"), team("BKN", "Nets", "Brooklyn")
BOS, ORL = team("BOS", "Celtics", "Boston"), team("ORL", "Magic", "Orlando")


class Feed:
    """A fake BettingPros: events by id, and offers by (event id, market id)."""

    def __init__(self, events, offers, refuse=()):
        self.events, self.offers, self.refuse, self.asked = events, offers, refuse, []

    def __call__(self, url):
        self.asked.append(url)
        if any(r in url for r in self.refuse):
            return None
        if "/events" in url:
            return {"events": [{"id": i, "scheduled": s.strftime("%Y-%m-%d %H:%M:%S"),
                                "participants": list(t)} for i, s, t in self.events]}
        q = dict(kv.split("=") for kv in url.split("?")[1].split("&"))
        return {"offers": self.offers.get((int(q["event_id"]), int(q["market_id"])), []),
                "_pagination": {"total_pages": 1}}


def pick(**kw):
    return dict({"id": "p1", "date": "2026-12-15", "sport": "NBA", "result": "loss",
                 "bet": "Santi Aldama Under 9.5 Points (DAL @ BKN)", "bet_type": "prop",
                 "line": "-125 @ Fanatics", "line_num": 9.5, "game_time": "5:30 PM",
                 "closing_line": None, "clv": None, "clv_devig": None}, **kw)


GAME = (1, START, (DAL, BKN))


class Base(unittest.TestCase):
    def setUp(self):
        def no_network(url):
            raise AssertionError(f"test reached the real feed: {url}")
        for p in (mock.patch.object(fz, "PAUSE_SEC", 0),
                  mock.patch.object(bp, "_live_get_json", no_network)):
            p.start()
            self.addCleanup(p.stop)

    def closes(self, picks, feed, **kw):
        return fz.closes_for_picks(picks, tracker=tracker, bp=bp, now=NOW, get_json=feed, **kw)


class TestOnlyPreGameQuotes(Base):
    def test_quote_frozen_at_the_start_is_the_close(self):
        got, missed, stop = self.closes([pick()], Feed([GAME], {(1, 156): [prop("Santi Aldama")]}))
        self.assertEqual(got["p1"]["close"], {"over": "+100", "under": "-125"})
        self.assertEqual((got["p1"]["side"], got["p1"]["method"]), ("under", "frozen"))
        self.assertEqual((missed, stop), ({}, None))

    def test_in_game_or_unstamped_quotes_are_never_a_close(self):
        for stamp in (at(3.1), at(45), "", "garbage"):
            with self.subTest(stamp=stamp):
                offer = prop("Santi Aldama")
                for sel in offer["selections"]:
                    sel["books"][0]["lines"][0]["updated"] = stamp
                got, missed, _ = self.closes([pick()], Feed([GAME], {(1, 156): [offer]}))
                self.assertEqual(got, {})
                self.assertIn("p1", missed)

    def test_a_game_that_has_not_settled_is_left_alone(self):
        feed = Feed([GAME], {(1, 156): [prop("Santi Aldama")]})
        got, _, _ = fz.closes_for_picks([pick()], tracker=tracker, bp=bp, get_json=feed,
                                        now=START + timedelta(minutes=10))
        self.assertEqual(got, {})

    def test_filter_does_not_change_the_raw_feed(self):
        raw = [prop("X", stamp=at(2))]
        before = copy.deepcopy(raw)
        fz.frozen_offers(raw, START)
        self.assertEqual(raw, before)


class TestRightBet(Base):
    def test_wrong_line_player_or_side_label_stays_unmeasured(self):
        for offers in ([prop("Santi Aldama", line=10.5)], [prop("Someone Else")],
                       [prop("Santi Aldama"), prop("Santi Aldama", over=150)]):
            got, _, _ = self.closes([pick()], Feed([GAME], {(1, 156): offers}))
            self.assertEqual(got, {})

    def test_doubleheader_uses_the_pick_time_or_refuses(self):
        late = START + timedelta(hours=4)
        events = [GAME, (2, late, (DAL, BKN))]
        offers = {(1, 156): [prop("Santi Aldama", under=-125)],
                  (2, 156): [prop("Santi Aldama", under=-150, stamp=at(1, late))]}
        got, _, _ = self.closes([pick(game_time="9:30 PM AZ")], Feed(events, offers))
        self.assertEqual(got["p1"]["close"]["under"], "-150")
        got, missed, _ = self.closes([pick(game_time=None)], Feed(events, offers))
        self.assertEqual((got, missed["p1"]), ({}, "matches more than one game"))

    def test_doubleheader_never_borrows_the_other_games_price(self):
        """Only game 1 is priced at the bet's number; the bet is on game 2."""
        late = START + timedelta(hours=4)
        offers = {(1, 156): [prop("Santi Aldama")],
                  (2, 156): [prop("Santi Aldama", line=10.5, stamp=at(1, late))]}
        got, missed, _ = self.closes([pick(game_time="9:30 PM")],
                                     Feed([GAME, (2, late, (DAL, BKN))], offers))
        self.assertEqual(got, {})
        self.assertIn("p1", missed)

    def test_a_quote_abandoned_days_earlier_is_not_a_close(self):
        got, _, _ = self.closes([pick()], Feed([GAME], {
            (1, 156): [prop("Santi Aldama", stamp=at(-4 * 24 * 60))]}))
        self.assertEqual(got, {})

    def test_moneyline_takes_the_bet_teams_side(self):
        def ml(a, b, pa, pb):
            return {"participants": [], "selections": [
                {"participant": t, "selection": t, "label": t, "books": [book(0, 0, c, at(1))]}
                for t, c in ((a, pa), (b, pb))]}
        feed = Feed([(3, START, (BOS, ORL)), GAME],
                    {(1, 127): [ml("DAL", "BKN", 140, -160)], (3, 127): [ml("BOS", "ORL", -300, 250)]})
        p = pick(bet="Brooklyn Nets ML vs Dallas Mavericks", bet_type="ml", line_num=0,
                 line="-150 @ DK")
        got, missed, _ = self.closes([p], feed)
        self.assertEqual(got["p1"]["close"][got["p1"]["side"]], "-160", missed)


class TestRefusals(Base):
    OTHER = (2, START, (BOS, ORL))

    def two_picks(self):
        return [pick(), pick(id="p2", date="2026-12-14", bet="Santi Aldama Under 9.5 Points (BOS @ ORL)")]

    def test_two_refusals_in_a_row_stop_the_run(self):
        for refuse in ("/offers", "/events"):
            with self.subTest(refuse=refuse):
                feed = Feed([GAME, self.OTHER], {}, refuse=[refuse])
                got, missed, stop = self.closes(self.two_picks() + [pick(id="p3", date="2026-12-01")], feed)
                self.assertEqual(got, {})
                self.assertIn("refused", stop)
                self.assertNotIn("p3", missed)
                self.assertEqual(sum(refuse in u for u in feed.asked), 2, "must not keep asking")

    def test_one_broken_game_does_not_block_the_rest(self):
        feed = Feed([GAME, self.OTHER], {(2, 156): [prop("Santi Aldama")]}, refuse=["event_id=1&"])
        got, missed, stop = self.closes(self.two_picks(), feed)
        self.assertEqual((list(got), stop), (["p2"], None))
        self.assertIn("no answer", missed["p1"])

    def test_requests_are_spaced_out(self):
        naps = []
        get = fz.polite(lambda u: {"ok": 1}, pause=0.25, sleep=naps.append)
        get("a"), get("b")
        self.assertEqual(naps, [0.25, 0.25])


class TestObservations(Base):
    def obs(self, **kw):
        return dict({"id": "o1", "scan_date": "2026-12-15", "sport": "NBA", "event_id": 1,
                     "market_id": 156, "kind": "prop", "participant": "Santi Aldama",
                     "side": "Under", "line": 9.5, "odds": -125, "start_utc": "2026-12-16T00:30:00Z",
                     "close": None}, **kw)

    def run_obs(self, o, stamp=None):
        feed = Feed([GAME], {(1, 156): [prop("Santi Aldama", over=138, under=-142, stamp=stamp,
                                             books=(0, 60, 68))]})
        return fz.closes_for_observations({"observations": [o]}, bp=bp, now=NOW, get_json=feed)[0]

    def test_missing_closes_are_filled_and_labelled(self):
        u = self.run_obs(self.obs())["o1"]
        for k in ("exchange", "retail_consensus"):
            self.assertEqual(u["close"][k]["method"], "frozen")
        self.assertGreater(u["realized_clv_exchange_frac"], 0)

    def test_a_live_capture_is_kept(self):
        live = {"fair_p": 0.5, "minutes_before_start": 14.8}
        u = self.run_obs(self.obs(close={"exchange": live, "retail_consensus": None},
                                  realized_clv_exchange_frac=-0.1))["o1"]
        self.assertEqual(u["close"]["exchange"], live)
        self.assertEqual(u["realized_clv_exchange_frac"], -0.1)
        self.assertEqual(u["close"]["retail_consensus"]["method"], "frozen")

    def test_in_game_quotes_give_nothing(self):
        self.assertEqual(self.run_obs(self.obs(), stamp=at(20)), {})


class TestCommand(Base):
    def run_cmd(self, picks, frozen, snaps=None):
        with tempfile.TemporaryDirectory() as t:
            saved = {}
            args = mock.Mock(date="", days=0, force=False, apply=True)
            # Other test files load their own copies of these modules into sys.modules, and
            # the command imports by name. Pin ours, or it runs against the real feed.
            pinned = {"tracker": tracker, "bettingpros": bp, "close_capture": cc, "frozen_close": fz}
            with mock.patch.dict(sys.modules, pinned), \
                 mock.patch.object(tracker, "load_picks", return_value=picks), \
                 mock.patch.object(tracker, "save_picks", side_effect=lambda p: saved.update(p=p)), \
                 mock.patch.object(cc, "SNAPSHOT_FILE", f"{t}/c.json"), \
                 mock.patch.object(cc, "OBSERVATIONS_FILE", f"{t}/none.json"), \
                 mock.patch.object(fz, "closes_for_picks", return_value=(frozen, {}, None)), \
                 mock.patch("builtins.print"):
                cc.save_snapshots(snaps or {})
                tracker.cmd_backfill_clv(args)
                saved["snaps"] = json.load(open(f"{t}/c.json"))
        return saved

    INFO = {"close": {"over": "+120", "under": "-140"}, "side": "under", "market": "prop"}

    def test_fills_a_gap_records_its_source_and_leaves_measured_picks_alone(self):
        done = pick(id="done", clv_devig=3.0, clv=3.0, closing_line="-130")
        saved = self.run_cmd([pick(), copy.deepcopy(done)], {"p1": self.INFO},
                             snaps={"done": self.INFO})
        self.assertGreater(saved["p"][0]["clv_devig"], 0)
        self.assertEqual(saved["p"][1], done)
        self.assertIn("p1", saved["snaps"])

    def test_an_open_pick_is_not_measured_yet(self):
        saved = self.run_cmd([pick(id="open", result="open"), pick()], {"p1": self.INFO},
                             snaps={"open": self.INFO})
        self.assertIsNone(saved["p"][0]["clv_devig"])

    def test_a_hand_typed_close_without_clv_is_replaced(self):
        saved = self.run_cmd([pick(closing_line="Mets ML +110")], {"p1": self.INFO})
        self.assertEqual(saved["p"][0]["closing_line"], "-140")

    def test_a_pick_with_unreadable_odds_does_not_stop_the_others(self):
        bad = pick(id="bad", line="Mets ML even-ish")
        saved = self.run_cmd([bad, pick()], {"bad": self.INFO, "p1": self.INFO})
        self.assertIsNone(saved["p"][0]["clv_devig"])
        self.assertIsNotNone(saved["p"][1]["clv_devig"])
        self.assertNotIn("bad", saved["snaps"])


if __name__ == "__main__":
    unittest.main()
