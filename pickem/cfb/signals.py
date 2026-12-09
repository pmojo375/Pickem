"""
Signal handlers for updating member statistics when games are finalized
or league locked spreads change on final games, plus auth activity logs.
"""
import logging

from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from pickem.log import get_request_id, set_request_context, user_label_for

from . import analytics
from .models import Game, LeagueGame, PushSubscription
from .pwa import SESSION_DEVICE
from .services.scoring import update_member_week_for_game

logger = logging.getLogger(__name__)


def _client_ip(request) -> str:
    if request is None:
        return "-"
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip() or "-"
    return request.META.get("REMOTE_ADDR") or "-"


def _capture_auth_event(event: str, user, request=None, extra=None):
    if user is None:
        return
    properties = {**(extra or {}), "$set": analytics.person_props(user)}
    if request is not None:
        properties["$ip"] = _client_ip(request)
    analytics.capture(user.pk, event, properties)


@receiver(user_logged_in)
def log_user_logged_in(sender, request, user, **kwargs):
    label = user_label_for(user)
    set_request_context(request_id=get_request_id(), user_label=label)
    logger.info("login user=%s ip=%s", label, _client_ip(request))
    analytics.identify_request_user(user)
    _capture_auth_event("user_logged_in", user, request)


@receiver(user_logged_out)
def log_user_logged_out(sender, request, user, **kwargs):
    logger.info(
        "logout user=%s ip=%s",
        user_label_for(user) if user else "-",
        _client_ip(request),
    )
    device_id = request.session.get(SESSION_DEVICE) if request is not None else None
    if user and device_id:
        PushSubscription.objects.filter(pk=device_id, user=user).delete()
    _capture_auth_event("user_logged_out", user, request)
    set_request_context(request_id=get_request_id(), user_label="-")


@receiver(user_login_failed)
def log_user_login_failed(sender, credentials, request, **kwargs):
    username = (credentials or {}).get("username") or (credentials or {}).get("email") or "-"
    logger.warning(
        "login_failed username=%s ip=%s",
        username,
        _client_ip(request),
    )
    analytics.capture(
        f"failed:{username}",
        "user_login_failed",
        {"attempted_username": username, "$ip": _client_ip(request)},
    )

@receiver(pre_save, sender=Game)
def cache_previous_game_state(sender, instance, raw=False, **kwargs):
    """Cache whether the game was already final before this save."""
    if raw:
        instance._was_final = False
        return

    if not instance.pk:
        instance._was_final = False
        return

    try:
        previous_final = sender.objects.only("is_final").get(pk=instance.pk).is_final
    except sender.DoesNotExist:
        previous_final = False

    instance._was_final = previous_final


@receiver(post_save, sender=Game)
def game_finalized(sender, instance, created, update_fields, **kwargs):
    """
    Signal handler to update member statistics when a game is marked as final.
    """
    was_final = getattr(instance, "_was_final", False)
    became_final = instance.is_final and (created or not was_final)

    if became_final:
        try:
            logger.info(f"Game {instance.id} marked as final, updating member statistics")
            update_member_week_for_game(instance)
        except Exception as e:
            logger.error(f"Error updating member statistics for game {instance.id}: {e}", exc_info=True)

        try:
            from cfb.tasks import queue_team_records_update
            sport_slug = instance.season.sport.slug if instance.season_id else "cfb"
            queue_team_records_update(instance.season.year, sport_slug=sport_slug)
        except Exception as e:
            logger.error(f"Error queuing team records update for game {instance.id}: {e}", exc_info=True)

        try:
            from cfb.services.pools.bracket import handle_game_finalized_for_brackets
            from cfb.services.pools.survivor import handle_game_finalized_for_survivor
            handle_game_finalized_for_brackets(instance)
            handle_game_finalized_for_survivor(instance)
        except Exception as e:
            logger.error(f"Error updating bracket/survivor pools for game {instance.id}: {e}", exc_info=True)


@receiver(pre_save, sender=LeagueGame)
def cache_previous_league_game_spreads(sender, instance, raw=False, **kwargs):
    """Cache prior locked spreads so we can detect changes after save."""
    if raw or not instance.pk:
        instance._previous_locked_home_spread = None
        instance._previous_locked_away_spread = None
        return

    try:
        previous = sender.objects.only(
            "locked_home_spread",
            "locked_away_spread",
        ).get(pk=instance.pk)
        instance._previous_locked_home_spread = previous.locked_home_spread
        instance._previous_locked_away_spread = previous.locked_away_spread
    except sender.DoesNotExist:
        instance._previous_locked_home_spread = None
        instance._previous_locked_away_spread = None


@receiver(post_save, sender=LeagueGame)
def regrade_on_locked_spread_change(sender, instance, created, **kwargs):
    """
    If locked spreads change on a final game, regrade picks for that game.
    """
    if created:
        return

    prev_home = getattr(instance, "_previous_locked_home_spread", None)
    prev_away = getattr(instance, "_previous_locked_away_spread", None)
    spread_changed = (
        prev_home != instance.locked_home_spread
        or prev_away != instance.locked_away_spread
    )
    if not spread_changed:
        return

    game = instance.game
    if not game.is_final:
        return

    try:
        logger.info(
            "Locked spread changed for league_game %s (league=%s, game=%s); regrading",
            instance.id,
            instance.league_id,
            game.id,
        )
        update_member_week_for_game(game)
    except Exception as e:
        logger.error(
            "Error regrading after locked spread change for league_game %s: %s",
            instance.id,
            e,
            exc_info=True,
        )
