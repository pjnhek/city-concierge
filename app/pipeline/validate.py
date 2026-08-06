"""Deterministic itinerary checks: the runtime guard AND the offline eval scorer.

Ported from v1 `app/agent/critique/checks.py`. v1 ran these checks against
`ItineraryState`, the LangGraph state object that carried LangChain messages,
step counters, revision hints, and forced-commit telemetry for the agent's
tool loop. v2 has no graph and no loop, so every check here takes the
pipeline's own `Itinerary` model instead and reads `itinerary.stops` /
`itinerary.constraints` in place of `state.stops` / `state.constraints`.

Two callers share this module so request-time validation and offline eval
never drift apart: the pipeline calls `itinerary_violations` as a runtime
guard before returning a response, and the eval harness calls the individual
check functions to score a batch of runs.

Refinement scoring (v1's `refinement_minimal_edit`) is out of scope here: it
was ~230 lines coupled to the eval harness's `state.scratch['refinement_context']`
and `state.scratch['prior_committed_stops']` payloads, and to a multi-turn
refinement flow v2 does not have yet. It returns once v2 gains a refinement
turn.

Each check returns a 0.0-1.0 score (or None to abstain — see
`category_compliance`); `itinerary_violations(itinerary)` returns the list of
check names that fell below their threshold.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping

from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field

from app.db import get_conn
from app.geo import haversine_m
from app.pipeline.filters import _PRIMARY_TYPE_FAMILIES, family_for_request, family_of
from app.pipeline.models import (
    Candidate,
    Itinerary,
    PlanSpec,
    Relaxation,
    Stop,
    Violation,
)

_log = logging.getLogger(__name__)

CRITIQUE_THRESHOLDS: dict[str, float] = {
    "constraints_satisfied": 0.8,
    "geographic_coherence": 1.0,
    "stop_count_satisfied": 1.0,
    "temporal_coherence": 1.0,
    "walking_budget_respected": 1.0,
    "no_hallucinated_place_ids": 1.0,
    "category_compliance": 1.0,
    "category_compliance_strict": 1.0,
    "rationale_stop_alignment": 1.0,
}


def _build_family_keywords() -> dict[str, frozenset[str]]:
    """Derive per-family keyword sets from filters._PRIMARY_TYPE_FAMILIES.

    Combines `types` (snake_case array column values) and `primary_types`
    (Title Case scalar values), splits multi-word entries on underscores and
    whitespace, lowercases, and dedupes. Generic stop-words like 'restaurant',
    'bar', 'cafe' are kept — they are still informative signal that the
    rationale describes the right family of place.
    """
    keywords: dict[str, frozenset[str]] = {}
    for family, columns in _PRIMARY_TYPE_FAMILIES.items():
        words: set[str] = set()
        for value in (*columns["types"], *columns["primary_types"]):
            for token in value.replace("_", " ").lower().split():
                if token:
                    words.add(token)
        keywords[family] = frozenset(words)
    return keywords


_FAMILY_KEYWORDS: dict[str, frozenset[str]] = _build_family_keywords()

# CUISINE words only. Every key here names something the family table cannot
# express -- "omakase" and "ramen" are not families, they are dishes -- which
# is the whole reason the strict check exists.
#
# "dessert" used to be a key, and it is the one word in this table that is ALSO
# a family name. That duplication was the same defect as `category_matches`'s,
# through a narrower door: `_PRIMARY_TYPE_FAMILIES["dessert"]` has ten
# primary_types and retrieval offers all of them, while the entry here listed
# three -- so a dessert slot filled with a Donut Shop, Tea House, Chocolate
# Shop or Cafe failed strictly, and `category_compliance_strict` is in
# DROP_ON_VIOLATION, so the stop was deleted. It is also the only key in this
# table `parse` can ever produce: `SlotCategory` is
# restaurant|bar|cafe|dessert|attraction|other, and none of the cuisine words
# below appear in it. So in production this table's entire effect WAS that
# defect. Removed; "dessert" now falls through to the family rule, which is
# what the other three families already do.
_STRICT_TYPE_KEYWORDS: dict[str, frozenset[str]] = {
    "omakase": frozenset({"Sushi Restaurant", "Japanese Restaurant", "Fine Dining Restaurant"}),
    "sushi": frozenset({"Sushi Restaurant", "Japanese Restaurant"}),
    "ramen": frozenset({"Ramen Restaurant", "Japanese Restaurant"}),
    "tacos": frozenset({"Mexican Restaurant", "Restaurant"}),
    "cocktails": frozenset({"Cocktail Bar", "Bar"}),
}


def category_matches(requested_type: str, place: Candidate | Stop) -> bool:
    """Family-level per-slot category rule: is this place in the family asked for?

    Deliberately the SAME predicate `compile_filters` compiles to SQL for
    `primary_type_family` -- membership in the family's `types[]` list OR in
    its `primary_type` list -- evaluated over the same two columns. That
    equivalence is the point. This used to compare canonical families computed
    from `primary_type` alone, while retrieval filtered on both columns, so
    retrieval offered rows validation was guaranteed to reject: 801 of the
    corpus's rows across 121 primary types, 13.7% of it. Because
    `category_compliance` is in `DROP_ON_VIOLATION`, those stops were not
    merely flagged, they were DELETED -- "vegan dinner then a drink" spent the
    bounded retry and then dropped the dinner, with a Vegan Restaurant sitting
    in the candidate list. Found by the phase-05 compose evals.

    The requested side still goes through `family_for_request`, because it
    comes from the parser and may arrive as "Cocktail Bar", "bar" or
    "wine_bar". An uninterpretable request returns False here and is filtered
    out upstream by `_is_interpretable`, which abstains rather than blaming
    the stop.

    A place with no `primary_type` and no `types` is a mismatch: we cannot
    measure it, and we also cannot pass it.

    The consequence, stated rather than hidden: this check is now exactly as
    permissive as retrieval, so a bar whose `types[]` include "restaurant"
    satisfies a dinner slot. That is what no-false-violations means here.
    `category_compliance_strict` still holds the cuisine-level line.
    """
    family = family_for_request(requested_type)
    if family is None:
        return False
    columns = _PRIMARY_TYPE_FAMILIES[family]
    if set(place.types) & set(columns["types"]):
        return True
    return place.primary_type in columns["primary_types"]


def category_matches_strict(requested_type: str, place: Candidate | Stop) -> bool:
    """Strict per-slot category rule: exact primary_type for mapped keywords.

    Unmapped keywords fall back to `category_matches`, so strict scoring is
    never *worse* than family scoring for requests outside the lookup table.
    """
    expected = _STRICT_TYPE_KEYWORDS.get(requested_type.lower())
    if expected is not None:
        return place.primary_type in expected
    return category_matches(requested_type, place)


def no_hallucinated_place_ids(itinerary: Itinerary) -> float:
    """1.0 iff every committed place_id resolves in places_raw. Zero tolerance."""
    if not itinerary.stops:
        return 1.0
    pids = [s.place_id for s in itinerary.stops]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT place_id FROM places_raw WHERE place_id = ANY(%s)",
            [pids],
        )
        found = {row[0] for row in cur.fetchall()}
    return 1.0 if all(p in found for p in pids) else 0.0


def stop_count_satisfied(itinerary: Itinerary) -> float:
    """1.0 iff an explicit requested stop count matches committed stops."""
    requested = itinerary.constraints.num_stops
    if requested is None:
        return 1.0
    return 1.0 if len(itinerary.stops) == requested else 0.0


def _openness_at_arrival(stops: list[Stop]) -> tuple[list[Stop], list[bool]]:
    """Is each stop open at its OWN arrival_time. One round-trip for all of them.

    Returns the stops that could be checked (an arrival time is required — we
    cannot check what we do not know) alongside a verdict per stop, positionally
    aligned. A place with no hours row counts as open, matching `place_is_open`'s
    empty-hours behavior: the retrieval filter would not have offered it
    otherwise.

    The result is keyed by the input array's ORDINALITY, not by `place_id`. The
    same place can legitimately occupy two slots at two different times — a
    venue that is both a restaurant and a bar sits in both candidate lists — and
    a place_id-keyed map collapses its two rows into whichever the planner
    happened to return last. That silently copies one slot's verdict onto the
    other: an 18:00 stop inherits a 22:00 "closed" and gets dropped, or a 22:00
    stop inherits an 18:00 "open" and ships shut. Found by a cross-AI review and
    reproduced against the corpus.

    Single-sourced rather than written twice so the pre-repair check and the
    post-routing re-check cannot drift into asking subtly different questions.
    """
    checkable = [s for s in stops if s.arrival_time is not None]
    if not checkable:
        return [], []
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT t.idx,
                   place_is_open(pr.regular_opening_hours, t.arrival) AS is_open
              FROM unnest(%s::text[], %s::timestamptz[])
                   WITH ORDINALITY AS t(place_id, arrival, idx)
              JOIN places_raw pr ON pr.place_id = t.place_id
            """,
            [[s.place_id for s in checkable], [s.arrival_time for s in checkable]],
        )
        verdicts = {row["idx"]: bool(row["is_open"]) for row in cur.fetchall()}
    # ORDINALITY is 1-based. A stop with no row is absent from the JOIN, not
    # closed.
    return checkable, [verdicts.get(i, True) for i in range(1, len(checkable) + 1)]


