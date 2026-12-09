"""
Public API views for game data.
These endpoints are designed for frontend polling and don't require authentication.
"""
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Any

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import cache_page
from django.views.decorators.http import require_GET

from .models import Game, Season, GameSpread, LeagueGame

logger = logging.getLogger(__name__)


def _serialize_team(team) -> Dict[str, Any]:
    """Serialize a Team instance to dictionary."""
    return {
        'id': team.id,
        'name': team.name,
        'abbreviation': team.abbreviation or team.name[:4].upper(),
        'nickname': team.nickname,
        'logo_url': team.logo_url,
        'conference': team.conference,
        'primary_color': team.primary_color,
        'record': f"{team.record_wins}-{team.record_losses}",
        'ats_record': (
            f"{team.ats_wins}-{team.ats_losses}-{team.ats_pushes}"
            if team.ats_pushes
            else f"{team.ats_wins}-{team.ats_losses}"
        ),
    }


def _serialize_game(game: Game, include_cached_data: bool = True) -> Dict[str, Any]:
    """
    Serialize a Game instance to dictionary.
    """
    sport = game.season.sport if game.season_id and game.season.sport_id else None
    data = {
        'id': game.id,
        'external_id': game.external_id,
        'provider_id': game.provider_id,
        'sport': {
            'slug': sport.slug,
            'name': sport.name,
            'short_name': sport.short_name,
            'game_period_unit': sport.game_period_unit,
            'is_football': sport.is_football,
        } if sport else None,
        'home_team': _serialize_team(game.home_team),
        'away_team': _serialize_team(game.away_team),
        'home_seed': game.home_seed,
        'away_seed': game.away_seed,
        'tournament': game.tournament or '',
        'tournament_round': game.tournament_round or '',
        'tournament_region': game.tournament_region or '',
        'kickoff': game.kickoff.isoformat(),
        'start_time': game.kickoff.isoformat(),
        'home_score': game.home_score,
        'away_score': game.away_score,
        'quarter': game.quarter,
        'period_label': game.display_period,
        'clock': game.clock,
        'possession': game.possession or '',
        'down_distance_text': game.down_distance_text or '',
        'ball_on': game.ball_on or '',
        'sport_data': game.sport_data or {},
        'is_final': game.is_final,
        'spread': {
            'home': float(game.current_home_spread) if game.current_home_spread else None,
            'away': float(game.current_away_spread) if game.current_away_spread else None,
        },
    }

    if include_cached_data and game.external_id:
        cache_key = f"{settings.REDIS_KEY_GAME_PREFIX}{game.external_id}"
        cached_data = cache.get(cache_key)
        if cached_data:
            data['status_state'] = cached_data.get('status_state')
            data['status_detail'] = cached_data.get('status_detail')
            data['broadcast_network'] = cached_data.get('broadcast_network')

    return data


