"""Scheduled NBA props must beat the exchange price (ADR 0015). The failure that matters
is a pick logged unchecked, or checked against the wrong side, number, player or game."""
import argparse
import contextlib
import io
import unittest
from datetime import timedelta
from unittest import mock

from test_frozen_close import BKN, BOS, DAL, ORL, START, Feed, at, book, bp, tracker, _load

gate = _load("exchange_gate")
NOW = START - timedelta(hours=2)
FRESH = at(-125)
BET = "Santi Aldama Under 9.5 Points (DAL @ BKN)"


def market(over=122, under=-124, line=9.5, name="Santi Aldama", stamp=FRESH, books=(60, 68), flip=False):
    sels = [{"label": lab, "selection": lab.lower(), "books": [book(b, line, c, stamp) for b in books]}
            for lab, c in (("Over", over), ("Under", under))]
    return {"participants": [{"name": name}], "selections": sels[::-1] if flip else sels}


def check(offers, bet=BET, line="-115 @ BetRivers", num=9.5, events=((1, START, (DAL, BKN)),), **kw):
    feed = Feed(list(events), {(1, 156): offers} if isinstance(offers, list) else offers, **kw)
    return gate.check(bet, line, num, "2026-12-15", tracker=tracker, bp=bp, now=NOW, get_json=feed)


class TestCheck(unittest.TestCase):
    def test_price_better_than_the_exchanges_passes_and_worse_fails(self):
        good, bad = check([market()]), check([market()], line="-140 @ BetRivers")
        self.assertTrue(good["ok"], good)
        self.assertAlmostEqual(good["fair_p"], 0.551, places=2)
        self.assertGreater(good["clv_pct"], 0)
        self.assertFalse(bad["ok"])
        self.assertLess(bad["clv_pct"], 0)

    def test_the_side_follows_the_label_not_the_order(self):
        for flip in (False, True):
            self.assertAlmostEqual(check([market(flip=flip)])["fair_p"], 0.551, places=2)
            over = check([market(flip=flip)], bet=BET.replace("Under", "Over"))
            self.assertAlmostEqual(over["fair_p"], 0.449, places=2)
            self.assertFalse(over["ok"])

    def test_anything_uncheckable_is_a_no(self):
        cases = {
            "other number": check([market(line=10.5)]),
            "one exchange": check([market(books=(60,))]),
            "retail only": check([market(books=(12, 19))]),
            "old quote": check([market(stamp=at(-300))]),
            "other player": check([market(name="Someone Else")]),
            "listed twice": check([market(), market()]),
            "feed down": check([market()], refuse=["/"]),
            "combo stat": check([market()], bet="Santi Aldama Under 9.5 Points + Assists (DAL @ BKN)"),
            "game started": check([market()], events=((1, NOW - timedelta(minutes=5), (DAL, BKN)),)),
        }
        for name, got in cases.items():
            with self.subTest(name):
                self.assertFalse(got["ok"], got)

    def test_the_named_game_is_used(self):
        got = check({(1, 156): [market()], (2, 156): [market(over=-300, under=290)]},
                    events=((2, START, (BOS, ORL)), (1, START, (DAL, BKN))))
        self.assertTrue(got["ok"], got)


class TestLogging(unittest.TestCase):
    def log(self, answer, run_type="scheduled", sport="NBA", bet=BET, bet_type="prop"):
        picks, rejected = [], []
        args = argparse.Namespace(
            model="v1-trends", sport=sport, bet=bet, line="-115 @ BetRivers", units=1, score=7.0,
            edge="gap", primary_edge_type="cross_book_gap", run_type=run_type,
            source_evidence_json='[{"source":"BettingPros","status":"usable","freshness":"now"}]',
            override_validation="", bet_type=bet_type, line_num=9.5, game_time="")
        look = mock.Mock(return_value=answer)
        with mock.patch.object(tracker, "load_picks", return_value=picks), \
             mock.patch.object(tracker, "save_picks"), \
             mock.patch.object(tracker, "check_exchange_price", look), \
             mock.patch.object(tracker, "record_rejected_candidate", side_effect=rejected.append), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
             contextlib.suppress(SystemExit):
            tracker.cmd_log(args)
        return picks, rejected, look.called

    def test_only_a_yes_is_logged(self):
        yes, no = {"ok": True, "reason": "fine"}, {"ok": False, "reason": "exchange check: worse"}
        self.assertEqual(self.log(yes)[0][0]["exchange_check"], yes)
        picks, rejected, _ = self.log(no)
        self.assertEqual(picks, [])
        self.assertIn("exchange check", rejected[0]["rejection_reason"])

    def test_other_sports_game_lines_and_manual_runs_are_not_checked(self):
        no = {"ok": False, "reason": "x"}
        for kw in ({"sport": "NFL"}, {"run_type": "manual"},
                   {"bet_type": "total", "bet": "Mavericks @ Nets Under 9.5"}):
            picks, _, asked = self.log(no, **kw)
            self.assertEqual((len(picks), asked), (1, False), kw)

    def test_a_crash_in_the_check_is_a_no(self):
        with mock.patch.dict("sys.modules", {"exchange_gate": None}):
            self.assertFalse(tracker.check_exchange_price(BET, "-115", 9.5, "2026-12-15")["ok"])


if __name__ == "__main__":
    unittest.main()
