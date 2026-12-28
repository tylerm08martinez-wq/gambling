"""The V3 trial's rules (ADR 0014): what counts as a bet, when it ends, what passes."""
import datetime as dt
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


t, hb = _load("v3_trial"), _load("check_heartbeat")
FIRST = dt.date(2026, 12, 29)
LATE = dt.date(2027, 3, 2)


def bet(i, clv=0.04, day=0, **kw):
    return dict({"sport": "NBA", "kind": "prop", "event_id": i, "market_id": 157,
                 "participant": f"P{i}", "side": "Under", "projected_clv": 0.05,
                 "scan_date": str(FIRST + dt.timedelta(days=day)),
                 "realized_clv_exchange_frac": clv}, **kw)


def store(bets, days=62, status="ok"):
    return {"observations": bets, "runs": [
        {"scan_date": str(FIRST + dt.timedelta(days=d)), "status": status} for d in range(days)]}


def spread(n, mean):
    return [bet(i, mean + (0.05 if i % 2 else -0.05), day=i // 4) for i in range(n)]


class TestWhatCounts(unittest.TestCase):
    def test_one_bet_at_many_books_or_days_is_one_bet_at_the_first_best_price(self):
        rows = [bet(1, day=1, projected_clv=0.20), bet(1, day=0, projected_clv=0.03, line=1),
                bet(1, day=0, projected_clv=0.06, line=2)]
        got = t.distinct_bets(rows)
        self.assertEqual([b["line"] for b in got], [2])

    def test_other_sports_game_lines_and_dates_outside_the_trial_are_ignored(self):
        self.assertEqual(t.distinct_bets([
            bet(1, sport="NFL"), bet(2, kind="total"), bet(3, day=-1), bet(4, day=62)]), [])


class TestVerdict(unittest.TestCase):
    def verdict(self, bets, today=LATE, **kw):
        return t.evaluate(store(bets, **kw), today)

    def test_no_result_is_shown_before_the_end(self):
        r = self.verdict(spread(50, 0.04), today=FIRST + dt.timedelta(days=20))
        self.assertEqual(r, {"done": False, "bets": 50})
        self.assertNotIn("%", t.describe(r))

    def test_ends_on_the_day_of_the_100th_bet_and_ignores_later_ones(self):
        r = self.verdict(spread(140, 0.04), today=FIRST + dt.timedelta(days=40))
        self.assertEqual((r["verdict"], r["bets"], r["last"]), ("PASS", 100, "2027-01-22"))

    def test_waits_for_the_last_closes(self):
        self.assertFalse(self.verdict(spread(100, 0.04), today=dt.date(2027, 1, 23))["done"])

    def test_zero_or_worse_is_dropped_and_a_weak_plus_is_inconclusive(self):
        self.assertEqual(self.verdict(spread(100, -0.01))["verdict"], "DROP")
        self.assertEqual(self.verdict(spread(100, 0.005))["verdict"], "INCONCLUSIVE")

    def test_thin_data_never_passes_or_drops(self):
        for mean in (0.04, -0.04):
            self.assertEqual(self.verdict(spread(59, mean))["verdict"], "INCONCLUSIVE")
            self.assertEqual(self.verdict(spread(100, mean), days=15)["verdict"], "INCONCLUSIVE")
            self.assertEqual(self.verdict(spread(100, mean), status="failed")["verdict"], "INCONCLUSIVE")
            gaps = [dict(b, realized_clv_exchange_frac=None) if i % 5 else b
                    for i, b in enumerate(spread(100, mean))]
            self.assertEqual(self.verdict(gaps)["verdict"], "INCONCLUSIVE")

    def test_a_missing_close_counts_as_zero(self):
        rows = [bet(i, 0.04 if i % 4 else None, day=i // 4) for i in range(100)]
        r = self.verdict(rows)
        self.assertAlmostEqual(r["mean"], 0.03)
        self.assertAlmostEqual(r["measured_mean"], 0.04)

    def test_bets_in_one_game_are_not_independent(self):
        apart = t.mean_and_se([(i, 1.0 if i < 5 else 0.0) for i in range(10)])[1]
        together = t.mean_and_se([(i // 5, 1.0 if i < 5 else 0.0) for i in range(10)])[1]
        self.assertGreater(together, apart * 2)

    def test_no_bets_at_all_does_not_crash(self):
        self.assertEqual(self.verdict([])["verdict"], "INCONCLUSIVE")
        t.describe(self.verdict([]))


class TestNotice(unittest.TestCase):
    def test_the_nightly_alarm_reports_the_result_on_mondays_only(self):
        with tempfile.TemporaryDirectory() as d:
            obs, status = Path(d) / "o.json", Path(d) / "s.json"
            obs.write_text(json.dumps(store([dict(b, close={"x": 1}) for b in spread(100, 0.04)])))
            for day, code in (("2027-03-08", 1), ("2027-03-09", 0)):
                status.write_text(json.dumps({"date": day}))
                self.assertEqual(hb.main(["--alarm", "--status", str(status), "--observations",
                                          str(obs), "--today", day]), code)

    def test_a_broken_file_never_breaks_the_alarm(self):
        self.assertIsNone(t.finished_notice("/nonexistent", LATE))


if __name__ == "__main__":
    unittest.main()
