"""
Comprehensive tests for March Madness Bracket Challenge and March Madness Daily Survivor pools.
"""
import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cfb.models import (
    BracketEntry,
    BracketPick,
    BracketRules,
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
    SurvivorRules,
    Team,
)
from cfb.services.pools.bracket import (
    BracketValidationError,
    build_or_sync_bracket_for_season,
    ensure_bracket_tree,
    grade_and_rank_bracket_pool,
    save_bracket_picks,
)
from cfb.services.pools.survivor import (
    SurvivorValidationError,
    build_or_sync_survivor_days,
    grade_and_rank_survivor_pool,
    is_day_covered_by_elite_8_combo,
    remove_survivor_pick,
    submit_survivor_pick,
)

User = get_user_model()
ET = ZoneInfo("America/New_York")


class BracketChallengeEngineTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.cbb = Sport.objects.get(slug="cbb")
        self.season = Season.objects.create(sport=self.cbb, year=2026, name="2026 CBB", is_active=True)
        self.owner = User.objects.create_user("b_owner", "bo@example.com", "pass12345")
        self.p2 = User.objects.create_user("b_player2", "bp2@example.com", "pass12345")
        self.league = League.objects.create(name="Madness Crew", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")
        LeagueMembership.objects.create(league=self.league, user=self.p2, role="member")

        self.pool = Pool.objects.create(
            league=self.league,
            sport=self.cbb,
            pool_type=Pool.POOL_TYPE_BRACKET,
            name="March Madness Bracket",
        )
        self.rules = BracketRules.objects.create(
            pool=self.pool,
            league=self.league,
            season=self.season,
            points_round_64=1,
            points_round_32=2,
            points_sweet_16=4,
            points_elite_8=8,
            points_final_four=16,
            points_championship=32,
            max_entries_per_user=2,
        )

        # Create sample East Region teams for pods 1 (1v16), 2 (8v9), 3 (5v12)
        self.duke = Team.objects.create(season=self.season, name="Duke", abbreviation="DUKE")
        self.vermont = Team.objects.create(season=self.season, name="Vermont", abbreviation="UVM")
        self.miss_st = Team.objects.create(season=self.season, name="Mississippi State", abbreviation="MSST")
        self.baylor = Team.objects.create(season=self.season, name="Baylor", abbreviation="BAY")
        self.clemson = Team.objects.create(season=self.season, name="Clemson", abbreviation="CLEM")
        self.mcneese = Team.objects.create(season=self.season, name="McNeese", abbreviation="MCN")

        self.tipoff_future = timezone.now() + timedelta(days=2)
        self.g_1_16 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            home_team=self.duke,
            away_team=self.vermont,
            home_seed=1,
            away_seed=16,
            kickoff=self.tipoff_future,
            current_home_spread=Decimal("-18.0"),
            current_away_spread=Decimal("18.0"),
        )
        self.g_8_9 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            home_team=self.miss_st,
            away_team=self.baylor,
            home_seed=8,
            away_seed=9,
            kickoff=self.tipoff_future + timedelta(hours=2),
            current_home_spread=Decimal("-2.5"),
            current_away_spread=Decimal("2.5"),
        )
        self.g_5_12 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            home_team=self.clemson,
            away_team=self.mcneese,
            home_seed=5,
            away_seed=12,
            kickoff=self.tipoff_future + timedelta(hours=3),
            # Intentionally no spread to test ATS straight-up fallback
        )
        # First Four game should be excluded from the 63-slot tree
        ff_a = Team.objects.create(season=self.season, name="PlayIn A")
        ff_b = Team.objects.create(season=self.season, name="PlayIn B")
        Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="First Four",
            tournament_region="East",
            home_team=ff_a,
            away_team=ff_b,
            home_seed=16,
            away_seed=16,
            kickoff=self.tipoff_future - timedelta(days=1),
        )

    def test_63_slot_tree_sync_and_winner_propagation(self):
        stats = build_or_sync_bracket_for_season(self.season)
        self.assertEqual(stats["slots"], 63)
        self.assertEqual(stats["games_linked"], 3)

        pod1 = BracketSlot.objects.get(season=self.season, slot_code="E-R64-1")
        self.assertEqual(pod1.top_team, self.duke)
        self.assertEqual(pod1.bottom_team, self.vermont)
        self.assertEqual(pod1.top_seed, 1)
        self.assertEqual(pod1.bottom_seed, 16)
        self.assertEqual(pod1.locked_top_spread, Decimal("-18.0"))
        self.assertEqual(pod1.next_slot.slot_code, "E-R32-1")

        # Mark Duke vs Vermont final -> should auto-advance Duke into E-R32-1 top via signal!
        self.g_1_16.home_score = 88
        self.g_1_16.away_score = 62
        self.g_1_16.is_final = True
        self.g_1_16.save()

        r32_1 = BracketSlot.objects.get(season=self.season, slot_code="E-R32-1")
        self.assertEqual(r32_1.top_team, self.duke)
        self.assertEqual(r32_1.top_seed, 1)

    def test_straight_up_upset_bonuses_max_possible_and_tiebreaker(self):
        build_or_sync_bracket_for_season(self.season)

        self.rules.upset_bonus_mode = BracketRules.UPSET_SEED_DIFF
        self.rules.upset_seed_multiplier = 1
        self.rules.save()

        e1 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.owner, entry_number=1)
        e2 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.p2, entry_number=1)

        # Owner picks #1 Duke, #8 Miss St, #12 McNeese (upset!), and Duke over Miss St in R32
        save_bracket_picks(
            e1,
            {
                "E-R64-1": self.duke.id,
                "E-R64-2": self.miss_st.id,
                "E-R64-3": self.mcneese.id,
                "E-R32-1": self.duke.id,
            },
            championship_total_points_guess=145,
        )
        # Player 2 picks #1 Duke, #9 Baylor (upset), #5 Clemson, and Baylor in R32
        save_bracket_picks(
            e2,
            {
                "E-R64-1": self.duke.id,
                "E-R64-2": self.baylor.id,
                "E-R64-3": self.clemson.id,
                "E-R32-1": self.baylor.id,
            },
            championship_total_points_guess=150,
        )

        # Finish R64 games: Duke wins, Miss St wins, #12 McNeese upsets #5 Clemson!
        self.g_1_16.home_score, self.g_1_16.away_score, self.g_1_16.is_final = 82, 60, True
        self.g_1_16.save()
        self.g_8_9.home_score, self.g_8_9.away_score, self.g_8_9.is_final = 74, 70, True
        self.g_8_9.save()
        self.g_5_12.home_score, self.g_5_12.away_score, self.g_5_12.is_final = 65, 69, True
        self.g_5_12.save()

        e1.refresh_from_db()
        e2.refresh_from_db()

        # Owner: Duke (1) + Miss St (1) + McNeese (1 + (12-5)=7 upset) = 10 pts; Duke still alive for R32 (+2) -> max=12
        self.assertEqual(e1.base_points, 3)
        self.assertEqual(e1.upset_bonus_points, 7)
        self.assertEqual(e1.points, 10)
        self.assertEqual(e1.max_possible_points, 12)
        self.assertEqual(e1.rank, 1)

        # Player 2: Duke (1) only; Baylor lost so R32 Baylor pick is eliminated -> max=1
        self.assertEqual(e2.points, 1)
        self.assertEqual(e2.max_possible_points, 1)
        self.assertTrue(BracketPick.objects.get(entry=e2, slot__slot_code="E-R32-1").is_eliminated)
        self.assertEqual(e2.rank, 2)

        # Switch to Flat Upset Bonus (+5) and re-grade
        self.rules.upset_bonus_mode = BracketRules.UPSET_FLAT
        self.rules.upset_bonus_points = 5
        self.rules.save()
        grade_and_rank_bracket_pool(self.pool, self.season)
        e1.refresh_from_db()
        self.assertEqual(e1.upset_bonus_points, 5)
        self.assertEqual(e1.points, 8)

    def test_ats_mode_with_force_hooks_and_straight_up_fallback(self):
        build_or_sync_bracket_for_season(self.season)
        self.rules.against_the_spread_enabled = True
        self.rules.force_hooks = True
        self.rules.save()

        e1 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.owner, entry_number=1)
        e2 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.p2, entry_number=1)

        # g_1_16 spread is -18.0 -> with force_hooks becomes -18.5!
        # Owner picks Duke (-18.5) + McNeese (no spread -> straight-up fallback)
        save_bracket_picks(e1, {"E-R64-1": self.duke.id, "E-R64-3": self.mcneese.id})
        # Player 2 picks Vermont (+18.5) + Clemson (no spread)
        save_bracket_picks(e2, {"E-R64-1": self.vermont.id, "E-R64-3": self.clemson.id})

        # Duke wins by EXACTLY 18 (80-62): with force_hooks (-18.5), Vermont covers ATS!
        self.g_1_16.home_score, self.g_1_16.away_score, self.g_1_16.is_final = 80, 62, True
        self.g_1_16.save()
        # McNeese wins straight up (no spread posted -> fallback to straight-up winner)
        self.g_5_12.home_score, self.g_5_12.away_score, self.g_5_12.is_final = 60, 65, True
        self.g_5_12.save()

        e1.refresh_from_db()
        e2.refresh_from_db()
        # Owner misses Duke ATS (-18.5), hits McNeese straight-up fallback -> 1 pt
        self.assertEqual(e1.points, 1)
        # Player 2 hits Vermont ATS (+18.5), misses Clemson -> 1 pt
        self.assertEqual(e2.points, 1)
        self.assertFalse(BracketPick.objects.get(entry=e1, slot__slot_code="E-R64-1").is_correct)
        self.assertTrue(BracketPick.objects.get(entry=e2, slot__slot_code="E-R64-1").is_correct)

    def test_championship_tiebreaker_breaks_tie(self):
        build_or_sync_bracket_for_season(self.season)
        champ_slot = BracketSlot.objects.get(season=self.season, slot_code="CHAMP")
        champ_game = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Championship",
            home_team=self.duke,
            away_team=self.clemson,
            home_seed=1,
            away_seed=5,
            kickoff=self.tipoff_future + timedelta(days=14),
            bracket_slot="CHAMP",
        )
        champ_slot.top_team = self.duke
        champ_slot.bottom_team = self.clemson
        champ_slot.game = champ_game
        champ_slot.save()

        e1 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.owner, entry_number=1)
        e2 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.p2, entry_number=1)

        save_bracket_picks(e1, {"E-R64-1": self.duke.id}, championship_total_points_guess=140)
        save_bracket_picks(e2, {"E-R64-1": self.duke.id}, championship_total_points_guess=151)

        # Actual championship total = 78 + 72 = 150 -> e2 (diff 1) beats e1 (diff 10)
        champ_game.home_score, champ_game.away_score, champ_game.is_final = 78, 72, True
        champ_game.save()

        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual(e2.tiebreak_diff, 1)
        self.assertEqual(e1.tiebreak_diff, 10)
        self.assertEqual(e2.rank, 1)
        self.assertEqual(e1.rank, 2)

    def test_lock_and_tree_consistency_validation(self):
        build_or_sync_bracket_for_season(self.season)
        e1 = BracketEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.owner, entry_number=1)

        # Cannot pick Vermont in E-R32-1 if you picked Duke to win E-R64-1
        with self.assertRaises(BracketValidationError):
            save_bracket_picks(e1, {"E-R64-1": self.duke.id, "E-R32-1": self.vermont.id})

        # Lock via manual lock_at in the past
        self.rules.lock_at = timezone.now() - timedelta(minutes=5)
        self.rules.save()
        with self.assertRaises(BracketValidationError):
            save_bracket_picks(e1, {"E-R64-1": self.duke.id})


class MarchMadnessSurvivorEngineTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.cbb = Sport.objects.get(slug="cbb")
        self.season = Season.objects.create(sport=self.cbb, year=2026, name="2026 CBB", is_active=True)
        self.owner = User.objects.create_user("s_owner", "so@example.com", "pass12345")
        self.p2 = User.objects.create_user("s_player2", "sp2@example.com", "pass12345")
        self.league = League.objects.create(name="Survivor Crew", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")
        LeagueMembership.objects.create(league=self.league, user=self.p2, role="member")

        self.pool = Pool.objects.create(
            league=self.league,
            sport=self.cbb,
            pool_type=Pool.POOL_TYPE_SURVIVOR,
            name="March Madness Survivor",
        )
        self.rules = SurvivorRules.objects.create(
            pool=self.pool,
            league=self.league,
            season=self.season,
            strikes_allowed=1,
            picks_per_day=1,
            allow_elite_8_same_day_combo=True,
            prevent_team_reuse=True,
        )

        # Teams
        self.duke = Team.objects.create(season=self.season, name="Duke", abbreviation="DUKE")
        self.vermont = Team.objects.create(season=self.season, name="Vermont", abbreviation="UVM")
        self.kansas = Team.objects.create(season=self.season, name="Kansas", abbreviation="KU")
        self.akron = Team.objects.create(season=self.season, name="Akron", abbreviation="AKR")
        self.houston = Team.objects.create(season=self.season, name="Houston", abbreviation="HOU")
        self.gonzaga = Team.objects.create(season=self.season, name="Gonzaga", abbreviation="GONZ")
        self.uconn = Team.objects.create(season=self.season, name="UConn", abbreviation="CONN")
        self.purdue = Team.objects.create(season=self.season, name="Purdue", abbreviation="PUR")

        # Tournament days: R64 Day 1 (future+2d), Elite 8 Day 1 (future+10d), Elite 8 Day 2 (future+11d)
        base = timezone.localtime(timezone.now() + timedelta(days=2), ET).replace(hour=14, minute=0, second=0, microsecond=0)
        self.r64_g1 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Round of 64",
            home_team=self.duke,
            away_team=self.vermont,
            home_seed=1,
            away_seed=16,
            kickoff=base,
        )
        self.e8_d1_g1 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Elite 8",
            home_team=self.kansas,
            away_team=self.akron,
            home_seed=2,
            away_seed=10,
            kickoff=base + timedelta(days=8),
        )
        self.e8_d1_g2 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Elite 8",
            home_team=self.houston,
            away_team=self.gonzaga,
            home_seed=1,
            away_seed=4,
            kickoff=base + timedelta(days=8, hours=3),
        )
        self.e8_d2_g1 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Elite 8",
            home_team=self.uconn,
            away_team=self.purdue,
            home_seed=1,
            away_seed=2,
            kickoff=base + timedelta(days=9),
        )

        build_or_sync_survivor_days(self.season)
        self.day_r64 = SurvivorDay.objects.get(season=self.season, tournament_round="Round of 64")
        self.day_e8_1 = SurvivorDay.objects.get(season=self.season, is_elite_8_day_1=True)
        self.day_e8_2 = SurvivorDay.objects.get(season=self.season, is_elite_8_day_2=True)

        self.e1 = SurvivorEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.owner, entry_number=1)
        self.e2 = SurvivorEntry.objects.create(pool=self.pool, league=self.league, season=self.season, user=self.p2, entry_number=1)

    def test_elite_8_same_day_two_team_combo_covers_both_days(self):
        # Day 1 (R64): Owner picks Duke and wins
        submit_survivor_pick(self.e1, self.day_r64, self.r64_g1, self.duke)
        self.r64_g1.home_score, self.r64_g1.away_score, self.r64_g1.is_final = 85, 58, True
        self.r64_g1.save()

        # Elite 8 Day 1: Owner picks Kansas (primary) + Houston (covers_next_day=True)
        submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g1, self.kansas)
        # Cannot pick the opposing team in the SAME game as the 2nd combo pick
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g1, self.akron, covers_next_day=True)

        submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g2, self.houston, covers_next_day=True)
        self.assertTrue(is_day_covered_by_elite_8_combo(self.e1, self.day_e8_2))

        # Picking on Elite 8 Day 2 is blocked because Day 2 is already covered!
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(self.e1, self.day_e8_2, self.e8_d2_g1, self.uconn)

        # Both Elite 8 Day 1 combo picks win!
        self.e8_d1_g1.home_score, self.e8_d1_g1.away_score, self.e8_d1_g1.is_final = 76, 68, True
        self.e8_d1_g1.save()
        self.e8_d1_g2.home_score, self.e8_d1_g2.away_score, self.e8_d1_g2.is_final = 80, 72, True
        self.e8_d1_g2.save()

        # Even after Elite 8 Day 2 tips off with NO Day 2 pick, owner survives BOTH Elite 8 days (3 total)!
        after_e8_d2 = self.e8_d2_g1.kickoff + timedelta(hours=3)
        grade_and_rank_survivor_pool(self.pool, self.season, now=after_e8_d2)
        self.e1.refresh_from_db()
        self.assertTrue(self.e1.is_alive)
        self.assertEqual(self.e1.strikes, 0)
        self.assertEqual(self.e1.days_survived, 3)

    def test_elite_8_combo_losing_one_game_eliminates_entry(self):
        submit_survivor_pick(self.e1, self.day_r64, self.r64_g1, self.duke)
        self.r64_g1.home_score, self.r64_g1.away_score, self.r64_g1.is_final = 85, 58, True
        self.r64_g1.save()

        submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g1, self.kansas)
        submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g2, self.houston, covers_next_day=True)

        # Kansas wins, Houston loses -> 1 strike -> eliminated!
        self.e8_d1_g1.home_score, self.e8_d1_g1.away_score, self.e8_d1_g1.is_final = 76, 68, True
        self.e8_d1_g1.save()
        self.e8_d1_g2.home_score, self.e8_d1_g2.away_score, self.e8_d1_g2.is_final = 64, 70, True
        self.e8_d1_g2.save()

        self.e1.refresh_from_db()
        self.assertFalse(self.e1.is_alive)
        self.assertEqual(self.e1.strikes, 1)
        self.assertEqual(self.e1.eliminated_on_day, self.day_e8_1)

    def test_team_reuse_lockout_and_combo_rule_toggle(self):
        # Create a 2nd game featuring Duke on Elite 8 Day 1
        duke_e8 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Elite 8",
            home_team=self.duke,
            away_team=self.gonzaga,
            home_seed=1,
            away_seed=4,
            kickoff=self.e8_d1_g1.kickoff + timedelta(hours=1),
        )
        submit_survivor_pick(self.e1, self.day_r64, self.r64_g1, self.duke)
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(self.e1, self.day_e8_1, duke_e8, self.duke)

        # Disable Elite 8 combo rule -> covers_next_day should be rejected
        self.rules.allow_elite_8_same_day_combo = False
        self.rules.save()
        submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g1, self.kansas)
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(self.e1, self.day_e8_1, self.e8_d1_g2, self.houston, covers_next_day=True)

    def test_remove_pick_and_missed_day_elimination(self):
        pick = submit_survivor_pick(self.e2, self.day_r64, self.r64_g1, self.duke)
        remove_survivor_pick(self.e2, pick.id)
        self.assertEqual(self.e2.picks.count(), 0)

        # Once R64 games start with no pick -> missed-day strike eliminates e2
        grade_and_rank_survivor_pool(self.pool, self.season, now=self.r64_g1.kickoff + timedelta(minutes=10))
        self.e2.refresh_from_db()
        self.assertFalse(self.e2.is_alive)
        self.assertEqual(self.e2.strikes, 1)
        self.assertEqual(self.e2.eliminated_on_day, self.day_r64)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class PoolGamesViewsAndRoutingTests(TestCase):
    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.cbb = Sport.objects.get(slug="cbb")
        self.season = Season.objects.create(sport=self.cbb, year=2026, name="2026 CBB", is_active=True)
        self.owner = User.objects.create_user("pv_owner", "pvo@example.com", "pass12345")
        self.league = League.objects.create(name="March Madness HQ", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")
        self.client.force_login(self.owner)

        self.duke = Team.objects.create(season=self.season, name="Duke", abbreviation="DUKE")
        self.vermont = Team.objects.create(season=self.season, name="Vermont", abbreviation="UVM")
        self.g1 = Game.objects.create(
            season=self.season,
            tournament="NCAA",
            tournament_round="Round of 64",
            tournament_region="East",
            home_team=self.duke,
            away_team=self.vermont,
            home_seed=1,
            away_seed=16,
            kickoff=timezone.now() + timedelta(days=3),
        )

    def test_create_bracket_and_survivor_pools_and_route_all_tabs(self):
        # Create Bracket pool via UI endpoint (even if cfb sent, auto-aligns to cbb)
        resp = self.client.post(
            reverse("league_pool_create", args=[self.league.id]),
            {"sport": "cfb", "pool_type": "bracket", "name": "Office Bracket"},
        )
        self.assertEqual(resp.status_code, 302)
        bracket_pool = Pool.objects.get(league=self.league, name="Office Bracket")
        self.assertEqual(bracket_pool.sport, self.cbb)
        self.assertTrue(BracketRules.objects.filter(pool=bracket_pool, season=self.season).exists())

        # Create Survivor pool
        resp = self.client.post(
            reverse("league_pool_create", args=[self.league.id]),
            {"sport": "cbb", "pool_type": "survivor", "name": "Office Survivor"},
        )
        self.assertEqual(resp.status_code, 302)
        survivor_pool = Pool.objects.get(league=self.league, name="Office Survivor")
        self.assertTrue(SurvivorRules.objects.filter(pool=survivor_pool, season=self.season).exists())

        # Bracket routes: home, picks, live, standings, settings
        for route in ("home", "picks", "live", "standings", "settings"):
            r = self.client.get(reverse(route), {"league_id": self.league.id, "pool_id": bracket_pool.id})
            self.assertEqual(r.status_code, 200, f"Bracket {route} failed")

        # Sync bracket tree & save bracket via JSON endpoint
        self.assertEqual(self.client.post(reverse("bracket_sync_tree", args=[bracket_pool.id])).status_code, 302)
        entry = BracketEntry.objects.get(pool=bracket_pool, user=self.owner)
        save_resp = self.client.post(
            reverse("bracket_save", args=[bracket_pool.id]),
            data=json.dumps({
                "entry_id": entry.id,
                "picks": {"E-R64-1": self.duke.id},
                "championship_total_points_guess": 144,
            }),
            content_type="application/json",
        )
        self.assertEqual(save_resp.status_code, 200)
        self.assertTrue(save_resp.json()["ok"])
        self.assertEqual(save_resp.json()["picks_count"], 1)

        # Save Bracket Rules (enable ATS + seed diff upset bonus + 3 entries)
        rules_resp = self.client.post(
            reverse("bracket_save_rules", args=[bracket_pool.id]),
            {
                "points_round_64": "2",
                "points_round_32": "4",
                "points_sweet_16": "8",
                "points_elite_8": "16",
                "points_final_four": "32",
                "points_championship": "64",
                "against_the_spread_enabled": "on",
                "force_hooks": "on",
                "upset_bonus_mode": "seed_diff",
                "upset_seed_multiplier": "2",
                "tiebreaker_enabled": "on",
                "max_entries_per_user": "3",
                "entry_fee": "25.00",
                "payout_place_1": "70",
                "payout_place_2": "30",
            },
        )
        self.assertEqual(rules_resp.status_code, 302)
        rules = BracketRules.objects.get(pool=bracket_pool, season=self.season)
        self.assertEqual(rules.points_championship, 64)
        self.assertTrue(rules.against_the_spread_enabled)
        self.assertEqual(rules.upset_bonus_mode, BracketRules.UPSET_SEED_DIFF)
        self.assertEqual(rules.max_entries_per_user, 3)

        # Survivor routes: home, picks, live, standings, settings
        for route in ("home", "picks", "live", "standings", "settings"):
            r = self.client.get(reverse(route), {"league_id": self.league.id, "pool_id": survivor_pool.id})
            self.assertEqual(r.status_code, 200, f"Survivor {route} failed")

        # Submit a survivor pick through the view
        s_entry = SurvivorEntry.objects.get(pool=survivor_pool, user=self.owner)
        s_day = SurvivorDay.objects.get(season=self.season)
        pick_resp = self.client.post(
            reverse("survivor_pick_submit", args=[survivor_pool.id]),
            {
                "entry_id": s_entry.id,
                "day_id": s_day.id,
                "game_id": self.g1.id,
                "team_id": self.duke.id,
            },
        )
        self.assertEqual(pick_resp.status_code, 302)
        self.assertTrue(SurvivorPick.objects.filter(entry=s_entry, picked_team=self.duke).exists())

        # Save Survivor Rules
        s_rules_resp = self.client.post(
            reverse("survivor_save_rules", args=[survivor_pool.id]),
            {
                "max_entries_per_user": "2",
                "strikes_allowed": "2",
                "picks_per_day": "1",
                "allow_elite_8_same_day_combo": "on",
                "prevent_team_reuse": "on",
                "auto_eliminate_missed_day": "on",
                "entry_fee": "10.00",
                "payout_place_1": "100",
            },
        )
        self.assertEqual(s_rules_resp.status_code, 302)
        s_rules = SurvivorRules.objects.get(pool=survivor_pool, season=self.season)
        self.assertEqual(s_rules.strikes_allowed, 2)
        self.assertTrue(s_rules.allow_elite_8_same_day_combo)

    def test_pick_privacy_before_lock_incomplete_bracket_and_post_lock_inspection(self):
        # Add a second regular member to the league
        member = User.objects.create_user("pv_member", "pvm@example.com", "pass12345")
        LeagueMembership.objects.create(league=self.league, user=member, role="member")

        bracket_pool = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_BRACKET, name="Privacy Bracket"
        )
        survivor_pool = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="Privacy Survivor"
        )
        BracketRules.objects.create(pool=bracket_pool, league=self.league, season=self.season)
        SurvivorRules.objects.create(pool=survivor_pool, league=self.league, season=self.season)

        build_or_sync_bracket_for_season(self.season)
        build_or_sync_survivor_days(self.season)

        owner_bracket = BracketEntry.objects.create(
            pool=bracket_pool, league=self.league, season=self.season, user=self.owner, name="Owner Bracket"
        )
        member_bracket = BracketEntry.objects.create(
            pool=bracket_pool, league=self.league, season=self.season, user=member, name="Member Bracket"
        )
        champ_slot = BracketSlot.objects.get(season=self.season, slot_code="CHAMP")
        r64_slot = BracketSlot.objects.get(season=self.season, slot_code="E-R64-1")
        BracketPick.objects.create(entry=owner_bracket, slot=r64_slot, picked_team=self.duke, picked_seed=1)
        BracketPick.objects.create(entry=owner_bracket, slot=champ_slot, picked_team=self.duke, picked_seed=1)
        BracketPick.objects.create(entry=member_bracket, slot=champ_slot, picked_team=self.vermont, picked_seed=16)

        # Partial JSON save still succeeds and flags incomplete state clearly
        save_resp = self.client.post(
            reverse("bracket_save", args=[bracket_pool.id]),
            data=json.dumps({
                "entry_id": owner_bracket.id,
                "picks": {"E-R64-1": self.duke.id},
                "championship_total_points_guess": 144,
            }),
            content_type="application/json",
        )
        self.assertEqual(save_resp.status_code, 200)
        save_payload = save_resp.json()
        self.assertTrue(save_payload["ok"])
        self.assertFalse(save_payload["is_complete"])
        self.assertEqual(save_payload["remaining"], 62)
        # Re-add CHAMP pick for standings champion-visibility check
        BracketPick.objects.create(entry=owner_bracket, slot=champ_slot, picked_team=self.duke, picked_seed=1)

        # Create unlocked Survivor picks for both owner and member
        s_day = SurvivorDay.objects.get(season=self.season)
        owner_surv = SurvivorEntry.objects.create(
            pool=survivor_pool, league=self.league, season=self.season, user=self.owner, name="Owner Surv"
        )
        member_surv = SurvivorEntry.objects.create(
            pool=survivor_pool, league=self.league, season=self.season, user=member, name="Member Surv"
        )
        submit_survivor_pick(owner_surv, s_day, self.g1, self.duke)
        submit_survivor_pick(member_surv, s_day, self.g1, self.vermont)

        # BEFORE LOCK (even as league owner):
        # 1. Bracket standings hides Champion & blocks inspecting other member's bracket, flags Incomplete
        b_stand = self.client.get(reverse("standings"), {"league_id": self.league.id, "pool_id": bracket_pool.id})
        self.assertEqual(b_stand.status_code, 200)
        rows_by_id = {r["entry"].id: r for r in b_stand.context["standings_rows"]}
        self.assertIsNone(rows_by_id[owner_bracket.id]["champion_pick"])
        self.assertIsNone(rows_by_id[member_bracket.id]["champion_pick"])
        self.assertFalse(rows_by_id[member_bracket.id]["can_inspect"])
        self.assertTrue(rows_by_id[owner_bracket.id]["is_incomplete"])
        self.assertContains(b_stand, "Incomplete (2/63)")
        self.assertContains(b_stand, "Hidden")

        # 2. Attempting to view another member's bracket before lock is denied even for league owner
        peek_resp = self.client.get(
            reverse("picks"),
            {"league_id": self.league.id, "pool_id": bracket_pool.id, "entry_id": member_bracket.id},
        )
        self.assertEqual(peek_resp.status_code, 200)
        self.assertFalse(peek_resp.context["viewing_other"])
        self.assertEqual(peek_resp.context["active_entry"].id, owner_bracket.id)
        self.assertEqual(peek_resp.context["all_entries"], [])

        # 3. Survivor standings hides ALL unlocked picks (even for league owner)
        s_stand = self.client.get(reverse("standings"), {"league_id": self.league.id, "pool_id": survivor_pool.id})
        self.assertEqual(s_stand.status_code, 200)
        for row in s_stand.context["standings_rows"]:
            for cell in row["cells"]:
                for item in cell["picks"]:
                    self.assertFalse(item["visible"])

        # AFTER LOCK: move g1 kickoff into the past
        past_kickoff = timezone.now() - timedelta(hours=2)
        self.g1.kickoff = past_kickoff
        self.g1.save(update_fields=["kickoff"])
        s_day.first_tipoff = past_kickoff
        s_day.save(update_fields=["first_tipoff"])

        # 1. Bracket standings reveals Champions and allows inspecting all brackets
        b_stand_locked = self.client.get(reverse("standings"), {"league_id": self.league.id, "pool_id": bracket_pool.id})
        rows_locked = {r["entry"].id: r for r in b_stand_locked.context["standings_rows"]}
        self.assertEqual(rows_locked[owner_bracket.id]["champion_pick"], self.duke)
        self.assertEqual(rows_locked[member_bracket.id]["champion_pick"], self.vermont)
        self.assertTrue(rows_locked[member_bracket.id]["can_inspect"])
        self.assertContains(b_stand_locked, f"entry_id={member_bracket.id}")

        # 2. Any member (including regular non-admin member) can now inspect another member's locked bracket
        self.client.force_login(member)
        inspect_resp = self.client.get(
            reverse("picks"),
            {"league_id": self.league.id, "pool_id": bracket_pool.id, "entry_id": owner_bracket.id},
        )
        self.assertEqual(inspect_resp.status_code, 200)
        self.assertTrue(inspect_resp.context["viewing_other"])
        self.assertEqual(inspect_resp.context["active_entry"].id, owner_bracket.id)
        self.assertFalse(inspect_resp.context["is_editable"])
        self.assertEqual(len(inspect_resp.context["all_entries"]), 2)

        # 3. Survivor standings reveals locked picks
        s_stand_locked = self.client.get(reverse("standings"), {"league_id": self.league.id, "pool_id": survivor_pool.id})
        for row in s_stand_locked.context["standings_rows"]:
            for cell in row["cells"]:
                for item in cell["picks"]:
                    self.assertTrue(item["visible"])



