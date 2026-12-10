"""
Scoring service for grading picks and updating member statistics.
Handles ATS with/without hooks, straight-up picks, and key pick bonuses across
any sport and Pick'em pool.
"""
import copy
import logging
from decimal import Decimal, InvalidOperation
from itertools import groupby
from typing import Dict, List, Optional, Tuple, Union

from django.db import transaction
from django.db.models import Case, IntegerField, Max, Sum, Value, When
from django.utils import timezone

from ..models import (
    Game,
    League,
    LeagueGame,
    LeagueMembership,
    LeagueRules,
    MemberPeriod,
    MemberSeason,
    Period,
    Pick,
    Pool,
)
from .hooks import apply_forced_hook
from .schedule import get_live_period, get_period_datetime_range

logger = logging.getLogger(__name__)


def _resolve_pool_and_league(
    pool_or_league: Union[Pool, League],
    *,
    pool: Optional[Pool] = None,
    sport=None,
) -> Tuple[Optional[Pool], League]:
    if isinstance(pool_or_league, Pool):
        return pool_or_league, pool_or_league.league
    if pool is not None:
        return pool, pool.league
    resolved = pool_or_league.get_default_pool(sport=sport, create=False)
    return resolved, pool_or_league


def round_to_half(value: Decimal) -> Decimal:
    """Apply the forced-hook adjustment to a spread."""
    return apply_forced_hook(value)


def filter_active_league_picks(qs, league_or_pool: Union[League, Pool], *, pool: Optional[Pool] = None):
    """
    Restrict a Pick queryset to games currently on the pool slate.

    Deselected LeagueGames stay in the DB (is_active=False) and their Pick
    rows are kept for history, but they must not affect period/season scoring.
    """
    resolved_pool, league = _resolve_pool_and_league(league_or_pool, pool=pool)
    if resolved_pool is not None:
        return qs.filter(
            game__league_selections__pool=resolved_pool,
            game__league_selections__is_active=True,
        )
    return qs.filter(
        game__league_selections__league=league,
        game__league_selections__is_active=True,
    )


def is_pick_correct(
    pick: Pick,
    game: Game,
    league_rules: LeagueRules,
    league_game: Optional[LeagueGame] = None,
) -> Optional[bool]:
    """
    Determine if a pick is correct based on scoring rules.
    Returns True if correct, False if incorrect, None if it's a tie (no scoring).
    """
    if not game.is_final or game.home_score is None or game.away_score is None:
        return None

    if league_game is None:
        try:
            if getattr(pick, "pool_id", None):
                league_game = LeagueGame.objects.get(pool_id=pick.pool_id, game=game)
            else:
                league_game = LeagueGame.objects.get(league=pick.league, game=game)
        except LeagueGame.DoesNotExist:
            return None

    actual_margin = Decimal(game.home_score - game.away_score)

    if league_rules.against_the_spread_enabled:
        locked_spread = league_game.locked_home_spread
        if locked_spread is None:
            logger.warning(
                "No locked spread for league_game %s (pool=%s, game=%s); treating pick as tie.",
                league_game.id,
                league_game.pool_id,
                league_game.game_id,
            )
            return None
        try:
            spread = Decimal(str(locked_spread))
        except (TypeError, InvalidOperation):
            logger.error(
                "Invalid locked spread value '%s' for league_game %s (pool=%s, game=%s); treating pick as tie.",
                locked_spread,
                league_game.id,
                league_game.pool_id,
                league_game.game_id,
            )
            return None

        if league_rules.force_hooks:
            spread = apply_forced_hook(spread)

        if not league_rules.force_hooks and actual_margin == -spread:
            return None  # Tie

        home_covered = actual_margin > -spread

        if pick.picked_team_id == game.home_team_id:
            return home_covered
        return not home_covered
    else:
        if pick.picked_team_id == game.home_team_id:
            return actual_margin > 0
        return actual_margin < 0


def calculate_pick_points(pick: Pick, is_correct: Optional[bool], league_rules: LeagueRules) -> int:
    """Calculate points earned for a pick."""
    if is_correct is not True:
        return 0

    points = league_rules.points_per_correct_pick

    if pick.is_key_pick and league_rules.key_picks_enabled:
        points += league_rules.key_pick_extra_points

    return points


