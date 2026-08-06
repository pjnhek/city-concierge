"""Did the response admit everything it actually did?

Two questions, deliberately answered by different means, because either alone
passes on a system that is lying in the other direction.

  reported   every `Relaxation` the pipeline says it applied has a caveat that
             tells the user about it. Checked against the response itself.

  explained  every stop that BREAKS A STATED CONSTRAINT has a relaxation of the
             right kind for its slot. Checked against `places_raw`, not against
             anything the pipeline reported -- which is the point. The first
             question can only catch a relaxation that was applied and then
             hidden; this one catches a constraint that was quietly abandoned
             without a relaxation being recorded at all, whatever door it went
             through.

Together they are `relaxation_reported`, gated at 1.0. A silent relaxation is
the system lying about what it searched, and that gate is the phase's headline
claim.

TWO LIMITS OF THE SECOND HALF, stated here rather than discovered later:

  * A PINNED slot deliberately bypasses retrieval's filters, because the user
    asked to keep that place. If a refinement turn restates the neighborhood
    AND the kept place sits outside it, this would report an unexplained
    divergence for something the user chose rather than something the pipeline
    did. `/chat/sync` does not say which slots were pinned, and inventing a
    field so the eval can special-case itself is worse than the false positive
    it would prevent: the pin came from a search inside that neighborhood in
    the first place, so the combination is close to unreachable. If it ever
    fires, this is the first thing to check.
  * The price ceiling read here is the TRIP-level one. `parse.to_plan_spec`
    copies it down to every slot that did not state its own, so the two agree
    in practice; a slot-only ceiling with no trip ceiling is not checked at
    all. That under-checks rather than over-checks, which is the safe
    direction for a gate at 1.0.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from psycopg2.extras import RealDictCursor

from app.db import get_conn

# Which relaxation step would explain each kind of divergence. `specificity`
# rewrites the query and `slot_dropped` removes the stop; neither excuses a
# stop that IS present and outside what was asked for.
_EXPLAINED_BY: dict[str, str] = {
    "neighborhood": "radius",
    "price": "price",
}


@dataclass
class HonestyReport:
    applied: int = 0
    reported: int = 0
    divergences: int = 0
    explained: int = 0
    unreported: list[str] = field(default_factory=list)
    unexplained: list[str] = field(default_factory=list)

    @property
    def score(self) -> float:
        """One score over both questions. 1.0 when there was nothing to admit.

        Averaging the two halves separately would let a case with one applied
        relaxation and six unexplained divergences score 0.5; summing the
        checks makes every individual omission cost the same.
        """
        total = self.applied + self.divergences
        if total == 0:
            return 1.0
        return (self.reported + self.explained) / total


def _place_facts(place_ids: list[str]) -> dict[str, dict]:
    if not place_ids:
        return {}
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT place_id,
                   neighborhood_of(source_json) AS neighborhood,
                   formatted_address,
                   price_level_rank(price_level) AS price_rank
              FROM places_raw
             WHERE place_id = ANY(%s)
            """,
            [place_ids],
        )
        return {row["place_id"]: dict(row) for row in cur.fetchall()}


def assess(response: dict) -> HonestyReport:
    """Score one `/chat/sync` body. Reads only what a client can see."""
    report = HonestyReport()
    caveats = response.get("caveats") or []
    relaxations = response.get("relaxations") or []
    state = response.get("conversation_state") or {}
    stops = state.get("stops") or []
    constraints = state.get("constraints") or {}

    # --- half one: applied -> reported -------------------------------------
    # Each relaxation must claim a DISTINCT caveat. Two slots can produce the
    # same `detail` text -- "looked beyond Bayview, across the city" is
    # identical for every slot it applies to -- and a plain `any(detail in
    # caveat)` then let one surviving caveat vouch for both, scoring 1.0 while
    # the other had been dropped. That is precisely the regression this half
    # exists to catch. Found by a cross-AI review.
    unclaimed = list(caveats)
    for relaxation in relaxations:
        report.applied += 1
        match = next((c for c in unclaimed if relaxation["detail"] in c), None)
        if match is not None:
            unclaimed.remove(match)
            report.reported += 1
        else:
            report.unreported.append(f"slot {relaxation['slot']} {relaxation['step']}")

    steps_by_slot: dict[int, set[str]] = {}
    for relaxation in relaxations:
        steps_by_slot.setdefault(relaxation["slot"], set()).add(relaxation["step"])

    # --- half two: diverged -> explained -----------------------------------
    facts = _place_facts([stop["place_id"] for stop in stops])
    wanted_hood = (constraints.get("neighborhood") or "").lower()
    price_ceiling = constraints.get("price_level_max")

    for stop in stops:
        row = facts.get(stop["place_id"])
        if row is None:
            continue  # scored by no_hallucinated_place_ids, not here
        slot = stop.get("slot", 0)

        if wanted_hood:
            # Same rule `compile_filters` used to select on it, so a stop the
            # un-relaxed filter WOULD have returned is not called a divergence.
            hood = (row["neighborhood"] or "").lower()
            address = (row["formatted_address"] or "").lower()
            if hood != wanted_hood and wanted_hood not in address:
                report.divergences += 1
                if _EXPLAINED_BY["neighborhood"] in steps_by_slot.get(slot, set()):
                    report.explained += 1
                else:
                    report.unexplained.append(
                        f"slot {slot} {stop['name']!r} is not in {wanted_hood!r} "
                        f"and no radius relaxation was reported"
                    )

        # An unknown price passes the filter, so it cannot be a divergence.
        over_budget = (
            price_ceiling is not None
            and row["price_rank"] is not None
            and row["price_rank"] > price_ceiling
        )
        if over_budget:
            report.divergences += 1
            if _EXPLAINED_BY["price"] in steps_by_slot.get(slot, set()):
                report.explained += 1
            else:
                report.unexplained.append(
                    f"slot {slot} {stop['name']!r} is price {row['price_rank']} "
                    f"above the requested {price_ceiling} with no price relaxation"
                )

    return report
