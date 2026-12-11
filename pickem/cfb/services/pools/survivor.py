"""
Multi-sport Survivor pool engine (March Madness Daily Tournament + Regular-Season
Weekly/Period + Custom Multi-Day Windows).

Supported slate modes (SurvivorRules.slate_mode):
- 'tournament_daily' (default for CBB): One team per March Madness play date without
  repeating teams, with the optional Elite 8 same-day 2-team combo (pick 2 teams on
  Elite 8 Day 1 from 2 different games to cover both Elite 8 days).
- 'period' (default for CFB & other regular-season sports): One (or N) team(s) per
  schedule Period (e.g. Week 1..15) without repeating teams.
- 'multi_day': Groups games into N-day windows (e.g. 3-day CBB regular-season slates).
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from cfb.models import (
    Game,
    Period,
    Pool,
    Season,
    SurvivorDay,
    SurvivorEntry,
    SurvivorPick,
    SurvivorRules,
    Team,
)
from .bracket import apply_force_hook

logger = logging.getLogger(__name__)
EASTERN_TZ = ZoneInfo("America/New_York")


class SurvivorValidationError(ValueError):
    """Raised when a survivor pick violates pool rules or lock timing."""


def get_or_create_survivor_rules(pool: Pool, season: Season) -> SurvivorRules:
    is_cbb = pool.sport.slug == "cbb"
    defaults = {
        "league": pool.league,
        "slate_mode": (
            SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY
            if is_cbb
            else SurvivorRules.SLATE_MODE_PERIOD
        ),
        "allow_elite_8_same_day_combo": is_cbb,
    }
    rules, _ = SurvivorRules.objects.get_or_create(
        pool=pool,
        season=season,
        defaults=defaults,
    )
    return rules


def _primary_round_label(games: List[Game]) -> str:
    counts: Dict[str, int] = defaultdict(int)
    for g in games:
        label = (g.tournament_round or "").strip()
        if not label and g.period_id and g.period and g.period.name:
            label = g.period.name.strip()
        if label:
            counts[label] += 1
    if not counts:
        return "NCAA Tournament"
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _day_bounds_et(play_date: date, span_days: int = 1):
    end_date = play_date + timedelta(days=max(1, span_days) - 1)
    start_at = datetime.combine(play_date, time.min, tzinfo=EASTERN_TZ)
    end_at = datetime.combine(end_date, time.max, tzinfo=EASTERN_TZ)
    return start_at, end_at


@transaction.atomic
def build_or_sync_survivor_days(
    season: Season,
    *,
    slate_mode: str = SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY,
    slate_span_days: int = 1,
) -> int:
    """
    Build or refresh SurvivorDay (slate) rows for `season` based on `slate_mode`:
    - 'tournament_daily': NCAA Tournament games grouped by Eastern play date
    - 'period': Regular-season / postseason Period records (e.g. CFB Weeks 1..15)
    - 'multi_day': Regular-season games chunked into `slate_span_days`-day windows
    """
    if slate_mode == SurvivorRules.SLATE_MODE_PERIOD:
        return _sync_period_slates(season)
    if slate_mode == SurvivorRules.SLATE_MODE_MULTI_DAY:
        return _sync_multi_day_slates(season, span_days=max(1, int(slate_span_days or 1)))
    return _sync_tournament_daily_slates(season)


def _sync_tournament_daily_slates(season: Season) -> int:
    games = list(
        Game.objects.filter(season=season, tournament__iexact="NCAA")
        .select_related("period")
        .order_by("kickoff", "id")
    )
    if not games:
        return 0

    games_by_date: Dict[date, List[Game]] = defaultdict(list)
    for g in games:
        local_dt = timezone.localtime(g.kickoff, EASTERN_TZ)
        games_by_date[local_dt.date()].append(g)

    sorted_dates = sorted(games_by_date.keys())

    round_dates: Dict[str, List[date]] = defaultdict(list)
    date_round: Dict[date, str] = {}
    for d in sorted_dates:
        r_label = _primary_round_label(games_by_date[d])
        date_round[d] = r_label
        round_dates[r_label.lower()].append(d)

    synced = 0
    for idx, play_date in enumerate(sorted_dates, start=1):
        day_games = games_by_date[play_date]
        r_label = date_round[play_date]
        r_key = r_label.lower()
        r_days = round_dates[r_key]
        day_in_round = r_days.index(play_date) + 1
        weekday = play_date.strftime("%a")

        if len(r_days) > 1:
            name = f"{r_label} — Day {day_in_round} ({weekday})"
        else:
            name = f"{r_label} ({weekday})"

        is_first_four = "first four" in r_key or "play-in" in r_key
        is_elite_8 = "elite 8" in r_key or "elite eight" in r_key
        is_e8_day_1 = is_elite_8 and day_in_round == 1 and len(r_days) >= 2
        is_e8_day_2 = is_elite_8 and day_in_round == 2

        start_at, end_at = _day_bounds_et(play_date, 1)
        first_tipoff = min(g.kickoff for g in day_games)

        SurvivorDay.objects.update_or_create(
            season=season,
            slate_kind=SurvivorDay.SLATE_KIND_TOURNAMENT_DAY,
            span_days=1,
            play_date=play_date,
            defaults={
                "period": None,
                "day_number": idx,
                "start_at": start_at,
                "end_at": end_at,
                "name": name,
                "tournament_round": r_label,
                "is_first_four": is_first_four,
                "is_elite_8_day_1": is_e8_day_1,
                "is_elite_8_day_2": is_e8_day_2,
                "first_tipoff": first_tipoff,
            },
        )
        synced += 1

    return synced


def _sync_period_slates(season: Season) -> int:
    periods = list(Period.objects.filter(season=season).order_by("start_at", "number"))
    if not periods:
        return 0

    synced = 0
    for idx, p in enumerate(periods, start=1):
        p_games = Game.objects.filter(season=season, period=p).order_by("kickoff")
        first_game = p_games.first()
        play_date = timezone.localtime(p.start_at, EASTERN_TZ).date()
        SurvivorDay.objects.update_or_create(
            season=season,
            slate_kind=SurvivorDay.SLATE_KIND_PERIOD,
            span_days=1,
            play_date=play_date,
            defaults={
                "period": p,
                "day_number": idx,
                "start_at": p.start_at,
                "end_at": p.end_at,
                "name": p.display_name,
                "tournament_round": p.display_name,
                "is_first_four": False,
                "is_elite_8_day_1": False,
                "is_elite_8_day_2": False,
                "first_tipoff": first_game.kickoff if first_game else p.start_at,
            },
        )
        synced += 1
    return synced


def _sync_multi_day_slates(season: Season, *, span_days: int = 3) -> int:
    span = max(1, span_days)
    games = list(
        Game.objects.filter(season=season)
        .exclude(tournament__iexact="NCAA")
        .order_by("kickoff", "id")
    )
    if not games:
        games = list(Game.objects.filter(season=season).order_by("kickoff", "id"))
    if not games:
        return 0

    first_date = timezone.localtime(games[0].kickoff, EASTERN_TZ).date()
    buckets: Dict[date, List[Game]] = defaultdict(list)
    for g in games:
        g_date = timezone.localtime(g.kickoff, EASTERN_TZ).date()
        offset = (g_date - first_date).days
        window_start = first_date + timedelta(days=(offset // span) * span)
        buckets[window_start].append(g)

    # Remove stale multi_day slates for this exact span only (preserving other pools' spans)
    valid_dates = set(buckets.keys())
    SurvivorDay.objects.filter(
        season=season,
        slate_kind=SurvivorDay.SLATE_KIND_MULTI_DAY,
        span_days=span,
    ).exclude(play_date__in=valid_dates).filter(picks__isnull=True).delete()

    synced = 0
    for idx, window_start in enumerate(sorted(buckets.keys()), start=1):
        w_games = buckets[window_start]
        window_end = window_start + timedelta(days=span - 1)
        start_at, end_at = _day_bounds_et(window_start, span)
        label = (
            f"Slate {idx} ({window_start.strftime('%b %d')})"
            if span == 1
            else f"Slate {idx} ({window_start.strftime('%b %d')}–{window_end.strftime('%b %d')})"
        )
        SurvivorDay.objects.update_or_create(
            season=season,
            slate_kind=SurvivorDay.SLATE_KIND_MULTI_DAY,
            span_days=span,
            play_date=window_start,
            defaults={
                "period": None,
                "day_number": idx,
                "start_at": start_at,
                "end_at": end_at,
                "name": label,
                "tournament_round": label,
                "is_first_four": False,
                "is_elite_8_day_1": False,
                "is_elite_8_day_2": False,
                "first_tipoff": min(g.kickoff for g in w_games),
            },
        )
        synced += 1

    return synced


def get_active_survivor_days(rules: SurvivorRules) -> List[SurvivorDay]:
    qs = SurvivorDay.objects.filter(
        season=rules.season,
        slate_kind=rules.target_slate_kind,
        span_days=rules.target_span_days,
    ).order_by("play_date", "day_number")
    if rules.slate_mode == SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY and not rules.include_first_four:
        qs = qs.filter(is_first_four=False)
    return list(qs)


def get_current_survivor_day(days: List[SurvivorDay], *, now=None) -> Optional[SurvivorDay]:
    """
    Select the currently active or next upcoming SurvivorDay from an ordered list:
    1. Prefer a slate containing `now` within [start_at, end_at] (or matching its
       play_date..play_date+span_days-1 date span in ET when timestamps are unset).
    2. Fall back to the earliest upcoming slate when no slate is currently active.
    3. Fall back to the last slate when all slates have already passed.
    """
    if not days:
        return None
    now = now or timezone.now()
    today_et = timezone.localtime(now, EASTERN_TZ).date()

    for d in days:
        if d.start_at and d.end_at:
            if d.start_at <= now <= d.end_at:
                return d
        else:
            end_date = d.play_date + timedelta(days=max(1, d.span_days) - 1)
            if d.play_date <= today_et <= end_date:
                return d

    for d in days:
        if d.start_at:
            if d.start_at > now:
                return d
        elif d.play_date > today_et:
            return d

    return days[-1]


def is_game_in_survivor_day(game: Game, day: SurvivorDay) -> bool:
    if game.season_id != day.season_id:
        return False
    if day.slate_kind == SurvivorDay.SLATE_KIND_PERIOD:
        if day.period_id and game.period_id == day.period_id:
            return True
        if day.start_at and day.end_at:
            return day.start_at <= game.kickoff <= day.end_at
        return False
    if day.slate_kind == SurvivorDay.SLATE_KIND_MULTI_DAY:
        if day.start_at and day.end_at:
            return day.start_at <= game.kickoff <= day.end_at
        return timezone.localtime(game.kickoff, EASTERN_TZ).date() == day.play_date
    # Tournament daily
    if (game.tournament or "").strip().lower() != "ncaa":
        return False
    return timezone.localtime(game.kickoff, EASTERN_TZ).date() == day.play_date


def get_games_for_survivor_day(day: SurvivorDay) -> List[Game]:
    base_qs = Game.objects.filter(season=day.season).select_related("home_team", "away_team").order_by("kickoff", "id")
    if day.slate_kind == SurvivorDay.SLATE_KIND_PERIOD:
        if day.period_id:
            by_period = list(base_qs.filter(period_id=day.period_id))
            if by_period:
                return by_period
        if day.start_at and day.end_at:
            return list(base_qs.filter(kickoff__range=(day.start_at, day.end_at)))
        return []
    if day.slate_kind == SurvivorDay.SLATE_KIND_MULTI_DAY:
        if day.start_at and day.end_at:
            return list(base_qs.filter(kickoff__range=(day.start_at, day.end_at)))
        return [g for g in base_qs if timezone.localtime(g.kickoff, EASTERN_TZ).date() == day.play_date]
    # Tournament daily
    tourney_games = base_qs.filter(tournament__iexact="NCAA")
    return [g for g in tourney_games if timezone.localtime(g.kickoff, EASTERN_TZ).date() == day.play_date]


def get_pick_lock_time(rules: SurvivorRules, day: SurvivorDay, game: Game):
    if rules.require_pick_before_day_start and day.first_tipoff:
        return day.first_tipoff
    return game.kickoff


def is_pick_locked(rules: SurvivorRules, day: SurvivorDay, game: Game, now=None) -> bool:
    now = now or timezone.now()
    lock_time = get_pick_lock_time(rules, day, game)
    return now >= lock_time


def is_day_covered_by_elite_8_combo(entry: SurvivorEntry, day: SurvivorDay) -> bool:
    """True when `day` is Elite 8 Day 2 and `entry` already covered it via a 2-team Day 1 pick."""
    if day.slate_kind != SurvivorDay.SLATE_KIND_TOURNAMENT_DAY or not day.is_elite_8_day_2:
        return False
    return SurvivorPick.objects.filter(
        entry=entry,
        day__season=day.season,
        day__slate_kind=SurvivorDay.SLATE_KIND_TOURNAMENT_DAY,
        day__is_elite_8_day_1=True,
        covers_next_day=True,
    ).exists()


def get_used_team_ids(entry: SurvivorEntry, *, exclude_day: Optional[SurvivorDay] = None) -> Set[int]:
    qs = SurvivorPick.objects.filter(entry=entry)
    if exclude_day is not None:
        qs = qs.exclude(day=exclude_day)
    return set(qs.values_list("picked_team_id", flat=True))


def _grade_survivor_game_pick(
    game: Game,
    picked_team_id: int,
    *,
    ats_enabled: bool = False,
    force_hooks: bool = False,
) -> Optional[bool]:
    """
    Grade a single SurvivorPick once `game.is_final=True`.
    Returns True (survived), False (strike/loss), or None (push/not final).
    """
    if not game.is_final or game.home_score is None or game.away_score is None:
        return None

    is_home = picked_team_id == game.home_team_id
    is_away = picked_team_id == game.away_team_id
    if not is_home and not is_away:
        return False

    if ats_enabled:
        spread = game.current_home_spread if game.current_home_spread is not None else game.opening_home_spread
        if spread is not None:
            eff_home_spread = apply_force_hook(Decimal(str(spread)), force_hooks)
            adj_home = Decimal(game.home_score) + eff_home_spread
            away_score = Decimal(game.away_score)
            if adj_home == away_score:
                return None  # Push (survives without strike)
            home_covered = adj_home > away_score
            return home_covered if is_home else (not home_covered)

    # Straight-up (or fallback when no spread exists)
    if game.home_score == game.away_score:
        return None
    home_won = game.home_score > game.away_score
    return home_won if is_home else (not home_won)


@transaction.atomic
def submit_survivor_pick(
    entry: SurvivorEntry,
    day: SurvivorDay,
    game: Game,
    picked_team: Team,
    *,
    covers_next_day: bool = False,
    now=None,
) -> SurvivorPick:
    """
    Create or update a SurvivorPick for `entry` on `day`.

    Special March Madness Elite 8 rule:
    - When `day.is_elite_8_day_1` and `rules.allow_elite_8_same_day_combo` is True,
      passing `covers_next_day=True` adds/updates a 2nd pick on a different game
      for Day 1, which satisfies BOTH Elite 8 Day 1 and Elite 8 Day 2.
    """
    now = now or timezone.now()
    rules = get_or_create_survivor_rules(entry.pool, entry.season)

    if not entry.is_alive:
        raise SurvivorValidationError("This survivor entry has already been eliminated.")

    if (
        day.season_id != entry.season_id
        or day.slate_kind != rules.target_slate_kind
        or day.span_days != rules.target_span_days
    ):
        raise SurvivorValidationError("Selected slate does not match this survivor pool's schedule mode.")

    if day.is_first_four and not rules.include_first_four:
        raise SurvivorValidationError("First Four days are not active in this survivor pool.")

    if not is_game_in_survivor_day(game, day):
        raise SurvivorValidationError("Selected game is not scheduled in this survivor slate.")

    if picked_team.pk not in (game.home_team_id, game.away_team_id):
        raise SurvivorValidationError("Selected team is not playing in this game.")

    if is_pick_locked(rules, day, game, now=now):
        raise SurvivorValidationError("This game is already locked.")

    if is_day_covered_by_elite_8_combo(entry, day):
        raise SurvivorValidationError(
            "Elite 8 Day 2 is already covered by your 2-team Elite 8 Day 1 combo pick."
        )

    if covers_next_day:
        if not (
            day.slate_kind == SurvivorDay.SLATE_KIND_TOURNAMENT_DAY
            and day.is_elite_8_day_1
            and rules.allow_elite_8_same_day_combo
        ):
            raise SurvivorValidationError(
                "2-team same-day combo picks are only allowed on Elite 8 Day 1 when enabled in pool rules."
            )
        e8_day_2_picks = SurvivorPick.objects.filter(
            entry=entry,
            day__season=day.season,
            day__slate_kind=SurvivorDay.SLATE_KIND_TOURNAMENT_DAY,
            day__is_elite_8_day_2=True,
        )
        if e8_day_2_picks.exists():
            raise SurvivorValidationError(
                "Remove your Elite 8 Day 2 pick first before using the 2-team Day 1 combo."
            )

    if rules.prevent_team_reuse:
        other_day_used = get_used_team_ids(entry, exclude_day=day)
        if picked_team.pk in other_day_used:
            raise SurvivorValidationError(
                f"You already used {picked_team.name} earlier in this survivor entry."
            )

    existing_day_picks = list(
        SurvivorPick.objects.filter(entry=entry, day=day).select_related("game", "picked_team")
    )

    picked_seed = game.home_seed if picked_team.pk == game.home_team_id else game.away_seed

    if covers_next_day:
        primary_picks = [p for p in existing_day_picks if not p.covers_next_day]
        if not primary_picks:
            raise SurvivorValidationError(
                "Make your first Elite 8 Day 1 pick before adding a 2nd combo pick for Day 2."
            )
        for p in primary_picks:
            if p.game_id == game.pk:
                raise SurvivorValidationError(
                    "Your 2nd Elite 8 combo pick must be from a different game."
                )
            if p.picked_team_id == picked_team.pk:
                raise SurvivorValidationError(
                    f"You already picked {picked_team.name} on this day."
                )

        existing_combo = next((p for p in existing_day_picks if p.covers_next_day), None)
        if existing_combo:
            if is_pick_locked(rules, day, existing_combo.game, now=now):
                raise SurvivorValidationError("Your existing Elite 8 combo pick has already tipped off.")
            existing_combo.game = game
            existing_combo.picked_team = picked_team
            existing_combo.picked_seed = picked_seed
            existing_combo.save(update_fields=["game", "picked_team", "picked_seed", "updated_at"])
            pick = existing_combo
        else:
            pick = SurvivorPick.objects.create(
                entry=entry,
                day=day,
                game=game,
                picked_team=picked_team,
                picked_seed=picked_seed,
                covers_next_day=True,
            )
    else:
        existing_std = [p for p in existing_day_picks if not p.covers_next_day]
        combo_pick = next((p for p in existing_day_picks if p.covers_next_day), None)
        if combo_pick and combo_pick.game_id == game.pk:
            raise SurvivorValidationError(
                "You already used this game for your 2nd Elite 8 combo pick."
            )

        if rules.picks_per_day == 1 and existing_std:
            current = existing_std[0]
            if current.picked_team_id == picked_team.pk and current.game_id == game.pk:
                return current
            if is_pick_locked(rules, day, current.game, now=now):
                raise SurvivorValidationError("Your pick for this slate is already locked.")
            current.game = game
            current.picked_team = picked_team
            current.picked_seed = picked_seed
            current.save(update_fields=["game", "picked_team", "picked_seed", "updated_at"])
            pick = current
        else:
            if any(p.game_id == game.pk for p in existing_std):
                raise SurvivorValidationError("You already picked a team in this game.")
            if len(existing_std) >= rules.picks_per_day:
                unlocked = [p for p in existing_std if not is_pick_locked(rules, day, p.game, now=now)]
                if not unlocked:
                    raise SurvivorValidationError("All picks for this slate are already locked.")
                target = unlocked[-1]
                target.game = game
                target.picked_team = picked_team
                target.picked_seed = picked_seed
                target.save(update_fields=["game", "picked_team", "picked_seed", "updated_at"])
                pick = target
            else:
                pick = SurvivorPick.objects.create(
                    entry=entry,
                    day=day,
                    game=game,
                    picked_team=picked_team,
                    picked_seed=picked_seed,
                    covers_next_day=False,
                )

    grade_and_rank_survivor_pool(entry.pool, entry.season, now=now)
    return pick


@transaction.atomic
def remove_survivor_pick(entry: SurvivorEntry, pick_id: int, *, now=None) -> None:
    now = now or timezone.now()
    rules = get_or_create_survivor_rules(entry.pool, entry.season)
    pick = SurvivorPick.objects.select_related("day", "game").filter(pk=pick_id, entry=entry).first()
    if not pick:
        raise SurvivorValidationError("Pick not found.")
    if is_pick_locked(rules, pick.day, pick.game, now=now):
        raise SurvivorValidationError("Cannot remove a pick after kickoff/tipoff.")
    if not pick.covers_next_day and pick.day.is_elite_8_day_1:
        combo = SurvivorPick.objects.select_related("game").filter(
            entry=entry, day=pick.day, covers_next_day=True
        ).first()
        if combo and is_pick_locked(rules, pick.day, combo.game, now=now):
            raise SurvivorValidationError("Cannot remove your Day 1 pick after your combo game has locked.")
        if combo:
            combo.delete()
    pick.delete()
    grade_and_rank_survivor_pool(entry.pool, entry.season, now=now)


def get_championship_game(season: Season) -> Optional[Game]:
    """Return the NCAA National Championship Game for `season` once matchups are set."""
    champ = (
        Game.objects.filter(
            season=season,
            tournament__iexact="NCAA",
            tournament_round__iexact="Championship",
        )
        .select_related("home_team", "away_team")
        .order_by("kickoff", "id")
        .first()
    )
    if champ:
        return champ
    from cfb.models import BracketSlot

    slot = (
        BracketSlot.objects.filter(season=season, slot_code="CHAMP", game__isnull=False)
        .select_related("game__home_team", "game__away_team")
        .first()
    )
    return slot.game if slot else None


@transaction.atomic
def submit_survivor_championship_tiebreak(
    entry: SurvivorEntry,
    picked_team: Team,
    *,
    now=None,
) -> SurvivorEntry:
    """Save a member's National Championship tiebreaker pick once the Championship matchup is set."""
    now = now or timezone.now()
    rules = get_or_create_survivor_rules(entry.pool, entry.season)
    if not rules.tiebreaker_championship_pick:
        raise SurvivorValidationError("Championship tiebreaker is not enabled for this survivor pool.")

    champ_game = get_championship_game(entry.season)
    if not champ_game:
        raise SurvivorValidationError("The National Championship matchup is not set yet.")
    if now >= champ_game.kickoff:
        raise SurvivorValidationError("The National Championship tiebreaker pick is already locked.")
    if picked_team.pk not in (champ_game.home_team_id, champ_game.away_team_id):
        raise SurvivorValidationError("Selected team is not playing in the National Championship.")

    entry.championship_tiebreak_team = picked_team
    entry.save(update_fields=["championship_tiebreak_team", "updated_at"])
    grade_and_rank_survivor_pool(entry.pool, entry.season, now=now)
    entry.refresh_from_db()
    return entry