def remaining_points_by_user(
    league_or_pool: Union[League, Pool],
    league_rules: Optional[LeagueRules],
    *,
    week: Optional[Period] = None,
    period: Optional[Period] = None,
    season=None,
    pool: Optional[Pool] = None,
) -> Dict[int, int]:
    """
    Max points still available from unfinished picks, keyed by user_id.
    """
    target_period = period or week
    sport = (
        target_period.season.sport
        if target_period is not None
        else (season.sport if season is not None else None)
    )
    resolved_pool, league = _resolve_pool_and_league(league_or_pool, pool=pool, sport=sport)

    if league_rules is None:
        base = 1
        key_extra = 1
        key_enabled = True
    else:
        base = league_rules.points_per_correct_pick
        key_extra = league_rules.key_pick_extra_points
        key_enabled = league_rules.key_picks_enabled

    base_qs = (
        Pick.objects.filter(pool=resolved_pool, game__is_final=False)
        if resolved_pool is not None
        else Pick.objects.filter(league=league, game__is_final=False)
    )
    qs = filter_active_league_picks(base_qs, resolved_pool or league)
    if target_period is not None:
        qs = qs.filter(game__period=target_period)
    if season is not None:
        qs = qs.filter(game__season=season)

    key_value = base + key_extra if key_enabled else base
    qs = qs.annotate(
        pick_pts=Case(
            When(is_key_pick=True, then=Value(key_value)),
            default=Value(base),
            output_field=IntegerField(),
        )
    )
    return dict(
        qs.values("user_id")
        .annotate(total=Sum("pick_pts"))
        .values_list("user_id", "total")
    )


def resolve_total_points_tiebreak(period_picks) -> tuple:
    """
    Resolve Total Points tiebreaker fields from a user's final period picks.
    """
    total_pts_pick = (
        period_picks.filter(is_total_points_game=True)
        .select_related("game")
        .order_by("id")
        .first()
    )
    if not total_pts_pick or total_pts_pick.points_guess is None:
        return None, None, None

    points_guess = total_pts_pick.points_guess
    game = total_pts_pick.game
    if game is None or game.home_score is None or game.away_score is None:
        return points_guess, None, None

    points_actual = game.home_score + game.away_score
    return points_guess, points_actual, abs(points_guess - points_actual)


def calculate_tiebreaker_value(member_period: MemberPeriod, league_rules: LeagueRules) -> tuple:
    """Sort key used after points for period ranking (higher is better)."""
    return _tiebreak_cascade(
        league_rules,
        correct=member_period.correct,
        correct_key=member_period.correct_key,
        tiebreak_abs_diff=member_period.tiebreak_abs_diff,
    )


def _tiebreak_cascade(
    league_rules: LeagueRules,
    *,
    correct: int,
    correct_key: int,
    tiebreak_abs_diff=None,
) -> tuple:
    """(tiebreaker_method, correct, correct_key) — all higher-is-better."""
    tiebreaker = league_rules.tiebreaker if league_rules else 0

    if tiebreaker == 1:  # Correct Key Picks
        method_val = correct_key
    elif tiebreaker == 2:  # Total Points
        if tiebreak_abs_diff is None:
            method_val = float("-inf")
        else:
            method_val = -tiebreak_abs_diff
    elif tiebreaker == 3:  # Correct Picks
        method_val = correct
    else:
        method_val = 0

    return (method_val, correct, correct_key)


def assign_ranks_for_week(member_periods: List[MemberPeriod], league_rules: LeagueRules) -> Dict[int, int]:
    """Assign ranks to member periods with proper tiebreaker handling."""
    if not member_periods:
        return {}

    def sort_key(member_period):
        return (member_period.points, calculate_tiebreaker_value(member_period, league_rules))

    sorted_periods = sorted(member_periods, key=sort_key, reverse=True)

    rank_map = {}
    current_rank = 1
    previous_key = None

    for index, member_period in enumerate(sorted_periods):
        key = sort_key(member_period)
        if previous_key is not None and key != previous_key:
            current_rank = index + 1
        rank_map[member_period.id] = current_rank
        previous_key = key

    return rank_map


assign_ranks_for_period = assign_ranks_for_week


