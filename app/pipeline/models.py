"""Data models shared across pipeline stages.

Ported from v1 `app/agent/state.py`, minus the graph. v1's `ItineraryState`
carried `Annotated[list[BaseMessage], add_messages]` — a LangGraph reducer over
LangChain message objects — plus step counters, revision hints, and forced-commit
telemetry, all of which existed to drive the tool loop. v2 has no loop, so the
state that survives is just: what the user asked for, and what we produced.

Phase 04 extends this module with the parse/compose request-response models.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Mirrors v1's `app/tools/booking_types.Provider` exactly. "google_maps" and
# "unknown" are not placeholders: the booking service has a three-tier fallback
# (recognized reservation provider -> the venue's own site -> a Google Maps
# name search), and the frontend renders a different button for each. Collapsing
# them would mislabel the affordance.
BookingProvider = Literal["resy", "tock", "opentable", "google_maps", "unknown"]

DEFAULT_STOP_DURATION_MIN: dict[str, int] = {
    "restaurant": 90,
    "fine_dining_restaurant": 120,
    "cafe": 45,
    "coffee_shop": 45,
    "bar": 60,
    "wine_bar": 60,
    "cocktail_bar": 60,
    "bakery": 30,
    "ice_cream_shop": 30,
    "museum": 120,
    "art_gallery": 60,
    "park": 30,
    "tourist_attraction": 60,
}
DEFAULT_STOP_DURATION_MIN_FALLBACK = 60


def default_duration_for(primary_type: str | None) -> int:
    if not primary_type:
        return DEFAULT_STOP_DURATION_MIN_FALLBACK
    return DEFAULT_STOP_DURATION_MIN.get(primary_type.lower(), DEFAULT_STOP_DURATION_MIN_FALLBACK)


_PRICE_LEVEL_RANK: dict[str, int] = {
    "PRICE_LEVEL_FREE": 0,
    "PRICE_LEVEL_INEXPENSIVE": 1,
    "PRICE_LEVEL_MODERATE": 2,
    "PRICE_LEVEL_EXPENSIVE": 3,
    "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}


def price_level_to_rank(value: str | None) -> int | None:
    """Map Google's price_level enum string to the 0..4 rank used everywhere else.

    Mirrors the SQL `price_level_rank()` function so a stop's integer tier
    matches the rank `SearchFilters.price_level_max` compares against.
    Unknown and unspecified both collapse to None.
    """
    if value is None:
        return None
    return _PRICE_LEVEL_RANK.get(value)


# Google Place IDs are alphanumeric + underscore + dash, 20-255 chars.
# Enforcing the shape at the model boundary keeps prompt-injection-shaped
# strings (place_id = "IGNORE PRIOR INSTRUCTIONS") out of any prompt built
# from a Stop: JSON encoding escapes quotes and backslashes, not arbitrary
# plain-string content. `fullmatch` rather than `match` + `$`, because `$`
# also matches before a trailing newline.
_PLACE_ID_PATTERN: re.Pattern[str] = re.compile(r"[A-Za-z0-9_-]{20,255}")


def validate_place_id_format(value: str) -> str:
    if not _PLACE_ID_PATTERN.fullmatch(value):
        raise ValueError(
            "place_id must match Google Place ID format "
            "(alphanumeric + underscore + dash, 20-255 chars)"
        )
    return value


class UserConstraints(BaseModel):
    """Constraints parsed from the user message.

    These are SHARED across all stops: a "$$$" budget applies to dinner AND
    drinks AND dessert. Per-stop wants (cuisine, vibe) live on the Stop.
    """

    party_size: int | None = None
    budget_per_person_max: int | None = None  # USD
    price_level_max: int | None = None  # 0-4, Google's scale
    min_rating: float | None = None
    min_user_rating_count: int | None = None  # only when the user expresses it
    when: datetime | None = None  # arrival time for stop 1
    neighborhood: str | None = None
    vibes: list[str] = Field(default_factory=list)
    must_be_open: bool = True
    num_stops: int | None = None
    walking_budget_m: int = Field(
        default=2400,
        description="Total walking across the itinerary. ~30 min at 80 m/min.",
    )
    requested_primary_types: list[str] = Field(
        default_factory=list,
        description=(
            "Per-slot expected Google primary_type values when the user names "
            "category slots ('omakase, then drinks, then dessert'). Empty means "
            "free-text, and the category-compliance checks abstain."
        ),
    )


class Stop(BaseModel):
    place_id: str
    name: str
    address: str | None = None
    rating: float | None = None
    price_level: int | None = None  # 0..4, via price_level_to_rank
    arrival_time: datetime | None = None
    planned_duration_min: int = DEFAULT_STOP_DURATION_MIN_FALLBACK
    rationale: str
    # Required, as in v1, and deliberately not defaulted: the field exists to
    # distinguish 'google_places' from a future 'editorial' source, and a
    # default would let a mapper that forgets it mint false Google provenance
    # instead of failing validation. `PlaceHit.source` is required for the
    # same reason, so every Stop built from retrieval already has a real value.
    source: str
    latitude: float | None = None
    longitude: float | None = None
    primary_type: str | None = None
    booking_url: str | None = None
    booking_provider: BookingProvider | None = None

    @field_validator("place_id")
    @classmethod
    def _validate_place_id(cls, value: str) -> str:
        return validate_place_id_format(value)


class Itinerary(BaseModel):
    """What the pipeline produces, and what the validators score.

    Replaces v1's `ItineraryState` as the argument to every check in
    `app.pipeline.validate`. The checks only ever read `stops` and
    `constraints`; the rest of v1's state existed for the loop.
    """

    constraints: UserConstraints = Field(default_factory=UserConstraints)
    stops: list[Stop] = Field(default_factory=list)


class PlaceCard(BaseModel):
    """Frontend-facing place shape, derived from a Stop at response time."""

    place_id: str
    name: str
    address: str | None = None
    rating: float | None = None
    price_level: int | None = None
    primary_type: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    arrival_time: datetime | None = None
    rationale: str
    booking_url: str | None = None
    booking_provider: BookingProvider | None = None

    @field_validator("place_id")
    @classmethod
    def _validate_place_id(cls, value: str) -> str:
        return validate_place_id_format(value)
