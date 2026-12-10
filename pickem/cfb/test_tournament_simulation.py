"""
End-to-end tests for the March Madness tournament simulation system:
- sim_populate_tournament (synthetic & CBBD provider paths)
- sim_advance_tournament (live preview, single-day, full-round, to-end)
- sim_cleanup_tournament (dry-run, full DB reversion, preserving production CFB/CBB data)
- Dynamic Final Four pairings & ESPN live polling guard
"""
import io
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cfb.models import (
    BracketEntry,
    BracketSlot,
    Game,
    League,
    LeagueMembership,
    Pool,
    Season,
    Sport,
    SurvivorDay,
    SurvivorEntry,
    SurvivorPick,
    Team,
)
from cfb.services.live import fetch_and_store_live_scores, fetch_single_game_score
from cfb.services.pools.bracket import (
    R64_SEED_PAIRS,
    STANDARD_REGIONS,
    build_bracket_display_context,
    get_or_create_bracket_rules,
    is_bracket_locked,
)
from cfb.services.pools.simulation import (
    SimulationError,
    advance_tournament_simulation,
    cleanup_tournament_simulation,
    get_simulation_status,
    populate_tournament_simulation,
)
from cfb.services.pools.survivor import (
    get_active_survivor_days,
    get_current_survivor_day,
    get_games_for_survivor_day,
    get_or_create_survivor_rules,
    submit_survivor_pick,
)
from cfb.services.sports.base import NormalizedGame, NormalizedLine, NormalizedTeam
from cfb.services.sports.cbbd import parse_tournament_metadata

User = get_user_model()
ET = ZoneInfo("America/New_York")


class TournamentSimulationTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.state_dir = Path(self.tmpdir.name)

        self.cfb = Sport.objects.get(slug="cfb")
        self.cbb = Sport.objects.get(slug="cbb")

        # Existing production CFB league & season that MUST remain completely untouched
        self.admin_user = User.objects.create_superuser(
            "site_owner", "owner@example.com", "pass12345"
        )
        self.cfb_season = Season.objects.create(
            sport=self.cfb, year=2025, name="2025 CFB", is_active=True
        )
        self.cfb_league = League.objects.create(
            name="My Real CFB League", created_by=self.admin_user
        )
        LeagueMembership.objects.create(
            league=self.cfb_league, user=self.admin_user, role="owner"
        )
        self.cfb_pool = Pool.objects.create(
            league=self.cfb_league,
            sport=self.cfb,
            pool_type=Pool.POOL_TYPE_PICKEM,
            name="CFB Pick'em",
        )

    def test_full_synthetic_tournament_lifecycle_and_clean_revert(self):
        # 1. Populate 2025 synthetic tournament with 4 bots
        res = populate_tournament_simulation(
            year=2025,
            source="synthetic",
            bots=4,
            state_dir=self.state_dir,
        )
        season = res["season"]
        league = res["league"]
        b_pool = res["bracket_pool"]
        s_pool = res["survivor_pool"]

        self.assertEqual(res["total_days"], 10)
        self.assertEqual(res["total_games"], 63)
        self.assertEqual(res["bots_created"], 4)
        self.assertEqual(Team.objects.filter(season=season).count(), 64)
        # Only Round of 64 (32 games) is revealed before tipoff
        self.assertEqual(Game.objects.filter(season=season).count(), 32)
        self.assertEqual(BracketSlot.objects.filter(season=season).count(), 63)
        self.assertEqual(BracketEntry.objects.filter(pool=b_pool, season=season).count(), 4)
        self.assertEqual(SurvivorEntry.objects.filter(pool=s_pool, season=season).count(), 4)

        # Brackets and Survivor Day 1 are UNLOCKED before tipoff
        b_rules = get_or_create_bracket_rules(b_pool, season)
        s_rules = get_or_create_survivor_rules(s_pool, season)
        self.assertFalse(is_bracket_locked(b_rules))
        s_days = get_active_survivor_days(s_rules)
        self.assertEqual(len(s_days), 2)
        day1 = get_current_survivor_day(s_days)
        self.assertEqual(day1, s_days[0])

        # Site owner can make a real Survivor pick on Day 1 before tipoff
        owner_entry = SurvivorEntry.objects.create(
            pool=s_pool, league=league, season=season, user=self.admin_user
        )
        day1_games = get_games_for_survivor_day(day1)
        self.assertEqual(len(day1_games), 16)
        submit_survivor_pick(owner_entry, day1, day1_games[0], day1_games[0].home_team)

        # Dynamic Final Four region pairings match synthetic blueprint (East vs Midwest, South vs West)
        ctx = build_bracket_display_context(season, rules=b_rules)
        self.assertEqual(ctx["ff1_top_region"], "East")
        self.assertEqual(ctx["ff1_bottom_region"], "Midwest")
        self.assertEqual(ctx["ff2_top_region"], "South")
        self.assertEqual(ctx["ff2_bottom_region"], "West")

        # 2. Preview Day 1 LIVE (--live): locks bracket & populates in-progress scores on /live/
        live_reports = advance_tournament_simulation(year=2025, live=True, state_dir=self.state_dir)
        self.assertEqual(live_reports[0]["action"], "live")
        self.assertEqual(live_reports[0]["games_updated"], 16)
        self.assertTrue(is_bracket_locked(b_rules))

        self.client.force_login(self.admin_user)
        live_resp = self.client.get(reverse("live"), {"league_id": league.pk, "pool_id": b_pool.pk})
        self.assertEqual(live_resp.status_code, 200)
        live_statuses = [r["status"] for r in live_resp.context["games_rows"]]
        self.assertEqual(live_statuses.count("live"), 16)

        # 3. Finalize Day 1 (R64 Day 1)
        day1_reports = advance_tournament_simulation(year=2025, steps=1, state_dir=self.state_dir)
        self.assertEqual(day1_reports[0]["games_finalized"], 16)
        self.assertIsNone(day1_reports[0]["revealed_round"])  # Day 2 of R64 still pending
        self.assertEqual(Game.objects.filter(season=season, is_final=True).count(), 16)
        # Owner's Day 1 SurvivorPick still points to intact SurvivorDay
        owner_pick = SurvivorPick.objects.get(entry=owner_entry)
        self.assertIsNotNone(owner_pick.is_correct)
        # Current open Survivor slate is now R64 Day 2
        s_days_after_d1 = get_active_survivor_days(s_rules)
        self.assertEqual(get_current_survivor_day(s_days_after_d1), s_days_after_d1[1])

        # 4. Finish rest of Round of 64 (--round) -> reveals Round of 32 (16 new games = 48 total)
        r64_end = advance_tournament_simulation(year=2025, whole_round=True, state_dir=self.state_dir)
        self.assertEqual(len(r64_end), 1)
        self.assertEqual(r64_end[0]["revealed_round"], "Round of 32")
        self.assertEqual(Game.objects.filter(season=season).count(), 48)
        self.assertEqual(Game.objects.filter(season=season, is_final=True).count(), 32)
        self.assertEqual(len(get_active_survivor_days(s_rules)), 4)

        # 5. Simulate all remaining rounds through Championship (--to-end)
        end_reports = advance_tournament_simulation(year=2025, to_end=True, state_dir=self.state_dir)
        self.assertTrue(end_reports[-1]["is_complete"])
        self.assertEqual(Game.objects.filter(season=season).count(), 63)
        self.assertEqual(Game.objects.filter(season=season, is_final=True).count(), 63)

        # Every single one of the 63 BracketSlots has a real winner, including CHAMP
        self.assertEqual(BracketSlot.objects.filter(season=season, winner__isnull=False).count(), 63)
        champ_slot = BracketSlot.objects.get(season=season, slot_code="CHAMP")
        self.assertIsNotNone(champ_slot.winner)

        # Standings views render cleanly
        b_stand = self.client.get(reverse("standings"), {"league_id": league.pk, "pool_id": b_pool.pk})
        s_stand = self.client.get(reverse("standings"), {"league_id": league.pk, "pool_id": s_pool.pk})
        self.assertEqual(b_stand.status_code, 200)
        self.assertEqual(s_stand.status_code, 200)

        # Advancing past Championship raises SimulationError
        with self.assertRaises(SimulationError):
            advance_tournament_simulation(year=2025, state_dir=self.state_dir)

        # 6. Dry-run cleanup modifies nothing
        dry = cleanup_tournament_simulation(year=2025, dry_run=True, state_dir=self.state_dir)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["seasons_deleted"], 1)
        self.assertTrue(Season.objects.filter(pk=season.pk).exists())

        # 7. Real cleanup reverts everything cleanly while preserving real CFB league/season/user
        cleaned = cleanup_tournament_simulation(year=2025, state_dir=self.state_dir)
        self.assertEqual(cleaned["pools_deleted"], 2)
        self.assertEqual(cleaned["leagues_deleted"], 1)
        self.assertEqual(cleaned["bots_deleted"], 4)
        self.assertEqual(cleaned["seasons_deleted"], 1)

        self.assertFalse(Season.objects.filter(pk=season.pk).exists())
        self.assertFalse(League.objects.filter(pk=league.pk).exists())
        self.assertFalse(Pool.objects.filter(pk__in=[b_pool.pk, s_pool.pk]).exists())
        self.assertFalse(User.objects.filter(username__startswith="sim_bot_").exists())

        # Production CFB data and site owner remain 100% untouched
        self.assertTrue(Season.objects.filter(pk=self.cfb_season.pk, is_active=True).exists())
        self.assertTrue(League.objects.filter(pk=self.cfb_league.pk).exists())
        self.assertTrue(Pool.objects.filter(pk=self.cfb_pool.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.admin_user.pk).exists())

    def test_cbbd_provider_source_detects_rotated_final_four_and_restores_prior_cbb_season(self):
        # Pre-existing active CBB season that must be restored after cleanup
        prior_cbb = Season.objects.create(
            sport=self.cbb, year=2024, name="2024 CBB", is_active=True
        )

        # Build a realistic mock CBBD provider returning a 63-game historical tournament
        # with rotated Final Four pairings: East vs South and West vs Midwest
        class MockCBBDProvider:
            def fetch_teams(self, year):
                teams = []
                idx = 1
                for reg, prefix in STANDARD_REGIONS:
                    for seed in range(1, 17):
                        teams.append(
                            NormalizedTeam(
                                name=f"{reg} Seed {seed}",
                                external_id=str(idx),
                                abbreviation=f"{prefix}{seed}",
                                conference="MockConf",
                                classification="d1",
                            )
                        )
                        idx += 1
                return teams

            def fetch_games(self, year, season_type="postseason", tournament="NCAA"):
                games = []
                gid = 1000
                r64_winners = {}
                for r_idx, (reg, prefix) in enumerate(STANDARD_REGIONS):
                    day_dt = datetime(year, 3, 20 if r_idx < 2 else 21, 13, 0, tzinfo=ET)
                    for pod_idx, (s1, s2) in enumerate(R64_SEED_PAIRS, start=1):
                        gid += 1
                        t1 = f"{reg} Seed {s1}"
                        t2 = f"{reg} Seed {s2}"
                        games.append(
                            NormalizedGame(
                                home_team_name=t1,
                                away_team_name=t2,
                                kickoff=day_dt + timedelta(minutes=pod_idx * 15),
                                provider_id=str(gid),
                                external_id=str(gid),
                                season_type="postseason",
                                home_score=78,
                                away_score=64,
                                is_final=True,
                                home_seed=s1,
                                away_seed=s2,
                                tournament="NCAA",
                                tournament_round="Round of 64",
                                tournament_region=reg,
                            )
                        )
                        r64_winners[(reg, pod_idx)] = (t1, s1)

                r32_winners = {}
                for r_idx, (reg, _) in enumerate(STANDARD_REGIONS):
                    day_dt = datetime(year, 3, 22 if r_idx < 2 else 23, 14, 0, tzinfo=ET)
                    for idx in range(1, 5):
                        gid += 1
                        t1, s1 = r64_winners[(reg, 2 * idx - 1)]
                        t2, s2 = r64_winners[(reg, 2 * idx)]
                        games.append(
                            NormalizedGame(
                                home_team_name=t1,
                                away_team_name=t2,
                                kickoff=day_dt + timedelta(minutes=idx * 20),
                                provider_id=str(gid),
                                external_id=str(gid),
                                season_type="postseason",
                                home_score=75,
                                away_score=68,
                                is_final=True,
                                home_seed=s1,
                                away_seed=s2,
                                tournament="NCAA",
                                tournament_round="Round of 32",
                                tournament_region=reg,
                            )
                        )
                        r32_winners[(reg, idx)] = (t1, s1)

                s16_winners = {}
                for r_idx, (reg, _) in enumerate(STANDARD_REGIONS):
                    day_dt = datetime(year, 3, 27 if r_idx < 2 else 28, 19, 0, tzinfo=ET)
                    for idx in range(1, 3):
                        gid += 1
                        t1, s1 = r32_winners[(reg, 2 * idx - 1)]
                        t2, s2 = r32_winners[(reg, 2 * idx)]
                        games.append(
                            NormalizedGame(
                                home_team_name=t1,
                                away_team_name=t2,
                                kickoff=day_dt + timedelta(minutes=idx * 30),
                                provider_id=str(gid),
                                external_id=str(gid),
                                season_type="postseason",
                                home_score=72,
                                away_score=66,
                                is_final=True,
                                home_seed=s1,
                                away_seed=s2,
                                tournament="NCAA",
                                tournament_round="Sweet 16",
                                tournament_region=reg,
                            )
                        )
                        s16_winners[(reg, idx)] = (t1, s1)

                e8_winners = {}
                for r_idx, (reg, _) in enumerate(STANDARD_REGIONS):
                    day_dt = datetime(year, 3, 29 if r_idx < 2 else 30, 18, 0, tzinfo=ET)
                    gid += 1
                    t1, s1 = s16_winners[(reg, 1)]
                    t2, s2 = s16_winners[(reg, 2)]
                    games.append(
                        NormalizedGame(
                            home_team_name=t1,
                            away_team_name=t2,
                            kickoff=day_dt,
                            provider_id=str(gid),
                            external_id=str(gid),
                            season_type="postseason",
                            home_score=74,
                            away_score=70,
                            is_final=True,
                            home_seed=s1,
                            away_seed=s2,
                            tournament="NCAA",
                            tournament_round="Elite 8",
                            tournament_region=reg,
                        )
                    )
                    e8_winners[reg] = (t1, s1)

                # Rotated Final Four: East vs South, West vs Midwest
                ff_dt = datetime(year, 4, 5, 18, 0, tzinfo=ET)
                ff_winners = []
                for idx, (ra, rb) in enumerate([("East", "South"), ("West", "Midwest")]):
                    gid += 1
                    t1, s1 = e8_winners[ra]
                    t2, s2 = e8_winners[rb]
                    games.append(
                        NormalizedGame(
                            home_team_name=t1,
                            away_team_name=t2,
                            kickoff=ff_dt + timedelta(hours=idx * 2),
                            provider_id=str(gid),
                            external_id=str(gid),
                            season_type="postseason",
                            home_score=79,
                            away_score=71,
                            is_final=True,
                            home_seed=s1,
                            away_seed=s2,
                            tournament="NCAA",
                            tournament_round="Final Four",
                            tournament_region="",
                        )
                    )
                    ff_winners.append((t1, s1))

                gid += 1
                games.append(
                    NormalizedGame(
                        home_team_name=ff_winners[0][0],
                        away_team_name=ff_winners[1][0],
                        kickoff=datetime(year, 4, 7, 21, 0, tzinfo=ET),
                        provider_id=str(gid),
                        external_id=str(gid),
                        season_type="postseason",
                        home_score=82,
                        away_score=76,
                        is_final=True,
                        home_seed=ff_winners[0][1],
                        away_seed=ff_winners[1][1],
                        tournament="NCAA",
                        tournament_round="Championship",
                        tournament_region="",
                    )
                )
                return games

            def fetch_lines(self, year, period=None, season_type="postseason"):
                return [
                    NormalizedLine(
                        home_team_name="East Seed 1",
                        away_team_name="East Seed 16",
                        home_spread=Decimal("-24.5"),
                        away_spread=Decimal("24.5"),
                        home_spread_open=Decimal("-24.5"),
                        away_spread_open=Decimal("24.5"),
                        provider="Consensus",
                        provider_game_id="1001",
                    )
                ]

        res = populate_tournament_simulation(
            year=2025,
            source="cbbd",
            league_id=self.cfb_league.pk,
            bots=2,
            state_dir=self.state_dir,
            provider=MockCBBDProvider(),
        )
        self.assertEqual(res["ff_pairings"]["FF-1"], ["East", "South"])
        self.assertEqual(res["ff_pairings"]["FF-2"], ["West", "Midwest"])

        # Prior 2024 CBB season deactivated while 2025 sim is active
        prior_cbb.refresh_from_db()
        self.assertFalse(prior_cbb.is_active)

        # Spread from MockCBBDProvider applied to R64 game 1001
        g1 = Game.objects.get(season=res["season"], provider_id="sim-2025-1001")
        self.assertEqual(g1.opening_home_spread, Decimal("-24.5"))

        # Play all the way through Championship
        reports = advance_tournament_simulation(year=2025, to_end=True, state_dir=self.state_dir)
        self.assertTrue(reports[-1]["is_complete"])
        champ_slot = BracketSlot.objects.get(season=res["season"], slot_code="CHAMP")
        self.assertEqual(champ_slot.winner.name, "East Seed 1")

        # Cleanup removes ONLY the simulation pools (keeping cfb_league!) and restores prior_cbb
        cleanup = cleanup_tournament_simulation(year=2025, state_dir=self.state_dir)
        self.assertEqual(cleanup["leagues_deleted"], 0)
        self.assertEqual(cleanup["pools_deleted"], 2)
        self.assertTrue(League.objects.filter(pk=self.cfb_league.pk).exists())
        prior_cbb.refresh_from_db()
        self.assertTrue(prior_cbb.is_active)

    def test_management_commands_and_live_polling_guard(self):
        out = io.StringIO()
        with patch("cfb.services.pools.simulation.get_simulation_dir", return_value=self.state_dir):
            call_command(
                "sim_populate_tournament",
                "--year", "2025",
                "--source", "synthetic",
                "--bots", "2",
                stdout=out,
            )
            self.assertIn("simulation ready", out.getvalue())

            # Put Day 1 LIVE and verify ESPN live polling skips all simulated games
            call_command("sim_advance_tournament", "--live", stdout=out)
            with patch("cfb.services.live._fetch_scoreboard") as mock_espn:
                self.assertEqual(fetch_and_store_live_scores(sport="cbb"), 0)
                sim_game = Game.objects.filter(season__sport=self.cbb, season__year=2025).first()
                self.assertFalse(fetch_single_game_score(sim_game))
                mock_espn.assert_not_called()

            call_command("sim_advance_tournament", "--status", stdout=out)
            self.assertIn("LIVE IN PROGRESS", out.getvalue())

            call_command("sim_advance_tournament", stdout=out)
            self.assertIn("Finalized Day 1", out.getvalue())

            status = get_simulation_status(year=2025, state_dir=self.state_dir)
            self.assertEqual(status["completed_days"], 1)

            call_command("sim_cleanup_tournament", "--all", stdout=out)
            self.assertIn("Cleaned up March Madness 2025 simulation", out.getvalue())
            self.assertFalse(Season.objects.filter(sport=self.cbb, year=2025).exists())

    def test_cbbd_parse_tournament_metadata_edge_cases(self):
        # Should NOT falsely match round 7 Championship from tournament title alone
        r_num, r_name, region = parse_tournament_metadata(
            "NCAA", "NCAA Men's Basketball Championship - East Region"
        )
        self.assertIsNone(r_num)
        self.assertEqual(r_name, "")
        self.assertEqual(region, "East")

        # National Championship still parses cleanly
        r_num, r_name, region = parse_tournament_metadata(
            "NCAA", "NCAA Men's Basketball Championship - National Championship"
        )
        self.assertEqual((r_num, r_name, region), (7, "Championship", ""))

        # Regional / hyphenated region formats parse cleanly
        r_num, r_name, region = parse_tournament_metadata(
            "NCAA", "NCAA Men's Basketball Championship - Midwest - Sweet 16"
        )
        self.assertEqual((r_num, r_name, region), (4, "Sweet 16", "Midwest"))

    def test_default_completed_tournament_year_uses_cbbd_end_year(self):
        from cfb.services.pools.simulation import default_completed_tournament_year

        # Before mid-April (tournament not yet finished) -> prior year's CBBD season
        self.assertEqual(default_completed_tournament_year(datetime(2026, 3, 15, 12, 0, tzinfo=ET)), 2025)
        self.assertEqual(default_completed_tournament_year(datetime(2027, 2, 10, 12, 0, tzinfo=ET)), 2026)
        # On/after April 15 (that spring's tournament is complete) -> current calendar year
        self.assertEqual(default_completed_tournament_year(datetime(2026, 4, 20, 12, 0, tzinfo=ET)), 2026)
        self.assertEqual(default_completed_tournament_year(datetime(2026, 12, 10, 12, 0, tzinfo=ET)), 2026)