def assign_ranks_for_season(member_seasons: List[MemberSeason], league_rules: LeagueRules) -> Dict[int, Dict[str, int]]:
    """Assign full season ranks and adjusted ranks (with drops)."""
    if not member_seasons:
        return {}

    def get_adjusted_stats(member_season):
        adjusted_points = member_season.points - member_season.points_dropped
        adjusted_correct = member_season.correct - member_season.correct_dropped
        adjusted_correct_key = member_season.correct_key - member_season.correct_key_dropped
        return adjusted_points, adjusted_correct, adjusted_correct_key

    def calculate_ranks_for_stats(member_seasons_list, use_full_stats=True):
        def sort_key(member_season):
            if use_full_stats:
                points = member_season.points
                correct = member_season.correct
                correct_key = member_season.correct_key
            else:
                points, correct, correct_key = get_adjusted_stats(member_season)
            return (
                points,
                _tiebreak_cascade(
                    league_rules,
                    correct=correct,
                    correct_key=correct_key,
                    tiebreak_abs_diff=None,
                ),
            )

        sorted_seasons = sorted(member_seasons_list, key=sort_key, reverse=True)

        rank_map = {}
        current_rank = 1
        previous_key = None

        for index, member_season in enumerate(sorted_seasons):
            key = sort_key(member_season)
            if previous_key is not None and key != previous_key:
                current_rank = index + 1
            rank_map[member_season.id] = current_rank
            previous_key = key

        return rank_map

    full_rank_map = calculate_ranks_for_stats(member_seasons, use_full_stats=True)

    if league_rules and league_rules.drop_weeks > 0:
        adjusted_rank_map = calculate_ranks_for_stats(member_seasons, use_full_stats=False)
    else:
        adjusted_rank_map = {ms.id: 0 for ms in member_seasons}

    result = {}
    for member_season in member_seasons:
        result[member_season.id] = {
            "rank": full_rank_map.get(member_season.id, 0),
            "rank_with_drops": adjusted_rank_map.get(member_season.id, 0),
        }

    return result


@transaction.atomic
def update_member_week_for_game(game: Game) -> int:
    """
    Update MemberPeriod (and MemberSeason) records for every pool that selected
    this finalized game.
    """
    if not game.is_final:
        return 0

    updated_count = 0

    league_games = LeagueGame.objects.filter(
        game=game,
        is_active=True,
    ).select_related("league", "pool")

    if not league_games.exists():
        return 0

    if not game.period_id:
        return 0

    for league_game in league_games:
        pool = league_game.pool
        league = league_game.league

        try:
            league_rules = LeagueRules.objects.get(pool=pool, season=game.season)
        except LeagueRules.DoesNotExist:
            logger.warning("No rules found for pool %s season %s", pool.id, game.season.id)
            continue

        picks = Pick.objects.filter(
            pool=pool,
            game=game,
        ).select_related("user")

        for pick in picks:
            is_correct = is_pick_correct(pick, game, league_rules, league_game=league_game)
            if pick.is_correct != is_correct:
                pick.is_correct = is_correct
                pick.save(update_fields=["is_correct"])

            member_period, _ = MemberPeriod.objects.get_or_create(
                pool=pool,
                period=game.period,
                user=pick.user,
                defaults={"league": league},
            )

            user_picks = filter_active_league_picks(
                Pick.objects.filter(
                    pool=pool,
                    user=pick.user,
                    game__period=game.period,
                    game__is_final=True,
                ),
                pool,
            )

            correct_count = user_picks.filter(is_correct=True).count()
            incorrect_count = user_picks.filter(is_correct=False).count()
            ties_count = user_picks.filter(is_correct__isnull=True).count()

            key_picks_correct = user_picks.filter(
                is_key_pick=True,
                is_correct=True,
            ).count()

            total_points = 0
            for period_pick in user_picks:
                total_points += calculate_pick_points(period_pick, period_pick.is_correct, league_rules)

            points_guess = None
            points_actual = None
            tiebreak_abs_diff = None
            if league_rules.tiebreaker == 2:
                points_guess, points_actual, tiebreak_abs_diff = resolve_total_points_tiebreak(
                    user_picks
                )

            member_period.picks_made = user_picks.count()
            member_period.correct = correct_count
            member_period.incorrect = incorrect_count
            member_period.ties = ties_count
            member_period.correct_key = key_picks_correct
            member_period.points = total_points
            member_period.points_guess = points_guess
            member_period.points_actual = points_actual
            member_period.tiebreak_abs_diff = tiebreak_abs_diff
            member_period.save()

            updated_count += 1

        active_user_ids = LeagueMembership.objects.filter(
            league=league, is_active=True
        ).values_list("user_id", flat=True)
        period_member_periods = MemberPeriod.objects.filter(
            pool=pool,
            period=game.period,
            user_id__in=active_user_ids,
        )

        if period_member_periods.exists():
            rank_map = assign_ranks_for_week(list(period_member_periods), league_rules)
            for member_period in period_member_periods:
                if member_period.id in rank_map:
                    member_period.rank = rank_map[member_period.id]
                    member_period.save(update_fields=["rank"])

        update_member_season_for_league(pool, game.season)

    logger.debug(
        "Updated %s MemberPeriod records for game %s",
        updated_count,
        game.id,
    )
    return updated_count