def temporal_coherence(itinerary: Itinerary) -> float:
    """1.0 iff every stop is open at its planned arrival_time per place_is_open.

    Stops without an arrival_time are skipped (we can't check what we don't
    know). Stops without hours data are treated as open."""
    checkable, is_open = _openness_at_arrival(itinerary.stops)
    if not checkable:
        return 1.0
    return sum(is_open) / len(checkable)


def closed_at_arrival(stops: list[Stop]) -> list[Stop]:
    """Which of these stops is shut at its own arrival_time.

    The same question `temporal_coherence` asks, answered per stop instead of
    as a fraction: that is what lets `repair` substitute the offender and the
    drop rule remove it, neither of which can act on an itinerary-wide score.
    """
    checkable, is_open = _openness_at_arrival(stops)
    return [stop for stop, open_then in zip(checkable, is_open, strict=True) if not open_then]


def geographic_coherence(itinerary: Itinerary) -> float:
    """1.0 iff every consecutive pair fits within a per-leg walking budget.

    Per-leg budget = walking_budget_m / max(num_stops - 1, 1). Pairs missing
    coordinates are skipped — we report on what we can measure."""
    stops = itinerary.stops
    if len(stops) < 2:
        return 1.0
    measurable_legs: list[float] = []
    for i in range(len(stops) - 1):
        a, b = stops[i], stops[i + 1]
        if a.latitude is None or a.longitude is None or b.latitude is None or b.longitude is None:
            continue
        measurable_legs.append(haversine_m((a.latitude, a.longitude), (b.latitude, b.longitude)))
    if not measurable_legs:
        return 1.0
    per_leg_budget = itinerary.constraints.walking_budget_m / max(len(stops) - 1, 1)
    fit = sum(1 for d in measurable_legs if d <= per_leg_budget)
    return fit / len(measurable_legs)


