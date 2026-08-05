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
from collections.abc import Callable

from psycopg2.extras import RealDictCursor

from app.db import get_conn
from app.geo import haversine_m
from app.pipeline.filters import _PRIMARY_TYPE_FAMILIES, family_of
from app.pipeline.models import Itinerary, Stop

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

_STRICT_TYPE_KEYWORDS: dict[str, frozenset[str]] = {
    "omakase": frozenset({"Sushi Restaurant", "Japanese Restaurant", "Fine Dining Restaurant"}),
    "sushi": frozenset({"Sushi Restaurant", "Japanese Restaurant"}),
    "ramen": frozenset({"Ramen Restaurant", "Japanese Restaurant"}),
    "tacos": frozenset({"Mexican Restaurant", "Restaurant"}),
    "cocktails": frozenset({"Cocktail Bar", "Bar"}),
    "dessert": frozenset({"Dessert Shop", "Bakery", "Ice Cream Shop"}),
}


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


def temporal_coherence(itinerary: Itinerary) -> float:
    """1.0 iff every stop is open at its planned arrival_time per place_is_open.

    Stops without an arrival_time are skipped (we can't check what we don't
    know). Stops without hours data are treated as open (matches the SQL
    helper's empty-hours behavior — the retrieval filter would not have
    picked them on `must_be_open`).

    Coalesces all stops into one parametrized query via `unnest` so a 5-stop
    itinerary is one round-trip, not five."""
    checkable = [s for s in itinerary.stops if s.arrival_time is not None]
    if not checkable:
        return 1.0
    pids = [s.place_id for s in checkable]
    arrivals = [s.arrival_time for s in checkable]
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT pr.place_id,
                   place_is_open(pr.regular_opening_hours, t.arrival) AS is_open
              FROM unnest(%s::text[], %s::timestamptz[]) AS t(place_id, arrival)
              JOIN places_raw pr ON pr.place_id = t.place_id
            """,
            [pids, arrivals],
        )
        results = {row["place_id"]: bool(row["is_open"]) for row in cur.fetchall()}
    # Stops missing from the result (no row) treat as open per docstring.
    open_count = sum(1 for s in checkable if results.get(s.place_id, True))
    return open_count / len(checkable)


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


def constraints_satisfied(itinerary: Itinerary) -> float:
    """Fraction of expressed constraints that the produced stops actually
    satisfy. Looked up via places_raw so we use authoritative DB values, not
    what the pipeline claimed.

    Only constraints the user actually expressed are scored; unset ones are
    not penalized. Returns 1.0 if no constraints were expressed."""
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
        for con in expressed:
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
    requested = itinerary.constraints.requested_primary_types
    if not requested:
        return 1.0
    overlap = min(len(requested), len(itinerary.stops))
    denom = max(len(requested), len(itinerary.stops))
    matches = 0
    for i in range(overlap):
        want = family_of(requested[i])
        got = family_of(itinerary.stops[i].primary_type)
        if want is not None and got is not None and want == got:
            matches += 1
    return matches / denom


def category_compliance_strict(itinerary: Itinerary) -> float:
    """Strict per-slot category match between requested keywords and stops.

    Pure function of itinerary: no DB access. Abstains with 1.0 when the user
    did not name category slots and fail-opens with 1.0 when no stops were
    committed. Mapped keywords use exact Title Case primary_type membership;
    unmapped keywords fall back to the same family-level comparison used by
    category_compliance so strict scoring is never worse than family scoring
    for requests outside the lookup table.
    """
    requested = itinerary.constraints.requested_primary_types
    if not requested:
        return 1.0
    if not itinerary.stops:
        return 1.0
    overlap = min(len(requested), len(itinerary.stops))
    denom = max(len(requested), len(itinerary.stops))
    matches = 0
    for i in range(overlap):
        stop_primary_type = itinerary.stops[i].primary_type
        expected = _STRICT_TYPE_KEYWORDS.get(requested[i].lower())
        if expected is not None:
            if stop_primary_type in expected:
                matches += 1
            continue
        want = family_of(requested[i])
        got = family_of(stop_primary_type)
        if want is not None and got is not None and want == got:
            matches += 1
    return matches / denom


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


def itinerary_violations(itinerary: Itinerary) -> list[str]:
    """Return the list of check names that fell below their threshold.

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
    _try("constraints_satisfied", constraints_satisfied)
    _try("rationale_stop_alignment", rationale_stop_alignment)
    return failed
