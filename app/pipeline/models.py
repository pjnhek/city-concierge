"""Data models shared across pipeline stages.

Ported from v1 `app/agent/state.py`, minus the graph. v1's `ItineraryState`
carried `Annotated[list[BaseMessage], add_messages]` — a LangGraph reducer over
LangChain message objects — plus step counters, revision hints, and forced-commit
telemetry, all of which existed to drive the tool loop. v2 has no loop, so the
state that survives is just: what the user asked for, and what we produced.

Phase 04 extends this module with the parse/compose request-response models.
See "phase 04 additions" below for how the phase-04 spec's model names were
reconciled with the ones phase 03 had already shipped.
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
    # Which SlotSpec this stop fills. Required and deliberately not defaulted,
    # for the same reason as `source`: `repair` substitutes a violating stop
    # from ITS slot's candidate list, so a defaulted slot would silently pull
    # the replacement from the wrong list. It is not always the stop's position
    # either — the relaxation ladder can drop a slot, after which index and
    # slot diverge.
    slot: int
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
    # Google's types[] array, copied from the candidate. Category compliance is
    # decided over this AND `primary_type`, the same pair the retrieval filter
    # matches on, so the two cannot disagree about what a family contains.
    types: list[str] = Field(default_factory=list)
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
    # The composer's user-facing prose. An output of the pipeline, not state
    # that drives another pass of it — see the guard in tests/unit/test_models.py.
    narrative: str = ""


# ---------------------------------------------------------------------------
# Phase 04 additions
#
# `04-pipeline-backend.md` was written before phase 03 landed, and its
# Interfaces section names a `Stop{slot, place_id, arrival_time, rationale}`
# and an `Itinerary{stops, narrative}` that collide with the models above.
# Reconciled as follows (decision logged in PROGRESS.md):
#
#   * The 4-field Stop in the spec is really the COMPOSER'S OUTPUT SCHEMA, not
#     a pipeline type. It is `ComposedStop` here. The composer picks a slot, a
#     place_id and a reason; the server hydrates the rest from the candidate it
#     already holds. Asking the LLM for lat/lng/rating/booking_url would invite
#     it to invent values we hold authoritatively — the same class of mistake
#     as letting it invent a place_id.
#   * The hydrated `Stop` above keeps its 14 fields and gains `slot`.
#     `Itinerary` keeps `constraints` and gains `narrative`.
#   * The spec's `PlanSpec{neighborhood, num_stops, walking_budget_min, ...}`
#     would duplicate four fields that already live on `UserConstraints`, which
#     is what every check in validate.py reads. `PlanSpec` therefore HOLDS a
#     `UserConstraints` rather than restating it. Walking budget stays in
#     METERS (`UserConstraints.walking_budget_m`) rather than the spec's
#     minutes, so there is one unit in the system; the parse prompt converts at
#     the boundary.
# ---------------------------------------------------------------------------


class SlotSpec(BaseModel):
    """One position in the itinerary, as parsed from the user's message."""

    index: int = Field(ge=0, description="0-based position in the itinerary.")
    category: str = Field(
        description="Google primary_type or a family name: restaurant, bar, cafe, dessert, ..."
    )
    query_text: str = Field(description="What to embed, e.g. 'omakase sushi dinner'.")
    price_max: int | None = Field(
        default=None,
        ge=0,
        le=4,
        description="Max price on the 0..4 price_level_rank scale. None means unconstrained.",
    )
    keep_place_id: str | None = Field(
        default=None,
        description=(
            "Refinement turns: pin this slot to a place the user already has "
            "and did not ask to change. None means the slot is open."
        ),
    )
    dietary: list[str] = Field(
        default_factory=list,
        description=(
            "Explicit dietary requirements (vegan, halal, gluten-free). The "
            "relaxation ladder NEVER relaxes these — an approximate answer "
            "here is not a weaker match, it is an actively wrong one."
        ),
    )

    @field_validator("keep_place_id")
    @classmethod
    def _validate_keep_place_id(cls, value: str | None) -> str | None:
        # Reaches both a prompt and a candidate lookup: same surface as
        # Stop.place_id, so the same format gate applies.
        return None if value is None else validate_place_id_format(value)


