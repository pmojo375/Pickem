from datetime import datetime
from typing import Optional, Tuple, Union

from django.utils import timezone

from ..models import League, LeagueGame, Period, Pool, Season, Sport


def _resolve_season(season: Optional[Season], sport: Optional[Union[Sport, str]] = None) -> Optional[Season]:
    if season is not None:
        return season
    return Season.get_active(sport=sport)


def get_current_period(
    season: Optional[Season] = None,
    now: Optional[datetime] = None,
    sport: Optional[Union[Sport, str]] = None,
) -> Optional[Period]:
    """
    Get the Period that actually contains `now` on the calendar.

    Background jobs (spreads, rankings, stats) must use this so they do not
    treat a future period as current before it starts.
    """
    now = now or timezone.now()
    season = _resolve_season(season, sport=sport)
    if not season:
        return None

    local_today = timezone.localtime(now).date()

    # Prefer a period whose start_at falls on today (handles adjacent-period overlap)
    matching = list(
        Period.objects.filter(
            season=season,
            start_at__lte=now,
            end_at__gte=now,
        ).order_by("-start_at", "number")
    )
    if not matching:
        return None

    for period in matching:
        if timezone.localtime(period.start_at).date() == local_today:
            return period
    return matching[-1]


def get_display_period(
    season: Optional[Season] = None,
    now: Optional[datetime] = None,
    sport: Optional[Union[Sport, str]] = None,
) -> Optional[Period]:
    """
    Period to show in Settings/Picks.

    Same as get_current_period during the season; before period 1, returns the
    next upcoming period so the UI is not empty.
    """
    now = now or timezone.now()
    season = _resolve_season(season, sport=sport)
    if not season:
        return None

    period = get_current_period(season=season, now=now)
    if period:
        return period

    return (
        Period.objects.filter(season=season, start_at__gt=now)
        .order_by("start_at", "number")
        .first()
    )


def get_live_period(
    pool_or_league: Optional[Union[Pool, League]],
    now: Optional[datetime] = None,
    season: Optional[Season] = None,
) -> Optional[Period]:
    """Keep the prior period's slate visible until this pool's first game starts.

    Uses the same timestamp windows as the live page, rather than provider
    numbers. Once a current-period game has started, stay on that period even
    between games or after all games are final. Picks/Settings remain unchanged.
    """
    now = now or timezone.now()

    pool: Optional[Pool] = None
    if isinstance(pool_or_league, Pool):
        pool = pool_or_league
        sport = pool.sport
    elif isinstance(pool_or_league, League):
        pool = pool_or_league.get_default_pool(create=False)
        sport = pool.sport if pool else None
    else:
        sport = None

    resolved_season = _resolve_season(season, sport=sport)
    period = get_display_period(season=resolved_season, now=now)
    if period is None or pool_or_league is None:
        return period

    if pool is not None:
        games = LeagueGame.objects.filter(
            pool=pool, is_active=True, game__season=period.season
        )
    else:
        games = LeagueGame.objects.filter(
            league=pool_or_league, is_active=True, game__season=period.season
        )

    start, end = get_period_datetime_range(period)
    if games.filter(
        game__kickoff__range=(start, end), game__kickoff__lte=now
    ).exists():
        return period

    previous_period = (
        Period.objects.filter(season=period.season, start_at__lt=period.start_at)
        .order_by("-start_at", "-pk")
        .first()
    )
    if previous_period:
        start, end = get_period_datetime_range(previous_period)
        if games.filter(
            game__kickoff__range=(start, end), game__kickoff__lte=now
        ).exists():
            return previous_period
    return period


def get_period_datetime_range(period: Period) -> Tuple[datetime, datetime]:
    """Return a Period's timezone-aware (start_at, end_at) timestamp bounds."""
    start = period.start_at
    end = period.end_at
    if timezone.is_naive(start):
        start = timezone.make_aware(start)
    if timezone.is_naive(end):
        end = timezone.make_aware(end)
    return start, end


# Backwards-compatible aliases
get_current_week = get_current_period
get_display_week = get_display_period
get_live_week = get_live_period
get_week_datetime_range = get_period_datetime_range