def walking_budget_respected(itinerary: Itinerary) -> float:
    """1.0 iff total haversine across the chain <= walking_budget_m."""
    stops = itinerary.stops
    if len(stops) < 2:
        return 1.0
    total = 0.0
    for i in range(len(stops) - 1):
        a, b = stops[i], stops[i + 1]
        if a.latitude is None or a.longitude is None or b.latitude is None or b.longitude is None:
            continue
        total += haversine_m((a.latitude, a.longitude), (b.latitude, b.longitude))
    return 1.0 if total <= itinerary.constraints.walking_budget_m else 0.0


# Which expressed constraint each ladder rung gives up on. `specificity`
# rewrites the query text and `slot_dropped` removes the stop entirely;
# neither loosens anything `constraints_satisfied` scores.
_RELAXED_CONSTRAINT: dict[str, str] = {
    "radius": "neighborhood",
    "price": "price_level_max",
}


def relaxed_constraints_by_slot(
    relaxations: list[Relaxation] | None,
) -> dict[int, set[str]]:
    """Which constraint each slot's relaxations already accounted for.

    Same principle as `validate`'s `unfilled_slots` argument: a compromise the
    user has been told about in a caveat must not be counted a second time as
    a violation. Without this, "dessert in Bayview" -- where the ladder
    widened past Bayview and said so -- came back with a
    `constraints_satisfied` score of 0.00 for the neighborhood it had openly
    announced it was leaving.
    """
    out: dict[int, set[str]] = {}
    for relaxation in relaxations or ():
        name = _RELAXED_CONSTRAINT.get(relaxation.step)
        if name is not None:
            out.setdefault(relaxation.slot, set()).add(name)
    return out