class MultiSportSurvivorModesTests(TestCase):
    """Verify multi-sport Survivor supports CFB weekly periods and 3-day multi-day windows without colliding with March Madness."""

    def setUp(self):
        self.enterContext(patch("cfb.tasks.queue_team_records_update"))
        self.cfb = Sport.objects.get(slug="cfb")
        self.cbb = Sport.objects.get(slug="cbb")
        self.cfb_season = Season.objects.create(sport=self.cfb, year=2026, is_active=True)
        self.cbb_season = Season.objects.create(sport=self.cbb, year=2026, is_active=True)

        self.owner = User.objects.create_user("ms_owner", "mso@example.com", "pass12345")
        self.league = League.objects.create(name="Multi Survivor League", created_by=self.owner)
        LeagueMembership.objects.create(league=self.league, user=self.owner, role="owner")

    def test_cfb_weekly_period_survivor_defaults_and_grading(self):
        from cfb.models import Period
        from cfb.services.pools.survivor import get_active_survivor_days, get_or_create_survivor_rules

        now = timezone.now()
        w1 = Period.objects.create(
            season=self.cfb_season,
            number=1,
            season_type="regular",
            start_at=now + timedelta(days=1),
            end_at=now + timedelta(days=7),
        )
        w2 = Period.objects.create(
            season=self.cfb_season,
            number=2,
            season_type="regular",
            start_at=now + timedelta(days=8),
            end_at=now + timedelta(days=14),
        )
        mich = Team.objects.create(season=self.cfb_season, name="Michigan", classification="fbs")
        osu = Team.objects.create(season=self.cfb_season, name="Ohio State", classification="fbs")
        psu = Team.objects.create(season=self.cfb_season, name="Penn State", classification="fbs")

        g1 = Game.objects.create(
            season=self.cfb_season,
            period=w1,
            home_team=mich,
            away_team=osu,
            kickoff=now + timedelta(days=3),
        )
        g2 = Game.objects.create(
            season=self.cfb_season,
            period=w2,
            home_team=psu,
            away_team=mich,
            kickoff=now + timedelta(days=10),
        )

        cfb_pool = Pool.objects.create(
            league=self.league,
            sport=self.cfb,
            pool_type=Pool.POOL_TYPE_SURVIVOR,
            name="CFB Weekly Survivor",
        )
        rules = get_or_create_survivor_rules(cfb_pool, self.cfb_season)
        # Non-CBB defaults to period mode with Elite 8 combo off
        self.assertEqual(rules.slate_mode, SurvivorRules.SLATE_MODE_PERIOD)
        self.assertFalse(rules.allow_elite_8_same_day_combo)

        count = build_or_sync_survivor_days(self.cfb_season, slate_mode=rules.slate_mode)
        self.assertEqual(count, 2)
        slates = get_active_survivor_days(rules)
        self.assertEqual(len(slates), 2)
        self.assertEqual(slates[0].period, w1)

        entry = SurvivorEntry.objects.create(pool=cfb_pool, league=self.league, season=self.cfb_season, user=self.owner)
        submit_survivor_pick(entry, slates[0], g1, mich)

        # Cannot reuse Michigan in Week 2
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(entry, slates[1], g2, mich)

        # Mark Week 1 CFB game final -> auto-grades CFB Survivor via Game post_save signal!
        g1.home_score, g1.away_score, g1.is_final = 31, 24, True
        g1.save()
        entry.refresh_from_db()
        self.assertTrue(entry.is_alive)
        self.assertEqual(entry.days_survived, 1)

    def test_cbb_three_day_window_survivor_coexists_with_march_madness_daily(self):
        from cfb.services.pools.survivor import get_active_survivor_days, get_games_for_survivor_day

        duke = Team.objects.create(season=self.cbb_season, name="Duke")
        unc = Team.objects.create(season=self.cbb_season, name="UNC")
        ku = Team.objects.create(season=self.cbb_season, name="Kansas")

        base = timezone.localtime(timezone.now() + timedelta(days=2), ET).replace(hour=18, minute=0, second=0, microsecond=0)
        # Regular-season games spanning 5 days -> 2 three-day windows
        reg1 = Game.objects.create(season=self.cbb_season, home_team=duke, away_team=unc, kickoff=base)
        reg2 = Game.objects.create(season=self.cbb_season, home_team=ku, away_team=unc, kickoff=base + timedelta(days=2))
        reg3 = Game.objects.create(season=self.cbb_season, home_team=duke, away_team=ku, kickoff=base + timedelta(days=4))
        # NCAA tournament game on the SAME start date (tests zero collision on unique_together!)
        mm1 = Game.objects.create(
            season=self.cbb_season,
            tournament="NCAA",
            tournament_round="Round of 64",
            home_team=duke,
            away_team=ku,
            home_seed=1,
            away_seed=8,
            kickoff=base,
        )

        reg_pool = Pool.objects.create(league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="CBB 3-Day Survivor")
        mm_pool = Pool.objects.create(league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="March Madness Survivor")
        reg_rules = SurvivorRules.objects.create(
            pool=reg_pool, league=self.league, season=self.cbb_season,
            slate_mode=SurvivorRules.SLATE_MODE_MULTI_DAY, slate_span_days=3,
            allow_elite_8_same_day_combo=False,
        )
        mm_rules = SurvivorRules.objects.create(
            pool=mm_pool, league=self.league, season=self.cbb_season,
            slate_mode=SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY,
        )

        self.assertEqual(build_or_sync_survivor_days(self.cbb_season, slate_mode="multi_day", slate_span_days=3), 2)
        self.assertEqual(build_or_sync_survivor_days(self.cbb_season, slate_mode="tournament_daily"), 1)

        reg_slates = get_active_survivor_days(reg_rules)
        mm_slates = get_active_survivor_days(mm_rules)
        self.assertEqual(len(reg_slates), 2)
        self.assertEqual(len(mm_slates), 1)
        self.assertIn(reg1, get_games_for_survivor_day(reg_slates[0]))
        self.assertIn(reg2, get_games_for_survivor_day(reg_slates[0]))
        self.assertIn(reg3, get_games_for_survivor_day(reg_slates[1]))
        self.assertEqual(get_games_for_survivor_day(mm_slates[0]), [mm1])

    def test_multi_day_survivor_pools_with_different_spans_are_isolated(self):
        from cfb.services.pools.survivor import get_active_survivor_days, get_games_for_survivor_day

        duke = Team.objects.create(season=self.cbb_season, name="Duke")
        unc = Team.objects.create(season=self.cbb_season, name="UNC")

        base = timezone.localtime(timezone.now() + timedelta(days=5), ET).replace(
            hour=19, minute=0, second=0, microsecond=0
        )
        # 6 consecutive days of games:
        # 2-day pool -> 3 windows: [d0..d1], [d2..d3], [d4..d5]
        # 3-day pool -> 2 windows: [d0..d2], [d3..d5]
        games = [
            Game.objects.create(season=self.cbb_season, home_team=duke, away_team=unc, kickoff=base + timedelta(days=i))
            for i in range(6)
        ]

        league2 = League.objects.create(name="Second Multi Survivor League", created_by=self.owner)
        LeagueMembership.objects.create(league=league2, user=self.owner, role="owner")

        pool_2day = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="2-Day Survivor"
        )
        pool_3day = Pool.objects.create(
            league=league2, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="3-Day Survivor"
        )
        rules_2day = SurvivorRules.objects.create(
            pool=pool_2day,
            league=self.league,
            season=self.cbb_season,
            slate_mode=SurvivorRules.SLATE_MODE_MULTI_DAY,
            slate_span_days=2,
            allow_elite_8_same_day_combo=False,
        )
        rules_3day = SurvivorRules.objects.create(
            pool=pool_3day,
            league=league2,
            season=self.cbb_season,
            slate_mode=SurvivorRules.SLATE_MODE_MULTI_DAY,
            slate_span_days=3,
            allow_elite_8_same_day_combo=False,
        )

        # Sync 3-day, then 2-day, then re-sync 3-day — neither pool may overwrite or delete the other's windows
        self.assertEqual(build_or_sync_survivor_days(self.cbb_season, slate_mode="multi_day", slate_span_days=3), 2)
        self.assertEqual(build_or_sync_survivor_days(self.cbb_season, slate_mode="multi_day", slate_span_days=2), 3)
        self.assertEqual(build_or_sync_survivor_days(self.cbb_season, slate_mode="multi_day", slate_span_days=3), 2)

        slates_2 = get_active_survivor_days(rules_2day)
        slates_3 = get_active_survivor_days(rules_3day)

        self.assertEqual(len(slates_2), 3)
        self.assertEqual(len(slates_3), 2)
        self.assertTrue(all(d.span_days == 2 for d in slates_2))
        self.assertTrue(all(d.span_days == 3 for d in slates_3))

        # Shared start date has distinct rows with distinct end_at bounds
        self.assertEqual(slates_2[0].play_date, slates_3[0].play_date)
        self.assertNotEqual(slates_2[0].pk, slates_3[0].pk)
        self.assertNotEqual(slates_2[0].end_at, slates_3[0].end_at)

        self.assertEqual(get_games_for_survivor_day(slates_2[0]), games[0:2])
        self.assertEqual(get_games_for_survivor_day(slates_2[1]), games[2:4])
        self.assertEqual(get_games_for_survivor_day(slates_2[2]), games[4:6])
        self.assertEqual(get_games_for_survivor_day(slates_3[0]), games[0:3])
        self.assertEqual(get_games_for_survivor_day(slates_3[1]), games[3:6])

        # Submitting a pick for a 2-day entry against a 3-day slate must be rejected
        entry_2 = SurvivorEntry.objects.create(
            pool=pool_2day, league=self.league, season=self.cbb_season, user=self.owner
        )
        with self.assertRaises(SurvivorValidationError):
            submit_survivor_pick(entry_2, slates_3[0], games[0], duke)

        # Grading missed slates uses only the pool's own span windows:
        # Right after day 1's game starts, 2-day Slate 1 has all games started (missed -> eliminated),
        # while 3-day Slate 1 still has day 2's game remaining (still alive!).
        entry_3 = SurvivorEntry.objects.create(
            pool=pool_3day, league=league2, season=self.cbb_season, user=self.owner
        )
        check_time = games[1].kickoff + timedelta(hours=1)
        grade_and_rank_survivor_pool(pool_2day, self.cbb_season, now=check_time)
        grade_and_rank_survivor_pool(pool_3day, self.cbb_season, now=check_time)
        entry_2.refresh_from_db()
        entry_3.refresh_from_db()
        self.assertFalse(entry_2.is_alive)
        self.assertTrue(entry_3.is_alive)

        # Settings view shows only that pool's span slates
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("settings"), {"league_id": self.league.id, "pool_id": pool_2day.id})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([d.pk for d in resp.context["all_days"]], [d.pk for d in slates_2])

    def test_ongoing_weekly_and_multi_day_slate_selected_on_home_picks_and_live(self):
        from cfb.models import Period
        from cfb.pool_views import get_survivor_home_summary
        from cfb.services.pools.survivor import (
            get_active_survivor_days,
            get_current_survivor_day,
            get_or_create_survivor_rules,
        )

        # Monday-Sunday weekly CFB Periods
        w1_start = datetime(2026, 9, 7, 0, 0, tzinfo=ET)
        w1_end = datetime(2026, 9, 13, 23, 59, 59, tzinfo=ET)
        w2_start = datetime(2026, 9, 14, 0, 0, tzinfo=ET)
        w2_end = datetime(2026, 9, 20, 23, 59, 59, tzinfo=ET)

        w1 = Period.objects.create(
            season=self.cfb_season, number=1, season_type="regular", start_at=w1_start, end_at=w1_end
        )
        w2 = Period.objects.create(
            season=self.cfb_season, number=2, season_type="regular", start_at=w2_start, end_at=w2_end
        )
        mich = Team.objects.create(season=self.cfb_season, name="Michigan", classification="fbs")
        osu = Team.objects.create(season=self.cfb_season, name="Ohio State", classification="fbs")
        psu = Team.objects.create(season=self.cfb_season, name="Penn State", classification="fbs")

        g_w1 = Game.objects.create(
            season=self.cfb_season,
            period=w1,
            home_team=mich,
            away_team=osu,
            kickoff=datetime(2026, 9, 12, 15, 30, tzinfo=ET),
        )
        g_w2 = Game.objects.create(
            season=self.cfb_season,
            period=w2,
            home_team=psu,
            away_team=mich,
            kickoff=datetime(2026, 9, 19, 15, 30, tzinfo=ET),
        )

        cfb_pool = Pool.objects.create(
            league=self.league, sport=self.cfb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="CFB Weekly Survivor"
        )
        rules = get_or_create_survivor_rules(cfb_pool, self.cfb_season)
        build_or_sync_survivor_days(self.cfb_season, slate_mode=rules.slate_mode)
        slates = get_active_survivor_days(rules)
        self.assertEqual(len(slates), 2)

        # Saturday noon during Week 1 (start date Monday Sep 7 has passed, Saturday game still ahead)
        saturday_w1 = datetime(2026, 9, 12, 12, 0, tzinfo=ET)
        self.assertEqual(get_current_survivor_day(slates, now=saturday_w1), slates[0])

        # Before Week 1 starts -> falls back to upcoming Week 1
        self.assertEqual(get_current_survivor_day(slates, now=datetime(2026, 9, 5, 12, 0, tzinfo=ET)), slates[0])
        # After all slates end -> falls back to last slate
        self.assertEqual(get_current_survivor_day(slates, now=datetime(2026, 9, 25, 12, 0, tzinfo=ET)), slates[-1])

        self.client.force_login(self.owner)
        with patch("cfb.pool_views.timezone.now", return_value=saturday_w1), patch(
            "cfb.services.pools.survivor.timezone.now", return_value=saturday_w1
        ):
            # Home summary picks active Week 1 slate
            summary = get_survivor_home_summary(cfb_pool, self.cfb_season, self.owner)
            self.assertEqual(summary["current_day"], slates[0])

            # Picks page defaults to active Week 1 slate and shows Week 1 game
            picks_resp = self.client.get(reverse("picks"), {"league_id": self.league.id, "pool_id": cfb_pool.id})
            self.assertEqual(picks_resp.status_code, 200)
            self.assertEqual(picks_resp.context["selected_day"], slates[0])
            self.assertEqual([r["game"].pk for r in picks_resp.context["day_games_rows"]], [g_w1.pk])

            # Live page shows Week 1 games, not skipped ahead to Week 2
            live_resp = self.client.get(reverse("live"), {"league_id": self.league.id, "pool_id": cfb_pool.id})
            self.assertEqual(live_resp.status_code, 200)
            live_game_ids = [r["game"].pk for r in live_resp.context["games_rows"]]
            self.assertEqual(live_game_ids, [g_w1.pk])
            self.assertNotIn(g_w2.pk, live_game_ids)

        # Multi-day window: ongoing on day 2, and gap between slates falls back to upcoming slate
        duke = Team.objects.create(season=self.cbb_season, name="Duke")
        unc = Team.objects.create(season=self.cbb_season, name="UNC")
        Game.objects.create(
            season=self.cbb_season, home_team=duke, away_team=unc, kickoff=datetime(2026, 11, 4, 19, 0, tzinfo=ET)
        )
        Game.objects.create(
            season=self.cbb_season, home_team=duke, away_team=unc, kickoff=datetime(2026, 11, 10, 19, 0, tzinfo=ET)
        )
        cbb_pool = Pool.objects.create(
            league=self.league, sport=self.cbb, pool_type=Pool.POOL_TYPE_SURVIVOR, name="CBB 3-Day"
        )
        cbb_rules = SurvivorRules.objects.create(
            pool=cbb_pool,
            league=self.league,
            season=self.cbb_season,
            slate_mode=SurvivorRules.SLATE_MODE_MULTI_DAY,
            slate_span_days=3,
        )
        build_or_sync_survivor_days(self.cbb_season, slate_mode="multi_day", slate_span_days=3)
        cbb_slates = get_active_survivor_days(cbb_rules)
        self.assertEqual(len(cbb_slates), 2)
        # Day 2 of Nov 4-6 window -> selects Nov 4-6 slate
        self.assertEqual(get_current_survivor_day(cbb_slates, now=datetime(2026, 11, 5, 18, 0, tzinfo=ET)), cbb_slates[0])
        # Nov 8 (gap between Nov 4-6 and Nov 10-12) -> falls back to upcoming Nov 10-12 slate
        self.assertEqual(get_current_survivor_day(cbb_slates, now=datetime(2026, 11, 8, 12, 0, tzinfo=ET)), cbb_slates[1])


