from django.contrib import messages
from django.contrib.auth import get_user_model, login, update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, Sum, Value, When
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.debug import sensitive_post_parameters
from allauth.account.forms import ChangePasswordForm, SetPasswordForm
from allauth.account.models import EmailAddress
from allauth.socialaccount.forms import DisconnectForm
from allauth.socialaccount.models import SocialAccount
import logging
from . import analytics, pwa
from .services.weekly_push import queue_weekly_pushes, slate_games
from .models import (
    JOIN_PASSWORD_MIN_LENGTH,
    Game,
    Pick,
    Period,
    Pool,
    Sport,
    Team,
    League,
    LeagueAnnouncement,
    LeagueInvite,
    LeagueMembership,
    LeagueGame,
    LeagueRules,
    Season,
    Ranking,
    Week,
    MemberPeriod,
    MemberSeason,
    MemberSeasonPayment,
    MemberWeek,
    UserAnnouncementDismissal,
    UserProfile,
)
from django.utils import timezone
from datetime import datetime
from . import services
from .services.pools import list_pool_types
from .services.sports import is_sport_provider_configured
from .forms import (
    AccountNameForm,
    ContactForm,
    PersonalInviteSignupForm,
    PersonalInviteSetPasswordForm,
    SecondaryEmailForm,
)
from .services.invites import (
    PERSONAL_INVITE_TOKEN_SESSION_KEY,
    accept_personal_invite,
    get_personal_invite,
    get_user_for_invite_email,
    invite_needs_password_setup,
    invite_status,
    user_has_verified_email,
)
from django.conf import settings

logger = logging.getLogger(__name__)

User = get_user_model()


def _active_member_user_ids(league):
    return LeagueMembership.objects.filter(league=league, is_active=True).values_list("user_id", flat=True)


def _season_paid_map(league, season, *, pool=None):
    if not season:
        return {}
    filters = {"pool": pool} if pool is not None else {"league": league}
    return dict(
        MemberSeasonPayment.objects.filter(**filters, season=season).values_list("user_id", "paid")
    )


def _ensure_season_payment_row(league, season, user, *, pool=None):
    if not season:
        return
    resolved_pool = pool or league.get_default_pool(sport=season.sport, create=True)
    MemberSeasonPayment.objects.get_or_create(
        pool=resolved_pool,
        season=season,
        user=user,
        defaults={"league": league, "paid": False},
    )


def _user_entry_fee_statuses(user, user_leagues, active_season=None):
    league_ids = list(user_leagues.values_list("id", flat=True))
    if not league_ids:
        return []

    if active_season is not None:
        seasons = [active_season]
    else:
        seasons = list(Season.objects.select_related("sport").filter(is_active=True))
    if not seasons:
        return []

    from .models import BracketRules, SurvivorRules

    rules_with_fee = (
        list(
            LeagueRules.objects.filter(
                league_id__in=league_ids,
                season__in=seasons,
                entry_fee__gt=0,
            ).select_related("league", "pool__sport", "season")
        )
        + list(
            BracketRules.objects.filter(
                league_id__in=league_ids,
                season__in=seasons,
                entry_fee__gt=0,
            ).select_related("league", "pool__sport", "season")
        )
        + list(
            SurvivorRules.objects.filter(
                league_id__in=league_ids,
                season__in=seasons,
                entry_fee__gt=0,
            ).select_related("league", "pool__sport", "season")
        )
    )
    payment_by_pool_season = {
        (pool_id, season_id): {"paid": paid, "paid_receipt_dismissed": dismissed}
        for pool_id, season_id, paid, dismissed in MemberSeasonPayment.objects.filter(
            league_id__in=league_ids,
            season__in=seasons,
            user=user,
        ).values_list("pool_id", "season_id", "paid", "paid_receipt_dismissed")
    }

    statuses = []
    for rules in rules_with_fee:
        payment = payment_by_pool_season.get(
            (rules.pool_id, rules.season_id),
            {"paid": False, "paid_receipt_dismissed": False},
        )
        # Paid receipt is one-time; hide after the user dismisses it.
        if payment["paid"] and payment["paid_receipt_dismissed"]:
            continue
        statuses.append(
            {
                "league": rules.league,
                "pool": rules.pool,
                "entry_fee": rules.entry_fee,
                "paid": payment["paid"],
                "season_year": rules.season.year,
            }
        )
    return statuses


def _user_is_active_member(league, user):
    return LeagueMembership.objects.filter(league=league, user=user, is_active=True).exists()


def _user_leagues_qs(user, include_inactive=False):
    qs = League.objects.filter(memberships__user=user)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return qs.distinct()


def _resolve_user_league(request, include_inactive=False):
    user_leagues = _user_leagues_qs(request.user, include_inactive=include_inactive)
    pool_id = request.GET.get("pool_id") or request.POST.get("pool_id")
    league_id = request.GET.get("league_id") or request.POST.get("league_id")
    league = None
    if league_id:
        try:
            league = user_leagues.filter(pk=int(league_id)).first()
        except (TypeError, ValueError):
            league = None
    if league is None and pool_id:
        try:
            pool_obj = Pool.objects.filter(pk=int(pool_id)).select_related("league").first()
        except (TypeError, ValueError):
            pool_obj = None
        if pool_obj:
            league = user_leagues.filter(pk=pool_obj.league_id).first()
    if league is None:
        league = user_leagues.first()
    return league, user_leagues


def _resolve_pool_for_league(request, league, *, include_inactive=False):
    """Resolve the active Pool for a League (from ?pool_id=, session, or default)."""
    if not league:
        return None, Pool.objects.none()

    all_pools = league.pools.select_related("sport").order_by("created_at", "id")
    if not all_pools.exists():
        default_pool = league.get_default_pool(create=True)
        all_pools = league.pools.select_related("sport").order_by("created_at", "id")
        return default_pool, all_pools

    if include_inactive:
        pools = all_pools
    else:
        active_pools = all_pools.filter(is_active=True)
        pools = active_pools if active_pools.exists() else all_pools

    pool_id = request.GET.get("pool_id") or request.POST.get("pool_id")
    session_key = f"selected_pool_id_{league.pk}"
    if pool_id:
        pool = pools.filter(pk=pool_id).first() or all_pools.filter(pk=pool_id).first()
        if pool:
            if hasattr(request, "session"):
                request.session[session_key] = pool.pk
            return pool, pools

    if hasattr(request, "session"):
        saved_pool_id = request.session.get(session_key)
        if saved_pool_id:
            pool = pools.filter(pk=saved_pool_id).first()
            if pool:
                return pool, pools

    return pools.first(), pools


def _active_season_for_pool(pool):
    if pool is not None and pool.sport_id:
        return Season.get_active(sport=pool.sport)
    return Season.get_active()


def _managed_leagues_qs(user):
    if user.is_staff:
        return League.objects.all()
    return League.objects.filter(
        memberships__user=user,
        memberships__is_active=True,
        memberships__role__in=("owner", "admin"),
    ).distinct()


def _user_can_manage_leagues(user):
    if user.is_staff:
        return True
    return LeagueMembership.objects.filter(
        user=user,
        is_active=True,
        role__in=("owner", "admin"),
    ).exists()


def _get_managed_league_or_404(user, league_id):
    if user.is_staff:
        return get_object_or_404(League, pk=league_id)
    return get_object_or_404(
        League,
        pk=league_id,
        memberships__user=user,
        memberships__is_active=True,
        memberships__role__in=("owner", "admin"),
    )


def _parse_optional_datetime(raw_value):
    """Parse HTML datetime-local values; empty -> None."""
    value = (raw_value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt)
            if timezone.is_naive(dt):
                return timezone.make_aware(dt, timezone.get_current_timezone())
            return dt
        except ValueError:
            continue
    raise ValueError("Invalid date/time format")


@login_required
@require_POST
def announcement_dismiss_view(request, announcement_id):
    announcement = get_object_or_404(LeagueAnnouncement, pk=announcement_id, is_active=True)
    if not _user_is_active_member(announcement.league, request.user):
        messages.error(request, "You are not a member of that league.")
        return redirect("home")
    if announcement.kind != LeagueAnnouncement.KIND_ONE_TIME:
        messages.error(request, "Only one-time messages can be dismissed.")
        return redirect(request.META.get("HTTP_REFERER") or reverse("home"))

    UserAnnouncementDismissal.objects.get_or_create(
        announcement=announcement,
        user=request.user,
    )
    return redirect(request.META.get("HTTP_REFERER") or reverse("home"))


@login_required
@require_POST
def entry_fee_receipt_dismiss_view(request, league_id):
    """Dismiss the one-time 'entry fee received' home alert for the active season."""
    league = get_object_or_404(League, pk=league_id)
    if not _user_is_active_member(league, request.user):
        messages.error(request, "You are not a member of that league.")
        return redirect("home")

    pool_id = request.POST.get("pool_id")
    if pool_id:
        pool = league.pools.filter(pk=pool_id).select_related("sport").first()
        active_season = _active_season_for_pool(pool)
        payment = MemberSeasonPayment.objects.filter(
            pool=pool,
            season=active_season,
            user=request.user,
            paid=True,
        ).first() if (pool and active_season) else None
    else:
        active_seasons = list(Season.objects.filter(is_active=True))
        if not active_seasons:
            return redirect(request.META.get("HTTP_REFERER") or reverse("home"))
        payment = MemberSeasonPayment.objects.filter(
            league=league,
            season__in=active_seasons,
            user=request.user,
            paid=True,
            paid_receipt_dismissed=False,
        ).first()

    if not payment:
        messages.error(request, "Only paid entry-fee receipts can be dismissed.")
        return redirect(request.META.get("HTTP_REFERER") or reverse("home"))

    payment.paid_receipt_dismissed = True
    payment.save(update_fields=["paid_receipt_dismissed"])
    return redirect(request.META.get("HTTP_REFERER") or reverse("home"))


def home_view(request):
    context = {}

    if request.user.is_authenticated:
        league, user_leagues = _resolve_user_league(request)
        pool, league_pools = _resolve_pool_for_league(request, league)
        active_season = _active_season_for_pool(pool)
        context["user_leagues"] = user_leagues
        context["current_league"] = league
        context["current_pool"] = pool
        context["league_pools"] = league_pools
        context["active_season"] = active_season
        context["entry_fee_statuses"] = _user_entry_fee_statuses(
            request.user, user_leagues
        )

        if league and pool:
            current_week = services.schedule.get_display_period(season=active_season)
            now = timezone.now()

            week_picks_count = 0
            week_games_count = 0
            open_picks_count = 0
            week_games_final = False
            week_correct = 0
            week_incorrect = 0
            week_ties = 0
            week_points = None
            week_rank = None
            week_correct_key = 0
            if current_week:
                start, end = services.schedule.get_period_datetime_range(current_week)
                week_games = LeagueGame.objects.filter(
                    pool=pool,
                    is_active=True,
                    game__kickoff__range=(start, end),
                )
                if active_season:
                    week_games = week_games.filter(game__season=active_season)

                week_games_count = week_games.count()
                week_picks = Pick.objects.filter(
                    user=request.user,
                    pool=pool,
                    game__kickoff__range=(start, end),
                    game__league_selections__pool=pool,
                    game__league_selections__is_active=True,
                )
                if active_season:
                    week_picks = week_picks.filter(game__season=active_season)
                week_picks_count = week_picks.count()
                picked_ids = week_picks.values_list("game_id", flat=True)
                open_picks_count = week_games.filter(game__kickoff__gt=now).exclude(
                    game_id__in=picked_ids
                ).count()
                week_games_final = (
                    week_games_count > 0
                    and not week_games.exclude(game__is_final=True).exists()
                )

                if week_games_final:
                    member_week = MemberPeriod.objects.filter(
                        pool=pool,
                        period=current_week,
                        user=request.user,
                    ).first()
                    if member_week and member_week.picks_made:
                        week_correct = member_week.correct
                        week_incorrect = member_week.incorrect
                        week_ties = member_week.ties
                        week_points = member_week.points
                        week_rank = member_week.rank
                        week_correct_key = member_week.correct_key
                    else:
                        graded = week_picks.filter(game__is_final=True)
                        week_correct = graded.filter(is_correct=True).count()
                        week_incorrect = graded.filter(is_correct=False).count()
                        week_ties = graded.filter(is_correct__isnull=True).count()
                        week_correct_key = graded.filter(
                            is_key_pick=True, is_correct=True
                        ).count()

            total_picks = Pick.objects.filter(user=request.user, pool=pool, is_correct__isnull=False)
            if active_season:
                total_picks = total_picks.filter(game__season=active_season)

            correct_picks = total_picks.filter(is_correct=True).count()
            total_picks_count = total_picks.count()
            win_rate = round((correct_picks / total_picks_count * 100) if total_picks_count > 0 else 0, 1)

            user_rank = None
            league_rules = None
            if active_season:
                league_rules = LeagueRules.objects.filter(
                    pool=pool, season=active_season
                ).first()
                member_season = MemberSeason.objects.filter(
                    pool=pool, season=active_season, user=request.user
                ).first()
                if member_season:
                    user_rank = member_season.display_rank(league_rules)

            context.update({
                "current_week": current_week,
                "current_period": current_week,
                "week_picks_count": week_picks_count,
                "week_games_count": week_games_count,
                "open_picks_count": open_picks_count,
                "week_games_final": week_games_final,
                "week_correct": week_correct,
                "week_incorrect": week_incorrect,
                "week_ties": week_ties,
                "week_points": week_points,
                "week_rank": week_rank,
                "week_correct_key": week_correct_key,
                "win_rate": win_rate,
                "user_rank": user_rank,
                "total_players": league.memberships.filter(is_active=True).count(),
                "ats_enabled": bool(league_rules and league_rules.against_the_spread_enabled),
            })

            if pool.pool_type == Pool.POOL_TYPE_BRACKET:
                from . import pool_views as _pool_views
                context["bracket_summary"] = _pool_views.get_bracket_home_summary(pool, active_season, request.user)
            elif pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
                from . import pool_views as _pool_views
                context["survivor_summary"] = _pool_views.get_survivor_home_summary(pool, active_season, request.user)

    return render(request, "cfb/home.html", context)


