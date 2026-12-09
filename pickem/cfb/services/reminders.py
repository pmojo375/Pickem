"""Pick reminder emails for members with incomplete period picks."""
import logging
import smtplib
from datetime import timedelta
from typing import Optional, Union
from urllib.parse import urljoin

from django.conf import settings
from django.core.cache import cache
from django.core.mail import BadHeaderError, send_mail
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from cfb.models import (
    League,
    LeagueGame,
    LeagueMembership,
    LeagueRules,
    Period,
    Pick,
    Pool,
    user_notification_emails,
)

logger = logging.getLogger(__name__)


def _resolve_pool_and_league(pool_or_league: Union[Pool, League], *, pool: Optional[Pool] = None, sport=None):
    if isinstance(pool_or_league, Pool):
        return pool_or_league, pool_or_league.league
    if pool is not None:
        return pool, pool.league
    return pool_or_league.get_default_pool(sport=sport, create=False), pool_or_league


def reminder_cache_key(pool_or_league_id: int, period_id: int) -> str:
    return f"{settings.REDIS_KEY_PICK_REMINDER_PREFIX}{pool_or_league_id}:{period_id}"


def already_sent(pool_or_league_id: int, period_id: int) -> bool:
    return bool(cache.get(reminder_cache_key(pool_or_league_id, period_id)))


def mark_sent(pool_or_league_id: int, period_id: int) -> None:
    cache.set(
        reminder_cache_key(pool_or_league_id, period_id),
        True,
        timeout=settings.REDIS_KEY_PICK_REMINDER_TTL,
    )


def first_league_kickoff(league_or_pool: Union[League, Pool], week: Period, *, pool: Optional[Pool] = None):
    resolved_pool, league = _resolve_pool_and_league(
        league_or_pool, pool=pool, sport=week.season.sport if week and week.season_id else None
    )
    filters = {"pool": resolved_pool} if resolved_pool is not None else {"league": league}
    return (
        LeagueGame.objects.filter(
            **filters,
            is_active=True,
            game__period=week,
            game__season=week.season,
        )
        .order_by("game__kickoff")
        .values_list("game__kickoff", flat=True)
        .first()
    )


def required_pick_count(rules: LeagueRules, week_game_count: int) -> int:
    if rules.picks_per_week and rules.picks_per_week > 0:
        return min(rules.picks_per_week, week_game_count)
    return week_game_count


def incomplete_members(league_or_pool: Union[League, Pool], week: Period, rules: LeagueRules, *, pool: Optional[Pool] = None):
    """Active members missing required picks and/or key picks for the period."""
    resolved_pool, league = _resolve_pool_and_league(
        league_or_pool,
        pool=pool or (rules.pool if rules and rules.pool_id else None),
        sport=week.season.sport if week and week.season_id else None,
    )
    lg_filters = {"pool": resolved_pool} if resolved_pool is not None else {"league": league}
    week_game_ids = list(
        LeagueGame.objects.filter(
            **lg_filters,
            is_active=True,
            game__period=week,
            game__season=week.season,
        ).values_list("game_id", flat=True)
    )
    if not week_game_ids:
        return []

    required_picks = required_pick_count(rules, len(week_game_ids))
    required_key_picks = rules.number_of_key_picks if rules.key_picks_enabled else 0

    pick_filters = {"pool": resolved_pool} if resolved_pool is not None else {"league": league}
    pick_stats = {
        row["user_id"]: row
        for row in (
            Pick.objects.filter(**pick_filters, game_id__in=week_game_ids)
            .values("user_id")
            .annotate(
                pick_count=Count("id"),
                key_pick_count=Count("id", filter=Q(is_key_pick=True)),
            )
        )
    }

    incomplete = []
    memberships = (
        LeagueMembership.objects.filter(league=league, is_active=True)
        .select_related("user", "user__profile")
        .order_by("user__username")
    )
    for membership in memberships:
        stats = pick_stats.get(membership.user_id, {})
        pick_count = stats.get("pick_count", 0)
        key_pick_count = stats.get("key_pick_count", 0)

        missing_picks = max(0, required_picks - pick_count)
        missing_key_picks = max(0, required_key_picks - key_pick_count)
        if missing_picks or missing_key_picks:
            incomplete.append(
                {
                    "membership": membership,
                    "user": membership.user,
                    "picks_made": pick_count,
                    "picks_required": required_picks,
                    "missing_picks": missing_picks,
                    "key_picks_made": key_pick_count,
                    "key_picks_required": required_key_picks,
                    "missing_key_picks": missing_key_picks,
                }
            )
    return incomplete


