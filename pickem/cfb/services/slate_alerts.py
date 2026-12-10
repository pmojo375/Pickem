from datetime import timedelta

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from ..models import (
    League,
    LeagueMembership,
    LeagueRules,
    MemberPeriod,
    MemberSeason,
    Period,
    Pick,
    Pool,
    PushSubscription,
    WeeklyPickPush,
)
from .reminders import required_pick_count
from .scoring import official_week_places, score_week_slate
from .weekly_push import slate_games


def _resolve_pool_and_league(league_or_pool, period=None):
    if isinstance(league_or_pool, Pool):
        return league_or_pool, league_or_pool.league
    sport = period.season.sport if period and period.season_id else None
    return league_or_pool.get_default_pool(sport=sport, create=True), league_or_pool


def missing_picks(device, league_or_pool, ids, rules):
    pool, league = _resolve_pool_and_league(league_or_pool)
    picks = Pick.objects.filter(user_id=device.user_id, pool=pool, game_id__in=ids)
    required = required_pick_count(rules, len(ids)) if rules else len(ids)
    return picks.count() < required or (
        rules and rules.key_picks_enabled and picks.filter(is_key_pick=True).count() < rules.number_of_key_picks
    )


def event_still_wanted(push):
    if push.event not in ("remind_day", "remind_hours"):
        return True
    games = slate_games(push.pool, push.period).filter(is_active=True).order_by("game__kickoff")
    first = games.values_list("game__kickoff", flat=True).first()
    rules = LeagueRules.objects.filter(pool=push.pool, season_id=push.period.season_id).first()
    return (
        getattr(push.subscription, push.event)
        and first == push.expires_at
        and missing_picks(push.subscription, push.pool, list(games.values_list("game_id", flat=True)), rules)
    )


def discover_events():
    if not (settings.WEB_PUSH_PRIVATE_KEY and settings.WEB_PUSH_PUBLIC_KEY):
        return
    now = timezone.now()
    periods = list(
        Period.objects.select_related("season__sport").filter(
            season__is_active=True,
            end_at__gte=now - timedelta(days=1),
            start_at__lte=now + timedelta(days=1),
        )
    )
    if not periods:
        return

    for pool in Pool.objects.select_related("league", "sport").filter(
        is_active=True,
        league__is_active=True,
        pool_type=Pool.POOL_TYPE_PICKEM,
    ):
        sport_periods = [p for p in periods if p.season.sport_id == pool.sport_id]
        if not sport_periods:
            continue
        devices = list(
            PushSubscription.objects.filter(
                user__is_active=True,
                user__league_memberships__league=pool.league,
                user__league_memberships__is_active=True,
            )
        )
        if devices:
            for period in sport_periods:
                queue_slate_events(pool, period, devices, now)


def final_alert(game, row, place, league_or_pool, period):
    pool, league = _resolve_pool_and_league(league_or_pool, period=period)
    home = game.home_team.abbreviation or game.home_team.name
    away = game.away_team.abbreviation or game.away_team.name
    pick = row["final_picks"].get(game.pk)
    if pick is None:
        outcome = "No pick"
    else:
        team_id, correct = pick
        team = home if team_id == game.home_team_id else away
        result = {True: "won", False: "lost", None: "pushed"}[correct]
        outcome = f"{team} pick {result}"

    rank, tied = place
    standing = f"Tied for {rank}" if tied else rank
    record = f'{row["final_correct"]}–{row["final_incorrect"]}'
    if row["final_ties"]:
        record += f'–{row["final_ties"]}'
    points = row["official_points"]
    period_unit = "week" if period.period_type == Period.PERIOD_TYPE_WEEK else period.period_type
    title = f"{outcome} · {standing} this {period_unit}"
    body = (
        f"Final · {away} {game.away_score} – {home} {game.home_score}\n"
        f"{league.name} · {period.display_name} · {record} · {points} {'pt' if points == 1 else 'pts'}"
    )
    return title, body


