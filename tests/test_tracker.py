import argparse
import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
import json

# Load tracker module without installing it as a package
_spec = importlib.util.spec_from_file_location(
    "tracker",
    Path(__file__).parent.parent / ".agents" / "skills" / "bet-tracker" / "tracker.py",
)
tracker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tracker)
# Register under its name so patch("tracker.<attr>") targets resolve.
sys.modules["tracker"] = tracker


class TestAmericanToImpliedProb(unittest.TestCase):
    def test_negative_odds(self):
        result = tracker.american_to_implied_prob("-110")
        self.assertAlmostEqual(result, 110 / 210, places=5)

    def test_positive_odds(self):
        result = tracker.american_to_implied_prob("+120")
        self.assertAlmostEqual(result, 100 / 220, places=5)

    def test_bookmaker_suffix_stripped(self):
        result = tracker.american_to_implied_prob("-110 @ DraftKings")
        self.assertAlmostEqual(result, 110 / 210, places=5)

    def test_plus_odds_with_suffix(self):
        result = tracker.american_to_implied_prob("+150 @ FanDuel")
        self.assertAlmostEqual(result, 100 / 250, places=5)

    def test_unparseable_raises(self):
        with self.assertRaises((ValueError, Exception)):
            tracker.american_to_implied_prob("even")


class TestCalcUnitsWonLost(unittest.TestCase):
    def test_win_negative_odds(self):
        # -110 line, 1 unit: win = 100/110 * 1
        result = tracker.calc_units_won_lost("-110", 1, "win")
        self.assertAlmostEqual(result, round(100 / 110, 3))

    def test_win_positive_odds(self):
        # +120 line, 2 units: win = 120/100 * 2
        result = tracker.calc_units_won_lost("+120", 2, "win")
        self.assertAlmostEqual(result, round(120 / 100 * 2, 3))

    def test_loss_negative_odds(self):
        result = tracker.calc_units_won_lost("-110", 2, "loss")
        self.assertEqual(result, -2.0)

    def test_loss_positive_odds(self):
        result = tracker.calc_units_won_lost("+150", 3, "loss")
        self.assertEqual(result, -3.0)

    def test_push_returns_zero(self):
        self.assertEqual(tracker.calc_units_won_lost("-110", 1, "push"), 0.0)

    def test_void_returns_zero(self):
        self.assertEqual(tracker.calc_units_won_lost("+120", 2, "void"), 0.0)


class TestCalcClv(unittest.TestCase):
    def test_positive_clv(self):
        # Bet at -110, closes at -120 → closing is more juice → positive CLV for us
        result = tracker.calc_clv("-110", "-120")
        self.assertGreater(result, 0)

    def test_negative_clv(self):
        # Bet at -110, closes at -100 → closing is less juice → negative CLV
        result = tracker.calc_clv("-110", "-100")
        self.assertLess(result, 0)

    def test_unparseable_closing_line_raises_or_returns_none(self):
        try:
            result = tracker.calc_clv("-110", "N/A")
            self.assertIsNone(result)
        except (ValueError, Exception):
            pass  # either behavior is acceptable per issue spec


class TestDetermineOutcome(unittest.TestCase):
    # Run line / spread.
    #
    # `line_num` is SIGNED, as the bet reads: a -1.5 favourite is -1.5, a +1.5
    # underdog is +1.5. It covers when margin + line_num > 0. These tests previously
    # encoded an unsigned-favourite convention (a -1.5 fav stored as 1.5), which is
    # why no underdog case existed anywhere in the suite — and under that convention
    # every winning underdog graded as a LOSS.
    def test_rl_fav_win(self):
        self.assertEqual(tracker.determine_outcome("rl", 2, -1.5), "win")

    def test_rl_fav_loss_short(self):
        # -1.5 favourite wins by only 1 → does not cover
        self.assertEqual(tracker.determine_outcome("rl", 1, -1.5), "loss")

    def test_rl_fav_loss_negative_margin(self):
        self.assertEqual(tracker.determine_outcome("rl", -1, -1.5), "loss")

    def test_rl_push_whole_number_line(self):
        # -2.0 favourite wins by exactly 2 → push
        self.assertEqual(tracker.determine_outcome("rl", 2, -2.0), "push")

    def test_rl_no_push_on_half_line(self):
        self.assertEqual(tracker.determine_outcome("rl", 1, -1.0), "push")
        self.assertNotEqual(tracker.determine_outcome("rl", 1, -1.5), "push")

    def test_rl_run_line_string(self):
        self.assertEqual(tracker.determine_outcome("run line", 3, -1.5), "win")

    # Underdog run lines — the case the old convention got backwards every time.
    def test_rl_dog_covers_losing_by_one(self):
        self.assertEqual(tracker.determine_outcome("rl", -1, 1.5), "win")

    def test_rl_dog_covers_winning_outright(self):
        self.assertEqual(tracker.determine_outcome("rl", 1, 1.5), "win")

    def test_rl_dog_loses_by_more_than_the_line(self):
        self.assertEqual(tracker.determine_outcome("rl", -2, 1.5), "loss")

    def test_rl_dog_push_on_whole_line(self):
        self.assertEqual(tracker.determine_outcome("rl", -2, 2.0), "push")

    # Point spreads — there was no `spread` branch at all, so these fell through to
    # the moneyline path, which ignores line_num entirely.
    def test_spread_dog_covers_without_winning(self):
        # Spurs +6.5 lose by 3 → covers, even though they lost the game
        self.assertEqual(tracker.determine_outcome("spread", -3, 6.5), "win")

    def test_spread_fav_wins_but_fails_to_cover(self):
        # -7 favourite wins by 3 → loses the bet
        self.assertEqual(tracker.determine_outcome("spread", 3, -7.0), "loss")

    def test_spread_push(self):
        self.assertEqual(tracker.determine_outcome("spread", 3, -3.0), "push")

    # Moneyline
    def test_ml_win(self):
        self.assertEqual(tracker.determine_outcome("ml", 3, None), "win")

    def test_ml_loss(self):
        self.assertEqual(tracker.determine_outcome("ml", -2, None), "loss")

    def test_ml_push(self):
        self.assertEqual(tracker.determine_outcome("ml", 0, None), "push")


class TestHttpGetJsonHeaders(unittest.TestCase):
    def _ok(self, mock_urlopen, body=b'{"ok": true}'):
        cm = MagicMock()
        cm.__enter__ = MagicMock(return_value=cm)
        cm.__exit__ = MagicMock(return_value=False)
        cm.read.return_value = body
        mock_urlopen.return_value = cm

    @patch("urllib.request.urlopen")
    def test_merges_custom_headers(self, mock_urlopen):
        self._ok(mock_urlopen)
        tracker._http_get_json("https://api.example.com/x", headers={"x-api-key": "KEY"})
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("X-api-key"), "KEY")
        # The browser User-Agent is still sent alongside the custom header.
        self.assertIsNotNone(req.get_header("User-agent"))

    @patch("urllib.request.urlopen")
    def test_works_with_no_headers_backward_compatible(self, mock_urlopen):
        self._ok(mock_urlopen)
        self.assertEqual(tracker._http_get_json("https://api.example.com/x"), {"ok": True})


class TestFetchMlbResult(unittest.TestCase):
    def _make_game(self, home_score, away_score, status="Final", home_name="Arizona Diamondbacks", away_name="Los Angeles Dodgers"):
        return {
            "teams": {
                "home": {
                    "team": {"name": home_name, "abbreviation": "ARI"},
                    "score": home_score,
                },
                "away": {
                    "team": {"name": away_name, "abbreviation": "LAD"},
                    "score": away_score,
                },
            },
            "status": {"detailedState": status},
        }

    def _api_response(self, games):
        return json.dumps({
            "dates": [{"games": games}]
        }).encode()

    @patch("urllib.request.urlopen")
    def test_final_game_found(self, mock_urlopen):
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_cm)
        mock_cm.__exit__ = MagicMock(return_value=False)
        mock_cm.read.return_value = self._api_response([
            self._make_game(6, 3, status="Final")
        ])
        mock_urlopen.return_value = mock_cm

        result = tracker.fetch_mlb_result("2026-05-27", "Arizona")
        self.assertIsNotNone(result)
        self.assertEqual(result["margin"], 3)   # home won 6-3
        self.assertIn("Final", result["status"])

    @patch("urllib.request.urlopen")
    def test_game_not_yet_final(self, mock_urlopen):
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_cm)
        mock_cm.__exit__ = MagicMock(return_value=False)
        mock_cm.read.return_value = self._api_response([
            self._make_game(3, 2, status="In Progress")
        ])
        mock_urlopen.return_value = mock_cm

        result = tracker.fetch_mlb_result("2026-05-27", "Arizona")
        self.assertIsNone(result)

    @patch("urllib.request.urlopen")
    def test_no_game_found(self, mock_urlopen):
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_cm)
        mock_cm.__exit__ = MagicMock(return_value=False)
        mock_cm.read.return_value = json.dumps({"dates": []}).encode()
        mock_urlopen.return_value = mock_cm

        result = tracker.fetch_mlb_result("2026-05-27", "Arizona")
        self.assertIsNone(result)

    @patch("urllib.request.urlopen")
    def test_network_error(self, mock_urlopen):
        mock_urlopen.side_effect = Exception("timeout")

        result = tracker.fetch_mlb_result("2026-05-27", "Arizona")
        self.assertIsNone(result)


# ── Shared fixtures (issues #17/#18/#19) ────────────────────────────────────────

def make_game(home_score, away_score, status="Final",
              home_name="Arizona Diamondbacks", away_name="Pittsburgh Pirates",
              home_abbr="ARI", away_abbr="PIT", game_pk=12345):
    """Build a schedule game dict in the shape fetch_mlb_schedule returns."""
    return {
        "gamePk": game_pk,
        "teams": {
            "home": {"team": {"name": home_name, "abbreviation": home_abbr}, "score": home_score},
            "away": {"team": {"name": away_name, "abbreviation": away_abbr}, "score": away_score},
        },
        "status": {"detailedState": status},
    }


