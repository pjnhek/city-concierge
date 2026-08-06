"""LLM call #1: turn a free-text request into a PlanSpec.

Two things the model is deliberately NOT allowed to produce, because both are
failure modes v1 shipped:

  * A DATE. v1 let the model write absolute datetimes and it hallucinated them
    (PR #93) -- confidently booking a Tuesday that was three weeks away. Here
    the model may only emit a `TimeHint`: an offset in days from today plus a
    wall-clock time. It cannot name a date, so it cannot get one wrong, and
    the server resolves the hint against an injected `now`.
  * A `place_id`. On a refinement turn the model marks a slot `keep_existing`
    and the SERVER copies the id across from the prior itinerary. Asking the
    model to echo an id back is asking it to typo one, and a typo'd id is
    indistinguishable from a fabricated one.

The schema below is the LLM-facing shape. `PlanSpec` is the pipeline's shape.
They are separate on purpose: the mapping between them is where the server
asserts control over exactly these two things.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.llm import get_llm
from app.pipeline.models import Itinerary, PlanSpec, SlotSpec, UserConstraints
from app.prompts import PARSE_SYSTEM_PROMPT, render_parse_user_prompt

_log = logging.getLogger(__name__)

CITY_TZ = ZoneInfo("America/Los_Angeles")

# How far ahead a request may be planned. Anything further is far likelier to
# be a misparse than a real intention, and it silently produces an itinerary
# against opening hours nobody can predict.
MAX_DAY_OFFSET = 14

# When the user names no time, start a little ahead of now rather than exactly
# at it, so the first stop is somewhere they can actually still get to.
DEFAULT_START_DELAY_MIN = 30

SlotCategory = Literal["restaurant", "bar", "cafe", "dessert", "attraction", "other"]


class TimeHint(BaseModel):
    """A time the model cannot get wrong by naming the wrong date."""

    day_offset: int = Field(
        ge=0,
        le=MAX_DAY_OFFSET,
        description="0 = today, 1 = tomorrow. Never a calendar date.",
    )
    hour: int = Field(ge=0, le=23, description="24-hour local clock.")
    minute: int = Field(ge=0, le=59)


class ParsedSlot(BaseModel):
    category: SlotCategory = Field(
        description="The kind of place. Use 'other' if none of the rest fit."
    )
    query_text: str = Field(
        description="Short search phrase for this stop, e.g. 'omakase sushi dinner'."
    )
    price_max: int | None = Field(
        default=None, description="0-4 (0 free, 4 very expensive), or null if unstated."
    )
    dietary: list[str] = Field(
        default_factory=list,
        description="Explicit dietary requirements only, e.g. ['vegan']. Not cuisines.",
    )
    keep_existing: bool = Field(
        default=False,
        description=(
            "Refinement turns only: true when this slot should stay exactly as it is "
            "in the current itinerary because the user did not ask to change it."
        ),
    )


class ParsedRequest(BaseModel):
    """Exactly what the model is asked for. No dates, no place_ids."""

    neighborhood: str | None = Field(
        default=None, description="Named neighborhood, or null if unstated."
    )
    party_size: int | None = None
    price_level_max: int | None = Field(
        default=None, description="Whole-trip budget on the 0-4 scale, or null."
    )
    min_rating: float | None = Field(default=None, description="0-5, or null if unstated.")
    walking_budget_min: int | None = Field(
        default=None, description="Total minutes the user is willing to walk, or null."
    )
    start_time: TimeHint | None = None
    slots: list[ParsedSlot] = Field(default_factory=list)


def resolve_start_time(
    hint: TimeHint | None, now: datetime, prior_start: datetime | None = None
) -> datetime:
    """Turn a hint into an absolute local datetime.

    A bare wall-clock time earlier in the day than `now` means tomorrow: at
    22:00 on Friday, "let's get brunch at 11" is Saturday. Only applied when
    the model gave no explicit day offset, so it can never override an intent
    the user actually stated.

    `prior_start` is the time the user's EXISTING plan starts, and it is used
    only when a refinement turn mentions no time at all. Without it, "keep the
    dinner spot but find somewhere quieter for drinks" fell through to
    `now + 30 minutes` and silently relocated the whole evening: a Thursday
    19:00 dinner became a Wednesday 13:00 one, the bar slot then found a cafe
    because bars are shut at 14:30, and the only trace was a caveat saying the
    kept restaurant "may not be open at the time this itinerary now starts".
    Found by the phase-05 e2e evals, where both refinement turns failed
    `temporal_coherence` on every run.

    A stated time still wins, so "actually, let's go tonight instead" works.
    And a prior start that has already passed is NOT inherited -- re-planning
    an evening into the past is worse than moving it.
    """
    local_now = now.astimezone(CITY_TZ)
    if hint is None:
        if prior_start is not None:
            # `prior_start` comes out of the client's `conversation_state`,
            # which is round-tripped verbatim and therefore NOT trusted to be
            # timezone-aware. `Stop.arrival_time` has no tz validator, so a
            # client that serialises "2026-08-12T19:00:00" without an offset
            # gets it back as a naive datetime, and comparing that with an
            # aware `now` raises TypeError -- a 500 on a refinement turn.
            # Found by a cross-AI review and reproduced. Attached to SF rather
            # than rejected, the same call `SearchFilters._ensure_tz_aware`
            # makes: the app is one city, so a naive local time is unambiguous.
            if prior_start.tzinfo is None:
                prior_start = prior_start.replace(tzinfo=CITY_TZ)
            if prior_start > now:
                return prior_start.astimezone(CITY_TZ)
        return local_now + timedelta(minutes=DEFAULT_START_DELAY_MIN)

    start = local_now.replace(
        hour=hint.hour, minute=hint.minute, second=0, microsecond=0
    ) + timedelta(days=hint.day_offset)
    if hint.day_offset == 0 and start < local_now:
        start += timedelta(days=1)
    # Snap a nonexistent wall time onto a real instant. On the spring-forward
    # Sunday, 02:30 does not exist in San Francisco, and `replace` will happily
    # build it: Postgres then reads the instant as 03:30 PDT while the booking
    # link is formatted "02:30", so the hours check and the reservation
    # disagree. The round trip through UTC resolves it to the instant the
    # offset actually implies. Found by a cross-AI review.
    return start.astimezone(timezone.utc).astimezone(CITY_TZ)


# Dietary requirements we scan for ourselves rather than trusting the model to
# label. Each entry is matched with punctuation treated as a space, so
# "gluten free" and "gluten-free" are the same requirement.
DIETARY_TERMS: tuple[str, ...] = (
    "vegan",
    "vegetarian",
    "plant based",
    "halal",
    "kosher",
    "gluten free",
    "dairy free",
    "nut free",
)

# Slot categories where a dietary requirement is meaningful and where the
# schema has something to filter on. Applying "vegan" to a bar slot would
# bind `serves_vegetarian` on cocktail bars and throw away most of the city
# for no benefit, so the backstop stays out of those.
_DIETARY_CATEGORIES: frozenset[str] = frozenset({"restaurant", "cafe", "dessert"})


def detect_dietary(message: str) -> list[str]:
    """Find dietary requirements in the raw message, without asking the model.

    The parse prompt asks for these, and on a live run against gpt-4o-mini it
    did not supply them: "a vegan dessert place in Bayview open at 3am" came
    back with `dietary=[]`, so no vegetarian filter bound and the pipeline
    offered a pizza and shawarma shop. Dietary is the one constraint the
    ladder may never relax, which makes "the model usually remembers" the
    wrong standard for it. This is the same principle as the composer's
    place_ids: state it in the prompt, enforce it in code.

    Deliberately high-precision. It matches whole words only, so "veganuary"
    or a venue called "The Kosher Deli" in prose will not trip it, and it
    never infers a requirement from a cuisine.
    """
    haystack = " " + re.sub(r"[^a-z0-9]+", " ", message.lower()).strip() + " "
    found: list[str] = []
    for term in DIETARY_TERMS:
        # EVERY occurrence, not just the first. "not vegan, but my partner is
        # vegan" states the requirement twice and negates it once; stopping at
        # the first hit dropped the constraint entirely, and dropping a dietary
        # constraint is the one failure this whole function exists to prevent.
        # A term counts if it appears un-negated ANYWHERE.
        needle = f" {term} "
        position = haystack.find(needle)
        while position != -1:
            # "non-vegetarian" normalises to "non vegetarian", which contains
            # the word "vegetarian" and used to register as a REQUIREMENT for
            # it -- binding serves_vegetarian and caveating about a constraint
            # that is the opposite of what was asked. Found by a cross-AI
            # review. Only the immediately preceding word counts: widening the
            # window trades a false positive (an over-narrow search, which the
            # caveats surface) for a false negative (a dietary filter that
            # silently never binds), and that is the wrong trade.
            preceding = haystack[:position].split()
            if not preceding or preceding[-1] not in _DIETARY_NEGATIONS:
                found.append(term)
                break
            _log.info("ignoring negated dietary term %r in request", term)
            # +1, not +len(needle): consecutive occurrences share the space
            # between them.
            position = haystack.find(needle, position + 1)
    return found


_DIETARY_NEGATIONS: frozenset[str] = frozenset({"non", "not", "no", "anti", "without"})


def _walking_budget_m(minutes: int | None) -> int | None:
    if minutes is None:
        return None
    return int(minutes * 80)  # WALKING_SPEED_M_PER_MIN, ~3 mph


# Google's documented price levels, as approximate per-person dollar ceilings.
# Only used to rescue a dollar figure that arrived in a rank field; a request
# that states its budget in dollars is answered on the rank this maps to.
_USD_CEILING_TO_RANK: tuple[tuple[int, int], ...] = ((10, 1), (25, 2), (50, 3))


def price_rank_from_usd(usd: int) -> int:
    """Map a per-person dollar budget onto the 0..4 price_level_rank scale."""
    for ceiling, rank in _USD_CEILING_TO_RANK:
        if usd <= ceiling:
            return rank
    return 4


def coerce_price_rank(value: int | None) -> int | None:
    """Accept what the model actually sends, not what it was asked to send.

    `price_max` is documented to the model as a 0-4 rank, and OpenAI's
    structured outputs do NOT enforce `minimum`/`maximum` -- the strict schema
    subset ignores them. So "under $15 a head" came back as `price_max=15`,
    which `SlotSpec` correctly rejected and which crashed the whole request
    with a 500. Found by the live smoke test on its first over-constrained
    query; no faked-model test could have found it, because a fake sends what
    the schema says.

    A number above the scale is read as the dollar figure it plainly is and
    converted. It is NOT clamped: clamping 15 to 4 would turn "cheap" into
    "very expensive" and answer the opposite of the question. A negative is
    treated as unstated.
    """
    if value is None:
        return None
    if 0 <= value <= 4:
        return value
    if value > 4:
        rank = price_rank_from_usd(value)
        _log.info("price %s is out of the 0-4 rank scale; read as USD -> rank %s", value, rank)
        return rank
    _log.warning("ignoring nonsensical price value %s", value)
    return None


def _merge_dietary(from_model: list[str], detected: list[str]) -> list[str]:
    """Union of both sources, de-duplicated on the normalised concept.

    "gluten-free" from the model and "gluten free" from the scanner are one
    requirement, not two; keeping both would put a redundant phrase into the
    query text and the caveats.
    """
    merged: dict[str, str] = {}
    for term in [*from_model, *detected]:
        key = re.sub(r"[^a-z0-9]+", " ", term.lower()).strip()
        merged.setdefault(key, term)
    return list(merged.values())


def to_plan_spec(
    parsed: ParsedRequest,
    prior: Itinerary | None,
    now: datetime,
    message: str = "",
) -> PlanSpec:
    """Map the model's answer onto the pipeline's contract.

    This is where the server takes back control: it resolves the date itself,
    fills every `keep_place_id` from the PRIOR itinerary rather than from
    anything the model said, coerces an out-of-scale price, and adds any
    dietary requirement the model failed to label.
    """
    prior_by_slot = {stop.slot: stop for stop in (prior.stops if prior else [])}
    detected_dietary = detect_dietary(message)
    trip_price_max = coerce_price_rank(parsed.price_level_max)

    slots: list[SlotSpec] = []
    for index, parsed_slot in enumerate(parsed.slots):
        keep_place_id: str | None = None
        if parsed_slot.keep_existing:
            existing = prior_by_slot.get(index)
            # A slot the model wants to keep but that has no prior stop is
            # simply an open slot. Treating it as an error would fail a whole
            # request over a model being optimistic about a first turn.
            keep_place_id = existing.place_id if existing else None
        slots.append(
            SlotSpec(
                index=index,
                category=parsed_slot.category,
                query_text=parsed_slot.query_text,
                price_max=(
                    coerce_price_rank(parsed_slot.price_max)
                    if parsed_slot.price_max is not None
                    else trip_price_max
                ),
                # Union, never replacement: the model may catch a phrasing the
                # scanner does not, and the scanner catches what the model
                # forgets. Both directions only ever TIGHTEN a dietary
                # requirement, which is the safe way to be wrong about one.
                dietary=_merge_dietary(
                    parsed_slot.dietary,
                    detected_dietary if parsed_slot.category in _DIETARY_CATEGORIES else [],
                ),
                keep_place_id=keep_place_id,
            )
        )

    constraints = UserConstraints(
        party_size=parsed.party_size,
        price_level_max=trip_price_max,
        budget_per_person_max=(
            parsed.price_level_max
            if parsed.price_level_max is not None and parsed.price_level_max > 4
            else None
        ),
        min_rating=parsed.min_rating,
        neighborhood=parsed.neighborhood,
        num_stops=len(slots) or None,
        # Single-sourced from the slots so `validate.category_mismatched_slots`
        # can index it by slot and get the same answer retrieval filtered on.
        requested_primary_types=[slot.category for slot in slots],
    )
    budget = _walking_budget_m(parsed.walking_budget_min)
    if budget is not None:
        constraints = constraints.model_copy(update={"walking_budget_m": budget})

    # The time the plan being refined actually starts. Read from the first
    # stop rather than carried on the Itinerary, because `Itinerary` is
    # deliberately {constraints, stops, narrative} and widening it for a
    # scheduling field is the door the graph state came back through in v1.
    prior_start = next(
        (stop.arrival_time for stop in (prior.stops if prior else []) if stop.arrival_time),
        None,
    )
    return PlanSpec(
        start_time=resolve_start_time(parsed.start_time, now, prior_start),
        constraints=constraints,
        slots=slots,
    )


async def parse_request(
    message: str, prior: Itinerary | None, now: datetime
) -> PlanSpec:
    """Structure a user message. One LLM call, schema-forced."""
    llm = get_llm("parse")
    completion = await llm.client.chat.completions.parse(
        messages=[
            {"role": "system", "content": PARSE_SYSTEM_PROMPT},
            {"role": "user", "content": render_parse_user_prompt(message, prior, now)},
        ],
        response_format=ParsedRequest,
        model=llm.model,
        temperature=llm.temperature,
    )
    parsed = completion.choices[0].message.parsed
    if parsed is None:
        # A refusal or a truncated response. Failing here is right: every
        # later stage needs a spec, and inventing a default one would answer
        # a question the user did not ask.
        raise ValueError("The model returned no structured plan for this request.")
    return to_plan_spec(parsed, prior, now, message)