def queue_slate_events(league_or_pool, period, devices, now):
    pool, league = _resolve_pool_and_league(league_or_pool, period=period)
    slate = list(
        slate_games(pool, period)
        .filter(is_active=True)
        .select_related("game__home_team", "game__away_team")
        .order_by("game__kickoff", "game_id")
    )
    games = [row.game for row in slate]
    if not games:
        return
    kickoff = games[0].kickoff
    ids = [game.pk for game in games]
    rules = LeagueRules.objects.filter(pool=pool, season_id=period.season_id).first()
    existing = set(
        WeeklyPickPush.objects.filter(pool=pool, period=period).values_list("subscription_id", "event")
    )
    pending = []

    def queue(device, event, title, body, expires, page="picks", tag=None):
        if (device.pk, event) in existing:
            return
        payload = dict(
            title=title,
            body=body,
            url=f"{reverse(page)}?league_id={league.pk}&pool_id={pool.pk}&week={period.pk}",
            tag=tag or f"{event}-{pool.pk}-{period.pk}",
        )
        pending.append(
            WeeklyPickPush(
                subscription=device,
                league=league,
                pool=pool,
                period=period,
                event=event,
                expires_at=expires,
                payload=payload,
            )
        )

    finals = [row for row in slate if row.game.is_final and None not in (row.game.home_score, row.game.away_score)]
    new_finals = [
        row
        for row in finals
        if row.game.kickoff >= now - timedelta(days=1)
        and any((device.pk, f"final-{row.game_id}") not in existing for device in devices)
    ]
    if new_finals:
        members = LeagueMembership.objects.filter(league=league, is_active=True).values_list("user_id", flat=True)
        scoring_rules = rules or LeagueRules()
        rows = score_week_slate(pool, finals, list(members), scoring_rules, now)
        places = official_week_places(rows, scoring_rules)
        for row in new_finals:
            event = f"final-{row.game_id}"
            for device in devices:
                if device.user_id not in rows or (device.pk, event) in existing:
                    continue
                title, body = final_alert(row.game, rows[device.user_id], places[device.user_id], pool, period)
                queue(
                    device,
                    event,
                    title,
                    body,
                    now + timedelta(days=1),
                    "standings",
                    tag=f"finals-{pool.pk}-{period.pk}",
                )

    for device in devices:
        left = kickoff - now
        if timedelta(0) < left <= timedelta(hours=24):
            event = "remind_hours" if left <= timedelta(hours=3) else "remind_day"
            if getattr(device, event) and (device.pk, event) not in existing and missing_picks(device, pool, ids, rules):
                queue(
                    device,
                    event,
                    f"Finish your {period.display_name} picks",
                    f"{league.name} · First game {timezone.localtime(kickoff):%a %I:%M %p %Z}.",
                    kickoff,
                )
        if not all(game.is_final for game in games) or (device.pk, "recap") in existing:
            continue
        weekly = MemberPeriod.objects.filter(user_id=device.user_id, pool=pool, period=period).first()
        season = MemberSeason.objects.filter(user_id=device.user_id, pool=pool, season_id=period.season_id).first()
        picks = Pick.objects.filter(user_id=device.user_id, pool=pool, game_id__in=ids).count()
        if picks and (not weekly or weekly.picks_made != picks or not season or season.updated_at < weekly.scored_at):
            continue
        record = f"{weekly.correct}–{weekly.incorrect}–{weekly.ties}, {weekly.points} points" if weekly else "No picks, 0 points"
        rank = (season.rank_with_drops if rules and rules.drop_weeks else season.rank) if season else None
        standing = f"Season rank #{rank}" if rank else "Unranked this season"
        period_unit = (period.description or "period").capitalize()
        week_place = f" {period_unit} rank #{weekly.rank}." if weekly and weekly.rank else ""
        queue(
            device,
            "recap",
            f"{league.name} · {period.display_name} complete",
            f"{record}.{week_place} {standing}.",
            now + timedelta(days=1),
            "standings",
        )
    WeeklyPickPush.objects.bulk_create(pending, ignore_conflicts=True)