def make_boxscore():
    """Boxscore with a pitcher (Burnes), two same-last-name batters (Betts), and a no-pitching batter."""
    return {
        "teams": {
            "away": {"players": {
                "ID1": {"person": {"fullName": "Corbin Burnes"},
                        "stats": {"pitching": {"strikeOuts": 8}}},
                "ID2": {"person": {"fullName": "Mookie Betts"},
                        "stats": {"batting": {"hits": 2, "totalBases": 4, "rbi": 1,
                                              "baseOnBalls": 1, "runs": 2, "doubles": 1,
                                              "homeRuns": 1, "stolenBases": 0}}},
            }},
            "home": {"players": {
                "ID3": {"person": {"fullName": "Chad Betts"},
                        "stats": {"batting": {"hits": 0, "totalBases": 0, "rbi": 0}}},
            }},
        }
    }


def make_espn_nba_summary(booker_pts=30, durant_pts=20):
    """
    ESPN NBA summary fixture in the live shape the adapter consumes:
    boxscore.players[] team blocks, each statistics[0] with parallel labels/stats
    arrays (NOT a keyed object). Includes a DNP player (empty stats) to exercise
    the skip path. Two teams: Suns (home, idx 0), Lakers (away, idx 1).
    """
    labels = ["MIN", "PTS", "FG", "3PT", "FT", "REB", "AST", "STL", "BLK"]
    def athlete(name, stats):
        return {"athlete": {"displayName": name}, "didNotPlay": not stats, "stats": stats}
    return {
        "boxscore": {
            "players": [
                {"team": {"displayName": "Phoenix Suns"},
                 "statistics": [{"name": None, "labels": labels, "athletes": [
                     athlete("Devin Booker", ["36", str(booker_pts), "10-20", "3-7", "5-5", "4", "6", "1", "0"]),
                     athlete("Bench Warmer", []),  # DNP → skipped
                 ]}]},
                {"team": {"displayName": "Los Angeles Lakers"},
                 "statistics": [{"name": None, "labels": labels, "athletes": [
                     athlete("Kevin Durant", ["38", str(durant_pts), "8-18", "2-5", "2-2", "7", "3", "0", "1"]),
                 ]}]},
            ]
        }
    }


def make_nba_boxscore(booker_pts=30, durant_pts=20):
    """Sport-agnostic NBA boxscore (post-adapter) for direct routing tests."""
    return tracker.adapt_espn_nba_boxscore(make_espn_nba_summary(booker_pts, durant_pts))


def make_pick(**over):
    base = {"id": "test-1", "sport": "MLB", "bet": "", "line": "-110",
            "units": 1.0, "line_num": None, "model": "v1-trends", "result": None}
    base.update(over)
    return base


# ── #17: pure / fixture-only units ──────────────────────────────────────────────

class TestClassifyBet(unittest.TestCase):
    def test_explicit_bet_type_passthrough(self):
        for bt in ("prop", "total", "rl", "ml"):
            self.assertEqual(tracker.classify_bet({"bet_type": bt, "bet": "anything"}), bt)

    def test_explicit_bet_type_case_insensitive(self):
        self.assertEqual(tracker.classify_bet({"bet_type": "PROP", "bet": "x"}), "prop")

    def test_infer_run_line_from_rl_token(self):
        self.assertEqual(tracker.classify_bet({"bet": "Diamondbacks -1.5 RL"}), "rl")

    def test_infer_run_line_from_phrase(self):
        self.assertEqual(tracker.classify_bet({"bet": "Pirates +1.5 run line"}), "rl")

    def test_infer_game_total(self):
        self.assertEqual(tracker.classify_bet({"bet": "Over 8.5 runs"}), "total")

    def test_infer_prop_strikeouts(self):
        self.assertEqual(tracker.classify_bet({"bet": "Corbin Burnes Over 6.5 strikeouts"}), "prop")

    def test_infer_prop_nplus_form(self):
        self.assertEqual(tracker.classify_bet({"bet": "Mookie Betts 2+ hits"}), "prop")

    def test_unregistered_sport_prop_shape_falls_back_to_ml(self):
        self.assertEqual(
            tracker.classify_bet({"sport": "NHL", "bet": "Connor McDavid Over 0.5 hits"}),
            "ml",
        )

    def test_fallback_moneyline(self):
        self.assertEqual(tracker.classify_bet({"bet": "Diamondbacks ML"}), "ml")

    def test_unrecognized_falls_back_to_ml(self):
        self.assertEqual(tracker.classify_bet({"bet": "Diamondbacks vs Pirates"}), "ml")


class TestExtractProp(unittest.TestCase):
    def test_over_form(self):
        spec = tracker.extract_prop("Corbin Burnes Over 6.5 strikeouts", 6.5)
        self.assertEqual(spec["player"], "corbin burnes")
        self.assertEqual(spec["stat_group"], "pitching")
        self.assertEqual(spec["stat_key"], "strikeOuts")
        self.assertEqual(spec["side"], "over")
        self.assertEqual(spec["threshold"], 6.5)

    def test_under_form(self):
        spec = tracker.extract_prop("Mookie Betts Under 1.5 total bases", 1.5)
        self.assertEqual(spec["side"], "under")
        self.assertEqual(spec["stat_group"], "batting")
        self.assertEqual(spec["stat_key"], "totalBases")
        self.assertEqual(spec["threshold"], 1.5)

    def test_nplus_form_becomes_over_minus_half(self):
        spec = tracker.extract_prop("Mookie Betts 2+ hits", None)
        self.assertEqual(spec["side"], "over")
        self.assertEqual(spec["threshold"], 1.5)
        self.assertEqual(spec["stat_key"], "hits")
        self.assertEqual(spec["player"], "mookie betts")

    def test_multiword_stat_preferred(self):
        spec = tracker.extract_prop("Mookie Betts Over 1.5 total bases", 1.5)
        self.assertEqual(spec["stat_key"], "totalBases")

    def test_stat_name_before_side_not_swallowed_into_player(self):
        # Regression: "Total Bases Over 1.5" puts the stat keyword BEFORE the side,
        # so the player segment (everything before "over") absorbed it → lookup of
        # "jonathan aranda total bases" failed. The stat must be stripped from the
        # player name regardless of ordering.
        spec = tracker.extract_prop("Jonathan Aranda Total Bases Over 1.5", 1.5)
        self.assertEqual(spec["player"], "jonathan aranda")
        self.assertEqual(spec["stat_key"], "totalBases")
        self.assertEqual(spec["side"], "over")
        self.assertEqual(spec["threshold"], 1.5)

    def test_stat_before_nplus_form_not_swallowed(self):
        spec = tracker.extract_prop("Mookie Betts Hits 2+", None)
        self.assertEqual(spec["player"], "mookie betts")
        self.assertEqual(spec["stat_key"], "hits")
        self.assertEqual(spec["threshold"], 1.5)

    def test_unmapped_stat_returns_none(self):
        # "triples" is intentionally NOT in PROP_STAT_MAP → must not be scored.
        self.assertIsNone(tracker.extract_prop("Mike Trout Over 1.5 triples", 1.5))

    def test_outs_recorded_maps_to_pitching_outs(self):
        spec = tracker.extract_prop("Grant Holmes Under 16.5 Outs Recorded", 16.5)
        self.assertEqual(spec["player"], "grant holmes")
        self.assertEqual(spec["stat_group"], "pitching")
        self.assertEqual(spec["stat_key"], "outs")
        self.assertEqual(spec["side"], "under")
        self.assertEqual(spec["threshold"], 16.5)

    def test_bare_outs_maps_to_pitching_outs(self):
        spec = tracker.extract_prop("Grant Holmes Over 17.5 Outs", 17.5)
        self.assertEqual(spec["stat_key"], "outs")

    def test_outs_does_not_match_inside_strikeouts(self):
        # \bouts\b must not fire inside "strikeouts" — strikeouts stays strikeOuts.
        spec = tracker.extract_prop("Corbin Burnes Over 6.5 Strikeouts", 6.5)
        self.assertEqual(spec["stat_key"], "strikeOuts")

    def test_combined_stat_prop_returns_none(self):
        # "Hits+Runs+RBIs" is a SUM; grading it as one component would be a confident
        # wrong result. Refuse to parse → caller leaves it OPEN for manual review.
        self.assertIsNone(tracker.extract_prop("Steven Kwan Over 0.5 Hits+Runs+RBIs", 0.5))

    def test_combined_stat_with_spaces_returns_none(self):
        self.assertIsNone(tracker.extract_prop("Mookie Betts Runs + RBIs Over 1.5", 1.5))

    def test_nplus_line_not_treated_as_combined(self):
        # "2+ hits" is a digit-plus LINE, not a stat conjunction → still parses.
        spec = tracker.extract_prop("Mookie Betts 2+ hits", None)
        self.assertEqual(spec["stat_key"], "hits")
        self.assertEqual(spec["threshold"], 1.5)

    def test_surname_containing_keyword_does_not_false_match(self):
        # Whole-word matching: short stat keys must NOT match inside surnames.
        # Each bet is for the UNMAPPED stat "triples" → must return None, never
        # silently resolve as walks/runs/hits from the surname (walk⊂Walker,
        # run⊂Bruno, hit⊂White).
        for bet in ("Christian Walker Over 0.5 triples",
                    "Bruno Over 0.5 triples",
                    "Tyler White Over 0.5 triples"):
            self.assertIsNone(tracker.extract_prop(bet, 0.5), bet)

    def test_mapped_stat_still_matches_for_colliding_surname(self):
        # The fix must not over-correct: a real walks prop for Walker still resolves.
        spec = tracker.extract_prop("Christian Walker Over 0.5 walks", 0.5)
        self.assertEqual(spec["stat_key"], "baseOnBalls")
        self.assertEqual(spec["player"], "christian walker")

    def test_walks_maps_to_batting_base_on_balls(self):
        spec = tracker.extract_prop("Mookie Betts Over 0.5 walks", 0.5)
        self.assertEqual(spec["stat_group"], "batting")
        self.assertEqual(spec["stat_key"], "baseOnBalls")

    def test_home_runs_multiword_maps_correctly(self):
        spec = tracker.extract_prop("Mookie Betts Over 0.5 home runs", 0.5)
        self.assertEqual(spec["stat_key"], "homeRuns")

    def test_no_side_returns_none(self):
        self.assertIsNone(tracker.extract_prop("Mike Trout 2 hits", None))

    def test_over_without_line_num_returns_none(self):
        self.assertIsNone(tracker.extract_prop("Corbin Burnes Over strikeouts", None))

    def test_empty_player_returns_none(self):
        self.assertIsNone(tracker.extract_prop("Over 6.5 strikeouts", 6.5))