def _absolute_picks_url(league_id: int, pool_id: Optional[int] = None) -> str:
    path = reverse("picks")
    qs = f"league_id={league_id}"
    if pool_id is not None:
        qs += f"&pool_id={pool_id}"
    return urljoin(f"{settings.SITE_URL}/", f"{path.lstrip('/')}?{qs}")


def send_pick_reminder_email(user, league, week: Period, first_kickoff, status: dict, *, pool: Optional[Pool] = None) -> bool:
    emails = user_notification_emails(user)
    if not emails:
        return False

    body = render_to_string(
        "cfb/email/pick_reminder.txt",
        {
            "user": user,
            "league": league,
            "pool": pool,
            "week": week,
            "period": week,
            "first_kickoff": timezone.localtime(first_kickoff),
            "picks_url": _absolute_picks_url(league.id, pool.id if pool else None),
            "picks_made": status["picks_made"],
            "picks_required": status["picks_required"],
            "missing_picks": status["missing_picks"],
            "key_picks_enabled": status["key_picks_required"] > 0,
            "key_picks_made": status["key_picks_made"],
            "key_picks_required": status["key_picks_required"],
            "missing_key_picks": status["missing_key_picks"],
            "hours_before": settings.PICK_REMINDER_HOURS_BEFORE_KICKOFF,
        },
    )
    try:
        send_mail(
            subject=f"Reminder: finish your {league.name} picks ({week.display_name})",
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=emails,
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException, BadHeaderError):
        logger.exception(
            "Failed to send pick reminder to %s for league %s period %s",
            ", ".join(emails),
            league.id,
            week.id,
        )
        return False
    return True


def process_league_reminders(
    rules: LeagueRules,
    week: Period,
    *,
    before_kickoff: Optional[timedelta] = None,
    now=None,
    force: bool = False,
    dry_run: bool = False,
    clear_sent: bool = False,
) -> dict:
    """
    If now is within [first_kickoff - before_kickoff, first_kickoff), email
    incomplete active members once per pool/period.
    """
    now = now or timezone.now()
    before_kickoff = (
        settings.PICK_REMINDER_BEFORE_KICKOFF
        if before_kickoff is None
        else before_kickoff
    )
    league = rules.league
    pool = rules.pool if rules.pool_id else league.get_default_pool(sport=week.season.sport, create=False)
    cache_owner_id = pool.id if pool else league.id

    result = {
        "league_id": league.id,
        "pool_id": pool.id if pool else None,
        "week_id": week.id,
        "period_id": week.id,
        "sent": 0,
        "skipped": 0,
        "failed": 0,
        "would_send": 0,
        "recipients": [],
        "status": "ok",
        "first_kickoff": None,
        "reminder_at": None,
    }

    if clear_sent:
        cache.delete(reminder_cache_key(cache_owner_id, week.id))

    if already_sent(cache_owner_id, week.id) and not dry_run:
        result["status"] = "already_sent"
        return result

    first_kickoff = first_league_kickoff(pool or league, week)
    if not first_kickoff:
        result["status"] = "no_games"
        return result

    reminder_at = first_kickoff - before_kickoff
    result["first_kickoff"] = first_kickoff
    result["reminder_at"] = reminder_at

    if not force:
        if now < reminder_at:
            result["status"] = "too_early"
            return result
        if now >= first_kickoff:
            result["status"] = "past_kickoff"
            return result

    members = incomplete_members(pool or league, week, rules)
    for status in members:
        emails = user_notification_emails(status["user"])
        if not emails:
            result["skipped"] += 1
            continue

        result["recipients"].append(
            {
                "username": status["user"].username,
                "email": ", ".join(emails),
                "picks_made": status["picks_made"],
                "picks_required": status["picks_required"],
                "key_picks_made": status["key_picks_made"],
                "key_picks_required": status["key_picks_required"],
            }
        )

        if dry_run:
            result["would_send"] += 1
            continue

        if send_pick_reminder_email(
            status["user"], league, week, first_kickoff, status, pool=pool
        ):
            result["sent"] += 1
        else:
            result["failed"] += 1

    if dry_run:
        result["status"] = "dry_run"
        return result

    mark_sent(cache_owner_id, week.id)
    result["status"] = "processed"
    return result
