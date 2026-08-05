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

from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.llm import get_llm
from app.pipeline.models import Itinerary, PlanSpec, SlotSpec, UserConstraints
from app.prompts import PARSE_SYSTEM_PROMPT, render_parse_user_prompt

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


def resolve_start_time(hint: TimeHint | None, now: datetime) -> datetime:
    """Turn a hint into an absolute local datetime.

    A bare wall-clock time earlier in the day than `now` means tomorrow: at
    22:00 on Friday, "let's get brunch at 11" is Saturday. Only applied when
    the model gave no explicit day offset, so it can never override an intent
    the user actually stated.
    """
    local_now = now.astimezone(CITY_TZ)
    if hint is None:
        return local_now + timedelta(minutes=DEFAULT_START_DELAY_MIN)

    start = local_now.replace(
        hour=hint.hour, minute=hint.minute, second=0, microsecond=0
    ) + timedelta(days=hint.day_offset)
    if hint.day_offset == 0 and start < local_now:
        start += timedelta(days=1)
    return start


def _walking_budget_m(minutes: int | None) -> int | None:
    if minutes is None:
        return None
    return int(minutes * 80)  # WALKING_SPEED_M_PER_MIN, ~3 mph


def to_plan_spec(
    parsed: ParsedRequest, prior: Itinerary | None, now: datetime
) -> PlanSpec:
    """Map the model's answer onto the pipeline's contract.

    This is where the server takes back control: it resolves the date itself
    and fills every `keep_place_id` from the PRIOR itinerary rather than from
    anything the model said.
    """
    prior_by_slot = {stop.slot: stop for stop in (prior.stops if prior else [])}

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
                    parsed_slot.price_max
                    if parsed_slot.price_max is not None
                    else parsed.price_level_max
                ),
                dietary=parsed_slot.dietary,
                keep_place_id=keep_place_id,
            )
        )

    constraints = UserConstraints(
        party_size=parsed.party_size,
        price_level_max=parsed.price_level_max,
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

    return PlanSpec(
        start_time=resolve_start_time(parsed.start_time, now),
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
    return to_plan_spec(parsed, prior, now)
