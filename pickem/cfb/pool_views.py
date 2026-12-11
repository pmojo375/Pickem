"""
Views for March Madness Bracket Challenge and March Madness Daily Survivor pools.

Unified top-level routes (/picks/, /standings/, /settings/) delegate here whenever
the active Pool has pool_type == 'bracket' or pool_type == 'survivor', keeping the
app navigation seamless across Pick'em, Bracket Challenge, and Survivor.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import (
    BracketEntry,
    BracketRules,
    BracketSlot,
    League,
    LeagueMembership,
    Pool,
    Season,
    SurvivorDay,
    SurvivorEntry,
    SurvivorPick,
    SurvivorRules,
    Team,
    Game,
)
from .services.pools.bracket import (
    BracketValidationError,
    build_bracket_display_context,
    build_or_sync_bracket_for_season,
    get_bracket_lock_time,
    get_or_create_bracket_rules,
    get_tournament_field_teams,
    grade_and_rank_bracket_pool,
    is_bracket_locked,
    save_bracket_picks,
)
from .services.pools.survivor import (
    SurvivorValidationError,
    build_or_sync_survivor_days,
    get_active_survivor_days,
    get_championship_game,
    get_current_survivor_day,
    get_games_for_survivor_day,
    get_or_create_survivor_rules,
    get_used_team_ids,
    grade_and_rank_survivor_pool,
    is_day_covered_by_elite_8_combo,
    is_pick_locked,
    remove_survivor_pick,
    submit_survivor_championship_tiebreak,
    submit_survivor_pick,
)

logger = logging.getLogger(__name__)
EASTERN_TZ = ZoneInfo("America/New_York")


def _can_manage_pool(user, pool: Pool) -> bool:
    if user.is_staff:
        return True
    return LeagueMembership.objects.filter(
        league=pool.league,
        user=user,
        role__in=["owner", "admin"],
        is_active=True,
    ).exists()


def _is_active_member(user, league: League) -> bool:
    return LeagueMembership.objects.filter(league=league, user=user, is_active=True).exists()


def _parse_int(val, default: int, *, minimum: int = 0, maximum: int = 1000) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _parse_decimal(val, default: Decimal = Decimal("0.00")) -> Decimal:
    try:
        parsed = Decimal(str(val).strip())
        return parsed if parsed >= 0 else default
    except (InvalidOperation, TypeError, ValueError, AttributeError):
        return default


def _parse_payout_places(request, default_places=None):
    """Parse place_pct_1, place_pct_2, place_pct_3 inputs into payout_places JSON."""
    places = []
    for place in range(1, 5):
        raw = request.POST.get(f"payout_place_{place}")
        if raw is None or str(raw).strip() == "":
            continue
        pct = _parse_int(raw, 0, minimum=0, maximum=100)
        if pct > 0:
            places.append({"place": place, "pct": pct})
    if places:
        return places
    return default_places or [{"place": 1, "pct": 100}]


def _compute_simple_payouts(entry_fee: Decimal, entry_count: int, payout_places: list) -> Dict[str, Any]:
    pot = (entry_fee or Decimal("0")) * entry_count
    rows = []
    for item in (payout_places or []):
        pct = Decimal(str(item.get("pct", 0)))
        place = item.get("place")
        if pct > 0:
            rows.append({"place": place, "pct": int(pct), "amount": (pot * pct / Decimal("100")).quantize(Decimal("0.01"))})
    return {"pot": pot.quantize(Decimal("0.01")), "entry_count": entry_count, "rows": rows}


def _pool_url(route_name: str, pool: Pool, **extra) -> str:
    params = [f"league_id={pool.league_id}", f"pool_id={pool.id}"]
    for k, v in extra.items():
        if v is not None and v != "":
            params.append(f"{k}={v}")
    return f"{reverse(route_name)}?{'&'.join(params)}"


# ============================================================================
# Home Page Summary Helpers
# ============================================================================


def get_bracket_home_summary(pool: Pool, season: Optional[Season], user) -> Dict[str, Any]:
    if not season:
        return {"has_season": False}
    rules = get_or_create_bracket_rules(pool, season)
    lock_time = get_bracket_lock_time(rules)
    locked = is_bracket_locked(rules)
    entries = list(
        BracketEntry.objects.filter(pool=pool, season=season, user=user)
        .order_by("entry_number")
    )
    total_entries = BracketEntry.objects.filter(pool=pool, season=season).count()
    best_entry = min(entries, key=lambda e: (e.rank or 999999, -e.points)) if entries else None
    picks_count = best_entry.picks.count() if best_entry else 0
    return {
        "has_season": True,
        "rules": rules,
        "lock_time": lock_time,
        "is_locked": locked,
        "user_entries": entries,
        "best_entry": best_entry,
        "picks_count": picks_count,
        "total_entries": total_entries,
    }


def get_survivor_home_summary(pool: Pool, season: Optional[Season], user) -> Dict[str, Any]:
    if not season:
        return {"has_season": False}
    rules = get_or_create_survivor_rules(pool, season)
    days = get_active_survivor_days(rules)
    entries = list(
        SurvivorEntry.objects.filter(pool=pool, season=season, user=user).order_by("entry_number")
    )
    alive_total = SurvivorEntry.objects.filter(pool=pool, season=season, is_alive=True).count()
    total_entries = SurvivorEntry.objects.filter(pool=pool, season=season).count()
    primary_entry = entries[0] if entries else None
    used_count = primary_entry.picks.count() if primary_entry else 0

    now = timezone.now()
    current_day = get_current_survivor_day(days, now=now)
    picked_today = False
    if primary_entry and current_day:
        picked_today = (
            SurvivorPick.objects.filter(entry=primary_entry, day=current_day).exists()
            or is_day_covered_by_elite_8_combo(primary_entry, current_day)
        )

    return {
        "has_season": True,
        "rules": rules,
        "days": days,
        "current_day": current_day,
        "user_entries": entries,
        "primary_entry": primary_entry,
        "used_count": used_count,
        "picked_today": picked_today,
        "alive_total": alive_total,
        "total_entries": total_entries,
    }


# ============================================================================
# March Madness Bracket Challenge Views
# ============================================================================


def render_bracket_picks(request, league: League, user_leagues, pool: Pool, league_pools, season: Optional[Season]):
    if not season:
        return render(
            request,
            "cfb/bracket_picks.html",
            {
                "current_league": league,
                "user_leagues": user_leagues,
                "current_pool": pool,
                "league_pools": league_pools,
                "active_season": None,
                "can_manage_this_league": _can_manage_pool(request.user, pool),
            },
        )

    rules = get_or_create_bracket_rules(pool, season)
    lock_time = get_bracket_lock_time(rules)
    locked = is_bracket_locked(rules)
    can_manage = _can_manage_pool(request.user, pool)

    user_entries = list(
        BracketEntry.objects.filter(pool=pool, season=season, user=request.user).order_by("entry_number")
    )
    if not user_entries and not locked and _is_active_member(request.user, league):
        default_entry = BracketEntry.objects.create(
            pool=pool,
            league=league,
            season=season,
            user=request.user,
            entry_number=1,
            name=f"{request.user.username}'s Bracket",
        )
        user_entries = [default_entry]

    # Resolve which entry we're viewing/editing (other members' brackets only visible once locked)
    requested_entry_id = request.GET.get("entry_id")
    active_entry: Optional[BracketEntry] = None
    viewing_other = False
    if requested_entry_id:
        candidate = BracketEntry.objects.select_related("user").filter(
            pk=requested_entry_id, pool=pool, season=season
        ).first()
        if candidate:
            if candidate.user_id == request.user.id:
                active_entry = candidate
            elif locked:
                active_entry = candidate
                viewing_other = True
            else:
                messages.warning(request, "Other members' brackets are hidden until the tournament locks.")
    if active_entry is None and user_entries:
        active_entry = user_entries[0]

    bracket_ctx = build_bracket_display_context(season, entry=active_entry, rules=rules)
    is_editable = bool(
        active_entry
        and active_entry.user_id == request.user.id
        and not locked
        and _is_active_member(request.user, league)
    )
    can_add_entry = bool(
        not locked
        and _is_active_member(request.user, league)
        and len(user_entries) < rules.max_entries_per_user
    )

    all_entries = []
    if locked:
        all_entries = list(
            BracketEntry.objects.filter(pool=pool, season=season)
            .select_related("user")
            .order_by("rank", "-points", "id")
        )

    field_teams = get_tournament_field_teams(season) if rules.bonus_team_enabled else []
    bonus_team_eliminated = False
    if active_entry and active_entry.bonus_team_id:
        from .services.pools.bracket import _compute_eliminated_team_ids
        season_slots = list(BracketSlot.objects.filter(season=season).only("winner_id", "top_team_id", "bottom_team_id"))
        bonus_team_eliminated = active_entry.bonus_team_id in _compute_eliminated_team_ids(season_slots)

    return render(
        request,
        "cfb/bracket_picks.html",
        {
            "current_league": league,
            "user_leagues": user_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "lock_time": lock_time,
            "is_locked": locked,
            "is_editable": is_editable,
            "viewing_other": viewing_other,
            "user_entries": user_entries,
            "my_primary_entry": user_entries[0] if user_entries else None,
            "active_entry": active_entry,
            "all_entries": all_entries,
            "can_add_entry": can_add_entry,
            "can_manage_this_league": can_manage,
            "field_teams": field_teams,
            "bonus_team_eliminated": bonus_team_eliminated,
            "bracket": bracket_ctx,
            "bracket_json": json.dumps(bracket_ctx["slots_payload"]),
        },
    )


@login_required
@require_POST
def bracket_save_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_BRACKET)
    if not _is_active_member(request.user, pool.league):
        return JsonResponse({"ok": False, "error": "You are not an active member of this league."}, status=403)

    season = Season.get_active(sport=pool.sport)
    if not season:
        return JsonResponse({"ok": False, "error": "No active season for this sport."}, status=400)

    is_json = request.content_type and "application/json" in request.content_type
    has_bonus_key = False
    raw_bonus_team = None
    if is_json:
        try:
            payload = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "Invalid JSON payload."}, status=400)
        entry_id = payload.get("entry_id")
        picks_map = payload.get("picks") or {}
        entry_name = payload.get("name")
        raw_tb = payload.get("championship_total_points_guess")
        has_bonus_key = "bonus_team_id" in payload
        raw_bonus_team = payload.get("bonus_team_id")
    else:
        entry_id = request.POST.get("entry_id")
        raw_picks = request.POST.get("picks_json") or "{}"
        try:
            picks_map = json.loads(raw_picks)
        except ValueError:
            picks_map = {}
        entry_name = request.POST.get("name")
        raw_tb = request.POST.get("championship_total_points_guess")
        has_bonus_key = "bonus_team_id" in request.POST
        raw_bonus_team = request.POST.get("bonus_team_id")

    entry = get_object_or_404(
        BracketEntry,
        pk=entry_id,
        pool=pool,
        season=season,
        user=request.user,
    )

    tb_guess = None
    if raw_tb is not None and str(raw_tb).strip() != "":
        tb_guess = _parse_int(raw_tb, 0, minimum=0, maximum=500)

    bonus_team_id = None
    if raw_bonus_team is not None and str(raw_bonus_team).strip() != "":
        try:
            bonus_team_id = int(raw_bonus_team)
        except (TypeError, ValueError):
            bonus_team_id = None

    try:
        save_bracket_picks(
            entry,
            picks_map,
            championship_total_points_guess=tb_guess,
            bonus_team_id=bonus_team_id,
            update_bonus_team=has_bonus_key,
            name=entry_name,
            submit=True,
        )
    except BracketValidationError as exc:
        if is_json:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect(_pool_url("picks", pool, entry_id=entry.id))

    picks_count = entry.picks.count()
    remaining = max(0, 63 - picks_count)
    is_complete = remaining == 0

    if is_json:
        msg = (
            "Bracket complete and saved (63/63)!"
            if is_complete
            else f"Saved draft ({picks_count}/63) — {remaining} pick{'s' if remaining != 1 else ''} remaining!"
        )
        return JsonResponse(
            {
                "ok": True,
                "entry_id": entry.id,
                "picks_count": picks_count,
                "remaining": remaining,
                "is_complete": is_complete,
                "max_possible_points": entry.max_possible_points,
                "message": msg,
            }
        )
    if is_complete:
        messages.success(request, f"Submitted '{entry.display_name}' (63/63 picks complete)!")
    else:
        messages.warning(
            request,
            f"Saved '{entry.display_name}' ({picks_count}/63 picks) — {remaining} pick{'s' if remaining != 1 else ''} still incomplete before lock!",
        )
    return redirect(_pool_url("picks", pool, entry_id=entry.id))


@login_required
@require_POST
def bracket_entry_create_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_BRACKET)
    season = Season.get_active(sport=pool.sport)
    if not season or not _is_active_member(request.user, pool.league):
        messages.error(request, "Cannot create a bracket entry right now.")
        return redirect(_pool_url("picks", pool))

    rules = get_or_create_bracket_rules(pool, season)
    if is_bracket_locked(rules):
        messages.error(request, "Brackets are locked.")
        return redirect(_pool_url("picks", pool))

    existing = list(BracketEntry.objects.filter(pool=pool, season=season, user=request.user).order_by("entry_number"))
    if len(existing) >= rules.max_entries_per_user:
        messages.error(request, f"Maximum of {rules.max_entries_per_user} bracket(s) per member reached.")
        return redirect(_pool_url("picks", pool))

    next_num = max((e.entry_number for e in existing), default=0) + 1
    custom_name = (request.POST.get("name") or "").strip()[:100]
    entry = BracketEntry.objects.create(
        pool=pool,
        league=pool.league,
        season=season,
        user=request.user,
        entry_number=next_num,
        name=custom_name or f"{request.user.username}'s Bracket #{next_num}",
    )
    messages.success(request, f"Created '{entry.display_name}'.")
    return redirect(_pool_url("picks", pool, entry_id=entry.id))


@login_required
@require_POST
def bracket_entry_delete_view(request, pool_id: int, entry_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_BRACKET)
    season = Season.get_active(sport=pool.sport)
    if not season:
        return redirect(_pool_url("picks", pool))
    rules = get_or_create_bracket_rules(pool, season)
    if is_bracket_locked(rules):
        messages.error(request, "Cannot delete a bracket after lock.")
        return redirect(_pool_url("picks", pool))
    entry = get_object_or_404(BracketEntry, pk=entry_id, pool=pool, season=season, user=request.user)
    if BracketEntry.objects.filter(pool=pool, season=season, user=request.user).count() <= 1:
        messages.error(request, "You must keep at least one bracket entry.")
        return redirect(_pool_url("picks", pool, entry_id=entry.id))
    name = entry.display_name
    entry.delete()
    messages.success(request, f"Deleted '{name}'.")
    return redirect(_pool_url("picks", pool))


def render_bracket_standings(request, league: League, user_leagues, pool: Pool, league_pools, season: Optional[Season]):
    if not season:
        return render(
            request,
            "cfb/bracket_standings.html",
            {
                "current_league": league,
                "user_leagues": user_leagues,
                "current_pool": pool,
                "league_pools": league_pools,
                "active_season": None,
            },
        )

    rules = get_or_create_bracket_rules(pool, season)
    locked = is_bracket_locked(rules)
    lock_time = get_bracket_lock_time(rules)
    can_manage = _can_manage_pool(request.user, pool)

    entries = list(
        BracketEntry.objects.filter(pool=pool, season=season)
        .select_related("user", "bonus_team")
        .prefetch_related("picks__slot", "picks__picked_team")
        .order_by("rank", "-points", "tiebreak_diff", "-max_possible_points", "id")
    )

    from .services.pools.bracket import _compute_eliminated_team_ids
    season_slots = list(BracketSlot.objects.filter(season=season).select_related("game", "winner"))
    eliminated_teams = _compute_eliminated_team_ids(season_slots)

    champ_slot = next((s for s in season_slots if s.slot_code == "CHAMP"), None)
    champ_actual_total = None
    if champ_slot and champ_slot.game and champ_slot.game.is_final and champ_slot.game.home_score is not None and champ_slot.game.away_score is not None:
        champ_actual_total = champ_slot.game.home_score + champ_slot.game.away_score

    standings_rows = []
    for entry in entries:
        entry_picks = list(entry.picks.all())
        champ_pick = next((p for p in entry_picks if p.slot.slot_code == "CHAMP"), None)
        is_own = entry.user_id == request.user.id
        can_inspect = locked or is_own
        show_champion = locked
        picks_count = len(entry_picks)
        standings_rows.append(
            {
                "entry": entry,
                "is_own": is_own,
                "picks_count": picks_count,
                "is_incomplete": picks_count < 63,
                "champion_pick": champ_pick.picked_team if (champ_pick and show_champion) else None,
                "champion_seed": champ_pick.picked_seed if (champ_pick and show_champion) else None,
                "champion_eliminated": champ_pick.is_eliminated if (champ_pick and show_champion) else False,
                "bonus_team": entry.bonus_team if (rules.bonus_team_enabled and locked) else None,
                "bonus_team_seed": entry.bonus_team_seed if (rules.bonus_team_enabled and locked) else None,
                "bonus_team_points": entry.bonus_team_points if rules.bonus_team_enabled else 0,
                "bonus_team_eliminated": bool(entry.bonus_team_id and entry.bonus_team_id in eliminated_teams),
                "round_points": [entry.round_points.get(str(r), 0) for r in range(1, 7)],
                "can_inspect": can_inspect,
                "show_tiebreaker": locked or is_own,
            }
        )

    payouts = _compute_simple_payouts(rules.entry_fee, len(entries), rules.payout_places)

    return render(
        request,
        "cfb/bracket_standings.html",
        {
            "current_league": league,
            "user_leagues": user_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "is_locked": locked,
            "lock_time": lock_time,
            "standings_rows": standings_rows,
            "champ_actual_total": champ_actual_total,
            "payouts": payouts,
            "can_manage_this_league": can_manage,
        },
    )


def render_bracket_settings(request, league: League, manageable_leagues, pool: Pool, league_pools, season: Optional[Season]):
    rules = get_or_create_bracket_rules(pool, season) if season else None
    lock_time = get_bracket_lock_time(rules) if rules else None
    slots_count = BracketSlot.objects.filter(season=season).count() if season else 0
    r64_populated = (
        BracketSlot.objects.filter(season=season, round_number=1, top_team__isnull=False, bottom_team__isnull=False).count()
        if season
        else 0
    )
    entries_count = BracketEntry.objects.filter(pool=pool, season=season).count() if season else 0

    payout_map = {}
    if rules and rules.payout_places:
        for item in rules.payout_places:
            payout_map[int(item.get("place", 0))] = item.get("pct", 0)

    return render(
        request,
        "cfb/bracket_settings.html",
        {
            "current_league": league,
            "manageable_leagues": manageable_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "lock_time": lock_time,
            "slots_count": slots_count,
            "r64_populated": r64_populated,
            "entries_count": entries_count,
            "payout_place_1": payout_map.get(1, 100),
            "payout_place_2": payout_map.get(2, 0),
            "payout_place_3": payout_map.get(3, 0),
        },
    )


@login_required
@require_POST
def bracket_save_rules_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_BRACKET)
    if not _can_manage_pool(request.user, pool):
        messages.error(request, "You do not have permission to edit rules for this pool.")
        return redirect(_pool_url("settings", pool))

    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season found for this sport.")
        return redirect(_pool_url("settings", pool))

    rules = get_or_create_bracket_rules(pool, season)
    rules.points_round_64 = _parse_int(request.POST.get("points_round_64"), rules.points_round_64, minimum=0, maximum=500)
    rules.points_round_32 = _parse_int(request.POST.get("points_round_32"), rules.points_round_32, minimum=0, maximum=500)
    rules.points_sweet_16 = _parse_int(request.POST.get("points_sweet_16"), rules.points_sweet_16, minimum=0, maximum=500)
    rules.points_elite_8 = _parse_int(request.POST.get("points_elite_8"), rules.points_elite_8, minimum=0, maximum=500)
    rules.points_final_four = _parse_int(request.POST.get("points_final_four"), rules.points_final_four, minimum=0, maximum=500)
    rules.points_championship = _parse_int(request.POST.get("points_championship"), rules.points_championship, minimum=0, maximum=500)

    rules.against_the_spread_enabled = request.POST.get("against_the_spread_enabled") == "on"
    rules.force_hooks = request.POST.get("force_hooks") == "on"

    upset_mode = (request.POST.get("upset_bonus_mode") or BracketRules.UPSET_NONE).strip()
    if upset_mode in {c[0] for c in BracketRules.UPSET_BONUS_CHOICES}:
        rules.upset_bonus_mode = upset_mode
    rules.upset_bonus_points = _parse_int(request.POST.get("upset_bonus_points"), rules.upset_bonus_points, minimum=0, maximum=100)
    rules.upset_seed_multiplier = _parse_int(request.POST.get("upset_seed_multiplier"), rules.upset_seed_multiplier, minimum=1, maximum=25)
    rules.bonus_team_enabled = request.POST.get("bonus_team_enabled") == "on"

    rules.tiebreaker_enabled = request.POST.get("tiebreaker_enabled") == "on"
    rules.max_entries_per_user = _parse_int(request.POST.get("max_entries_per_user"), rules.max_entries_per_user, minimum=1, maximum=10)

    raw_lock = (request.POST.get("lock_at") or "").strip()
    if raw_lock:
        try:
            dt = datetime.fromisoformat(raw_lock)
            if timezone.is_naive(dt):
                dt = dt.replace(tzinfo=EASTERN_TZ)
            rules.lock_at = dt
        except ValueError:
            messages.warning(request, "Could not parse custom lock time; keeping previous value.")
    else:
        rules.lock_at = None

    rules.entry_fee = _parse_decimal(request.POST.get("entry_fee"), rules.entry_fee)
    rules.payout_places = _parse_payout_places(request, rules.payout_places)
    rules.save()

    grade_and_rank_bracket_pool(pool, season)
    messages.success(request, "Bracket Challenge rules saved and scores updated.")
    return redirect(_pool_url("settings", pool))


@login_required
@require_POST
def bracket_sync_tree_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_BRACKET)
    if not _can_manage_pool(request.user, pool):
        messages.error(request, "Permission denied.")
        return redirect(_pool_url("settings", pool))
    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season.")
        return redirect(_pool_url("settings", pool))
    stats = build_or_sync_bracket_for_season(season)
    graded = grade_and_rank_bracket_pool(pool, season)
    messages.success(
        request,
        f"Synced bracket tree ({stats['slots']} slots, {stats['games_linked']} NCAA games linked, {graded} entries scored).",
    )
    return redirect(_pool_url("settings", pool))


# ============================================================================
# March Madness Daily Survivor Pool Views
# ============================================================================


def render_survivor_picks(request, league: League, user_leagues, pool: Pool, league_pools, season: Optional[Season]):
    if not season:
        return render(
            request,
            "cfb/survivor_picks.html",
            {
                "current_league": league,
                "user_leagues": user_leagues,
                "current_pool": pool,
                "league_pools": league_pools,
                "active_season": None,
                "can_manage_this_league": _can_manage_pool(request.user, pool),
            },
        )

    rules = get_or_create_survivor_rules(pool, season)
    days = get_active_survivor_days(rules)
    if not days:
        build_or_sync_survivor_days(
            season,
            slate_mode=rules.slate_mode,
            slate_span_days=rules.slate_span_days,
        )
        days = get_active_survivor_days(rules)

    can_manage = _can_manage_pool(request.user, pool)
    user_entries = list(
        SurvivorEntry.objects.filter(pool=pool, season=season, user=request.user).order_by("entry_number")
    )
    if not user_entries and _is_active_member(request.user, league):
        default_entry = SurvivorEntry.objects.create(
            pool=pool,
            league=league,
            season=season,
            user=request.user,
            entry_number=1,
            name=f"{request.user.username}'s Survivor",
        )
        user_entries = [default_entry]

    requested_entry_id = request.GET.get("entry_id")
    active_entry = (
        next((e for e in user_entries if str(e.id) == str(requested_entry_id)), None)
        if requested_entry_id
        else (user_entries[0] if user_entries else None)
    )

    now = timezone.now()
    requested_day_id = request.GET.get("day_id")
    selected_day = None
    if requested_day_id:
        selected_day = next((d for d in days if str(d.id) == str(requested_day_id)), None)
    if selected_day is None and days:
        selected_day = get_current_survivor_day(days, now=now)

    used_team_ids = get_used_team_ids(active_entry, exclude_day=selected_day) if active_entry else set()
    all_entry_picks = (
        list(active_entry.picks.select_related("day", "game", "picked_team").all())
        if active_entry
        else []
    )
    day_picks = [p for p in all_entry_picks if selected_day and p.day_id == selected_day.id]
    primary_pick = next((p for p in day_picks if not p.covers_next_day), None)
    combo_pick = next((p for p in day_picks if p.covers_next_day), None)
    day_covered_by_combo = bool(active_entry and selected_day and is_day_covered_by_elite_8_combo(active_entry, selected_day))

    day_games_rows = []
    if selected_day:
        for g in get_games_for_survivor_day(selected_day):
            locked = is_pick_locked(rules, selected_day, g, now=now)
            spread_home = g.current_home_spread if g.current_home_spread is not None else g.opening_home_spread
            spread_away = g.current_away_spread if g.current_away_spread is not None else g.opening_away_spread
            day_games_rows.append(
                {
                    "game": g,
                    "is_locked": locked,
                    "home_used": g.home_team_id in used_team_ids,
                    "away_used": g.away_team_id in used_team_ids,
                    "home_picked_primary": bool(primary_pick and primary_pick.picked_team_id == g.home_team_id),
                    "away_picked_primary": bool(primary_pick and primary_pick.picked_team_id == g.away_team_id),
                    "home_picked_combo": bool(combo_pick and combo_pick.picked_team_id == g.home_team_id),
                    "away_picked_combo": bool(combo_pick and combo_pick.picked_team_id == g.away_team_id),
                    "home_spread": spread_home,
                    "away_spread": spread_away,
                }
            )

    can_use_elite_8_combo = bool(
        selected_day
        and selected_day.is_elite_8_day_1
        and rules.allow_elite_8_same_day_combo
        and active_entry
        and active_entry.is_alive
    )
    can_add_entry = bool(
        _is_active_member(request.user, league)
        and len(user_entries) < rules.max_entries_per_user
    )

    # Status per day for day selector pills
    picks_by_day_id = {}
    for p in all_entry_picks:
        picks_by_day_id.setdefault(p.day_id, []).append(p)
    day_tabs = []
    for d in days:
        d_picks = picks_by_day_id.get(d.id, [])
        covered = bool(active_entry and is_day_covered_by_elite_8_combo(active_entry, d))
        day_tabs.append(
            {
                "day": d,
                "picks": d_picks,
                "covered_by_combo": covered,
                "is_selected": bool(selected_day and d.id == selected_day.id),
            }
        )

    champ_game = get_championship_game(season) if rules.tiebreaker_championship_pick else None
    champ_locked = bool(champ_game and now >= champ_game.kickoff)

    return render(
        request,
        "cfb/survivor_picks.html",
        {
            "current_league": league,
            "user_leagues": user_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "user_entries": user_entries,
            "active_entry": active_entry,
            "day_tabs": day_tabs,
            "selected_day": selected_day,
            "day_games_rows": day_games_rows,
            "day_picks": day_picks,
            "primary_pick": primary_pick,
            "combo_pick": combo_pick,
            "day_covered_by_combo": day_covered_by_combo,
            "can_use_elite_8_combo": can_use_elite_8_combo,
            "all_entry_picks": all_entry_picks,
            "can_add_entry": can_add_entry,
            "can_manage_this_league": can_manage,
            "championship_game": champ_game,
            "championship_locked": champ_locked,
        },
    )


@login_required
@require_POST
def survivor_pick_submit_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    if not _is_active_member(request.user, pool.league):
        messages.error(request, "You are not an active member of this league.")
        return redirect(_pool_url("picks", pool))

    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season.")
        return redirect(_pool_url("picks", pool))

    entry = get_object_or_404(
        SurvivorEntry,
        pk=request.POST.get("entry_id"),
        pool=pool,
        season=season,
        user=request.user,
    )
    day = get_object_or_404(SurvivorDay, pk=request.POST.get("day_id"), season=season)
    game = get_object_or_404(Game, pk=request.POST.get("game_id"), season=season)
    picked_team = get_object_or_404(Team, pk=request.POST.get("team_id"), season=season)
    covers_next_day = request.POST.get("covers_next_day") in ("1", "true", "on", "yes")

    rules = get_or_create_survivor_rules(pool, season)
    if covers_next_day:
        had_required_before = SurvivorPick.objects.filter(
            entry=entry, day=day, covers_next_day=True
        ).exists()
    else:
        had_required_before = (
            SurvivorPick.objects.filter(entry=entry, day=day, covers_next_day=False).count()
            >= rules.picks_per_day
        )

    target_day_id = day.id
    try:
        now = timezone.now()
        submit_survivor_pick(entry, day, game, picked_team, covers_next_day=covers_next_day, now=now)
        is_complete_now = (
            True
            if covers_next_day
            else SurvivorPick.objects.filter(entry=entry, day=day, covers_next_day=False).count()
            >= rules.picks_per_day
        )

        # Auto-advance to the next open, unpicked day ONLY on first-time completion of this day
        # (never when changing an already-completed day, and stay on Elite 8 Day 1 after 1st pick
        # when 2-team combo is enabled so the user can still choose "+ Cover Day 2").
        should_auto_advance = (
            not had_required_before
            and is_complete_now
            and not (day.is_elite_8_day_1 and rules.allow_elite_8_same_day_combo and not covers_next_day)
        )
        next_open_day = None
        if should_auto_advance:
            active_days = get_active_survivor_days(rules)
            passed_current = False
            for cand in active_days:
                if cand.id == day.id:
                    passed_current = True
                    continue
                if not passed_current:
                    continue
                if is_day_covered_by_elite_8_combo(entry, cand):
                    continue
                c_games = get_games_for_survivor_day(cand)
                if not c_games or not any(not is_pick_locked(rules, cand, g, now=now) for g in c_games):
                    continue
                cand_picks = SurvivorPick.objects.filter(
                    entry=entry, day=cand, covers_next_day=False
                ).count()
                if cand_picks < rules.picks_per_day:
                    next_open_day = cand
                    break

        if next_open_day is not None:
            target_day_id = next_open_day.id
            if covers_next_day:
                messages.success(
                    request,
                    f"Added {picked_team.name} (covers Elite 8 Day 2) — moved to {next_open_day.name}.",
                )
            else:
                messages.success(
                    request,
                    f"Picked {picked_team.name} for {day.name} — moved to {next_open_day.name}.",
                )
        elif covers_next_day:
            messages.success(
                request,
                f"Added {picked_team.name} as your 2nd Elite 8 Day 1 pick (covers Elite 8 Day 2).",
            )
        else:
            messages.success(request, f"Picked {picked_team.name} for {day.name}.")
    except SurvivorValidationError as exc:
        messages.error(request, str(exc))

    return redirect(_pool_url("picks", pool, entry_id=entry.id, day_id=target_day_id))


@login_required
@require_POST
def survivor_natty_tiebreak_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    if not _is_active_member(request.user, pool.league):
        messages.error(request, "You are not an active member of this league.")
        return redirect(_pool_url("picks", pool))

    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season.")
        return redirect(_pool_url("picks", pool))

    entry = get_object_or_404(
        SurvivorEntry,
        pk=request.POST.get("entry_id"),
        pool=pool,
        season=season,
        user=request.user,
    )
    picked_team = get_object_or_404(Team, pk=request.POST.get("team_id"), season=season)
    day_id = request.POST.get("day_id")

    try:
        submit_survivor_championship_tiebreak(entry, picked_team)
        messages.success(request, f"Saved {picked_team.name} as your National Championship tiebreaker pick.")
    except SurvivorValidationError as exc:
        messages.error(request, str(exc))

    return redirect(_pool_url("picks", pool, entry_id=entry.id, day_id=day_id))


@login_required
@require_POST
def survivor_pick_remove_view(request, pool_id: int, pick_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    season = Season.get_active(sport=pool.sport)
    if not season:
        return redirect(_pool_url("picks", pool))
    pick = get_object_or_404(SurvivorPick.objects.select_related("entry", "day"), pk=pick_id, entry__pool=pool, entry__user=request.user)
    entry_id = pick.entry_id
    day_id = pick.day_id
    try:
        remove_survivor_pick(pick.entry, pick.id)
        messages.success(request, "Removed survivor pick.")
    except SurvivorValidationError as exc:
        messages.error(request, str(exc))
    return redirect(_pool_url("picks", pool, entry_id=entry_id, day_id=day_id))


@login_required
@require_POST
def survivor_entry_create_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    season = Season.get_active(sport=pool.sport)
    if not season or not _is_active_member(request.user, pool.league):
        messages.error(request, "Cannot create a survivor entry right now.")
        return redirect(_pool_url("picks", pool))

    rules = get_or_create_survivor_rules(pool, season)
    existing = list(SurvivorEntry.objects.filter(pool=pool, season=season, user=request.user).order_by("entry_number"))
    if len(existing) >= rules.max_entries_per_user:
        messages.error(request, f"Maximum of {rules.max_entries_per_user} survivor entry/entries reached.")
        return redirect(_pool_url("picks", pool))

    next_num = max((e.entry_number for e in existing), default=0) + 1
    custom_name = (request.POST.get("name") or "").strip()[:100]
    entry = SurvivorEntry.objects.create(
        pool=pool,
        league=pool.league,
        season=season,
        user=request.user,
        entry_number=next_num,
        name=custom_name or f"{request.user.username}'s Survivor #{next_num}",
    )
    messages.success(request, f"Created '{entry.display_name}'.")
    return redirect(_pool_url("picks", pool, entry_id=entry.id))


def render_survivor_standings(request, league: League, user_leagues, pool: Pool, league_pools, season: Optional[Season]):
    if not season:
        return render(
            request,
            "cfb/survivor_standings.html",
            {
                "current_league": league,
                "user_leagues": user_leagues,
                "current_pool": pool,
                "league_pools": league_pools,
                "active_season": None,
            },
        )

    rules = get_or_create_survivor_rules(pool, season)
    days = get_active_survivor_days(rules)
    can_manage = _can_manage_pool(request.user, pool)
    now = timezone.now()

    champ_game = get_championship_game(season) if rules.tiebreaker_championship_pick else None
    champ_locked = bool(champ_game and now >= champ_game.kickoff)

    entries = list(
        SurvivorEntry.objects.filter(pool=pool, season=season)
        .select_related("user", "eliminated_on_day", "championship_tiebreak_team")
        .prefetch_related("picks__day", "picks__game", "picks__picked_team")
        .order_by("rank", "-is_alive", "-days_survived", "strikes", "-seed_total", "id")
    )

    standings_rows = []
    for entry in entries:
        picks_by_day = {}
        e8_combo_used_locked = False
        for p in entry.picks.all():
            picks_by_day.setdefault(p.day_id, []).append(p)
            if p.day.is_elite_8_day_1 and p.covers_next_day and is_pick_locked(rules, p.day, p.game, now=now):
                e8_combo_used_locked = True

        cells = []
        for d in days:
            d_picks = picks_by_day.get(d.id, [])
            if d.is_elite_8_day_2 and e8_combo_used_locked and not d_picks:
                cells.append({"status": "covered", "picks": []})
                continue
            visible_picks = []
            for p in d_picks:
                visible = is_pick_locked(rules, d, p.game, now=now)
                visible_picks.append({"pick": p, "visible": visible})
            cells.append({"status": "picks" if visible_picks else "empty", "picks": visible_picks})

        standings_rows.append(
            {
                "entry": entry,
                "cells": cells,
                "natty_team": entry.championship_tiebreak_team if champ_locked else None,
                "has_natty_pick": bool(entry.championship_tiebreak_team_id),
            }
        )

    alive_count = sum(1 for e in entries if e.is_alive)
    payouts = _compute_simple_payouts(rules.entry_fee, len(entries), rules.payout_places)

    return render(
        request,
        "cfb/survivor_standings.html",
        {
            "current_league": league,
            "user_leagues": user_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "days": days,
            "standings_rows": standings_rows,
            "alive_count": alive_count,
            "total_entries": len(entries),
            "payouts": payouts,
            "can_manage_this_league": can_manage,
            "championship_game": champ_game,
            "championship_locked": champ_locked,
        },
    )


def render_survivor_settings(request, league: League, manageable_leagues, pool: Pool, league_pools, season: Optional[Season]):
    rules = get_or_create_survivor_rules(pool, season) if season else None
    days = get_active_survivor_days(rules) if rules else []
    all_days = (
        list(
            SurvivorDay.objects.filter(
                season=season,
                slate_kind=rules.target_slate_kind,
                span_days=rules.target_span_days,
            ).order_by("play_date")
        )
        if (season and rules)
        else []
    )
    entries_count = SurvivorEntry.objects.filter(pool=pool, season=season).count() if season else 0

    payout_map = {}
    if rules and rules.payout_places:
        for item in rules.payout_places:
            payout_map[int(item.get("place", 0))] = item.get("pct", 0)

    return render(
        request,
        "cfb/survivor_settings.html",
        {
            "current_league": league,
            "manageable_leagues": manageable_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "rules": rules,
            "days": days,
            "all_days": all_days,
            "entries_count": entries_count,
            "payout_place_1": payout_map.get(1, 100),
            "payout_place_2": payout_map.get(2, 0),
            "payout_place_3": payout_map.get(3, 0),
        },
    )


@login_required
@require_POST
def survivor_save_rules_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    if not _can_manage_pool(request.user, pool):
        messages.error(request, "You do not have permission to edit rules for this pool.")
        return redirect(_pool_url("settings", pool))

    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season found for this sport.")
        return redirect(_pool_url("settings", pool))

    rules = get_or_create_survivor_rules(pool, season)
    requested_mode = (request.POST.get("slate_mode") or rules.slate_mode).strip()
    if requested_mode in {c[0] for c in SurvivorRules.SLATE_MODE_CHOICES}:
        rules.slate_mode = requested_mode
    rules.slate_span_days = _parse_int(request.POST.get("slate_span_days"), rules.slate_span_days, minimum=1, maximum=14)
    rules.max_entries_per_user = _parse_int(request.POST.get("max_entries_per_user"), rules.max_entries_per_user, minimum=1, maximum=10)
    rules.strikes_allowed = _parse_int(request.POST.get("strikes_allowed"), rules.strikes_allowed, minimum=1, maximum=5)
    rules.picks_per_day = _parse_int(request.POST.get("picks_per_day"), rules.picks_per_day, minimum=1, maximum=4)
    rules.allow_elite_8_same_day_combo = request.POST.get("allow_elite_8_same_day_combo") == "on"
    rules.include_first_four = request.POST.get("include_first_four") == "on"
    rules.prevent_team_reuse = request.POST.get("prevent_team_reuse") == "on"
    rules.against_the_spread_enabled = request.POST.get("against_the_spread_enabled") == "on"
    rules.force_hooks = request.POST.get("force_hooks") == "on"
    rules.require_pick_before_day_start = request.POST.get("require_pick_before_day_start") == "on"
    rules.auto_eliminate_missed_day = request.POST.get("auto_eliminate_missed_day") == "on"
    rules.tiebreaker_seed_total = request.POST.get("tiebreaker_seed_total") == "on"
    rules.tiebreaker_championship_pick = request.POST.get("tiebreaker_championship_pick") == "on"
    requested_tb_order = (request.POST.get("tiebreaker_order") or rules.tiebreaker_order).strip()
    if requested_tb_order in {c[0] for c in SurvivorRules.TB_ORDER_CHOICES}:
        rules.tiebreaker_order = requested_tb_order
    rules.entry_fee = _parse_decimal(request.POST.get("entry_fee"), rules.entry_fee)
    rules.payout_places = _parse_payout_places(request, rules.payout_places)
    rules.save()

    build_or_sync_survivor_days(
        season,
        slate_mode=rules.slate_mode,
        slate_span_days=rules.slate_span_days,
    )
    grade_and_rank_survivor_pool(pool, season)
    messages.success(request, "Survivor rules saved and standings updated.")
    return redirect(_pool_url("settings", pool))


@login_required
@require_POST
def survivor_sync_days_view(request, pool_id: int):
    pool = get_object_or_404(Pool.objects.select_related("league", "sport"), pk=pool_id, pool_type=Pool.POOL_TYPE_SURVIVOR)
    if not _can_manage_pool(request.user, pool):
        messages.error(request, "Permission denied.")
        return redirect(_pool_url("settings", pool))
    season = Season.get_active(sport=pool.sport)
    if not season:
        messages.error(request, "No active season.")
        return redirect(_pool_url("settings", pool))
    rules = get_or_create_survivor_rules(pool, season)
    count = build_or_sync_survivor_days(
        season,
        slate_mode=rules.slate_mode,
        slate_span_days=rules.slate_span_days,
    )
    graded = grade_and_rank_survivor_pool(pool, season)
    messages.success(
        request,
        f"Synced {count} survivor slate(s) and re-graded {graded} survivor entry/entries.",
    )
    return redirect(_pool_url("settings", pool))


def render_tournament_live(request, league: League, user_leagues, pool: Pool, league_pools, season: Optional[Season]):
    """Live scoreboard for Bracket Challenge and Survivor pools (both March Madness and regular-season)."""
    games_rows = []
    if season:
        picked_team_by_game: Dict[int, int] = {}
        games: List[Game] = []

        if pool.pool_type == Pool.POOL_TYPE_BRACKET:
            games = list(
                Game.objects.filter(season=season, tournament__iexact="NCAA")
                .select_related("home_team", "away_team", "period")
                .order_by("kickoff", "id")
            )
            entry = (
                BracketEntry.objects.filter(pool=pool, season=season, user=request.user)
                .order_by("entry_number")
                .first()
            )
            if entry:
                for bp in entry.picks.select_related("slot").all():
                    if bp.slot.game_id:
                        picked_team_by_game[bp.slot.game_id] = bp.picked_team_id
        elif pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
            rules = get_or_create_survivor_rules(pool, season)
            if rules.slate_mode == SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY:
                games = list(
                    Game.objects.filter(season=season, tournament__iexact="NCAA")
                    .select_related("home_team", "away_team", "period")
                    .order_by("kickoff", "id")
                )
            else:
                days = get_active_survivor_days(rules)
                current_day = get_current_survivor_day(days)
                games = get_games_for_survivor_day(current_day) if current_day else []

            entry = (
                SurvivorEntry.objects.filter(pool=pool, season=season, user=request.user)
                .order_by("entry_number")
                .first()
            )
            if entry:
                for sp in entry.picks.all():
                    picked_team_by_game[sp.game_id] = sp.picked_team_id

        # Sort live first, then upcoming, then final
        def _status_bucket(g: Game):
            if not g.is_final and g.home_score is not None:
                return (0, g.kickoff)
            if not g.is_final:
                return (1, g.kickoff)
            return (2, g.kickoff)

        games.sort(key=_status_bucket)
        for g in games:
            status = "final" if g.is_final else ("live" if g.home_score is not None else "scheduled")
            games_rows.append(
                {
                    "game": g,
                    "status": status,
                    "picked_team_id": picked_team_by_game.get(g.id),
                }
            )

    return render(
        request,
        "cfb/tournament_live.html",
        {
            "current_league": league,
            "user_leagues": user_leagues,
            "current_pool": pool,
            "league_pools": league_pools,
            "active_season": season,
            "games_rows": games_rows,
        },
    )