update_member_period_for_game = update_member_week_for_game


@transaction.atomic
def update_member_season_for_league(league_or_pool: Union[League, Pool], season, *, pool: Optional[Pool] = None) -> int:
    """
    Update all MemberSeason records for a pool/season by aggregating MemberPeriod data.
    Implements drop_weeks logic to exclude worst performing periods from season standings.
    """
    resolved_pool, league = _resolve_pool_and_league(
        league_or_pool, pool=pool, sport=season.sport if season else None
    )
    if resolved_pool is None:
        return 0

    updated_count = 0

    try:
        league_rules = LeagueRules.objects.get(pool=resolved_pool, season=season)
    except LeagueRules.DoesNotExist:
        logger.warning("No rules found for pool %s season %s", resolved_pool.id, season.id)
        return 0

    members = LeagueMembership.objects.filter(league=league, is_active=True).values_list("user_id", flat=True)

    periods_with_finalized_games = set(
        LeagueGame.objects.filter(
            pool=resolved_pool,
            game__season=season,
            game__is_final=True,
            is_active=True,
        )
        .values_list("game__period_id", flat=True)
        .distinct()
    )

    for user_id in members:
        member_season, _ = MemberSeason.objects.get_or_create(
            pool=resolved_pool,
            season=season,
            user_id=user_id,
            defaults={"league": league},
        )

        all_member_periods = MemberPeriod.objects.filter(
            pool=resolved_pool,
            period__season=season,
            user_id=user_id,
        ).select_related("period").order_by("period__number")

        member_periods_with_finals = all_member_periods.filter(
            period_id__in=periods_with_finalized_games
        )

        if not member_periods_with_finals.exists():
            member_season.through_week = 0
            member_season.picks_made = 0
            member_season.correct = 0
            member_season.incorrect = 0
            member_season.ties = 0
            member_season.correct_key = 0
            member_season.points = 0
            member_season.points_dropped = 0
            member_season.picks_made_dropped = 0
            member_season.correct_dropped = 0
            member_season.incorrect_dropped = 0
            member_season.ties_dropped = 0
            member_season.correct_key_dropped = 0
        else:
            full_season_stats = member_periods_with_finals.aggregate(
                max_period=Max("period__number"),
                total_picks=Sum("picks_made"),
                total_correct=Sum("correct"),
                total_incorrect=Sum("incorrect"),
                total_ties=Sum("ties"),
                total_correct_key=Sum("correct_key"),
                total_points=Sum("points"),
            )

            member_season.through_week = full_season_stats["max_period"] or 0
            member_season.picks_made = full_season_stats["total_picks"] or 0
            member_season.correct = full_season_stats["total_correct"] or 0
            member_season.incorrect = full_season_stats["total_incorrect"] or 0
            member_season.ties = full_season_stats["total_ties"] or 0
            member_season.correct_key = full_season_stats["total_correct_key"] or 0
            member_season.points = full_season_stats["total_points"] or 0

            member_season.points_dropped = 0
            member_season.picks_made_dropped = 0
            member_season.correct_dropped = 0
            member_season.incorrect_dropped = 0
            member_season.ties_dropped = 0
            member_season.correct_key_dropped = 0

            if league_rules.drop_weeks > 0 and len(member_periods_with_finals) > league_rules.drop_weeks:
                periods_list = list(member_periods_with_finals)

                def get_period_tiebreaker_key(mp):
                    return (
                        mp.points,
                        _tiebreak_cascade(
                            league_rules,
                            correct=mp.correct,
                            correct_key=mp.correct_key,
                            tiebreak_abs_diff=mp.tiebreak_abs_diff,
                        ),
                    )

                periods_list.sort(key=get_period_tiebreaker_key)
                periods_to_drop = periods_list[: league_rules.drop_weeks]

                member_season.picks_made_dropped = sum((p.picks_made for p in periods_to_drop), 0)
                member_season.correct_dropped = sum((p.correct for p in periods_to_drop), 0)
                member_season.incorrect_dropped = sum((p.incorrect for p in periods_to_drop), 0)
                member_season.ties_dropped = sum((p.ties for p in periods_to_drop), 0)
                member_season.correct_key_dropped = sum((p.correct_key for p in periods_to_drop), 0)
                member_season.points_dropped = sum((p.points for p in periods_to_drop), 0)

        member_season.save()
        updated_count += 1

    season_member_seasons = MemberSeason.objects.filter(
        pool=resolved_pool,
        season=season,
        user_id__in=LeagueMembership.objects.filter(league=league, is_active=True).values_list("user_id", flat=True),
    )

    if season_member_seasons.exists():
        rank_map = assign_ranks_for_season(list(season_member_seasons), league_rules)
        for member_season in season_member_seasons:
            if member_season.id in rank_map:
                ranks = rank_map[member_season.id]
                member_season.rank = ranks["rank"]
                member_season.rank_with_drops = ranks["rank_with_drops"]
                member_season.save(update_fields=["rank", "rank_with_drops"])

    logger.debug(
        "Updated %s MemberSeason records for pool %s season %s",
        updated_count,
        resolved_pool.id,
        season.id,
    )
    return updated_count


