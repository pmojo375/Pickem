"""
March Madness Tournament Simulation Engine.

Provides an isolated, repeatable sandbox to populate a historical (or synthetic)
64-team NCAA Tournament, step through tournament days (including optional live
in-progress states), test Bracket Challenge + Survivor scoring/standings/UI
end-to-end, and cleanly revert all simulation data from the database.
"""
from __future__ import annotations

import json
import logging
import os
import random
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from cfb.models import (
    BracketEntry,
    BracketRules,
    BracketSlot,
    Game,
    League,
    LeagueMembership,
    Period,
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
    R64_SEED_PAIRS,
    ROUND_NAME_TO_NUMBER,
    STANDARD_REGIONS,
    build_or_sync_bracket_for_season,
    ensure_bracket_tree,
    get_or_create_bracket_rules,
    grade_and_rank_bracket_pool,
    save_bracket_picks,
)
from cfb.services.pools.survivor import (
    SurvivorValidationError,
    build_or_sync_survivor_days,
    get_active_survivor_days,
    get_games_for_survivor_day,
    get_or_create_survivor_rules,
    get_used_team_ids,
    grade_and_rank_survivor_pool,
    is_day_covered_by_elite_8_combo,
    submit_survivor_pick,
)
from cfb.services.spreads import reverse_spread_sides

logger = logging.getLogger(__name__)
EASTERN_TZ = ZoneInfo("America/New_York")

ROUND_NUMBER_TO_NAME: Dict[int, str] = {
    0: "First Four",
    1: "Round of 64",
    2: "Round of 32",
    3: "Sweet 16",
    4: "Elite 8",
    5: "Final Four",
    6: "Championship",
}

BOT_PROFILES: Tuple[Tuple[str, float, int], ...] = (
    # (label, upset_tendency, champ_total_guess)
    ("Chalk", 0.08, 142),
    ("Balanced", 0.22, 148),
    ("UpsetHunter", 0.38, 154),
    ("Cinderella", 0.50, 136),
    ("Analytics", 0.16, 145),
    ("Chaos", 0.62, 160),
)

# Realistic 64-team D1 tournament roster (16 seeds x 4 regions) for synthetic mode
SYNTHETIC_REGION_TEAMS: Dict[str, List[Tuple[str, str, str, str]]] = {
    "East": [
        ("Duke", "DUKE", "ACC", "#003087"),
        ("Alabama", "ALA", "SEC", "#9E1B32"),
        ("Wisconsin", "WIS", "Big Ten", "#C5050C"),
        ("Arizona", "ARIZ", "Big 12", "#CC0033"),
        ("Oregon", "ORE", "Big Ten", "#154733"),
        ("BYU", "BYU", "Big 12", "#002E5D"),
        ("Saint Mary's", "SMC", "WCC", "#D80024"),
        ("Mississippi State", "MSST", "SEC", "#5D1725"),
        ("Baylor", "BAY", "Big 12", "#154734"),
        ("Vanderbilt", "VAN", "SEC", "#866D4B"),
        ("VCU", "VCU", "A-10", "#FFB300"),
        ("Liberty", "LIB", "CUSA", "#002D62"),
        ("Akron", "AKR", "MAC", "#041E42"),
        ("Montana", "MONT", "Big Sky", "#660033"),
        ("Robert Morris", "RMU", "Horizon", "#14234B"),
        ("Mount St. Mary's", "MSM", "MAAC", "#002F6C"),
    ],
    "West": [
        ("Florida", "FLA", "SEC", "#0021A5"),
        ("St. John's", "SJU", "Big East", "#BA0C2F"),
        ("Texas Tech", "TTU", "Big 12", "#CC0000"),
        ("Maryland", "MD", "Big Ten", "#E03A3E"),
        ("Memphis", "MEM", "AAC", "#003087"),
        ("Missouri", "MIZ", "SEC", "#F1B82D"),
        ("Kansas", "KU", "Big 12", "#0051BA"),
        ("UConn", "CONN", "Big East", "#000E2F"),
        ("Oklahoma", "OU", "SEC", "#841617"),
        ("Arkansas", "ARK", "SEC", "#9D2235"),
        ("Drake", "DRKE", "MVC", "#004477"),
        ("Colorado State", "CSU", "MWC", "#1E4D2B"),
        ("Grand Canyon", "GCU", "WAC", "#522398"),
        ("UNC Wilmington", "UNCW", "CAA", "#006666"),
        ("Omaha", "OMA", "Summit", "#000000"),
        ("Norfolk State", "NSU", "MEAC", "#007A53"),
    ],
    "South": [
        ("Auburn", "AUB", "SEC", "#0C2340"),
        ("Michigan State", "MSU", "Big Ten", "#18453B"),
        ("Iowa State", "ISU", "Big 12", "#C8102E"),
        ("Texas A&M", "TAMU", "SEC", "#500000"),
        ("Michigan", "MICH", "Big Ten", "#00274C"),
        ("Ole Miss", "MISS", "SEC", "#CE1126"),
        ("Marquette", "MARQ", "Big East", "#003366"),
        ("Louisville", "LOU", "ACC", "#AD0000"),
        ("Creighton", "CREI", "Big East", "#005CA9"),
        ("New Mexico", "UNM", "MWC", "#BA0C2F"),
        ("North Carolina", "UNC", "ACC", "#7BAFD4"),
        ("UC San Diego", "UCSD", "Big West", "#182B49"),
        ("Yale", "YALE", "Ivy", "#00356B"),
        ("Lipscomb", "LIP", "ASUN", "#331E54"),
        ("Bryant", "BRY", "America East", "#231F20"),
        ("Alabama State", "ALST", "SWAC", "#000000"),
    ],
    "Midwest": [
        ("Houston", "HOU", "Big 12", "#C8102E"),
        ("Tennessee", "TENN", "SEC", "#FF8200"),
        ("Kentucky", "UK", "SEC", "#0033A0"),
        ("Purdue", "PUR", "Big Ten", "#CEB888"),
        ("Clemson", "CLEM", "ACC", "#F56600"),
        ("Illinois", "ILL", "Big Ten", "#E84A27"),
        ("UCLA", "UCLA", "Big Ten", "#2774AE"),
        ("Gonzaga", "GONZ", "WCC", "#002967"),
        ("Georgia", "UGA", "SEC", "#BA0C2F"),
        ("Utah State", "USU", "MWC", "#0F2439"),
        ("Xavier", "XAV", "Big East", "#0C2340"),
        ("McNeese", "MCN", "Southland", "#00529B"),
        ("High Point", "HPU", "Big South", "#330072"),
        ("Troy", "TROY", "Sun Belt", "#8A2432"),
        ("Wofford", "WOF", "SoCon", "#886E4C"),
        ("SIU Edwardsville", "SIUE", "OVC", "#E41C38"),
    ],
}

SYNTHETIC_FIRST_FOUR_OPPONENTS: List[Tuple[str, int, str, str, str, str]] = [
    # (region, seed, opponent_name, abbr, conf, color)
    ("East", 16, "American", "AMER", "Patriot", "#004FA2"),
    ("South", 11, "San Diego State", "SDSU", "MWC", "#A6192E"),
    ("South", 16, "Saint Francis", "SFU", "NEC", "#BD1F2E"),
    ("Midwest", 11, "Texas", "TEX", "SEC", "#BF5700"),
]


class SimulationError(ValueError):
    """Raised when a tournament simulation command encounters invalid state or arguments."""


def get_simulation_dir(state_dir: Optional[Path] = None) -> Path:
    base = Path(state_dir) if state_dir is not None else (Path(settings.BASE_DIR) / "cbbd_data" / "simulations")
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_simulation_state_path(year: int, state_dir: Optional[Path] = None) -> Path:
    return get_simulation_dir(state_dir) / f"sim_cbb_{year}.json"


