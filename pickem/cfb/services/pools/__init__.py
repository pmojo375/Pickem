"""
Pool type registry for multi-pool support (Pick'em, Bracket Challenge, Survivor).

Pick'em is active today; Bracket Challenge and Survivor are registered so the
data model, UI, and engine dispatch are ready when those pool games are built.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

from cfb.models import Pool


@dataclass(frozen=True)
class PoolTypeSpec:
    slug: str
    name: str
    description: str
    icon: str
    supported_sports: Tuple[str, ...]  # empty tuple = all sports
    uses_spreads: bool = False
    uses_periods: bool = True
    is_implemented: bool = False


POOL_TYPE_REGISTRY: Dict[str, PoolTypeSpec] = {
    Pool.POOL_TYPE_PICKEM: PoolTypeSpec(
        slug=Pool.POOL_TYPE_PICKEM,
        name="Pick'em",
        description="Pick winners (straight-up or against the spread) each period.",
        icon="fa-hand-pointer",
        supported_sports=(),
        uses_spreads=True,
        uses_periods=True,
        is_implemented=True,
    ),
    Pool.POOL_TYPE_BRACKET: PoolTypeSpec(
        slug=Pool.POOL_TYPE_BRACKET,
        name="Bracket Challenge",
        description="Fill out a 64-team March Madness bracket with points per round, upset bonuses, optional ATS, and tiebreaker.",
        icon="fa-sitemap",
        supported_sports=("cbb",),
        uses_spreads=True,
        uses_periods=True,
        is_implemented=True,
    ),
    Pool.POOL_TYPE_SURVIVOR: PoolTypeSpec(
        slug=Pool.POOL_TYPE_SURVIVOR,
        name="Survivor",
        description="Pick team(s) per tournament day, week, or multi-day window without repeating teams (includes March Madness Elite 8 2-team combo).",
        icon="fa-shield-halved",
        supported_sports=(),
        uses_spreads=True,
        uses_periods=True,
        is_implemented=True,
    ),
}


def get_pool_type_spec(pool_type: str) -> PoolTypeSpec:
    return POOL_TYPE_REGISTRY.get(pool_type, POOL_TYPE_REGISTRY[Pool.POOL_TYPE_PICKEM])


def list_pool_types(sport_slug: str | None = None, *, include_unimplemented: bool = True) -> List[PoolTypeSpec]:
    specs = []
    for spec in POOL_TYPE_REGISTRY.values():
        if not include_unimplemented and not spec.is_implemented:
            continue
        if sport_slug and spec.supported_sports and sport_slug not in spec.supported_sports:
            continue
        specs.append(spec)
    return specs