@login_required
def picks_view(request):
    league, user_leagues = _resolve_user_league(request)
    pool, league_pools = _resolve_pool_for_league(request, league)

    if not league or not pool:
        current_week = services.schedule.get_display_period()
        context = {
            "games_with_picks": [],
            "current_league": league,
            "current_pool": pool,
            "league_pools": league_pools,
            "user_leagues": user_leagues,
            "current_week": current_week,
            "current_period": current_week,
        }
        return render(request, "cfb/picks.html", context)

    if pool.pool_type == Pool.POOL_TYPE_BRACKET:
        from . import pool_views as _pool_views
        return _pool_views.render_bracket_picks(
            request, league, user_leagues, pool, league_pools, _active_season_for_pool(pool)
        )
    if pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
        from . import pool_views as _pool_views
        return _pool_views.render_survivor_picks(
            request, league, user_leagues, pool, league_pools, _active_season_for_pool(pool)
        )

    if request.method == "POST":
        new_count = 0
        updated_count = 0
        unchanged_count = 0
        errors = []

        form_league_id = request.POST.get("league_id")
        if form_league_id:
            league = get_object_or_404(League, pk=form_league_id, memberships__user=request.user)
        pool, league_pools = _resolve_pool_for_league(request, league)

        pool_qs_suffix = f"&pool_id={pool.id}" if pool else ""
        if not _user_is_active_member(league, request.user):
            messages.error(request, "Your membership in this league is inactive, so you cannot make picks.")
            return redirect(f"/picks/?league_id={league.id}{pool_qs_suffix}")

        game_ids = []
        for key in request.POST.keys():
            if key.startswith("game_") and key.endswith("_id"):
                game_id = request.POST.get(key)
                if game_id:
                    game_ids.append(game_id)

        active_season = _active_season_for_pool(pool)
        current_week = services.schedule.get_display_period(season=active_season)

        league_rules = None
        if active_season:
            league_rules = LeagueRules.objects.filter(pool=pool, season=active_season).first()
            if not league_rules:
                league_rules = LeagueRules.objects.create(league=league, pool=pool, season=active_season)

        current_key_picks = Pick.objects.none()
        editable_game_ids = set()
        if current_week:
            start, end = services.schedule.get_period_datetime_range(current_week)
            current_key_picks = Pick.objects.filter(
                user=request.user,
                pool=pool,
                is_key_pick=True,
                game__kickoff__range=(start, end),
            )
            editable_game_ids = set(
                LeagueGame.objects.filter(
                    pool=pool,
                    is_active=True,
                    game_id__in=game_ids,
                    game__kickoff__range=(start, end),
                    game__kickoff__gt=timezone.now(),
                ).values_list("game_id", flat=True)
            )
        current_key_picks_count = current_key_picks.exclude(
            game_id__in=editable_game_ids
        ).count()

        new_key_picks_count = 0
        for game_id in editable_game_ids:
            is_key_pick = request.POST.get(f"game_{game_id}_is_key_pick") == "on"
            if is_key_pick:
                new_key_picks_count += 1

        if league_rules and league_rules.key_picks_enabled:
            total_key_picks = current_key_picks_count + new_key_picks_count
            if total_key_picks > league_rules.number_of_key_picks:
                errors.append(
                    f"You can only select {league_rules.number_of_key_picks} key pick"
                    f"{'s' if league_rules.number_of_key_picks != 1 else ''} per week. "
                    f"You currently have {current_key_picks_count} and are trying to add {new_key_picks_count} more."
                )

        if errors:
            for error in errors:
                messages.error(request, error)
            logger.info("picks_rejected league=%s pool=%s errors=%s", league.id, pool.id, len(errors))
            analytics.capture(
                request.user.pk,
                "picks_rejected",
                {
                    "username": request.user.username,
                    "league_id": league.id,
                    "pool_id": pool.id,
                    "sport": pool.sport.slug,
                    "league_name": league.name,
                    "error_count": len(errors),
                    "reason": "key_pick_limit",
                    "week_number": getattr(current_week, "number", None),
                    "season_year": getattr(active_season, "year", None),
                },
            )
            return redirect(f"/picks/?league_id={league.id}{pool_qs_suffix}")

        for game_id in game_ids:
            picked_team_id = request.POST.get(f"game_{game_id}_picked_team")
            is_key_pick = request.POST.get(f"game_{game_id}_is_key_pick") == "on"

            if picked_team_id:
                try:
                    league_game = LeagueGame.objects.get(pool=pool, game_id=game_id, is_active=True)
                    game = league_game.game
                    picked_team = Team.objects.get(pk=picked_team_id)

                    if game.has_started():
                        errors.append(f"Cannot change picks for {game.away_team.name} @ {game.home_team.name} - game has already started")
                        continue

                    if picked_team_id_not_in_game(picked_team_id=picked_team.id, game=game):
                        errors.append(f"Invalid team selection for {game.away_team.name} @ {game.home_team.name}")
                        continue

                    existing_pick = Pick.objects.filter(
                        user=request.user, pool=pool, game=game
                    ).first()
                    if existing_pick is None:
                        Pick.objects.create(
                            user=request.user,
                            league=league,
                            pool=pool,
                            game=game,
                            picked_team=picked_team,
                            is_key_pick=is_key_pick,
                        )
                        new_count += 1
                    elif (
                        existing_pick.picked_team_id != picked_team.id
                        or existing_pick.is_key_pick != is_key_pick
                    ):
                        existing_pick.picked_team = picked_team
                        existing_pick.is_key_pick = is_key_pick
                        existing_pick.save(update_fields=["picked_team", "is_key_pick"])
                        updated_count += 1
                    else:
                        unchanged_count += 1
                except (LeagueGame.DoesNotExist, Game.DoesNotExist, Team.DoesNotExist):
                    errors.append("Invalid game or team selection")
                    continue

        if league_rules and league_rules.tiebreaker == 2:
            total_points_guess = request.POST.get("total_points_guess")
            total_points_league_game = LeagueGame.objects.filter(
                pool=pool,
                is_total_points_game=True,
                is_active=True,
            ).first()

            if total_points_league_game and total_points_guess:
                try:
                    points_guess_value = int(total_points_guess)
                    game = total_points_league_game.game

                    if not game.has_started():
                        pick = Pick.objects.filter(
                            user=request.user,
                            pool=pool,
                            game=game,
                        ).first()

                        if pick:
                            pick.points_guess = points_guess_value
                            pick.is_total_points_game = True
                            pick.save(update_fields=["points_guess", "is_total_points_game"])
                        else:
                            Pick.objects.create(
                                user=request.user,
                                league=league,
                                pool=pool,
                                game=game,
                                picked_team=game.home_team,
                                points_guess=points_guess_value,
                                is_total_points_game=True,
                            )
                except (ValueError, TypeError):
                    errors.append("Invalid total points prediction value.")

        if new_count or updated_count:
            logger.info(
                "picks_saved league=%s pool=%s saved=%s errors=%s",
                league.id,
                pool.id,
                new_count + updated_count,
                len(errors),
            )
            analytics.capture(
                request.user.pk,
                "picks_submitted",
                {
                    "username": request.user.username,
                    "league_id": league.id,
                    "pool_id": pool.id,
                    "sport": pool.sport.slug,
                    "league_name": league.name,
                    "picks_saved": new_count + updated_count,
                    "picks_new": new_count,
                    "picks_updated": updated_count,
                    "picks_unchanged": unchanged_count,
                    "key_picks_submitted": new_key_picks_count,
                    "week_number": getattr(current_week, "number", None),
                    "season_year": getattr(active_season, "year", None),
                    "error_count": len(errors),
                    "had_tiebreaker": bool(
                        league_rules
                        and league_rules.tiebreaker == 2
                        and request.POST.get("total_points_guess")
                    ),
                    "$set": analytics.person_props(request.user),
                },
            )
            messages.success(
                request,
                f"Picks processed: {updated_count} updated, {new_count} new saved, "
                f"{unchanged_count} unchanged. Started games remain locked."
            )
        if errors:
            for error in errors:
                messages.error(request, error)
        if unchanged_count and not (new_count or updated_count) and not errors:
            messages.info(request, f"No changes needed: {unchanged_count} picks unchanged. Started games remain locked.")
        elif not (new_count or updated_count or unchanged_count) and not errors:
            messages.warning(request, "No picks were selected. Click on teams to make your picks!")
        elif not (new_count or updated_count) and errors:
            logger.info("picks_rejected league=%s pool=%s errors=%s", league.id, pool.id, len(errors))
            analytics.capture(
                request.user.pk,
                "picks_rejected",
                {
                    "username": request.user.username,
                    "league_id": league.id,
                    "pool_id": pool.id,
                    "sport": pool.sport.slug,
                    "league_name": league.name,
                    "error_count": len(errors),
                    "week_number": getattr(current_week, "number", None),
                    "season_year": getattr(active_season, "year", None),
                },
            )
        return redirect(f"/picks/?league_id={league.id}{pool_qs_suffix}")

    active_season = _active_season_for_pool(pool)
    current_week = services.schedule.get_display_period(season=active_season)

    league_games = LeagueGame.objects.filter(
        pool=pool,
        is_active=True,
    ).select_related("game__home_team", "game__away_team")
    if active_season:
        league_games = league_games.filter(game__season=active_season)

    if current_week:
        start, end = services.schedule.get_period_datetime_range(current_week)
        league_games = league_games.filter(game__kickoff__range=(start, end))
    else:
        league_games = league_games.none()

    league_games = league_games.order_by("game__kickoff")

    existing_picks_by_game_id = {
        p.game_id: p
        for p in Pick.objects.filter(user=request.user, pool=pool, game__in=[lg.game for lg in league_games])
    }

    league_rules = None
    if active_season:
        league_rules = LeagueRules.objects.filter(pool=pool, season=active_season).first()
        if not league_rules:
            league_rules = LeagueRules.objects.create(league=league, pool=pool, season=active_season)

    current_key_picks_count = 0
    if current_week:
        start, end = services.schedule.get_period_datetime_range(current_week)
        current_key_picks_count = Pick.objects.filter(
            user=request.user,
            pool=pool,
            is_key_pick=True,
            game__kickoff__range=(start, end),
        ).count()

    games_with_picks = [(lg, existing_picks_by_game_id.get(lg.game.id)) for lg in league_games]

    total_points_game = None
    total_points_pick = None
    if league_rules and league_rules.tiebreaker == 2 and current_week:
        start, end = services.schedule.get_period_datetime_range(current_week)
        total_points_league_game = LeagueGame.objects.filter(
            pool=pool,
            is_total_points_game=True,
            is_active=True,
            game__kickoff__range=(start, end),
        ).select_related("game__home_team", "game__away_team").first()

        if total_points_league_game:
            total_points_game = total_points_league_game.game
            total_points_pick = Pick.objects.filter(
                user=request.user,
                pool=pool,
                game=total_points_game,
            ).first()

    team_rankings = {}
    if active_season and current_week:
        rankings = Ranking.objects.filter(
            season=active_season,
            period=current_week,
            poll="AP Top 25",
        ).select_related("team")
        team_rankings = {r.team_id: r.rank for r in rankings}

    team_records = {}
    game_teams = set()
    if active_season:
        for lg, _ in games_with_picks:
            game_teams.add(lg.game.home_team_id)
            game_teams.add(lg.game.away_team_id)

        if game_teams:
            teams_with_records = Team.objects.filter(
                season=active_season,
                id__in=game_teams,
            )
            team_records = {
                team.id: (
                    team.record_wins,
                    team.record_losses,
                    team.ats_wins,
                    team.ats_losses,
                    team.ats_pushes,
                )
                for team in teams_with_records
            }

    recent_results_by_team = {team_id: [] for team_id in game_teams}
    if active_season and game_teams:
        completed_games = (
            Game.objects.filter(
                season=active_season,
                is_final=True,
                home_score__isnull=False,
                away_score__isnull=False,
            )
            .filter(Q(home_team_id__in=game_teams) | Q(away_team_id__in=game_teams))
            .select_related("home_team", "away_team")
            .order_by("-kickoff", "-id")
        )

        for completed in completed_games:
            for team_id, opponent, scored, conceded in (
                (completed.home_team_id, completed.away_team.name, completed.home_score, completed.away_score),
                (completed.away_team_id, completed.home_team.name, completed.away_score, completed.home_score),
            ):
                if team_id in recent_results_by_team:
                    recent_results_by_team[team_id].append(
                        {
                            "opponent": opponent,
                            "score": f"{scored}–{conceded}",
                            "result": "W" if scored > conceded else ("L" if scored < conceded else "T"),
                        }
                    )

    for lg, _ in games_with_picks:
        lg.game.away_recent_results = recent_results_by_team.get(lg.game.away_team_id, [])
        lg.game.home_recent_results = recent_results_by_team.get(lg.game.home_team_id, [])
        lg.game.recent_results_display = [
            (lg.game.away_team.name, lg.game.away_recent_results),
            (lg.game.home_team.name, lg.game.home_recent_results),
        ]

    from .models import TeamStat
    team_stats = {}
    if active_season and game_teams:
        stats_queryset = TeamStat.objects.filter(
            season=active_season,
            team_id__in=game_teams,
        ).select_related("team")
        for stat in stats_queryset:
            if stat.team_id not in team_stats:
                team_stats[stat.team_id] = {}
            team_stats[stat.team_id][stat.stat] = stat.value

    context = {
        "games_with_picks": games_with_picks,
        "current_league": league,
        "current_pool": pool,
        "league_pools": league_pools,
        "active_season": active_season,
        "user_leagues": user_leagues,
        "league_rules": league_rules,
        "current_key_picks_count": current_key_picks_count,
        "total_points_game": total_points_game,
        "total_points_pick": total_points_pick,
        "team_rankings": team_rankings,
        "team_records": team_records,
        "team_stats": team_stats,
        "current_week": current_week,
        "current_period": current_week,
        "membership_is_active": _user_is_active_member(league, request.user),
    }
    return render(request, "cfb/picks.html", context)


@login_required
def live_view(request):
    league, user_leagues = _resolve_user_league(request)
    
    if not league:
        # No league - show message instead of redirecting
        context = {
            "picks_with_league_game": [],
            "current_league": None,
            "current_pool": None,
            "league_pools": Pool.objects.none(),
            "user_leagues": user_leagues,
        }
        return render(request, "cfb/live.html", context)

    pool, league_pools = _resolve_pool_for_league(request, league)
    active_season = _active_season_for_pool(pool)
    if pool and pool.pool_type in (Pool.POOL_TYPE_BRACKET, Pool.POOL_TYPE_SURVIVOR):
        from . import pool_views as _pool_views
        return _pool_views.render_tournament_live(
            request, league, user_leagues, pool, league_pools, active_season
        )
    pool_filter = {"pool": pool} if pool else {"league": league}
    
    # Keep last period's results until the first start in this pool's slate.
    current_week = services.schedule.get_live_period(pool or league, season=active_season)
    
    # Get league games that are active
    league_games = []
    picks = []
    
    if current_week:
        start, end = services.schedule.get_period_datetime_range(current_week)
        league_games = LeagueGame.objects.filter(
            **pool_filter,
            is_active=True,
            game__season=current_week.season,
            game__kickoff__range=(start, end)
        ).values_list('game_id', flat=True)
        
        # Get picks for these games
        picks = Pick.objects.filter(
            user=request.user,
            **pool_filter,
            game_id__in=league_games,
            game__season=current_week.season,
            game__kickoff__range=(start, end)
        ).select_related("game__home_team", "game__away_team", "game__season__sport", "picked_team")
    
    # Get league_game data for spreads
    league_games_dict = {
        lg.game_id: lg 
        for lg in LeagueGame.objects.filter(**pool_filter, game_id__in=[p.game_id for p in picks])
    }
    
    # Attach league_game to each pick for template access to locked spreads
    picks_with_league_game = []
    for pick in picks:
        league_game = league_games_dict.get(pick.game_id)
        picks_with_league_game.append((pick, league_game))
    
    # Sort games by status priority: Live > Final > Scheduled
    # Within each group, sort by kickoff time (earliest first)
    def get_game_status(game):
        """Helper to determine game status"""
        if not game.is_final and ((game.quarter and game.quarter > 0) or game.period_label):
            return 'live'
        elif game.is_final:
            return 'final'
        else:
            return 'scheduled'
    
    def get_game_sort_key(pick_tuple):
        pick, league_game = pick_tuple
        game = pick.game
        status = get_game_status(game)
        
        # Status priority: live=0, final=1, scheduled=2
        status_priority = {'live': 0, 'final': 1, 'scheduled': 2}[status]
        
        # Return tuple: (status_priority, kickoff_time)
        return (status_priority, game.kickoff)
    
    picks_with_league_game.sort(key=get_game_sort_key)
    
    # Aggregate league picks once for the visible slate, not once per card.
    game_ids = [pick.game_id for pick, _ in picks_with_league_game]
    pick_splits = {}
    if game_ids:
        rows = (
            Pick.objects.filter(
                **pool_filter,
                game_id__in=game_ids,
                user_id__in=_active_member_user_ids(league),
            )
            .values("game_id", "picked_team_id")
            .annotate(total=Count("id"), keys=Count("id", filter=Q(is_key_pick=True)))
        )
        for row in rows:
            pick_splits.setdefault(row["game_id"], {})[row["picked_team_id"]] = row

    # Add section markers for template
    picks_with_sections = []
    prev_status = None
    for pick, league_game in picks_with_league_game:
        current_status = get_game_status(pick.game)
        
        # Add section marker if status changed
        if current_status != prev_status:
            picks_with_sections.append({
                'is_section': True,
                'status': current_status
            })
            prev_status = current_status
        
        # Reveal choices only once a game is in progress or final.
        splits = pick_splits.get(pick.game_id, {})
        total_picks = sum(row["total"] for row in splits.values())
        def team_split(team_id):
            row = splits.get(team_id, {})
            return {
                "percent": round(100 * row.get("total", 0) / total_picks) if total_picks else 0,
                "keys": row.get("keys", 0),
            }

        # Add the actual game
        picks_with_sections.append({
            'is_section': False,
            'pick': pick,
            'league_game': league_game,
            'away_split': team_split(pick.game.away_team_id),
            'home_split': team_split(pick.game.home_team_id),
            'show_splits': current_status != 'scheduled',
        })
    
    # Get league rules for force_hooks setting
    league_rules = None
    if active_season:
        league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
    
    # Get AP poll rankings for teams (current period)
    team_rankings = {}
    if active_season and current_week:
        rankings = Ranking.objects.filter(
            season=active_season,
            period=current_week,
            poll='AP Top 25'
        ).select_related('team')
        
        # Create a dict mapping team_id to rank
        team_rankings = {r.team_id: r.rank for r in rankings}
    
    # Get team records for all teams in the games
    team_records = {}
    if active_season:
        # Get all unique teams from the picks
        game_teams = set()
        for pick in picks:
            game_teams.add(pick.game.home_team_id)
            game_teams.add(pick.game.away_team_id)
        
        # Get team records for these teams
        teams_with_records = Team.objects.filter(
            season=active_season,
            id__in=game_teams
        )
        
        # Create a dict mapping team_id to (wins, losses) tuple
        team_records = {
            team.id: (team.record_wins, team.record_losses)
            for team in teams_with_records
        }
    
    live_standing = _live_standing_payload(league, request.user, week=current_week, pool=pool)
    context = {
        "picks_with_league_game": picks_with_league_game,  # Keep for backward compatibility
        "picks_with_sections": picks_with_sections,  # New organized structure
        "current_league": league,
        "current_pool": pool,
        "league_pools": league_pools,
        "active_season": active_season,
        "user_leagues": user_leagues,
        "league_rules": league_rules,
        "team_rankings": team_rankings,
        "team_records": team_records,
        "live_standing": live_standing,
        "live_week": current_week,
        "live_period": current_week,
    }
    return render(request, "cfb/live.html", context)


def _live_standing_payload(league, user, week=None, pool=None):
    """Period rank and points for the live bar, including in-progress games."""
    if not league:
        return None
    snapshot = services.scoring.live_week_snapshot(league, user, week=week, pool=pool)
    if not snapshot:
        return None
    pool_qs = f"&pool_id={pool.id}" if pool else ""
    snapshot["standings_url"] = (
        f"{reverse('standings')}?league_id={league.id}{pool_qs}&week={snapshot['week_id']}"
    )
    return snapshot


@login_required
@require_GET
def live_standing_api(request):
    """Current user's period standing, updated while games are in progress."""
    league, _user_leagues = _resolve_user_league(request)
    pool, _league_pools = _resolve_pool_for_league(request, league) if league else (None, Pool.objects.none())
    active_season = _active_season_for_pool(pool) if pool else None
    week = services.schedule.get_live_period(pool or league, season=active_season) if league else None
    snapshot = _live_standing_payload(league, request.user, week=week, pool=pool)
    # Period selection must be available even before scores/standings exist.
    response = JsonResponse({
        "standing": snapshot,
        "week_id": week.id if week else None,
        "period_id": week.id if week else None,
        "pool_id": pool.id if pool else None,
    })
    response["Cache-Control"] = "no-store"
    return response