def grade_and_rank_survivor_pool(pool: Pool, season: Season, *, now=None) -> int:
    """
    Recompute pick outcomes, strikes, survival, seed totals, championship tiebreakers,
    and leaderboard ranks for all entries in a Survivor pool.

    When `allow_elite_8_same_day_combo` is enabled and both Elite 8 Day 1 & Day 2 exist,
    the two Elite 8 days are evaluated as a single combined Elite 8 period so a Saturday
    loss and a Sunday loss tie on `days_survived` (players have no control over game order).
    """
    now = now or timezone.now()
    rules = get_or_create_survivor_rules(pool, season)
    days = get_active_survivor_days(rules)

    day_all_started: Dict[int, bool] = {}
    for d in days:
        d_games = get_games_for_survivor_day(d)
        if not d_games:
            day_all_started[d.pk] = False
        elif rules.require_pick_before_day_start and d.first_tipoff:
            day_all_started[d.pk] = now >= d.first_tipoff
        else:
            day_all_started[d.pk] = all(now >= g.kickoff for g in d_games)

    e8_day_1 = next((d for d in days if d.is_elite_8_day_1), None)
    e8_day_2 = next((d for d in days if d.is_elite_8_day_2), None)
    combine_elite_8_period = bool(
        rules.slate_mode == SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY
        and rules.allow_elite_8_same_day_combo
        and e8_day_1 is not None
        and e8_day_2 is not None
    )

    champ_game = get_championship_game(season) if rules.tiebreaker_championship_pick else None
    champ_winner_id: Optional[int] = None
    if (
        champ_game
        and champ_game.is_final
        and champ_game.home_score is not None
        and champ_game.away_score is not None
        and champ_game.home_score != champ_game.away_score
    ):
        champ_winner_id = (
            champ_game.home_team_id
            if champ_game.home_score > champ_game.away_score
            else champ_game.away_team_id
        )

    entries = list(
        SurvivorEntry.objects.filter(pool=pool, season=season)
        .select_related("user", "championship_tiebreak_team")
        .prefetch_related("picks__game", "picks__day")
    )
    if not entries:
        return 0

    for entry in entries:
        picks_by_day: Dict[int, List[SurvivorPick]] = defaultdict(list)
        picks_to_update: List[SurvivorPick] = []
        highest_seed = 0
        seed_total = 0

        for pick in entry.picks.all():
            picks_by_day[pick.day_id].append(pick)
            if pick.picked_seed and pick.picked_seed > highest_seed:
                highest_seed = pick.picked_seed
            outcome = _grade_survivor_game_pick(
                pick.game,
                pick.picked_team_id,
                ats_enabled=rules.against_the_spread_enabled,
                force_hooks=rules.force_hooks,
            )
            if pick.is_correct != outcome:
                pick.is_correct = outcome
                picks_to_update.append(pick)
            if pick.picked_seed and pick.game.is_final and outcome is True:
                seed_total += int(pick.picked_seed)

        if picks_to_update:
            SurvivorPick.objects.bulk_update(picks_to_update, ["is_correct"])

        strikes = 0
        days_survived = 0
        eliminated_on_day: Optional[SurvivorDay] = None

        for d in days:
            if eliminated_on_day is not None:
                break

            # Combined Elite 8 period (Sat + Sun graded together as one period)
            if combine_elite_8_period and d.pk == e8_day_1.pk:
                d1_picks = picks_by_day.get(e8_day_1.pk, [])
                d1_std = [p for p in d1_picks if not p.covers_next_day]
                d1_combo = [p for p in d1_picks if p.covers_next_day]
                d2_picks = [p for p in picks_by_day.get(e8_day_2.pk, []) if not p.covers_next_day]

                if d1_combo:
                    all_e8_picks = d1_std + d1_combo
                    losses = sum(1 for p in all_e8_picks if p.is_correct is False)
                    if losses:
                        strikes += losses
                    if rules.auto_eliminate_missed_day and day_all_started.get(e8_day_1.pk) and len(all_e8_picks) < 2:
                        strikes += 1
                    if strikes >= rules.strikes_allowed:
                        eliminated_on_day = e8_day_1
                        continue
                    wins = sum(1 for p in all_e8_picks if p.game.is_final and p.is_correct is not False)
                    if len(all_e8_picks) >= 2 and wins == len(all_e8_picks):
                        days_survived += 2
                    elif rules.strikes_allowed > 1 and wins > 0:
                        days_survived += wins
                else:
                    d1_losses = sum(1 for p in d1_std if p.is_correct is False)
                    d1_missed = (
                        rules.auto_eliminate_missed_day
                        and day_all_started.get(e8_day_1.pk)
                        and len(d1_std) < rules.picks_per_day
                    )
                    strikes += d1_losses + (1 if d1_missed else 0)
                    if strikes >= rules.strikes_allowed:
                        # Saturday elimination ends the combined Elite 8 period with no bonus days_survived
                        eliminated_on_day = e8_day_1
                        continue

                    d2_losses = sum(1 for p in d2_picks if p.is_correct is False)
                    d2_missed = (
                        rules.auto_eliminate_missed_day
                        and day_all_started.get(e8_day_2.pk)
                        and len(d2_picks) < rules.picks_per_day
                    )
                    strikes += d2_losses + (1 if d2_missed else 0)
                    if strikes >= rules.strikes_allowed:
                        # Sunday elimination ties Saturday elimination on days_survived since both days form one period
                        eliminated_on_day = e8_day_2
                        continue

                    d1_survived = len(d1_std) >= rules.picks_per_day and all(
                        p.game.is_final and p.is_correct is not False for p in d1_std
                    )
                    d2_survived = len(d2_picks) >= rules.picks_per_day and all(
                        p.game.is_final and p.is_correct is not False for p in d2_picks
                    )
                    if d1_survived and d2_survived:
                        days_survived += 2
                    elif rules.strikes_allowed > 1 and (d1_survived or d2_survived):
                        days_survived += int(d1_survived) + int(d2_survived)
                continue

            if combine_elite_8_period and d.pk == e8_day_2.pk:
                # Already evaluated together with Elite 8 Day 1 above
                continue

            d_picks = picks_by_day.get(d.pk, [])
            std_picks = [p for p in d_picks if not p.covers_next_day]

            losses = sum(1 for p in std_picks if p.is_correct is False)
            if losses:
                strikes += losses
                if strikes >= rules.strikes_allowed:
                    eliminated_on_day = d
                    continue

            if len(std_picks) >= rules.picks_per_day:
                if all(p.game.is_final and p.is_correct is not False for p in std_picks):
                    days_survived += 1
            elif rules.auto_eliminate_missed_day and day_all_started.get(d.pk):
                strikes += 1
                if strikes >= rules.strikes_allowed:
                    eliminated_on_day = d

        entry.strikes = strikes
        entry.is_alive = strikes < rules.strikes_allowed
        entry.eliminated_on_day = eliminated_on_day if not entry.is_alive else None
        entry.days_survived = days_survived
        entry.highest_seed_picked = highest_seed
        entry.seed_total = seed_total
        if champ_winner_id is not None and entry.championship_tiebreak_team_id:
            entry.championship_tiebreak_correct = entry.championship_tiebreak_team_id == champ_winner_id
        else:
            entry.championship_tiebreak_correct = None

    def _rank_signature(e: SurvivorEntry):
        eff_strikes = e.strikes if e.is_alive else min(e.strikes, rules.strikes_allowed)
        sig_parts: List[Any] = [
            0 if e.is_alive else 1,
            -e.days_survived,
            eff_strikes,
        ]
        tb_order = (
            ("seed", "natty")
            if rules.tiebreaker_order == SurvivorRules.TB_ORDER_SEED_THEN_NATTY
            else ("natty", "seed")
        )
        for tb in tb_order:
            if tb == "natty" and rules.tiebreaker_championship_pick and champ_winner_id is not None:
                sig_parts.append(0 if e.championship_tiebreak_correct is True else 1)
            elif tb == "seed" and rules.tiebreaker_seed_total:
                sig_parts.append(-e.seed_total)
        return tuple(sig_parts)

    entries.sort(key=lambda e: (_rank_signature(e), e.pk))
    prev_sig = None
    current_rank = 0
    for idx, entry in enumerate(entries, start=1):
        sig = _rank_signature(entry)
        if sig != prev_sig:
            current_rank = idx
            prev_sig = sig
        entry.rank = current_rank

    SurvivorEntry.objects.bulk_update(
        entries,
        [
            "strikes",
            "is_alive",
            "eliminated_on_day",
            "days_survived",
            "highest_seed_picked",
            "seed_total",
            "championship_tiebreak_correct",
            "rank",
        ],
    )
    return len(entries)


def handle_game_finalized_for_survivor(game: Game) -> None:
    """Sync slates as needed and re-grade all Survivor pools for the finalized game's sport/season."""
    if not game.season_id:
        return
    survivor_pools = list(
        Pool.objects.filter(
            sport=game.season.sport,
            pool_type=Pool.POOL_TYPE_SURVIVOR,
        )
    )
    if not survivor_pools:
        return

    if (game.tournament or "").strip().lower() == "ncaa":
        build_or_sync_survivor_days(game.season, slate_mode=SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY)

    for pool in survivor_pools:
        grade_and_rank_survivor_pool(pool, game.season)