@transaction.atomic
def recalculate_all_member_stats(season) -> dict:
    """
    Recalculate all member statistics for a season across all pools of that sport.
    """
    stats = {
        "leagues_processed": 0,
        "member_weeks_updated": 0,
        "member_seasons_updated": 0,
        "errors": [],
    }

    pools = Pool.objects.filter(sport=season.sport, pool_type=Pool.POOL_TYPE_PICKEM).select_related("league")

    for pool in pools:
        league = pool.league
        try:
            stats["leagues_processed"] += 1

            periods = Period.objects.filter(season=season)

            MemberPeriod.objects.filter(
                pool=pool,
                period__season=season,
            ).delete()

            MemberSeason.objects.filter(
                pool=pool,
                season=season,
            ).delete()

            members = LeagueMembership.objects.filter(league=league, is_active=True)

            try:
                league_rules = LeagueRules.objects.get(pool=pool, season=season)
            except LeagueRules.DoesNotExist:
                logger.warning("No rules found for pool %s season %s", pool.id, season.id)
                continue

            for member in members:
                for period in periods:
                    member_period = MemberPeriod.objects.create(
                        league=league,
                        pool=pool,
                        period=period,
                        user=member.user,
                        picks_made=0,
                        correct=0,
                        incorrect=0,
                        ties=0,
                        correct_key=0,
                        points=0,
                    )

                    period_picks = filter_active_league_picks(
                        Pick.objects.filter(
                            pool=pool,
                            user=member.user,
                            game__period=period,
                            game__is_final=True,
                        ),
                        pool,
                    )

                    if period_picks.exists():
                        correct_count = period_picks.filter(is_correct=True).count()
                        incorrect_count = period_picks.filter(is_correct=False).count()
                        ties_count = period_picks.filter(is_correct__isnull=True).count()
                        key_correct_count = period_picks.filter(is_key_pick=True, is_correct=True).count()

                        total_points = 0
                        for pick in period_picks:
                            total_points += calculate_pick_points(pick, pick.is_correct, league_rules)

                        points_guess = None
                        points_actual = None
                        tiebreak_abs_diff = None
                        if league_rules.tiebreaker == 2:
                            points_guess, points_actual, tiebreak_abs_diff = (
                                resolve_total_points_tiebreak(period_picks)
                            )

                        member_period.picks_made = period_picks.count()
                        member_period.correct = correct_count
                        member_period.incorrect = incorrect_count
                        member_period.ties = ties_count
                        member_period.correct_key = key_correct_count
                        member_period.points = total_points
                        member_period.points_guess = points_guess
                        member_period.points_actual = points_actual
                        member_period.tiebreak_abs_diff = tiebreak_abs_diff
                        member_period.save()

                        stats["member_weeks_updated"] += 1

                member_season = MemberSeason.objects.create(
                    league=league,
                    pool=pool,
                    season=season,
                    user=member.user,
                    through_week=0,
                    picks_made=0,
                    correct=0,
                    incorrect=0,
                    ties=0,
                    correct_key=0,
                    points=0,
                )

                periods_with_finalized_games = set(
                    LeagueGame.objects.filter(
                        pool=pool,
                        game__season=season,
                        game__is_final=True,
                        is_active=True,
                    )
                    .values_list("game__period_id", flat=True)
                    .distinct()
                )

                all_member_periods = MemberPeriod.objects.filter(
                    pool=pool,
                    period__season=season,
                    user=member.user,
                ).select_related("period").order_by("period__number")

                member_periods_with_finals = all_member_periods.filter(
                    period_id__in=periods_with_finalized_games
                )

                if member_periods_with_finals.exists():
                    full_season_stats = member_periods_with_finals.aggregate(
                        max_period=Max("period__number"),
                        total_picks=Sum("picks_made"),
                        total_correct=Sum("correct"),
                        total_incorrect=Sum("incorrect"),
                        total_ties=Sum("ties"),
                        total_correct_key=Sum("correct_key"),
                        total_points=Sum("points"),
                    )

                    member_season.through_week = full_season_stats["max_period"] or 0
                    member_season.picks_made = full_season_stats["total_picks"] or 0
                    member_season.correct = full_season_stats["total_correct"] or 0
                    member_season.incorrect = full_season_stats["total_incorrect"] or 0
                    member_season.ties = full_season_stats["total_ties"] or 0
                    member_season.correct_key = full_season_stats["total_correct_key"] or 0
                    member_season.points = full_season_stats["total_points"] or 0

                    member_season.points_dropped = 0
                    member_season.picks_made_dropped = 0
                    member_season.correct_dropped = 0
                    member_season.incorrect_dropped = 0
                    member_season.ties_dropped = 0
                    member_season.correct_key_dropped = 0

                    if league_rules.drop_weeks > 0 and len(member_periods_with_finals) > league_rules.drop_weeks:
                        periods_list = list(member_periods_with_finals)

                        def get_period_tiebreaker_key(mp):
                            return (
                                mp.points,
                                _tiebreak_cascade(
                                    league_rules,
                                    correct=mp.correct,
                                    correct_key=mp.correct_key,
                                    tiebreak_abs_diff=mp.tiebreak_abs_diff,
                                ),
                            )

                        periods_list.sort(key=get_period_tiebreaker_key)
                        periods_to_drop = periods_list[: league_rules.drop_weeks]

                        member_season.picks_made_dropped = sum((p.picks_made for p in periods_to_drop), 0)
                        member_season.correct_dropped = sum((p.correct for p in periods_to_drop), 0)
                        member_season.incorrect_dropped = sum((p.incorrect for p in periods_to_drop), 0)
                        member_season.ties_dropped = sum((p.ties for p in periods_to_drop), 0)
                        member_season.correct_key_dropped = sum((p.correct_key for p in periods_to_drop), 0)
                        member_season.points_dropped = sum((p.points for p in periods_to_drop), 0)

                    member_season.save()
                    stats["member_seasons_updated"] += 1
                else:
                    member_season.through_week = 0
                    member_season.picks_made = 0
                    member_season.correct = 0
                    member_season.incorrect = 0
                    member_season.ties = 0
                    member_season.correct_key = 0
                    member_season.points = 0
                    member_season.points_dropped = 0
                    member_season.picks_made_dropped = 0
                    member_season.correct_dropped = 0
                    member_season.incorrect_dropped = 0
                    member_season.ties_dropped = 0
                    member_season.correct_key_dropped = 0
                    member_season.save()
                    stats["member_seasons_updated"] += 1

            active_user_ids = LeagueMembership.objects.filter(
                league=league, is_active=True
            ).values_list("user_id", flat=True)

            for period in periods:
                period_member_periods = MemberPeriod.objects.filter(
                    pool=pool,
                    period=period,
                    user_id__in=active_user_ids,
                )
                if period_member_periods.exists():
                    rank_map = assign_ranks_for_week(list(period_member_periods), league_rules)
                    for member_period in period_member_periods:
                        if member_period.id in rank_map:
                            member_period.rank = rank_map[member_period.id]
                            member_period.save(update_fields=["rank"])

            season_member_seasons = MemberSeason.objects.filter(
                pool=pool,
                season=season,
                user_id__in=active_user_ids,
            )
            if season_member_seasons.exists():
                rank_map = assign_ranks_for_season(list(season_member_seasons), league_rules)
                for member_season in season_member_seasons:
                    if member_season.id in rank_map:
                        ranks = rank_map[member_season.id]
                        member_season.rank = ranks["rank"]
                        member_season.rank_with_drops = ranks["rank_with_drops"]
                        member_season.save(update_fields=["rank", "rank_with_drops"])

        except Exception as e:
            logger.error("Error processing pool %s: %s", pool.id, e, exc_info=True)
            stats["errors"].append(f"Pool {pool.id}: {str(e)}")

    return stats