def _get_display_week_pick_status(league, season, *, pool=None):
    """
    Pick counts (not choices) for the display period when league games are set.
    Returns None if the display period has no pickable games for this pool,
    or if we are still too far before that period starts.
    """
    display_week = services.schedule.get_display_period(season)
    if not display_week:
        return None

    now = timezone.now()
    current_week = services.schedule.get_current_period(season, now=now)
    if not current_week:
        days_until_week = (display_week.start_date - now.date()).days
        if days_until_week > 7:
            return None

    pool_filter = {"pool": pool} if pool else {"league": league}
    start, end = services.schedule.get_period_datetime_range(display_week)
    week_game_ids = list(
        LeagueGame.objects.filter(
            **pool_filter,
            is_active=True,
            game__period=display_week,
            game__season=season,
            game__kickoff__range=(start, end),
        ).values_list("game_id", flat=True)
    )
    if not week_game_ids:
        return None

    picks_total = len(week_game_ids)
    members = User.objects.filter(
        id__in=_active_member_user_ids(league),
    ).order_by("username")

    pick_counts = {
        row["user_id"]: row["count"]
        for row in Pick.objects.filter(
            **pool_filter,
            game_id__in=week_game_ids,
        )
        .values("user_id")
        .annotate(count=Count("id"))
    }

    members_data = [
        {
            "user": member,
            "week_picks_made": pick_counts.get(member.id, 0),
            "week_picks_total": picks_total,
        }
        for member in members
    ]

    return {
        "week": display_week,
        "picks_total": picks_total,
        "members": members_data,
    }


def _empty_standing_row(user, week_picks_made=0, week_picks_total=0):
    return {
        "user": user,
        "wins": 0,
        "losses": 0,
        "ties": 0,
        "total": 0,
        "picks_made": 0,
        "win_pct": 0,
        "points": 0,
        "points_possible": 0,
        "correct_key": 0,
        "key_picks_made": 0,
        "key_pick_pct": 0,
        "display_rank": 999,
        "week_picks_made": week_picks_made,
        "week_picks_total": week_picks_total,
        "points_guess": None,
        "points_actual": None,
        "tiebreak_abs_diff": None,
    }


def _finished_key_picks_made_by_user(league, *, week=None, season=None, exclude_week_ids=None, pool=None):
    """Map user_id -> count of key picks on finished games (display only)."""
    pool_filter = {"pool": pool} if pool else {"league": league}
    lg_filter = (
        {"game__league_selections__pool": pool}
        if pool
        else {"game__league_selections__league": league}
    )
    qs = Pick.objects.filter(
        **pool_filter,
        is_key_pick=True,
        game__is_final=True,
        game__league_selections__is_active=True,
        **lg_filter,
    )
    if week is not None:
        qs = qs.filter(game__period=week)
    if season is not None:
        qs = qs.filter(game__season=season)
    if exclude_week_ids:
        qs = qs.exclude(game__period_id__in=exclude_week_ids)
    return dict(
        qs.values("user_id")
        .annotate(c=Count("id", distinct=True))
        .values_list("user_id", "c")
    )


def _finished_key_picks_by_user_week(league, season, *, pool=None):
    """Map user_id -> {period_id: count} for finished key picks (display only)."""
    pool_filter = {"pool": pool} if pool else {"league": league}
    lg_filter = (
        {"game__league_selections__pool": pool}
        if pool
        else {"game__league_selections__league": league}
    )
    rows = (
        Pick.objects.filter(
            **pool_filter,
            is_key_pick=True,
            game__is_final=True,
            game__season=season,
            game__league_selections__is_active=True,
            **lg_filter,
        )
        .values("user_id", "game__period_id")
        .annotate(c=Count("id", distinct=True))
    )
    by_user = {}
    for row in rows:
        by_user.setdefault(row["user_id"], {})[row["game__period_id"]] = row["c"]
    return by_user


def _dropped_week_ids_for_season_display(league, season, league_rules, user_ids, *, pool=None):
    """
    Per-user period ids dropped from adjusted season standings (same rules as scoring).
    Returns {user_id: set(period_id, ...)}.
    """
    if not league_rules or league_rules.drop_weeks <= 0 or not user_ids:
        return {}

    pool_filter = {"pool": pool} if pool else {"league": league}
    weeks_with_finalized = set(
        LeagueGame.objects.filter(
            **pool_filter,
            game__season=season,
            game__is_final=True,
            is_active=True,
        ).values_list("game__period_id", flat=True).distinct()
    )
    if not weeks_with_finalized:
        return {}

    member_weeks = MemberPeriod.objects.filter(
        **pool_filter,
        period__season=season,
        user_id__in=user_ids,
        period_id__in=weeks_with_finalized,
    )
    by_user = {}
    for mw in member_weeks:
        by_user.setdefault(mw.user_id, []).append(mw)

    dropped = {}
    for user_id, weeks in by_user.items():
        if len(weeks) <= league_rules.drop_weeks:
            continue

        def sort_key(period_row):
            if league_rules.tiebreaker == 1:
                return (period_row.points, period_row.correct_key)
            return (period_row.points, period_row.correct)

        weeks_sorted = sorted(weeks, key=sort_key)
        dropped[user_id] = {w.period_id for w in weeks_sorted[: league_rules.drop_weeks]}
    return dropped


def _key_picks_made_for_user(by_user_week, user_id, exclude_week_ids=None):
    week_counts = by_user_week.get(user_id) or {}
    if not exclude_week_ids:
        return sum(week_counts.values())
    return sum(c for wid, c in week_counts.items() if wid not in exclude_week_ids)


def _key_pick_pct(correct_key, key_picks_made):
    if key_picks_made > 0:
        return round((correct_key / key_picks_made) * 100, 1)
    return 0


def _apply_display_week_pick_status(standings, pick_status):
    """Merge display-week pick counts into season standings rows."""
    counts_by_user = {m["user"].id: m for m in pick_status["members"]}
    existing_user_ids = set()

    for standing in standings:
        existing_user_ids.add(standing["user"].id)
        member_data = counts_by_user.get(standing["user"].id)
        if member_data:
            standing["week_picks_made"] = member_data["week_picks_made"]
            standing["week_picks_total"] = member_data["week_picks_total"]

    for member_data in pick_status["members"]:
        if member_data["user"].id not in existing_user_ids:
            standings.append(_empty_standing_row(
                member_data["user"],
                member_data["week_picks_made"],
                member_data["week_picks_total"],
            ))

    return standings


def _season_rank_by_user(league, season, league_rules, show_full_standings=False, *, pool=None):
    """Map user_id -> display rank for current season standings."""
    pool_filter = {"pool": pool} if pool else {"league": league}
    ranks = {}
    member_seasons = MemberSeason.objects.filter(
        **pool_filter,
        season=season,
        user_id__in=_active_member_user_ids(league),
    )
    for member_season in member_seasons:
        ranks[member_season.user_id] = member_season.display_rank(league_rules, show_full_standings) or 999
    return ranks


def _season_incorrect_by_user(league, season, league_rules, show_full_standings=False, *, pool=None):
    """Count all incorrect season picks for last-place prizes, including dropped periods."""
    pool_filter = {"pool": pool} if pool else {"league": league}
    return {
        member_season.user_id: member_season.incorrect
        for member_season in MemberSeason.objects.filter(
            **pool_filter,
            season=season,
            user_id__in=_active_member_user_ids(league),
        )
    }


def _week_rank_by_user(league, week, *, pool=None):
    """Map user_id -> display rank for a period's standings."""
    if not week:
        return {}
    pool_filter = {"pool": pool} if pool else {"league": league}
    return {
        mw.user_id: (mw.rank or 999)
        for mw in MemberPeriod.objects.filter(
            **pool_filter,
            period=week,
            user_id__in=_active_member_user_ids(league),
        )
    }


