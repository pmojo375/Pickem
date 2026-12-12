"""
March Madness Bracket Challenge engine.

Handles:
- Building & syncing the 63-slot NCAA Tournament bracket tree per CBB Season
- Matching real NCAA Tournament Game rows (R64 -> Championship, excluding First Four)
- Locking round spreads for ATS Bracket Challenge mode (with straight-up fallback)
- Validating & saving member bracket picks + championship total-points tiebreaker
- Grading & ranking entries (points per round, upset bonuses, eliminated picks,
  max possible points, tiebreaker diff)
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from django.db import transaction
from django.utils import timezone

from cfb.models import (
    BracketEntry,
    BracketPick,
    BracketRules,
    BracketSlot,
    Game,
    Pool,
    Season,
    Team,
)

logger = logging.getLogger(__name__)

# Standard NCAA 4-region layout (East vs West -> FF-1, South vs Midwest -> FF-2)
STANDARD_REGIONS: Tuple[Tuple[str, str], ...] = (
    ("East", "E"),
    ("West", "W"),
    ("South", "S"),
    ("Midwest", "MW"),
)

# Standard NCAA bracket pod order within each region (Round of 64)
R64_SEED_PAIRS: Tuple[Tuple[int, int], ...] = (
    (1, 16),
    (8, 9),
    (5, 12),
    (4, 13),
    (6, 11),
    (3, 14),
    (7, 10),
    (2, 15),
)

ROUND_NAME_TO_NUMBER: Dict[str, int] = {
    "round of 64": 1,
    "1st round": 1,
    "first round": 1,
    "round of 32": 2,
    "2nd round": 2,
    "second round": 2,
    "sweet 16": 3,
    "regional semifinal": 3,
    "elite 8": 4,
    "elite eight": 4,
    "regional final": 4,
    "final four": 5,
    "national semifinal": 5,
    "championship": 6,
    "national championship": 6,
}

ROUND_CODES: Dict[int, str] = {
    1: "R64",
    2: "R32",
    3: "S16",
    4: "E8",
    5: "FF",
    6: "CHAMP",
}


class BracketValidationError(ValueError):
    """Raised when a bracket submission violates rules or lock timing."""


def apply_force_hook(spread: Decimal, force_hooks: bool) -> Decimal:
    """Convert whole-number spreads to half-point hooks when force_hooks is enabled."""
    if not force_hooks:
        return spread
    if spread == spread.to_integral_value():
        if spread < 0:
            return spread - Decimal("0.5")
        if spread > 0:
            return spread + Decimal("0.5")
        return Decimal("-0.5")
    return spread


def _top_spread_from_game(game: Game, top_team_id: Optional[int]) -> Optional[Decimal]:
    """Return the game's spread from top_team's perspective (negative = top_team favored)."""
    spread = game.current_home_spread if game.current_home_spread is not None else game.opening_home_spread
    if spread is None or not top_team_id:
        return None
    if game.home_team_id == top_team_id:
        return Decimal(str(spread))
    if game.away_team_id == top_team_id:
        return -Decimal(str(spread))
    return None


def _straight_up_winner(game: Game) -> Optional[Team]:
    if not game.is_final or game.home_score is None or game.away_score is None:
        return None
    if game.home_score > game.away_score:
        return game.home_team
    if game.away_score > game.home_score:
        return game.away_team
    return None


def _ats_winner_team_id(
    slot: BracketSlot,
    game: Game,
    *,
    force_hooks: bool = False,
) -> Tuple[Optional[int], bool]:
    """
    Determine ATS winner for a final bracket game.
    Returns (winner_team_id_or_None_for_push, used_spread).
    Falls back to straight-up winner if no spread is posted.
    """
    if not game.is_final or game.home_score is None or game.away_score is None:
        return None, False

    top_spread = slot.locked_top_spread
    if top_spread is None:
        top_spread = _top_spread_from_game(game, slot.top_team_id)

    if top_spread is None or not slot.top_team_id or not slot.bottom_team_id:
        winner = _straight_up_winner(game)
        return (winner.pk if winner else None), False

    if game.home_team_id == slot.top_team_id:
        top_score = Decimal(game.home_score)
        bottom_score = Decimal(game.away_score)
    elif game.away_team_id == slot.top_team_id:
        top_score = Decimal(game.away_score)
        bottom_score = Decimal(game.home_score)
    else:
        winner = _straight_up_winner(game)
        return (winner.pk if winner else None), False

    effective_spread = apply_force_hook(Decimal(str(top_spread)), force_hooks)
    adjusted_top = top_score + effective_spread
    if adjusted_top > bottom_score:
        return slot.top_team_id, True
    if adjusted_top < bottom_score:
        return slot.bottom_team_id, True
    return None, True  # Push


def ensure_bracket_tree(
    season: Season,
    *,
    ff_pairings: Optional[Dict[str, Tuple[str, str]]] = None,
) -> Dict[str, BracketSlot]:
    """
    Ensure all 63 BracketSlot rows exist and are wired via next_slot/next_slot_side
    for `season`. Safe to call repeatedly (idempotent).

    `ff_pairings` optionally maps `"FF-1"` and `"FF-2"` to `(top_region, bottom_region)`
    tuples (e.g. `{"FF-1": ("East", "Midwest"), "FF-2": ("South", "West")}`) to match
    a specific tournament year's rotated Final Four matchups. When omitted, any
    already-configured E8 -> FF wiring is preserved.
    """
    existing = {
        s.slot_code: s
        for s in BracketSlot.objects.filter(season=season).select_related(
            "top_team", "bottom_team", "winner", "game", "next_slot"
        )
    }

    def _get_or_create(code: str, round_num: int, region: str, order: int) -> BracketSlot:
        slot = existing.get(code)
        if slot is None:
            slot = BracketSlot.objects.create(
                season=season,
                slot_code=code,
                round_number=round_num,
                region=region,
                slot_order=order,
            )
            existing[code] = slot
        return slot

    # Build Championship and Final Four first so next_slot references exist
    champ = _get_or_create("CHAMP", 6, "", 1)
    ff1 = _get_or_create("FF-1", 5, "", 1)
    ff2 = _get_or_create("FF-2", 5, "", 2)

    region_ff_target = {
        "East": (ff1, BracketSlot.SIDE_TOP),
        "West": (ff1, BracketSlot.SIDE_BOTTOM),
        "South": (ff2, BracketSlot.SIDE_TOP),
        "Midwest": (ff2, BracketSlot.SIDE_BOTTOM),
    }
    if ff_pairings:
        ff_slots_map = {"FF-1": ff1, "FF-2": ff2}
        for ff_code, pair in ff_pairings.items():
            target_ff = ff_slots_map.get(ff_code)
            if target_ff and len(pair) == 2:
                region_ff_target[pair[0]] = (target_ff, BracketSlot.SIDE_TOP)
                region_ff_target[pair[1]] = (target_ff, BracketSlot.SIDE_BOTTOM)

    wire_updates: List[Tuple[BracketSlot, BracketSlot, str, bool]] = [
        (ff1, champ, BracketSlot.SIDE_TOP, True),
        (ff2, champ, BracketSlot.SIDE_BOTTOM, True),
    ]

    for region_name, prefix in STANDARD_REGIONS:
        e8 = _get_or_create(f"{prefix}-E8-1", 4, region_name, 1)
        ff_slot, ff_side = region_ff_target[region_name]
        # Only overwrite existing E8 -> FF wiring when explicit ff_pairings are passed
        wire_updates.append((e8, ff_slot, ff_side, bool(ff_pairings)))

        s16_slots = [
            _get_or_create(f"{prefix}-S16-1", 3, region_name, 1),
            _get_or_create(f"{prefix}-S16-2", 3, region_name, 2),
        ]
        wire_updates.append((s16_slots[0], e8, BracketSlot.SIDE_TOP, True))
        wire_updates.append((s16_slots[1], e8, BracketSlot.SIDE_BOTTOM, True))

        r32_slots = []
        for idx in range(1, 5):
            r32 = _get_or_create(f"{prefix}-R32-{idx}", 2, region_name, idx)
            r32_slots.append(r32)
            parent = s16_slots[(idx - 1) // 2]
            side = BracketSlot.SIDE_TOP if idx % 2 == 1 else BracketSlot.SIDE_BOTTOM
            wire_updates.append((r32, parent, side, True))

        for idx in range(1, 9):
            r64 = _get_or_create(f"{prefix}-R64-{idx}", 1, region_name, idx)
            parent = r32_slots[(idx - 1) // 2]
            side = BracketSlot.SIDE_TOP if idx % 2 == 1 else BracketSlot.SIDE_BOTTOM
            wire_updates.append((r64, parent, side, True))

    for slot, target, side, force_wire in wire_updates:
        if not force_wire and slot.next_slot_id is not None:
            continue
        if slot.next_slot_id != target.pk or slot.next_slot_side != side:
            slot.next_slot = target
            slot.next_slot_side = side
            slot.save(update_fields=["next_slot", "next_slot_side"])

    return existing


def _game_round_number(game: Game) -> Optional[int]:
    raw = (game.tournament_round or "").strip().lower()
    if raw in ROUND_NAME_TO_NUMBER:
        return ROUND_NAME_TO_NUMBER[raw]
    if game.period_id and game.period and game.period.name:
        period_name = game.period.name.strip().lower()
        if period_name in ROUND_NAME_TO_NUMBER:
            return ROUND_NAME_TO_NUMBER[period_name]
    return None


def _r64_slot_index_for_seeds(seed_a: Optional[int], seed_b: Optional[int]) -> Optional[int]:
    if not seed_a or not seed_b:
        return None
    pair = (min(seed_a, seed_b), max(seed_a, seed_b))
    for idx, expected in enumerate(R64_SEED_PAIRS, start=1):
        if pair == expected:
            return idx
    return None


def _attach_game_to_slot(slot: BracketSlot, game: Game) -> None:
    """Attach a real Game to a BracketSlot, ordering top/bottom by seed (or existing team)."""
    # Determine top vs bottom team ordering
    if slot.round_number == 1:
        # In R64, higher seed (smaller integer, e.g. 1 vs 16) sits on top
        h_seed = game.home_seed
        a_seed = game.away_seed
        if h_seed is not None and a_seed is not None and a_seed < h_seed:
            top_team, top_seed = game.away_team, a_seed
            bottom_team, bottom_seed = game.home_team, h_seed
        else:
            top_team, top_seed = game.home_team, h_seed
            bottom_team, bottom_seed = game.away_team, a_seed
    else:
        # Preserve feeder-propagated top/bottom alignment when available
        if slot.top_team_id == game.away_team_id or slot.bottom_team_id == game.home_team_id:
            top_team, top_seed = game.away_team, game.away_seed or slot.top_seed
            bottom_team, bottom_seed = game.home_team, game.home_seed or slot.bottom_seed
        else:
            top_team, top_seed = game.home_team, game.home_seed or slot.top_seed
            bottom_team, bottom_seed = game.away_team, game.away_seed or slot.bottom_seed

    changed: List[str] = []
    if slot.game_id != game.pk:
        slot.game = game
        changed.append("game")
    if top_team and slot.top_team_id != top_team.pk:
        slot.top_team = top_team
        changed.append("top_team")
    if top_seed is not None and slot.top_seed != top_seed:
        slot.top_seed = top_seed
        changed.append("top_seed")
    if bottom_team and slot.bottom_team_id != bottom_team.pk:
        slot.bottom_team = bottom_team
        changed.append("bottom_team")
    if bottom_seed is not None and slot.bottom_seed != bottom_seed:
        slot.bottom_seed = bottom_seed
        changed.append("bottom_seed")

    # Lock spread on first availability for ATS bracket scoring
    if slot.locked_top_spread is None:
        spread = _top_spread_from_game(game, top_team.pk if top_team else None)
        if spread is not None:
            slot.locked_top_spread = spread
            changed.append("locked_top_spread")

    winner = _straight_up_winner(game)
    if winner and slot.winner_id != winner.pk:
        slot.winner = winner
        changed.append("winner")

    if changed:
        slot.save(update_fields=changed)

    if game.bracket_slot != slot.slot_code:
        Game.objects.filter(pk=game.pk).update(bracket_slot=slot.slot_code)


def _propagate_slot_winner(slot: BracketSlot, slots_by_id: Dict[int, BracketSlot]) -> None:
    """Propagate a decided slot's winner + seed into its parent next_slot."""
    if not slot.winner_id or not slot.next_slot_id:
        return
    parent = slots_by_id.get(slot.next_slot_id)
    if not parent:
        return
    winner_seed = slot.top_seed if slot.winner_id == slot.top_team_id else slot.bottom_seed
    changed: List[str] = []
    if slot.next_slot_side == BracketSlot.SIDE_TOP:
        if parent.top_team_id != slot.winner_id:
            parent.top_team_id = slot.winner_id
            changed.append("top_team")
        if winner_seed is not None and parent.top_seed != winner_seed:
            parent.top_seed = winner_seed
            changed.append("top_seed")
    elif slot.next_slot_side == BracketSlot.SIDE_BOTTOM:
        if parent.bottom_team_id != slot.winner_id:
            parent.bottom_team_id = slot.winner_id
            changed.append("bottom_team")
        if winner_seed is not None and parent.bottom_seed != winner_seed:
            parent.bottom_seed = winner_seed
            changed.append("bottom_seed")
    if changed:
        parent.save(update_fields=changed)