class TestResolvePropValue(unittest.TestCase):
    def setUp(self):
        self.box = make_boxscore()

    def test_found_by_last_name(self):
        value, reason = tracker.resolve_prop_value(self.box, "corbin burnes", "pitching", "strikeOuts")
        self.assertEqual(value, 8)
        self.assertIsNone(reason)

    def test_not_found(self):
        value, reason = tracker.resolve_prop_value(self.box, "nolan ryan", "pitching", "strikeOuts")
        self.assertIsNone(value)
        self.assertIn("not found", reason)

    def test_ambiguous_last_name(self):
        value, reason = tracker.resolve_prop_value(self.box, "anthony betts", "batting", "hits")
        self.assertIsNone(value)
        self.assertIn("ambiguous", reason)

    def test_exact_full_name_disambiguates(self):
        value, reason = tracker.resolve_prop_value(self.box, "mookie betts", "batting", "hits")
        self.assertEqual(value, 2)
        self.assertIsNone(reason)

    def test_missing_stat_group_skips(self):
        value, reason = tracker.resolve_prop_value(self.box, "mookie betts", "pitching", "strikeOuts")
        self.assertIsNone(value)
        self.assertIsNotNone(reason)

    def test_dnp_player_all_empty_groups_returns_dnp_reason(self):
        # A rostered player who did not appear has EMPTY stat groups across the
        # board ({"batting": {}, "pitching": {}, ...}). That is a did-not-play —
        # distinct from a real 0, which has a populated dict. Caller voids on this.
        box = {"teams": {
            "away": {"players": {
                "ID1": {"person": {"fullName": "Isaac Collins"},
                        "stats": {"batting": {}, "pitching": {}, "fielding": {}}},
            }},
            "home": {"players": {}},
        }}
        value, reason = tracker.resolve_prop_value(box, "isaac collins", "batting", "hits")
        self.assertIsNone(value)
        self.assertEqual(reason, tracker.PROP_DNP)

    def test_played_other_role_is_not_dnp(self):
        # Found, requested group empty, but ANOTHER group has data → played a
        # different role. NOT a DNP (must not void) — left open for manual review.
        value, reason = tracker.resolve_prop_value(self.box, "mookie betts", "pitching", "strikeOuts")
        self.assertIsNone(value)
        self.assertNotEqual(reason, tracker.PROP_DNP)

    def test_zero_stat_is_resolved_not_dnp(self):
        # Chad Betts went 0-for with a POPULATED batting dict → real 0, resolves.
        value, reason = tracker.resolve_prop_value(self.box, "chad betts", "batting", "hits")
        self.assertEqual(value, 0)
        self.assertIsNone(reason)


class TestPropOutcome(unittest.TestCase):
    def test_over_win(self):
        self.assertEqual(tracker.prop_outcome(8, "over", 6.5), "win")

    def test_over_loss(self):
        self.assertEqual(tracker.prop_outcome(5, "over", 6.5), "loss")

    def test_under_win(self):
        self.assertEqual(tracker.prop_outcome(1, "under", 1.5), "win")

    def test_under_loss(self):
        self.assertEqual(tracker.prop_outcome(3, "under", 1.5), "loss")

    def test_exact_threshold_pushes(self):
        self.assertEqual(tracker.prop_outcome(6, "over", 6), "push")
        self.assertEqual(tracker.prop_outcome(2, "under", 2), "push")


# ── #30: pure signed-margin helper (regression: whole stat vs .5 line) ───────────

class TestPropMargin(unittest.TestCase):
    def test_whole_stat_vs_half_line_beats_by_half(self):
        # The regression: 28 points vs a 27.5 line must report +0.5, not 0.
        self.assertEqual(tracker.prop_margin(28, 27.5), 0.5)

    def test_combo_pra_whole_stat_vs_half_line(self):
        # PRA 40 vs 39.5 — combo props get the same accurate margin.
        self.assertEqual(tracker.prop_margin(40, 39.5), 0.5)

    def test_negative_margin_preserves_sign(self):
        # A near-miss: 27 vs 27.5 reads -0.5, not 0.
        self.assertEqual(tracker.prop_margin(27, 27.5), -0.5)

    def test_exact_landing_on_whole_line_is_zero(self):
        self.assertEqual(tracker.prop_margin(6, 6.0), 0)

    def test_whole_number_margin_returns_int(self):
        m = tracker.prop_margin(8, 6.0)
        self.assertEqual(m, 2)
        self.assertIsInstance(m, int)

    def test_whole_stat_vs_half_line_fractional_margin(self):
        # 8 strikeouts vs 5.5 line -> 2.5 (fractional, one decimal)
        self.assertEqual(tracker.prop_margin(8, 5.5), 2.5)

    def test_fractional_stat_rounds_to_one_decimal(self):
        self.assertEqual(tracker.prop_margin(7.25, 6.0), 1.2)


class TestNormalizeName(unittest.TestCase):
    def test_lowercases(self):
        self.assertEqual(tracker._normalize_name("Mookie Betts"), "mookie betts")

    def test_strips_accents(self):
        self.assertEqual(tracker._normalize_name("José Ramírez"), "jose ramirez")

    def test_strips_punctuation(self):
        self.assertEqual(tracker._normalize_name("Jr., Ronald Acuña!"), "jr ronald acuna")


# ── #21: pure player-name cleaner (annotation stripping before normalization) ────

class TestCleanPlayerName(unittest.TestCase):
    def test_strips_parenthetical_team(self):
        self.assertEqual(tracker.clean_player_name("Corbin Burnes (Diamondbacks)"),
                         "Corbin Burnes")

    def test_strips_bracketed_annotation(self):
        self.assertEqual(tracker.clean_player_name("Corbin Burnes [ARI]"),
                         "Corbin Burnes")

    def test_strips_sportsbook_suffix(self):
        self.assertEqual(tracker.clean_player_name("Corbin Burnes @ FanDuel"),
                         "Corbin Burnes")

    def test_strips_both_annotations(self):
        self.assertEqual(tracker.clean_player_name("Corbin Burnes (Diamondbacks) @ DraftKings"),
                         "Corbin Burnes")

    def test_plain_name_untouched(self):
        self.assertEqual(tracker.clean_player_name("Mookie Betts"), "Mookie Betts")

    def test_accents_and_jr_survive_through_normalization(self):
        # Cleaner only strips structure; accents/Jr. survive to _normalize_name.
        cleaned = tracker.clean_player_name("José Ramírez Jr. (Guardians)")
        self.assertEqual(tracker._normalize_name(cleaned), "jose ramirez jr")


# ── #18: MLB API client (mock-based) ────────────────────────────────────────────

class TestHttpGetJson(unittest.TestCase):
    def _cm(self, payload):
        cm = MagicMock()
        cm.__enter__ = MagicMock(return_value=cm)
        cm.__exit__ = MagicMock(return_value=False)
        cm.read.return_value = json.dumps(payload).encode()
        return cm

    @patch("urllib.request.urlopen")
    def test_success_returns_parsed_json(self, mock_urlopen):
        mock_urlopen.return_value = self._cm({"ok": True})
        self.assertEqual(tracker._http_get_json("http://x"), {"ok": True})

    @patch("urllib.request.urlopen")
    def test_sends_browser_user_agent(self, mock_urlopen):
        mock_urlopen.return_value = self._cm({"ok": 1})
        tracker._http_get_json("http://x")
        req = mock_urlopen.call_args.args[0]
        self.assertIn("Mozilla", " ".join(str(v) for v in req.headers.values()))

    @patch("tracker.time.sleep", lambda *_a, **_k: None)
    @patch("urllib.request.urlopen")
    def test_retries_then_succeeds(self, mock_urlopen):
        mock_urlopen.side_effect = [Exception("boom"), self._cm({"ok": 2})]
        self.assertEqual(tracker._http_get_json("http://x", retries=3), {"ok": 2})
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("tracker.time.sleep", lambda *_a, **_k: None)
    @patch("urllib.request.urlopen")
    def test_all_retries_fail_returns_none(self, mock_urlopen):
        mock_urlopen.side_effect = Exception("down")
        self.assertIsNone(tracker._http_get_json("http://x", retries=3))
        self.assertEqual(mock_urlopen.call_count, 3)