def _league_slate_weeks(league, season, *, pool=None):
    """Periods that have an active pool slate, in season order."""
    weeks = Period.objects.filter(season=season).order_by(
        Case(
            When(season_type="regular", then=Value(0)),
            When(season_type="postseason", then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        ),
        "number",
    )
    return [
        week
        for week in weeks
        if services.payouts.league_week_slate(league, week, pool=pool).exists()
    ]


def _apply_standings_prizes(
    context,
    standings,
    league,
    league_rules,
    *,
    show_projected_prizes,
    league_is_final=False,
    show_full_standings=False,
    season=None,
    preferred_projected_week=None,
    week_only=False,
    pool=None,
):
    """
    Money columns:
    - Weeks won: sum of completed weekly payouts (default)
    - Season: only when season is final (or projected season when toggle on)
    - Projected toggle (hidden when season final): this-week projected + season projected + total
    """
    if not league_rules or not season:
        return standings

    member_count = LeagueMembership.objects.filter(league=league, is_active=True).count()
    payout_summary = services.payouts.build_payout_summary(league_rules, member_count)
    context["payout_summary"] = payout_summary

    has_weekly = bool(payout_summary and payout_summary.get("has_weekly"))
    has_season = bool(payout_summary and payout_summary.get("has_season"))
    context["prizes_available"] = has_weekly or has_season

    slate_weeks = _league_slate_weeks(league, season, pool=pool) if (has_weekly or has_season) else []
    completed_weeks = [
        week
        for week in slate_weeks
        if services.payouts.is_week_slate_final(league, week, pool=pool)
    ]
    in_progress_week = None
    if preferred_projected_week and preferred_projected_week in slate_weeks:
        if not services.payouts.is_week_slate_final(league, preferred_projected_week, pool=pool):
            in_progress_week = preferred_projected_week
    if in_progress_week is None:
        for week in reversed(slate_weeks):
            if not services.payouts.is_week_slate_final(league, week, pool=pool):
                in_progress_week = week
                break

    # Avoid projecting an unstarted league slate, even when standings are tied.
    def week_has_started(week):
        return bool(week and services.payouts.league_week_slate(league, week, pool=pool).filter(
            Q(kickoff__lte=timezone.now()) | Q(is_final=True)
        ).exists())

    if in_progress_week and not week_has_started(in_progress_week):
        in_progress_week = None

    # Projected toggle does nothing once the season is final.
    project = bool(show_projected_prizes and not league_is_final)

    if week_only and preferred_projected_week:
        # Week standings should describe this week only. Do not carry forward
        # winnings from earlier weeks or mix in season payouts.
        selected_week_final = services.payouts.is_week_slate_final(
            league, preferred_projected_week, pool=pool
        )
        include_weeks_won = bool(has_weekly and selected_week_final)
        include_projected_week = bool(
            project and has_weekly and not selected_week_final
            and week_has_started(preferred_projected_week)
        )
        include_season = False
        completed_weeks = [preferred_projected_week] if include_weeks_won else []
        in_progress_week = (
            preferred_projected_week if include_projected_week else None
        )
    else:
        include_weeks_won = bool(has_weekly and completed_weeks)
        include_projected_week = bool(project and has_weekly and in_progress_week)
        include_season = bool(has_season and (league_is_final or project))
    show_prizes = include_weeks_won or include_projected_week or include_season
    include_total = bool(
        show_prizes
        and (
            league_is_final
            or project
            or (include_weeks_won and include_season)
        )
    )

    context["show_prizes"] = show_prizes
    context["show_weeks_won_col"] = include_weeks_won
    context["show_projected_week_col"] = include_projected_week
    context["show_season_prize_col"] = include_season
    context["show_total_prize_col"] = include_total
    context["prize_week"] = in_progress_week if include_projected_week else None
    context["completed_prize_weeks"] = len(completed_weeks)
    context["can_project_prizes"] = bool(
        not league_is_final
        and (
            has_weekly
            if week_only
            else context["prizes_available"]
        )
        and (
            not week_only
            or (
                preferred_projected_week
                and not services.payouts.is_week_slate_final(
                    league, preferred_projected_week, pool=pool
                )
            )
        )
    )
    context["prizes_are_projected"] = project and show_prizes

    if show_prizes:
        completed_ranks = [
            _week_rank_by_user(league, week, pool=pool) for week in completed_weeks
        ] if include_weeks_won else []
        projected_ranks = (
            _week_rank_by_user(league, in_progress_week, pool=pool)
            if include_projected_week
            else {}
        )
        season_ranks = (
            _season_rank_by_user(league, season, league_rules, show_full_standings, pool=pool)
            if include_season
            else {}
        )
        season_incorrect = (
            _season_incorrect_by_user(
                league, season, league_rules, show_full_standings, pool=pool
            )
            if include_season
            else {}
        )
        services.payouts.apply_standings_money_columns(
            standings,
            payout_summary,
            completed_week_ranks=completed_ranks,
            projected_week_ranks=projected_ranks,
            season_ranks=season_ranks,
            season_incorrect=season_incorrect,
            include_weeks_won=include_weeks_won,
            include_projected_week=include_projected_week,
            include_season=include_season,
        )

    return standings


@login_required
def standings_view(request):
    league, user_leagues = _resolve_user_league(request)
    pool, league_pools = _resolve_pool_for_league(request, league) if league else (None, Pool.objects.none())
    
    # Check if user wants to see full standings (not adjusted for dropped weeks)
    show_full_standings = request.GET.get('full', 'false').lower() == 'true'
    
    # Check if user wants to see week standings or league picks
    week_id = request.GET.get('week')
    show_league_picks = request.GET.get('league_picks', 'false').lower() == 'true'
    show_what_if = request.GET.get('what_if', 'false').lower() in ('true', '1', 'on')
    show_unstarted_picks = request.GET.get('show_unstarted', 'false').lower() == 'true'
    show_projected_prizes = request.GET.get('prizes', 'false').lower() in ('true', '1', 'on')
    selected_week = None
    
    context = {
        'current_league': league,
        'current_pool': pool,
        'league_pools': league_pools,
        'user_leagues': user_leagues,
        'standings': [],
        'show_full_standings': show_full_standings,
        'selected_week': selected_week,
        'available_weeks': [],
        'show_week_standings': False,  # Will be set later based on logic
        'show_league_picks': show_league_picks,
        'show_what_if': show_what_if,
        'can_show_what_if': False,
        'what_if_games': [],
        'what_if_endpoint': reverse('standings_what_if'),
        'show_unstarted_picks': show_unstarted_picks,
        'show_projected_prizes': show_projected_prizes,
        'league_picks_data': None,  # Will be set if showing league picks
        'is_league_manager': False,  # Will be set based on user role
        'key_picks_enabled': False,  # Will be set based on league rules
        'show_total_points_tiebreak': False,
        'show_points_possible': False,
        'tiebreak_points_actual': None,
        'show_week_pick_status': False,
        'show_pick_status_only': False,
        'pick_status_week': None,
        'league_is_final': False,
        'week_is_final': False,
        'show_prizes': False,
        'prizes_available': False,
        'prizes_are_projected': False,
        'can_project_prizes': False,
        'show_weeks_won_col': False,
        'show_projected_week_col': False,
        'show_season_prize_col': False,
        'show_total_prize_col': False,
        'prize_week': None,
        'completed_prize_weeks': 0,
        'payout_summary': None,
    }
    
    if league:
        if pool and pool.pool_type == Pool.POOL_TYPE_BRACKET:
            from . import pool_views as _pool_views
            return _pool_views.render_bracket_standings(
                request, league, user_leagues, pool, league_pools, _active_season_for_pool(pool)
            )
        if pool and pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
            from . import pool_views as _pool_views
            return _pool_views.render_survivor_standings(
                request, league, user_leagues, pool, league_pools, _active_season_for_pool(pool)
            )

        pool_filter = {"pool": pool} if pool else {"league": league}
        lg_selection_filter = (
            {"league_selections__pool": pool}
            if pool
            else {"league_selections__league": league}
        )
        # Get active season for this pool's sport
        active_season = _active_season_for_pool(pool)
        context['active_season'] = active_season
        
        if active_season:
            # Get league rules to check drop_weeks setting
            league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
            
            # Get available periods (periods with live games or all games completed)
            available_weeks = []
            all_weeks = Period.objects.filter(season=active_season).order_by(
                Case(
                    When(season_type='regular', then=Value(0)),
                    When(season_type='postseason', then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                ),
                'number',
            )
            
            now = timezone.now()
            for week in all_weeks:
                # Check if this period has games in this pool
                week_games = Game.objects.filter(
                    period=week,
                    league_selections__is_active=True,
                    **lg_selection_filter,
                )
                
                if week_games.exists():
                    # Check game status
                    live_games = week_games.filter(is_final=False, home_score__isnull=False)
                    started_unfinished = week_games.filter(
                        is_final=False, kickoff__lte=now
                    )
                    all_final = not week_games.exclude(is_final=True).exists()
                    # Keep any week with a started/finished game available even
                    # when another selected game is delayed and has no score.
                    # Do not require What If mode or an active live score.
                    include_week = live_games.exists() or week_games.filter(
                        Q(kickoff__lte=now) | Q(is_final=True)
                    ).exists()
                    
                    if include_week:
                        available_weeks.append({
                            'week': week,
                            'has_live_games': live_games.exists() or started_unfinished.exists(),
                            'all_games_final': all_final,
                            'game_count': week_games.count()
                        })
            
            context['available_weeks'] = available_weeks

            # What If is only useful for the calendar-active period while at
            # least one pool game has started and is still unfinished.
            active_week = services.schedule.get_current_period(
                season=active_season, now=now
            )
            can_show_what_if = bool(
                active_week
                and LeagueGame.objects.filter(
                    **pool_filter,
                    is_active=True,
                    game__period=active_week,
                    game__season=active_season,
                    game__kickoff__lte=now,
                    game__is_final=False,
                ).exists()
            )
            context['can_show_what_if'] = can_show_what_if

            # Ignore stale/manual What If URLs outside its live window.
            if show_what_if:
                if can_show_what_if:
                    week_id = active_week.id
                else:
                    show_what_if = False
                    context['show_what_if'] = False
                    week_id = None
            
            # Handle 'latest' week parameter or validate week exists
            if week_id == 'latest' and available_weeks:
                # Prefer latest period that still has unfinished started games for What If
                if show_what_if:
                    unfinished = [
                        w for w in available_weeks if not w['all_games_final']
                    ]
                    latest_week_data = unfinished[-1] if unfinished else available_weeks[-1]
                else:
                    latest_week_data = available_weeks[-1]
                week_id = latest_week_data['week'].id
            elif week_id and available_weeks:
                # Validate that the requested period exists and is available
                try:
                    week_exists = any(w['week'].id == int(week_id) for w in available_weeks)
                    if not week_exists:
                        # Period doesn't exist or not available, default to latest
                        latest_week_data = available_weeks[-1]
                        week_id = latest_week_data['week'].id
                except (ValueError, TypeError):
                    # Invalid week_id, default to latest
                    latest_week_data = available_weeks[-1]
                    week_id = latest_week_data['week'].id


            # Handle week standings vs season standings vs league picks vs what-if
            if week_id:
                # Get period standings
                try:
                    selected_week = Period.objects.get(id=week_id, season=active_season)
                    context['selected_week'] = selected_week
                    
                    if show_what_if:
                        context['show_what_if'] = True
                        context['show_week_standings'] = False
                        context['show_league_picks'] = False
                        if league_rules:
                            context['what_if_games'] = services.whatif.get_simulatable_games(
                                league, selected_week, league_rules, pool=pool
                            )
                            context['what_if_allows_push'] = bool(
                                league_rules.against_the_spread_enabled
                                and not league_rules.force_hooks
                            )
                            context['what_if_against_the_spread'] = (
                                league_rules.against_the_spread_enabled
                            )
                        # Empty standings so the regular table is hidden
                        context['standings'] = []
                    elif show_league_picks:
                        # Check if user is a league manager (owner or admin)
                        is_manager = False
                        try:
                            membership = LeagueMembership.objects.get(league=league, user=request.user)
                            is_manager = membership.role in ['owner', 'admin']
                        except LeagueMembership.DoesNotExist:
                            pass
                        
                        # Show league picks for this period
                        context['show_league_picks'] = True
                        context['is_league_manager'] = is_manager
                        context['league_picks_data'] = get_league_picks_data(
                            league, selected_week, show_unstarted_picks, pool=pool
                        )
                    else:
                        # Show period standings
                        context['show_week_standings'] = True
                        
                        # Get member periods for this period
                        member_weeks = MemberPeriod.objects.filter(
                            **pool_filter,
                            period=selected_week,
                            user_id__in=_active_member_user_ids(league),
                        ).select_related('user', 'period')
                        
                        standings = []
                        key_made_by_user = _finished_key_picks_made_by_user(
                            league, week=selected_week, pool=pool
                        )
                        remaining_by_user = services.scoring.remaining_points_by_user(
                            league, league_rules, week=selected_week, pool=pool
                        )
                        
                        for member_week in member_weeks:
                            total = member_week.correct + member_week.incorrect + member_week.ties
                            win_pct = round((member_week.correct / total * 100) if total > 0 else 0, 1)
                            
                            # Finished key picks only (not max allowed / unstarted games)
                            key_picks_made = key_made_by_user.get(member_week.user_id, 0)
                            key_pick_pct = _key_pick_pct(member_week.correct_key, key_picks_made)
                            points = member_week.points
                            
                            standings.append({
                                'user': member_week.user,
                                'wins': member_week.correct,
                                'losses': member_week.incorrect,
                                'ties': member_week.ties,
                                'total': total,
                                'picks_made': member_week.picks_made,
                                'win_pct': win_pct,
                                'points': points,
                                'points_possible': points + remaining_by_user.get(
                                    member_week.user_id, 0
                                ),
                                'correct_key': member_week.correct_key,
                                'key_picks_made': key_picks_made,
                                'key_pick_pct': key_pick_pct,
                                'display_rank': member_week.rank or 999,
                                'points_guess': member_week.points_guess,
                                'points_actual': member_week.points_actual,
                                'tiebreak_abs_diff': member_week.tiebreak_abs_diff,
                            })
                        
                        # Sort by rank (ascending)
                        standings.sort(key=lambda x: x['display_rank'])

                        # Points behind the week leader (same pts as leader => —)
                        leader_points = (
                            standings[0]['points'] if standings else 0
                        )
                        for row in standings:
                            behind = leader_points - row['points']
                            row['points_behind'] = behind if behind > 0 else None

                        # Only show points possible while this period's slate has a
                        # started game that is not final. Future games should not expose
                        # the projection column before live play begins.
                        context['show_points_possible'] = LeagueGame.objects.filter(
                            **pool_filter,
                            is_active=True,
                            game__period=selected_week,
                            game__season=active_season,
                            game__kickoff__lte=now,
                            game__is_final=False,
                        ).exists()

                        week_is_final = services.payouts.is_week_slate_final(
                            league, selected_week, pool=pool
                        )
                        league_is_final = services.payouts.is_league_season_final(
                            league, league_rules, pool=pool
                        )
                        context['week_is_final'] = week_is_final
                        context['league_is_final'] = league_is_final
                        _apply_standings_prizes(
                            context,
                            standings,
                            league,
                            league_rules,
                            show_projected_prizes=show_projected_prizes,
                            league_is_final=league_is_final,
                            show_full_standings=show_full_standings,
                            season=active_season,
                            preferred_projected_week=selected_week,
                            week_only=True,
                            pool=pool,
                        )

                        context['standings'] = standings
                        context['key_picks_enabled'] = league_rules and league_rules.key_picks_enabled
                        show_tb = bool(league_rules and league_rules.tiebreaker == 2)
                        context['show_total_points_tiebreak'] = show_tb
                        if show_tb:
                            context['tiebreak_points_actual'] = next(
                                (
                                    row['points_actual']
                                    for row in standings
                                    if row.get('points_actual') is not None
                                ),
                                None,
                            )
                    
                except Period.DoesNotExist:
                    context['show_week_standings'] = False
                    context['selected_week'] = None
            
            # Default to season standings if no week selected
            if not week_id:
                # Get all member seasons for this pool/season
                member_seasons = MemberSeason.objects.filter(
                    **pool_filter,
                    season=active_season,
                    user_id__in=_active_member_user_ids(league),
                ).select_related('user')
                
                standings = []
                member_seasons = list(member_seasons)
                user_ids = [ms.user_id for ms in member_seasons]
                key_by_user_week = _finished_key_picks_by_user_week(league, active_season, pool=pool)
                remaining_by_user = services.scoring.remaining_points_by_user(
                    league, league_rules, season=active_season, pool=pool
                )
                dropped_weeks_by_user = {}
                if not show_full_standings and league_rules and league_rules.drop_weeks > 0:
                    dropped_weeks_by_user = _dropped_week_ids_for_season_display(
                        league, active_season, league_rules, user_ids, pool=pool
                    )
                
                for member_season in member_seasons:
                    if show_full_standings:
                        # Show full season stats (not adjusted)
                        points = member_season.points
                        correct = member_season.correct
                        correct_key = member_season.correct_key
                        incorrect = member_season.incorrect
                        ties = member_season.ties
                        picks_made = member_season.picks_made
                        total = correct + incorrect + ties
                        key_picks_made = _key_picks_made_for_user(
                            key_by_user_week, member_season.user_id
                        )
                    else:
                        # Show adjusted stats (default - with dropped weeks)
                        points = member_season.points - member_season.points_dropped
                        correct = member_season.correct - member_season.correct_dropped
                        correct_key = member_season.correct_key - member_season.correct_key_dropped
                        incorrect = member_season.incorrect - member_season.incorrect_dropped
                        ties = member_season.ties - member_season.ties_dropped
                        picks_made = member_season.picks_made - member_season.picks_made_dropped
                        total = correct + incorrect + ties
                        key_picks_made = _key_picks_made_for_user(
                            key_by_user_week,
                            member_season.user_id,
                            exclude_week_ids=dropped_weeks_by_user.get(member_season.user_id),
                        )
                    
                    display_rank = member_season.display_rank(league_rules, show_full_standings) or 999
                    win_pct = round((correct / total * 100) if total > 0 else 0, 1)
                    key_pick_pct = _key_pick_pct(correct_key, key_picks_made)
                    
                    standings.append({
                        'user': member_season.user,
                        'wins': correct,
                        'losses': incorrect,
                        'ties': ties,
                        'total': total,
                        'picks_made': picks_made,
                        'win_pct': win_pct,
                        'points': points,
                        'points_possible': points + remaining_by_user.get(
                            member_season.user_id, 0
                        ),
                        'correct_key': correct_key,
                        'key_picks_made': key_picks_made,
                        'key_pick_pct': key_pick_pct,
                        'display_rank': display_rank,
                    })
                
                # Sort standings by display rank (ascending)
                standings.sort(key=lambda x: x['display_rank'])

                # Points behind the season leader use the same displayed points
                # (including any configured drop-week adjustment).
                leader_points = standings[0]['points'] if standings else 0
                for row in standings:
                    behind = leader_points - row['points']
                    row['points_behind'] = behind if behind > 0 else None

                # Season points possible is useful only while a pool game is
                # actually in progress, not merely because future games remain.
                context['show_points_possible'] = LeagueGame.objects.filter(
                    **pool_filter,
                    is_active=True,
                    game__season=active_season,
                    game__kickoff__lte=now,
                    game__is_final=False,
                ).exists()

                league_is_final = services.payouts.is_league_season_final(league, league_rules, pool=pool)
                context['league_is_final'] = league_is_final

                _apply_standings_prizes(
                    context,
                    standings,
                    league,
                    league_rules,
                    show_projected_prizes=show_projected_prizes,
                    league_is_final=league_is_final,
                    show_full_standings=show_full_standings,
                    season=active_season,
                    pool=pool,
                )

                context['standings'] = standings

            if not week_id and not show_league_picks:
                pick_status = _get_display_week_pick_status(league, active_season, pool=pool)
                if pick_status:
                    context['show_week_pick_status'] = True
                    context['pick_status_week'] = pick_status['week']
                    if context['standings']:
                        context['show_pick_status_only'] = False
                        _apply_display_week_pick_status(context['standings'], pick_status)
                    else:
                        context['show_pick_status_only'] = True
                        context['standings'] = [
                            _empty_standing_row(
                                member_data['user'],
                                member_data['week_picks_made'],
                                member_data['week_picks_total'],
                            )
                            for member_data in pick_status['members']
                        ]
            
            context['league_rules'] = league_rules
            context['key_picks_enabled'] = league_rules and league_rules.key_picks_enabled
        else:
            # Fallback to old method if no active season or member seasons
            from django.contrib.auth import get_user_model
            User = get_user_model()
            
            # Try to get league rules for fallback case
            fallback_league_rules = None
            if active_season:
                fallback_league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
            
            # Get all members of the league
            members = User.objects.filter(
                league_memberships__league=league,
                league_memberships__is_active=True,
            ).distinct()
            
            standings = []
            remaining_by_user = services.scoring.remaining_points_by_user(
                league, fallback_league_rules, pool=pool
            )
            lg_filter = (
                {"game__league_selections__pool": pool}
                if pool
                else {"game__league_selections__league": league}
            )
            for member in members:
                all_picks = Pick.objects.filter(
                    user=member,
                    **pool_filter,
                    game__league_selections__is_active=True,
                    **lg_filter,
                )
                picks = all_picks.filter(is_correct__isnull=False)
                total = picks.count()
                wins = picks.filter(is_correct=True).count()
                losses = picks.filter(is_correct=False).count()
                ties = all_picks.filter(
                    game__is_final=True, is_correct__isnull=True
                ).count()
                picks_made = all_picks.count()
                
                # Key picks on finished games only
                finished_key_picks = all_picks.filter(
                    is_key_pick=True,
                    game__is_final=True,
                )
                key_picks_made = finished_key_picks.count()
                correct_key = finished_key_picks.filter(is_correct=True).count()
                
                win_pct = round((wins / total * 100) if total > 0 else 0, 1)
                
                key_pick_pct = _key_pick_pct(correct_key, key_picks_made)
                
                # Calculate points (1 for correct, 2 for key pick correct)
                points = picks.filter(is_correct=True).aggregate(
                    total_points=Sum(
                        Case(
                            When(is_key_pick=True, then=2),
                            default=1,
                            output_field=IntegerField()
                        )
                    )
                )['total_points'] or 0
                
                standings.append({
                    'user': member,
                    'wins': wins,
                    'losses': losses,
                    'ties': ties,
                    'total': total,
                    'picks_made': picks_made,
                    'win_pct': win_pct,
                    'points': points,
                    'points_possible': points + remaining_by_user.get(member.id, 0),
                    'correct_key': correct_key,
                    'key_picks_made': key_picks_made,
                    'key_pick_pct': key_pick_pct,
                })
            
            # Sort by points (descending), then by win_pct
            standings.sort(key=lambda x: (-x['points'], -x['win_pct']))
            
            # Assign ranks for fallback case
            current_rank = 1
            for i, standing in enumerate(standings):
                if i > 0 and standings[i-1]['points'] != standing['points']:
                    current_rank = i + 1
                standing['display_rank'] = current_rank
            
            context['standings'] = standings
            
            # Use the fallback league rules we got earlier
            context['league_rules'] = fallback_league_rules
            context['key_picks_enabled'] = fallback_league_rules and fallback_league_rules.key_picks_enabled
    
    return render(request, "cfb/standings.html", context)


@login_required
@require_POST
def standings_what_if_view(request):
    """
    JSON endpoint: simulate period/season standings for assumed game outcomes.
    Never writes MemberPeriod / MemberSeason / Pick.
    """
    import json

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}

    # Prefer explicit league_id from body, else fall back to query/membership default
    league_id = body.get("league_id") or request.GET.get("league_id")
    user_leagues = _user_leagues_qs(request.user)
    if league_id:
        league = user_leagues.filter(pk=league_id).first() or user_leagues.first()
    else:
        league = user_leagues.first()

    if not league:
        return JsonResponse({"ok": False, "error": "No league selected"}, status=400)

    pool_id = body.get("pool_id") or request.GET.get("pool_id")
    if pool_id:
        pool = league.pools.select_related("sport").filter(pk=pool_id).first()
    else:
        pool, _ = _resolve_pool_for_league(request, league)

    active_season = _active_season_for_pool(pool)
    if not active_season:
        return JsonResponse({"ok": False, "error": "No active season"}, status=400)

    pool_filter = {"pool": pool} if pool else {"league": league}
    league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
    if not league_rules:
        return JsonResponse({"ok": False, "error": "League rules not found"}, status=400)

    week_id = body.get("week_id") or body.get("period_id") or request.GET.get("week")
    if not week_id:
        return JsonResponse({"ok": False, "error": "week_id is required"}, status=400)

    try:
        week = Period.objects.get(id=int(week_id), season=active_season)
    except (Period.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Invalid week"}, status=400)

    raw_outcomes = body.get("outcomes") or {}
    if isinstance(raw_outcomes, list):
        outcomes = {}
        for item in raw_outcomes:
            if isinstance(item, dict) and "game_id" in item and "outcome" in item:
                outcomes[item["game_id"]] = item["outcome"]
    elif isinstance(raw_outcomes, dict):
        outcomes = raw_outcomes
    else:
        return JsonResponse({"ok": False, "error": "outcomes must be an object"}, status=400)

    use_drops = body.get("use_drops", True)
    if isinstance(use_drops, str):
        use_drops = use_drops.lower() in ("true", "1", "on")

    try:
        result = services.whatif.simulate_standings(
            league,
            week,
            league_rules,
            outcomes,
            use_season_drops=bool(use_drops),
            pool=pool,
        )
    except services.whatif.WhatIfError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse(
        {
            "ok": True,
            "league_id": league.id,
            "pool_id": pool.id if pool else None,
            "week_id": week.id,
            "period_id": week.id,
            "against_the_spread": result.against_the_spread,
            "allows_push": result.allows_push,
            "games": result.games,
            "week_standings": result.week_standings,
            "season_standings": result.season_standings,
        }
    )


@sensitive_post_parameters("oldpassword", "password1", "password2")
@login_required
def account_view(request):
    user = request.user
    has_usable_password = user.has_usable_password()
    social_accounts = SocialAccount.objects.filter(user=user)
    google_account = social_accounts.filter(provider="google").first()
    profile, _ = UserProfile.objects.get_or_create(user=user)

    name_form = AccountNameForm(instance=user)
    secondary_email_form = SecondaryEmailForm(instance=profile, user=user)
    if has_usable_password:
        password_form = ChangePasswordForm(user=user)
    else:
        password_form = SetPasswordForm(user=user)
    disconnect_form = DisconnectForm(request=request)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "update_name":
            name_form = AccountNameForm(request.POST, instance=user)
            if name_form.is_valid():
                name_form.save()
                messages.success(request, "Your profile has been updated.")
                return redirect("account")

        elif action == "update_secondary_email":
            secondary_email_form = SecondaryEmailForm(
                request.POST, instance=profile, user=user
            )
            if secondary_email_form.is_valid():
                secondary_email_form.save()
                messages.success(request, "Your secondary email has been updated.")
                return redirect("account")

        elif action == "change_password":
            if has_usable_password:
                password_form = ChangePasswordForm(user=user, data=request.POST)
            else:
                password_form = SetPasswordForm(user=user, data=request.POST)
            if password_form.is_valid():
                password_form.save()
                update_session_auth_hash(request, password_form.user)
                if has_usable_password:
                    messages.success(request, "Your password has been updated.")
                else:
                    messages.success(request, "Your password has been created.")
                return redirect("account")

        elif action == "disconnect_social":
            disconnect_form = DisconnectForm(request.POST, request=request)
            if disconnect_form.is_valid():
                disconnect_form.save()
                messages.success(request, "Provider disconnected from your account.")
                return redirect("account")
            for error in disconnect_form.non_field_errors():
                messages.error(request, error)
            for field_errors in disconnect_form.errors.values():
                for error in field_errors:
                    messages.error(request, error)

    return render(
        request,
        "cfb/account.html",
        {
            "name_form": name_form,
            "secondary_email_form": secondary_email_form,
            "password_form": password_form,
            "has_usable_password": has_usable_password,
            "google_account": google_account,
            "social_accounts": social_accounts,
            "disconnect_form": disconnect_form,
            "web_push_public_key": pwa.public_key(),
        },
    )


def contact_view(request):
    """
    Contact page is public so anyone can see support@, but only signed-in
    users can submit the form (keeps bots from spamming it).
    """
    support_email = settings.SUPPORT_EMAIL
    sent = request.GET.get("sent") == "1"

    if not request.user.is_authenticated:
        if request.method == "POST":
            login_url = reverse(settings.LOGIN_URL)
            return redirect(f"{login_url}?next={reverse('contact')}")
        return render(
            request,
            "cfb/contact.html",
            {
                "form": None,
                "support_email": support_email,
                "sent": False,
            },
        )

    user = request.user
    display_name = user.get_full_name().strip() or user.username
    initial = {
        "name": display_name,
        "email": user.email or "",
    }

    if request.method == "POST":
        form = ContactForm(request.POST)
        if form.is_valid():
            sent_ok = services.contact.send_contact_emails(
                name=form.cleaned_data["name"],
                email=form.cleaned_data["email"],
                subject=form.cleaned_data["subject"],
                message=form.cleaned_data["message"],
                user=user,
            )
            if sent_ok:
                return redirect(f"{reverse('contact')}?sent=1")
            messages.error(
                request,
                "Sorry, we couldn't send your message right now. "
                f"Please email {support_email} directly.",
            )
    else:
        form = ContactForm(initial=initial)

    return render(
        request,
        "cfb/contact.html",
        {
            "form": form,
            "support_email": support_email,
            "sent": sent,
        },
    )


@transaction.atomic
def _save_game_selections(request, league_id, pool_id=None):
    # Serialize manager saves so publication and the notification queue agree.
    league = League.objects.select_for_update().get(pk=league_id)
    requested_pool_id = pool_id or request.POST.get("pool_id") or request.GET.get("pool_id")
    pool = None
    if requested_pool_id:
        pool = league.pools.select_related("sport").filter(pk=requested_pool_id).first()
    if pool is None:
        pool = league.get_default_pool(create=True)

    pool_filter = {"pool": pool} if pool else {"league": league}
    redirect_url = f"/settings/?league_id={league.id}" + (f"&pool_id={pool.id}" if pool else "")

    # Process all game selections from the form
    lock_spread = request.POST.get("lock_spread") == "on"

    # Find all game IDs in the POST data
    game_ids = []
    for key in request.POST.keys():
        if key.startswith("game_") and key.endswith("_id"):
            game_id = request.POST.get(key)
            if game_id:
                game_ids.append(game_id)

    # Get league rules to check pick limit
    active_season = _active_season_for_pool(pool)
    league_rules = None
    if active_season:
        league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()

    # Check if against_the_spread is enabled for this pool
    ats_enabled = league_rules.against_the_spread_enabled if league_rules else False
    spread_lock_weekday = league_rules.spread_lock_weekday if league_rules else 2

    # Count how many games are being selected
    selected_games = []
    for game_id in game_ids:
        is_selected = request.POST.get(f"game_{game_id}_select") == "on"
        if is_selected:
            selected_games.append(game_id)

    # Check pick limit
    if league_rules and league_rules.pickable_games_per_week > 0:
        if len(selected_games) > league_rules.pickable_games_per_week:
            messages.error(request, f"You can only select up to {league_rules.pickable_games_per_week} games for this league. You selected {len(selected_games)} games.")
            return redirect(redirect_url)

    selected_count = 0
    locked_count = 0
    deselected_count = 0

    week = services.schedule.get_display_period(season=active_season)
    if request.POST.get("week_id") and (not week or str(week.pk) != request.POST["week_id"]):
        messages.warning(request, "The picks period has changed. Review the new period before saving.")
        return redirect(redirect_url)
    # Inactive LeagueGame rows are retained, so clearing and restoring a slate
    # does not announce a previously published period a second time.
    first_slate = (
        week and selected_games and league.is_active and (not pool or pool.is_active)
        and pwa.public_key()
        and not slate_games(pool or league, week).exists()
    )

    # Process each game
    for game_id in game_ids:
        is_selected = request.POST.get(f"game_{game_id}_select") == "on"

        try:
            game = Game.objects.get(pk=game_id)

            if is_selected:
                # Create or update LeagueGame
                league_game, _ = LeagueGame.objects.get_or_create(
                    pool=pool,
                    game=game,
                    defaults={'league': league, 'is_active': True}
                )

                # Lock the spread if requested and game has spreads
                if lock_spread and game.current_home_spread is not None:
                    league_game.locked_home_spread = game.current_home_spread
                    league_game.locked_away_spread = game.current_away_spread
                    league_game.spread_locked_at = timezone.now()
                    league_game.save(update_fields=["locked_home_spread", "locked_away_spread", "spread_locked_at"])
                    locked_count += 1
                elif ats_enabled and league_game.locked_home_spread is None:
                    # If against_the_spread is enabled and no locked spread yet, apply the spread lock rule
                    # BUT only if we're on or after the lock day - otherwise let the automated task handle it
                    from .services.spreads import get_spread_to_lock

                    spread_to_use, _lock_target_date = get_spread_to_lock(game, spread_lock_weekday)
                    if spread_to_use:
                        league_game.locked_home_spread = spread_to_use.home_spread
                        league_game.locked_away_spread = spread_to_use.away_spread
                        league_game.spread_locked_at = timezone.now()
                        league_game.save(update_fields=['locked_home_spread', 'locked_away_spread', 'spread_locked_at'])
                        locked_count += 1
                if not league_game.is_active:
                    league_game.is_active = True
                    league_game.save(update_fields=["is_active"])

                selected_count += 1
            else:
                # Deselect by marking as inactive (don't delete to preserve history)
                LeagueGame.objects.filter(**pool_filter, game=game).update(is_active=False)
                deselected_count += 1

        except Game.DoesNotExist:
            continue

    # Handle total points game selection
    total_points_game_id = request.POST.get("total_points_game_id")

    # Clear any existing total points game for this pool
    old_total_points_games = LeagueGame.objects.filter(**pool_filter, is_total_points_game=True)
    for old_game in old_total_points_games:
        old_game.is_total_points_game = False
        old_game.save(update_fields=["is_total_points_game"])

        # Clear is_total_points_game flag from any picks for this game
        Pick.objects.filter(**pool_filter, game=old_game.game, is_total_points_game=True).update(is_total_points_game=False)

    # Set the new total points game if one was selected
    if total_points_game_id:
        try:
            game = Game.objects.get(pk=total_points_game_id)
            # Verify this game is in the selected games
            league_game = LeagueGame.objects.get(**pool_filter, game=game, is_active=True)
            league_game.is_total_points_game = True
            league_game.save(update_fields=["is_total_points_game"])

            # Re-enable is_total_points_game flag for any picks that have points_guess for this game
            # This handles the case where admin changes tiebreaker game and then changes it back
            Pick.objects.filter(
                **pool_filter,
                game=game,
                points_guess__isnull=False
            ).update(is_total_points_game=True)
        except (Game.DoesNotExist, LeagueGame.DoesNotExist):
            # Silently ignore if game not found or not selected
            pass

    if first_slate and slate_games(pool or league, week).filter(
        is_active=True, game__is_final=False, game__kickoff__gt=timezone.now(),
    ).exists():
        queue_weekly_pushes(pool or league, week)

    # Show results
    target_label = f"{league.name} ({pool.display_name})" if pool and league.pools.count() > 1 else league.name
    if selected_count > 0:
        msg = f"Successfully selected {selected_count} game{'s' if selected_count != 1 else ''} for {target_label}"
        if locked_count > 0:
            msg += f" (locked spreads for {locked_count})"
        messages.success(request, msg + "!")
    elif deselected_count > 0:
        messages.info(request, f"Deselected {deselected_count} game(s) for {target_label}.")
    else:
        messages.info(request, "No changes made.")

    return redirect(redirect_url)


@login_required
def settings_view(request):
    if not _user_can_manage_leagues(request.user):
        messages.error(request, "You need to own or admin a league to manage settings.")
        return redirect("leagues_list")

    manageable_leagues = _managed_leagues_qs(request.user)
    league_id = request.GET.get("league_id")
    league = None
    if league_id:
        try:
            league = manageable_leagues.filter(pk=int(league_id)).first()
        except (TypeError, ValueError):
            league = None
    if league is None:
        league = manageable_leagues.first()
    
    if not league:
        # No league - show message instead of redirecting
        context = {
            "games_with_selection": [],
            "current_league": None,
            "current_pool": None,
            "league_pools": Pool.objects.none(),
            "manageable_leagues": manageable_leagues,
            "start": None,
            "end": None,
            "cfbd_enabled": bool(settings.CFBD_API_KEY),
            "provider_configured": bool(settings.CFBD_API_KEY),
        }
        return render(request, "cfb/settings.html", context)

    pool, league_pools = _resolve_pool_for_league(request, league, include_inactive=True)
    if pool and pool.pool_type == Pool.POOL_TYPE_BRACKET:
        from . import pool_views as _pool_views
        return _pool_views.render_bracket_settings(
            request, league, manageable_leagues, pool, league_pools, _active_season_for_pool(pool)
        )
    if pool and pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
        from . import pool_views as _pool_views
        return _pool_views.render_survivor_settings(
            request, league, manageable_leagues, pool, league_pools, _active_season_for_pool(pool)
        )

    pool_filter = {"pool": pool} if pool else {"league": league}
    
    if request.method == "POST":
        action = request.POST.get("do")
        
        if action == "save_league_rules":
            # Get league from form
            form_league_id = request.POST.get("league_id")
            form_pool_id = request.POST.get("pool_id")
            season_id = request.POST.get("season_id")
            
            if form_league_id and season_id:
                if request.user.is_staff:
                    target_league = get_object_or_404(League, pk=form_league_id)
                else:
                    target_league = get_object_or_404(
                        League,
                        pk=form_league_id,
                        memberships__user=request.user,
                        memberships__is_active=True,
                        memberships__role__in=["owner", "admin"],
                    )
                
                target_season = get_object_or_404(Season, pk=season_id)
                target_pool = None
                if form_pool_id:
                    target_pool = target_league.pools.select_related("sport").filter(pk=form_pool_id).first()
                if target_pool is None:
                    target_pool = target_league.get_default_pool(sport=target_season.sport, create=True)
                
                # Get or create league rules for this pool/season
                try:
                    # Parse payout structure data
                    from decimal import Decimal
                    
                    entry_fee = request.POST.get("entry_fee", "").strip()
                    entry_fee_value = Decimal(entry_fee) if entry_fee else None
                    
                    weekly_payout_percent = request.POST.get("weekly_payout_percent", "").strip()
                    weekly_payout_percent_value = Decimal(weekly_payout_percent) if weekly_payout_percent else None
                    
                    season_payout_percent = request.POST.get("season_payout_percent", "").strip()
                    season_payout_percent_value = Decimal(season_payout_percent) if season_payout_percent else None
                    
                    # Parse weekly payout structure
                    weekly_payout_structure = {}
                    weekly_spots = request.POST.get("weekly_payout_spots", "").strip()
                    if weekly_spots:
                        try:
                            num_spots = int(weekly_spots)
                            for i in range(1, num_spots + 1):
                                spot_key = f"weekly_spot_{i}_percent"
                                spot_value = request.POST.get(spot_key, "").strip()
                                if spot_value:
                                    weekly_payout_structure[str(i)] = float(spot_value)
                        except (ValueError, TypeError):
                            pass
                    
                    # Parse season payout structure
                    season_payout_structure = {}
                    season_spots = request.POST.get("season_payout_spots", "").strip()
                    if season_spots:
                        try:
                            num_spots = int(season_spots)
                            for i in range(1, num_spots + 1):
                                spot_key = f"season_spot_{i}_percent"
                                spot_value = request.POST.get(spot_key, "").strip()
                                if spot_value:
                                    season_payout_structure[str(i)] = float(spot_value)
                        except (ValueError, TypeError):
                            pass
                    
                    season_payout_last_percent = request.POST.get("season_payout_last_percent", "").strip()
                    season_payout_last_percent_value = Decimal(season_payout_last_percent) if season_payout_last_percent else None

                    season_end_period = None
                    season_end_week_id = (
                        request.POST.get("season_end_period")
                        or request.POST.get("season_end_week")
                        or ""
                    ).strip()
                    if season_end_week_id:
                        season_end_period = get_object_or_404(
                            Period,
                            pk=season_end_week_id,
                            season=target_season,
                        )
                    
                    league_rules, created = LeagueRules.objects.get_or_create(
                        pool=target_pool,
                        season=target_season,
                        defaults={
                            'league': target_league,
                            'points_per_correct_pick': int(request.POST.get("points_per_correct_pick", 1)),
                            'key_pick_extra_points': int(request.POST.get("key_pick_extra_points", 1)),
                            'drop_weeks': int(request.POST.get("drop_weeks", 0)),
                            'against_the_spread_enabled': request.POST.get("against_the_spread_enabled") == "on",
                            'force_hooks': request.POST.get("force_hooks") == "on",
                            'spread_lock_weekday': int(request.POST.get("spread_lock_weekday", 2)),
                            'pickable_games_per_week': int(request.POST.get("pickable_games_per_week", 10)),
                            'picks_per_week': int(request.POST.get("picks_per_week", 0)),
                            'key_picks_enabled': request.POST.get("key_picks_enabled") == "on",
                            'number_of_key_picks': int(request.POST.get("number_of_key_picks", 1)),
                            'pick_reminder_emails_enabled': request.POST.get("pick_reminder_emails_enabled") == "on",
                            'tiebreaker': int(request.POST.get("tiebreaker", 0)),
                            'entry_fee': entry_fee_value,
                            'weekly_payout_percent': weekly_payout_percent_value,
                            'season_payout_percent': season_payout_percent_value,
                            'weekly_payout_structure': weekly_payout_structure,
                            'season_payout_structure': season_payout_structure,
                            'season_payout_last_percent': season_payout_last_percent_value,
                            'season_end_period': season_end_period,
                        }
                    )
                    
                    if not created:
                        # Update existing rules
                        league_rules.points_per_correct_pick = int(request.POST.get("points_per_correct_pick", 1))
                        league_rules.key_pick_extra_points = int(request.POST.get("key_pick_extra_points", 1))
                        league_rules.drop_weeks = int(request.POST.get("drop_weeks", 0))
                        league_rules.against_the_spread_enabled = request.POST.get("against_the_spread_enabled") == "on"
                        league_rules.force_hooks = request.POST.get("force_hooks") == "on"
                        league_rules.spread_lock_weekday = int(request.POST.get("spread_lock_weekday", 2))
                        league_rules.pickable_games_per_week = int(request.POST.get("pickable_games_per_week", 10))
                        league_rules.picks_per_week = int(request.POST.get("picks_per_week", 0))
                        league_rules.key_picks_enabled = request.POST.get("key_picks_enabled") == "on"
                        league_rules.number_of_key_picks = int(request.POST.get("number_of_key_picks", 1))
                        league_rules.pick_reminder_emails_enabled = request.POST.get("pick_reminder_emails_enabled") == "on"
                        league_rules.tiebreaker = int(request.POST.get("tiebreaker", 0))
                        league_rules.entry_fee = entry_fee_value
                        league_rules.weekly_payout_percent = weekly_payout_percent_value
                        league_rules.season_payout_percent = season_payout_percent_value
                        league_rules.weekly_payout_structure = weekly_payout_structure
                        league_rules.season_payout_structure = season_payout_structure
                        league_rules.season_payout_last_percent = season_payout_last_percent_value
                        league_rules.season_end_period = season_end_period
                        league_rules.save()
                    
                    action_word = "created" if created else "updated"
                    messages.success(request, f"League rules for '{target_league.name}' ({target_season.year}) have been {action_word} successfully!")
                except (ValueError, TypeError) as e:
                    messages.error(request, f"Invalid input: {e}")
                
                return redirect(f"/settings/?league_id={target_league.id}&pool_id={target_pool.id}")
        
        if action == "create_announcement":
            form_league_id = request.POST.get("league_id")
            title = (request.POST.get("title") or "").strip()
            body = (request.POST.get("body") or "").strip()
            kind = request.POST.get("kind") or LeagueAnnouncement.KIND_ONE_TIME
            level = request.POST.get("level") or LeagueAnnouncement.LEVEL_INFO
            if not form_league_id:
                messages.error(request, "League is required.")
                return redirect("settings")
            target_league = _get_managed_league_or_404(request.user, form_league_id)
            if not title or not body:
                messages.error(request, "Title and message are required.")
                return redirect(f"/settings/?league_id={target_league.id}#announcements")
            if kind not in dict(LeagueAnnouncement.KIND_CHOICES):
                messages.error(request, "Invalid announcement type.")
                return redirect(f"/settings/?league_id={target_league.id}#announcements")
            if level not in dict(LeagueAnnouncement.LEVEL_CHOICES):
                messages.error(request, "Invalid announcement level.")
                return redirect(f"/settings/?league_id={target_league.id}#announcements")
            try:
                starts_at = _parse_optional_datetime(request.POST.get("starts_at"))
                ends_at = _parse_optional_datetime(request.POST.get("ends_at"))
            except ValueError:
                messages.error(request, "Invalid start or end date.")
                return redirect(f"/settings/?league_id={target_league.id}#announcements")
            if starts_at and ends_at and ends_at <= starts_at:
                messages.error(request, "End time must be after start time.")
                return redirect(f"/settings/?league_id={target_league.id}#announcements")
            announcement = LeagueAnnouncement.objects.create(
                league=target_league,
                title=title[:200],
                body=body,
                kind=kind,
                level=level,
                starts_at=starts_at,
                ends_at=ends_at,
                created_by=request.user,
            )
            messages.success(request, "Announcement posted to league members.")
            if request.POST.get("send_email") == "on":
                sent, skipped, failed = services.announcements.send_announcement_emails(
                    request, announcement
                )
                if sent:
                    messages.success(
                        request,
                        f"Emailed {sent} member{'s' if sent != 1 else ''}.",
                    )
                if skipped:
                    messages.warning(
                        request,
                        f"Skipped {skipped} member{'s' if skipped != 1 else ''} with no email.",
                    )
                if failed:
                    messages.error(
                        request,
                        f"Failed to email {failed} member{'s' if failed != 1 else ''}.",
                    )
                if not sent and not skipped and not failed:
                    messages.warning(request, "No active members to email.")
            return redirect(f"/settings/?league_id={target_league.id}#announcements")

        if action == "toggle_announcement":
            form_league_id = request.POST.get("league_id")
            announcement_id = request.POST.get("announcement_id")
            target_league = _get_managed_league_or_404(request.user, form_league_id)
            announcement = get_object_or_404(
                LeagueAnnouncement,
                pk=announcement_id,
                league=target_league,
            )
            announcement.is_active = not announcement.is_active
            announcement.save(update_fields=["is_active", "updated_at"])
            state = "activated" if announcement.is_active else "deactivated"
            messages.success(request, f"Announcement {state}.")
            return redirect(f"/settings/?league_id={target_league.id}#announcements")

        if action == "delete_announcement":
            form_league_id = request.POST.get("league_id")
            announcement_id = request.POST.get("announcement_id")
            target_league = _get_managed_league_or_404(request.user, form_league_id)
            announcement = get_object_or_404(
                LeagueAnnouncement,
                pk=announcement_id,
                league=target_league,
            )
            announcement.delete()
            messages.success(request, "Announcement deleted.")
            return redirect(f"/settings/?league_id={target_league.id}#announcements")

        if action == "save_selections":
            target = _get_managed_league_or_404(request.user, request.POST.get("league_id") or league.pk)
            return _save_game_selections(request, target.pk, pool_id=request.POST.get("pool_id"))

    # Get active season for this pool's sport
    active_season = _active_season_for_pool(pool)
    all_seasons = (
        Season.objects.filter(sport=pool.sport).order_by('-year')
        if pool
        else Season.objects.all().order_by('-year')
    )

    # Get current period and its timestamp range
    current_week = services.schedule.get_display_period(season=active_season) if active_season else None
    start, end = None, None
    games = Game.objects.none()
    
    if current_week:
        start, end = services.schedule.get_period_datetime_range(current_week)
        games = Game.objects.filter(
            season=current_week.season,
            kickoff__range=(start, end)
        ).select_related("home_team", "away_team", "season__sport").order_by("kickoff")
        if pool is None or pool.sport.slug == "cfb":
            games = games.filter(
                Q(home_team__classification='fbs') | Q(away_team__classification='fbs')
            )
    
    # Get existing pool games for this period's games (kickoff already scoped above).
    # Do not filter on selected_at — admins often save the slate before the period starts.
    league_games_dict = {}
    if current_week and games.exists():
        league_games_dict = {
            lg.game_id: lg 
            for lg in LeagueGame.objects.filter(
                **pool_filter,
                game__in=games, 
                is_active=True,
            )
        }
    
    # Combine games with their league_game status
    games_with_selection = [(g, league_games_dict.get(g.id)) for g in games]
    currently_selected_count = sum(1 for _, lg in games_with_selection if lg)
    
    # Get league rules for active season (or create default)
    league_rules = None
    if active_season:
        league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
        if not league_rules:
            league_rules = LeagueRules.objects.create(
                pool=pool,
                league=league,
                season=active_season,
            )
    
    # Get AP poll rankings for teams (current period)
    team_rankings = {}
    if active_season and current_week:
        rankings = Ranking.objects.filter(
            season=active_season,
            period=current_week,
            poll='AP Top 25'
        ).select_related('team')
        
        # Create a dict mapping team_id to rank
        team_rankings = {r.team_id: r.rank for r in rankings}
    
    # Get team records for all teams in the games
    team_records = {}
    if active_season:
        # Get all unique teams from the games
        game_teams = set()
        for game, _ in games_with_selection:
            game_teams.add(game.home_team_id)
            game_teams.add(game.away_team_id)
        
        # Get team records for these teams
        teams_with_records = Team.objects.filter(
            season=active_season,
            id__in=game_teams
        )
        
        # Create a dict mapping team_id to (wins, losses) tuple
        team_records = {
            team.id: (team.record_wins, team.record_losses)
            for team in teams_with_records
        }
    
    # Serialize JSON fields for template
    weekly_payout_structure_json = "{}"
    season_payout_structure_json = "{}"
    if league_rules:
        import json
        if league_rules.weekly_payout_structure:
            weekly_payout_structure_json = json.dumps(league_rules.weekly_payout_structure)
        if league_rules.season_payout_structure:
            season_payout_structure_json = json.dumps(league_rules.season_payout_structure)
    
    # Get league member count for payout calculations
    league_member_count = 0
    league_announcement_list = []
    if league:
        league_member_count = LeagueMembership.objects.filter(league=league, is_active=True).count()
        league_announcement_list = list(
            LeagueAnnouncement.objects.filter(league=league)
            .annotate(dismissal_count=Count("dismissals"))
            .order_by("-created_at")[:50]
        )

    season_weeks = []
    if active_season:
        season_weeks = list(
            Period.objects.filter(season=active_season).order_by(
                Case(
                    When(season_type='regular', then=Value(0)),
                    When(season_type='postseason', then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                ),
                'number',
            )
        )

    payout_weeks_by_end = services.payouts.resolve_league_weeks_counts_by_end_period(
        season_weeks,
        season_id=active_season.id if active_season else None,
        pool_id=pool.id if pool else (league_rules.pool_id if league_rules else None),
        league_id=league.id if league else None,
    )
    payout_weeks_default = payout_weeks_by_end.get(None, services.payouts.WEEKS_IN_SEASON)
    for w in season_weeks:
        w.payout_weeks_count = payout_weeks_by_end.get(w.id, payout_weeks_default)
    selected_end_id = league_rules.season_end_period_id if league_rules else None
    payout_weeks_count = payout_weeks_by_end.get(selected_end_id, payout_weeks_default)

    provider_configured = (
        is_sport_provider_configured(pool.sport)
        if pool
        else bool(settings.CFBD_API_KEY)
    )
    
    context = {
        "games_with_selection": games_with_selection,
        "currently_selected_count": currently_selected_count,
        "weekly_push_available": bool(pwa.public_key()),
        "current_week": current_week,
        "current_period": current_week,
        "current_league": league,
        "current_pool": pool,
        "league_pools": league_pools,
        "manageable_leagues": manageable_leagues,
        "league_rules": league_rules,
        "all_seasons": all_seasons,
        "active_season": active_season,
        "season_weeks": season_weeks,
        "payout_weeks_count": payout_weeks_count,
        "payout_weeks_default": payout_weeks_default,
        "weekly_payout_structure_json": weekly_payout_structure_json,
        "season_payout_structure_json": season_payout_structure_json,
        "league_member_count": league_member_count,
        "league_announcement_list": league_announcement_list,
        "start": start,
        "end": end,
        "team_rankings": team_rankings,
        "team_records": team_records,
        "cfbd_enabled": bool(settings.CFBD_API_KEY),
        "provider_configured": provider_configured,
        "pick_reminder_hours_before_kickoff": settings.PICK_REMINDER_HOURS_BEFORE_KICKOFF,
    }
    return render(request, "cfb/settings.html", context)


@login_required
def start_new_season_view(request):
    if not request.user.is_staff:
        return redirect("home")

    sports = list(Sport.objects.filter(is_active=True).order_by("id"))
    if not sports:
        sports = [Sport.get_default()]

    selected_sport_slug = (
        request.POST.get("sport")
        or request.GET.get("sport")
        or sports[0].slug
    ).strip().lower()
    selected_sport = next((s for s in sports if s.slug == selected_sport_slug), sports[0])

    active_season = Season.get_active(sport=selected_sport)
    default_year = (active_season.year + 1) if active_season else timezone.now().year

    sport_seasons = [
        {
            "sport": sport,
            "active_season": Season.get_active(sport=sport),
            "provider_configured": is_sport_provider_configured(sport),
        }
        for sport in sports
    ]

    def _context(year=None, name="", sport=selected_sport):
        current_active = Season.get_active(sport=sport)
        fallback_year = (current_active.year + 1) if current_active else timezone.now().year
        return {
            "active_season": current_active,
            "selected_sport": sport,
            "sports": sports,
            "sport_seasons": sport_seasons,
            "year": year if year is not None else fallback_year,
            "name": name,
        }

    if request.method == "POST":
        year_raw = request.POST.get("year", "").strip()
        name = request.POST.get("name", "").strip()
        confirmed = request.POST.get("confirm") == "on"

        if not confirmed:
            messages.error(request, "You must confirm before starting a new season.")
            return render(request, "cfb/start_new_season.html", _context(year_raw, name))

        try:
            year = int(year_raw)
        except (TypeError, ValueError):
            messages.error(request, "Enter a valid season year.")
            return render(request, "cfb/start_new_season.html", _context(year_raw, name))

        if year < 1900 or year > 2100:
            messages.error(request, "Season year must be between 1900 and 2100.")
            return render(request, "cfb/start_new_season.html", _context(year, name))

        try:
            result = services.season.start_new_season(
                year,
                name=name,
                sport_slug=selected_sport.slug,
            )
        except services.season.SeasonAlreadyExistsError as exc:
            messages.error(request, str(exc))
            return render(request, "cfb/start_new_season.html", _context(year, name))

        season = result["season"]
        previous = result["previous_season"]
        rules_copied = result["rules_copied"]

        if previous:
            messages.success(
                request,
                f"Started {season.name} ({season.year}) for {season.sport.name}. {previous.year} is no longer active. "
                f"Copied rules for {rules_copied} pool{'s' if rules_copied != 1 else ''}. "
                f"{result.get('leagues_paused', 0)} league(s) are closed until owners open them for {season.year}.",
            )
        else:
            messages.success(
                request,
                f"Started {season.name} ({season.year}) for {season.sport.name} and set it as the active season. "
                f"{result.get('leagues_paused', 0)} league(s) are closed until owners open them for {season.year}.",
            )

        provider_label = season.sport.data_provider.upper()
        if result.get("initialize_mode") == "queued":
            messages.info(request, f"{provider_label} data pull for {season.sport.name} {season.year} has been queued.")
        elif result.get("initialize_mode") == "background":
            messages.info(
                request,
                f"{provider_label} data pull for {season.sport.name} {season.year} started in the background. "
                f"Teams and games will show up shortly.",
            )
        else:
            messages.warning(
                request,
                f"Season created, but the {provider_label} data pull did not start. "
                f"Run: python manage.py initialize_season {season.year} --sport {season.sport.slug}",
            )

        return redirect("settings")

    return render(request, "cfb/start_new_season.html", _context(default_year))


def _league_rules_context(league, active_season=None, member_count=None, *, pool=None):
    """Read-only rules and payout summary for members (and league detail)."""
    if pool is None and league is not None:
        pool = league.get_default_pool(
            sport=active_season.sport if active_season else None,
            create=False,
        )
    if active_season is None:
        active_season = _active_season_for_pool(pool)

    league_rules = None
    if league and active_season:
        pool_filter = {"pool": pool} if pool else {"league": league}
        league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()

    if member_count is None:
        member_count = 0
        if league:
            member_count = LeagueMembership.objects.filter(league=league, is_active=True).count()

    return {
        "active_season": active_season,
        "league_rules": league_rules,
        "payout_summary": services.payouts.build_payout_summary(league_rules, member_count),
        "league_member_count": member_count,
    }


@login_required
def roster_view(request):
    league, user_leagues = _resolve_user_league(request)
    pool, league_pools = _resolve_pool_for_league(request, league) if league else (None, Pool.objects.none())
    
    context = {
        'current_league': league,
        'current_pool': pool,
        'league_pools': league_pools,
        'user_leagues': user_leagues,
        'roster': [],
    }
    
    if league:
        pool_filter = {"pool": pool} if pool else {"league": league}
        # Get all members with their membership info
        memberships = LeagueMembership.objects.filter(league=league).select_related('user').order_by('-role', 'joined_at')
        
        roster = []
        active_season = _active_season_for_pool(pool)
        for membership in memberships:
            picks = Pick.objects.filter(user=membership.user, **pool_filter, is_correct__isnull=False)
            if active_season:
                picks = picks.filter(game__season=active_season)
            total = picks.count()
            wins = picks.filter(is_correct=True).count()
            losses = total - wins
            win_pct = round((wins / total * 100) if total > 0 else 0, 1)
            
            roster.append({
                'membership': membership,
                'user': membership.user,
                'role': membership.role,
                'joined_at': membership.joined_at,
                'wins': wins,
                'losses': losses,
                'total': total,
                'win_pct': win_pct,
            })
        
        context['roster'] = roster
    
    return render(request, "cfb/roster.html", context)


def picked_team_id_not_in_game(picked_team_id: int, game: Game) -> bool:
    return picked_team_id not in (game.home_team_id, game.away_team_id)


def get_league_picks_data(league, week, show_unstarted_picks=False, *, pool=None):
    """
    Get league picks data for a specific period.
    Returns data structure for the league picks table.
    """
    from django.contrib.auth import get_user_model
    User = get_user_model()
    
    pool_filter = {"pool": pool} if pool else {"league": league}
    # Get all league members
    members = User.objects.filter(
        league_memberships__league=league,
        league_memberships__is_active=True,
    ).distinct()
    
    # Get games for this period that are selected for this pool
    start, end = services.schedule.get_period_datetime_range(week)
    league_games = LeagueGame.objects.filter(
        **pool_filter,
        is_active=True,
        game__period=week,
        game__kickoff__range=(start, end)
    ).select_related('game__home_team', 'game__away_team').order_by('game__kickoff')
    
    # Get all games (not just started/finished ones)
    games = [lg.game for lg in league_games]
    
    # Get all picks for this period and pool
    picks = Pick.objects.filter(
        **pool_filter,
        game__in=games
    ).select_related('user', 'picked_team', 'game').order_by('user__username', 'game__kickoff')
    
    # Organize picks by user
    picks_by_user = {}
    for pick in picks:
        if pick.user_id not in picks_by_user:
            picks_by_user[pick.user_id] = []
        picks_by_user[pick.user_id].append(pick)
    
    # Create member data structure
    members_data = []
    for member in members:
        member_picks = picks_by_user.get(member.id, [])
        members_data.append({
            'user': member,
            'picks': member_picks
        })
    
    return {
        'games': games,
        'members': members_data,
        'show_unstarted_picks': show_unstarted_picks
    }


@user_passes_test(lambda u: u.is_staff)
def admin_import_schedule(request):
    """Import schedule for the current season using the sport's configured data provider."""
    from .tasks import pull_season_games

    sport_slug = (request.GET.get("sport") or "cfb").strip().lower()
    active_season = Season.get_active(sport=sport_slug)
    if not active_season:
        return JsonResponse({"ok": False, "error": f"No active season found for sport '{sport_slug}'"})
    
    # Trigger task to pull ALL games for the season
    pull_season_games(force=True, sport_slug=sport_slug)
    
    # Count total games in the season
    count = Game.objects.filter(season=active_season).count()
    
    return JsonResponse({
        "ok": True,
        "imported": count,
        "season": active_season.year,
        "sport": active_season.sport.slug,
    })


@user_passes_test(lambda u: u.is_staff)
def admin_update_live(request):
    updated = services.live.fetch_and_store_live_scores()
    return JsonResponse({"ok": True, "updated": updated})


@login_required
def update_live_scores(request):
    """Allow logged-in users to update live scores from ESPN API."""
    if request.method == "POST":
        league_id = request.POST.get('league_id')
        pool_id = request.POST.get('pool_id')
        updated = services.live.fetch_and_store_live_scores()
        
        if updated > 0:
            messages.success(request, f"Updated scores for {updated} game{'s' if updated != 1 else ''}!")
        else:
            messages.info(request, "No games needed updating at this time.")
        
        # Redirect back to live page with league & pool
        params = []
        if league_id:
            params.append(f"league_id={league_id}")
        if pool_id:
            params.append(f"pool_id={pool_id}")
        if params:
            return redirect(f"/live/?{'&'.join(params)}")
        return redirect("live")
    
    return redirect("live")


# ============ LEAGUE VIEWS ============

def _complete_league_join(request, league):
    existing = LeagueMembership.objects.filter(league=league, user=request.user).first()
    if existing:
        if existing.is_active:
            messages.info(request, f"You are already a member of '{league.name}'.")
        else:
            messages.warning(
                request,
                f"You are already a member of '{league.name}', but your membership is inactive. "
                "Open the league page to activate it, or use the link from your opt-in email.",
            )
        return redirect("league_detail", league_id=league.id)

    LeagueMembership.objects.create(
        league=league,
        user=request.user,
        role="member",
    )
    logger.info("league_joined league=%s", league.id)
    messages.success(request, f"You have joined '{league.name}'!")
    return redirect("league_detail", league_id=league.id)


def _personal_invite_redirect_after_accept(request, invite, result):
    league = invite.league
    if result == "joined":
        messages.success(request, f"You have joined '{league.name}'!")
    elif result == "reactivated":
        messages.success(request, f"Your membership in '{league.name}' is active again.")
    elif result == "already_member":
        messages.info(request, f"You are already a member of '{league.name}'.")
    elif result == "already_accepted":
        messages.info(request, f"This invitation to '{league.name}' was already accepted.")
    if result in ("joined", "reactivated"):
        logger.info(
            "personal_invite_%s league=%s invite=%s",
            result,
            league.id,
            invite.id,
        )
    return redirect("league_detail", league_id=league.id)


def personal_invite_view(request, token):
    """Accept a recipient-specific league invitation."""
    invite = get_personal_invite(token)
    status = invite_status(invite)

    if status == "missing":
        messages.error(request, "This invitation link is invalid.")
        return redirect("leagues_list")

    request.session[PERSONAL_INVITE_TOKEN_SESSION_KEY] = token
    league = invite.league

    if status == "revoked":
        messages.error(request, "This invitation has been revoked.")
        return redirect("leagues_list")

    if status == "expired":
        messages.error(request, "This invitation has expired.")
        return redirect("leagues_list")

    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "This league is not open for new members right now.")
        return redirect("leagues_list")

    if request.user.is_authenticated:
        if not user_has_verified_email(request.user, invite.email):
            return render(
                request,
                "cfb/personal_invite.html",
                {
                    "invite": invite,
                    "league": league,
                    "token": token,
                    "email_mismatch": True,
                    "expected_email": invite.email,
                    "actual_email": request.user.email,
                },
            )

        result = accept_personal_invite(invite, request.user)
        if result == "email_mismatch":
            return render(
                request,
                "cfb/personal_invite.html",
                {
                    "invite": invite,
                    "league": league,
                    "token": token,
                    "email_mismatch": True,
                    "expected_email": invite.email,
                    "actual_email": request.user.email,
                },
            )
        if result in ("joined", "reactivated", "already_member", "already_accepted"):
            return _personal_invite_redirect_after_accept(request, invite, result)

    if status == "accepted":
        if request.user.is_authenticated:
            membership = LeagueMembership.objects.filter(
                league=league, user=request.user
            ).first()
            if membership:
                return _personal_invite_redirect_after_accept(request, invite, "already_accepted")
        return render(
            request,
            "cfb/personal_invite.html",
            {
                "invite": invite,
                "league": league,
                "token": token,
                "already_accepted": True,
            },
        )

    return render(
        request,
        "cfb/personal_invite.html",
        {
            "invite": invite,
            "league": league,
            "token": token,
            "invite_path": invite.get_path(),
            "needs_password_setup": invite_needs_password_setup(invite),
            "existing_user": get_user_for_invite_email(invite.email),
        },
    )


@sensitive_post_parameters("password1", "password2")
def personal_invite_signup_view(request, token):
    """Create an account from a personal league invitation without email confirmation."""
    invite = get_personal_invite(token)
    status = invite_status(invite)

    if status == "missing":
        messages.error(request, "This invitation link is invalid.")
        return redirect("leagues_list")
    if status in ("revoked", "expired"):
        messages.error(request, "This invitation is no longer valid.")
        return redirect("leagues_list")
    if status == "accepted":
        messages.info(request, "This invitation has already been accepted.")
        return redirect("personal_invite", token=token)

    league = invite.league
    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "This league is not open for new members right now.")
        return redirect("leagues_list")

    if request.user.is_authenticated:
        return redirect("personal_invite", token=token)

    existing_user = get_user_for_invite_email(invite.email)
    if existing_user is not None:
        if not existing_user.has_usable_password():
            return redirect("personal_invite_set_password", token=token)
        messages.info(
            request,
            "You already have an account. Sign in to accept this invitation.",
        )
        return redirect(f"{reverse('account_login')}?next={invite.get_path()}")

    request.session[PERSONAL_INVITE_TOKEN_SESSION_KEY] = token

    if request.method == "POST":
        form = PersonalInviteSignupForm(request.POST, invite_email=invite.email)
        if form.is_valid():
            user = User.objects.create_user(
                username=form.cleaned_data["username"],
                email=invite.email,
                password=form.cleaned_data["password1"],
            )
            EmailAddress.objects.create(
                user=user,
                email=invite.email,
                verified=True,
                primary=True,
            )
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            result = accept_personal_invite(invite, user)
            if result in ("joined", "reactivated", "already_member", "already_accepted"):
                return _personal_invite_redirect_after_accept(request, invite, result)
            messages.error(request, "Unable to accept this invitation.")
            return redirect("leagues_list")
    else:
        form = PersonalInviteSignupForm(invite_email=invite.email)

    return render(
        request,
        "cfb/personal_invite_signup.html",
        {
            "invite": invite,
            "league": league,
            "token": token,
            "form": form,
        },
    )


@sensitive_post_parameters("password1", "password2")
def personal_invite_set_password_view(request, token):
    """Let a pre-entered account set its first password from a personal invite."""
    invite = get_personal_invite(token)
    status = invite_status(invite)

    if status == "missing":
        messages.error(request, "This invitation link is invalid.")
        return redirect("leagues_list")
    if status in ("revoked", "expired"):
        messages.error(request, "This invitation is no longer valid.")
        return redirect("leagues_list")
    if status == "accepted":
        messages.info(request, "This invitation has already been accepted.")
        return redirect("personal_invite", token=token)

    league = invite.league
    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "This league is not open for new members right now.")
        return redirect("leagues_list")

    if request.user.is_authenticated:
        return redirect("personal_invite", token=token)

    existing_user = get_user_for_invite_email(invite.email)
    if existing_user is None or existing_user.has_usable_password():
        return redirect("personal_invite", token=token)

    request.session[PERSONAL_INVITE_TOKEN_SESSION_KEY] = token

    if request.method == "POST":
        form = PersonalInviteSetPasswordForm(request.POST)
        if form.is_valid():
            existing_user.set_password(form.cleaned_data["password1"])
            update_fields = ["password"]
            if not existing_user.email:
                existing_user.email = invite.email
                update_fields.append("email")
            existing_user.save(update_fields=update_fields)
            EmailAddress.objects.update_or_create(
                user=existing_user,
                email=invite.email.lower(),
                defaults={"verified": True, "primary": True},
            )
            login(request, existing_user, backend="django.contrib.auth.backends.ModelBackend")
            result = accept_personal_invite(invite, existing_user)
            if result in ("joined", "reactivated", "already_member", "already_accepted"):
                return _personal_invite_redirect_after_accept(request, invite, result)
            messages.error(request, "Unable to accept this invitation.")
            return redirect("leagues_list")
    else:
        form = PersonalInviteSetPasswordForm()

    return render(
        request,
        "cfb/personal_invite_set_password.html",
        {
            "invite": invite,
            "league": league,
            "token": token,
            "form": form,
            "existing_user": existing_user,
        },
    )


