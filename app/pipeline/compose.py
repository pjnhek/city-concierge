"""LLM call #2: choose one candidate per slot and write the reply.

The composer is the only stage that gets to make a judgement call, and it is
the only stage that can lie. Everything around it is built on the assumption
that it will sometimes emit a `place_id` that was never offered -- not because
the prompt is bad, but because that is what language models do under pressure
(an over-constrained slot with two mediocre options is exactly when a model
starts remembering a restaurant it likes).

So the model's output is treated as a PROPOSAL, never as the itinerary:

  * It emits `ComposedStop{slot, place_id, rationale}` and nothing else. Every
    other field on a `Stop` is copied from the candidate the server already
    holds. There is no path by which a hallucinated rating or coordinate can
    reach the user, because the model is never asked for one.
  * `hydrate` drops any stop whose `place_id` is not in that slot's candidate
    list, here, before validation runs. `validate` still checks the same rule
    independently -- two gates, because this one runs on the happy path and
    that one runs on everything, including a repaired itinerary.

Streaming: the narrative is streamed token by token for SSE, but the STOPS
are not applied until the response is complete and parsed. A partially
streamed itinerary is not a cheaper itinerary, it is a wrong one.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping

from app.llm import get_llm
from app.pipeline.models import (
    Candidate,
    ComposedItinerary,
    ComposedStop,
    Itinerary,
    PlanSpec,
    Relaxation,
    Stop,
)
from app.pipeline.repair import hydrate_stop
from app.prompts import COMPOSE_SYSTEM_PROMPT, render_compose_user_prompt

_log = logging.getLogger(__name__)

# Async on purpose. A sync callback would force the caller to fire-and-forget
# a task per delta, and two tasks emitting onto the same SSE stream can land
# out of order -- which shows up as scrambled prose in the browser. Awaiting
# each delta also gives the transport natural backpressure.
StreamCallback = Callable[[str], Awaitable[None]]


def offered_candidate(
    choice: ComposedStop, candidates: Mapping[int, list[Candidate]]
) -> Candidate | None:
    """The candidate behind one composed pick, or None if it was never offered.

    Membership is checked against THAT SLOT's list, which is a different (and
    stricter) question from `validate.hallucinated_stops`, whose rule is "in
    any candidate list at all". Both are wanted: a place we never retrieved is
    a fabrication, while a real place put in the wrong slot is a category
    error. Public so the eval harness scores the model against the same rule
    `hydrate` enforces, rather than a second reading of it.
    """
    offered = {c.place_id: c for c in candidates.get(choice.slot, [])}
    return offered.get(choice.place_id)


def hydrate(
    composed: ComposedItinerary,
    spec: PlanSpec,
    candidates: Mapping[int, list[Candidate]],
) -> Itinerary:
    """Turn the model's picks into real stops, dropping anything unoffered.

    Ordered by slot rather than by the order the model happened to emit, so a
    model that returns its stops shuffled still produces an itinerary in
    visiting order. Duplicate slots keep the first pick; a second stop for the
    same slot is not a choice the model was offered.
    """
    by_slot: dict[int, Stop] = {}
    for choice in composed.stops:
        if choice.slot in by_slot:
            _log.warning("composer emitted slot %s twice; keeping the first", choice.slot)
            continue
        candidate = offered_candidate(choice, candidates)
        if candidate is None:
            # Dropped rather than kept-and-flagged: an unoffered place_id has
            # no candidate behind it, so there is nothing to hydrate a Stop
            # from and every downstream field would have to be invented.
            _log.warning(
                "composer chose place_id %r for slot %s, which was not offered; dropping",
                choice.place_id,
                choice.slot,
            )
            continue
        by_slot[choice.slot] = hydrate_stop(candidate, choice.slot, choice.rationale)

    return Itinerary(
        constraints=spec.constraints,
        stops=[by_slot[slot] for slot in sorted(by_slot)],
        narrative=composed.narrative,
    )


async def propose_itinerary(
    message: str,
    spec: PlanSpec,
    candidates: Mapping[int, list[Candidate]],
    *,
    relaxations: list[Relaxation] | None = None,
    unfilled_slots: list[int] | None = None,
    stream_cb: StreamCallback | None = None,
    extra_instructions: str | None = None,
) -> ComposedItinerary | None:
    """LLM call #2, returning the model's PROPOSAL unhydrated. None on refusal.

    Split out from `compose_itinerary` so the model's raw picks are observable
    at a public seam. `hydrate` drops an unoffered `place_id` before anything
    downstream can see it, which is exactly right for the request path and
    exactly wrong for measuring the model: an eval that scores the hydrated
    result reads 1.0 by construction and tells you nothing about whether the
    prompt is working. The alternative was a second copy of this call inside
    the eval harness, which is how v1's harness drifted away from production
    twice (see `app/main.py:/chat/sync`).

    `stream_cb` receives narrative text as it arrives, for SSE passthrough. It
    is called with deltas of the NARRATIVE only; the caller never sees partial
    stops, because a half-parsed place_id is not useful to anyone.

    `extra_instructions` carries the violation feedback for the single bounded
    retry the caller may make. There is no loop here on purpose.
    """
    llm = get_llm("compose")
    user_prompt = render_compose_user_prompt(
        message,
        spec,
        dict(candidates),
        relaxations or [],
        unfilled_slots or [],
    )
    if extra_instructions:
        user_prompt = f"{user_prompt}\n\n{extra_instructions}"

    messages = [
        {"role": "system", "content": COMPOSE_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    if stream_cb is None:
        completion = await llm.client.chat.completions.parse(
            messages=messages,  # type: ignore[arg-type]
            response_format=ComposedItinerary,
            model=llm.model,
            temperature=llm.temperature,
        )
        return completion.choices[0].message.parsed
    return await _stream_composition(llm, messages, stream_cb)


async def compose_itinerary(
    message: str,
    spec: PlanSpec,
    candidates: Mapping[int, list[Candidate]],
    *,
    relaxations: list[Relaxation] | None = None,
    unfilled_slots: list[int] | None = None,
    stream_cb: StreamCallback | None = None,
    extra_instructions: str | None = None,
) -> Itinerary:
    """Pick the stops and write the narrative. One LLM call, then hydration.

    The request path's entry point, and the only caller that matters for
    behaviour: propose, then keep only what was actually offered.
    """
    composed = await propose_itinerary(
        message,
        spec,
        candidates,
        relaxations=relaxations,
        unfilled_slots=unfilled_slots,
        stream_cb=stream_cb,
        extra_instructions=extra_instructions,
    )
    if composed is None:
        raise ValueError("The model returned no itinerary for this request.")
    return hydrate(composed, spec, candidates)


async def _stream_composition(llm, messages: list, stream_cb: StreamCallback):
    """Stream the structured response, forwarding narrative text as it lands.

    The `narrative` field is emitted by the model as JSON string content, so
    the deltas arriving here are fragments of a JSON document, not prose. They
    are accumulated and the narrative is re-extracted on each chunk; only the
    NEWLY COMPLETE portion is forwarded. That keeps escape sequences and
    partial unicode out of the SSE stream, which a naive "forward every delta"
    would send straight to the browser.
    """
    sent = 0
    buffer: list[str] = []

    async with llm.client.chat.completions.stream(
        messages=messages,
        response_format=ComposedItinerary,
        model=llm.model,
        temperature=llm.temperature,
    ) as stream:
        async for event in stream:
            if event.type != "content.delta":
                continue
            buffer.append(event.delta)
            narrative = _partial_narrative("".join(buffer))
            if narrative is not None and len(narrative) > sent:
                await stream_cb(narrative[sent:])
                sent = len(narrative)
        final = await stream.get_final_completion()

    composed = final.choices[0].message.parsed
    if composed is not None and len(composed.narrative) > sent:
        # The tail between the last delta and the parsed result: without this
        # the user can lose the final sentence when the model closes the JSON
        # object in the same chunk as the last of the narrative.
        await stream_cb(composed.narrative[sent:])
    return composed


def _partial_narrative(raw: str) -> str | None:
    """Best-effort read of the `narrative` string from incomplete JSON.

    Returns only the portion that is unambiguously complete: everything up to
    the last character that cannot still be changed by more input. A trailing
    backslash may become an escape sequence, so it is held back rather than
    forwarded as a literal.
    """
    marker = '"narrative"'
    start = raw.find(marker)
    if start == -1:
        return None
    quote = raw.find('"', start + len(marker) + 1)
    if quote == -1:
        return None

    out: list[str] = []
    i = quote + 1
    while i < len(raw):
        char = raw[i]
        if char == "\\":
            if i + 1 >= len(raw):
                break  # incomplete escape; wait for more
            try:
                decoded = json.loads(f'"{raw[i : i + 2]}"')
            except ValueError:
                # \uXXXX needs six characters, not two.
                if i + 6 > len(raw):
                    break
                try:
                    decoded = json.loads(f'"{raw[i : i + 6]}"')
                except ValueError:
                    break
                out.append(decoded)
                i += 6
                continue
            out.append(decoded)
            i += 2
            continue
        if char == '"':
            break  # the string is closed; everything before it is final
        out.append(char)
        i += 1
    return "".join(out)
