from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from cfb.services.live import _apply_event_to_game


class EspnTeamScoreTests(TestCase):
    def setUp(self):
        self.iu = SimpleNamespace(name="Indiana", abbreviation="IU", espn_id="84")
        self.ucla = SimpleNamespace(name="UCLA", abbreviation="UCLA", espn_id="26")
        self.game = SimpleNamespace(pk=1, home_team=self.ucla, away_team=self.iu, save=Mock())
        self.competition = {
            "competitors": [
                {"id": "84", "homeAway": "home", "score": "31", "team": {"location": "Indiana"}},
                {"id": "26", "homeAway": "away", "score": "21", "team": {"location": "UCLA"}},
            ],
            "situation": {"possession": "84"},
        }
        self.event = {"competitions": [self.competition], "status": {"type": {"state": "post"}}}

    def test_reversed_final(self):
        self.assertTrue(_apply_event_to_game(self.game, self.event))
        self.assertEqual((self.game.home_score, self.game.away_score), (21, 31))
        self.assertTrue(self.game.is_final)

    def test_normal_orientation_and_reordered_feed(self):
        self.game.home_team, self.game.away_team = self.iu, self.ucla
        self.competition["competitors"].reverse()
        self.assertTrue(_apply_event_to_game(self.game, self.event))
        self.assertEqual((self.game.home_score, self.game.away_score), (31, 21))

    def test_legacy_rows_match_school_and_possession(self):
        self.iu.espn_id = self.ucla.espn_id = None
        self.event["status"]["type"]["state"] = "in"
        self.assertTrue(_apply_event_to_game(self.game, self.event))
        self.assertEqual((self.game.home_score, self.game.away_score), (21, 31))
        self.assertEqual(self.game.possession, "away")

    def test_conflicting_id_skips_write(self):
        self.iu.espn_id = "999"
        self.assertFalse(_apply_event_to_game(self.game, self.event))
        self.game.save.assert_not_called()
