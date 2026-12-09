"""
Celery tasks for multi-sport data syncing, ESPN live score polling, spread
locking, rankings, stats, and notifications.
"""
import logging
from datetime import timedelta
from typing import List, Optional

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .models import (
    Game,
    LeagueGame,
    LeagueRules,
    Period,
    Season,
    Sport,
)
from .services.live import fetch_and_store_live_scores, fetch_single_game_score
from .services.schedule import get_current_period, get_display_period
from .services.sports import get_sport_provider
from .services.sports.sync import (
    initialize_sport_season,
    sync_games,
    sync_periods,
    sync_rankings,
    sync_spreads,
    sync_team_stats,
    sync_teams,
)
from .services.spreads import get_spread_to_lock

logger = logging.getLogger(__name__)


def _resolve_target_seasons(
    season_year: Optional[int] = None,
    sport_slug: Optional[str] = None,
) -> List[Season]:
    """
    Resolve one or more Season objects for a task invocation:
    - Explicit season_year -> specific season (defaults to sport_slug='cfb' if omitted).
    - No season_year, explicit sport_slug -> active season for that sport.
    - Neither -> all active seasons across all active sports.
    """
    if season_year is not None:
        slug = sport_slug or "cfb"
        season = Season.objects.select_related("sport").filter(sport__slug=slug, year=season_year).first()
        if not season and sport_slug is None:
            season = Season.objects.select_related("sport").filter(year=season_year).first()
        return [season] if season else []

    qs = Season.objects.select_related("sport").filter(is_active=True, sport__is_active=True)
    if sport_slug:
        qs = qs.filter(sport__slug=sport_slug)
    return list(qs)


@shared_task(name="cfb.tasks.update_single_game")
def update_single_game(game_id: int) -> bool:
    """Update a single game's score from ESPN (sport-aware)."""
    try:
        game = Game.objects.select_related("home_team", "away_team", "season__sport").get(id=game_id)
        logger.debug("Updating game %s: %s @ %s", game_id, game.away_team.name, game.home_team.name)

        updated = fetch_single_game_score(game)
        if updated:
            logger.debug("Updated game %s from ESPN", game_id)
        else:
            logger.warning("Game %s was not found or could not be updated from ESPN", game_id)
        return updated

    except Game.DoesNotExist:
        logger.error("Game %s does not exist", game_id)
        return False
    except Exception as e:
        logger.error("Error updating game %s: %s", game_id, e, exc_info=True)
        return False


@shared_task(bind=True, name="cfb.tasks.poll_espn_scores", max_retries=3, default_retry_delay=60)
def poll_espn_scores(self):
    """
    Poll ESPN for live game scores across all active sports and update database.
    Only polls ESPN when there are active games (started but not final).
    """
    try:
        last_poll = cache.get(settings.REDIS_KEY_LAST_POLL)
        if last_poll:
            time_since_poll = timezone.now().timestamp() - last_poll
            if time_since_poll < 30:
                logger.debug("Skipping poll, last poll was %.1fs ago", time_since_poll)
                return

        now = timezone.now()
        active_seasons = list(Season.objects.filter(is_active=True, sport__is_active=True))
        if not active_seasons:
            logger.warning("No active seasons found")
            return

        start_date = now - timedelta(days=settings.GAME_CHECK_WINDOW_PAST)
        active_count = Game.objects.filter(
            season__in=active_seasons,
            kickoff__gte=start_date,
            is_final=False,
            kickoff__lte=now,
        ).count()

        if active_count == 0:
            logger.debug("No active games need polling")
            return

        updated_count = fetch_and_store_live_scores()
        cache.set(settings.REDIS_KEY_LAST_POLL, timezone.now().timestamp(), timeout=300)

        if updated_count:
            logger.info("ESPN poll: %s active games, %s updated", active_count, updated_count)
        else:
            logger.debug("ESPN poll: %s active games, none updated", active_count)

    except Exception as exc:
        logger.error("Error in ESPN polling task: %s", exc, exc_info=True)
        raise self.retry(exc=exc)


