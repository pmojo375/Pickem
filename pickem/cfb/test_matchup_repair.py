from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from cfb.models import Game, GameSpread, League, LeagueGame, Season, Team, Week
from cfb.services.spreads import find_spread_match, reverse_spread_sides


from cfb.tasks import pull_season_games


class ChampionshipRepairTests(TestCase):
    def test_repair_preserves_team_lines_even_when_repeated(self):
        season = Season.objects.create(year=2026)
        iu = Team.objects.create(season=season, name="Indiana")
        ucla = Team.objects.create(season=season, name="UCLA")
        game = Game.objects.create(
            season=season, external_id="401869534", home_team=ucla, away_team=iu,
            home_score=31, away_score=21, kickoff=timezone.now(),
            current_home_spread=14, current_away_spread=-14,
            opening_home_spread=13, opening_away_spread=-13,
        )
        Game.objects.filter(pk=game.pk).update(is_final=True)
        history = GameSpread.objects.create(game=game, home_spread=12, away_spread=-12)
        owner = get_user_model().objects.create_user(username="commissioner")
        league = League.objects.create(name="ATS", created_by=owner)
        entry = LeagueGame.objects.create(
            game=game, league=league, locked_home_spread=14.5, locked_away_spread=-14.5,
        )

        for _ in range(2):
            call_command("repair_indiana_ucla")
            game.refresh_from_db()
            entry.refresh_from_db()
            history.refresh_from_db()
            self.assertEqual((game.home_team_id, game.away_team_id), (iu.pk, ucla.pk))
            self.assertEqual((game.home_score, game.away_score), (31, 21))
            self.assertEqual((game.current_home_spread, game.opening_home_spread), (-14, -13))
            self.assertEqual((entry.locked_home_spread, entry.locked_away_spread), (-14.5, 14.5))
            self.assertEqual((history.home_spread, history.away_spread), (-12, 12))

        found, reversed_sides = find_spread_match(Game.objects.all(), "UCLA", "Indiana")
        self.assertEqual(found, game)
        self.assertTrue(reversed_sides)
        line = dict(home_spread=14, away_spread=-14, home_spread_open=13, away_spread_open=-13)
        reverse_spread_sides(line)
        self.assertEqual((line["home_spread"], line["home_spread_open"]), (-14, -13))

    @patch("cfb.services.sports.cfbd.get_cfbd_client")
    def test_schedule_refresh_cannot_undo_home_team_correction(self, client):
        season = Season.objects.create(year=2026, teams_pulled=True)
        now = timezone.now()
        week = Week.objects.create(season=season, number=14, start_date=now.date(), end_date=now.date())
        iu = Team.objects.create(season=season, name="Indiana", classification="fbs")
        ucla = Team.objects.create(season=season, name="UCLA", classification="fbs")
        game = Game.objects.create(
            season=season, external_id="401869534", week=week, home_team=iu, away_team=ucla,
            home_score=31, away_score=21, kickoff=now,
        )
        client.return_value.fetch_all_season_games.return_value = [{
            "id": 401869534, "homeTeam": "UCLA", "awayTeam": "Indiana", "week": 14,
            "homePoints": 21, "awayPoints": 31, "completed": True, "startDate": now.isoformat(),
        }]
        with self.assertLogs("cfb.services.sports.sync", level="WARNING") as messages:
            pull_season_games(season_year=2026, force=True)
        self.assertTrue(any("reversed home/away" in message for message in messages.output))
        game.refresh_from_db()
        self.assertEqual((game.home_team, game.away_team, game.home_score, game.away_score), (iu, ucla, 31, 21))
        self.assertEqual(Game.objects.filter(external_id="401869534").count(), 1)