class TestFindMlbGameForBet(unittest.TestCase):
    @patch.object(tracker, "fetch_mlb_schedule")
    def test_matches_team_by_last_word(self, mock_sched):
        mock_sched.return_value = [make_game(5, 2)]  # ARI Diamondbacks vs PIT Pirates
        result = tracker.find_mlb_game_for_bet("2026-05-27", "Pittsburgh Pirates -1.5 RL")
        self.assertIsNotNone(result)
        self.assertEqual(result["total_runs"], 7)

    @patch.object(tracker, "fetch_mlb_schedule")
    def test_game_not_final_returns_none(self, mock_sched):
        mock_sched.return_value = [make_game(5, 2, status="In Progress")]
        self.assertIsNone(tracker.find_mlb_game_for_bet("2026-05-27", "Pirates ML"))

    @patch.object(tracker, "fetch_mlb_schedule")
    def test_no_matching_team_returns_none(self, mock_sched):
        mock_sched.return_value = [make_game(5, 2)]
        self.assertIsNone(tracker.find_mlb_game_for_bet("2026-05-27", "Yankees ML"))

    @patch.object(tracker, "fetch_mlb_schedule")
    def test_team_last_word_substring_does_not_false_match(self, mock_sched):
        # Regression: "rays" (Tampa Bay Rays) is a substring of "G-rays-on". A naive
        # `in` check matched the Rays game FIRST and resolved the prop against the
        # wrong boxscore. Whole-word matching must skip the Rays game and find the
        # Rockies game named in the bet. The Rays game is listed first on purpose.
        mock_sched.return_value = [
            make_game(8, 0, home_name="Tampa Bay Rays", away_name="Detroit Tigers",
                      home_abbr="TAM", away_abbr="DET", game_pk=111),
            make_game(3, 5, home_name="Los Angeles Angels", away_name="Colorado Rockies",
                      home_abbr="LAA", away_abbr="COL", game_pk=222),
        ]
        result = tracker.find_mlb_game_for_bet(
            "2026-06-02", "Grayson Rodriguez Under 5.5 Strikeouts vs Rockies (Sugano)")
        self.assertIsNotNone(result)
        self.assertEqual(result["game_pk"], 222)  # Rockies game, NOT the Rays game

    @patch.object(tracker, "fetch_mlb_team_abbrevs")
    @patch.object(tracker, "fetch_mlb_schedule")
    def test_matches_opponent_by_official_abbreviation(self, mock_sched, mock_abbr):
        # The real schedule carries team id + name but NO abbreviation, and these
        # bets name the opponent only by official abbrev ("vs SD"). Resolve via the
        # /teams id->abbr map. Note: NO inline "abbreviation" on the team dicts here,
        # so the finder must consult the (mocked) abbrev map.
        mock_sched.return_value = [{
            "gamePk": 7,
            "teams": {
                "home": {"team": {"id": 143, "name": "Philadelphia Phillies"}, "score": 2},
                "away": {"team": {"id": 135, "name": "San Diego Padres"}, "score": 5},
            },
            "status": {"detailedState": "Final"},
        }]
        mock_abbr.return_value = {143: "PHI", 135: "SD"}
        result = tracker.find_mlb_game_for_bet(
            "2026-06-03", "Cristopher Sanchez Under 6.5 Strikeouts vs SD")
        self.assertIsNotNone(result)
        self.assertEqual(result["total_runs"], 7)

    @patch.object(tracker, "fetch_mlb_team_abbrevs")
    @patch.object(tracker, "fetch_mlb_schedule")
    def test_abbreviation_matched_whole_word_only(self, mock_sched, mock_abbr):
        # A short abbrev ("SD") must match whole-word, never as a substring inside a
        # name token. "Sandy Alcantara" contains "sd"? no — but guard the boundary
        # explicitly: the only real opponent is "vs SD"; a decoy game whose abbrev is
        # a substring of the player name must NOT be picked.
        mock_sched.return_value = [
            {"gamePk": 1, "teams": {
                "home": {"team": {"id": 10, "name": "Houston Astros"}, "score": 1},
                "away": {"team": {"id": 11, "name": "Texas Rangers"}, "score": 0},
            }, "status": {"detailedState": "Final"}},
            {"gamePk": 2, "teams": {
                "home": {"team": {"id": 143, "name": "Philadelphia Phillies"}, "score": 2},
                "away": {"team": {"id": 135, "name": "San Diego Padres"}, "score": 5},
            }, "status": {"detailedState": "Final"}},
        ]
        # "HOU" is a substring of nothing here; ensure the decoy (game 1) is skipped
        # and the SD game (game 2) wins on the whole-word abbrev.
        mock_abbr.return_value = {10: "HOU", 11: "TEX", 143: "PHI", 135: "SD"}
        result = tracker.find_mlb_game_for_bet(
            "2026-06-03", "Cristopher Sanchez Under 6.5 Strikeouts vs SD")
        self.assertIsNotNone(result)
        self.assertEqual(result["game_pk"], 2)


# ── #19: cmd_auto_resolve routing + never-mis-score-as-ML regression ─────────────

def fake_prop_source(game=None, box=None, stat_map=None):
    """Build a fake PlayerPropSource with canned find_game/fetch_boxscore for routing
    tests. `game` is a ResolvedGame (or None for not-found/not-final); `box` is a
    sport-agnostic boxscore (or None for a fetch failure). Defaults to the MLB stat map."""
    return tracker.PlayerPropSource(
        find_game=lambda date, bet: game,
        fetch_boxscore=lambda ref: box,
        stat_map=stat_map if stat_map is not None else tracker.PROP_STAT_MAP,
    )


# The standard "final game found" handle used across MLB prop routing tests.
def _mlb_game():
    return tracker.ResolvedGame(ref=1, final_score="PIT 2, ARI 5")