@transaction.atomic
def build_or_sync_bracket_for_season(season: Season) -> Dict[str, int]:
    """
    Build the 63-slot bracket tree for `season` and sync all NCAA Tournament games
    (Round of 64 through Championship, excluding First Four).
    """
    slots_by_code = ensure_bracket_tree(season)
    slots_by_id = {s.pk: s for s in slots_by_code.values()}
    region_prefixes = {name.lower(): prefix for name, prefix in STANDARD_REGIONS}

    tourney_games = list(
        Game.objects.filter(season=season, tournament__iexact="NCAA")
        .select_related("home_team", "away_team", "period")
        .order_by("kickoff", "id")
    )

    games_by_round: Dict[int, List[Game]] = {r: [] for r in range(1, 7)}
    for g in tourney_games:
        r_num = _game_round_number(g)
        if r_num in games_by_round:
            games_by_round[r_num].append(g)

    linked_count = 0

    # Round 1 (Round of 64): match by bracket_slot, or region + seed pair
    for g in games_by_round[1]:
        slot: Optional[BracketSlot] = None
        if g.bracket_slot and g.bracket_slot in slots_by_code:
            slot = slots_by_code[g.bracket_slot]
        else:
            prefix = region_prefixes.get((g.tournament_region or "").strip().lower())
            pod_idx = _r64_slot_index_for_seeds(g.home_seed, g.away_seed)
            if prefix and pod_idx:
                slot = slots_by_code.get(f"{prefix}-R64-{pod_idx}")
        if slot:
            _attach_game_to_slot(slot, g)
            _propagate_slot_winner(slot, slots_by_id)
            linked_count += 1

    # Also propagate any manually set R64 winners
    for slot in slots_by_code.values():
        if slot.round_number == 1 and slot.winner_id:
            _propagate_slot_winner(slot, slots_by_id)

    # Rounds 2..6: match by bracket_slot, or by teams already propagated into the slot
    for round_num in range(2, 7):
        round_slots = [s for s in slots_by_code.values() if s.round_number == round_num]
        for g in games_by_round[round_num]:
            slot = None
            if g.bracket_slot and g.bracket_slot in slots_by_code:
                slot = slots_by_code[g.bracket_slot]
            else:
                g_team_ids = {g.home_team_id, g.away_team_id}
                # Prefer exact two-team match
                for cand in round_slots:
                    cand_ids = {cand.top_team_id, cand.bottom_team_id} - {None}
                    if cand_ids and cand_ids == g_team_ids:
                        slot = cand
                        break
                # Fallback: match by one known team in the right region
                if slot is None:
                    g_region = (g.tournament_region or "").strip().lower()
                    for cand in round_slots:
                        if cand.game_id and cand.game_id != g.pk:
                            continue
                        if g_region and cand.region and cand.region.lower() != g_region:
                            continue
                        cand_ids = {cand.top_team_id, cand.bottom_team_id} - {None}
                        if cand_ids and (cand_ids & g_team_ids):
                            slot = cand
                            break
                # Final fallback for Championship / Final Four if only 1 empty slot remains
                if slot is None and round_num == 6:
                    slot = slots_by_code.get("CHAMP")
                elif slot is None and round_num == 5:
                    for code in ("FF-1", "FF-2"):
                        cand = slots_by_code.get(code)
                        if cand and (cand.game_id is None or cand.game_id == g.pk):
                            slot = cand
                            break

            if slot:
                _attach_game_to_slot(slot, g)
                _propagate_slot_winner(slot, slots_by_id)
                linked_count += 1

        for s in round_slots:
            if s.winner_id:
                _propagate_slot_winner(s, slots_by_id)

    return {"slots": len(slots_by_code), "games_linked": linked_count}


