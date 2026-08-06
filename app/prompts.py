"""Prompt text for the two LLM calls.

Rewritten from v1's `app/agent/prompts.py` rather than ported. v1's prompts
were written to drive a tool loop: they explained the available tools, how to
decide which one to call next, when to stop, and how to revise after a
critique. None of that survives, because none of those decisions are the
model's any more.

What is left is the part that was always the model's job: reading what a
person asked for, and writing a reason for each choice.

One rule appears in both prompts and is enforced in neither of them:
`app/pipeline/validate.py` checks server-side that every emitted `place_id`
came from the candidate lists. The prompt says it because a model that
understands the constraint produces better output; the validator exists
because a prompt is not a guarantee.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:  # pragma: no cover
    from app.pipeline.models import Candidate, Itinerary, PlanSpec, Relaxation

# Defined here rather than imported from app.pipeline.parse: parse imports this
# module, so the reverse import would be a cycle.
CITY_TZ = ZoneInfo("America/Los_Angeles")

PARSE_SYSTEM_PROMPT = """\
You turn a request for a night out in San Francisco into a structured plan.

Break the request into SLOTS, one per stop, in the order they will be visited.
"Dinner then drinks" is two slots. "Somewhere for dinner" is one. If the user
gives no count, infer a sensible one from what they asked for; do not pad an
itinerary to make it longer.

For each slot write `query_text` as a short search phrase describing the kind
of place, in the user's own terms: "omakase sushi dinner", "natural wine bar",
"late night dessert". It is used for a semantic search over real venues, so
keep it descriptive rather than conversational.

Rules that matter:
- `dietary` is for genuine dietary requirements only: vegan, vegetarian,
  halal, kosher, gluten-free. A cuisine preference is not a dietary
  requirement; "I want Thai" goes in `query_text`, not here. These are the one
  constraint that is never loosened, so putting a preference here can make a
  request impossible to answer.
- `price_max` and `price_level_max` are a 0-4 BAND, never an amount of money:
  0 free, 1 inexpensive, 2 moderate, 3 expensive, 4 very expensive. "Under $15
  a head" is 1, not 15. "Nothing too pricey" is 2. Only set them if the user
  said something about money, and never write a number above 4.
- `start_time` is a day offset plus a wall-clock time. `day_offset` is 0 for
  today and 1 for tomorrow. Never try to work out a calendar date.
- When the user names a part of the day but no clock time, use these hours:
  morning 9, brunch 11, lunch 12, afternoon 15, evening 19, tonight 19, late
  night 22. "Tomorrow morning" is day_offset 1 hour 9 -- NOT hour 0. A
  midnight start is read literally by the opening-hours filter, so it plans
  breakfast for the middle of the night and then reports that nothing was
  open.
- Leave anything the user did not say as null. Do not infer a neighborhood
  from a cuisine, or a budget from a vibe.

If the user is refining an itinerary they already have, keep the same number
of slots in the same order, and set `keep_existing: true` on every slot they
did not ask you to change. Change only what they asked about.
"""

COMPOSE_SYSTEM_PROMPT = """\
You choose the stops for a night out in San Francisco and write the reply.

You are given the request and, for each slot, a numbered list of real
candidate venues that have already been filtered for opening hours, price and
distance. Pick ONE candidate per slot.

The hard rule: every `place_id` you emit MUST be copied exactly from the
candidate list for that slot. Do not invent one, do not adapt one, do not use
a place you know of that is not listed. A `place_id` that is not in the lists
is rejected by the server and the stop is replaced without you, so inventing
one only makes the answer worse.

Choose for the itinerary as a whole, not slot by slot: prefer candidates that
are a short walk from the previous stop (`walk_min`), and that fit together as
an evening. Rating is a tiebreaker, not the goal.

For each stop write one sentence of `rationale` naming that specific venue and
saying why it fits THIS request. It must describe the place you actually
picked. Do not write a generic sentence that would fit any restaurant.

Then write `narrative`: a short, warm reply to the user, two or three
sentences, describing the evening in order. No bullet points, no headings, no
markdown. Mention practical detail only where it helps.