@shared_task(name="cfb.tasks.adjust_polling_interval")
def adjust_polling_interval():
    """Log polling interval state from Redis live state."""
    try:
        live_state = cache.get(settings.REDIS_KEY_LIVE_STATE)
        if not live_state:
            return
        if live_state.get("has_live_games", False):
            logger.debug("Live games detected: %s - Fast polling active", live_state.get("live_game_count", 0))
        else:
            logger.debug("No live games - Normal polling active")
    except Exception as e:
        logger.error("Error adjusting polling interval: %s", e, exc_info=True)


@shared_task(name="cfb.tasks.cleanup_old_game_cache")
def cleanup_old_game_cache():
    """Clean up old game cache entries from Redis."""
    try:
        cutoff_date = timezone.now() - timedelta(days=settings.GAME_CHECK_WINDOW_PAST + 1)
        old_games = Game.objects.filter(
            kickoff__lt=cutoff_date,
            is_final=True,
        ).values_list("external_id", flat=True)

        deleted_count = 0
        for external_id in old_games:
            if not external_id:
                continue
            cache_key = f"{settings.REDIS_KEY_GAME_PREFIX}{external_id}"
            if cache.delete(cache_key):
                deleted_count += 1

        if deleted_count > 0:
            logger.info("Cleaned up %s old game cache entries", deleted_count)
    except Exception as e:
        logger.error("Error cleaning up cache: %s", e, exc_info=True)


@shared_task(name="cfb.tasks.pull_calendar")
def pull_calendar(season_year: int, force: bool = False, sport_slug: str = "cfb"):
    """Pull/derive schedule periods (weeks, tournament rounds, etc.) for a season."""
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("Season %s (%s) not found", season_year, sport_slug)
            return
        for season in seasons:
            sync_periods(season, force=force)
    except Exception as e:
        logger.error("Error pulling periods for %s (%s): %s", season_year, sport_slug, e, exc_info=True)


@shared_task(bind=True, name="cfb.tasks.update_spreads", max_retries=3, default_retry_delay=300)
def update_spreads(
    self,
    season_year: int = None,
    season_type: str = "regular",
    week: int = None,
    sport_slug: str = None,
):
    """
    Periodic task to update game spreads/odds from each sport's data provider
    and lock spreads for Pick'em pools with ATS enabled.
    """
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("No matching season(s) found for update_spreads")
            return

        for season in seasons:
            provider = get_sport_provider(season.sport)
            if not provider.is_configured():
                logger.info("Provider %s not configured; skipping spreads for %s", provider.provider_key, season.sport.slug)
                continue

            period_obj = None
            target_season_type = season_type
            if week is not None:
                period_obj = Period.objects.filter(
                    season=season, number=week, season_type=target_season_type
                ).first()
            else:
                period_obj = get_current_period(season=season)
                if period_obj and season_type == "regular":
                    target_season_type = period_obj.season_type

            if not period_obj:
                logger.info("No current period found for %s %s; skipping spreads", season.sport.slug, season.year)
                continue

            sync_spreads(season, period_obj, season_type=target_season_type, provider=provider)
            lock_league_spreads_for_week(
                season_year=season.year,
                week=period_obj.number,
                season_type=target_season_type,
                sport_slug=season.sport.slug,
            )

    except Exception as exc:
        logger.error("Error in update_spreads task: %s", exc, exc_info=True)
        raise self.retry(exc=exc)


# Rankings often publish late on Monday (or Tuesday after long weeks).
RANKINGS_RETRY_COUNTDOWN = 24 * 60 * 60  # 1 day