def get_or_create_bracket_rules(pool: Pool, season: Season) -> BracketRules:
    rules, _ = BracketRules.objects.get_or_create(
        pool=pool,
        season=season,
        defaults={"league": pool.league},
    )
    return rules


def get_bracket_lock_time(rules: BracketRules) -> Optional[timezone.datetime]:
    """Return manual lock_at if configured, else earliest Round of 64 tipoff."""
    if rules.lock_at:
        return rules.lock_at
    earliest_r64 = (
        BracketSlot.objects.filter(
            season=rules.season,
            round_number=1,
            game__isnull=False,
        )
        .select_related("game")
        .order_by("game__kickoff")
        .first()
    )
    if earliest_r64 and earliest_r64.game:
        return earliest_r64.game.kickoff
    earliest_game = (
        Game.objects.filter(
            season=rules.season,
            tournament__iexact="NCAA",
            tournament_round__iexact="Round of 64",
        )
        .order_by("kickoff")
        .first()
    )
    return earliest_game.kickoff if earliest_game else None


def is_bracket_locked(rules: BracketRules, now=None) -> bool:
    lock_time = get_bracket_lock_time(rules)
    if lock_time is None:
        return False
    now = now or timezone.now()
    return now >= lock_time


def _compute_eliminated_team_ids(slots: List[BracketSlot]) -> Set[int]:
    """Return all team IDs that have lost a decided real tournament game."""
    eliminated: Set[int] = set()
    for slot in slots:
        if not slot.winner_id:
            continue
        if slot.top_team_id and slot.top_team_id != slot.winner_id:
            eliminated.add(slot.top_team_id)
        if slot.bottom_team_id and slot.bottom_team_id != slot.winner_id:
            eliminated.add(slot.bottom_team_id)
    return eliminated