def _active_league_admin(league, user):
    return LeagueMembership.objects.filter(
        league=league,
        user=user,
        is_active=True,
        role__in=("owner", "admin"),
    ).first()


def _join_password_error(password, password_confirm):
    if len(password) < JOIN_PASSWORD_MIN_LENGTH:
        return f"Join password must be at least {JOIN_PASSWORD_MIN_LENGTH} characters."
    if password != password_confirm:
        return "Join passwords do not match."
    return None


@login_required
def leagues_list_view(request):
    """Show leagues the user belongs to, plus a password join form."""
    user_leagues = _user_leagues_qs(request.user, include_inactive=True)
    return render(request, "cfb/leagues_list.html", {"user_leagues": user_leagues})


@login_required
@sensitive_post_parameters("join_password", "join_password_confirm")
def league_create_view(request):
    """Create a new league."""
    available_sports = list(Sport.objects.filter(is_active=True).order_by("id"))
    if not available_sports:
        available_sports = [Sport.get_default()]
    available_pool_types = list_pool_types()

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()
        join_password = request.POST.get("join_password", "")
        join_password_confirm = request.POST.get("join_password_confirm", "")
        sport_slug = (request.POST.get("sport") or available_sports[0].slug).strip().lower()
        pool_type = (request.POST.get("pool_type") or Pool.POOL_TYPE_PICKEM).strip().lower()
        form_values = {
            "name": name,
            "description": description,
            "selected_sport": sport_slug,
            "selected_pool_type": pool_type,
            "available_sports": available_sports,
            "available_pool_types": available_pool_types,
            "join_password_min_length": JOIN_PASSWORD_MIN_LENGTH,
        }

        if not name:
            messages.error(request, "League name is required.")
            return render(request, "cfb/league_create.html", form_values)

        password_error = _join_password_error(join_password, join_password_confirm)
        if password_error:
            messages.error(request, password_error)
            return render(request, "cfb/league_create.html", form_values)

        if League.objects.filter(name__iexact=name).exists():
            messages.error(request, f"A league with the name '{name}' already exists. Please choose a different name.")
            return render(request, "cfb/league_create.html", form_values)

        sport = next((s for s in available_sports if s.slug == sport_slug), available_sports[0])
        valid_pool_types = {choice[0] for choice in Pool.POOL_TYPE_CHOICES}
        if pool_type not in valid_pool_types:
            pool_type = Pool.POOL_TYPE_PICKEM

        from .services.pools import get_pool_type_spec

        spec = get_pool_type_spec(pool_type)
        if spec.supported_sports and sport.slug not in spec.supported_sports:
            aligned_sport = next((s for s in available_sports if s.slug in spec.supported_sports), None)
            if aligned_sport:
                sport = aligned_sport

        try:
            league = League(
                name=name,
                description=description,
                created_by=request.user,
            )
            league.set_join_password(join_password)
            league.save()

            LeagueMembership.objects.create(
                league=league,
                user=request.user,
                role="owner",
            )

            pool = Pool.objects.create(
                league=league,
                sport=sport,
                pool_type=pool_type,
                name=f"{sport.short_name} {dict(Pool.POOL_TYPE_CHOICES).get(pool_type, pool_type.title())}",
            )

            active_season = Season.get_active(sport=sport)
            if active_season:
                if pool_type == Pool.POOL_TYPE_BRACKET:
                    from .services.pools.bracket import get_or_create_bracket_rules
                    get_or_create_bracket_rules(pool, active_season)
                elif pool_type == Pool.POOL_TYPE_SURVIVOR:
                    from .services.pools.survivor import get_or_create_survivor_rules
                    get_or_create_survivor_rules(pool, active_season)
                else:
                    LeagueRules.objects.get_or_create(
                        pool=pool,
                        season=active_season,
                        defaults={"league": league},
                    )

            logger.info("league_created league=%s name=%s sport=%s pool_type=%s", league.id, league.name, sport.slug, pool_type)
            messages.success(request, f"League '{league.name}' created successfully!")
            return redirect("league_detail", league_id=league.id)

        except ValidationError as e:
            messages.error(request, str(e))
            return render(request, "cfb/league_create.html", form_values)

    return render(
        request,
        "cfb/league_create.html",
        {
            "join_password_min_length": JOIN_PASSWORD_MIN_LENGTH,
            "available_sports": available_sports,
            "available_pool_types": available_pool_types,
            "selected_sport": available_sports[0].slug,
            "selected_pool_type": Pool.POOL_TYPE_PICKEM,
        },
    )