@shared_task(
    bind=True,
    name="cfb.tasks.update_rankings",
    max_retries=3,
    default_retry_delay=RANKINGS_RETRY_COUNTDOWN,
)
def update_rankings(
    self,
    season_year: int = None,
    season_type: str = "regular",
    week: int = None,
    sport_slug: str = None,
):
    """
    Update poll rankings for a given season/period (or all active sports).
    Retries once per day up to 3 times if polls are not published yet.
    """
    from celery.exceptions import MaxRetriesExceededError, Retry

    def retry_next_day(exc: Optional[Exception] = None):
        try:
            if exc is not None:
                raise self.retry(exc=exc, countdown=RANKINGS_RETRY_COUNTDOWN)
            raise self.retry(countdown=RANKINGS_RETRY_COUNTDOWN)
        except MaxRetriesExceededError:
            logger.error(
                "update_rankings gave up after %s retries for %s %s%s",
                self.max_retries,
                season_year,
                season_type,
                f" period {week}" if week else "",
            )

    try:
        week_auto = week is None
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("No matching season(s) found for update_rankings")
            return

        any_usable = False
        for season in seasons:
            provider = get_sport_provider(season.sport)
            if not provider.is_configured():
                logger.info("Provider %s not configured; skipping rankings for %s", provider.provider_key, season.sport.slug)
                continue

            target_season_type = season_type
            period_obj = None
            if week is None:
                period_obj = get_current_period(season=season)
                if not period_obj:
                    continue
                if season_type == "regular":
                    target_season_type = period_obj.season_type
            elif week != 0:
                period_obj = Period.objects.filter(
                    season=season, number=week, season_type=target_season_type
                ).first()

            counts = sync_rankings(
                season,
                period=period_obj,
                season_type=target_season_type,
                provider=provider,
            )

            # New poll after period N games is often published as period N+1.
            if (
                counts["created"] == 0
                and counts["updated"] == 0
                and counts["skipped"] == 0
                and week_auto
                and period_obj is not None
            ):
                next_period = Period.objects.filter(
                    season=season,
                    number=period_obj.number + 1,
                    season_type=target_season_type,
                ).first()
                if next_period:
                    counts = sync_rankings(
                        season,
                        period=next_period,
                        season_type=target_season_type,
                        provider=provider,
                    )

            if counts["created"] or counts["updated"] or counts["skipped"]:
                any_usable = True
                logger.info(
                    "Rankings update complete for %s %s: %s created, %s updated, %s skipped",
                    season.sport.slug,
                    season.year,
                    counts["created"],
                    counts["updated"],
                    counts["skipped"],
                )

        if not any_usable and len(seasons) == 1:
            logger.warning(
                "No usable rankings returned (attempt %s/%s); retrying tomorrow",
                self.request.retries + 1,
                self.max_retries + 1,
            )
            retry_next_day()

    except Retry:
        raise
    except Exception as exc:
        logger.error("Error in update_rankings task: %s", exc, exc_info=True)
        retry_next_day(exc=exc)


# ============================================================================
# Season Initialization & Sync Tasks
# ============================================================================


@shared_task(name="cfb.tasks.pull_season_teams")
def pull_season_teams(season_year: int, force: bool = False, sport_slug: str = "cfb"):
    """Pull all teams for a season from the sport's data provider."""
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("Season %s (%s) not found", season_year, sport_slug)
            return
        for season in seasons:
            sync_teams(season, force=force)
    except Exception as e:
        logger.error("Error pulling teams for %s (%s): %s", season_year, sport_slug, e, exc_info=True)


@shared_task(name="cfb.tasks.pull_season_games")
def pull_season_games(
    season_year: int = None,
    season_type: str = "regular",
    force: bool = False,
    sport_slug: str = None,
    tournament: str = None,
):
    """
    Pull games for a season (or all active sports when called periodically).
    """
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("No matching season(s) found for pull_season_games")
            return

        for season in seasons:
            provider = get_sport_provider(season.sport)
            if not provider.is_configured():
                logger.info("Provider %s not configured; skipping games for %s", provider.provider_key, season.sport.slug)
                continue

            target_season_type = season_type
            if season_year is None and season_type == "regular":
                current_period = get_current_period(season=season)
                if current_period:
                    target_season_type = current_period.season_type

            sync_games(
                season,
                season_type=target_season_type,
                force=force,
                tournament=tournament,
                provider=provider,
            )
    except Exception as e:
        logger.error("Error pulling games for %s (%s): %s", season_year, sport_slug, e, exc_info=True)