def _seed_map_from_slots(slots: List[BracketSlot]) -> Dict[int, int]:
    seeds: Dict[int, int] = {}
    for slot in slots:
        if slot.top_team_id and slot.top_seed:
            seeds[slot.top_team_id] = slot.top_seed
        if slot.bottom_team_id and slot.bottom_seed:
            seeds[slot.bottom_team_id] = slot.bottom_seed
    return seeds


def get_tournament_field_teams(season: Season) -> List[Dict[str, Any]]:
    """Return sorted list of tournament teams from Round of 64 slots for Bonus Team selection."""
    r64_slots = (
        BracketSlot.objects.filter(season=season, round_number=1)
        .select_related("top_team", "bottom_team")
        .order_by("region", "slot_order")
    )
    seen: Dict[int, Dict[str, Any]] = {}
    for slot in r64_slots:
        for team, seed in ((slot.top_team, slot.top_seed), (slot.bottom_team, slot.bottom_seed)):
            if team and team.pk not in seen:
                seen[team.pk] = {
                    "id": team.pk,
                    "name": team.name,
                    "seed": seed or 0,
                    "region": slot.region,
                }
    return sorted(seen.values(), key=lambda t: (t["seed"] or 99, t["name"]))


@transaction.atomic
def save_bracket_picks(
    entry: BracketEntry,
    picks_by_slot_code: Dict[str, int],
    *,
    championship_total_points_guess: Optional[int] = None,
    bonus_team_id: Optional[int] = None,
    update_bonus_team: bool = False,
    name: Optional[str] = None,
    submit: bool = True,
    now=None,
) -> BracketEntry:
    """
    Validate and save a member's bracket picks.

    `picks_by_slot_code` maps `slot_code` (e.g. "E-R64-1", "CHAMP") -> `team_id`.
    """
    rules = get_or_create_bracket_rules(entry.pool, entry.season)
    if is_bracket_locked(rules, now=now):
        raise BracketValidationError("Brackets are locked — tournament has already tipped off.")

    slots = list(
        BracketSlot.objects.filter(season=entry.season)
        .select_related("top_team", "bottom_team", "next_slot")
        .order_by("round_number", "region", "slot_order")
    )
    if not slots:
        ensure_bracket_tree(entry.season)
        slots = list(
            BracketSlot.objects.filter(season=entry.season)
            .select_related("top_team", "bottom_team", "next_slot")
            .order_by("round_number", "region", "slot_order")
        )

    slots_by_code = {s.slot_code: s for s in slots}
    feeders_by_slot_id: Dict[int, List[BracketSlot]] = {}
    for s in slots:
        if s.next_slot_id:
            feeders_by_slot_id.setdefault(s.next_slot_id, []).append(s)

    seed_map = _seed_map_from_slots(slots)

    # Validate tree consistency round-by-round (R64 -> Championship)
    validated_picks: Dict[int, int] = {}  # slot.id -> team_id
    for slot in slots:
        raw_tid = picks_by_slot_code.get(slot.slot_code)
        if not raw_tid:
            continue
        try:
            team_id = int(raw_tid)
        except (TypeError, ValueError) as exc:
            raise BracketValidationError(f"Invalid team selection for {slot.slot_code}.") from exc

        if slot.round_number == 1:
            allowed = {slot.top_team_id, slot.bottom_team_id} - {None}
            if allowed and team_id not in allowed:
                raise BracketValidationError(f"Selected team is not in {slot.slot_code}.")
        else:
            feeder_slots = feeders_by_slot_id.get(slot.pk, [])
            allowed: Set[int] = set()
            for feeder in feeder_slots:
                if feeder.pk in validated_picks:
                    allowed.add(validated_picks[feeder.pk])
            # Also permit real teams already placed into this slot (e.g. partial bracket)
            if slot.top_team_id:
                allowed.add(slot.top_team_id)
            if slot.bottom_team_id:
                allowed.add(slot.bottom_team_id)
            if allowed and team_id not in allowed:
                raise BracketValidationError(
                    f"Team picked for {slot.slot_code} must first advance from a prior round."
                )

        validated_picks[slot.pk] = team_id

    # Persist picks (upsert selected, delete cleared)
    existing_picks = {p.slot_id: p for p in entry.picks.all()}
    for slot_id, team_id in validated_picks.items():
        seed = seed_map.get(team_id)
        if slot_id in existing_picks:
            p = existing_picks[slot_id]
            if p.picked_team_id != team_id or p.picked_seed != seed:
                p.picked_team_id = team_id
                p.picked_seed = seed
                p.save(update_fields=["picked_team", "picked_seed", "updated_at"])
        else:
            BracketPick.objects.create(
                entry=entry,
                slot_id=slot_id,
                picked_team_id=team_id,
                picked_seed=seed,
            )

    cleared_slot_ids = set(existing_picks.keys()) - set(validated_picks.keys())
    if cleared_slot_ids:
        BracketPick.objects.filter(entry=entry, slot_id__in=cleared_slot_ids).delete()

    update_fields = ["updated_at"]
    if name is not None and name.strip():
        entry.name = name.strip()[:100]
        update_fields.append("name")
    if championship_total_points_guess is not None:
        entry.championship_total_points_guess = championship_total_points_guess
        update_fields.append("championship_total_points_guess")
    if update_bonus_team or bonus_team_id is not None:
        if bonus_team_id:
            if seed_map and int(bonus_team_id) not in seed_map:
                if not Team.objects.filter(pk=int(bonus_team_id), season=entry.season).exists():
                    raise BracketValidationError("Selected Bonus Team is not in this tournament.")
            entry.bonus_team_id = int(bonus_team_id)
            entry.bonus_team_seed = seed_map.get(int(bonus_team_id))
        else:
            entry.bonus_team = None
            entry.bonus_team_seed = None
        update_fields.extend(["bonus_team", "bonus_team_seed"])
    if submit:
        entry.is_submitted = True
        if entry.submitted_at is None:
            entry.submitted_at = now or timezone.now()
            update_fields.append("submitted_at")
        update_fields.append("is_submitted")
    entry.save(update_fields=update_fields)

    grade_and_rank_bracket_pool(entry.pool, entry.season)
    entry.refresh_from_db()
    return entry