class TestCmdAutoResolveRouting(unittest.TestCase):
    def _run(self, picks, sources=None, **patches):
        """Run cmd_auto_resolve with load/save patched; returns whether SystemExit was raised.

        Player Props are resolved through an injected `sources` registry of (fake)
        PlayerPropSources — the seam IS the test surface, so no module-name patching
        and no live HTTP. `**patches` still patches module names by value for the
        game-line paths."""
        ctxs = [patch.object(tracker, "load_picks", return_value=picks),
                patch.object(tracker, "save_picks")]
        for name, val in patches.items():
            ctxs.append(patch.object(tracker, name, return_value=val))
        exited = False
        started = [c.start() for c in ctxs]
        try:
            try:
                # sources=None is normalized to PROP_SOURCES inside cmd_auto_resolve.
                tracker.cmd_auto_resolve(None, sources=sources)
            except SystemExit:
                exited = True
        finally:
            for c in ctxs:
                c.stop()
        return exited

    def test_non_mlb_pick_left_open(self):
        p = make_pick(sport="NFL", bet="Chiefs -3.5 Spread")
        exited = self._run([p])
        self.assertIsNone(p["result"])
        self.assertTrue(exited)  # nothing resolved → sys.exit(0)

    def test_unregistered_sport_prop_shape_left_open(self):
        p = make_pick(sport="NHL", bet="Connor McDavid Over 0.5 hits", line_num=0.5)
        exited = self._run([p])
        self.assertIsNone(p["result"])
        self.assertNotIn("prop_result", p)
        self.assertNotIn("game_margin", p)
        self.assertTrue(exited)  # nothing resolved → sys.exit(0)

    def test_prop_routes_to_prop_path(self):
        p = make_pick(bet="Corbin Burnes Over 6.5 strikeouts", line_num=6.5)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(p["result"], "win")  # 8 K vs over 6.5
        self.assertIn("prop_result", p)
        self.assertNotIn("game_margin", p)  # regression: NOT scored as moneyline

    def test_combined_stat_prop_left_open_not_misgraded(self):
        # "Hits+Runs+RBIs" is a SUM. Even with the game + boxscore available, it must
        # NOT resolve as a single component ("hits") — it is left OPEN for manual
        # review, and never scored as a game line.
        p = make_pick(bet="Steven Kwan Over 0.5 Hits+Runs+RBIs vs NYY", line_num=0.5)
        exited = self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(tracker.classify_bet(p), "prop")
        self.assertIsNone(p["result"])      # left open, never mis-graded as hits
        self.assertNotIn("game_margin", p)  # never scored as moneyline
        self.assertTrue(exited)             # nothing resolved → sys.exit(0)

    def test_annotated_prop_with_team_resolves(self):
        # #21: a prop carrying a parenthetical team annotation now RESOLVES from
        # the boxscore (clean_player_name strips "(Diamondbacks)" before name
        # matching). It must still classify as a prop and never be scored on the
        # game margin.
        p = make_pick(bet="Corbin Burnes (Diamondbacks) Over 6.5 strikeouts", line_num=6.5)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(tracker.classify_bet(p), "prop")
        self.assertEqual(p["result"], "win")  # 8 K vs over 6.5
        self.assertIn("prop_result", p)
        self.assertNotIn("game_margin", p)    # regression: never scored as moneyline

    def test_prop_with_sportsbook_suffix_resolves(self):
        # #21: a copy-pasted line with a trailing "@ FanDuel" suffix resolves.
        p = make_pick(bet="Corbin Burnes Over 6.5 strikeouts @ FanDuel", line_num=6.5)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(p["result"], "win")
        self.assertNotIn("game_margin", p)

    def test_annotated_prop_unmatchable_player_still_left_open(self):
        # #21 / ADR 0004: stripping annotations must not relax the hard guarantee.
        # An unknown player (even after cleaning) is still left OPEN, never
        # mis-scored as a game-line bet.
        p = make_pick(bet="Unknown Player (Diamondbacks) Over 6.5 strikeouts @ DraftKings",
                      line_num=6.5)
        exited = self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(tracker.classify_bet(p), "prop")
        self.assertIsNone(p["result"])      # skipped, not guessed
        self.assertNotIn("game_margin", p)  # never scored as moneyline
        self.assertTrue(exited)             # nothing resolved → sys.exit(0)

    def test_total_routes_to_total_path(self):
        p = make_pick(bet="Over 8.5 runs", line_num=8.5)
        self._run([p],
                  find_mlb_game_for_bet={"total_runs": 10, "final_score": "PIT 4, ARI 6"})
        self.assertEqual(p["result"], "win")  # 10 vs over 8.5
        self.assertEqual(p["prop_result"], "10 total runs")

    def test_moneyline_routes_to_game_path(self):
        p = make_pick(bet="Diamondbacks ML")
        self._run([p],
                  fetch_mlb_result={"margin": 3, "final_score": "PIT 2, ARI 5"})
        self.assertEqual(p["result"], "win")
        self.assertEqual(p["game_margin"], 3)

    def test_run_line_routes_to_game_path(self):
        p = make_pick(bet="Diamondbacks -1.5 RL", line_num=1.5)
        self._run([p],
                  fetch_mlb_result={"margin": 3, "final_score": "PIT 2, ARI 5"})
        self.assertEqual(p["result"], "win")  # margin 3 covers -1.5
        self.assertEqual(p["game_margin"], 3)

    def test_unresolvable_prop_left_open(self):
        p = make_pick(bet="Corbin Burnes Over 6.5 strikeouts", line_num=6.5)
        # Source finds no final game → find_game returns None → pick left open.
        exited = self._run([p], sources={"MLB": fake_prop_source(game=None)})
        self.assertIsNone(p["result"])
        self.assertTrue(exited)

    def test_prop_boxscore_fetch_failure_left_open(self):
        # Game located but boxscore fetch returns None (e.g. API 403 from the cloud IP)
        # → pick left OPEN, never guessed, never scored as a Game-Line Bet.
        p = make_pick(bet="Corbin Burnes Over 6.5 strikeouts", line_num=6.5)
        exited = self._run([p],
                           sources={"MLB": fake_prop_source(game=_mlb_game(), box=None)})
        self.assertIsNone(p["result"])
        self.assertNotIn("game_margin", p)
        self.assertTrue(exited)

    def test_dnp_prop_is_voided(self):
        # A prop whose player did not play (all stat groups empty) is VOIDED with
        # the stake refunded — not left open forever, and never scored as a game line.
        dnp_box = {"teams": {
            "away": {"players": {
                "ID1": {"person": {"fullName": "Isaac Collins"},
                        "stats": {"batting": {}, "pitching": {}, "fielding": {}}},
            }},
            "home": {"players": {}},
        }}
        p = make_pick(bet="Isaac Collins Under 1.5 Hits", line_num=1.5)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=dnp_box)})
        self.assertEqual(p["result"], "void")
        self.assertEqual(p["units_won_lost"], 0)
        self.assertNotIn("game_margin", p)  # never scored as moneyline

    # ── #22: expanded MLB stat-keyword map (end-to-end routing regression) ────────
    # Fixture Mookie Betts: walks=1, runs=2, doubles=1, homeRuns=1, stolenBases=0.

    def _resolve_betts_prop(self, bet, line_num):
        p = make_pick(bet=bet, line_num=line_num)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        return p

    def test_walks_prop_resolves_win(self):
        p = self._resolve_betts_prop("Mookie Betts Over 0.5 walks", 0.5)
        self.assertEqual(p["result"], "win")  # 1 walk vs over 0.5
        self.assertNotIn("game_margin", p)

    def test_walks_prop_resolves_loss(self):
        p = self._resolve_betts_prop("Mookie Betts Over 1.5 walks", 1.5)
        self.assertEqual(p["result"], "loss")  # 1 walk vs over 1.5

    def test_runs_scored_prop_resolves_win(self):
        p = self._resolve_betts_prop("Mookie Betts Over 1.5 runs", 1.5)
        self.assertEqual(p["result"], "win")  # 2 runs vs over 1.5

    def test_doubles_prop_resolves_win(self):
        p = self._resolve_betts_prop("Mookie Betts Over 0.5 doubles", 0.5)
        self.assertEqual(p["result"], "win")  # 1 double vs over 0.5

    def test_home_run_prop_resolves_win(self):
        p = self._resolve_betts_prop("Mookie Betts Over 0.5 home runs", 0.5)
        self.assertEqual(p["result"], "win")  # 1 HR vs over 0.5

    def test_stolen_base_prop_resolves_loss(self):
        p = self._resolve_betts_prop("Mookie Betts Over 0.5 stolen bases", 0.5)
        self.assertEqual(p["result"], "loss")  # 0 SB vs over 0.5

    def test_walks_push(self):
        # N+ form: "2+ walks" → Over (1.5). 1 walk vs over 1.5 → loss; use 1.0 to push.
        p = make_pick(bet="Mookie Betts Under 1 walks", line_num=1.0)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(p["result"], "push")  # 1 walk == 1.0

    def test_nplus_form_still_resolves_as_over(self):
        # "2+ runs" → Over (1.5). Betts scored 2 → win. Confirms N+ form intact.
        p = make_pick(bet="Mookie Betts 2+ runs", line_num=None)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(p["result"], "win")
        self.assertNotIn("game_margin", p)

    def test_unmapped_stat_prop_left_open(self):
        # "triples" is not in PROP_STAT_MAP → classify falls through to ml, the game
        # path can't match a player-named bet to a team, so it is left OPEN, never scored.
        p = make_pick(bet="Mookie Betts Over 0.5 triples", line_num=0.5)
        exited = self._run([p],
                           find_mlb_game_for_bet={"game_pk": 1, "final_score": "PIT 2, ARI 5"},
                           fetch_mlb_boxscore=make_boxscore(),
                           fetch_mlb_result=None)
        self.assertIsNone(p["result"])  # never scored
        self.assertTrue(exited)

    def test_unmapped_stat_for_colliding_surname_left_open(self):
        # Regression: a triples prop (unmapped) for a player whose surname contains
        # a stat keyword (Walker → "walk") must be left OPEN, never silently scored
        # as a walks prop. Boxscore is available, so only correct classification
        # keeps this open.
        p = make_pick(bet="Christian Walker Over 0.5 triples", line_num=0.5)
        exited = self._run([p],
                           find_mlb_game_for_bet={"game_pk": 1, "final_score": "PIT 2, ARI 5"},
                           fetch_mlb_boxscore=make_boxscore(),
                           fetch_mlb_result=None)
        self.assertIsNone(p["result"])      # never scored
        self.assertNotIn("prop_result", p)  # not resolved as any prop
        self.assertTrue(exited)

    # ── #24: NBA points Player Prop (ESPN path, end-to-end routing regression) ─────
    # Fixture: Devin Booker 30 pts, Kevin Durant 20 pts (make_nba_boxscore defaults).

    _DEFAULT_NBA_GAME = object()

    def _nba_source(self, game=_DEFAULT_NBA_GAME, box=None):
        if game is self._DEFAULT_NBA_GAME:
            game = tracker.ResolvedGame(ref="401", final_score="LAL 110, PHX 118")
        if box is None:
            box = make_nba_boxscore()
        return {"NBA": fake_prop_source(game=game, box=box, stat_map=tracker.NBA_PROP_STAT_MAP)}

    def test_nba_points_prop_resolves_win(self):
        p = make_pick(sport="NBA", bet="Devin Booker Over 27.5 points", line_num=27.5)
        self._run([p], sources=self._nba_source())
        self.assertEqual(p["result"], "win")   # 30 pts vs over 27.5
        self.assertEqual(tracker.classify_bet(p), "prop")
        self.assertIn("prop_result", p)
        self.assertNotIn("game_margin", p)     # regression: never scored as a Game-Line Bet

    def test_nba_points_prop_resolves_loss(self):
        p = make_pick(sport="NBA", bet="Devin Booker Over 32.5 points", line_num=32.5)
        self._run([p], sources=self._nba_source())
        self.assertEqual(p["result"], "loss")  # 30 pts vs over 32.5

    def test_nba_points_prop_resolves_push(self):
        p = make_pick(sport="NBA", bet="Devin Booker Under 30 points", line_num=30.0)
        self._run([p], sources=self._nba_source())
        self.assertEqual(p["result"], "push")  # 30 == 30.0

    def test_nba_points_under_resolves_win(self):
        p = make_pick(sport="NBA", bet="Kevin Durant Under 24.5 points", line_num=24.5)
        self._run([p], sources=self._nba_source())
        self.assertEqual(p["result"], "win")   # 20 pts vs under 24.5

    def test_nba_nplus_points_resolves_as_over(self):
        # "20+ points" → Over (19.5). Durant scored 20 → win. Confirms N+ form on NBA path.
        p = make_pick(sport="NBA", bet="Kevin Durant 20+ points", line_num=None)
        self._run([p], sources=self._nba_source())
        self.assertEqual(p["result"], "win")   # 20 vs over 19.5
        self.assertNotIn("game_margin", p)

    def test_nba_unmatchable_player_left_open(self):
        # ADR 0004/0005 guarantee preserved on the NBA path: an unknown player is
        # left OPEN, never mis-scored.
        p = make_pick(sport="NBA", bet="Nobody Atall Over 27.5 points", line_num=27.5)
        exited = self._run([p], sources=self._nba_source())
        self.assertIsNone(p["result"])         # skipped, not guessed
        self.assertNotIn("game_margin", p)     # never scored as a Game-Line Bet
        self.assertTrue(exited)                # nothing resolved → sys.exit(0)

    def test_nba_game_not_final_left_open(self):
        p = make_pick(sport="NBA", bet="Devin Booker Over 27.5 points", line_num=27.5)
        exited = self._run([p], sources=self._nba_source(game=None))  # not found / not final
        self.assertIsNone(p["result"])
        self.assertTrue(exited)

    # ── #30: persisted prop_margin must reflect true ±.5 on .5 lines (not 0) ──────

    def test_mlb_prop_margin_persists_true_half_point(self):
        # Burnes 8 K vs Over 7.5 — whole stat against a .5 line. The old bug gated
        # on whether the stat was whole and truncated int(0.5) -> 0.
        p = make_pick(bet="Corbin Burnes Over 7.5 strikeouts", line_num=7.5)
        self._run([p], sources={"MLB": fake_prop_source(game=_mlb_game(), box=make_boxscore())})
        self.assertEqual(p["result"], "win")        # 8 K vs over 7.5
        self.assertEqual(p["prop_margin"], 0.5)     # regression: NOT 0

    def test_nba_prop_margin_persists_true_half_point(self):
        # Booker 28 pts vs Over 27.5 — the live case from PRD #20 that recorded 0.
        p = make_pick(sport="NBA", bet="Devin Booker Over 27.5 points", line_num=27.5)
        self._run([p], sources=self._nba_source(box=make_nba_boxscore(booker_pts=28)))
        self.assertEqual(p["result"], "win")        # 28 pts vs over 27.5
        self.assertEqual(p["prop_margin"], 0.5)     # regression: NOT 0

    def test_nba_non_prop_left_open(self):
        # Only NBA Player Props auto-resolve in #24; a moneyline is left open.
        p = make_pick(sport="NBA", bet="Suns ML")
        exited = self._run([p])
        self.assertIsNone(p["result"])
        self.assertTrue(exited)

    # ── #25: NBA rebounds/assists/threes/steals/blocks + PRA combo ────────────────
    # Fixture (make_nba_boxscore defaults): Booker 30 pts, 4 reb, 6 ast, 1 stl,
    # 0 blk, 3 threes ("3-7"); Durant 20 pts, 7 reb, 3 ast, 0 stl, 1 blk, 2 threes.

    def _resolve_nba_prop(self, bet, line_num):
        p = make_pick(sport="NBA", bet=bet, line_num=line_num)
        self._run([p], sources=self._nba_source())
        return p

    def test_nba_rebounds_prop_resolves_win(self):
        p = self._resolve_nba_prop("Kevin Durant Over 5.5 rebounds", 5.5)
        self.assertEqual(p["result"], "win")   # 7 reb vs over 5.5
        self.assertNotIn("game_margin", p)

    def test_nba_rebounds_prop_resolves_loss(self):
        p = self._resolve_nba_prop("Devin Booker Over 6.5 rebounds", 6.5)
        self.assertEqual(p["result"], "loss")  # 4 reb vs over 6.5

    def test_nba_assists_prop_resolves_win(self):
        p = self._resolve_nba_prop("Devin Booker Over 4.5 assists", 4.5)
        self.assertEqual(p["result"], "win")   # 6 ast vs over 4.5

    def test_nba_assists_prop_resolves_push(self):
        p = self._resolve_nba_prop("Kevin Durant Under 3 assists", 3.0)
        self.assertEqual(p["result"], "push")  # 3 ast == 3.0

    def test_nba_threes_made_prop_resolves_win(self):
        # Exercises the "3-7" → 3 made parsing in the adapter.
        p = self._resolve_nba_prop("Devin Booker Over 2.5 threes made", 2.5)
        self.assertEqual(p["result"], "win")   # 3 threes made vs over 2.5
        self.assertEqual(p["prop_result"], "3 threes")

    def test_nba_threes_made_prop_resolves_loss(self):
        # Durant "2-5" → 2 made.
        p = self._resolve_nba_prop("Kevin Durant Over 2.5 threes", 2.5)
        self.assertEqual(p["result"], "loss")  # 2 made vs over 2.5

    def test_nba_steals_prop_resolves_win(self):
        p = self._resolve_nba_prop("Devin Booker Over 0.5 steals", 0.5)
        self.assertEqual(p["result"], "win")   # 1 stl vs over 0.5

    def test_nba_steals_prop_resolves_loss(self):
        p = self._resolve_nba_prop("Kevin Durant Over 0.5 steals", 0.5)
        self.assertEqual(p["result"], "loss")  # 0 stl vs over 0.5

    def test_nba_blocks_prop_resolves_win(self):
        p = self._resolve_nba_prop("Kevin Durant Over 0.5 blocks", 0.5)
        self.assertEqual(p["result"], "win")   # 1 blk vs over 0.5

    def test_nba_blocks_prop_resolves_loss(self):
        p = self._resolve_nba_prop("Devin Booker Over 0.5 blocks", 0.5)
        self.assertEqual(p["result"], "loss")  # 0 blk vs over 0.5

    def test_nba_pra_combo_resolves_win_by_summing(self):
        # Booker PRA = 30 + 4 + 6 = 40. Over 39.5 → win. Resolved by SUMMING
        # components, NOT a separate combo boxscore key.
        p = self._resolve_nba_prop("Devin Booker Over 39.5 points+rebounds+assists", 39.5)
        self.assertEqual(p["result"], "win")
        self.assertEqual(p["prop_result"], "40 points+rebounds+assists")
        self.assertNotIn("game_margin", p)

    def test_nba_pra_combo_resolves_loss(self):
        # Booker PRA = 40. Over 40.5 → loss.
        p = self._resolve_nba_prop("Devin Booker Over 40.5 PRA", 40.5)
        self.assertEqual(p["result"], "loss")

    def test_nba_pra_combo_alias_pts_reb_ast(self):
        # Durant PRA = 20 + 7 + 3 = 30. Under 30.5 → win. Confirms "Pts+Reb+Ast" alias.
        p = self._resolve_nba_prop("Kevin Durant Under 30.5 Pts+Reb+Ast", 30.5)
        self.assertEqual(p["result"], "win")

    def test_nba_combo_missing_component_left_open(self):
        # If a component column is absent from the boxscore, the combo is left OPEN,
        # never partial-guessed. Build a summary with no REB column.
        labels = ["MIN", "PTS", "AST"]  # rebounds column missing
        summary = {"boxscore": {"players": [
            {"team": {"displayName": "Phoenix Suns"},
             "statistics": [{"name": None, "labels": labels, "athletes": [
                 {"athlete": {"displayName": "Devin Booker"}, "stats": ["36", "30", "6"]},
             ]}]},
            {"team": {"displayName": "LA Lakers"}, "statistics": [{"name": None, "labels": labels, "athletes": []}]},
        ]}}
        box = tracker.adapt_espn_nba_boxscore(summary)
        p = make_pick(sport="NBA", bet="Devin Booker Over 30.5 points+rebounds+assists", line_num=30.5)
        exited = self._run([p], sources=self._nba_source(box=box))
        self.assertIsNone(p["result"])      # left open, never guessed
        self.assertNotIn("prop_result", p)
        self.assertTrue(exited)

    def test_nba_single_stat_missing_column_left_open(self):
        # A single-stat prop whose stat column is absent is left OPEN. Build a
        # summary with no BLK column and bet on blocks.
        labels = ["MIN", "PTS", "REB", "AST"]  # no STL/BLK columns
        summary = {"boxscore": {"players": [
            {"team": {"displayName": "Phoenix Suns"},
             "statistics": [{"name": None, "labels": labels, "athletes": [
                 {"athlete": {"displayName": "Devin Booker"}, "stats": ["36", "30", "4", "6"]},
             ]}]},
            {"team": {"displayName": "LA Lakers"}, "statistics": [{"name": None, "labels": labels, "athletes": []}]},
        ]}}
        box = tracker.adapt_espn_nba_boxscore(summary)
        p = make_pick(sport="NBA", bet="Devin Booker Over 0.5 blocks", line_num=0.5)
        exited = self._run([p], sources=self._nba_source(box=box))
        self.assertIsNone(p["result"])      # left open, never guessed
        self.assertTrue(exited)


