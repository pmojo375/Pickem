import copy
import logging
import threading
from typing import Any, Dict, Optional, Tuple

from django.db import connections, transaction

from cfb.models import BracketRules, League, LeagueRules, Pool, Season, Sport, SurvivorRules

logger = logging.getLogger(__name__)

# season_end_period and lock_at are season-specific.
RULES_SKIP_FIELDS = {
    "id",
    "pk",
    "season",
    "season_id",
    "season_end_period",
    "season_end_period_id",
    "lock_at",
    "created_at",
    "updated_at",
}


class SeasonAlreadyExistsError(ValueError):
    """Raised when attempting to start a season year that already exists for a sport."""


def _clone_rules_queryset(model_cls, previous_season: Season, new_season: Season) -> int:
    copied = 0
    for rules in model_cls.objects.filter(season=previous_season).select_related("pool"):
        data: Dict[str, Any] = {}
        for field in rules._meta.concrete_fields:
            if field.primary_key or field.name in RULES_SKIP_FIELDS or field.attname in RULES_SKIP_FIELDS:
                continue
            value = getattr(rules, field.attname)
            if isinstance(value, (dict, list)):
                value = copy.deepcopy(value)
            data[field.attname] = value
        data["season_id"] = new_season.id
        model_cls.objects.create(**data)
        copied += 1
    return copied


def _clone_league_rules(previous_season: Season, new_season: Season) -> int:
    """Copy every Pick'em, Bracket, and Survivor rules row from the previous season onto the new season."""
    return (
        _clone_rules_queryset(LeagueRules, previous_season, new_season)
        + _clone_rules_queryset(BracketRules, previous_season, new_season)
        + _clone_rules_queryset(SurvivorRules, previous_season, new_season)
    )


def _run_initialize_in_thread(year: int, sport_slug: str) -> None:
    """Run sport season init in-process when no Celery worker is available."""
    try:
        from cfb.tasks import initialize_season

        initialize_season(year, sport_slug=sport_slug)
    except Exception:
        logger.exception("Background initialize_season failed for %s (%s)", year, sport_slug)
    finally:
        connections.close_all()


def _start_initialize(year: int, sport_slug: str = "cfb") -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Start provider initialization for a sport season.

    Prefers a live Celery worker. If none is reachable, runs the same task in a
    background thread so season creation still pulls periods/teams/games.

    Returns (started, mode, error) where mode is "queued" or "background".
    """
    from cfb.tasks import initialize_season

    try:
        inspect = initialize_season.app.control.inspect(timeout=1.0)
        if inspect and inspect.ping():
            initialize_season.delay(year, sport_slug=sport_slug)
            logger.info("Queued initialize_season for %s (%s) on Celery", year, sport_slug)
            return True, "queued", None
    except Exception as exc:
        logger.warning("Celery unavailable for initialize_season %s (%s): %s", year, sport_slug, exc)

    thread = threading.Thread(
        target=_run_initialize_in_thread,
        args=(year, sport_slug),
        daemon=True,
        name=f"initialize-season-{sport_slug}-{year}",
    )
    thread.start()
    logger.info("Started initialize_season for %s (%s) in a background thread", year, sport_slug)
    return True, "background", None


def start_new_season(year: int, name: str = "", sport_slug: str = "cfb") -> Dict[str, Any]:
    """
    Deactivate the current season for `sport_slug`, create and activate a new one,
    copy pool rules for that sport, pause that sport's pools (and leagues whose
    pools are only in that sport), and kick off provider initialization.
    """
    sport = Sport.get_default(sport_slug)
    season_name = (name or "").strip() or (
        f"{year} Season" if sport.slug == "cfb" else f"{year} {sport.short_name} Season"
    )

    with transaction.atomic():
        if Season.objects.filter(sport=sport, year=year).exists():
            raise SeasonAlreadyExistsError(
                f"A {sport.name} season for {year} already exists. Choose a different year."
            )

        previous: Optional[Season] = Season.objects.filter(sport=sport, is_active=True).first()
        Season.objects.filter(sport=sport, is_active=True).update(is_active=False)

        season = Season.objects.create(
            sport=sport,
            year=year,
            name=season_name,
            is_active=True,
        )

        rules_copied = 0
        if previous:
            rules_copied = _clone_league_rules(previous, season)

        pools_paused = Pool.objects.filter(sport=sport).update(
            is_active=False,
            season_opt_in_required=True,
        )

        # Pause leagues that have no active pools in other sports (preserves
        # single-sport CFB opt-in workflow without disrupting multi-sport leagues).
        other_active_league_ids = set(
            Pool.objects.exclude(sport=sport)
            .filter(is_active=True)
            .values_list("league_id", flat=True)
        )
        leagues_to_pause_qs = League.objects.exclude(pk__in=other_active_league_ids)
        if sport.slug != "cfb":
            leagues_to_pause_qs = leagues_to_pause_qs.filter(pools__sport=sport).distinct()
        leagues_paused = leagues_to_pause_qs.update(
            is_active=False,
            season_opt_in_required=True,
        )

    initialize_queued, initialize_mode, initialize_error = _start_initialize(year, sport_slug=sport.slug)

    return {
        "sport": sport,
        "season": season,
        "previous_season": previous,
        "rules_copied": rules_copied,
        "pools_paused": pools_paused,
        "leagues_paused": leagues_paused,
        "initialize_queued": initialize_queued,
        "initialize_mode": initialize_mode,
        "initialize_error": initialize_error,
    }