def _compute_upset_bonus(
    rules: BracketRules,
    winner_seed: Optional[int],
    loser_seed: Optional[int],
) -> int:
    if rules.upset_bonus_mode == BracketRules.UPSET_NONE:
        return 0
    if not winner_seed or not loser_seed or winner_seed <= loser_seed:
        return 0
    if rules.upset_bonus_mode == BracketRules.UPSET_FLAT:
        return int(rules.upset_bonus_points or 0)
    if rules.upset_bonus_mode == BracketRules.UPSET_SEED_DIFF:
        return (winner_seed - loser_seed) * int(rules.upset_seed_multiplier or 1)
    return 0


def grade_and_rank_bracket_pool(pool: Pool, season: Season) -> int:
    """
    Grade every BracketPick & BracketEntry in `(pool, season)` and assign ranks.
    Returns number of entries graded.
    """
    rules = get_or_create_bracket_rules(pool, season)
    slots = list(
        BracketSlot.objects.filter(season=season).select_related(
            "top_team", "bottom_team", "winner", "game"
        )
    )
    slots_by_id = {s.pk: s for s in slots}
    eliminated_teams = _compute_eliminated_team_ids(slots)
    seed_map = _seed_map_from_slots(slots)

    # Track real tournament straight-up wins per team for Bonus Team scoring
    team_wins: Dict[int, int] = {}
    team_max_win_round: Dict[int, int] = {}
    for slot in slots:
        if slot.winner_id:
            team_wins[slot.winner_id] = team_wins.get(slot.winner_id, 0) + 1
            if slot.round_number > team_max_win_round.get(slot.winner_id, 0):
                team_max_win_round[slot.winner_id] = slot.round_number

    champ_slot = next((s for s in slots if s.slot_code == "CHAMP"), None)
    champ_actual_total: Optional[int] = None
    if (
        champ_slot
        and champ_slot.game
        and champ_slot.game.is_final
        and champ_slot.game.home_score is not None
        and champ_slot.game.away_score is not None
    ):
        champ_actual_total = champ_slot.game.home_score + champ_slot.game.away_score

    # Pre-compute grading outcome per decided slot
    slot_outcome: Dict[int, Dict[str, Any]] = {}
    for slot in slots:
        is_decided = bool(slot.winner_id or (slot.game and slot.game.is_final))
        if not is_decided:
            continue

        if rules.against_the_spread_enabled and slot.game and slot.game.is_final:
            winning_team_id, used_spread = _ats_winner_team_id(
                slot, slot.game, force_hooks=rules.force_hooks
            )
            is_push = used_spread and winning_team_id is None
        else:
            winning_team_id = slot.winner_id
            is_push = False

        # Determine loser seed for upset bonus calculation
        winner_seed = None
        loser_seed = None
        if winning_team_id:
            if winning_team_id == slot.top_team_id:
                winner_seed = slot.top_seed
                loser_seed = slot.bottom_seed
            elif winning_team_id == slot.bottom_team_id:
                winner_seed = slot.bottom_seed
                loser_seed = slot.top_seed

        slot_outcome[slot.pk] = {
            "winning_team_id": winning_team_id,
            "is_push": is_push,
            "winner_seed": winner_seed,
            "loser_seed": loser_seed,
            "participants": {slot.top_team_id, slot.bottom_team_id} - {None},
        }

    entries = list(
        BracketEntry.objects.filter(pool=pool, season=season)
        .select_related("user", "bonus_team")
        .prefetch_related("picks")
    )
    if not entries:
        return 0

    for entry in entries:
        total_base = 0
        total_upset = 0
        max_possible = 0
        correct = 0
        incorrect = 0
        round_points: Dict[str, int] = {str(r): 0 for r in range(1, 7)}

        picks_to_update: List[BracketPick] = []

        for pick in entry.picks.all():
            slot = slots_by_id.get(pick.slot_id)
            if not slot:
                continue
            r_pts = rules.points_for_round(slot.round_number)
            outcome = slot_outcome.get(slot.pk)
            team_eliminated = pick.picked_team_id in eliminated_teams

            if outcome is not None:
                if outcome["is_push"] and pick.picked_team_id in outcome["participants"]:
                    pick.is_correct = None
                    pick.is_eliminated = team_eliminated
                    pick.base_points_awarded = 0
                    pick.upset_bonus_awarded = 0
                    pick.points_awarded = 0
                elif outcome["winning_team_id"] and pick.picked_team_id == outcome["winning_team_id"]:
                    upset_pts = _compute_upset_bonus(
                        rules, outcome["winner_seed"], outcome["loser_seed"]
                    )
                    pick.is_correct = True
                    pick.is_eliminated = False
                    pick.base_points_awarded = r_pts
                    pick.upset_bonus_awarded = upset_pts
                    pick.points_awarded = r_pts + upset_pts
                    total_base += r_pts
                    total_upset += upset_pts
                    max_possible += r_pts + upset_pts
                    correct += 1
                    round_points[str(slot.round_number)] += r_pts + upset_pts
                else:
                    pick.is_correct = False
                    pick.is_eliminated = True
                    pick.base_points_awarded = 0
                    pick.upset_bonus_awarded = 0
                    pick.points_awarded = 0
                    incorrect += 1
            else:
                # Undecided slot
                pick.is_correct = None
                pick.is_eliminated = team_eliminated
                pick.base_points_awarded = 0
                pick.upset_bonus_awarded = 0
                pick.points_awarded = 0
                if not team_eliminated:
                    max_possible += r_pts

            picks_to_update.append(pick)

        if picks_to_update:
            BracketPick.objects.bulk_update(
                picks_to_update,
                [
                    "is_correct",
                    "is_eliminated",
                    "base_points_awarded",
                    "upset_bonus_awarded",
                    "points_awarded",
                ],
            )

        # Bonus Team scoring: earn bonus_team_seed points for each tournament win
        bonus_team_pts = 0
        if rules.bonus_team_enabled and entry.bonus_team_id:
            b_seed = int(entry.bonus_team_seed or seed_map.get(entry.bonus_team_id) or 0)
            if b_seed and entry.bonus_team_seed != b_seed:
                entry.bonus_team_seed = b_seed
            b_wins = team_wins.get(entry.bonus_team_id, 0)
            bonus_team_pts = b_seed * b_wins
            max_possible += bonus_team_pts
            if entry.bonus_team_id not in eliminated_teams:
                remaining_wins = max(0, 6 - team_max_win_round.get(entry.bonus_team_id, 0))
                max_possible += remaining_wins * b_seed

        tiebreak_diff = None
        if (
            rules.tiebreaker_enabled
            and champ_actual_total is not None
            and entry.championship_total_points_guess is not None
        ):
            tiebreak_diff = abs(entry.championship_total_points_guess - champ_actual_total)

        entry.base_points = total_base
        entry.upset_bonus_points = total_upset
        entry.bonus_team_points = bonus_team_pts
        entry.points = total_base + total_upset + bonus_team_pts
        entry.max_possible_points = max_possible
        entry.correct_picks = correct
        entry.incorrect_picks = incorrect
        entry.round_points = round_points
        entry.tiebreak_diff = tiebreak_diff

    # Sort & assign ranks (ties share rank when points & tiebreak match)
    def _sort_key(e: BracketEntry):
        tb = e.tiebreak_diff if (rules.tiebreaker_enabled and e.tiebreak_diff is not None) else 10**9
        return (
            -e.points,
            tb,
            -e.round_points.get("6", 0),
            -e.round_points.get("5", 0),
            -e.max_possible_points,
            e.submitted_at or timezone.now(),
            e.pk,
        )

    entries.sort(key=_sort_key)
    prev_rank_sig = None
    current_rank = 0
    for idx, entry in enumerate(entries, start=1):
        tb = entry.tiebreak_diff if (rules.tiebreaker_enabled and entry.tiebreak_diff is not None) else None
        sig = (entry.points, tb)
        if sig != prev_rank_sig:
            current_rank = idx
            prev_rank_sig = sig
        entry.rank = current_rank

    BracketEntry.objects.bulk_update(
        entries,
        [
            "base_points",
            "upset_bonus_points",
            "bonus_team_seed",
            "bonus_team_points",
            "points",
            "max_possible_points",
            "correct_picks",
            "incorrect_picks",
            "round_points",
            "tiebreak_diff",
            "rank",
        ],
    )
    return len(entries)