def list_active_simulations(state_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    sim_dir = get_simulation_dir(state_dir)
    results: List[Dict[str, Any]] = []
    for path in sorted(sim_dir.glob("sim_cbb_*.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                results.append(json.load(fh))
        except Exception as exc:
            logger.warning("Could not read simulation state %s: %s", path, exc)
    return results


def load_simulation_state(year: Optional[int] = None, state_dir: Optional[Path] = None) -> Dict[str, Any]:
    if year is not None:
        path = get_simulation_state_path(year, state_dir)
        if not path.exists():
            raise SimulationError(
                f"No active tournament simulation found for year {year}. "
                f"Run 'python manage.py sim_populate_tournament --year {year}' first."
            )
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    sims = list_active_simulations(state_dir)
    if not sims:
        raise SimulationError(
            "No active tournament simulation found. Run 'python manage.py sim_populate_tournament' first."
        )
    if len(sims) > 1:
        years = ", ".join(str(s.get("year")) for s in sims)
        raise SimulationError(
            f"Multiple active simulations found ({years}). Specify --year <YEAR>."
        )
    return sims[0]


def save_simulation_state(state: Dict[str, Any], state_dir: Optional[Path] = None) -> Path:
    path = get_simulation_state_path(int(state["year"]), state_dir)
    tmp_path = path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=False)
    os.replace(tmp_path, path)
    return path


def _round_number_from_label(label: str) -> Optional[int]:
    key = (label or "").strip().lower()
    if not key:
        return None
    if "first four" in key or "play-in" in key or "play in" in key:
        return 0
    return ROUND_NAME_TO_NUMBER.get(key)


def _seed_based_spread(home_seed: Optional[int], away_seed: Optional[int], rng: random.Random) -> Decimal:
    """Generate a realistic half-point home spread from tournament seeds."""
    h = home_seed or 8
    a = away_seed or 8
    diff = h - a  # negative when home has the better (smaller) seed
    raw = diff * 1.45 + rng.uniform(-1.5, 1.5)
    # Snap to nearest 0.5
    snapped = round(raw * 2) / 2
    if snapped == 0:
        snapped = -1.5 if h <= a else 1.5
    return Decimal(f"{snapped:.1f}")


def _simulate_basketball_score(
    home_seed: Optional[int],
    away_seed: Optional[int],
    rng: random.Random,
) -> Tuple[int, int]:
    """Generate realistic non-tied NCAA tournament final scores with natural upset probabilities."""
    h = home_seed or 8
    a = away_seed or 8
    # Higher seed (smaller number) has higher expected scoring margin
    seed_gap = a - h  # positive favors home
    base_total = rng.randint(128, 158)
    expected_margin = seed_gap * 1.15
    actual_margin = int(round(rng.gauss(expected_margin, 9.5)))
    if actual_margin == 0:
        actual_margin = 2 if rng.random() < 0.55 else -2

    home_score = max(48, (base_total + actual_margin) // 2)
    away_score = max(46, home_score - actual_margin)
    if home_score == away_score:
        home_score += 2
    return int(home_score), int(away_score)


def _compute_live_score(true_home: int, true_away: int, rng: random.Random) -> Tuple[int, int, str]:
    """Produce a plausible 2nd-half in-progress score + clock for --live preview."""
    frac = rng.uniform(0.58, 0.78)
    live_h = max(22, int(round(true_home * frac)))
    live_a = max(22, int(round(true_away * frac)))
    mins = rng.randint(4, 14)
    secs = rng.randint(0, 59)
    return live_h, live_a, f"{mins:02d}:{secs:02d}"


def _day_bounds_et(play_date: date) -> Tuple[datetime, datetime]:
    return (
        datetime.combine(play_date, time.min, tzinfo=EASTERN_TZ),
        datetime.combine(play_date, time.max, tzinfo=EASTERN_TZ),
    )


def _parse_hhmm(hhmm: str) -> time:
    try:
        parts = hhmm.split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return time(13, 0)


def _combine_et(play_date: date, hhmm: str) -> datetime:
    return datetime.combine(play_date, _parse_hhmm(hhmm), tzinfo=EASTERN_TZ)


def _ensure_cbb_sport() -> Sport:
    sport, _ = Sport.objects.get_or_create(
        slug="cbb",
        defaults={
            "name": "Men's College Basketball",
            "short_name": "CBB",
            "icon": "fa-basketball",
            "data_provider": "cbbd",
            "espn_sport_path": "basketball/mens-college-basketball",
            "espn_groups": "50",
            "period_unit": "week",
            "game_period_unit": "half",
            "regular_periods": 2,
            "is_active": True,
        },
    )
    return sport


def _load_blueprint_from_cbbd(
    year: int,
    season: Season,
    *,
    include_first_four: bool = False,
    provider=None,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """
    Pull real historical NCAA Tournament teams, games, final scores, and Vegas
    spreads from CBBD for `year` and build the simulation day-by-day blueprint.
    """
    from cfb.services.sports.cbbd import CBBDProvider

    provider = provider or CBBDProvider()

    # 1. Fetch & store teams so logos, colors, conferences, and abbreviations are real
    teams_data = provider.fetch_teams(year) or []
    teams_by_name: Dict[str, Team] = {}
    teams_by_ext: Dict[str, Team] = {}
    for item in teams_data:
        team, _ = Team.objects.update_or_create(
            season=season,
            name=item.name,
            defaults={
                "external_id": item.external_id,
                "espn_id": item.espn_id or "",
                "nickname": item.nickname or "",
                "abbreviation": (item.abbreviation or item.name[:4].upper())[:16],
                "conference": item.conference or "",
                "classification": item.classification or "d1",
                "logo_url": item.logo_url or "",
                "primary_color": item.primary_color or "",
                "alt_color": item.alt_color or "",
            },
        )
        teams_by_name[team.name] = team
        if team.external_id:
            teams_by_ext[team.external_id] = team

    # 2. Fetch postseason NCAA Tournament games
    raw_games = provider.fetch_games(year, season_type="postseason", tournament="NCAA") or []
    tourney_games = [
        g for g in raw_games
        if (g.tournament or "").strip().lower() == "ncaa"
        or _round_number_from_label(g.tournament_round) is not None
    ]
    if not tourney_games:
        raise SimulationError(
            f"CBBD returned no NCAA Tournament games for {year}. "
            f"Verify CBBD_API_KEY and that {year} tournament data exists, or pass --source synthetic."
        )

    # 3. Fetch betting lines for the tournament window (best effort)
    min_dt = min(g.kickoff for g in tourney_games) - timedelta(days=2)
    max_dt = max(g.kickoff for g in tourney_games) + timedelta(days=2)

    class _WindowProxy:
        start_at = min_dt
        end_at = max_dt

    lines_by_provider_id: Dict[str, Any] = {}
    lines_by_pair: Dict[Tuple[str, str], Any] = {}
    try:
        lines_list = provider.fetch_lines(year, period=_WindowProxy(), season_type="postseason") or []
        for ln in lines_list:
            if ln.provider_game_id:
                lines_by_provider_id[str(ln.provider_game_id)] = ln
            if ln.home_team_name and ln.away_team_name:
                lines_by_pair[(ln.home_team_name.strip().lower(), ln.away_team_name.strip().lower())] = ln
    except Exception as exc:
        logger.warning("Could not fetch CBBD tournament lines for %s: %s", year, exc)

    def _get_or_create_team(name: str, ext_id: Optional[str], conf: str) -> Team:
        team = teams_by_name.get(name) or (teams_by_ext.get(ext_id) if ext_id else None)
        if team:
            return team
        team, _ = Team.objects.get_or_create(
            season=season,
            name=name,
            defaults={
                "external_id": ext_id,
                "abbreviation": name[:4].upper(),
                "conference": conf or "",
                "classification": "d1",
            },
        )
        teams_by_name[team.name] = team
        if team.external_id:
            teams_by_ext[team.external_id] = team
        return team

    # Normalize each game's round, teams, spread, and real final scores
    rng = random.Random(year)
    parsed_games: List[Dict[str, Any]] = []
    team_region: Dict[int, str] = {}

    for idx, g in enumerate(sorted(tourney_games, key=lambda x: (x.kickoff, x.provider_id or str(x.home_team_name)))):
        r_num = _round_number_from_label(g.tournament_round)
        if r_num is None:
            # Skip non-NCAA games if round couldn't be determined
            continue
        if r_num == 0 and not include_first_four:
            continue

        home_team = _get_or_create_team(g.home_team_name, g.home_team_external_id, g.home_conference)
        away_team = _get_or_create_team(g.away_team_name, g.away_team_external_id, g.away_conference)

        region = (g.tournament_region or "").strip().title()
        if r_num == 1 and region:
            team_region[home_team.pk] = region
            team_region[away_team.pk] = region

        # Match spread from CBBD lines (falling back to seed-based spread if line missing)
        home_spread: Optional[Decimal] = None
        away_spread: Optional[Decimal] = None
        line = lines_by_provider_id.get(str(g.provider_id or ""))
        if line is not None:
            home_spread, away_spread = line.home_spread, line.away_spread
        else:
            h_key = home_team.name.strip().lower()
            a_key = away_team.name.strip().lower()
            if (h_key, a_key) in lines_by_pair:
                ln = lines_by_pair[(h_key, a_key)]
                home_spread, away_spread = ln.home_spread, ln.away_spread
            elif (a_key, h_key) in lines_by_pair:
                ln = lines_by_pair[(a_key, h_key)]
                home_spread, away_spread = reverse_spread_sides(ln.home_spread, ln.away_spread)

        if home_spread is None:
            home_spread = _seed_based_spread(g.home_seed, g.away_seed, rng)
            away_spread = -home_spread

        # Real final scores (fallback to synthetic score only if an incomplete historical record)
        h_score = g.home_score
        a_score = g.away_score
        if h_score is None or a_score is None or h_score == a_score:
            h_score, a_score = _simulate_basketball_score(g.home_seed, g.away_seed, rng)

        local_dt = timezone.localtime(g.kickoff, EASTERN_TZ)
        orig_id = str(g.provider_id or g.external_id or f"g{idx + 1}")

        parsed_games.append(
            {
                "blueprint_id": f"sim-{year}-{orig_id}",
                "game_id": None,
                "round_number": r_num,
                "round_name": ROUND_NUMBER_TO_NAME[r_num],
                "region": region,
                "bracket_slot": "",
                "original_date": local_dt.date().isoformat(),
                "tipoff_time_et": local_dt.strftime("%H:%M"),
                "home_team_id": home_team.pk,
                "home_team_name": home_team.name,
                "away_team_id": away_team.pk,
                "away_team_name": away_team.name,
                "home_seed": g.home_seed,
                "away_seed": g.away_seed,
                "home_spread": str(home_spread),
                "away_spread": str(away_spread),
                "true_home_score": int(h_score),
                "true_away_score": int(a_score),
                "venue_name": (g.venue_name or "")[:120],
                "game_notes": (g.game_notes or "")[:255],
            }
        )

    if not parsed_games:
        raise SimulationError(
            f"Could not parse any NCAA Tournament rounds from CBBD data for {year}."
        )

    # Backfill missing region on R32/S16/E8 from R64 team->region map
    for pg in parsed_games:
        if pg["round_number"] in (2, 3, 4) and not pg["region"]:
            pg["region"] = team_region.get(pg["home_team_id"]) or team_region.get(pg["away_team_id"]) or ""

    # Detect actual Final Four region pairings for this year
    ff_pairings: Dict[str, List[str]] = {
        "FF-1": ["East", "West"],
        "FF-2": ["South", "Midwest"],
    }
    ff_games = [pg for pg in parsed_games if pg["round_number"] == 5]
    if len(ff_games) == 2:
        detected_pairs: List[List[str]] = []
        for fg in ff_games:
            r1 = team_region.get(fg["home_team_id"])
            r2 = team_region.get(fg["away_team_id"])
            if r1 and r2 and r1 != r2:
                detected_pairs.append([r1, r2])
        if len(detected_pairs) == 2 and len(set(detected_pairs[0] + detected_pairs[1])) == 4:
            ff_pairings = {
                "FF-1": detected_pairs[0],
                "FF-2": detected_pairs[1],
            }

    # Group into ordered play days by (round_number, original_date)
    by_day: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)
    for pg in parsed_games:
        by_day[(pg["round_number"], pg["original_date"])].append(pg)

    days: List[Dict[str, Any]] = []
    for day_idx, (r_num, orig_date) in enumerate(sorted(by_day.keys())):
        d_games = sorted(by_day[(r_num, orig_date)], key=lambda x: (x["tipoff_time_et"], x["blueprint_id"]))
        days.append(
            {
                "day_index": day_idx,
                "round_number": r_num,
                "round_name": ROUND_NUMBER_TO_NAME[r_num],
                "original_date": orig_date,
                "survivor_day_id": None,
                "games": d_games,
            }
        )

    season.teams_pulled = True
    season.games_pulled = True
    season.save(update_fields=["teams_pulled", "games_pulled"])

    return days, ff_pairings


def _load_blueprint_synthetic(
    year: int,
    season: Season,
    *,
    include_first_four: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """
    Generate a complete, realistic, deterministic 64-team March Madness tournament
    blueprint (63 games across 10 play days, plus optional 4 First Four games)
    so the user can test Bracket Challenge & Survivor offline without CBBD_API_KEY.
    """
    rng = random.Random(year * 1009 + 64)
    region_prefixes = {name: prefix for name, prefix in STANDARD_REGIONS}

    # 1. Create the 64 main-field teams
    teams_by_region_seed: Dict[Tuple[str, int], Team] = {}
    for region_name, roster in SYNTHETIC_REGION_TEAMS.items():
        for seed, (name, abbr, conf, color) in enumerate(roster, start=1):
            team, _ = Team.objects.update_or_create(
                season=season,
                name=name,
                defaults={
                    "external_id": f"sim-{year}-{abbr.lower()}",
                    "abbreviation": abbr,
                    "conference": conf,
                    "classification": "d1",
                    "primary_color": color,
                },
            )
            teams_by_region_seed[(region_name, seed)] = team

    ff_pairings: Dict[str, List[str]] = {
        "FF-1": ["East", "Midwest"],
        "FF-2": ["South", "West"],
    }

    days: List[Dict[str, Any]] = []
    game_seq = 0

    def _next_id() -> str:
        nonlocal game_seq
        game_seq += 1
        return f"sim-{year}-g{game_seq:03d}"

    def _make_game(
        *,
        round_number: int,
        region: str,
        bracket_slot: str,
        orig_date: str,
        tipoff_hhmm: str,
        team_a: Team,
        seed_a: int,
        team_b: Team,
        seed_b: int,
    ) -> Tuple[Dict[str, Any], Team, int]:
        h_spread = _seed_based_spread(seed_a, seed_b, rng)
        h_score, a_score = _simulate_basketball_score(seed_a, seed_b, rng)
        winner_team, winner_seed = (team_a, seed_a) if h_score > a_score else (team_b, seed_b)
        r_name = ROUND_NUMBER_TO_NAME[round_number]
        notes = (
            f"NCAA Men's Basketball Championship - {region} Region - {r_name}"
            if region
            else f"NCAA Men's Basketball Championship - {r_name}"
        )
        return (
            {
                "blueprint_id": _next_id(),
                "game_id": None,
                "round_number": round_number,
                "round_name": r_name,
                "region": region,
                "bracket_slot": bracket_slot,
                "original_date": orig_date,
                "tipoff_time_et": tipoff_hhmm,
                "home_team_id": team_a.pk,
                "home_team_name": team_a.name,
                "away_team_id": team_b.pk,
                "away_team_name": team_b.name,
                "home_seed": seed_a,
                "away_seed": seed_b,
                "home_spread": str(h_spread),
                "away_spread": str(-h_spread),
                "true_home_score": h_score,
                "true_away_score": a_score,
                "venue_name": "NCAA Tournament Venue",
                "game_notes": notes,
            },
            winner_team,
            winner_seed,
        )

    # Optional First Four (Day 0 & Day 1)
    if include_first_four:
        ff_day1_games: List[Dict[str, Any]] = []
        ff_day2_games: List[Dict[str, Any]] = []
        for idx, (reg, seed, opp_name, abbr, conf, color) in enumerate(SYNTHETIC_FIRST_FOUR_OPPONENTS):
            opp_team, _ = Team.objects.update_or_create(
                season=season,
                name=opp_name,
                defaults={
                    "external_id": f"sim-{year}-{abbr.lower()}",
                    "abbreviation": abbr,
                    "conference": conf,
                    "classification": "d1",
                    "primary_color": color,
                },
            )
            incumbent = teams_by_region_seed[(reg, seed)]
            orig_d = f"{year}-03-18" if idx < 2 else f"{year}-03-19"
            hhmm = "18:40" if idx % 2 == 0 else "21:10"
            g_dict, win_t, win_s = _make_game(
                round_number=0,
                region=reg,
                bracket_slot="",
                orig_date=orig_d,
                tipoff_hhmm=hhmm,
                team_a=incumbent,
                seed_a=seed,
                team_b=opp_team,
                seed_b=seed,
            )
            teams_by_region_seed[(reg, seed)] = win_t
            (ff_day1_games if idx < 2 else ff_day2_games).append(g_dict)

        days.append(
            {
                "day_index": len(days),
                "round_number": 0,
                "round_name": "First Four",
                "original_date": f"{year}-03-18",
                "survivor_day_id": None,
                "games": ff_day1_games,
            }
        )
        days.append(
            {
                "day_index": len(days),
                "round_number": 0,
                "round_name": "First Four",
                "original_date": f"{year}-03-19",
                "survivor_day_id": None,
                "games": ff_day2_games,
            }
        )

    # Split 4 regions cleanly across Day 1 (East, Midwest) and Day 2 (South, West)
    day1_regions = {"East", "Midwest"}
    tipoff_slots = [
        "12:15", "12:40", "13:30", "14:00",
        "14:45", "15:10", "16:00", "16:30",
        "18:50", "19:10", "19:25", "19:35",
        "21:20", "21:40", "21:55", "22:05",
    ]

    # Round 1: Round of 64 (32 games)
    r64_winners: Dict[str, Tuple[Team, int]] = {}
    r64_day1: List[Dict[str, Any]] = []
    r64_day2: List[Dict[str, Any]] = []
    for region_name, prefix in STANDARD_REGIONS:
        is_d1 = region_name in day1_regions
        bucket = r64_day1 if is_d1 else r64_day2
        orig_d = f"{year}-03-20" if is_d1 else f"{year}-03-21"
        for pod_idx, (high_s, low_s) in enumerate(R64_SEED_PAIRS, start=1):
            slot_code = f"{prefix}-R64-{pod_idx}"
            t_high = teams_by_region_seed[(region_name, high_s)]
            t_low = teams_by_region_seed[(region_name, low_s)]
            g_dict, win_t, win_s = _make_game(
                round_number=1,
                region=region_name,
                bracket_slot=slot_code,
                orig_date=orig_d,
                tipoff_hhmm=tipoff_slots[len(bucket) % len(tipoff_slots)],
                team_a=t_high,
                seed_a=high_s,
                team_b=t_low,
                seed_b=low_s,
            )
            bucket.append(g_dict)
            r64_winners[slot_code] = (win_t, win_s)

    days.append({"day_index": len(days), "round_number": 1, "round_name": "Round of 64", "original_date": f"{year}-03-20", "survivor_day_id": None, "games": r64_day1})
    days.append({"day_index": len(days), "round_number": 1, "round_name": "Round of 64", "original_date": f"{year}-03-21", "survivor_day_id": None, "games": r64_day2})

    # Round 2: Round of 32 (16 games)
    r32_winners: Dict[str, Tuple[Team, int]] = {}
    r32_day1: List[Dict[str, Any]] = []
    r32_day2: List[Dict[str, Any]] = []
    r32_times = ["12:10", "14:40", "17:15", "18:10", "19:10", "19:45", "20:40", "21:40"]
    for region_name, prefix in STANDARD_REGIONS:
        is_d1 = region_name in day1_regions
        bucket = r32_day1 if is_d1 else r32_day2
        orig_d = f"{year}-03-22" if is_d1 else f"{year}-03-23"
        for idx in range(1, 5):
            slot_code = f"{prefix}-R32-{idx}"
            t1, s1 = r64_winners[f"{prefix}-R64-{2 * idx - 1}"]
            t2, s2 = r64_winners[f"{prefix}-R64-{2 * idx}"]
            g_dict, win_t, win_s = _make_game(
                round_number=2,
                region=region_name,
                bracket_slot=slot_code,
                orig_date=orig_d,
                tipoff_hhmm=r32_times[len(bucket) % len(r32_times)],
                team_a=t1,
                seed_a=s1,
                team_b=t2,
                seed_b=s2,
            )
            bucket.append(g_dict)
            r32_winners[slot_code] = (win_t, win_s)

    days.append({"day_index": len(days), "round_number": 2, "round_name": "Round of 32", "original_date": f"{year}-03-22", "survivor_day_id": None, "games": r32_day1})
    days.append({"day_index": len(days), "round_number": 2, "round_name": "Round of 32", "original_date": f"{year}-03-23", "survivor_day_id": None, "games": r32_day2})

    # Round 3: Sweet 16 (8 games)
    s16_winners: Dict[str, Tuple[Team, int]] = {}
    s16_day1: List[Dict[str, Any]] = []
    s16_day2: List[Dict[str, Any]] = []
    s16_times = ["19:09", "19:39", "21:39", "22:09"]
    for region_name, prefix in STANDARD_REGIONS:
        is_d1 = region_name in day1_regions
        bucket = s16_day1 if is_d1 else s16_day2
        orig_d = f"{year}-03-27" if is_d1 else f"{year}-03-28"
        for idx in range(1, 3):
            slot_code = f"{prefix}-S16-{idx}"
            t1, s1 = r32_winners[f"{prefix}-R32-{2 * idx - 1}"]
            t2, s2 = r32_winners[f"{prefix}-R32-{2 * idx}"]
            g_dict, win_t, win_s = _make_game(
                round_number=3,
                region=region_name,
                bracket_slot=slot_code,
                orig_date=orig_d,
                tipoff_hhmm=s16_times[len(bucket) % len(s16_times)],
                team_a=t1,
                seed_a=s1,
                team_b=t2,
                seed_b=s2,
            )
            bucket.append(g_dict)
            s16_winners[slot_code] = (win_t, win_s)

    days.append({"day_index": len(days), "round_number": 3, "round_name": "Sweet 16", "original_date": f"{year}-03-27", "survivor_day_id": None, "games": s16_day1})
    days.append({"day_index": len(days), "round_number": 3, "round_name": "Sweet 16", "original_date": f"{year}-03-28", "survivor_day_id": None, "games": s16_day2})

    # Round 4: Elite 8 (4 games across 2 days -> enables Elite 8 Day 1 2-team combo testing!)
    e8_winners: Dict[str, Tuple[Team, int]] = {}
    e8_day1: List[Dict[str, Any]] = []
    e8_day2: List[Dict[str, Any]] = []
    e8_times = ["18:09", "20:49"]
    for region_name, prefix in STANDARD_REGIONS:
        is_d1 = region_name in day1_regions
        bucket = e8_day1 if is_d1 else e8_day2
        orig_d = f"{year}-03-29" if is_d1 else f"{year}-03-30"
        slot_code = f"{prefix}-E8-1"
        t1, s1 = s16_winners[f"{prefix}-S16-1"]
        t2, s2 = s16_winners[f"{prefix}-S16-2"]
        g_dict, win_t, win_s = _make_game(
            round_number=4,
            region=region_name,
            bracket_slot=slot_code,
            orig_date=orig_d,
            tipoff_hhmm=e8_times[len(bucket) % len(e8_times)],
            team_a=t1,
            seed_a=s1,
            team_b=t2,
            seed_b=s2,
        )
        bucket.append(g_dict)
        e8_winners[region_name] = (win_t, win_s)

    days.append({"day_index": len(days), "round_number": 4, "round_name": "Elite 8", "original_date": f"{year}-03-29", "survivor_day_id": None, "games": e8_day1})
    days.append({"day_index": len(days), "round_number": 4, "round_name": "Elite 8", "original_date": f"{year}-03-30", "survivor_day_id": None, "games": e8_day2})

    # Round 5: Final Four (2 games)
    ff_winners: Dict[str, Tuple[Team, int]] = {}
    ff_games: List[Dict[str, Any]] = []
    for ff_idx, ff_code in enumerate(("FF-1", "FF-2")):
        r_top, r_bot = ff_pairings[ff_code]
        t1, s1 = e8_winners[r_top]
        t2, s2 = e8_winners[r_bot]
        g_dict, win_t, win_s = _make_game(
            round_number=5,
            region="",
            bracket_slot=ff_code,
            orig_date=f"{year}-04-05",
            tipoff_hhmm="18:09" if ff_idx == 0 else "20:49",
            team_a=t1,
            seed_a=s1,
            team_b=t2,
            seed_b=s2,
        )
        ff_games.append(g_dict)
        ff_winners[ff_code] = (win_t, win_s)

    days.append({"day_index": len(days), "round_number": 5, "round_name": "Final Four", "original_date": f"{year}-04-05", "survivor_day_id": None, "games": ff_games})

    # Round 6: National Championship (1 game)
    c1, cs1 = ff_winners["FF-1"]
    c2, cs2 = ff_winners["FF-2"]
    champ_game, _, _ = _make_game(
        round_number=6,
        region="",
        bracket_slot="CHAMP",
        orig_date=f"{year}-04-07",
        tipoff_hhmm="20:50",
        team_a=c1,
        seed_a=cs1,
        team_b=c2,
        seed_b=cs2,
    )
    days.append({"day_index": len(days), "round_number": 6, "round_name": "Championship", "original_date": f"{year}-04-07", "survivor_day_id": None, "games": [champ_game]})

    season.teams_pulled = True
    season.games_pulled = True
    season.save(update_fields=["teams_pulled", "games_pulled"])

    return days, ff_pairings


def _ensure_round_period(season: Season, round_number: int, start_date: date, end_date: date) -> Period:
    start_at, _ = _day_bounds_et(start_date)
    _, end_at = _day_bounds_et(end_date)
    round_name = ROUND_NUMBER_TO_NAME.get(round_number, f"Round {round_number}")
    period, _ = Period.objects.update_or_create(
        season=season,
        season_type="postseason",
        number=round_number + 1,
        defaults={
            "start_at": start_at,
            "end_at": end_at,
            "period_type": "round",
            "name": round_name,
            "description": round_name,
        },
    )
    return period


def _target_date_for_day(
    day_idx: int,
    current_day_index: int,
    current_day_live: bool,
    today_et: date,
) -> date:
    if day_idx < current_day_index:
        return today_et - timedelta(days=(current_day_index - day_idx))
    if current_day_live:
        return today_et + timedelta(days=(day_idx - current_day_index))
    return today_et + timedelta(days=(1 + (day_idx - current_day_index)))


def _reveal_round_games(
    state: Dict[str, Any],
    season: Season,
    round_number: int,
    *,
    now: datetime,
) -> List[Dict[str, Any]]:
    """
    Create Game rows for all days in `round_number` that haven't been created yet.
    Games start unplayed (is_final=False, scores=None) with future ET kickoffs.
    """
    today_et = timezone.localtime(now, EASTERN_TZ).date()
    current_idx = int(state["current_day_index"])
    current_live = bool(state.get("current_day_live", False))
    year = int(state["year"])

    round_days = [d for d in state["days"] if d["round_number"] == round_number]
    if not round_days:
        return []

    target_dates = [
        _target_date_for_day(d["day_index"], current_idx, current_live, today_et)
        for d in round_days
    ]
    period = _ensure_round_period(season, round_number, min(target_dates), max(target_dates))

    created_games: List[Dict[str, Any]] = []
    for d, play_date in zip(round_days, target_dates):
        for g_bp in d["games"]:
            if g_bp.get("game_id"):
                continue
            kickoff = _combine_et(play_date, g_bp["tipoff_time_et"])
            h_spread = Decimal(g_bp["home_spread"]) if g_bp.get("home_spread") is not None else None
            a_spread = Decimal(g_bp["away_spread"]) if g_bp.get("away_spread") is not None else None
            game = Game.objects.create(
                season=season,
                period=period,
                season_type="postseason",
                external_id=g_bp["blueprint_id"],
                provider_id=g_bp["blueprint_id"],
                home_team_id=g_bp["home_team_id"],
                away_team_id=g_bp["away_team_id"],
                kickoff=kickoff,
                neutral_site=True,
                venue_name=g_bp.get("venue_name", ""),
                opening_home_spread=h_spread,
                opening_away_spread=a_spread,
                current_home_spread=h_spread,
                current_away_spread=a_spread,
                home_seed=g_bp.get("home_seed"),
                away_seed=g_bp.get("away_seed"),
                tournament="NCAA",
                tournament_round=g_bp["round_name"],
                tournament_region=g_bp.get("region", ""),
                bracket_slot=g_bp.get("bracket_slot", ""),
                game_notes=g_bp.get("game_notes", ""),
                is_final=False,
                home_score=None,
                away_score=None,
                sport_data={
                    "simulation": True,
                    "sim_year": year,
                    "blueprint_id": g_bp["blueprint_id"],
                },
            )
            g_bp["game_id"] = game.pk
            created_games.append(g_bp)

    # Sync bracket slots & survivor days, and record SurvivorDay IDs on state
    build_or_sync_bracket_for_season(season)
    build_or_sync_survivor_days(season, slate_mode=SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY)

    sdays_by_date = {
        sd.play_date: sd.pk
        for sd in SurvivorDay.objects.filter(
            season=season,
            slate_kind=SurvivorDay.SLATE_KIND_TOURNAMENT_DAY,
            span_days=1,
        )
    }
    for d, play_date in zip(round_days, target_dates):
        if play_date in sdays_by_date:
            d["survivor_day_id"] = sdays_by_date[play_date]

    return created_games


def _reschedule_revealed_days(
    state: Dict[str, Any],
    season: Season,
    *,
    now: datetime,
) -> None:
    """
    Shift all revealed Game kickoffs and their SurvivorDay play_date bounds in
    lockstep so completed days stay strictly in the past, any live day sits on
    today (tipped off), and open/future days stay strictly in the future.

    Uses a two-pass atomic play_date update on SurvivorDay to guarantee zero
    unique_together collisions while keeping SurvivorDay PKs (and SurvivorPick
    foreign keys) 100% intact.
    """
    today_et = timezone.localtime(now, EASTERN_TZ).date()
    current_idx = int(state["current_day_index"])
    current_live = bool(state.get("current_day_live", False))

    revealed_days = [d for d in state["days"] if any(g.get("game_id") for g in d["games"])]
    if not revealed_days:
        return

    # Resolve SurvivorDay objects for each revealed day
    day_targets: List[Tuple[Dict[str, Any], Optional[SurvivorDay], date, List[Game]]] = []
    sdays_by_id = {
        sd.pk: sd
        for sd in SurvivorDay.objects.filter(
            season=season,
            slate_kind=SurvivorDay.SLATE_KIND_TOURNAMENT_DAY,
            span_days=1,
        )
    }

    for d in revealed_days:
        target_date = _target_date_for_day(d["day_index"], current_idx, current_live, today_et)
        game_ids = [g["game_id"] for g in d["games"] if g.get("game_id")]
        games = list(Game.objects.filter(pk__in=game_ids))
        sday = sdays_by_id.get(d.get("survivor_day_id")) if d.get("survivor_day_id") else None
        if sday is None and games:
            old_date = timezone.localtime(games[0].kickoff, EASTERN_TZ).date()
            sday = next((sd for sd in sdays_by_id.values() if sd.play_date == old_date), None)
            if sday:
                d["survivor_day_id"] = sday.pk
        day_targets.append((d, sday, target_date, games))

    # Pass 1: Move existing SurvivorDays to non-colliding temporary dates
    for offset, (_, sday, _, _) in enumerate(day_targets):
        if sday is not None:
            temp_date = date(1900, 1, 1) + timedelta(days=offset)
            SurvivorDay.objects.filter(pk=sday.pk).update(play_date=temp_date)

    # Pass 2: Assign final dates/kickoffs/bounds to Games, SurvivorDays, and Periods
    round_dates: Dict[int, List[date]] = defaultdict(list)
    for d, sday, target_date, games in day_targets:
        round_dates[d["round_number"]].append(target_date)
        bp_by_game_id = {g["game_id"]: g for g in d["games"] if g.get("game_id")}
        is_live_day = current_live and d["day_index"] == current_idx

        updated_kickoffs: List[datetime] = []
        for idx, g in enumerate(games):
            bp = bp_by_game_id.get(g.pk, {})
            if is_live_day:
                # Tipped off 35-55 min ago (clamped within today_et so play_date == today_et)
                start_of_today = datetime.combine(today_et, time(0, 5), tzinfo=EASTERN_TZ)
                desired = now - timedelta(minutes=35 + (idx % 4) * 5)
                kickoff = max(start_of_today, desired)
            else:
                kickoff = _combine_et(target_date, bp.get("tipoff_time_et", "13:00"))
            Game.objects.filter(pk=g.pk).update(kickoff=kickoff)
            updated_kickoffs.append(kickoff)

        if sday is not None:
            start_at, end_at = _day_bounds_et(target_date)
            first_tipoff = min(updated_kickoffs) if updated_kickoffs else start_at
            SurvivorDay.objects.filter(pk=sday.pk).update(
                play_date=target_date,
                start_at=start_at,
                end_at=end_at,
                first_tipoff=first_tipoff,
            )

    # Update Period windows to match shifted dates
    for r_num, dates_list in round_dates.items():
        _ensure_round_period(season, r_num, min(dates_list), max(dates_list))


def _submit_bot_brackets(
    bracket_pool: Pool,
    season: Season,
    bot_users: List[Any],
    year: int,
    now: datetime,
) -> int:
    """Have each bot user fill out a complete 63-game bracket before tipoff."""
    slots = list(
        BracketSlot.objects.filter(season=season)
        .select_related("top_team", "bottom_team", "next_slot")
        .order_by("round_number", "region", "slot_order")
    )
    feeders_by_slot: Dict[int, List[BracketSlot]] = defaultdict(list)
    for s in slots:
        if s.next_slot_id:
            feeders_by_slot[s.next_slot_id].append(s)

    seed_map: Dict[int, int] = {}
    for s in slots:
        if s.top_team_id and s.top_seed:
            seed_map[s.top_team_id] = s.top_seed
        if s.bottom_team_id and s.bottom_seed:
            seed_map[s.bottom_team_id] = s.bottom_seed

    submitted = 0
    for idx, bot in enumerate(bot_users):
        label, upset_rate, total_guess = BOT_PROFILES[idx % len(BOT_PROFILES)]
        rng = random.Random(year * 97 + idx * 31 + 7)
        picks_by_code: Dict[str, int] = {}
        picked_by_slot_id: Dict[int, int] = {}

        for slot in slots:
            if slot.round_number == 1:
                t_a, t_b = slot.top_team_id, slot.bottom_team_id
            else:
                feeders = feeders_by_slot.get(slot.pk, [])
                cand = [picked_by_slot_id[f.pk] for f in feeders if f.pk in picked_by_slot_id]
                t_a = cand[0] if len(cand) >= 1 else slot.top_team_id
                t_b = cand[1] if len(cand) >= 2 else slot.bottom_team_id

            if t_a and t_b:
                s_a = seed_map.get(t_a, 8)
                s_b = seed_map.get(t_b, 8)
                favorite, underdog = (t_a, t_b) if s_a <= s_b else (t_b, t_a)
                seed_diff = abs(s_a - s_b)
                # Larger seed gaps reduce upset chance even for bold bots
                eff_upset = max(0.02, upset_rate * (1.0 - min(seed_diff, 14) * 0.045))
                winner_id = underdog if rng.random() < eff_upset else favorite
            else:
                winner_id = t_a or t_b

            if winner_id:
                picks_by_code[slot.slot_code] = winner_id
                picked_by_slot_id[slot.pk] = winner_id

        entry, _ = BracketEntry.objects.get_or_create(
            pool=bracket_pool,
            season=season,
            user=bot,
            entry_number=1,
            defaults={
                "league": bracket_pool.league,
                "name": f"{bot.first_name or bot.username}'s {label} Bracket",
            },
        )
        save_bracket_picks(
            entry,
            picks_by_code,
            championship_total_points_guess=total_guess + rng.randint(-4, 4),
            submit=True,
            now=now,
        )
        submitted += 1
    return submitted


def _make_bot_survivor_picks_for_day(
    survivor_pool: Pool,
    season: Season,
    day: SurvivorDay,
    bot_user_ids: List[int],
    year: int,
    day_index: int,
) -> int:
    """Have alive bot Survivor entries submit realistic picks for `day` before it locks."""
    if not bot_user_ids:
        return 0
    rules = get_or_create_survivor_rules(survivor_pool, season)
    if day.is_first_four and not rules.include_first_four:
        return 0

    day_games = get_games_for_survivor_day(day)
    if not day_games:
        return 0

    # Use a timestamp strictly before lock so bots can pick cleanly before day locks
    earliest_kickoff = min(g.kickoff for g in day_games)
    pick_now = earliest_kickoff - timedelta(hours=1)
    if day.first_tipoff and day.first_tipoff < earliest_kickoff:
        pick_now = day.first_tipoff - timedelta(hours=1)

    entries = list(
        SurvivorEntry.objects.filter(
            pool=survivor_pool,
            season=season,
            user_id__in=bot_user_ids,
            is_alive=True,
        ).order_by("user_id", "entry_number")
    )
    picks_made = 0

    for idx, entry in enumerate(entries):
        if is_day_covered_by_elite_8_combo(entry, day):
            continue
        if SurvivorPick.objects.filter(entry=entry, day=day, covers_next_day=False).exists():
            continue

        used = get_used_team_ids(entry, exclude_day=day)
        candidates: List[Tuple[int, Game, Team]] = []
        for g in day_games:
            if g.home_team_id not in used:
                candidates.append((g.home_seed or 8, g, g.home_team))
            if g.away_team_id not in used:
                candidates.append((g.away_seed or 8, g, g.away_team))

        if not candidates:
            continue

        rng = random.Random(year * 131 + day_index * 17 + entry.pk)
        _, upset_rate, _ = BOT_PROFILES[idx % len(BOT_PROFILES)]
        candidates.sort(key=lambda item: (item[0], item[1].pk, item[2].pk))

        # Chalk bots pick near the best available seed; bolder bots sample deeper
        pool_slice = max(1, min(len(candidates), 2 + int(upset_rate * 8)))
        _, chosen_game, chosen_team = rng.choice(candidates[:pool_slice])

        try:
            submit_survivor_pick(entry, day, chosen_game, chosen_team, now=pick_now)
            picks_made += 1
        except SurvivorValidationError:
            continue

        # On Elite 8 Day 1, have the last alive bot also exercise the 2-team combo pick
        if (
            day.is_elite_8_day_1
            and rules.allow_elite_8_same_day_combo
            and idx == len(entries) - 1
        ):
            combo_candidates = [
                (seed, g, team)
                for seed, g, team in candidates
                if g.pk != chosen_game.pk and team.pk != chosen_team.pk
            ]
            if combo_candidates:
                _, combo_game, combo_team = combo_candidates[0]
                try:
                    submit_survivor_pick(
                        entry,
                        day,
                        combo_game,
                        combo_team,
                        covers_next_day=True,
                        now=pick_now,
                    )
                    picks_made += 1
                except SurvivorValidationError:
                    pass

    return picks_made


def default_completed_tournament_year(now: Optional[datetime] = None) -> int:
    """
    Return the most recently completed NCAA Tournament / CBBD season year.

    CBBD labels each season by its ending calendar year (e.g. the 2025-26 season
    whose March Madness finishes in early April 2026 is season 2026). From April 15
    onward, `today.year` is already completed; before April 15, use `today.year - 1`.
    """
    local_today = timezone.localtime(now or timezone.now(), EASTERN_TZ).date()
    if (local_today.month, local_today.day) >= (4, 15):
        return local_today.year
    return local_today.year - 1


@transaction.atomic
def populate_tournament_simulation(
    *,
    year: Optional[int] = None,
    source: str = "auto",
    league_id: Optional[int] = None,
    username: Optional[str] = None,
    bots: int = 4,
    include_first_four: bool = False,
    ats: bool = False,
    force: bool = False,
    state_dir: Optional[Path] = None,
    provider=None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Populate a sandbox March Madness tournament season (defaults to the most
    recently completed CBBD tournament season) ready for pre-tipoff bracket
    picking and Day 1 Survivor picks.
    """
    now = now or timezone.now()
    target_year = int(year) if year is not None else default_completed_tournament_year(now)
    state_path = get_simulation_state_path(target_year, state_dir)

    if state_path.exists():
        if not force:
            raise SimulationError(
                f"A simulation for {target_year} already exists ({state_path.name}). "
                f"Run 'python manage.py sim_cleanup_tournament --year {target_year}' first, or pass --force."
            )
        cleanup_tournament_simulation(year=target_year, state_dir=state_dir)

    resolved_source = (source or "auto").strip().lower()
    if resolved_source == "auto":
        has_key = bool(getattr(settings, "CBBD_API_KEY", "").strip()) or provider is not None
        if not has_key:
            raise SimulationError(
                "CBBD_API_KEY is not configured. Either set CBBD_API_KEY to pull real historical "
                f"{target_year} tournament data from CBBD, or pass '--source synthetic' to generate "
                "a full 64-team simulated bracket offline."
            )
        resolved_source = "cbbd"
    elif resolved_source not in ("cbbd", "synthetic"):
        raise SimulationError("Invalid --source. Choose 'auto', 'cbbd', or 'synthetic'.")

    cbb = _ensure_cbb_sport()

    # Protect existing non-simulation CBB season for target_year
    existing_season = Season.objects.filter(sport=cbb, year=target_year).first()
    if existing_season and not force:
        raise SimulationError(
            f"CBB Season {target_year} already exists in the database (id={existing_season.pk}). "
            f"Choose another --year, or pass --force to replace it with a simulation."
        )
    if existing_season and force:
        existing_season.delete()

    # Remember and deactivate any previously active CBB season so Season.get_active(sport=cbb)
    # unambiguously targets the simulation season (cleanup restores it).
    prev_active = Season.objects.filter(sport=cbb, is_active=True).exclude(year=target_year).order_by("-year").first()
    prev_active_id = prev_active.pk if prev_active else None
    Season.objects.filter(sport=cbb, is_active=True).exclude(year=target_year).update(is_active=False)

    season = Season.objects.create(
        sport=cbb,
        year=target_year,
        name=f"{target_year} March Madness (Simulation)",
        is_active=True,
    )

    if resolved_source == "cbbd":
        days, ff_pairings = _load_blueprint_from_cbbd(
            target_year,
            season,
            include_first_four=include_first_four,
            provider=provider,
        )
    else:
        days, ff_pairings = _load_blueprint_synthetic(
            target_year,
            season,
            include_first_four=include_first_four,
        )

    # Wire bracket tree with the tournament's actual Final Four region pairings
    ensure_bracket_tree(
        season,
        ff_pairings={k: (v[0], v[1]) for k, v in ff_pairings.items()},
    )

    # Set up sandbox League (or attach to requested League)
    User = get_user_model()
    created_league_id: Optional[int] = None
    created_fallback_owner_id: Optional[int] = None
    if league_id is not None:
        league = League.objects.filter(pk=league_id).first()
        if not league:
            raise SimulationError(f"League id={league_id} not found.")
    else:
        owner_user = None
        if username:
            owner_user = User.objects.filter(username=username).first()
            if not owner_user:
                raise SimulationError(f"User '{username}' not found.")
        if owner_user is None:
            owner_user = (
                User.objects.filter(is_superuser=True, is_active=True).order_by("id").first()
                or User.objects.filter(is_staff=True, is_active=True).order_by("id").first()
                or User.objects.filter(is_active=True).order_by("id").first()
            )
        if owner_user is None:
            owner_user = User.objects.create_user(
                username=f"sim_owner_{target_year}",
                email=f"sim_owner_{target_year}@example.com",
                password=None,
            )
            created_fallback_owner_id = owner_user.pk

        league = League.objects.create(
            name=f"March Madness Test League ({target_year})",
            created_by=owner_user,
        )
        created_league_id = league.pk
        LeagueMembership.objects.get_or_create(
            league=league, user=owner_user, defaults={"role": "owner", "is_active": True}
        )
        # Also add all other active staff/superusers so the site owner sees the test league right away
        for staff_user in User.objects.filter(is_staff=True, is_active=True).exclude(pk=owner_user.pk):
            LeagueMembership.objects.get_or_create(
                league=league, user=staff_user, defaults={"role": "admin", "is_active": True}
            )
        if username and owner_user.username != username:
            extra_u = User.objects.filter(username=username).first()
            if extra_u:
                LeagueMembership.objects.get_or_create(
                    league=league, user=extra_u, defaults={"role": "owner", "is_active": True}
                )

    # Create Bracket Challenge & March Madness Survivor pools
    bracket_pool = Pool.objects.create(
        league=league,
        sport=cbb,
        pool_type=Pool.POOL_TYPE_BRACKET,
        name=f"{target_year} Bracket Challenge (Sim)",
    )
    bracket_rules = get_or_create_bracket_rules(bracket_pool, season)
    bracket_rules.against_the_spread_enabled = bool(ats)
    bracket_rules.save()

    survivor_pool = Pool.objects.create(
        league=league,
        sport=cbb,
        pool_type=Pool.POOL_TYPE_SURVIVOR,
        name=f"{target_year} Survivor Pool (Sim)",
    )
    survivor_rules = get_or_create_survivor_rules(survivor_pool, season)
    survivor_rules.slate_mode = SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY
    survivor_rules.include_first_four = bool(include_first_four)
    survivor_rules.against_the_spread_enabled = bool(ats)
    survivor_rules.save()

    state: Dict[str, Any] = {
        "version": 1,
        "year": target_year,
        "source": resolved_source,
        "season_id": season.pk,
        "created_season": True,
        "previously_active_cbb_season_id": prev_active_id,
        "league_id": league.pk,
        "created_league_id": created_league_id,
        "bracket_pool_id": bracket_pool.pk,
        "survivor_pool_id": survivor_pool.pk,
        "created_pool_ids": [bracket_pool.pk, survivor_pool.pk],
        "created_bot_user_ids": [created_fallback_owner_id] if created_fallback_owner_id else [],
        "include_first_four": bool(include_first_four),
        "ats": bool(ats),
        "ff_pairings": ff_pairings,
        "current_day_index": 0,
        "current_day_live": False,
        "completed_day_indices": [],
        "days": days,
    }

    # Reveal initial round (Round of 64, or First Four if enabled)
    opening_round = days[0]["round_number"]
    _reveal_round_games(state, season, opening_round, now=now)

    # Create bot users & fill out bot brackets + Day 1 survivor picks
    bot_users: List[Any] = []
    num_bots = max(0, int(bots or 0))
    for i in range(num_bots):
        label = BOT_PROFILES[i % len(BOT_PROFILES)][0]
        bot_username = f"sim_bot_{target_year}_{i + 1}"
        bot_user, created = User.objects.get_or_create(
            username=bot_username,
            defaults={
                "first_name": f"{label}Bot",
                "last_name": f"#{i + 1}",
                "email": f"{bot_username}@example.com",
                "is_active": True,
            },
        )
        if created:
            bot_user.set_unusable_password()
            bot_user.save(update_fields=["password"])
        LeagueMembership.objects.get_or_create(
            league=league,
            user=bot_user,
            defaults={"role": "member", "is_active": True},
        )
        bot_users.append(bot_user)
        state["created_bot_user_ids"].append(bot_user.pk)

    if bot_users:
        if opening_round == 1:
            _submit_bot_brackets(bracket_pool, season, bot_users, target_year, now)
        for bot in bot_users:
            SurvivorEntry.objects.get_or_create(
                pool=survivor_pool,
                season=season,
                user=bot,
                entry_number=1,
                defaults={
                    "league": league,
                    "name": f"{bot.first_name or bot.username}'s Survivor",
                },
            )
        opening_day_id = state["days"][0].get("survivor_day_id")
        if opening_day_id:
            opening_sday = SurvivorDay.objects.filter(pk=opening_day_id).first()
            if opening_sday:
                _make_bot_survivor_picks_for_day(
                    survivor_pool,
                    season,
                    opening_sday,
                    state["created_bot_user_ids"],
                    target_year,
                    0,
                )

    save_simulation_state(state, state_dir)

    return {
        "year": target_year,
        "source": resolved_source,
        "season": season,
        "league": league,
        "bracket_pool": bracket_pool,
        "survivor_pool": survivor_pool,
        "bots_created": len(bot_users),
        "total_days": len(days),
        "total_games": sum(len(d["games"]) for d in days),
        "opening_round": ROUND_NUMBER_TO_NAME[opening_round],
        "ff_pairings": ff_pairings,
        "state_path": str(state_path),
    }


def _collect_standings_snapshot(state: Dict[str, Any], season: Season) -> Dict[str, Any]:
    bracket_entries = list(
        BracketEntry.objects.filter(pool_id=state["bracket_pool_id"], season=season)
        .select_related("user")
        .order_by("rank", "-points", "id")[:8]
    )
    survivor_entries = list(
        SurvivorEntry.objects.filter(pool_id=state["survivor_pool_id"], season=season)
        .select_related("user", "eliminated_on_day")
        .order_by("rank", "-is_alive", "-days_survived", "id")
    )
    return {
        "bracket_top": [
            {
                "rank": e.rank or "-",
                "name": e.display_name,
                "points": e.points,
                "upset_bonus": e.upset_bonus_points,
                "max_possible": e.max_possible_points,
                "correct": e.correct_picks,
            }
            for e in bracket_entries
        ],
        "survivor_alive": sum(1 for e in survivor_entries if e.is_alive),
        "survivor_total": len(survivor_entries),
        "survivor_rows": [
            {
                "rank": e.rank or "-",
                "name": e.display_name,
                "is_alive": e.is_alive,
                "days_survived": e.days_survived,
                "strikes": e.strikes,
                "eliminated_on": e.eliminated_on_day.name if e.eliminated_on_day else None,
            }
            for e in survivor_entries[:10]
        ],
    }


def get_simulation_status(
    *,
    year: Optional[int] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    state = load_simulation_state(year, state_dir)
    season = Season.objects.filter(pk=state["season_id"]).first()
    if not season:
        raise SimulationError("Simulation season no longer exists in the database.")

    days = state["days"]
    cur_idx = int(state["current_day_index"])
    is_complete = cur_idx >= len(days)
    current_day = None if is_complete else days[cur_idx]

    return {
        "year": state["year"],
        "source": state["source"],
        "season": season,
        "league_id": state["league_id"],
        "bracket_pool_id": state["bracket_pool_id"],
        "survivor_pool_id": state["survivor_pool_id"],
        "completed_days": len(state["completed_day_indices"]),
        "total_days": len(days),
        "is_complete": is_complete,
        "current_day_live": bool(state.get("current_day_live", False)),
        "current_day": current_day,
        "standings": _collect_standings_snapshot(state, season),
    }


@transaction.atomic
def _advance_single_day(
    state: Dict[str, Any],
    season: Season,
    *,
    live: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now or timezone.now()
    days = state["days"]
    cur_idx = int(state["current_day_index"])

    if cur_idx >= len(days):
        raise SimulationError("Tournament simulation is already complete (National Champion crowned).")

    day_bp = days[cur_idx]
    year = int(state["year"])

    # Ensure current day's games exist
    if not any(g.get("game_id") for g in day_bp["games"]):
        _reveal_round_games(state, season, day_bp["round_number"], now=now)

    survivor_pool = Pool.objects.filter(pk=state["survivor_pool_id"]).first()
    bracket_pool = Pool.objects.filter(pk=state["bracket_pool_id"]).first()

    # Ensure alive bots have submitted their Survivor picks for this day before locking it
    if survivor_pool and state.get("created_bot_user_ids") and day_bp.get("survivor_day_id"):
        sday = SurvivorDay.objects.filter(pk=day_bp["survivor_day_id"]).first()
        if sday:
            _make_bot_survivor_picks_for_day(
                survivor_pool,
                season,
                sday,
                state["created_bot_user_ids"],
                year,
                cur_idx,
            )

    if live:
        state["current_day_live"] = True
        _reschedule_revealed_days(state, season, now=now)
        rng = random.Random(year * 409 + cur_idx * 19)
        live_results: List[Dict[str, Any]] = []
        for g_bp in day_bp["games"]:
            game = Game.objects.select_related("home_team", "away_team").get(pk=g_bp["game_id"])
            lh, la, clk = _compute_live_score(g_bp["true_home_score"], g_bp["true_away_score"], rng)
            game.home_score = lh
            game.away_score = la
            game.quarter = 2
            game.period_label = "2H"
            game.clock = clk
            game.is_final = False
            game.save(update_fields=["home_score", "away_score", "quarter", "period_label", "clock", "is_final"])
            live_results.append(
                {
                    "home": game.home_team.name,
                    "away": game.away_team.name,
                    "home_seed": game.home_seed,
                    "away_seed": game.away_seed,
                    "home_score": lh,
                    "away_score": la,
                    "clock": f"2H {clk}",
                }
            )
        return {
            "action": "live",
            "day_index": cur_idx,
            "round_name": day_bp["round_name"],
            "games_updated": len(live_results),
            "live_games": live_results,
            "standings": _collect_standings_snapshot(state, season),
        }

    # Finalize current day: shift current day (and prior days) into the past and future days forward
    state["current_day_index"] = cur_idx + 1
    state["current_day_live"] = False
    if cur_idx not in state["completed_day_indices"]:
        state["completed_day_indices"].append(cur_idx)

    _reschedule_revealed_days(state, season, now=now)

    # Apply true historical scores & mark final (batch-update earlier games, save last to fire post_save once)
    final_results: List[Dict[str, Any]] = []
    upsets: List[Dict[str, Any]] = []
    day_game_bps = day_bp["games"]
    last_pos = len(day_game_bps) - 1
    for pos, g_bp in enumerate(day_game_bps):
        game = Game.objects.select_related("home_team", "away_team").get(pk=g_bp["game_id"])
        game.home_score = int(g_bp["true_home_score"])
        game.away_score = int(g_bp["true_away_score"])
        game.quarter = 2
        game.period_label = ""
        game.clock = ""
        game.is_final = True
        if pos < last_pos:
            Game.objects.filter(pk=game.pk).update(
                home_score=game.home_score,
                away_score=game.away_score,
                quarter=2,
                period_label="",
                clock="",
                is_final=True,
            )
        else:
            game.save()

        winner_is_home = game.home_score > game.away_score
        win_team = game.home_team.name if winner_is_home else game.away_team.name
        win_seed = game.home_seed if winner_is_home else game.away_seed
        lose_team = game.away_team.name if winner_is_home else game.home_team.name
        lose_seed = game.away_seed if winner_is_home else game.home_seed
        win_score = game.home_score if winner_is_home else game.away_score
        lose_score = game.away_score if winner_is_home else game.home_score
        is_upset = bool(win_seed and lose_seed and win_seed > lose_seed)

        row = {
            "winner": win_team,
            "winner_seed": win_seed,
            "winner_score": win_score,
            "loser": lose_team,
            "loser_seed": lose_seed,
            "loser_score": lose_score,
            "is_upset": is_upset,
        }
        final_results.append(row)
        if is_upset:
            upsets.append(row)

    # Reveal next round's games if the next day belongs to an unrevealed round
    revealed_round_name: Optional[str] = None
    next_idx = state["current_day_index"]
    if next_idx < len(days):
        next_day_bp = days[next_idx]
        if not any(g.get("game_id") for g in next_day_bp["games"]):
            _reveal_round_games(state, season, next_day_bp["round_number"], now=now)
            revealed_round_name = next_day_bp["round_name"]
            # If First Four just finished and R64 just opened, submit bot brackets now
            if next_day_bp["round_number"] == 1 and bracket_pool and state.get("created_bot_user_ids"):
                User = get_user_model()
                bot_users = list(User.objects.filter(pk__in=state["created_bot_user_ids"]).order_by("id"))
                _submit_bot_brackets(bracket_pool, season, bot_users, year, now)

    # Ensure all Bracket & Survivor pools for this season are freshly graded
    build_or_sync_bracket_for_season(season)
    build_or_sync_survivor_days(season, slate_mode=SurvivorRules.SLATE_MODE_TOURNAMENT_DAILY)

    for b_pool in Pool.objects.filter(sport=season.sport, pool_type=Pool.POOL_TYPE_BRACKET):
        grade_and_rank_bracket_pool(b_pool, season)
    for s_pool in Pool.objects.filter(sport=season.sport, pool_type=Pool.POOL_TYPE_SURVIVOR):
        grade_and_rank_survivor_pool(s_pool, season, now=now)

    next_day = days[next_idx] if next_idx < len(days) else None

    return {
        "action": "finalized",
        "day_index": cur_idx,
        "round_name": day_bp["round_name"],
        "games_finalized": len(final_results),
        "results": final_results,
        "upsets": upsets,
        "revealed_round": revealed_round_name,
        "next_day": next_day,
        "is_complete": next_idx >= len(days),
        "standings": _collect_standings_snapshot(state, season),
    }


def advance_tournament_simulation(
    *,
    year: Optional[int] = None,
    steps: int = 1,
    live: bool = False,
    whole_round: bool = False,
    to_end: bool = False,
    state_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Advance an active tournament simulation by 1+ play days, by a full round,
    to the championship, or preview the current day in-progress (--live).
    """
    state = load_simulation_state(year, state_dir)
    season = Season.objects.filter(pk=state["season_id"]).first()
    if not season:
        raise SimulationError(
            f"Simulation season (id={state['season_id']}) no longer exists in the database."
        )

    now = now or timezone.now()
    step_reports: List[Dict[str, Any]] = []

    if live:
        report = _advance_single_day(state, season, live=True, now=now)
        save_simulation_state(state, state_dir)
        return [report]

    days = state["days"]
    if int(state["current_day_index"]) >= len(days):
        raise SimulationError("Tournament simulation is already complete (National Champion crowned).")

    if to_end:
        target_steps = len(days) - int(state["current_day_index"])
    elif whole_round:
        cur_round = days[int(state["current_day_index"])]["round_number"]
        target_steps = sum(
            1
            for d in days[int(state["current_day_index"]):]
            if d["round_number"] == cur_round
        )
    else:
        target_steps = max(1, int(steps or 1))

    for _ in range(target_steps):
        if int(state["current_day_index"]) >= len(days):
            break
        report = _advance_single_day(state, season, live=False, now=now)
        step_reports.append(report)
        save_simulation_state(state, state_dir)

    return step_reports


@transaction.atomic
def cleanup_tournament_simulation(
    *,
    year: Optional[int] = None,
    dry_run: bool = False,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Cleanly remove all database records created by a tournament simulation and
    restore any previously active CBB Season.
    """
    state = load_simulation_state(year, state_dir)
    target_year = int(state["year"])
    state_path = get_simulation_state_path(target_year, state_dir)

    pool_ids = list(state.get("created_pool_ids") or [])
    league_id = state.get("created_league_id")
    bot_ids = list(state.get("created_bot_user_ids") or [])
    season_id = state.get("season_id") if state.get("created_season") else None
    prev_season_id = state.get("previously_active_cbb_season_id")

    User = get_user_model()
    pools_qs = Pool.objects.filter(pk__in=pool_ids)
    league_qs = League.objects.filter(pk=league_id) if league_id else League.objects.none()
    bots_qs = User.objects.filter(pk__in=bot_ids)
    season_qs = Season.objects.filter(pk=season_id) if season_id else Season.objects.none()
    prev_season = Season.objects.filter(pk=prev_season_id).first() if prev_season_id else None

    summary = {
        "year": target_year,
        "dry_run": dry_run,
        "pools_deleted": pools_qs.count(),
        "leagues_deleted": league_qs.count(),
        "bots_deleted": bots_qs.count(),
        "seasons_deleted": season_qs.count(),
        "games_deleted": Game.objects.filter(season_id=season_id).count() if season_id else 0,
        "teams_deleted": Team.objects.filter(season_id=season_id).count() if season_id else 0,
        "restored_cbb_season": str(prev_season) if prev_season else None,
        "state_file": str(state_path),
    }

    if dry_run:
        return summary

    pools_qs.delete()
    league_qs.delete()
    bots_qs.delete()
    season_qs.delete()

    if prev_season:
        prev_season.is_active = True
        prev_season.save(update_fields=["is_active"])

    if state_path.exists():
        state_path.unlink()

    return summary