@require_GET
@cache_page(5)  # Short cache so live clocks aren't stuck behind CDN/page cache
def games_list(request):
    """
    Public API endpoint to list games with optional filtering.

    Query parameters:
        - sport: Filter by sport slug (e.g. cfb, cbb)
        - date: Filter by date (YYYY-MM-DD format)
        - live: Filter for live games only (true/false)
        - season: Filter by season year (defaults to active seasons)
        - tournament: Filter by tournament code (e.g. NCAA)
        - team: Filter by team ID
        - ids: Comma-separated game IDs to return
        - limit: Maximum number of results (default: 100, max: 500)
    """
    try:
        sport_slug = (request.GET.get('sport') or '').strip().lower()
        date_str = request.GET.get('date')
        live_only = request.GET.get('live', '').lower() == 'true'
        season_year = request.GET.get('season')
        tournament = (request.GET.get('tournament') or '').strip()
        team_id = request.GET.get('team')
        game_ids = request.GET.get('ids')
        limit = min(int(request.GET.get('limit', 100)), 500)

        games = Game.objects.select_related(
            'home_team',
            'away_team',
            'season__sport',
        ).order_by('kickoff')

        if game_ids:
            # Explicit ID requests bypass season filter so any rendered sport/pool works
            try:
                requested_ids = {
                    int(game_id) for game_id in game_ids.split(',') if game_id
                }
                if not requested_ids or len(requested_ids) > 500:
                    raise ValueError
                games = games.filter(id__in=requested_ids)
            except ValueError:
                return JsonResponse({
                    'error': 'Invalid game IDs. Provide up to 500 comma-separated integers'
                }, status=400)
        else:
            if season_year:
                try:
                    year_int = int(season_year)
                except ValueError:
                    return JsonResponse({'error': f'Season {season_year} not found'}, status=404)
                seasons_qs = Season.objects.filter(year=year_int)
                if sport_slug:
                    seasons_qs = seasons_qs.filter(sport__slug=sport_slug)
                if not seasons_qs.exists():
                    return JsonResponse({'error': f'Season {season_year} not found'}, status=404)
                games = games.filter(season__in=seasons_qs)
            else:
                active_seasons = Season.objects.filter(is_active=True)
                if sport_slug:
                    active_seasons = active_seasons.filter(sport__slug=sport_slug)
                if active_seasons.exists():
                    games = games.filter(season__in=active_seasons)

        if sport_slug:
            games = games.filter(season__sport__slug=sport_slug)

        if tournament:
            games = games.filter(tournament__iexact=tournament)

        if date_str:
            try:
                target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
                start_of_day = timezone.make_aware(
                    datetime.combine(target_date, datetime.min.time())
                )
                end_of_day = start_of_day + timedelta(days=1)
                games = games.filter(kickoff__gte=start_of_day, kickoff__lt=end_of_day)
            except ValueError:
                return JsonResponse({
                    'error': 'Invalid date format. Use YYYY-MM-DD'
                }, status=400)

        if live_only:
            now = timezone.now()
            games = games.filter(
                kickoff__lte=now,
                is_final=False
            ).exclude(
                home_score__isnull=True,
                away_score__isnull=True
            )

        if team_id:
            try:
                from django.db.models import Q
                team_id_int = int(team_id)
                games = games.filter(
                    Q(home_team_id=team_id_int) | Q(away_team_id=team_id_int)
                )
            except ValueError:
                return JsonResponse({
                    'error': 'Invalid team ID'
                }, status=400)

        games = games[:limit]
        game_list = [_serialize_game(game) for game in games]
        live_state = cache.get(settings.REDIS_KEY_LIVE_STATE) or {}

        return JsonResponse({
            'games': game_list,
            'count': len(game_list),
            'metadata': {
                'has_live_games': live_state.get('has_live_games', False),
                'live_game_count': live_state.get('live_game_count', 0),
                'last_update': live_state.get('last_check'),
            }
        })

    except Exception as e:
        logger.error(f"Error in games_list API: {e}", exc_info=True)
        return JsonResponse({
            'error': 'Internal server error'
        }, status=500)