def handle_game_finalized_for_brackets(game: Game) -> None:
    """Sync bracket tree and re-score all Bracket Challenge pools when a CBB tournament game ends."""
    if not game.season_id:
        return
    if (game.tournament or "").strip().lower() != "ncaa" and not game.bracket_slot:
        return
    bracket_pools = list(
        Pool.objects.filter(
            sport=game.season.sport,
            pool_type=Pool.POOL_TYPE_BRACKET,
        )
    )
    if not bracket_pools and not BracketSlot.objects.filter(season=game.season).exists():
        return

    build_or_sync_bracket_for_season(game.season)
    for pool in bracket_pools:
        grade_and_rank_bracket_pool(pool, game.season)


def build_bracket_display_context(
    season: Season,
    *,
    entry: Optional[BracketEntry] = None,
    rules: Optional[BracketRules] = None,
) -> Dict[str, Any]:
    """
    Build structured region/round data + JSON payload for the interactive bracket UI.
    """
    ensure_bracket_tree(season)
    slots = list(
        BracketSlot.objects.filter(season=season)
        .select_related("top_team", "bottom_team", "winner", "game", "next_slot")
        .order_by("round_number", "region", "slot_order")
    )
    picks_by_slot_id: Dict[int, BracketPick] = {}
    if entry is not None:
        picks_by_slot_id = {
            p.slot_id: p
            for p in entry.picks.select_related("picked_team").all()
        }

    def _serialize_team(team: Optional[Team], seed: Optional[int]) -> Optional[Dict[str, Any]]:
        if not team:
            return None
        return {
            "id": team.pk,
            "name": team.name,
            "abbreviation": team.abbreviation or team.name[:4].upper(),
            "seed": seed,
            "logo_url": team.logo_url or "",
            "record_wins": team.record_wins or 0,
            "record_losses": team.record_losses or 0,
        }

    slots_payload: Dict[str, Dict[str, Any]] = {}
    regions: Dict[str, Dict[int, List[Dict[str, Any]]]] = {
        name: {1: [], 2: [], 3: [], 4: []} for name, _ in STANDARD_REGIONS
    }
    final_four_slots: List[Dict[str, Any]] = []
    champ_slot_data: Optional[Dict[str, Any]] = None

    for slot in slots:
        pick = picks_by_slot_id.get(slot.pk)
        spread = slot.locked_top_spread
        if spread is None and slot.game:
            spread = _top_spread_from_game(slot.game, slot.top_team_id)

        top_score = None
        bottom_score = None
        is_final = False
        if slot.game:
            is_final = slot.game.is_final
            if slot.game.home_team_id == slot.top_team_id:
                top_score = slot.game.home_score
                bottom_score = slot.game.away_score
            elif slot.game.away_team_id == slot.top_team_id:
                top_score = slot.game.away_score
                bottom_score = slot.game.home_score

        slot_data = {
            "id": slot.pk,
            "slot_code": slot.slot_code,
            "round_number": slot.round_number,
            "round_name": slot.round_name,
            "region": slot.region,
            "slot_order": slot.slot_order,
            "next_slot_code": slot.next_slot.slot_code if slot.next_slot else "",
            "next_slot_side": slot.next_slot_side,
            "top_team": _serialize_team(slot.top_team, slot.top_seed),
            "bottom_team": _serialize_team(slot.bottom_team, slot.bottom_seed),
            "top_score": top_score,
            "bottom_score": bottom_score,
            "is_final": is_final,
            "winner_id": slot.winner_id,
            "locked_top_spread": float(spread) if spread is not None else None,
            "picked_team": _serialize_team(pick.picked_team, pick.picked_seed) if pick else None,
            "is_correct": pick.is_correct if pick else None,
            "is_eliminated": pick.is_eliminated if pick else False,
            "points_awarded": pick.points_awarded if pick else 0,
            "upset_bonus_awarded": pick.upset_bonus_awarded if pick else 0,
            "round_points_value": rules.points_for_round(slot.round_number) if rules else 0,
        }
        slots_payload[slot.slot_code] = slot_data

        if slot.region in regions and slot.round_number in (1, 2, 3, 4):
            regions[slot.region][slot.round_number].append(slot_data)
        elif slot.round_number == 5:
            final_four_slots.append(slot_data)
        elif slot.round_number == 6:
            champ_slot_data = slot_data

    r64_populated = sum(
        1 for s in slots if s.round_number == 1 and s.top_team_id and s.bottom_team_id
    )

    ff_regions = {
        ("FF-1", BracketSlot.SIDE_TOP): "East",
        ("FF-1", BracketSlot.SIDE_BOTTOM): "West",
        ("FF-2", BracketSlot.SIDE_TOP): "South",
        ("FF-2", BracketSlot.SIDE_BOTTOM): "Midwest",
    }
    for slot in slots:
        if slot.round_number == 4 and slot.region and slot.next_slot and slot.next_slot.slot_code in ("FF-1", "FF-2"):
            ff_regions[(slot.next_slot.slot_code, slot.next_slot_side)] = slot.region

    return {
        "slots_payload": slots_payload,
        "regions": [
            {
                "name": name,
                "prefix": prefix,
                "rounds": [
                    {
                        "number": r,
                        "label": BracketSlot.ROUND_LABELS[r],
                        "points": rules.points_for_round(r) if rules else 0,
                        "slots": regions[name][r],
                    }
                    for r in (1, 2, 3, 4)
                ],
            }
            for name, prefix in STANDARD_REGIONS
        ],
        "final_four_slots": final_four_slots,
        "championship_slot": champ_slot_data,
        "ff1_top_region": ff_regions[("FF-1", BracketSlot.SIDE_TOP)],
        "ff1_bottom_region": ff_regions[("FF-1", BracketSlot.SIDE_BOTTOM)],
        "ff2_top_region": ff_regions[("FF-2", BracketSlot.SIDE_TOP)],
        "ff2_bottom_region": ff_regions[("FF-2", BracketSlot.SIDE_BOTTOM)],
        "r64_populated": r64_populated,
        "total_picks_made": len(picks_by_slot_id),
    }