def _ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _game_has_score(game: Game) -> bool:
    return game.home_score is not None and game.away_score is not None


def _game_counts_now(game: Game, now) -> bool:
    """Final games, and started games that already have a score."""
    if not _game_has_score(game):
        return False
    if game.is_final:
        return True
    return game.kickoff <= now


def score_week_slate(league_or_pool: Union[League, Pool], league_games, member_ids, league_rules, now, *, pool: Optional[Pool] = None):
    """Grade one snapshot of a pool slate for every active member."""
    resolved_pool, league = _resolve_pool_and_league(league_or_pool, pool=pool)
    league_game_by_game = {lg.game_id: lg for lg in league_games}
    rows = {
        user_id: {
            "points": 0,
            "correct": 0,
            "incorrect": 0,
            "ties": 0,
            "correct_key": 0,
            "final_correct": 0,
            "final_incorrect": 0,
            "final_ties": 0,
            "official_points": 0,
            "final_picks": {},
            "official_correct_key": 0,
            "official_tiebreak_abs_diff": None,
            "tiebreak_abs_diff": None,
            "tb_pick_id": None,
        }
        for user_id in member_ids
    }
    simulated_games = {}

    if resolved_pool is not None:
        picks = Pick.objects.filter(
            pool=resolved_pool,
            game_id__in=league_game_by_game,
            user_id__in=member_ids,
        )
    else:
        picks = Pick.objects.filter(
            league=league,
            game_id__in=league_game_by_game,
            user_id__in=member_ids,
        )

    for pick in picks:
        row = rows[pick.user_id]
        game = league_game_by_game[pick.game_id].game
        if (
            league_rules.tiebreaker == 2
            and pick.is_total_points_game
            and pick.points_guess is not None
            and (row["tb_pick_id"] is None or pick.id < row["tb_pick_id"])
            and _game_has_score(game)
        ):
            actual = game.home_score + game.away_score
            row["tb_pick_id"] = pick.id
            row["tiebreak_abs_diff"] = abs(pick.points_guess - actual)

        if not _game_counts_now(game, now):
            continue

        simulated = simulated_games.get(game.id)
        if simulated is None:
            simulated = copy.copy(game)
            simulated.is_final = True
            simulated_games[game.id] = simulated

        result = is_pick_correct(
            pick,
            simulated,
            league_rules,
            league_game=league_game_by_game.get(game.id),
        )
        if game.is_final:
            row["final_picks"][game.pk] = (pick.picked_team_id, result)
            if league_rules.tiebreaker == 2 and pick.is_total_points_game and pick.points_guess is not None:
                row["official_tiebreak_abs_diff"] = abs(pick.points_guess - (game.home_score + game.away_score))
            if result is True:
                row["official_points"] += calculate_pick_points(pick, True, league_rules)
                if pick.is_key_pick:
                    row["official_correct_key"] += 1
                row["final_correct"] += 1
            elif result is False:
                row["final_incorrect"] += 1
            else:
                row["final_ties"] += 1

        if result is True:
            row["correct"] += 1
            row["points"] += calculate_pick_points(pick, True, league_rules)
            if pick.is_key_pick:
                row["correct_key"] += 1
        elif result is False:
            row["incorrect"] += 1
        else:
            row["ties"] += 1

    return rows


