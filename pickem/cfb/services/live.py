import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any, Dict, Optional, Tuple

import requests
from django.conf import settings
from django.utils import timezone

from ..models import Game, Season, Sport

logger = logging.getLogger(__name__)


# Legacy default URLs kept for backwards compatibility (football/college-football)
ESPN_SCOREBOARD_URLS = (
    "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
    "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
)


def get_espn_scoreboard_urls(sport: Optional[Sport] = None) -> Tuple[str, ...]:
    """Return ordered ESPN scoreboard URLs (web first, then site.api) for a sport."""
    sport_path = (sport.espn_sport_path if sport else "").strip()
    if not sport_path:
        return ESPN_SCOREBOARD_URLS

    web_tpl = getattr(
        settings,
        "ESPN_WEB_SCOREBOARD_URL_TEMPLATE",
        "https://site.web.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard",
    )
    api_tpl = getattr(
        settings,
        "ESPN_API_SCOREBOARD_URL_TEMPLATE",
        "https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard",
    )
    return (
        web_tpl.format(sport_path=sport_path),
        api_tpl.format(sport_path=sport_path),
    )


def _fetch_scoreboard(params: dict, sport: Optional[Sport] = None) -> Optional[Dict[str, Any]]:
    """Fetch ESPN scoreboard JSON for a sport, trying site.web then site.api."""
    urls = get_espn_scoreboard_urls(sport)
    req_params = dict(params)
    if sport and sport.espn_groups and "groups" not in req_params:
        req_params["groups"] = sport.espn_groups

    last_error = None
    timeout = getattr(settings, "ESPN_API_TIMEOUT", 20)
    for url in urls:
        try:
            resp = requests.get(
                url,
                params=req_params,
                timeout=timeout,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            last_error = e
            continue
    if last_error:
        raise last_error
    return None


def _possession_side(competition, home_competitor, away_competitor, is_final: bool) -> str:
    """
    Map ESPN situation.possession (ESPN team id) to 'home' / 'away' / ''.
    """
    if is_final:
        return ""
    situation = competition.get("situation") or {}
    possession_id = situation.get("possession")
    if possession_id is None or possession_id == "":
        return ""
    possession_id = str(possession_id)
    if str(home_competitor.get("id", "")) == possession_id:
        return "home"
    if str(away_competitor.get("id", "")) == possession_id:
        return "away"
    return ""


def _situation_down_and_distance(competition, is_final: bool) -> tuple[str, str]:
    """
    Extract down & distance / ball spot from ESPN competition.situation (football).

    Returns (down_distance_text, ball_on), e.g. ("3rd & 5", "MSST 30").
    Cleared when the game is final or ESPN has no active down (kickoff/XP/etc).
    """
    if is_final:
        return "", ""
    situation = competition.get("situation") or {}
    if not situation:
        return "", ""

    # ESPN uses down/distance of -1 between plays (extra points, kickoffs, etc.)
    down = situation.get("down")
    try:
        down_num = int(down) if down is not None and down != "" else 0
    except (TypeError, ValueError):
        down_num = 0

    short = (situation.get("shortDownDistanceText") or "").strip()
    full = (situation.get("downDistanceText") or "").strip()
    ball_on = (situation.get("possessionText") or "").strip()

    if down_num > 0 and short:
        return short[:32], ball_on[:32]
    if down_num > 0 and full:
        return full[:32], ball_on[:32]
    return "", ""


def _format_period_label(sport: Optional[Sport], status: dict, is_final: bool) -> str:
    """Format a sport-appropriate live period label (e.g. Q2, 1H, 2H, OT, Halftime)."""
    if is_final:
        return ""
    status_type = status.get("type") or {}
    type_name = (status_type.get("name") or "").upper()
    period = status.get("period")
    try:
        period_num = int(period) if period is not None else None
    except (TypeError, ValueError):
        period_num = None

    if sport is not None:
        return sport.format_game_period(period_num, status_name=type_name)
    if type_name == "STATUS_HALFTIME":
        return "Halftime"
    return f"Q{period_num}" if period_num and period_num > 0 else ""


def _extract_linescores(competitor: dict) -> list[int]:
    scores: list[int] = []
    for entry in competitor.get("linescores") or []:
        val = entry.get("value")
        if val is None or val == "":
            continue
        try:
            scores.append(int(val))
        except (TypeError, ValueError):
            continue
    return scores


def _matches_team(team, competitor):
    """Match a stored team to ESPN, including older rows without an ESPN ID."""
    details = competitor.get("team") or {}
    espn_id = details.get("id") or competitor.get("id")
    if team.espn_id and espn_id:
        return str(team.espn_id) == str(espn_id)

    names = {
        str(details.get(key) or "").strip().casefold()
        for key in ("location", "displayName", "shortDisplayName")
    }
    name = team.name.strip().casefold()
    abbreviation = (team.abbreviation or "").strip().casefold()
    if name and name in names:
        return True
    feed_abbreviation = (details.get("abbreviation") or "").strip().casefold()
    return bool(abbreviation and abbreviation == feed_abbreviation)


def _game_sport(game: Game) -> Optional[Sport]:
    season = getattr(game, "season", None)
    if season is not None and getattr(season, "sport_id", None) is not None:
        return season.sport
    return None


def _apply_event_to_game(game: Game, event: dict) -> bool:
    """Update a Game from an ESPN scoreboard event. Returns True if applied."""
    status = event.get("status", {})
    status_type = status.get("type", {})
    status_state = status_type.get("state", "")

    if status_state not in ["in", "post"]:
        return False

    competitions = event.get("competitions", [])
    if not competitions:
        return False

    competition = competitions[0]
    competitors = competition.get("competitors", [])

    if len(competitors) != 2:
        return False
    first, second = competitors
    assignments = [
        (home, away)
        for home, away in ((first, second), (second, first))
        if _matches_team(game.home_team, home) and _matches_team(game.away_team, away)
    ]
    if len(assignments) != 1:
        logger.warning("Cannot match ESPN competitors to teams for game %s", game.pk)
        return False
    home_competitor, away_competitor = assignments[0]

    def _parse_score(raw) -> int:
        # ESPN often sends "" for a true 0 before the first points.
        if raw is None or raw == "":
            return 0
        return int(raw)

    try:
        home_score = _parse_score(home_competitor.get("score", 0))
        away_score = _parse_score(away_competitor.get("score", 0))
    except (ValueError, TypeError):
        home_score = 0
        away_score = 0

    sport = _game_sport(game)
    is_football = sport.is_football if sport is not None else True

    is_final = status_state == "post"
    period = status.get("period")
    period_label = _format_period_label(sport, status, is_final)
    clock = status.get("displayClock", "")

    if is_football:
        possession = _possession_side(competition, home_competitor, away_competitor, is_final)
        down_distance_text, ball_on = _situation_down_and_distance(competition, is_final)
    else:
        possession = ""
        down_distance_text, ball_on = "", ""

    if home_competitor.get("homeAway") == "away" and (
        getattr(game, "home_score", None) is None or (is_final and not getattr(game, "is_final", False))
    ):
        logger.warning("ESPN and BigPicks disagree on the designated home team for game %s", game.pk)

    sport_data = dict(getattr(game, "sport_data", None) or {})
    short_detail = (status_type.get("shortDetail") or "").strip()
    if short_detail:
        sport_data["status_detail"] = short_detail

    home_linescores = _extract_linescores(home_competitor)
    away_linescores = _extract_linescores(away_competitor)
    if home_linescores or away_linescores:
        sport_data["period_scores"] = {
            "home": home_linescores,
            "away": away_linescores,
        }

    if is_football:
        if down_distance_text:
            sport_data["down_distance_text"] = down_distance_text
        else:
            sport_data.pop("down_distance_text", None)
        if ball_on:
            sport_data["ball_on"] = ball_on
        else:
            sport_data.pop("ball_on", None)
        if possession:
            sport_data["possession"] = possession
        else:
            sport_data.pop("possession", None)

    game.home_score = home_score
    game.away_score = away_score
    game.is_final = is_final
    game.quarter = period
    game.period_label = period_label
    game.clock = clock
    game.possession = possession
    game.down_distance_text = down_distance_text
    game.ball_on = ball_on
    game.sport_data = sport_data
    game.save(
        update_fields=[
            "home_score",
            "away_score",
            "is_final",
            "quarter",
            "period_label",
            "clock",
            "possession",
            "down_distance_text",
            "ball_on",
            "sport_data",
        ]
    )
    # Grading + MemberPeriod updates happen in the Game post_save signal
    # (cfb.signals.game_finalized) when the game newly becomes final.

    return True


def _is_simulation_game(game: Game) -> bool:
    if (game.sport_data or {}).get("simulation"):
        return True
    if game.external_id and str(game.external_id).startswith("sim-"):
        return True
    return False


def fetch_single_game_score(game: Game) -> bool:
    """
    Fetch score for a single game from ESPN API (using the game's sport endpoint).
    Updates Game record with current score, period, clock, and sport-specific live state.

    Returns True if the game was updated, False otherwise.
    """
    if not game.external_id or _is_simulation_game(game):
        return False

    try:
        import pytz
        eastern = pytz.timezone("America/New_York")
        game_date = game.kickoff.astimezone(eastern).date()
        params = {"dates": game_date.strftime("%Y%m%d"), "limit": 300}
        sport = _game_sport(game)

        data = _fetch_scoreboard(params, sport=sport)
        if not data:
            return False

        for event in data.get("events", []):
            if str(event.get("id", "")) == game.external_id:
                return _apply_event_to_game(game, event)

        return False

    except requests.RequestException as e:
        logger.warning("Error fetching ESPN scores for game %s: %s", game.id, e)
        return False


def grade_picks_for_game(game: Game) -> int:
    """
    Grade picks and refresh MemberPeriod/MemberSeason for a completed game.

    Delegates to scoring.update_member_week_for_game so ATS / force_hooks /
    push handling stays in one place.
    """
    from .scoring import update_member_week_for_game

    return update_member_week_for_game(game)


def fetch_and_store_live_scores(sport: Optional[Sport | str] = None) -> int:
    """
    Fetch live scores from ESPN API across all active sports (or a specific sport)
    for games that have started or finished recently.
    """
    import pytz

    now = timezone.now()
    start_of_window = now - timedelta(days=7)

    active_seasons_qs = Season.objects.select_related("sport").filter(is_active=True)
    if sport is not None:
        if isinstance(sport, str):
            active_seasons_qs = active_seasons_qs.filter(sport__slug=sport)
        else:
            active_seasons_qs = active_seasons_qs.filter(sport=sport)

    active_seasons = list(active_seasons_qs)

    games_qs = Game.objects.filter(
        kickoff__gte=start_of_window,
        kickoff__lte=now + timedelta(days=1),
    ).select_related("home_team", "away_team", "season__sport")

    if active_seasons:
        games_qs = games_qs.filter(season__in=active_seasons)

    games = [g for g in games_qs if not _is_simulation_game(g)]
    if not games:
        return 0

    # Group games by sport so each sport polls its own ESPN scoreboard endpoint
    games_by_sport: Dict[int, Tuple[Optional[Sport], list[Game]]] = {}
    for game in games:
        sp = _game_sport(game)
        sp_key = sp.pk if sp else 0
        if sp_key not in games_by_sport:
            games_by_sport[sp_key] = (sp, [])
        games_by_sport[sp_key][1].append(game)

    eastern = pytz.timezone("America/New_York")
    updated = 0

    for _, (sp, sport_games) in games_by_sport.items():
        dates_needed = {now.astimezone(eastern).date()}
        for game in sport_games:
            if game.kickoff:
                dates_needed.add(game.kickoff.astimezone(eastern).date())

        events_by_espn_id = {}
        for check_date in sorted(dates_needed):
            try:
                params = {"dates": check_date.strftime("%Y%m%d"), "limit": 300}
                data = _fetch_scoreboard(params, sport=sp)
                if not data:
                    continue
                for event in data.get("events", []):
                    event_id = str(event.get("id", ""))
                    if event_id:
                        events_by_espn_id[event_id] = event
            except requests.RequestException as e:
                logger.warning(
                    "Error fetching ESPN scores for %s on %s: %s",
                    sp.slug if sp else "default",
                    check_date,
                    e,
                )
                continue

        if not events_by_espn_id:
            continue

        for game in sport_games:
            if not game.external_id or game.external_id not in events_by_espn_id:
                continue
            if _apply_event_to_game(game, events_by_espn_id[game.external_id]):
                updated += 1

    return updated