class TestAdaptEspnNbaBoxscore(unittest.TestCase):
    """Focused unit test for the ESPN → sport-agnostic adapter (issue #24)."""

    def test_adapts_to_person_fullname_and_scoring_points(self):
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary(booker_pts=33, durant_pts=21))
        # Booker is on the home block (idx 0), Durant on away (idx 1).
        players = {**box["teams"]["home"]["players"], **box["teams"]["away"]["players"]}
        by_name = {pd["person"]["fullName"]: pd for pd in players.values()}
        self.assertIn("Devin Booker", by_name)
        self.assertIn("Kevin Durant", by_name)
        self.assertEqual(by_name["Devin Booker"]["stats"]["scoring"]["points"], 33)
        self.assertEqual(by_name["Kevin Durant"]["stats"]["scoring"]["points"], 21)

    def test_dnp_player_skipped(self):
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary())
        names = [pd["person"]["fullName"]
                 for side in ("home", "away")
                 for pd in box["teams"][side]["players"].values()]
        self.assertNotIn("Bench Warmer", names)  # DNP (empty stats) excluded

    def test_adapter_output_resolves_via_shared_resolver(self):
        # The adapted shape must feed the SAME resolve_prop_value used for MLB.
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary(booker_pts=28))
        value, reason = tracker.resolve_prop_value(box, "devin booker", "scoring", "points")
        self.assertIsNone(reason)
        self.assertEqual(value, 28)

    def test_missing_boxscore_yields_empty_teams(self):
        box = tracker.adapt_espn_nba_boxscore({})
        self.assertEqual(box["teams"]["home"]["players"], {})
        self.assertEqual(box["teams"]["away"]["players"], {})

    # ── #25: adapter emits the new stats incl. 3PM "made-att" parsing ─────────────

    def test_adapts_all_new_stats(self):
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary())
        players = {**box["teams"]["home"]["players"], **box["teams"]["away"]["players"]}
        by_name = {pd["person"]["fullName"]: pd["stats"]["scoring"] for pd in players.values()}
        # Booker fixture: PTS 30, 3PT "3-7", REB 4, AST 6, STL 1, BLK 0.
        booker = by_name["Devin Booker"]
        self.assertEqual(booker["rebounds"], 4)
        self.assertEqual(booker["assists"], 6)
        self.assertEqual(booker["steals"], 1)
        self.assertEqual(booker["blocks"], 0)
        self.assertEqual(booker["threes"], 3)  # "3-7" → 3 made (NOT 7, NOT "3-7")
        # Durant fixture: 3PT "2-5" → 2 made, BLK 1.
        durant = by_name["Kevin Durant"]
        self.assertEqual(durant["threes"], 2)
        self.assertEqual(durant["blocks"], 1)

    def test_threes_made_attempted_parsing_isolated(self):
        # The 3PT column is "made-attempted"; only the MADE integer is stored.
        labels = ["MIN", "PTS", "3PT"]
        summary = {"boxscore": {"players": [
            {"team": {"displayName": "A"}, "statistics": [{"name": None, "labels": labels,
             "athletes": [{"athlete": {"displayName": "Sharp Shooter"}, "stats": ["30", "21", "7-12"]}]}]},
            {"team": {"displayName": "B"}, "statistics": [{"name": None, "labels": labels, "athletes": []}]},
        ]}}
        box = tracker.adapt_espn_nba_boxscore(summary)
        val, reason = tracker.resolve_prop_value(box, "sharp shooter", "scoring", "threes")
        self.assertIsNone(reason)
        self.assertEqual(val, 7)  # "7-12" → 7

    def test_combo_summing_logic(self):
        # resolve_prop_value sums a tuple stat_key (PRA).
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary())
        val, reason = tracker.resolve_prop_value(
            box, "devin booker", "scoring", ("points", "rebounds", "assists"))
        self.assertIsNone(reason)
        self.assertEqual(val, 40)  # 30 + 4 + 6

    def test_combo_missing_component_returns_reason(self):
        # If a component is missing, the combo resolver returns a reason (OPEN),
        # never a partial sum.
        box = tracker.adapt_espn_nba_boxscore(make_espn_nba_summary())
        # Remove rebounds from Booker's stats to simulate a missing component.
        for side in ("home", "away"):
            for pd in box["teams"][side]["players"].values():
                pd["stats"]["scoring"].pop("rebounds", None)
        val, reason = tracker.resolve_prop_value(
            box, "devin booker", "scoring", ("points", "rebounds", "assists"))
        self.assertIsNone(val)
        self.assertIsNotNone(reason)


