"""Deterministic candidate substitution: fix what can be fixed without an LLM.

Ports the substitution core of v1 `app/agent/swap.py`. v1 searched the
database for a same-family replacement mid-conversation, because its agent
could not see beyond the one place it had already committed to. v2 retrieved
eight viable candidates per slot before the composer ever ran, so the
replacement is already in hand: repair is a list operation, not a query. No
database, no network, no model.

Two rules carried over from v1, both learned the hard way:

  * The replacement's rationale must describe the REPLACEMENT. v1 wrote
    "Walking-distance alternative for {closed_stop.name}", which names the
    place that was removed, and `rationale_stop_alignment` scores that 0.0 --
    so the repair itself created the next violation. The rationale is rebuilt
    from the new candidate here.
  * A slot the user pinned is never substituted. Repairing a refinement turn
    by swapping the one place they asked to keep is not a repair.

What repair deliberately does NOT do: loop. It makes one pass, returns what
it could not fix, and the caller decides between a single bounded compose
retry and shipping with caveats. v1's revision loop is the thing this rebuild
exists to delete.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from app.pipeline.models import (
    Candidate,
    Itinerary,
    PlanSpec,
    Stop,
    Violation,
    default_duration_for,
)
from app.pipeline.validate import category_matches

_log = logging.getLogger(__name__)

# Violations a substitution can actually clear: all of them are "this
# particular place is wrong", so a different place from the same slot's list
# is a real fix.
REPAIRABLE_CHECKS: frozenset[str] = frozenset(
    {
        "no_hallucinated_place_ids",
        "category_compliance",
        "category_compliance_strict",
        "temporal_coherence",
        "rationale_stop_alignment",
        "constraints_satisfied",
        "geographic_coherence",
        "walking_budget_respected",
    }
)

# Violations no substitution can clear, because they are not about which place
# was chosen. Swapping a stop cannot conjure a missing one, and a stop pinned
# to a slot the plan never had has no candidate list to substitute from.
UNREPAIRABLE_CHECKS: frozenset[str] = frozenset(
    {"stop_count_satisfied", "slot_in_spec", "pinned_slot_changed"}
)


def hydrate_stop(candidate: Candidate, slot: int, rationale: str) -> Stop:
    """Build a Stop from a Candidate. Copies; never invents.

    Every field comes from the candidate, which came from the database. This
    is the only place a Stop is constructed from retrieval, so it is the only
    place that could mint a wrong `source` -- hence `Candidate.source` being
    required rather than defaulted.
    """
    return Stop(
        slot=slot,
        place_id=candidate.place_id,
        name=candidate.name,
        address=candidate.address,
        rating=candidate.rating,
        price_level=candidate.price_level,
        rationale=rationale,
        source=candidate.source,
        latitude=candidate.lat,
        longitude=candidate.lng,
        primary_type=candidate.primary_type,
        planned_duration_min=default_duration_for(candidate.primary_type),
    )


def substitution_rationale(candidate: Candidate) -> str:
    """A rationale that names the replacement, not what it replaced.

    Deliberately mentions the new venue by name: `is_rationale_aligned`
    accepts a stop whose rationale contains its own name, so a substituted
    stop passes the same check every other stop does rather than being
    special-cased through it.
    """
    kind = (candidate.primary_type or "spot").lower()
    return f"{candidate.name} is a well-matched {kind} nearby, and it works for this stop."


def _pinned_slots(spec: PlanSpec) -> set[int]:
    return {slot.index for slot in spec.slots if slot.keep_place_id is not None}


def requested_category(spec: PlanSpec | None, slot: int) -> str | None:
    if spec is None:
        return None
    return next((s.category for s in spec.slots if s.index == slot), None)


def _pick_substitute(
    options: list[Candidate], used: set[str], category: str | None
) -> Candidate | None:
    """The next unused candidate, preferring one that will not immediately fail.

    Retrieval's category filter matches a place whose `types[]` array contains
    a family member, while `validate.category_matches` reads `primary_type`
    alone. The two disagree by design -- the array is deliberately broad, so
    "drinks" surfaces a restaurant with a real bar in it -- but the practical
    effect is that a bar slot's candidate list can contain a "Californian
    Restaurant". Substituting one of those in trades a rationale violation for
    a category violation and burns the bounded retry to discover it.

    So matching candidates are tried first. If none match, an unused candidate
    is still better than leaving the stop broken: the mismatch is then
    reported honestly rather than silently chosen in preference to a fix.
    """
    unused = [c for c in options if c.place_id not in used]
    if category is not None:
        preferred = next(
            (c for c in unused if category_matches(category, c.primary_type)), None
        )
        if preferred is not None:
            return preferred
    return unused[0] if unused else None


def repair(
    itinerary: Itinerary,
    violations: list[Violation],
    candidates: Mapping[int, list[Candidate]],
    spec: PlanSpec | None = None,
) -> tuple[Itinerary, list[Violation]]:
    """One deterministic pass. Returns the repaired itinerary and what is left.

    For each violating slot, the offending stop is replaced by the next
    candidate from THAT slot's list that is not already used anywhere in the
    itinerary. "Next" is retrieval order, which is semantic-similarity order,
    so the substitute is the best remaining match rather than an arbitrary one.

    A violation stays in the returned list when nothing could be swapped in:
    no candidate list, no unused candidate, the check is not repairable, or
    the slot is pinned. The caller must not read an empty return as "the
    itinerary is now correct" without re-running `validate` -- substitution
    can fix the stop it targeted and break a neighbouring leg's walking
    distance, which only a re-check will see.
    """
    pinned = _pinned_slots(spec) if spec is not None else set()
    stops_by_slot = {stop.slot: stop for stop in itinerary.stops}
    used: set[str] = {stop.place_id for stop in itinerary.stops}

    replacements: dict[int, Stop] = {}
    unresolved: list[Violation] = []

    for violation in violations:
        slot = violation.slot
        if violation.check in UNREPAIRABLE_CHECKS or slot is None:
            unresolved.append(violation)
            continue
        if violation.check not in REPAIRABLE_CHECKS:
            # Unknown check: refuse rather than guess. A substitution that
            # does not address the violation still changes the user's
            # itinerary, which is worse than reporting it honestly.
            _log.warning("repair does not know how to handle check %r", violation.check)
            unresolved.append(violation)
            continue
        if slot in pinned:
            unresolved.append(violation)
            continue
        if slot in replacements:
            # Already substituted this slot for an earlier violation; one swap
            # can clear several checks at once.
            continue

        original = stops_by_slot.get(slot)
        substitute = _pick_substitute(candidates.get(slot, []), used, requested_category(spec, slot))
        if substitute is None:
            unresolved.append(violation)
            continue

        replacements[slot] = hydrate_stop(substitute, slot, substitution_rationale(substitute))
        used.add(substitute.place_id)
        if original is not None:
            # Free the old id so a later slot may legitimately use it.
            used.discard(original.place_id)

    if not replacements:
        return itinerary, unresolved

    repaired = [replacements.get(stop.slot, stop) for stop in itinerary.stops]
    return itinerary.model_copy(update={"stops": repaired}), unresolved