@shared_task(name="cfb.tasks.lock_league_spreads_for_week")
def lock_league_spreads_for_week(
    season_year: int = None,
    season_type: str = "regular",
    week: int = None,
    sport_slug: str = None,
):
    """Lock spreads for all Pick'em pools with against_the_spread enabled."""
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("No matching season(s) found for lock_league_spreads_for_week")
            return

        for season in seasons:
            target_season_type = season_type
            if week is not None:
                period_obj = Period.objects.filter(
                    season=season, number=week, season_type=target_season_type
                ).first()
            else:
                period_obj = get_current_period(season=season)
                if period_obj and season_type == "regular":
                    target_season_type = period_obj.season_type

            if not period_obj:
                continue

            league_rules = LeagueRules.objects.filter(
                season=season,
                against_the_spread_enabled=True,
            ).select_related("league", "pool")

            if not league_rules.exists():
                continue

            total_locked = 0
            total_skipped = 0

            for rule in league_rules:
                pool = rule.pool
                spread_lock_weekday = rule.spread_lock_weekday

                league_games = LeagueGame.objects.filter(
                    pool=pool,
                    game__period=period_obj,
                    is_active=True,
                    locked_home_spread__isnull=True,
                ).select_related("game")

                for league_game in league_games:
                    game = league_game.game
                    spread_to_use, lock_target_date = get_spread_to_lock(game, spread_lock_weekday)

                    if not spread_to_use:
                        if timezone.now().date() < lock_target_date:
                            logger.debug("Skipping game %s until lock day %s", game.id, lock_target_date)
                        else:
                            logger.warning("No spreads found for game %s", game.id)
                        total_skipped += 1
                        continue

                    league_game.locked_home_spread = spread_to_use.home_spread
                    league_game.locked_away_spread = spread_to_use.away_spread
                    league_game.spread_locked_at = timezone.now()
                    league_game.save(update_fields=["locked_home_spread", "locked_away_spread", "spread_locked_at"])
                    total_locked += 1

            logger.info(
                "Spread locking complete for %s %s %s: %s locked, %s skipped",
                season.sport.slug,
                season.year,
                period_obj.display_name,
                total_locked,
                total_skipped,
            )

    except Exception as e:
        logger.error("Error in lock_league_spreads_for_week task: %s", e, exc_info=True)


@shared_task(name="cfb.tasks.initialize_season")
def initialize_season(season_year: int, force: bool = False, sport_slug: str = "cfb"):
    """Master task to initialize a complete season for any sport."""
    try:
        season = initialize_sport_season(sport_slug, season_year, force=force)
        logger.info(
            "Season %s (%s) initialization complete! %s teams, %s games",
            season.year,
            season.sport.slug,
            season.teams.count(),
            season.games.count(),
        )
    except Exception as e:
        logger.error("Error initializing season %s (%s): %s", season_year, sport_slug, e, exc_info=True)


def _team_records_lock_key(season_year: int, sport_slug: str = "cfb") -> str:
    return f"team-records-lock:{sport_slug}:{season_year}"


def _team_records_pending_key(season_year: int, sport_slug: str = "cfb") -> str:
    return f"team-records-pending:{sport_slug}:{season_year}"


def _team_records_queued_key(season_year: int, sport_slug: str = "cfb") -> str:
    return f"team-records-queued:{sport_slug}:{season_year}"


def queue_team_records_update(season_year: int, countdown: int = 10, sport_slug: str = "cfb"):
    """Debounce team-record rebuilds per sport & season."""
    cache.set(_team_records_pending_key(season_year, sport_slug), True, timeout=300)
    if cache.add(_team_records_queued_key(season_year, sport_slug), True, timeout=countdown + 5):
        update_team_records_async.apply_async(args=[season_year, sport_slug], countdown=countdown)
        logger.debug(
            "Queued debounced team records update for %s %s (countdown=%ss)",
            sport_slug,
            season_year,
            countdown,
        )