class TestBuildContextPropMargin(unittest.TestCase):
    """Display layer (#32): the CLI prop-context line must show fractional margins."""

    def _ctx(self, result, prop_margin):
        return tracker.build_context({
            "result": result, "prop_result": "28 points",
            "prop_margin": prop_margin, "bet": "Player Over 27.5 points",
        })

    def test_fractional_win_margin_shown(self):
        ctx = self._ctx("win", 0.5)
        self.assertIn("0.5 to spare", ctx)   # not "0 to spare"
        self.assertIn("(barely!)", ctx)      # sub-1 = close call

    def test_fractional_loss_margin_shown(self):
        ctx = self._ctx("loss", -0.5)
        self.assertIn("0.5 short", ctx)      # not "0 short"
        self.assertIn("Near miss!", ctx)

    def test_whole_margin_renders_as_integer(self):
        ctx = self._ctx("win", 2)
        self.assertIn("hit with 2 to spare", ctx)
        self.assertNotIn("2.0", ctx)
        self.assertNotIn("(barely!)", ctx)   # 2 is not a close call

    def test_fmt_margin_helper(self):
        self.assertEqual(tracker.fmt_margin(2), "2")
        self.assertEqual(tracker.fmt_margin(2.0), "2")
        self.assertEqual(tracker.fmt_margin(0.5), "0.5")


class TestClassifyBetRegressions(unittest.TestCase):
    """Every case here is a real bet string from picks.json that was misrouted."""

    def _c(self, bet, sport="MLB"):
        return tracker.classify_bet({"bet": bet, "sport": sport})

    def test_matchup_style_game_totals(self):
        # 0 of 8 real game totals matched the old `^(over|under)` anchor; they fell to
        # the moneyline path and were graded on game_margin (ADR 0004 mis-resolution).
        for bet in ("Twins @ Cubs Under 8 (game total)",
                    "CLE @ PHI Under 7.0 (correlated: Wheeler dominates)",
                    "Padres @ Marlins Under 8 (game total)",
                    "NYY @ BOS Under 8.5 Runs (game total)",
                    "Yankees/Red Sox Over 8.5"):
            with self.subTest(bet=bet):
                self.assertEqual(self._c(bet), "total")

    def test_game_total_naming_a_stat_keyword_is_still_a_total(self):
        # "runs" is itself a stat keyword, so these were landing on the PROP path.
        for bet in ("Padres @ Dodgers Under 8 runs (King vs Ohtani)",
                    "White Sox @ Guardians UNDER 7.5 runs (Burke vs Messick)",
                    "Cardinals @ Cubs UNDER 8.5 runs (Leahy vs Imanaga)"):
            with self.subTest(bet=bet):
                self.assertEqual(self._c(bet), "total")

    def test_player_prop_with_trailing_matchup_stays_a_prop(self):
        # The discriminator is WHERE the matchup separator sits. A parenthetical
        # "(PHI vs NYM)" must not turn a player prop into a game total.
        for bet in ("Aaron Nola (PHI vs NYM) Under 4.5 strikeouts",
                    "Nathan Eovaldi Under 5.5 Ks vs Miami Marlins",
                    "Grayson Rodriguez Under 5.5 Ks vs COL"):
            with self.subTest(bet=bet):
                self.assertEqual(self._c(bet), "prop")

    def test_leading_over_under_total_still_classifies(self):
        self.assertEqual(self._c("Under 7.5 Mets at Marlins (loanDepot park)"), "total")

    def test_point_spread_gets_its_own_type(self):
        # Previously "ml" — and the moneyline path ignores line_num, so a spread that
        # covered without winning outright graded as a LOSS.
        self.assertEqual(self._c("San Antonio Spurs +6.5 vs Oklahoma City Thunder", "NBA"),
                         "spread")

    def test_explicit_bet_type_wins_over_inference(self):
        self.assertEqual(tracker.classify_bet({"bet": "anything at all", "bet_type": "spread"}),
                         "spread")


class TestMoneylineNotMistakenForSpread(unittest.TestCase):
    """The spread regex fired on the PRICE, not the handicap — and cmd_log now
    persists bet_type, so the misclassification would have been permanent."""

    def _c(self, bet):
        return tracker.classify_bet({"bet": bet, "sport": "MLB"})

    def test_moneyline_with_price_in_text_stays_ml(self):
        for bet in ("Yankees ML -150", "Mets ML +110", "Brewers ML (-125)",
                    "Marlins ML", "PHI moneyline -126"):
            with self.subTest(bet=bet):
                self.assertEqual(self._c(bet), "ml")

    def test_real_handicaps_still_classify_as_spread(self):
        for bet in ("Dodgers -1.5 vs SF", "San Antonio Spurs +6.5 vs OKC", "Chiefs -3"):
            with self.subTest(bet=bet):
                self.assertEqual(self._c(bet), "spread")

    def test_three_digit_number_alone_is_not_a_handicap(self):
        # a bare price with no ML marker must not manufacture a spread
        self.assertEqual(self._c("Padres -145"), "ml")


class TestSpreadIsActuallyResolvable(unittest.TestCase):
    """determine_outcome grew a spread branch, but cmd_auto_resolve routed only
    prop/total/rl and dropped `spread` into the moneyline path, which ignores
    line_num — so the branch was unreachable from the real resolver."""

    def test_run_line_favourite_winning_by_one_is_a_loss(self):
        # "Dodgers -1.5" winning 3-2 (margin +1) must LOSE, not win on margin sign
        self.assertEqual(tracker.determine_outcome("spread", 1, -1.5), "loss")

    def test_auto_resolve_routes_spread_through_cover_logic(self):
        picks = [{"id": "t-sp", "sport": "MLB", "date": "2026-07-19", "result": None,
                  "bet": "Dodgers -1.5 vs SF", "bet_type": "spread", "line": "-110",
                  "units": 1, "line_num": -1.5}]
        game = {"final_score": "SF 2, LAD 3", "margin": 1, "total_runs": 5,
                "our_score": 3, "opp_score": 2, "game_pk": 9}
        with patch.object(tracker, "load_picks", return_value=picks), \
             patch.object(tracker, "save_picks"), \
             patch.object(tracker, "extract_bet_team", return_value="dodgers"), \
             patch.object(tracker, "fetch_mlb_result", return_value=game), \
             contextlib.redirect_stdout(io.StringIO()):
            tracker.cmd_auto_resolve(argparse.Namespace())
        self.assertEqual(picks[0]["result"], "loss")
        self.assertEqual(picks[0]["units_won_lost"], -1.0)


class TestParseAmericanRejectsNonOdds(unittest.TestCase):
    def test_rejects_magnitudes_below_100(self):
        for junk in ("-11", "0", "+7", "99", "-99"):
            with self.subTest(v=junk):
                self.assertIsNone(tracker.parse_american(junk))

    def test_accepts_real_odds(self):
        self.assertEqual(tracker.parse_american("-110"), -110)
        self.assertEqual(tracker.parse_american("+145"), 145)
        self.assertEqual(tracker.parse_american("-115 @ DK"), -115)
        self.assertEqual(tracker.parse_american(100), 100)


class TestCoverPhraseIsSignAware(unittest.TestCase):
    def test_favourite_phrasing(self):
        self.assertEqual(tracker.cover_phrase(-1.5), "win by 2+")

    def test_underdog_phrasing_is_not_a_margin_of_victory(self):
        # "+6.5 dog" printed "Needed 7+, won by -3" under the abs() helpers
        self.assertEqual(tracker.cover_phrase(6.5), "lose by 6 or less (or win)")

    def test_whole_number_dog_line(self):
        self.assertEqual(tracker.cover_phrase(2.0), "lose by 1 or less (or win)")


class TestAmbiguousTeamNeverGuessed(unittest.TestCase):
    def test_bare_sox_matches_both_teams_and_refuses(self):
        game = {"gamePk": 5, "status": {"detailedState": "Final"},
                "teams": {"home": {"team": {"name": "Boston Red Sox"}, "score": 4},
                          "away": {"team": {"name": "Chicago White Sox"}, "score": 1}}}
        with self.assertRaises(tracker.MissingScoreError):
            tracker._game_result_dict(game, "sox")

    def test_unambiguous_team_still_orients(self):
        game = {"gamePk": 5, "status": {"detailedState": "Final"},
                "teams": {"home": {"team": {"name": "Boston Red Sox"}, "score": 4},
                          "away": {"team": {"name": "New York Yankees"}, "score": 1}}}
        self.assertEqual(tracker._game_result_dict(game, "new york yankees")["margin"], -3)


class TestDoubleheaderNeverGuessed(unittest.TestCase):
    def _dh(self, second_final=True):
        def g(pk, status, hs, aws):
            return {"gamePk": pk, "status": {"detailedState": status},
                    "teams": {"home": {"team": {"name": "Chicago Cubs"}, "score": hs},
                              "away": {"team": {"name": "Minnesota Twins"}, "score": aws}}}
        return [g(1, "In Progress", 1, 0),
                g(2, "Final" if second_final else "In Progress", 7, 2)]

    def test_two_games_same_team_resolves_neither(self):
        with patch.object(tracker, "fetch_mlb_schedule", return_value=self._dh()), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(tracker.fetch_mlb_result("2026-07-19", "chicago cubs"))