def constraints_satisfied(
    itinerary: Itinerary, relaxed_by_slot: Mapping[int, set[str]] | None = None
) -> float:
    """Fraction of expressed constraints that the produced stops actually
    satisfy. Looked up via places_raw so we use authoritative DB values, not
    what the pipeline claimed.

    Only constraints the user actually expressed are scored; unset ones are
    not penalized. Returns 1.0 if no constraints were expressed.

    `relaxed_by_slot` names, per slot, the constraints the relaxation ladder
    already reported giving up on. Those are skipped rather than scored as
    zero -- see `relaxed_constraints_by_slot`. The default of None keeps the
    offline scorer (`itinerary_violations`) behaving exactly as before, since
    it has no retrieval result to hand in."""
    if not itinerary.stops:
        return 1.0
    c = itinerary.constraints
    expressed: list[str] = []
    if c.price_level_max is not None:
        expressed.append("price_level_max")
    if c.min_rating is not None:
        expressed.append("min_rating")
    if c.min_user_rating_count is not None:
        expressed.append("min_user_rating_count")
    want_neighborhood: str | None = None
    if c.neighborhood:
        expressed.append("neighborhood")
        want_neighborhood = c.neighborhood.lower()
    if not expressed:
        return 1.0

    pids = [s.place_id for s in itinerary.stops]
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT place_id,
                   price_level_rank(price_level) AS price_rank,
                   rating, user_rating_count,
                   neighborhood_of(source_json) AS neighborhood,
                   formatted_address
              FROM places_raw
             WHERE place_id = ANY(%s)
            """,
            [pids],
        )
        rows = {row["place_id"]: row for row in cur.fetchall()}

    satisfied = 0
    total = 0
    for stop in itinerary.stops:
        row = rows.get(stop.place_id)
        if row is None:
            # Hallucinated place_ids are scored separately; here we just skip.
            continue
        already_reported = (relaxed_by_slot or {}).get(stop.slot, set())
        for con in expressed:
            if con in already_reported:
                # Neither satisfied nor total: the ladder told the user it
                # loosened this one, so it is out of scope for this score
                # rather than a failure of it.
                continue
            total += 1
            if con == "price_level_max":
                pr = row["price_rank"]
                if pr is None or pr <= c.price_level_max:
                    satisfied += 1
            elif con == "min_rating":
                r = row["rating"]
                # Missing rating data passes — we can't fault what we can't measure.
                if r is None or r >= c.min_rating:
                    satisfied += 1
            elif con == "min_user_rating_count":
                cnt = row["user_rating_count"]
                if cnt is None or cnt >= c.min_user_rating_count:
                    satisfied += 1
            elif con == "neighborhood" and want_neighborhood is not None:
                hood = (row["neighborhood"] or "").lower()
                addr = (row["formatted_address"] or "").lower()
                if hood == want_neighborhood or want_neighborhood in addr:
                    satisfied += 1
    if total == 0:
        return 1.0
    return satisfied / total


def _category_score(itinerary: Itinerary, *, strict: bool) -> float | None:
    """Per-slot category score, shared by both offline scorers.

    Indexed by `stop.slot`, NOT by position. They are the same thing until the
    relaxation ladder drops a slot, after which a positional read compares a
    surviving stop against the DROPPED slot's request: a two-slot request whose
    slot 0 was dropped scored 0.0 -- a total category failure -- for an
    itinerary whose one bar sits correctly in slot 1, and which
    `category_mismatched_slots` passes cleanly. That is the same defect the
    runtime guard was fixed for in phase 04; these two kept the old reading,
    and phase 05 made them load-bearing by gating the e2e layer on them.

    A slot whose requested category cannot be interpreted is SKIPPED, again as
    the guard skips it. `attraction` and `other` name no family and are two of
    the six categories `parse` can emit, so without this "an art museum
    tomorrow afternoon, then get coffee" -- the Asian Art Museum followed by a
    coffee shop -- scored 0.5 on both scorers.

    Length mismatches still dilute: the denominator counts every requested slot
    AND every committed stop, so the pipeline cannot game the score by over- or
    under-committing. Abstains only when NOTHING was measurable, because a
    score computed over no evidence is not a clean sheet.
    """
    requested = itinerary.constraints.requested_primary_types
    if not requested:
        return 1.0
    rule = category_matches_strict if strict else category_matches
    measured = 0
    matches = 0
    unreadable = 0
    for stop in itinerary.stops:
        if not 0 <= stop.slot < len(requested):
            continue  # `slot_in_spec` reports this; do not blame it twice
        want = requested[stop.slot]
        if not _is_interpretable(want, strict=strict):
            unreadable += 1
            continue
        measured += 1
        if rule(want, stop):
            matches += 1
    if measured == 0:
        return None
    return (matches + unreadable) / max(len(requested), len(itinerary.stops))


def category_compliance(itinerary: Itinerary) -> float | None:
    """Per-slot category match between requested slots and committed stops.

    Abstains (returns None) when there are zero committed stops. Decisiveness
    failure already has its own hard-gated signal elsewhere in the eval
    pipeline; a zero-stop run carries no category-compliance signal and must
    not score as a perfect 1.0, which would inflate medians for
    decisiveness-failing providers. None propagates cleanly — callers must
    filter `if score is not None` before aggregating (`itinerary_violations`
    treats None as "abstained, not a violation"). This guard fires BEFORE the
    empty-requested guard below.

    Returns 1.0 when the user did not name category slots
    (`itinerary.constraints.requested_primary_types` is empty). The scorer
    only fires when the user gave structured slot info.

    Otherwise: for each index i in range(min(len(requested), len(stops))), a
    "match" requires both family_of(requested[i]) and family_of(stop[i].
    primary_type) to be non-None and equal. primary_type=None on a stop is
    a strict mismatch (we can't measure but we can't pass — mirrors the
    geographic_coherence "score what we can measure" precedent toward the
    strict end).

    Score = matches / max(len(requested), len(stops)). Length mismatches
    dilute the score so the pipeline can't game it by over- or under-
    committing stops. (Considered alternative: abstain on length mismatch —
    rejected because it would let a run commit zero stops or extra stops and
    still score 1.0, defeating the scorer's purpose.)

    Pure function of itinerary: no DB access. Cannot be broken by DB outages.
    """
    if not itinerary.stops:
        return None  # abstain — zero-stop runs carry no category signal; excluded from aggregation
    return _category_score(itinerary, strict=False)


def category_compliance_strict(itinerary: Itinerary) -> float | None:
    """Strict per-slot category match between requested keywords and stops.

    Pure function of itinerary: no DB access. Returns 1.0 when the user named
    no category slots and fail-opens with 1.0 when no stops were committed.
    Mapped cuisine keywords use exact Title Case primary_type membership;
    everything else falls back to the same family comparison
    `category_compliance` uses, so strict scoring is never *worse* than family
    scoring for requests outside the lookup table.

    Abstains (None) when no slot's category can be interpreted at all, for the
    same reason `category_compliance` does. The return type widened from
    `float` to `float | None` to say so; `itinerary_violations` and
    `_scalar` both already treat None as "abstained, not a violation".
    """
    requested = itinerary.constraints.requested_primary_types
    if not requested:
        return 1.0
    if not itinerary.stops:
        return 1.0
    return _category_score(itinerary, strict=True)


def is_rationale_aligned(stop: Stop) -> bool:
    """Per-stop rationale-alignment rule.

    Public so a future repair step can identify the offending stop using the
    same rule `rationale_stop_alignment` scores with, rather than duplicating
    the interpretation of "aligned" in two places.

    Returns True iff the stop's rationale contains either (a) the stop's name
    (case-insensitive substring) or (b) at least one keyword from the family
    derived from `family_of(stop.primary_type)` via `_FAMILY_KEYWORDS`. Returns
    False for empty / None rationale, for None primary_type with no name match,
    or when neither path fires.
    """
    rationale_lower = stop.rationale.lower() if stop.rationale else ""
    if not rationale_lower:
        return False
    if stop.name and stop.name.lower() in rationale_lower:
        return True
    family = family_of(stop.primary_type)
    if family is None:
        return False
    keywords = _FAMILY_KEYWORDS.get(family, frozenset())
    return any(kw in rationale_lower for kw in keywords)


def rationale_stop_alignment(itinerary: Itinerary) -> float:
    """Per-stop rationale-to-stop alignment.

    For each stop, a "match" is the boolean returned by `is_rationale_aligned`:
    either (a) the stop's name appears in its rationale (case-insensitive
    substring) or (b) at least one keyword from the stop's family appears in
    the rationale (also case-insensitive substring).

    Score = matches / len(stops). Empty stops returns 1.0 (fail-open).

    Catches two failure modes:
    - Rationale drift after an edit (a rewritten rationale that talks about a
      different stop or no specific place).
    - Placeholder bleed from candidate-substitution repair: v1's swap logic
      set a stub rationale "Walking-distance alternative for {closed_stop.
      name}". That string names the CLOSED stop, not the replacement, and
      contains no family keyword — so this scorer returns 0.0 for any stop
      that still carries the placeholder when committed. v2's port of that
      substitution logic lands in `app/pipeline/repair.py` (phase 04); the
      failure mode this check guards against is unchanged.

    Pure function of itinerary: no DB access. Cannot be broken by DB outages.

    Per-stop logic lives in `is_rationale_aligned` so it stays single-sourced
    between this scorer and any future caller that needs the same rule.
    """
    if not itinerary.stops:
        return 1.0
    matches = sum(1 for stop in itinerary.stops if is_rationale_aligned(stop))
    return matches / len(itinerary.stops)


def itinerary_violations(
    itinerary: Itinerary, relaxations: list[Relaxation] | None = None
) -> list[str]:
    """Return the list of check names that fell below their threshold.

    `relaxations` is optional and does the same job it does in `validate`: a
    compromise the ladder reported to the user is out of scope for
    `constraints_satisfied` rather than a failure of it. Offline callers that
    have the retrieval result should pass it; the default keeps the original
    signature working.

    Fails open on DB errors: if a check that needs DB access can't reach the
    database, it is skipped rather than treated as a violation. In v1 this ran
    inside the agent's revision loop, so failing open just meant one critique
    pass was blind — the loop (or a human reviewer) could still catch a bad
    itinerary downstream. In v2 this function IS the runtime guard sitting
    directly in front of the response; there is no loop after it. Failing
    open here means a DB outage ships an unvalidated itinerary rather than
    blocking the request. That tradeoff (availability over strictness) is
    inherited unchanged from v1 — whether v2 should instead fail closed for
    a subset of checks (e.g. no_hallucinated_place_ids) is a phase-04
    decision, not one made by this port.
    """
    failed: list[str] = []

    def _try(name: str, fn: Callable[[Itinerary], float | None]) -> None:
        try:
            score = fn(itinerary)
        except Exception as e:  # noqa: BLE001
            _log.warning("itinerary check %s failed; skipping: %s", name, e)
            return
        if score is None:
            # Scorer abstained (e.g. category_compliance on zero-stop runs).
            # Abstain = no signal = no violation. Do not append to failed.
            return
        if score < CRITIQUE_THRESHOLDS[name]:
            failed.append(name)

    # Order matters: hallucinated_place_ids comes first because every other
    # check assumes the place_ids are real. Stop count comes next because a
    # partially rejected commit is not a complete itinerary even if every
    # committed place is individually valid.
    _try("no_hallucinated_place_ids", no_hallucinated_place_ids)
    _try("stop_count_satisfied", stop_count_satisfied)
    _try("category_compliance", category_compliance)
    _try("category_compliance_strict", category_compliance_strict)
    _try("temporal_coherence", temporal_coherence)
    _try("geographic_coherence", geographic_coherence)
    _try("walking_budget_respected", walking_budget_respected)
    relaxed_by_slot = relaxed_constraints_by_slot(relaxations)
    _try("constraints_satisfied", lambda it: constraints_satisfied(it, relaxed_by_slot))
    _try("rationale_stop_alignment", rationale_stop_alignment)
    return failed


# ---------------------------------------------------------------------------
# Phase 04: the runtime guard.
#
# `itinerary_violations` above stays as the offline eval entry point (nine
# scores, one flat list of names, fail-open throughout — v1's behavior). What
# the request path calls is `validate()` below, which differs in three ways
# the phase-04 spec asked for:
#
#   1. hallucinated place_ids are redefined as "not in the candidate lists we
#      handed the composer". That is strictly stronger than v1's "resolves in
#      places_raw" — a real SF restaurant we never offered is still a
#      fabrication — and it removes a database round-trip from the guard.
#   2. every violation carries the SLOT it belongs to, so `repair` can pull a
#      substitute from that slot's candidate list instead of guessing.
#   3. failure modes are split rather than uniformly fail-open. See
#      `ValidationResult`.
# ---------------------------------------------------------------------------

# What the user is told when a DB-backed check could not run. Phrased as a
# limit on what we verified, not as an internal error: "could not reach the
# database" is not information a diner can act on.
_UNVERIFIED_CAVEAT: dict[str, str] = {
    "temporal_coherence": (
        "I could not confirm opening hours just now, so please check before you set out."
    ),
    "constraints_satisfied": (
        "I could not re-check price and rating against our records for this itinerary."
    ),
}

# Said when we know a stop is shut but not WHICH one. The slotless violation
# that results is unrepairable and undroppable by construction, so the stop
# ships; the only honest thing left is to say so. Same fail-open-but-loudly
# rule the DB-backed checks follow everywhere else.
_UNATTRIBUTED_CLOSURE_CAVEAT = (
    "One of these places looks closed at the time you would arrive and I could not "
    "work out which, so please check opening hours before you set out."
)


class ValidationResult(BaseModel):
    """What the guard found, split by what the caller should do about it.

    `violations` drive repair. `caveats` do not: there is nothing to repair
    about a database being unreachable, and letting one trigger the bounded
    compose retry would spend an LLM call to re-learn that Postgres is still
    down. They ride the `done` event instead, alongside the retrieval
    relaxations, so the honesty story is the same in both directions: anything
    we could not do, we say.
    """

    violations: list[Violation] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    unverified_checks: list[str] = Field(
        default_factory=list,
        description="DB-backed checks that could not run. Parallel to `caveats`.",
    )

    @property
    def ok(self) -> bool:
        return not self.violations


def candidate_place_ids(candidates: Mapping[int, list[Candidate]]) -> set[str]:
    """Every place_id the composer was allowed to choose from, across all slots."""
    return {c.place_id for hits in candidates.values() for c in hits}


def hallucinated_stops(
    itinerary: Itinerary, candidates: Mapping[int, list[Candidate]]
) -> list[Stop]:
    """Stops whose place_id was never offered to the composer.

    Membership is checked across ALL slots, not per slot, because the rule the
    plan states is "appeared in the candidate lists it was given". Putting a
    real, offered place in the wrong slot is a category-compliance problem;
    calling it a hallucination would misreport it and send repair after the
    wrong fix.
    """
    allowed = candidate_place_ids(candidates)
    return [s for s in itinerary.stops if s.place_id not in allowed]


def category_mismatched_slots(itinerary: Itinerary, *, strict: bool = False) -> list[int]:
    """Slots whose committed stop is the wrong kind of place.

    Indexes `requested_primary_types` by `stop.slot` rather than by position.
    They are the same thing until the relaxation ladder drops a slot, after
    which a positional read compares a surviving stop against the *dropped*
    slot's request and blames the wrong slot. `parse` sets
    `requested_primary_types` from `spec.slots`, so slot i is always entry i.
    """
    requested = itinerary.constraints.requested_primary_types
    if not requested:
        return []
    rule = category_matches_strict if strict else category_matches
    mismatched: list[int] = []
    for stop in itinerary.stops:
        if not 0 <= stop.slot < len(requested):
            continue  # slot_in_spec reports this; do not blame it twice
        want = requested[stop.slot]
        if not _is_interpretable(want, strict=strict):
            # We cannot tell what was asked for, so we cannot say the stop is
            # wrong. Abstaining is the honest reading; blaming the stop would
            # make every unrecognised category a permanent false violation
            # that `repair` can never clear.
            continue
        if not rule(want, stop):
            mismatched.append(stop.slot)
    return mismatched


def _is_interpretable(requested_type: str, *, strict: bool) -> bool:
    """Can we turn this requested category into something checkable at all?

    Strict scoring can also work from `_STRICT_TYPE_KEYWORDS`, so a cuisine
    word like "omakase" is checkable strictly even though it names no family.
    """
    if strict and requested_type.lower() in _STRICT_TYPE_KEYWORDS:
        return True
    return family_for_request(requested_type) is not None


def _primary_type_at(itinerary: Itinerary, slot: int) -> str | None:
    for stop in itinerary.stops:
        if stop.slot == slot:
            return stop.primary_type
    return None


def validate(
    itinerary: Itinerary,
    spec: PlanSpec,
    candidates: Mapping[int, list[Candidate]],
    unfilled_slots: list[int] | None = None,
    relaxations: list[Relaxation] | None = None,
) -> ValidationResult:
    """The runtime guard, run once between compose and retime.

    `unfilled_slots` is not in the phase-04 spec's signature and is needed:
    when the relaxation ladder honestly drops a slot it has already told the
    user so, and counting that same gap again as a `stop_count_satisfied`
    violation would send `repair` looking for a stop that provably does not
    exist. Decision logged in PROGRESS.md.

    `relaxations` is the same rule applied to the other half of the ladder's
    output, added in phase 05: a neighborhood or price ceiling the ladder
    openly loosened must not come back as a `constraints_satisfied` violation
    for the compromise the user has already been told about.
    """
    dropped = set(unfilled_slots or ())
    relaxed_by_slot = relaxed_constraints_by_slot(relaxations)
    violations: list[Violation] = []
    caveats: list[str] = []
    unverified: list[str] = []

    # --- pure checks: fail CLOSED -------------------------------------------
    # A raise here is a bug in this module, not an environmental problem, and
    # swallowing it would ship an itinerary nothing actually checked.

    def _closed(name: str, run: Callable[[], list[Violation]]) -> None:
        try:
            violations.extend(run())
        except Exception as e:  # noqa: BLE001 - deliberately converted to a violation
            _log.exception("pure check %s raised; failing closed", name)
            violations.append(
                Violation(check=name, detail=f"check could not be evaluated: {e}")
            )

    def _hallucinated() -> list[Violation]:
        return [
            Violation(
                check="no_hallucinated_place_ids",
                slot=stop.slot,
                detail=(
                    f"place_id {stop.place_id!r} was not in any candidate list "
                    f"given to the composer"
                ),
            )
            for stop in hallucinated_stops(itinerary, candidates)
        ]

    def _stop_count() -> list[Violation]:
        requested = itinerary.constraints.num_stops
        if requested is None:
            return []
        # Slots the ladder gave up on are already reported as relaxations.
        expected = requested - len({s for s in dropped if s < requested})
        if len(itinerary.stops) == expected:
            return []
        return [
            Violation(
                check="stop_count_satisfied",
                detail=f"expected {expected} stops, got {len(itinerary.stops)}",
            )
        ]

    def _category(name: str, *, strict: bool) -> Callable[[], list[Violation]]:
        def run() -> list[Violation]:
            requested = itinerary.constraints.requested_primary_types
            return [
                Violation(
                    check=name,
                    slot=slot,
                    detail=(
                        f"slot {slot} asked for {requested[slot]!r}, got "
                        f"{_primary_type_at(itinerary, slot)!r}"
                    ),
                )
                for slot in category_mismatched_slots(itinerary, strict=strict)
            ]

        return run

    def _rationale() -> list[Violation]:
        return [
            Violation(
                check="rationale_stop_alignment",
                slot=stop.slot,
                detail=f"rationale does not describe {stop.name!r}",
            )
            for stop in itinerary.stops
            if not is_rationale_aligned(stop)
        ]

    def _scalar(name: str, fn: Callable[[Itinerary], float | None]) -> Callable[[], list[Violation]]:
        """Wrap a whole-itinerary scorer that has no single offending slot."""

        def run() -> list[Violation]:
            score = fn(itinerary)
            if score is None or score >= CRITIQUE_THRESHOLDS[name]:
                return []
            return [Violation(check=name, detail=f"score {score:.2f} below threshold")]

        return run

    def _slot_exists() -> list[Violation]:
        """A stop pinned to a slot the plan never had is unattributable.

        `repair` would have no candidate list to substitute from, and the
        frontend would render it against nothing.
        """
        known = {slot.index for slot in spec.slots}
        return [
            Violation(
                check="slot_in_spec",
                slot=stop.slot,
                detail=f"slot {stop.slot} is not one of the {len(known)} planned slots",
            )
            for stop in itinerary.stops
            if stop.slot not in known
        ]

    def _pinned_slots_untouched() -> list[Violation]:
        """Refinement turns must leave the slots the user did not mention alone.

        This is the surviving half of v1's `refinement_minimal_edit`: the part
        that is a hard rule rather than an eval-harness score. `parse` sets
        `keep_place_id` on every slot the user did not ask to change, and the
        composer is told to honor it — but told is not enforced.
        """
        out: list[Violation] = []
        by_slot = {stop.slot: stop for stop in itinerary.stops}
        for slot in spec.slots:
            if slot.keep_place_id is None or slot.index in dropped:
                continue
            stop = by_slot.get(slot.index)
            if stop is None or stop.place_id != slot.keep_place_id:
                out.append(
                    Violation(
                        check="pinned_slot_changed",
                        slot=slot.index,
                        detail=(
                            f"slot {slot.index} was pinned to {slot.keep_place_id!r} but "
                            f"came back as {stop.place_id if stop else None!r}"
                        ),
                    )
                )
        return out

    _closed("no_hallucinated_place_ids", _hallucinated)
    _closed("slot_in_spec", _slot_exists)
    _closed("pinned_slot_changed", _pinned_slots_untouched)
    _closed("stop_count_satisfied", _stop_count)
    _closed("category_compliance", _category("category_compliance", strict=False))
    _closed("category_compliance_strict", _category("category_compliance_strict", strict=True))
    _closed("geographic_coherence", _scalar("geographic_coherence", geographic_coherence))
    _closed(
        "walking_budget_respected", _scalar("walking_budget_respected", walking_budget_respected)
    )
    _closed("rationale_stop_alignment", _rationale)

    # --- DB-backed checks: fail OPEN, but never silently --------------------
    # Resolved as module globals at call time so tests (and any future
    # instrumentation) can substitute them, and so the pair stays visible here
    # rather than hiding behind a name lookup.
    db_backed: list[tuple[str, Callable[[Itinerary], float | None]]] = [
        ("temporal_coherence", temporal_coherence),
        # Wrapped rather than passed bare so the ladder's already-reported
        # compromises reach it. The name is still looked up in module globals
        # at call time, so substituting it in a test works exactly as before.
        ("constraints_satisfied", lambda it: constraints_satisfied(it, relaxed_by_slot)),
    ]
    for name, fn in db_backed:
        try:
            score = fn(itinerary)
        except Exception as e:  # noqa: BLE001 - availability over strictness, loudly
            _log.warning("db-backed check %s could not run: %s", name, e)
            unverified.append(name)
            caveats.append(_UNVERIFIED_CAVEAT[name])
            continue
        if score is None or score >= CRITIQUE_THRESHOLDS[name]:
            continue
        if name == "temporal_coherence":
            # Attribute it to the stops that are actually shut. Without this
            # the violation carries slot=None, and BOTH `repair` and the
            # drop rule skip slotless violations -- so a closed venue could
            # never be substituted and could never be dropped, which is most
            # of what those two exist for. Found by a cross-AI review.
            try:
                shut = closed_at_arrival(itinerary.stops)
            except Exception:  # noqa: BLE001 - fall back to the itinerary-wide form
                _log.warning("could not attribute a closure to a stop", exc_info=True)
                shut = []
            if shut:
                violations.extend(
                    Violation(
                        check=name,
                        slot=stop.slot,
                        detail=f"{stop.name} is closed at {stop.arrival_time:%H:%M}",
                    )
                    for stop in shut
                )
                continue
            # The score already told us something is shut, and attribution
            # just failed. The slotless violation below cannot be repaired or
            # dropped, so the closed venue ships either way -- say so rather
            # than let it through in silence. Found by a cross-AI review.
            caveats.append(_UNATTRIBUTED_CLOSURE_CAVEAT)
        violations.append(Violation(check=name, detail=f"score {score:.2f} below threshold"))

    return ValidationResult(violations=violations, caveats=caveats, unverified_checks=unverified)