@login_required
def league_detail_view(request, league_id):
    """View details of a specific league."""
    league = get_object_or_404(League, pk=league_id)

    try:
        membership = LeagueMembership.objects.get(league=league, user=request.user)
        is_member = True
        user_role = membership.role
        membership_is_active = membership.is_active
    except LeagueMembership.DoesNotExist:
        is_member = False
        user_role = None
        membership_is_active = False

    is_admin = user_role in ["owner", "admin"] and membership_is_active
    can_manage_this_league = is_admin or request.user.is_staff
    can_close_league = (user_role == "owner" and membership_is_active) or request.user.is_staff
    memberships = LeagueMembership.objects.filter(league=league).select_related("user").order_by("-role", "joined_at")
    active_member_count = memberships.filter(is_active=True).count()
    pending_opt_in_count = memberships.filter(is_active=False, role="member").count()

    current_pool, league_pools = _resolve_pool_for_league(request, league, include_inactive=True)
    active_season = _active_season_for_pool(current_pool)
    season_paid = _season_paid_map(league, active_season, pool=current_pool)
    for membership in memberships:
        membership.season_paid = season_paid.get(membership.user_id, False)

    available_sports = list(Sport.objects.filter(is_active=True).order_by("id"))
    if not available_sports:
        available_sports = [Sport.get_default()]
    available_pool_types = list_pool_types()

    context = {
        "league": league,
        "current_pool": current_pool,
        "league_pools": league_pools,
        "available_sports": available_sports,
        "available_pool_types": available_pool_types,
        "is_member": is_member,
        "user_role": user_role,
        "memberships": memberships,
        "is_owner": user_role == "owner",
        "is_admin": is_admin,
        "can_manage_this_league": can_manage_this_league,
        "can_close_league": can_close_league,
        "can_open_for_season": can_manage_this_league and league.season_opt_in_required,
        "can_email_opt_in": can_manage_this_league and league.is_active and not league.season_opt_in_required,
        "pending_opt_in_count": pending_opt_in_count,
        "membership_is_active": membership_is_active,
        "active_member_count": active_member_count,
        "inactive_member_count": memberships.count() - active_member_count,
        "active_season": active_season,
        "join_password_min_length": JOIN_PASSWORD_MIN_LENGTH,
    }
    context.update(
        _league_rules_context(league, active_season, active_member_count, pool=current_pool)
    )
    if current_pool and active_season:
        if current_pool.pool_type == Pool.POOL_TYPE_BRACKET:
            from .services.pools.bracket import get_or_create_bracket_rules
            context["bracket_rules"] = get_or_create_bracket_rules(current_pool, active_season)
        elif current_pool.pool_type == Pool.POOL_TYPE_SURVIVOR:
            from .services.pools.survivor import get_or_create_survivor_rules
            context["survivor_rules"] = get_or_create_survivor_rules(current_pool, active_season)
    if is_member:
        context["invite_url"] = request.build_absolute_uri(league.get_invite_path())
    return render(request, "cfb/league_detail.html", context)