@require_GET
@cache_page(60)
def game_detail(request, game_id):
    """Get detailed information about a specific game."""
    try:
        game = Game.objects.select_related(
            'home_team',
            'away_team',
            'season__sport',
        ).get(id=game_id)

        game_data = _serialize_game(game, include_cached_data=True)
        game_data['season'] = {
            'year': game.season.year,
            'name': game.season.name,
            'sport': game.season.sport.slug,
        }

        return JsonResponse({'game': game_data})

    except Game.DoesNotExist:
        return JsonResponse({'error': 'Game not found'}, status=404)
    except Exception as e:
        logger.error(f"Error in game_detail API: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@require_GET
def live_games(request):
    """Get all currently live games across active sports (or filtered by ?sport=)."""
    try:
        now = timezone.now()
        sport_slug = (request.GET.get('sport') or '').strip().lower()

        active_seasons = Season.objects.filter(is_active=True)
        if sport_slug:
            active_seasons = active_seasons.filter(sport__slug=sport_slug)
        if not active_seasons.exists():
            return JsonResponse({
                'games': [],
                'count': 0,
                'message': 'No active season'
            })

        live_games_qs = Game.objects.select_related(
            'home_team',
            'away_team',
            'season__sport',
        ).filter(
            season__in=active_seasons,
            kickoff__lte=now,
            is_final=False
        ).exclude(
            home_score__isnull=True,
            away_score__isnull=True
        ).order_by('kickoff')

        game_list = [_serialize_game(game) for game in live_games_qs]

        return JsonResponse({
            'games': game_list,
            'count': len(game_list),
            'timestamp': timezone.now().isoformat(),
        })

    except Exception as e:
        logger.error(f"Error in live_games API: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@require_GET
@cache_page(60)
def upcoming_games(request):
    """Get upcoming games (not yet started) across active sports or ?sport=."""
    try:
        days = min(int(request.GET.get('days', 7)), 30)
        sport_slug = (request.GET.get('sport') or '').strip().lower()
        now = timezone.now()
        end_date = now + timedelta(days=days)

        active_seasons = Season.objects.filter(is_active=True)
        if sport_slug:
            active_seasons = active_seasons.filter(sport__slug=sport_slug)
        if not active_seasons.exists():
            return JsonResponse({
                'games': [],
                'count': 0,
                'message': 'No active season'
            })

        upcoming_games_qs = Game.objects.select_related(
            'home_team',
            'away_team',
            'season__sport',
        ).filter(
            season__in=active_seasons,
            kickoff__gte=now,
            kickoff__lte=end_date
        ).order_by('kickoff')[:100]

        game_list = [_serialize_game(game) for game in upcoming_games_qs]

        return JsonResponse({
            'games': game_list,
            'count': len(game_list),
            'date_range': {
                'start': now.isoformat(),
                'end': end_date.isoformat(),
            }
        })

    except Exception as e:
        logger.error(f"Error in upcoming_games API: {e}", exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@require_GET
@cache_page(120)
def system_status(request):
    """Get system status including polling info and active seasons across all sports."""
    try:
        live_state = cache.get(settings.REDIS_KEY_LIVE_STATE) or {}
        last_poll_timestamp = cache.get(settings.REDIS_KEY_LAST_POLL)
        last_poll = None
        if last_poll_timestamp:
            last_poll = datetime.fromtimestamp(last_poll_timestamp).isoformat()

        active_seasons_qs = Season.objects.select_related('sport').filter(is_active=True)
        active_seasons_info = [
            {
                'sport': s.sport.slug,
                'sport_name': s.sport.name,
                'year': s.year,
                'name': s.name,
                'total_games': Game.objects.filter(season=s).count(),
            }
            for s in active_seasons_qs
        ]
        season_info = active_seasons_info[0] if active_seasons_info else None

        return JsonResponse({
            'status': 'ok',
            'timestamp': timezone.now().isoformat(),
            'live_state': live_state,
            'last_poll': last_poll,
            'active_season': season_info,
            'active_seasons': active_seasons_info,
            'polling_optimized': True
        })

    except Exception as e:
        logger.error(f"Error in system_status API: {e}", exc_info=True)
        return JsonResponse({'status': 'error', 'error': str(e)}, status=500)


@require_GET
@cache_page(60)  # Cache for 1 minute
def game_spread_history(request, game_id):
    """
    Get historical spread data for a specific game.
    
    Args:
        game_id: Database ID of the game
    
    Query parameters:
        - league_id: League ID to get locked spread info (optional)
    
    Example:
        /api/games/123/spread-history?league_id=456
    """
    try:
        # Get the game
        game = Game.objects.select_related('home_team', 'away_team').get(id=game_id)
        
        # Get locked spread info if pool_id or league_id is provided
        locked_spread = None
        pool_id = request.GET.get('pool_id')
        league_id = request.GET.get('league_id')
        if pool_id or league_id:
            lg_filters = {'game': game, 'is_active': True}
            if pool_id:
                lg_filters['pool_id'] = pool_id
            else:
                lg_filters['league_id'] = league_id
            league_game = LeagueGame.objects.filter(**lg_filters).first()
            if league_game and league_game.locked_home_spread is not None:
                locked_spread = {
                    'home_spread': float(league_game.locked_home_spread),
                    'away_spread': float(league_game.locked_away_spread),
                    'locked_at': league_game.spread_locked_at.isoformat() if league_game.spread_locked_at else None
                }
        
        # Get historical spreads from GameSpread model
        spreads = GameSpread.objects.filter(game=game).order_by('timestamp')
        
        # Debug logging
        logger.debug(
            "Game %s: %s GameSpread records; current=%s opening=%s",
            game_id,
            spreads.count(),
            game.current_home_spread,
            game.opening_home_spread,
        )
        
        # Serialize spread data
        spread_data = []
        for spread in spreads:
            spread_data.append({
                'timestamp': spread.timestamp.isoformat(),
                'home_spread': float(spread.home_spread),
                'away_spread': float(spread.away_spread),
                'source': spread.source
            })
        
        # If no historical data exists but we have current/opening spreads, create a simple chart
        if not spread_data and (game.current_home_spread is not None or game.opening_home_spread is not None):
            from datetime import datetime, timedelta
            from django.utils import timezone
            
            # Create a simple 2-point chart: opening spread and current spread
            now = timezone.now()
            opening_spread = game.opening_home_spread
            current_spread = game.current_home_spread
            
            if opening_spread is not None:
                # Opening spread point (3 days ago)
                opening_time = now - timedelta(days=3)
                spread_data.append({
                    'timestamp': opening_time.isoformat(),
                    'home_spread': float(opening_spread),
                    'away_spread': float(-opening_spread),
                    'source': 'Opening Spread'
                })
            
            if current_spread is not None:
                # Current spread point (now)
                spread_data.append({
                    'timestamp': now.isoformat(),
                    'home_spread': float(current_spread),
                    'away_spread': float(-current_spread),
                    'source': 'Current Spread'
                })
            
            # If we only have one data point, add some intermediate points for better visualization
            if len(spread_data) == 1:
                base_spread = spread_data[0]['home_spread']
                for i in range(1, 4):  # Add 3 intermediate points
                    days_ago = 2 - i
                    timestamp = now - timedelta(days=days_ago)
                    # Add small random variation
                    import random
                    variation = random.uniform(-0.5, 0.5)
                    sample_spread = base_spread + variation
                    
                    spread_data.append({
                        'timestamp': timestamp.isoformat(),
                        'home_spread': sample_spread,
                        'away_spread': -sample_spread,
                        'source': 'Estimated'
                    })
            
            # Sort by timestamp
            spread_data.sort(key=lambda x: x['timestamp'])
        
        # Get game info
        game_info = {
            'id': game.id,
            'home_team': {
                'id': game.home_team.id,
                'name': game.home_team.name,
                'abbreviation': game.home_team.abbreviation or game.home_team.name[:4].upper()
            },
            'away_team': {
                'id': game.away_team.id,
                'name': game.away_team.name,
                'abbreviation': game.away_team.abbreviation or game.away_team.name[:4].upper()
            },
            'kickoff': game.kickoff.isoformat(),
            'current_spread': {
                'home': float(game.current_home_spread) if game.current_home_spread else None,
                'away': float(game.current_away_spread) if game.current_away_spread else None
            },
            'opening_spread': {
                'home': float(game.opening_home_spread) if game.opening_home_spread else None,
                'away': float(game.opening_away_spread) if game.opening_away_spread else None
            }
        }
        
        response_data = {
            'game': game_info,
            'spread_history': spread_data,
            'locked_spread': locked_spread,
            'count': len(spread_data),
            'debug': {
                'game_id': game_id,
                'has_current_spread': game.current_home_spread is not None,
                'has_opening_spread': game.opening_home_spread is not None,
                'game_spread_count': spreads.count(),
                'league_id_provided': league_id is not None,
                'has_locked_spread': locked_spread is not None,
                'locked_spread_details': locked_spread,
                'spread_data_sample': spread_data[:3] if spread_data else []
            }
        }
        
        return JsonResponse(response_data)
        
    except Game.DoesNotExist:
        return JsonResponse({
            'error': 'Game not found'
        }, status=404)
    except Exception as e:
        logger.error(f"Error in game_spread_history API: {e}", exc_info=True)
        return JsonResponse({
            'error': 'Internal server error'
        }, status=500)
