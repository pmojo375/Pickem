"""
Multi-sport foundation tests covering:
- Sport, Pool, Period, and multi-sport Season models
- League hosting multiple pools (CFB + CBB) with full scoring/rules/payment isolation
- CBBDProvider + generic sync engine (teams, periods, March Madness tournament metadata, spreads, rankings, stats)
- Sport-aware ESPN live-score polling (CFB quarters/possession vs CBB halves/OT/groups=50)
- Multi-sport views, pool switcher, pool creation/toggle, settings FBS filter bypass, and API filtering
- Zero-data-loss backfill logic from migration 0037
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cfb.models import (
    Game,
    GameSpread,
    League,
    LeagueGame,
    LeagueMembership,
    LeagueRules,
    MemberPeriod,
    MemberSeason,
    MemberSeasonPayment,
    Period,
    Pick,
    Pool,
    Ranking,
    Season,
    Sport,
    Team,
    TeamStat,
)
from cfb.services import live as live_service
from cfb.services import season as season_service
from cfb.services.pools import list_pool_types
from cfb.services.scoring import update_member_week_for_game
from cfb.services.sports.cbbd import CBBDAPIClient, CBBDProvider
from cfb.services.sports.sync import (
    sync_games,
    sync_periods,
    sync_rankings,
    sync_spreads,
    sync_team_stats,
    sync_teams,
)

User = get_user_model()
ET = ZoneInfo("America/New_York")


class SportAndPoolModelTests(TestCase):
    def test_seeded_sports_and_period_formatting(self):
        cfb = Sport.objects.get(slug="cfb")
        cbb = Sport.objects.get(slug="cbb")

        self.assertTrue(cfb.is_football)
        self.assertFalse(cbb.is_football)
        self.assertEqual(cbb.espn_groups, "50")
        self.assertEqual(cbb.data_provider, "cbbd")

        self.assertEqual(cfb.format_game_period(1), "Q1")
        self.assertEqual(cfb.format_game_period(4), "Q4")
        self.assertEqual(cfb.format_game_period(5), "OT")
        self.assertEqual(cfb.format_game_period(6), "2OT")

        self.assertEqual(cbb.format_game_period(1), "1H")
        self.assertEqual(cbb.format_game_period(2), "2H")
        self.assertEqual(cbb.format_game_period(3), "OT")
        self.assertEqual(cbb.format_game_period(4), "2OT")
        self.assertEqual(cbb.format_game_period(1, status_name="STATUS_HALFTIME"), "Halftime")

    def test_simultaneous_active_seasons_for_same_year_across_sports(self):
        cfb = Sport.objects.get(slug="cfb")
        cbb = Sport.objects.get(slug="cbb")

        cfb_2026 = Season.objects.create(sport=cfb, year=2026, name="2026 CFB", is_active=True)
        cbb_2026 = Season.objects.create(sport=cbb, year=2026, name="2025-26 CBB", is_active=True)

        self.assertEqual(Season.get_active(sport="cfb"), cfb_2026)
        self.assertEqual(Season.get_active(sport="cbb"), cbb_2026)

    def test_period_timestamps_and_round_display_name(self):
        cbb = Sport.objects.get(slug="cbb")
        season = Season.objects.create(sport=cbb, year=2026, is_active=True)
        start_at = datetime(2026, 3, 19, 12, 0, tzinfo=ET)
        end_at = datetime(2026, 3, 20, 23, 59, tzinfo=ET)

        r64 = Period.objects.create(
            season=season,
            number=2,
            season_type="postseason",
            period_type=Period.PERIOD_TYPE_ROUND,
            name="Round of 64",
            description="round",
            start_at=start_at,
            end_at=end_at,
        )
        self.assertEqual(r64.display_name, "Round of 64")
        self.assertEqual(r64.description, "round")
        self.assertEqual(r64.start_date, date(2026, 3, 19))
        self.assertEqual(r64.end_date, date(2026, 3, 20))

        # Unnamed week falls back to "Week N"
        w1 = Period.objects.create(
            season=season,
            number=1,
            season_type="regular",
            start_at=datetime(2025, 11, 3, 0, 0, tzinfo=ET),
            end_at=datetime(2025, 11, 9, 23, 59, tzinfo=ET),
        )
        self.assertEqual(w1.display_name, "Week 1")

    def test_pool_type_registry_declares_march_madness_modes(self):
        specs = {spec.slug: spec for spec in list_pool_types()}
        self.assertIn("pickem", specs)
        self.assertIn("bracket", specs)
        self.assertIn("survivor", specs)
        self.assertTrue(specs["pickem"].is_implemented)
        self.assertTrue(specs["bracket"].is_implemented)
        self.assertTrue(specs["survivor"].is_implemented)


class MultiPoolLeagueIsolationTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.owner = User.objects.create_user("multi_owner", "owner@example.com", "pass12345")
        self.member = User.objects.create_user("multi_member", "member@example.com", "pass12345")
        self.league = League.objects.create(name="All Sports Crew", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")
        LeagueMembership.objects.create(league=self.league, user=self.member, role="member")

        self.cfb = Sport.objects.get(slug="cfb")
        self.cbb = Sport.objects.get(slug="cbb")

        self.cfb_season = Season.objects.create(sport=self.cfb, year=2026, name="2026 CFB", is_active=True)
        self.cbb_season = Season.objects.create(sport=self.cbb, year=2026, name="2026 CBB", is_active=True)

        self.cfb_pool = Pool.objects.create(
            league=self.league, sport=self.cfb, pool_type=Pool.POOL_TYPE_PICKEM, name="CFB Pick'em"
        )
        self.cbb_pool = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_PICKEM, name="March Madness Pick'em"
        )

        self.cfb_rules = LeagueRules.objects.create(
            pool=self.cfb_pool,
            league=self.league,
            season=self.cfb_season,
            points_per_correct_pick=1,
            against_the_spread_enabled=False,
            entry_fee=Decimal("50.00"),
        )
        self.cbb_rules = LeagueRules.objects.create(
            pool=self.cbb_pool,
            league=self.league,
            season=self.cbb_season,
            points_per_correct_pick=3,
            against_the_spread_enabled=False,
            entry_fee=Decimal("20.00"),
        )

        now = timezone.now()
        self.cfb_period = Period.objects.create(
            season=self.cfb_season,
            number=1,
            season_type="regular",
            start_at=now - timedelta(days=1),
            end_at=now + timedelta(days=2),
        )
        self.cbb_period = Period.objects.create(
            season=self.cbb_season,
            number=1,
            season_type="postseason",
            period_type=Period.PERIOD_TYPE_ROUND,
            name="Round of 64",
            description="round",
            start_at=now - timedelta(days=1),
            end_at=now + timedelta(days=2),
        )

        cfb_home = Team.objects.create(season=self.cfb_season, name="Michigan", classification="fbs")
        cfb_away = Team.objects.create(season=self.cfb_season, name="Ohio State", classification="fbs")
        cbb_home = Team.objects.create(season=self.cbb_season, name="Duke", classification="d1")
        cbb_away = Team.objects.create(season=self.cbb_season, name="Vermont", classification="d1")

        self.cfb_game = Game.objects.create(
            season=self.cfb_season,
            period=self.cfb_period,
            home_team=cfb_home,
            away_team=cfb_away,
            kickoff=now - timedelta(hours=4),
            home_score=28,
            away_score=14,
            is_final=True,
        )
        self.cbb_game = Game.objects.create(
            season=self.cbb_season,
            period=self.cbb_period,
            home_team=cbb_home,
            away_team=cbb_away,
            home_seed=1,
            away_seed=16,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            kickoff=now - timedelta(hours=2),
            home_score=84,
            away_score=60,
            is_final=True,
        )

        LeagueGame.objects.create(pool=self.cfb_pool, league=self.league, game=self.cfb_game, is_active=True)
        LeagueGame.objects.create(pool=self.cbb_pool, league=self.league, game=self.cbb_game, is_active=True)

        Pick.objects.create(
            user=self.owner, pool=self.cfb_pool, league=self.league, game=self.cfb_game, picked_team=cfb_home
        )
        Pick.objects.create(
            user=self.owner, pool=self.cbb_pool, league=self.league, game=self.cbb_game, picked_team=cbb_home
        )

    def test_scoring_and_payments_are_isolated_per_pool(self):
        update_member_week_for_game(self.cfb_game)
        update_member_week_for_game(self.cbb_game)

        cfb_ms = MemberSeason.objects.get(pool=self.cfb_pool, season=self.cfb_season, user=self.owner)
        cbb_ms = MemberSeason.objects.get(pool=self.cbb_pool, season=self.cbb_season, user=self.owner)

        self.assertEqual(cfb_ms.points, 1)
        self.assertEqual(cbb_ms.points, 3)

        cfb_mp = MemberPeriod.objects.get(pool=self.cfb_pool, period=self.cfb_period, user=self.owner)
        cbb_mp = MemberPeriod.objects.get(pool=self.cbb_pool, period=self.cbb_period, user=self.owner)
        self.assertEqual(cfb_mp.points, 1)
        self.assertEqual(cbb_mp.points, 3)

        # Payments are also independent per pool
        MemberSeasonPayment.objects.create(
            pool=self.cfb_pool, league=self.league, season=self.cfb_season, user=self.member, paid=True
        )
        MemberSeasonPayment.objects.create(
            pool=self.cbb_pool, league=self.league, season=self.cbb_season, user=self.member, paid=False
        )
        self.assertTrue(
            MemberSeasonPayment.objects.get(pool=self.cfb_pool, user=self.member).paid
        )
        self.assertFalse(
            MemberSeasonPayment.objects.get(pool=self.cbb_pool, user=self.member).paid
        )

    @patch("cfb.services.season._start_initialize", return_value=(True, "queued", None))
    def test_start_new_season_for_cbb_does_not_deactivate_cfb(self, _mock_init):
        result = season_service.start_new_season(2027, sport_slug="cbb")

        self.cfb_season.refresh_from_db()
        self.cbb_season.refresh_from_db()
        self.assertTrue(self.cfb_season.is_active)
        self.assertFalse(self.cbb_season.is_active)
        self.assertTrue(result["season"].is_active)
        self.assertEqual(result["season"].sport.slug, "cbb")
        self.assertEqual(result["rules_copied"], 1)
        self.assertTrue(
            LeagueRules.objects.filter(pool=self.cbb_pool, season=result["season"]).exists()
        )


class CBBDProviderAndSyncTests(TestCase):
    def setUp(self):
        self.cbb = Sport.objects.get(slug="cbb")
        self.season = Season.objects.create(sport=self.cbb, year=2026, name="2025-26 CBB", is_active=True)

    def test_cbbd_sync_teams_periods_march_madness_games_lines_rankings_and_stats(self):
        mock_client = Mock(spec=CBBDAPIClient)
        mock_client.fetch_teams.return_value = [
            {
                "id": 150,
                "sourceId": "150",
                "school": "Duke",
                "mascot": "Blue Devils",
                "abbreviation": "DUKE",
                "conference": "ACC",
                "primaryColor": "#003087",
                "secondaryColor": "#FFFFFF",
                "logos": ["https://a.espncdn.com/i/teamlogos/ncaa/500/150.png"],
                "currentVenue": "Cameron Indoor Stadium",
                "currentCity": "Durham",
                "currentState": "NC",
            },
            {
                "id": 2305,
                "sourceId": "2305",
                "school": "Kansas",
                "mascot": "Jayhawks",
                "abbreviation": "KU",
                "conference": "Big 12",
                "primaryColor": "#0051BA",
                "secondaryColor": "#E8000D",
                "logos": ["https://a.espncdn.com/i/teamlogos/ncaa/500/2305.png"],
                "currentVenue": "Allen Fieldhouse",
                "currentCity": "Lawrence",
                "currentState": "KS",
            },
        ]
        # Regular season returns 1 game on first chunk, empty on remaining monthly slices; postseason returns 1 NCAA tournament game
        reg_game = {
            "id": 90001,
            "sourceId": "401700001",
            "season": 2026,
            "seasonType": "regular",
            "startDate": "2025-11-12T00:00:00Z",
            "homeTeam": "Duke",
            "homeTeamId": 150,
            "awayTeam": "Kansas",
            "awayTeamId": 2305,
            "homeConference": "ACC",
            "awayConference": "Big 12",
            "neutralSite": True,
            "conferenceGame": False,
            "venue": "State Farm Arena",
            "venueId": 999,
            "status": "final",
            "homePoints": 78,
            "awayPoints": 72,
            "homePeriodPoints": [38, 40],
            "awayPeriodPoints": [35, 37],
        }
        tourney_game = {
            "id": 99001,
            "sourceId": "401800064",
            "season": 2026,
            "seasonType": "postseason",
            "tournament": "NCAA",
            "gameNotes": "Men's Basketball Championship - East Region - 1st Round",
            "startDate": "2026-03-20T18:10:00Z",
            "homeTeam": "Duke",
            "homeTeamId": 150,
            "homeSeed": 1,
            "awayTeam": "Kansas",
            "awayTeamId": 2305,
            "awaySeed": 8,
            "neutralSite": True,
            "status": "scheduled",
        }

        def fake_fetch_games(season, season_type=None, start_date_range=None, end_date_range=None, tournament=None):
            if season_type == "postseason":
                return [tourney_game]
            if start_date_range and start_date_range.year == 2025 and start_date_range.month == 11:
                return [reg_game]
            return []

        mock_client.fetch_games.side_effect = fake_fetch_games
        mock_client.fetch_lines.return_value = [
            {
                "gameId": 99001,  # CBBD internal ID, distinct from ESPN sourceId 401800064
                "homeTeam": "Duke",
                "awayTeam": "Kansas",
                "lines": [
                    {
                        "provider": "DraftKings",
                        "spread": -6.5,
                        "spreadOpen": -5.5,
                        "overUnder": 146.5,
                        "overUnderOpen": 145.0,
                    }
                ],
            }
        ]
        mock_client.fetch_rankings.return_value = [
            {
                "season": 2026,
                "seasonType": "regular",
                "week": 2,
                "pollType": "ap",
                "teamId": 150,
                "team": "Duke",
                "ranking": 2,
                "points": 1420,
                "firstPlaceVotes": 10,
            }
        ]
        mock_client.fetch_team_season_stats.return_value = [
            {
                "team": "Duke",
                "teamId": 150,
                "pace": 71.2,
                "teamStats": {
                    "points": {"total": 2400},
                    "fourFactors": {"effectiveFieldGoalPct": 56.8},
                },
            }
        ]

        provider = CBBDProvider(client=mock_client)

        teams_res = sync_teams(self.season, provider=provider)
        self.assertEqual(teams_res["created"], 2)
        duke = Team.objects.get(season=self.season, name="Duke")
        self.assertEqual(duke.external_id, "150")
        self.assertEqual(duke.espn_id, "150")
        self.assertEqual(duke.logo_url, "https://a.espncdn.com/i/teamlogos/ncaa/500/150.png")

        periods_res = sync_periods(self.season, provider=provider)
        self.assertGreater(periods_res, 10)
        r64_period = Period.objects.get(
            season=self.season, season_type="postseason", name="Round of 64"
        )
        self.assertEqual(r64_period.period_type, Period.PERIOD_TYPE_ROUND)
        self.assertEqual(r64_period.description, "round")

        reg_res = sync_games(self.season, season_type="regular", provider=provider)
        post_res = sync_games(self.season, season_type="postseason", provider=provider)
        self.assertEqual(reg_res["created"], 1)
        self.assertEqual(post_res["created"], 1)

        mm_game = Game.objects.get(season=self.season, external_id="401800064")
        self.assertEqual(mm_game.provider_id, "99001")
        self.assertEqual(mm_game.home_seed, 1)
        self.assertEqual(mm_game.away_seed, 8)
        self.assertEqual(mm_game.tournament, "NCAA")
        self.assertEqual(mm_game.tournament_round, "Round of 64")
        self.assertEqual(mm_game.tournament_region, "East")
        self.assertEqual(mm_game.period, r64_period)

        # Spreads match CBBD gameId 99001 via provider_id!
        spreads_res = sync_spreads(self.season, period=r64_period, season_type="postseason", provider=provider)
        self.assertEqual(spreads_res["updated"], 1)
        mm_game.refresh_from_db()
        self.assertEqual(mm_game.current_home_spread, Decimal("-6.5"))
        self.assertEqual(mm_game.current_away_spread, Decimal("6.5"))
        self.assertEqual(GameSpread.objects.filter(game=mm_game, source="DraftKings").count(), 1)

        # Rankings sync
        rankings_res = sync_rankings(self.season, season_type="regular", provider=provider)
        self.assertEqual(rankings_res["created"], 1)
        self.assertTrue(
            Ranking.objects.filter(season=self.season, team=duke, poll="AP Top 25", rank=2).exists()
        )

        # Team stats sync
        stats_res = sync_team_stats(self.season, provider=provider)
        self.assertGreaterEqual(stats_res["created"], 2)
        self.assertTrue(TeamStat.objects.filter(season=self.season, team=duke, stat="pace").exists())


class SportAwareLivePollingTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.cbb = Sport.objects.get(slug="cbb")
        self.cfb = Sport.objects.get(slug="cfb")
        self.cbb_season = Season.objects.create(sport=self.cbb, year=2026, is_active=True)
        self.cfb_season = Season.objects.create(sport=self.cfb, year=2026, is_active=True)

        self.duke = Team.objects.create(season=self.cbb_season, name="Duke", abbreviation="DUKE", espn_id="150")
        self.unc = Team.objects.create(season=self.cbb_season, name="North Carolina", abbreviation="UNC", espn_id="153")
        self.cbb_game = Game.objects.create(
            season=self.cbb_season,
            external_id="401800999",
            home_team=self.duke,
            away_team=self.unc,
            kickoff=timezone.now() - timedelta(minutes=45),
        )

    @patch("cfb.services.live.requests.get")
    def test_espn_scoreboard_urls_include_groups_for_cbb_only(self, mock_get):
        cbb_urls = live_service.get_espn_scoreboard_urls(self.cbb)
        cfb_urls = live_service.get_espn_scoreboard_urls(self.cfb)

        self.assertTrue(any("basketball/mens-college-basketball/scoreboard" in u for u in cbb_urls))
        self.assertTrue(any("football/college-football/scoreboard" in u for u in cfb_urls))

        mock_resp = Mock()
        mock_resp.json.return_value = {"events": []}
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        live_service._fetch_scoreboard({"dates": "20260320"}, sport=self.cbb)
        cbb_call_kwargs = mock_get.call_args.kwargs
        self.assertEqual(cbb_call_kwargs["params"]["groups"], "50")

        live_service._fetch_scoreboard({"dates": "20260905"}, sport=self.cfb)
        cfb_call_kwargs = mock_get.call_args.kwargs
        self.assertNotIn("groups", cfb_call_kwargs["params"])

    @patch("cfb.services.live._fetch_scoreboard")
    def test_live_poll_populates_basketball_half_and_skips_football_fields(self, mock_fetch):
        mock_fetch.return_value = {
            "events": [
                {
                    "id": "401800999",
                    "status": {
                        "period": 2,
                        "displayClock": "08:42",
                        "type": {"name": "STATUS_IN_PROGRESS", "state": "in", "completed": False},
                    },
                    "competitions": [
                        {
                            "competitors": [
                                {
                                    "homeAway": "home",
                                    "score": "54",
                                    "team": {"id": "150", "displayName": "Duke Blue Devils", "abbreviation": "DUKE"},
                                    "linescores": [{"value": 34}, {"value": 20}],
                                },
                                {
                                    "homeAway": "away",
                                    "score": "49",
                                    "team": {"id": "153", "displayName": "North Carolina Tar Heels", "abbreviation": "UNC"},
                                    "linescores": [{"value": 31}, {"value": 18}],
                                },
                            ],
                            "situation": {
                                "possession": "150",
                                "shortDownDistanceText": "1st & 10",
                            },
                        }
                    ],
                }
            ]
        }

        updated = live_service.fetch_and_store_live_scores(sport=self.cbb)
        self.assertEqual(updated, 1)

        self.cbb_game.refresh_from_db()
        self.assertEqual(self.cbb_game.home_score, 54)
        self.assertEqual(self.cbb_game.away_score, 49)
        self.assertEqual(self.cbb_game.quarter, 2)
        self.assertEqual(self.cbb_game.period_label, "2H")
        self.assertEqual(self.cbb_game.display_period, "2H")
        self.assertEqual(self.cbb_game.clock, "08:42")
        # Football-only fields stay blank for basketball
        self.assertEqual(self.cbb_game.possession, "")
        self.assertEqual(self.cbb_game.down_distance_text, "")
        self.assertEqual(self.cbb_game.sport_data["period_scores"]["home"], [34, 20])
        self.assertEqual(self.cbb_game.sport_data["period_scores"]["away"], [31, 18])


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class MultiSportViewsAndAPITests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.owner = User.objects.create_user("view_owner", "vowner@example.com", "pass12345", is_staff=True)
        self.league = League.objects.create(name="Multi View League", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")

        self.cfb = Sport.objects.get(slug="cfb")
        self.cbb = Sport.objects.get(slug="cbb")
        self.cfb_season = Season.objects.create(sport=self.cfb, year=2026, is_active=True)
        self.cbb_season = Season.objects.create(sport=self.cbb, year=2026, is_active=True)

        self.cfb_pool = Pool.objects.create(
            league=self.league, sport=self.cfb, pool_type=Pool.POOL_TYPE_PICKEM, name="CFB Pick'em"
        )
        self.cbb_pool = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_PICKEM, name="March Madness"
        )
        LeagueRules.objects.create(pool=self.cfb_pool, league=self.league, season=self.cfb_season)
        LeagueRules.objects.create(pool=self.cbb_pool, league=self.league, season=self.cbb_season)

        now = timezone.now()
        self.cbb_period = Period.objects.create(
            season=self.cbb_season,
            number=1,
            season_type="postseason",
            period_type=Period.PERIOD_TYPE_ROUND,
            name="Round of 64",
            description="round",
            start_at=now - timedelta(hours=6),
            end_at=now + timedelta(days=2),
        )
        self.duke = Team.objects.create(
            season=self.cbb_season,
            name="Duke",
            abbreviation="DUKE",
            classification="d1",
            logo_url="https://a.espncdn.com/i/teamlogos/ncaa/500/150.png",
        )
        self.vermont = Team.objects.create(
            season=self.cbb_season,
            name="Vermont",
            abbreviation="UVM",
            classification="d1",
        )
        self.cbb_game = Game.objects.create(
            season=self.cbb_season,
            period=self.cbb_period,
            home_team=self.duke,
            away_team=self.vermont,
            home_seed=1,
            away_seed=16,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            kickoff=now + timedelta(hours=3),
            quarter=2,
            period_label="2H",
            clock="04:12",
            home_score=65,
            away_score=52,
        )
        LeagueGame.objects.create(pool=self.cbb_pool, league=self.league, game=self.cbb_game, is_active=True)
        Pick.objects.create(
            user=self.owner, pool=self.cbb_pool, league=self.league, game=self.cbb_game, picked_team=self.duke
        )
        self.client.force_login(self.owner)

    def test_games_api_filters_by_sport_and_tournament(self):
        resp = self.client.get(reverse("api_games_list"), {"sport": "cbb", "tournament": "NCAA"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["count"], 1)
        game = payload["games"][0]
        self.assertEqual(game["sport"]["slug"], "cbb")
        self.assertFalse(game["sport"]["is_football"])
        self.assertEqual(game["period_label"], "2H")
        self.assertEqual(game["home_seed"], 1)
        self.assertEqual(game["away_seed"], 16)
        self.assertEqual(game["tournament_round"], "Round of 64")

        # CFB filter should exclude CBB game
        resp_cfb = self.client.get(reverse("api_games_list"), {"sport": "cfb"})
        self.assertEqual(resp_cfb.json()["count"], 0)

    def test_system_status_lists_all_active_sport_seasons(self):
        resp = self.client.get(reverse("api_system_status"))
        self.assertEqual(resp.status_code, 200)
        slugs = {s["sport"] for s in resp.json()["active_seasons"]}
        self.assertEqual(slugs, {"cfb", "cbb"})

    def test_settings_view_does_not_apply_fbs_filter_to_cbb_pool(self):
        resp = self.client.get(
            reverse("settings"),
            {"league_id": self.league.id, "pool_id": self.cbb_pool.id},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["current_pool"], self.cbb_pool)
        games = [g for g, _ in resp.context["games_with_selection"]]
        self.assertIn(self.cbb_game, games)
        self.assertContains(resp, "Round of 64")

    def test_live_view_renders_basketball_half_and_seeds(self):
        # Put kickoff in past so live view stays on this period
        self.cbb_game.kickoff = timezone.now() - timedelta(hours=1)
        self.cbb_game.save(update_fields=["kickoff"])

        resp = self.client.get(
            reverse("live"),
            {"league_id": self.league.id, "pool_id": self.cbb_pool.id},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "2H")
        self.assertContains(resp, "Round of 64")
        self.assertNotContains(resp, "Q2")
        self.assertNotContains(resp, 'data-possession-icon="home"')

    def test_league_pool_create_and_toggle_views(self):
        create_resp = self.client.post(
            reverse("league_pool_create", args=[self.league.id]),
            {"sport": "cbb", "pool_type": "pickem", "name": "Conference Tourney"},
        )
        self.assertEqual(create_resp.status_code, 302)
        new_pool = Pool.objects.get(league=self.league, name="Conference Tourney")
        self.assertEqual(new_pool.sport, self.cbb)
        self.assertTrue(new_pool.is_active)

        toggle_resp = self.client.post(
            reverse("league_pool_toggle", args=[self.league.id, new_pool.id])
        )
        self.assertEqual(toggle_resp.status_code, 302)
        new_pool.refresh_from_db()
        self.assertFalse(new_pool.is_active)

    @patch("cfb.services.season._start_initialize", return_value=(True, "queued", None))
    def test_start_new_season_view_creates_cbb_season(self, _mock_init):
        resp = self.client.post(
            reverse("start_new_season"),
            {"sport": "cbb", "year": "2027", "name": "2026-27 CBB", "confirm": "on"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Season.objects.filter(sport=self.cbb, year=2027, is_active=True).exists())
        # CFB 2026 remains active
        self.cfb_season.refresh_from_db()
        self.assertTrue(self.cfb_season.is_active)


from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class MultiSportMigrationBackfillTests(TransactionTestCase):
    """End-to-end zero-data-loss test migrating a populated DB from 0035 -> 0038."""

    migrate_from = [("cfb", "0035_slate_push_alerts")]
    migrate_to = [("cfb", "0038_finalize_multi_sport_constraints")]

    def test_0035_to_0038_preserves_existing_cfb_data_and_backfills_pools(self):
        executor = MigrationExecutor(connection)
        try:
            executor.migrate(self.migrate_from)
            old_apps = executor.loader.project_state(self.migrate_from).apps

            AuthUser = old_apps.get_model("auth", "User")
            LeagueOld = old_apps.get_model("cfb", "League")
            SeasonOld = old_apps.get_model("cfb", "Season")
            WeekOld = old_apps.get_model("cfb", "Week")
            TeamOld = old_apps.get_model("cfb", "Team")
            GameOld = old_apps.get_model("cfb", "Game")
            LeagueRulesOld = old_apps.get_model("cfb", "LeagueRules")
            LeagueGameOld = old_apps.get_model("cfb", "LeagueGame")
            PickOld = old_apps.get_model("cfb", "Pick")
            MemberWeekOld = old_apps.get_model("cfb", "MemberWeek")
            MemberSeasonOld = old_apps.get_model("cfb", "MemberSeason")
            PaymentOld = old_apps.get_model("cfb", "MemberSeasonPayment")
            SubOld = old_apps.get_model("cfb", "PushSubscription")
            PushOld = old_apps.get_model("cfb", "WeeklyPickPush")

            user = AuthUser.objects.create(username="legacy_owner", email="legacy@example.com")
            league = LeagueOld.objects.create(
                name="Legacy CFB Crew",
                created_by=user,
                is_active=True,
                season_opt_in_required=False,
            )
            season = SeasonOld.objects.create(year=2025, name="2025 Season", is_active=True)
            week = WeekOld.objects.create(
                season=season,
                number=1,
                season_type="regular",
                start_date=date(2025, 8, 30),
                end_date=date(2025, 9, 1),
            )
            home = TeamOld.objects.create(season=season, name="Alabama", cfbd_id=333, classification="fbs")
            away = TeamOld.objects.create(season=season, name="Georgia", cfbd_id=61, classification="fbs")
            game = GameOld.objects.create(
                season=season,
                week=week,
                external_id="401628001",
                home_team=home,
                away_team=away,
                kickoff=datetime(2025, 8, 30, 19, 30, tzinfo=ET),
                home_score=27,
                away_score=24,
                is_final=True,
            )
            rules = LeagueRulesOld.objects.create(
                league=league,
                season=season,
                points_per_correct_pick=2,
                season_end_week=week,
            )
            lg = LeagueGameOld.objects.create(league=league, game=game, is_active=True)
            pick = PickOld.objects.create(user=user, league=league, game=game, picked_team=home, is_correct=True)
            mw = MemberWeekOld.objects.create(league=league, week=week, user=user, points=2, correct=1, picks_made=1)
            ms = MemberSeasonOld.objects.create(league=league, season=season, user=user, points=2, correct=1, picks_made=1)
            pay = PaymentOld.objects.create(league=league, season=season, user=user, paid=True)
            sub = SubOld.objects.create(user=user, endpoint="https://push.example.com/sub/1", p256dh="k", auth="a")
            push = PushOld.objects.create(subscription=sub, league=league, week=week, event="published", payload={"title": "Week 1"})

            # Migrate forward through 0036 -> 0037 -> 0038
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(self.migrate_to)
            new_apps = executor.loader.project_state(self.migrate_to).apps

            SportNew = new_apps.get_model("cfb", "Sport")
            PoolNew = new_apps.get_model("cfb", "Pool")
            SeasonNew = new_apps.get_model("cfb", "Season")
            PeriodNew = new_apps.get_model("cfb", "Period")
            TeamNew = new_apps.get_model("cfb", "Team")
            GameNew = new_apps.get_model("cfb", "Game")
            LeagueRulesNew = new_apps.get_model("cfb", "LeagueRules")
            LeagueGameNew = new_apps.get_model("cfb", "LeagueGame")
            PickNew = new_apps.get_model("cfb", "Pick")
            MemberPeriodNew = new_apps.get_model("cfb", "MemberPeriod")
            MemberSeasonNew = new_apps.get_model("cfb", "MemberSeason")
            PaymentNew = new_apps.get_model("cfb", "MemberSeasonPayment")
            PushNew = new_apps.get_model("cfb", "WeeklyPickPush")

            cfb = SportNew.objects.get(slug="cfb")
            cbb = SportNew.objects.get(slug="cbb")
            self.assertEqual(cbb.espn_groups, "50")

            migrated_season = SeasonNew.objects.get(pk=season.pk)
            self.assertEqual(migrated_season.sport_id, cfb.pk)

            migrated_period = PeriodNew.objects.get(pk=week.pk)
            self.assertEqual(migrated_period.period_type, "week")
            self.assertEqual(migrated_period.description, "week")
            self.assertEqual(migrated_period.start_at.astimezone(ET).date(), date(2025, 8, 30))
            self.assertEqual(migrated_period.end_at.astimezone(ET).date(), date(2025, 9, 1))

            self.assertEqual(TeamNew.objects.get(pk=home.pk).external_id, "333")
            migrated_game = GameNew.objects.get(pk=game.pk)
            self.assertEqual(migrated_game.provider_id, "401628001")
            self.assertEqual(migrated_game.period_id, week.pk)
            self.assertEqual((migrated_game.home_score, migrated_game.away_score), (27, 24))

            default_pool = PoolNew.objects.get(league_id=league.pk, sport=cfb, pool_type="pickem")
            self.assertTrue(default_pool.is_active)

            migrated_rules = LeagueRulesNew.objects.get(pk=rules.pk)
            self.assertEqual(migrated_rules.pool_id, default_pool.pk)
            self.assertEqual(migrated_rules.season_end_period_id, week.pk)
            self.assertEqual(migrated_rules.points_per_correct_pick, 2)

            self.assertEqual(LeagueGameNew.objects.get(pk=lg.pk).pool_id, default_pool.pk)
            self.assertEqual(PickNew.objects.get(pk=pick.pk).pool_id, default_pool.pk)
            self.assertEqual(MemberPeriodNew.objects.get(pk=mw.pk).pool_id, default_pool.pk)
            self.assertEqual(MemberPeriodNew.objects.get(pk=mw.pk).period_id, week.pk)
            self.assertEqual(MemberSeasonNew.objects.get(pk=ms.pk).pool_id, default_pool.pk)
            self.assertEqual(PaymentNew.objects.get(pk=pay.pk).pool_id, default_pool.pk)
            self.assertEqual(PushNew.objects.get(pk=push.pk).pool_id, default_pool.pk)
            self.assertEqual(PushNew.objects.get(pk=push.pk).period_id, week.pk)
        finally:
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(executor.loader.graph.leaf_nodes())
