from ..models import Game, Season
import logging
import requests
from django.utils import timezone
from datetime import timedelta
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)


# Prefer site.web — site.api is intermittently blocked / rate-limited
ESPN_SCOREBOARD_URLS = (
    "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
    "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
)


def _fetch_scoreboard(params: dict) -> Optional[Dict[str, Any]]:
    """Fetch ESPN scoreboard JSON, trying web then site.api."""
    last_error = None
    for url in ESPN_SCOREBOARD_URLS:
        try:
            resp = requests.get(
                url,
                params=params,
                timeout=20,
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
    Extract down & distance / ball spot from ESPN competition.situation.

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
        # Fallback if short text is missing
        return full[:32], ball_on[:32]
    return "", ""


def _matches_team(team, competitor):
    """Match a stored team to ESPN, including older rows without an ESPN ID."""
    details = competitor.get("team") or {}
    espn_id = details.get("id") or competitor.get("id")
    if team.espn_id and espn_id:
        return str(team.espn_id) == str(espn_id)

    names = {str(details.get(key) or "").strip().casefold()
             for key in ("location", "displayName", "shortDisplayName")}
    name = team.name.strip().casefold()
    abbreviation = (team.abbreviation or "").strip().casefold()
    if name and name in names:
        return True
    feed_abbreviation = (details.get("abbreviation") or "").strip().casefold()
    return bool(abbreviation and abbreviation == feed_abbreviation)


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
    assignments = [(home, away) for home, away in ((first, second), (second, first))
                   if _matches_team(game.home_team, home) and _matches_team(game.away_team, away)]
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
        # Still apply period/clock if score text is weird — default to 0.
        home_score = 0
        away_score = 0

    is_final = status_state == "post"
    period = status.get("period")
    clock = status.get("displayClock", "")
    possession = _possession_side(competition, home_competitor, away_competitor, is_final)
    down_distance_text, ball_on = _situation_down_and_distance(competition, is_final)

    if home_competitor.get("homeAway") == "away" and (
        getattr(game, "home_score", None) is None or (is_final and not getattr(game, "is_final", False))
    ):
        logger.warning("ESPN and BigPicks disagree on the designated home team for game %s", game.pk)

    game.home_score = home_score
    game.away_score = away_score
    game.is_final = is_final
    game.quarter = period
    game.clock = clock
    game.possession = possession
    game.down_distance_text = down_distance_text
    game.ball_on = ball_on
    game.save(
        update_fields=[
            "home_score",
            "away_score",
            "is_final",
            "quarter",
            "clock",
            "possession",
            "down_distance_text",
            "ball_on",
        ]
    )
    # Grading + MemberWeek updates happen in the Game post_save signal
    # (cfb.signals.game_finalized) when the game newly becomes final.

    return True


def fetch_single_game_score(game: Game) -> bool:
    """
    Fetch score for a single game from ESPN API.
    Updates Game record with current score, quarter, clock, possession,
    down/distance, and final status.
    
    Returns True if the game was updated, False otherwise.
    """
    if not game.external_id:
        return False
    
    try:
        import pytz
        eastern = pytz.timezone("America/New_York")
        game_date = game.kickoff.astimezone(eastern).date()
        params = {"dates": game_date.strftime("%Y%m%d"), "limit": 300}

        data = _fetch_scoreboard(params)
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
    Grade picks and refresh MemberWeek/MemberSeason for a completed game.

    Delegates to scoring.update_member_week_for_game so ATS / force_hooks /
    push handling stays in one place.
    """
    from .scoring import update_member_week_for_game

    return update_member_week_for_game(game)


def fetch_and_store_live_scores() -> int:
    """
    Fetch live scores from ESPN API for games that have started or finished.
    Updates Game records with current scores, quarter, clock, possession,
    down/distance, and final status.
    """
    import pytz

    updated = 0
    
    # Get all games from the current week that aren't finalized yet or need checking
    now = timezone.now()
    start_of_week = now - timedelta(days=7)
    
    # Get all games in current window for the active season
    games_qs = Game.objects.filter(
        kickoff__gte=start_of_week,
        kickoff__lte=now + timedelta(days=1)
    ).select_related('home_team', 'away_team')
    active_season = Season.objects.filter(is_active=True).first()
    if active_season:
        games_qs = games_qs.filter(season=active_season)

    games = list(games_qs)
    if not games:
        return 0

    # ESPN scoreboard dates are US/Eastern calendar days, not UTC.
    eastern = pytz.timezone("America/New_York")
    dates_needed = {now.astimezone(eastern).date()}
    for game in games:
        if game.kickoff:
            dates_needed.add(game.kickoff.astimezone(eastern).date())

    events_by_espn_id = {}
    for check_date in sorted(dates_needed):
        try:
            params = {"dates": check_date.strftime("%Y%m%d"), "limit": 300}
            data = _fetch_scoreboard(params)
            if not data:
                continue
            for event in data.get("events", []):
                event_id = str(event.get("id", ""))
                if event_id:
                    events_by_espn_id[event_id] = event
        except requests.RequestException as e:
            # Don't abort the whole poll if one day fails — other dates can still update.
            logger.warning("Error fetching ESPN scores for %s: %s", check_date, e)
            continue

    if not events_by_espn_id:
        return 0

    for game in games:
        if not game.external_id or game.external_id not in events_by_espn_id:
            continue

        if _apply_event_to_game(game, events_by_espn_id[game.external_id]):
            updated += 1

    return updated