@login_required
@require_POST
def league_pool_create_view(request, league_id):
    """Allow league owners/admins to add a new sport/pool to their league."""
    league = get_object_or_404(League, pk=league_id)
    if not (request.user.is_staff or _active_league_admin(league, request.user)):
        messages.error(request, "You do not have permission to add pools to this league.")
        return redirect("league_detail", league_id=league.id)

    sport_slug = (request.POST.get("sport") or "").strip().lower()
    pool_type = (request.POST.get("pool_type") or Pool.POOL_TYPE_PICKEM).strip().lower()
    custom_name = (request.POST.get("name") or "").strip()[:120]

    sport = Sport.objects.filter(slug=sport_slug, is_active=True).first()
    if not sport:
        messages.error(request, "Please select a valid sport.")
        return redirect("league_detail", league_id=league.id)

    valid_pool_types = dict(Pool.POOL_TYPE_CHOICES)
    if pool_type not in valid_pool_types:
        messages.error(request, "Please select a valid pool type.")
        return redirect("league_detail", league_id=league.id)

    from .services.pools import get_pool_type_spec

    spec = get_pool_type_spec(pool_type)
    if spec.supported_sports and sport.slug not in spec.supported_sports:
        # Automatically align to supported sport (e.g. CBB for March Madness Bracket)
        aligned_sport = Sport.objects.filter(slug__in=spec.supported_sports, is_active=True).first()
        if aligned_sport:
            sport = aligned_sport
        else:
            messages.error(request, f"{spec.name} is not supported for {sport.name}.")
            return redirect("league_detail", league_id=league.id)

    pool_name = custom_name or f"{sport.short_name} {valid_pool_types[pool_type]}"
    pool = Pool.objects.create(
        league=league,
        sport=sport,
        pool_type=pool_type,
        name=pool_name,
    )

    active_season = Season.get_active(sport=sport)
    if active_season:
        if pool_type == Pool.POOL_TYPE_BRACKET:
            from .services.pools.bracket import get_or_create_bracket_rules
            get_or_create_bracket_rules(pool, active_season)
        elif pool_type == Pool.POOL_TYPE_SURVIVOR:
            from .services.pools.survivor import get_or_create_survivor_rules
            get_or_create_survivor_rules(pool, active_season)
        else:
            LeagueRules.objects.get_or_create(
                pool=pool,
                season=active_season,
                defaults={"league": league},
            )

    logger.info(
        "league_pool_created league=%s pool=%s sport=%s pool_type=%s",
        league.id,
        pool.id,
        sport.slug,
        pool_type,
    )
    messages.success(request, f"Added '{pool.display_name}' pool to '{league.name}'.")
    return redirect(f"{reverse('league_detail', args=[league.id])}?pool_id={pool.id}")