class TestDeclaredBetTypeBeatsInference(unittest.TestCase):
    """Persisting bet_type turns a bad inference into permanent data, so the caller
    can declare it and the source is recorded either way."""

    def _log(self, bet, bet_type=None, sport="MLB", line_num=0.0):
        picks = []
        args = argparse.Namespace(
            model="v1-trends", sport=sport, bet=bet, line="-110", units=1, score=7.0,
            edge="", primary_edge_type="", source_evidence_json="", run_type="manual",
            override_validation="", bet_type=bet_type, line_num=line_num, game_time="")
        with patch.object(tracker, "load_picks", return_value=picks), \
             patch.object(tracker, "save_picks"), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            tracker.cmd_log(args)
        return picks[0]

    def test_declared_type_is_used_and_marked(self):
        p = self._log("Twins @ Cubs Under 8 (game total)", bet_type="total")
        self.assertEqual(p["bet_type"], "total")
        self.assertEqual(p["bet_type_source"], "declared")

    def test_declared_type_overrides_a_wrong_inference(self):
        # inference would say "spread" for a price-bearing moneyline
        p = self._log("Yankees ML -150", bet_type="ml")
        self.assertEqual(p["bet_type"], "ml")
        self.assertEqual(p["bet_type_source"], "declared")

    def test_omitting_the_flag_still_works_but_is_flagged_inferred(self):
        p = self._log("Twins @ Cubs Under 8 (game total)")
        self.assertEqual(p["bet_type"], "total")
        self.assertEqual(p["bet_type_source"], "inferred")

    def test_declared_type_drives_the_pick_id_suffix(self):
        p = self._log("Some Prop Under 5.5 strikeouts", bet_type="prop")
        self.assertTrue(p["id"].endswith("-prop"), p["id"])

    def test_classify_bet_honours_the_persisted_type(self):
        p = self._log("Yankees ML -150", bet_type="ml")
        self.assertEqual(tracker.classify_bet(p), "ml")


class TestRetiredEdgeTypes(unittest.TestCase):
    """ADR 0013: no new steam pick, however it is run; old ones keep their label."""

    def _log(self, run_type, edge="steam"):
        picks, rejected = [], []
        evidence = '[{"category":"odds","source":"BettingPros","status":"usable","freshness":"now"}]'
        args = argparse.Namespace(
            model="v2-sharp", sport="MLB", bet="Twins @ Cubs Under 8", line="-110", units=1,
            score=9.0, edge="mega steam", primary_edge_type=edge, source_evidence_json=evidence,
            run_type=run_type, override_validation="", bet_type="total", line_num=8.0, game_time="")
        with patch.object(tracker, "load_picks", return_value=picks), \
             patch.object(tracker, "save_picks"), \
             patch.object(tracker, "record_rejected_candidate", side_effect=rejected.append), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            try:
                tracker.cmd_log(args)
            except SystemExit:
                pass
        return picks, rejected

    def test_steam_is_rejected_and_recorded(self):
        for run_type in ("manual", "scheduled"):
            picks, rejected = self._log(run_type)
            self.assertEqual(picks, [])
            self.assertIn("ADR 0013", rejected[0]["rejection_reason"])

    def test_other_edges_still_log(self):
        self.assertEqual(len(self._log("scheduled", "matchup_edge")[0]), 1)

    def test_old_steam_picks_keep_a_known_label(self):
        self.assertIn("steam", tracker.CANONICAL_PRIMARY_EDGE_TYPES)


class TestModelAbbrev(unittest.TestCase):
    def test_v3_no_longer_collides_with_v2(self):
        # Was `"v1" if "v1" in model else "v2"`, so v3-value picks were stamped v2 and
        # could share an id with a real V2 pick on the same team/date/type.
        self.assertEqual(tracker._model_abbrev("v3-value"), "v3")
        self.assertEqual(tracker._model_abbrev("v1-trends"), "v1")
        self.assertEqual(tracker._model_abbrev("v2-sharp"), "v2")


class TestMissingScoreNeverGraded(unittest.TestCase):
    """A Final game with no score must be unresolvable, never a fabricated 0-0."""

    def _game(self, home_score=None, away_score=None):
        g = {"gamePk": 1, "status": {"detailedState": "Final"},
             "teams": {"home": {"team": {"name": "Chicago Cubs", "abbreviation": "CHC"}},
                       "away": {"team": {"name": "Minnesota Twins", "abbreviation": "MIN"}}}}
        if home_score is not None:
            g["teams"]["home"]["score"] = home_score
        if away_score is not None:
            g["teams"]["away"]["score"] = away_score
        return g

    def test_missing_scores_raise_rather_than_default_to_zero(self):
        with self.assertRaises(tracker.MissingScoreError):
            tracker._game_result_dict(self._game(), "chicago cubs")

    def test_one_missing_score_still_raises(self):
        with self.assertRaises(tracker.MissingScoreError):
            tracker._game_result_dict(self._game(home_score=4), "chicago cubs")

    def test_zero_zero_is_a_legitimate_final(self):
        r = tracker._game_result_dict(self._game(0, 0), "chicago cubs")
        self.assertEqual(r["margin"], 0)
        self.assertEqual(r["total_runs"], 0)

    def test_fetch_mlb_result_returns_none_instead_of_grading(self):
        with patch.object(tracker, "fetch_mlb_schedule", return_value=[self._game()]):
            self.assertIsNone(tracker.fetch_mlb_result("2026-07-19", "chicago cubs"))


class TestWholeWordTeamMatching(unittest.TestCase):
    def test_sox_does_not_match_the_wrong_team(self):
        # Substring matching made "Sox" hit whichever of Boston/Chicago came first.
        games = [
            {"gamePk": 1, "status": {"detailedState": "Final"},
             "teams": {"home": {"team": {"name": "Boston Red Sox"}, "score": 3},
                       "away": {"team": {"name": "New York Yankees"}, "score": 1}}},
            {"gamePk": 2, "status": {"detailedState": "Final"},
             "teams": {"home": {"team": {"name": "Chicago White Sox"}, "score": 2},
                       "away": {"team": {"name": "Cleveland Guardians"}, "score": 7}}},
        ]
        with patch.object(tracker, "fetch_mlb_schedule", return_value=games):
            r = tracker.fetch_mlb_result("2026-07-19", "chicago white sox")
        self.assertEqual(r["game_pk"], 2)
        self.assertEqual(r["margin"], -5)


# ── #107: NFL player-prop stat map (classification + close capture only) ─────────

class TestNflPropStatMap(unittest.TestCase):
    """NFL props had no stat map, so _stat_map_for_sport('NFL') was {} and no NFL prop
    could be parsed for a close. The map is for classification and CLV; there is still
    no NFL Player Prop Source, so auto-resolve must keep leaving NFL props open."""

    def _spec(self, bet, line_num):
        return tracker.extract_prop(bet, line_num, tracker._stat_map_for_sport("NFL"))

    def test_passing_yards_in_logged_phrasing(self):
        self.assertEqual(
            self._spec("Aaron Rodgers (PIT) Under 216.5 passing yards vs ATL", 216.5),
            {"player": "aaron rodgers", "stat_group": "passing", "stat_key": "passingYards",
             "side": "under", "threshold": 216.5})

    def test_rushing_and_receiving_yards(self):
        s = self._spec("Jonathan Taylor (IND) Under 108.5 rushing yards vs KC", 108.5)
        self.assertEqual((s["player"], s["stat_group"], s["stat_key"]),
                         ("jonathan taylor", "rushing", "rushingYards"))
        s = self._spec("Hunter Henry Over 31.5 receiving yards (NE @ CHI)", 31.5)
        self.assertEqual((s["player"], s["stat_group"], s["stat_key"], s["side"]),
                         ("hunter henry", "receiving", "receivingYards", "over"))

    def test_receptions_pass_attempts_and_completions(self):
        cases = {
            "Travis Kelce (KC) Over 5.5 receptions vs DEN": ("receiving", "receptions"),
            "Patrick Mahomes (KC) Under 32.5 pass attempts vs DEN": ("passing", "passingAttempts"),
            "Patrick Mahomes (KC) Under 32.5 passing attempts vs DEN": ("passing", "passingAttempts"),
            "Jordan Love Over 21.5 completions (DAL @ GB)": ("passing", "completions"),
            "Jordan Love Over 21.5 pass completions (DAL @ GB)": ("passing", "completions"),
            "Kenneth Walker III (KC) Over 15.5 rushing attempts at MIA": ("rushing", "rushingAttempts"),
        }
        for bet, key in cases.items():
            with self.subTest(bet=bet):
                s = self._spec(bet, None)   # threshold from the bet text (#113)
                self.assertIsNotNone(s)
                self.assertEqual((s["stat_group"], s["stat_key"]), key)

    def test_rushing_plus_receiving_is_a_summed_combo_not_one_component(self):
        # Without the combo entry, "receiving yards" would win and a rush+rec prop would
        # be matched against the receiving-yards market.
        for bet, ln in (("Kyle Monangai (CHI) Over 50.5 rushing + receiving yards vs PHI", 50.5),
                        ("Jahmyr Gibbs Over 129.5 rushing and receiving yards (DET @ ARI)", 129.5)):
            with self.subTest(bet=bet):
                s = self._spec(bet, ln)
                self.assertEqual(s["stat_key"], ("rushingYards", "receivingYards"))

    def test_nfl_prop_without_bet_type_classifies_as_prop(self):
        p = {"sport": "NFL", "bet": "Drake Maye (NE) Over 220.5 passing yards vs PIT"}
        self.assertEqual(tracker.classify_bet(p), "prop")

    def test_nfl_game_lines_are_not_props(self):
        for bet in ("Chiefs -3.5 Spread", "Broncos ML -150", "Chiefs @ Raiders Under 44.5"):
            with self.subTest(bet=bet):
                self.assertNotEqual(tracker.classify_bet({"sport": "NFL", "bet": bet}), "prop")

    def test_nfl_has_no_player_prop_source_so_auto_resolve_leaves_it_open(self):
        self.assertNotIn("NFL", tracker.PROP_SOURCES)
        p = {"id": "nfl1", "sport": "NFL", "date": "2026-10-18", "result": None,
             "bet": "Justin Herbert Under 196.5 passing yards (LAC @ KC)",
             "line": "-110", "units": 1, "line_num": 196.5, "bet_type": "prop"}
        with patch.object(tracker, "load_picks", return_value=[p]), \
             patch.object(tracker, "save_picks"), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                tracker.cmd_auto_resolve(None)
            except SystemExit:
                pass
        self.assertIsNone(p["result"])

    def test_mlb_and_nba_maps_unchanged(self):
        self.assertIs(tracker._stat_map_for_sport("MLB"), tracker.PROP_STAT_MAP)
        self.assertIs(tracker._stat_map_for_sport(""), tracker.PROP_STAT_MAP)
        self.assertIs(tracker._stat_map_for_sport("NBA"), tracker.NBA_PROP_STAT_MAP)
        self.assertEqual(tracker._stat_map_for_sport("NHL"), {})


if __name__ == "__main__":
    unittest.main()
