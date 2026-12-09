"""
March Madness Daily Survivor pool engine.

Rules modeled specifically for March Madness:
- One team per tournament day (default) without repeating any team across an entry.
- Optional Elite 8 same-day 2-team combo: on Elite 8 Day 1, a player may pick 2 teams
  (from 2 different games) to cover BOTH Elite 8 Day 1 and Elite 8 Day 2 (since the
  4 Elite 8 games are split 2 per day). Both teams must win to advance through both days.
- Configurable strikes/lives, ATS grading (with force_hooks & straight-up fallback),
  First Four inclusion, pick lock behavior, missed-day auto-elimination, and max entries.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from cfb.models import (
    Game,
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
    rules, _ = SurvivorRules.objects.get_or_create(
        pool=pool,
        season=season,
        defaults={"league": pool.league},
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


@transaction.atomic
def build_or_sync_survivor_days(season: Season) -> int:
    """
    Build or refresh SurvivorDay rows from NCAA Tournament games in `season`,
    grouped by US Eastern play date. Automatically tags First Four and Elite 8 Day 1 / Day 2.
    """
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

    # Track how many days each round spans so names read e.g. "Round of 64 — Day 1 (Thu)"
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

        first_tipoff = min(g.kickoff for g in day_games)

        SurvivorDay.objects.update_or_create(
            season=season,
            play_date=play_date,
            defaults={
                "day_number": idx,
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


def get_active_survivor_days(rules: SurvivorRules) -> List[SurvivorDay]:
    qs = SurvivorDay.objects.filter(season=rules.season).order_by("play_date", "day_number")
    if not rules.include_first_four:
        qs = qs.filter(is_first_four=False)
    return list(qs)


def get_games_for_survivor_day(day: SurvivorDay) -> List[Game]:
    games = (
        Game.objects.filter(season=day.season, tournament__iexact="NCAA")
        .select_related("home_team", "away_team")
        .order_by("kickoff", "id")
    )
    return [
        g for g in games if timezone.localtime(g.kickoff, EASTERN_TZ).date() == day.play_date
    ]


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
    if not day.is_elite_8_day_2:
        return False
    return SurvivorPick.objects.filter(
        entry=entry,
        day__season=day.season,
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

    if day.is_first_four and not rules.include_first_four:
        raise SurvivorValidationError("First Four days are not active in this survivor pool.")

    if timezone.localtime(game.kickoff, EASTERN_TZ).date() != day.play_date:
        raise SurvivorValidationError("Selected game is not scheduled on this tournament day.")

    if picked_team.pk not in (game.home_team_id, game.away_team_id):
        raise SurvivorValidationError("Selected team is not playing in this game.")

    if is_pick_locked(rules, day, game, now=now):
        raise SurvivorValidationError("This game is already locked.")

    if is_day_covered_by_elite_8_combo(entry, day):
        raise SurvivorValidationError(
            "Elite 8 Day 2 is already covered by your 2-team Elite 8 Day 1 combo pick."
        )

    if covers_next_day:
        if not (day.is_elite_8_day_1 and rules.allow_elite_8_same_day_combo):
            raise SurvivorValidationError(
                "2-team same-day combo picks are only allowed on Elite 8 Day 1 when enabled in pool rules."
            )
        # Ensure user doesn't already have an Elite 8 Day 2 pick locked or entered
        e8_day_2_picks = SurvivorPick.objects.filter(
            entry=entry,
            day__season=day.season,
            day__is_elite_8_day_2=True,
        )
        if e8_day_2_picks.exists():
            raise SurvivorValidationError(
                "Remove your Elite 8 Day 2 pick first before using the 2-team Day 1 combo."
            )

    # Check team reuse across other days (and other slot on same day)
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
        # Must not duplicate the primary Day 1 pick's team or game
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
        # Standard pick slot for the day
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
                raise SurvivorValidationError("Your pick for this day is already locked.")
            current.game = game
            current.picked_team = picked_team
            current.picked_seed = picked_seed
            current.save(update_fields=["game", "picked_team", "picked_seed", "updated_at"])
            pick = current
        else:
            if any(p.game_id == game.pk for p in existing_std):
                raise SurvivorValidationError("You already picked a team in this game.")
            if len(existing_std) >= rules.picks_per_day:
                # Replace the latest unlocked standard pick
                unlocked = [p for p in existing_std if not is_pick_locked(rules, day, p.game, now=now)]
                if not unlocked:
                    raise SurvivorValidationError("All picks for this day are already locked.")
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
        raise SurvivorValidationError("Cannot remove a pick after tipoff.")
    # If removing the primary Elite 8 Day 1 pick, also drop any combo pick if unlocked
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


def grade_and_rank_survivor_pool(pool: Pool, season: Season, *, now=None) -> int:
    """
    Recompute pick outcomes, strikes, survival, and leaderboard ranks for all entries
    in a March Madness Survivor pool.
    """
    now = now or timezone.now()
    rules = get_or_create_survivor_rules(pool, season)
    days = get_active_survivor_days(rules)

    # Pre-fetch games per day to detect missed days
    day_all_started: Dict[int, bool] = {}
    for d in days:
        d_games = get_games_for_survivor_day(d)
        if not d_games:
            day_all_started[d.pk] = False
        elif rules.require_pick_before_day_start and d.first_tipoff:
            day_all_started[d.pk] = now >= d.first_tipoff
        else:
            day_all_started[d.pk] = all(now >= g.kickoff for g in d_games)

    entries = list(
        SurvivorEntry.objects.filter(pool=pool, season=season)
        .select_related("user")
        .prefetch_related("picks__game", "picks__day")
    )
    if not entries:
        return 0

    for entry in entries:
        picks_by_day: Dict[int, List[SurvivorPick]] = defaultdict(list)
        picks_to_update: List[SurvivorPick] = []
        highest_seed = 0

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

        if picks_to_update:
            SurvivorPick.objects.bulk_update(picks_to_update, ["is_correct"])

        strikes = 0
        days_survived = 0
        eliminated_on_day: Optional[SurvivorDay] = None
        elite_8_day_2_covered_by_combo = False
        elite_8_combo_survived = False

        for d in days:
            if eliminated_on_day is not None:
                break

            d_picks = picks_by_day.get(d.pk, [])
            std_picks = [p for p in d_picks if not p.covers_next_day]
            combo_picks = [p for p in d_picks if p.covers_next_day]

            if d.is_elite_8_day_2 and elite_8_day_2_covered_by_combo:
                # Satisfied by Day 1 2-team combo!
                if elite_8_combo_survived:
                    days_survived += 1
                continue

            if d.is_elite_8_day_1 and combo_picks and rules.allow_elite_8_same_day_combo:
                elite_8_day_2_covered_by_combo = True
                # Both Day 1 picks count for the 2-day Elite 8 span
                all_picks = std_picks + combo_picks
                losses = sum(1 for p in all_picks if p.is_correct is False)
                if losses:
                    strikes += losses
                    if strikes >= rules.strikes_allowed:
                        eliminated_on_day = d
                        continue
                # Both picks must be finalized (non-loss) to credit both days survived
                if len(all_picks) >= 2 and all(p.game.is_final and p.is_correct is not False for p in all_picks):
                    days_survived += 1
                    elite_8_combo_survived = True
                elif rules.auto_eliminate_missed_day and day_all_started.get(d.pk) and len(all_picks) < 2:
                    strikes += 1
                    if strikes >= rules.strikes_allowed:
                        eliminated_on_day = d
                continue

            # Standard day grading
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

    entries.sort(
        key=lambda e: (
            0 if e.is_alive else 1,
            -e.days_survived,
            e.strikes,
            -e.highest_seed_picked,
            e.pk,
        )
    )
    prev_sig = None
    current_rank = 0
    for idx, entry in enumerate(entries, start=1):
        sig = (entry.is_alive, entry.days_survived, entry.strikes, entry.highest_seed_picked)
        if sig != prev_sig:
            current_rank = idx
            prev_sig = sig
        entry.rank = current_rank

    SurvivorEntry.objects.bulk_update(
        entries,
        ["strikes", "is_alive", "eliminated_on_day", "days_survived", "highest_seed_picked", "rank"],
    )
    return len(entries)


def handle_game_finalized_for_survivor(game: Game) -> None:
    """Sync SurvivorDays and re-grade all Survivor pools when an NCAA tournament game ends."""
    if not game.season_id:
        return
    if (game.tournament or "").strip().lower() != "ncaa":
        return
    survivor_pools = list(
        Pool.objects.filter(
            sport=game.season.sport,
            pool_type=Pool.POOL_TYPE_SURVIVOR,
        )
    )
    if not survivor_pools:
        return
    build_or_sync_survivor_days(game.season)
    for pool in survivor_pools:
        grade_and_rank_survivor_pool(pool, game.season)