@login_required
@require_POST
def league_pool_toggle_view(request, league_id, pool_id):
    """Allow league owners/admins to activate or pause a pool."""
    league = get_object_or_404(League, pk=league_id)
    if not (request.user.is_staff or _active_league_admin(league, request.user)):
        messages.error(request, "You do not have permission to manage pools in this league.")
        return redirect("league_detail", league_id=league.id)

    pool = get_object_or_404(Pool, pk=pool_id, league=league)
    pool.is_active = not pool.is_active
    if pool.is_active and pool.season_opt_in_required:
        pool.season_opt_in_required = False
        pool.save(update_fields=["is_active", "season_opt_in_required"])
    else:
        pool.save(update_fields=["is_active"])

    state = "activated" if pool.is_active else "paused"
    messages.success(request, f"Pool '{pool.display_name}' has been {state}.")
    return redirect(f"{reverse('league_detail', args=[league.id])}?pool_id={pool.id}")


@login_required
@require_POST
@sensitive_post_parameters("join_password")
def league_join_view(request, league_id):
    """Join a league with its join password."""
    league = get_object_or_404(League, pk=league_id, is_active=True)
    if not league.check_join_password(request.POST.get("join_password", "")):
        messages.error(request, "Incorrect join password.")
        return redirect("league_detail", league_id=league.id)
    return _complete_league_join(request, league)


@login_required
@require_POST
@sensitive_post_parameters("join_password")
def league_join_by_name_view(request):
    """Join a league from the leagues list using name + password."""
    name = request.POST.get("name", "").strip()
    password = request.POST.get("join_password", "")
    league = League.objects.filter(name__iexact=name, is_active=True).first()
    if not league or not league.check_join_password(password):
        messages.error(request, "League not found or password is incorrect.")
        return redirect("leagues_list")
    return _complete_league_join(request, league)


@login_required
def league_invite_view(request, token):
    """Join via an admin-shared invite link, skipping the password."""
    league = League.from_invite_token(token)
    if not league:
        messages.error(request, "This invite link is invalid or has been revoked.")
        return redirect("leagues_list")

    existing = LeagueMembership.objects.filter(league=league, user=request.user).first()
    if request.method == "POST":
        return _complete_league_join(request, league)

    return render(
        request,
        "cfb/league_invite.html",
        {
            "league": league,
            "token": token,
            "existing": existing,
        },
    )


@login_required
@require_POST
def league_rotate_invite_view(request, league_id):
    """Invalidate existing invite links and issue a new one."""
    league = get_object_or_404(League, pk=league_id)
    if not _active_league_admin(league, request.user):
        messages.error(request, "You do not have permission to manage this league.")
        return redirect("league_detail", league_id=league.id)

    league.rotate_invite()
    league.save(update_fields=["invite_version"])
    messages.success(request, "Invite link regenerated. Previous links no longer work.")
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
@sensitive_post_parameters("join_password", "join_password_confirm")
def league_change_join_password_view(request, league_id):
    """Let owners/admins set a new join password."""
    league = get_object_or_404(League, pk=league_id)
    if not _active_league_admin(league, request.user):
        messages.error(request, "You do not have permission to manage this league.")
        return redirect("league_detail", league_id=league.id)

    password = request.POST.get("join_password", "")
    password_confirm = request.POST.get("join_password_confirm", "")
    password_error = _join_password_error(password, password_confirm)
    if password_error:
        messages.error(request, password_error)
        return redirect("league_detail", league_id=league.id)

    league.set_join_password(password)
    league.save(update_fields=["join_password"])
    messages.success(request, "Join password updated.")
    return redirect("league_detail", league_id=league.id)


def _can_close_or_delete_league(league, user):
    if user.is_staff:
        return True
    return LeagueMembership.objects.filter(
        league=league,
        user=user,
        is_active=True,
        role="owner",
    ).exists()


@login_required
@require_POST
def league_close_view(request, league_id):
    """Deactivate a league so nobody new can join and it drops out of pick selectors."""
    league = get_object_or_404(League, pk=league_id)
    if not _can_close_or_delete_league(league, request.user):
        messages.error(request, "Only the league owner can close this league.")
        return redirect("league_detail", league_id=league.id)

    if not league.is_active:
        messages.info(request, f"'{league.name}' is already closed.")
        return redirect("league_detail", league_id=league.id)

    league.is_active = False
    league.save(update_fields=["is_active"])
    logger.info("league_closed league=%s", league.id)
    messages.success(request, f"'{league.name}' is closed. You can reopen or delete it.")
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_reopen_view(request, league_id):
    """Reactivate a closed league."""
    league = get_object_or_404(League, pk=league_id)
    if not _can_close_or_delete_league(league, request.user):
        messages.error(request, "Only the league owner can reopen this league.")
        return redirect("league_detail", league_id=league.id)

    if league.is_active:
        messages.info(request, f"'{league.name}' is already open.")
        return redirect("league_detail", league_id=league.id)

    if league.season_opt_in_required:
        messages.error(
            request,
            "This league is waiting to be opened for the new season. Use Open for this season instead of Reopen.",
        )
        return redirect("league_detail", league_id=league.id)

    league.is_active = True
    league.save(update_fields=["is_active"])
    logger.info("league_reopened league=%s", league.id)
    messages.success(request, f"'{league.name}' is open again.")
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_open_for_season_view(request, league_id):
    """Open a league for the current season and require members to opt back in."""
    league = get_object_or_404(League, pk=league_id)
    if not (request.user.is_staff or _active_league_admin(league, request.user)):
        messages.error(request, "You do not have permission to open this league for the season.")
        return redirect("league_detail", league_id=league.id)

    if not league.season_opt_in_required:
        messages.info(request, f"'{league.name}' does not need a season opt-in.")
        return redirect("league_detail", league_id=league.id)

    pool, _ = _resolve_pool_for_league(request, league, include_inactive=True)
    active_season = _active_season_for_pool(pool)
    year_label = str(active_season.year) if active_season else "this season"

    deactivated = LeagueMembership.objects.filter(league=league, role="member").update(is_active=False)
    LeagueMembership.objects.filter(league=league, role__in=("owner", "admin")).update(is_active=True)
    league.is_active = True
    league.season_opt_in_required = False
    league.save(update_fields=["is_active", "season_opt_in_required"])
    league.pools.filter(season_opt_in_required=True).update(
        is_active=True,
        season_opt_in_required=False,
    )

    logger.info(
        "league_opened_for_season league=%s deactivated_members=%s",
        league.id,
        deactivated,
    )
    messages.success(
        request,
        f"'{league.name}' is open for {year_label}. "
        f"{deactivated} returning member{'s' if deactivated != 1 else ''} must opt in. "
        "You can email them from this page.",
    )
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_email_opt_in_view(request, league_id):
    """Email inactive members a personal opt-in link."""
    league = get_object_or_404(League, pk=league_id)
    if not (request.user.is_staff or _active_league_admin(league, request.user)):
        messages.error(request, "You do not have permission to email members in this league.")
        return redirect("league_detail", league_id=league.id)

    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "Open the league for this season before sending opt-in emails.")
        return redirect("league_detail", league_id=league.id)

    pool, _ = _resolve_pool_for_league(request, league, include_inactive=True)
    active_season = _active_season_for_pool(pool)
    if not active_season:
        messages.error(request, "There is no active season.")
        return redirect("league_detail", league_id=league.id)

    sent, skipped, failed = services.opt_in.send_season_opt_in_emails(request, league, active_season)
    if sent:
        messages.success(request, f"Sent opt-in email to {sent} member{'s' if sent != 1 else ''}.")
    if skipped:
        messages.warning(request, f"Skipped {skipped} member{'s' if skipped != 1 else ''} with no email address.")
    if failed:
        messages.error(request, f"{failed} email{'s' if failed != 1 else ''} failed to send. Check the server logs.")
    if not sent and not skipped and not failed:
        messages.info(request, "There are no inactive members to email.")
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_email_invite_view(request, league_id):
    """Email a league invite (or season opt-in) to a single address."""
    league = get_object_or_404(League, pk=league_id)
    if not (request.user.is_staff or _active_league_admin(league, request.user)):
        messages.error(request, "You do not have permission to invite people to this league.")
        return redirect("league_detail", league_id=league.id)

    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "Open the league for this season before sending invites.")
        return redirect("league_detail", league_id=league.id)

    pool, _ = _resolve_pool_for_league(request, league, include_inactive=True)
    active_season = _active_season_for_pool(pool)
    try:
        result, email = services.invites.send_league_email_invite(
            request,
            league,
            request.POST.get("email", ""),
            season=active_season,
        )
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        return redirect("league_detail", league_id=league.id)

    if result == "already_active":
        messages.info(request, f"{email} is already an active member of this league.")
    elif result == "no_season":
        messages.error(request, "There is no active season to send an opt-in email for.")
    elif result == "opt_in_sent":
        messages.success(request, f"Sent season opt-in email to {email}.")
    elif result == "existing_sent":
        messages.success(request, f"Sent league invite to {email}.")
    elif result == "new_sent":
        messages.success(request, f"Sent join site and league invite to {email}.")
    else:
        messages.error(request, f"Failed to send email to {email}. Check the server logs.")
    if result in ("opt_in_sent", "existing_sent", "new_sent"):
        logger.info("league_email_invite league=%s result=%s email=%s", league.id, result, email)
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_self_activate_view(request, league_id):
    """Let a logged-in inactive member opt back in for the current season."""
    league = get_object_or_404(League, pk=league_id)
    membership = LeagueMembership.objects.filter(league=league, user=request.user).first()
    if not membership:
        messages.error(request, "You are not a member of this league.")
        return redirect("leagues_list")

    if not league.is_active or league.season_opt_in_required:
        messages.error(request, "This league is not open for the season yet.")
        return redirect("league_detail", league_id=league.id)

    if membership.is_active:
        messages.info(request, f"You are already active in '{league.name}'.")
        return redirect("league_detail", league_id=league.id)

    membership.is_active = True
    membership.save(update_fields=["is_active"])
    for pool in league.pools.filter(is_active=True).select_related("sport"):
        season = Season.get_active(sport=pool.sport)
        if season:
            _ensure_season_payment_row(league, season, membership.user, pool=pool)
    logger.info("league_self_activated league=%s", league.id)
    messages.success(request, f"You are active in '{league.name}' for this season.")
    return redirect("league_detail", league_id=league.id)


@login_required
def league_opt_in_view(request, token):
    """Activate membership from a personal email link."""
    active_seasons = list(Season.objects.filter(is_active=True).select_related("sport"))
    active_season = None
    membership = None
    for candidate_season in active_seasons:
        matched = LeagueMembership.from_opt_in_token(token, candidate_season.year)
        if matched:
            membership = matched
            active_season = candidate_season
            break

    if not membership:
        messages.error(request, "This opt-in link is invalid or has expired.")
        return redirect("leagues_list")

    league = membership.league
    if request.user.pk != membership.user_id:
        messages.error(
            request,
            "This opt-in link is for a different account. Log in as that user and open the link again.",
        )
        return redirect("league_detail", league_id=league.id)

    if request.method == "POST":
        if not league.is_active or league.season_opt_in_required:
            messages.error(request, "This league is not open for the season yet.")
            return redirect("league_detail", league_id=league.id)
        if membership.is_active:
            messages.info(request, f"You are already active in '{league.name}'.")
            return redirect("league_detail", league_id=league.id)
        membership.is_active = True
        membership.save(update_fields=["is_active"])
        _ensure_season_payment_row(league, active_season, membership.user)
        logger.info("league_opt_in league=%s", league.id)
        messages.success(request, f"You are active in '{league.name}' for this season.")
        return redirect("league_detail", league_id=league.id)

    return render(
        request,
        "cfb/league_opt_in.html",
        {
            "league": league,
            "token": token,
            "membership": membership,
            "active_season": active_season,
        },
    )


@login_required
@require_POST
def league_delete_view(request, league_id):
    """Permanently delete a league and all of its picks, members, and rules."""
    league = get_object_or_404(League, pk=league_id)
    if not _can_close_or_delete_league(league, request.user):
        messages.error(request, "Only the league owner can delete this league.")
        return redirect("league_detail", league_id=league.id)

    confirm_name = request.POST.get("confirm_name", "").strip()
    if confirm_name.lower() != league.name.lower():
        messages.error(request, "League name did not match. Nothing was deleted.")
        return redirect("league_detail", league_id=league.id)

    name = league.name
    league_pk = league.id
    league.delete()
    logger.info("league_deleted league=%s name=%s", league_pk, name)
    messages.success(request, f"League '{name}' has been deleted.")
    return redirect("leagues_list")


@login_required
def league_leave_view(request, league_id):
    """Leave a league."""
    league = get_object_or_404(League, pk=league_id)
    
    try:
        membership = LeagueMembership.objects.get(league=league, user=request.user)
        
        # Don't allow owner to leave (they should delete the league instead)
        if membership.role == "owner":
            messages.error(request, "League owners cannot leave their league. You can delete it or transfer ownership instead.")
            return redirect("league_detail", league_id=league.id)
        
        membership.delete()
        logger.info("league_left league=%s", league.id)
        messages.success(request, f"You have left '{league.name}'.")
        return redirect("leagues_list")
        
    except LeagueMembership.DoesNotExist:
        messages.error(request, "You are not a member of this league.")
        return redirect("leagues_list")


@login_required
@require_POST
def league_member_status_view(request, league_id, membership_id):
    """Allow league owners and admins to set a member active or inactive."""
    league = get_object_or_404(League, pk=league_id)
    actor = LeagueMembership.objects.filter(
        league=league, user=request.user, is_active=True
    ).first()

    if not actor or actor.role not in ("owner", "admin"):
        messages.error(request, "You do not have permission to manage members in this league.")
        return redirect("league_detail", league_id=league.id)

    membership = get_object_or_404(LeagueMembership, pk=membership_id, league=league)

    if membership.user_id == request.user.id:
        messages.error(request, "You cannot change your own membership status.")
        return redirect("league_detail", league_id=league.id)

    if membership.role == "owner":
        messages.error(request, "The league owner's status cannot be changed.")
        return redirect("league_detail", league_id=league.id)

    if membership.role == "admin" and actor.role != "owner":
        messages.error(request, "Only the league owner can change an admin's status.")
        return redirect("league_detail", league_id=league.id)

    status = request.POST.get("status")
    if status not in ("active", "inactive"):
        messages.error(request, "Invalid membership status.")
        return redirect("league_detail", league_id=league.id)

    membership.is_active = status == "active"
    membership.save(update_fields=["is_active"])

    label = "active" if membership.is_active else "inactive"
    logger.info(
        "league_member_status league=%s target_user=%s status=%s",
        league.id,
        membership.user_id,
        label,
    )
    messages.success(request, f"{membership.user.username} is now {label} in '{league.name}'.")
    return redirect("league_detail", league_id=league.id)


@login_required
@require_POST
def league_member_paid_view(request, league_id, membership_id):
    """Allow league owners and admins to mark a member as paid or unpaid."""
    league = get_object_or_404(League, pk=league_id)
    actor = LeagueMembership.objects.filter(
        league=league, user=request.user, is_active=True
    ).first()

    if not actor or actor.role not in ("owner", "admin"):
        messages.error(request, "You do not have permission to manage payments in this league.")
        return redirect("league_detail", league_id=league.id)

    pool, _ = _resolve_pool_for_league(request, league, include_inactive=True)
    active_season = _active_season_for_pool(pool)
    redirect_url = reverse("league_detail", args=[league.id])
    if pool:
        redirect_url = f"{redirect_url}?pool_id={pool.id}"

    if not active_season:
        messages.error(request, "There is no active season.")
        return redirect(redirect_url)

    pool_filter = {"pool": pool} if pool else {"league": league}
    league_rules = LeagueRules.objects.filter(**pool_filter, season=active_season).first()
    entry_fee = league_rules.entry_fee if league_rules and league_rules.entry_fee else 0
    if entry_fee <= 0:
        messages.error(request, "This league has no entry fee.")
        return redirect(redirect_url)

    membership = get_object_or_404(LeagueMembership, pk=membership_id, league=league)

    paid = request.POST.get("paid")
    if paid not in ("paid", "unpaid"):
        messages.error(request, "Invalid payment status.")
        return redirect(redirect_url)

    is_paid = paid == "paid"
    resolved_pool = pool or league.get_default_pool(sport=active_season.sport, create=True)
    payment, _ = MemberSeasonPayment.objects.update_or_create(
        pool=resolved_pool,
        season=active_season,
        user=membership.user,
        # Reset dismiss so a fresh paid mark shows the home receipt again.
        defaults={"league": league, "paid": is_paid, "paid_receipt_dismissed": False},
    )

    label = "paid" if payment.paid else "unpaid"
    logger.info(
        "league_member_paid league=%s pool=%s season=%s target_user=%s status=%s",
        league.id,
        resolved_pool.id,
        active_season.year,
        membership.user_id,
        label,
    )
    messages.success(
        request,
        f"{membership.user.username} is marked as {label} for {active_season.year} in '{league.name}'.",
    )
    return redirect(redirect_url)