class PlanSpec(BaseModel):
    """LLM call #1's output: what the user asked for, structurally."""

    start_time: datetime = Field(
        description=(
            "Absolute arrival time for slot 0. Resolved server-side from the "
            "injected 'now' so the model never has to guess a date."
        )
    )
    constraints: UserConstraints
    slots: list[SlotSpec] = Field(default_factory=list)


class Candidate(BaseModel):
    """One retrieved place, projected for the composer and for validation.

    Distinct from `retrieve.PlaceHit`, which is the raw database row:
    `price_level` here is the 0..4 rank rather than Google's enum string, and
    `open_at_target` / `walk_min_from_prev` are computed per slot. Carries
    every field `Stop` needs, so hydration copies rather than invents.
    """

    place_id: str
    name: str
    primary_type: str | None = None
    types: list[str] = Field(default_factory=list)
    address: str | None = None
    rating: float | None = None
    price_level: int | None = None  # 0..4 rank, via price_level_to_rank
    lat: float | None = None
    lng: float | None = None
    # Required for the same reason as Stop.source: a default here would be
    # laundered straight through hydration into a Stop.
    source: str
    open_at_target: bool = Field(
        description="Precomputed via place_is_open at this slot's estimated arrival."
    )
    walk_min_from_prev: float | None = Field(
        default=None,
        description="Haversine estimate. Real routing happens in retime.",
    )
    summary: str | None = None

    @field_validator("place_id")
    @classmethod
    def _validate_place_id(cls, value: str) -> str:
        return validate_place_id_format(value)


class Violation(BaseModel):
    check: str
    slot: int | None = Field(
        default=None,
        description="None for itinerary-wide checks (stop count, walking budget).",
    )
    detail: str


# The ladder's four rungs, in order. A Literal rather than a bare str so a
# typo'd step — or a step someone invents for a constraint that must never be
# relaxed (dietary, opening hours) — fails validation instead of reaching a user.
RelaxationStep = Literal["radius", "specificity", "price", "slot_dropped"]


class Relaxation(BaseModel):
    slot: int
    step: RelaxationStep
    detail: str = Field(description="User-facing, e.g. 'widened beyond the Mission to ~1.2km'.")


class RetrievalResult(BaseModel):
    candidates: dict[int, list[Candidate]] = Field(default_factory=dict)
    relaxations: list[Relaxation] = Field(
        default_factory=list, description="Empty on a clean retrieval."
    )
    unfilled_slots: list[int] = Field(
        default_factory=list, description="Slots with no viable candidate even fully relaxed."
    )


class ComposedStop(BaseModel):
    """What the composer is allowed to emit per stop. Deliberately minimal."""

    slot: int
    place_id: str
    rationale: str

    @field_validator("place_id")
    @classmethod
    def _validate_place_id(cls, value: str) -> str:
        return validate_place_id_format(value)


class ComposedItinerary(BaseModel):
    """LLM call #2's output schema."""

    stops: list[ComposedStop] = Field(default_factory=list)
    narrative: str = ""


class PlaceCard(BaseModel):
    """Frontend-facing place shape, derived from a Stop at response time."""

    # Which SlotSpec this stop fills, carried through from `Stop.slot`. Added
    # in phase 06 because `done.relaxations` keys on slot and this was the only
    # shape the client receives, so the structured half of the honesty story
    # (added in phase 05 precisely so nobody has to parse English) could not be
    # joined to the stop it describes. Position is NOT a substitute: the ladder
    # can drop a slot, after which index and slot diverge -- which is the case
    # where knowing the slot matters most.
    slot: int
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
