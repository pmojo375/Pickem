"""
Sport provider registry and lookup helpers.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Type, Union

from cfb.models import Sport

from .base import BaseSportProvider
from .cbbd import CBBDProvider
from .cfbd import CFBDProvider

_PROVIDER_CLASSES_BY_KEY: Dict[str, Type[BaseSportProvider]] = {
    "cfbd": CFBDProvider,
    "cbbd": CBBDProvider,
}

_PROVIDER_CLASSES_BY_SPORT: Dict[str, Type[BaseSportProvider]] = {
    "cfb": CFBDProvider,
    "cbb": CBBDProvider,
}


def register_sport_provider(provider_cls: Type[BaseSportProvider]) -> None:
    """Register a custom sport provider class at runtime."""
    if provider_cls.provider_key:
        _PROVIDER_CLASSES_BY_KEY[provider_cls.provider_key] = provider_cls
    if provider_cls.sport_slug:
        _PROVIDER_CLASSES_BY_SPORT[provider_cls.sport_slug] = provider_cls


def get_sport_provider(sport: Union[Sport, str]) -> BaseSportProvider:
    """Resolve the BaseSportProvider instance for a Sport model or slug."""
    if isinstance(sport, Sport):
        cls = (
            _PROVIDER_CLASSES_BY_KEY.get(sport.data_provider)
            or _PROVIDER_CLASSES_BY_SPORT.get(sport.slug)
        )
        if cls:
            return cls()
        raise ValueError(f"No sport provider registered for sport '{sport.slug}' (provider='{sport.data_provider}')")

    slug = str(sport).strip().lower()
    cls = _PROVIDER_CLASSES_BY_SPORT.get(slug) or _PROVIDER_CLASSES_BY_KEY.get(slug)
    if cls:
        return cls()
    raise ValueError(f"No sport provider registered for '{sport}'")


def list_registered_sports() -> List[str]:
    return sorted(_PROVIDER_CLASSES_BY_SPORT.keys())


def is_sport_provider_configured(sport: Union[Sport, str]) -> bool:
    try:
        return get_sport_provider(sport).is_configured()
    except ValueError:
        return False