If you are told a slot was relaxed, or that a slot could not be filled, say so
plainly in the narrative in the user's terms. Never present a compromise as if
it were exactly what they asked for.
"""


def render_parse_user_prompt(
    message: str, prior: Itinerary | None, now: datetime
) -> str:
    """The user turn for the parse call.

    `now` is injected rather than left to the model, which is the entire
    defence against v1's date hallucination: the model never has to know or
    guess what today is.

    It is converted to San Francisco time first. The caller passes a UTC
    instant, and rendering that verbatim told the model "it is Thursday 02:58
    in San Francisco" at 19:58 on a Wednesday -- wrong hour AND wrong day, fed
    into the one input the whole TimeHint design exists to keep it from
    guessing. It duly produced small-hours start times, which then drove the
    opening-hours filter. Caught by reading a live smoke narrative that said
    "around 02:58" for an evening request.
    """
    local_now = now.astimezone(CITY_TZ)
    parts = [
        f"Right now it is {local_now.strftime('%A %d %B %Y, %H:%M')} in San Francisco.",
        "",
        "The request:",
        message.strip(),
    ]
    if prior and prior.stops:
        starts_at = next((s.arrival_time for s in prior.stops if s.arrival_time), None)
        parts += [
            "",
            "They already have this itinerary, and are refining it:",
            *(
                f"  slot {stop.slot}: {stop.name}"
                + (f" ({stop.primary_type})" if stop.primary_type else "")
                for stop in prior.stops
            ),
        ]
        if starts_at is not None:
            parts += [
                "",
                f"It currently starts {starts_at.astimezone(CITY_TZ):%A at %H:%M}. Leave",
                "start_time null unless they ask to MOVE it; the server keeps that time.",
            ]
        parts += [
            "",
            "Keep the same slots in the same order. Set keep_existing: true on every",
            "slot they did not ask you to change.",
        ]
    return "\n".join(parts)


def _format_candidate(index: int, candidate: Candidate) -> str:
    """One compact line per candidate.

    A table rather than JSON: it is a third of the tokens for the same
    information, and the place_id stays visually intact for copying.
    """
    bits = [f"{index}. {candidate.name}", f"id={candidate.place_id}"]
    if candidate.primary_type:
        bits.append(candidate.primary_type)
    if candidate.rating is not None:
        bits.append(f"{candidate.rating}*")
    if candidate.price_level is not None:
        bits.append("$" * max(candidate.price_level, 1) if candidate.price_level else "free")
    if candidate.walk_min_from_prev is not None:
        bits.append(f"walk_min={candidate.walk_min_from_prev:.0f}")
    line = " | ".join(bits)
    if candidate.summary:
        line += f"\n     {candidate.summary.strip()[:160]}"
    return line


def render_compose_user_prompt(
    message: str,
    spec: PlanSpec,
    candidates: dict[int, list[Candidate]],
    relaxations: list[Relaxation],
    unfilled_slots: list[int],
) -> str:
    parts = [
        "The request:",
        message.strip(),
        "",
        f"Arriving at the first stop around {spec.start_time.strftime('%A %H:%M')}.",
    ]
    if spec.constraints.neighborhood:
        parts.append(f"They asked for: {spec.constraints.neighborhood}.")

    for slot in spec.slots:
        options = candidates.get(slot.index, [])
        parts += ["", f"SLOT {slot.index} - {slot.category}: {slot.query_text}"]
        if slot.keep_place_id:
            parts.append(
                f"  KEEP THIS SLOT AS IT IS. Use place_id={slot.keep_place_id} exactly."
            )
        if not options:
            parts.append("  (no candidates; this stop cannot be filled)")
            continue
        parts += [f"  {_format_candidate(i, c)}" for i, c in enumerate(options, start=1)]

    if relaxations:
        parts += [
            "",
            "To find these, the search had to be loosened. Tell the user, in your own",
            "words, in the narrative:",
            *(f"  - slot {r.slot}: {r.detail}" for r in relaxations),
        ]
    if unfilled_slots:
        parts += [
            "",
            f"No suitable venue exists for slot(s) {unfilled_slots}. Leave them out and",
            "say so honestly. Do not substitute something that does not fit.",
        ]
    return "\n".join(parts)