def official_week_places(rows, league_rules):
    """Final-only places in standings order, with shared ranks after tiebreaks."""
    def official_sort_key(user_id):
        row = rows[user_id]
        return (
            row["official_points"],
            _tiebreak_cascade(
                league_rules,
                correct=row["final_correct"],
                correct_key=row["official_correct_key"],
                tiebreak_abs_diff=row["official_tiebreak_abs_diff"],
            ),
        )

    places = {}
    for _, tied_members in groupby(sorted(rows, key=official_sort_key, reverse=True), key=official_sort_key):
        members = list(tied_members)
        place = (_ordinal(len(places) + 1), len(members) > 1)
        for user_id in members:
            places[user_id] = place
    return places


def live_week_snapshot(
    league_or_pool: Union[League, Pool],
    user,
    week: Optional[Period] = None,
    *,
    period: Optional[Period] = None,
    pool: Optional[Pool] = None,
) -> Optional[dict]:
    """
    This user's period rank and points if every started game ended at the current score.
    """
    target_period = period or week
    sport = target_period.season.sport if target_period is not None else None
    resolved_pool, league = _resolve_pool_and_league(league_or_pool, pool=pool, sport=sport)

    if target_period is None:
        target_period = get_live_period(resolved_pool or league)
    if target_period is None:
        return None

    member_ids = list(
        LeagueMembership.objects.filter(league=league, is_active=True).values_list(
            "user_id", flat=True
        )
    )
    if user.id not in member_ids:
        return None

    start, end = get_period_datetime_range(target_period)
    lg_filter = {"pool": resolved_pool} if resolved_pool is not None else {"league": league}
    league_games = list(
        LeagueGame.objects.filter(
            **lg_filter,
            is_active=True,
            game__season=target_period.season,
            game__kickoff__range=(start, end),
        ).select_related("game")
    )
    if not league_games:
        return None

    now = timezone.now()
    any_scoreable = False
    has_live_games = False
    for league_game in league_games:
        game = league_game.game
        if not _game_counts_now(game, now):
            continue
        any_scoreable = True
        if not game.is_final:
            has_live_games = True
    if not any_scoreable:
        return None

    rules_filter = {"pool": resolved_pool} if resolved_pool is not None else {"league": league}
    league_rules = LeagueRules.objects.filter(**rules_filter, season=target_period.season).first() or LeagueRules()
    rows = score_week_slate(resolved_pool or league, league_games, member_ids, league_rules, now)

    def sort_key(user_id):
        row = rows[user_id]
        return (
            row["points"],
            _tiebreak_cascade(
                league_rules,
                correct=row["correct"],
                correct_key=row["correct_key"],
                tiebreak_abs_diff=row["tiebreak_abs_diff"],
            ),
        )

    ordered = sorted(member_ids, key=sort_key, reverse=True)
    rank_by_user = {}
    current_rank = 1
    previous_key = None
    for index, user_id in enumerate(ordered):
        key = sort_key(user_id)
        if previous_key is not None and key != previous_key:
            current_rank = index + 1
        rank_by_user[user_id] = current_rank
        previous_key = key

    places = official_week_places(rows, league_rules)
    mine = rows[user.id]
    official_ordered = list(places)
    official_position = official_ordered.index(user.id)
    if len(official_ordered) == 1:
        official_gap = 0
        official_gap_direction = "tied"
    elif official_position == 0:
        official_gap = mine["official_points"] - rows[official_ordered[1]]["official_points"]
        official_gap_direction = "ahead" if official_gap > 0 else "tied"
    else:
        official_gap = rows[official_ordered[official_position - 1]]["official_points"] - mine["official_points"]
        official_gap_direction = "behind" if official_gap > 0 else "tied"
    leader_points = rows[ordered[0]]["points"] if ordered else 0
    behind = leader_points - mine["points"]
    rank = rank_by_user[user.id]

    return {
        "week_id": target_period.id,
        "period_id": target_period.id,
        "week_number": target_period.number,
        "week_label": target_period.display_name,
        "period_label": target_period.display_name,
        "rank": rank,
        "rank_label": _ordinal(rank),
        "field_size": len(member_ids),
        "points": mine["points"],
        "official_points": mine["official_points"],
        "official_record": f'{mine["final_correct"]}-{mine["final_incorrect"]}',
        "official_gap": official_gap,
        "official_gap_direction": official_gap_direction,
        "official_rank_label": places[user.id][0],
        "points_behind": behind if behind > 0 else None,
        "correct": mine["correct"],
        "incorrect": mine["incorrect"],
        "ties": mine["ties"],
        "final_correct": mine["final_correct"],
        "final_incorrect": mine["final_incorrect"],
        "final_ties": mine["final_ties"],
        "has_live_games": has_live_games,
    }


live_period_snapshot = live_week_snapshot