@shared_task(name="cfb.tasks.update_team_records_async")
def update_team_records_async(season_year: int, sport_slug: str = "cfb"):
    """Asynchronously update team records for a given sport season."""
    from cfb.services.records import update_team_records

    lock_key = _team_records_lock_key(season_year, sport_slug)
    pending_key = _team_records_pending_key(season_year, sport_slug)
    queued_key = _team_records_queued_key(season_year, sport_slug)

    cache.delete(queued_key)

    if not cache.add(lock_key, True, timeout=180):
        cache.set(pending_key, True, timeout=300)
        return {
            "success": True,
            "season_year": season_year,
            "sport": sport_slug,
            "skipped": "locked",
        }

    try:
        last_result = None
        passes = 0
        while True:
            cache.delete(pending_key)
            passes += 1
            last_result = update_team_records(season_year, sport_slug=sport_slug)
            if not cache.get(pending_key):
                break

        return {
            "success": True,
            "season_year": season_year,
            "sport": sport_slug,
            "games_processed": last_result["games_processed"],
            "ats_games_processed": last_result.get("ats_games_processed", 0),
            "teams_updated": last_result["teams_updated"],
            "passes": passes,
        }

    except Exception as e:
        logger.error("Error updating team records for %s %s: %s", sport_slug, season_year, e, exc_info=True)
        return {
            "success": False,
            "season_year": season_year,
            "sport": sport_slug,
            "error": str(e),
        }
    finally:
        cache.delete(lock_key)
        if cache.get(pending_key):
            queue_team_records_update(season_year, countdown=5, sport_slug=sport_slug)


@shared_task(bind=True, name="cfb.tasks.update_team_stats", max_retries=3, default_retry_delay=300)
def update_team_stats(self, season_year: int = None, week: int = None, sport_slug: str = None):
    """Update team season statistics from each sport's data provider."""
    try:
        seasons = _resolve_target_seasons(season_year=season_year, sport_slug=sport_slug)
        if not seasons:
            logger.error("No matching season(s) found for update_team_stats")
            return

        for season in seasons:
            provider = get_sport_provider(season.sport)
            if not provider.is_configured():
                logger.info("Provider %s not configured; skipping team stats for %s", provider.provider_key, season.sport.slug)
                continue

            if week is not None:
                period_obj = Period.objects.filter(season=season, number=week).first()
            else:
                period_obj = get_current_period(season=season)

            sync_team_stats(season, period=period_obj, provider=provider)

    except Exception as exc:
        logger.error("Error in update_team_stats task: %s", exc, exc_info=True)
        raise self.retry(exc=exc)


@shared_task(name="cfb.tasks.send_pick_reminders")
def send_pick_reminders():
    """
    Email incomplete pickers for pools with reminders enabled across all active
    sports once the window opens before each pool's first game of the period.
    """
    try:
        from .services.reminders import process_league_reminders

        active_seasons = list(Season.objects.select_related("sport").filter(is_active=True, sport__is_active=True))
        if not active_seasons:
            return {"status": "no_week"}

        totals = {"sent": 0, "skipped": 0, "failed": 0, "processed": 0}
        last_period_id = None
        any_period = False
        any_leagues = False

        for season in active_seasons:
            period = get_current_period(season=season) or get_display_period(season=season)
            if not period:
                continue
            any_period = True
            last_period_id = period.id

            rules_qs = LeagueRules.objects.filter(
                season=season,
                pick_reminder_emails_enabled=True,
                pool__is_active=True,
                league__is_active=True,
            ).select_related("league", "pool")

            if not rules_qs.exists():
                continue
            any_leagues = True

            for rules in rules_qs:
                result = process_league_reminders(rules, period)
                if result["status"] == "processed":
                    totals["processed"] += 1
                    totals["sent"] += result["sent"]
                    totals["skipped"] += result["skipped"]
                    totals["failed"] += result["failed"]

        if not any_period:
            return {"status": "no_week"}
        if not any_leagues:
            return {"status": "no_leagues", "week_id": last_period_id}

        return {"status": "ok", "week_id": last_period_id, **totals}

    except Exception as e:
        logger.error("Error in send_pick_reminders task: %s", e, exc_info=True)
        raise


@shared_task(ignore_result=True)
def send_weekly_pick_pushes():
    from .services.weekly_push import deliver_pending_pushes
    from .services.slate_alerts import discover_events

    discover_events()
    deliver_pending_pushes()
