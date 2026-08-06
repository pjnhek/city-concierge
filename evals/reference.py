"""The golden set's cases, and how an "acceptable answer" is defined.

The reference set for a case is derived by STRUCTURED SQL over `places_raw`,
never by running the retriever. That distinction is the whole value of layer 1:
if the expected ids came out of the thing being scored, hit@5 would be a
tautology dressed as a measurement, and the corpus already taught this project
that a check which only looks like coverage is worse than none.

What is shared with production and what is not, deliberately:

  * The structural gate IS shared. A case's reference goes through
    `compile_filters` with the same quality floors, opening-hours predicate,
    price ceiling and neighborhood rule that `retrieve._base_filters` applies.
    Anything else would score retrieval against rows it was never allowed to
    return.
  * The SEMANTICS are NOT shared. Which `primary_type` values "ramen" means is
    written out by hand in the fixture, not resolved through
    `family_for_request`. That is the part under test: whether the embedding
    surfaces the right kind of place from inside the family the filter allows.
    Routing it through production's own category lookup would let a mis-mapped
    family move both sides together and cancel out.

`expected_place_ids` is frozen in the fixture as a reviewed snapshot, and every
runner re-derives it and reports any drift rather than silently rescoring
against a corpus that moved.
"""

from __future__ import annotations

from datetime import datetime

from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field, model_validator

from app.db import get_conn
from app.pipeline.filters import SearchFilters, compile_filters, family_for_request
from app.pipeline.models import PlanSpec, SlotSpec, UserConstraints
from app.pipeline.retrieve import VEGETARIAN_TERMS
from evals.common import load_fixture


class Reference(BaseModel):
    """What a human says this query means, in the schema's own vocabulary."""

    primary_types: list[str] = Field(default_factory=list)
    types_any: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _must_say_something(self) -> Reference:
        if not self.primary_types and not self.types_any:
            raise ValueError("a reference must name at least one primary_type or type")
        return self


class GoldenCase(BaseModel):
    """One retrieval case: a request, and the places that would answer it."""

    id: str
    query_text: str
    category: str
    start_time: datetime
    neighborhood: str | None = None
    price_max: int | None = Field(default=None, ge=0, le=4)
    min_rating: float | None = None
    dietary: list[str] = Field(default_factory=list)
    reference: Reference
    expected_place_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    def to_plan_spec(self) -> PlanSpec:
        """The single-slot spec `retrieve_candidates` is scored on.

        One slot per case on purpose. A multi-slot spec would fold the wave-2
        anchoring rules into the score, and then a hit@5 regression could mean
        either "the embedding got worse" or "the anchor moved" -- two different
        bugs behind one number. Multi-slot geography is scored end to end,
        where `geographic_coherence` can name it.
        """
        return PlanSpec(
            start_time=self.start_time,
            constraints=UserConstraints(
                neighborhood=self.neighborhood,
                min_rating=self.min_rating,
                num_stops=1,
                requested_primary_types=[self.category],
            ),
            slots=[
                SlotSpec(
                    index=0,
                    category=self.category,
                    query_text=self.query_text,
                    price_max=self.price_max,
                    dietary=self.dietary,
                )
            ],
        )

    def base_filters(self) -> SearchFilters:
        """Mirror of `retrieve._base_filters` + the un-relaxed rung's scope.

        Written out rather than imported because `_base_filters` is private and
        takes a spec/slot pair; the point here is the same STRUCTURAL gate, and
        `tests/unit/test_evals_reference.py` pins the two together so this
        cannot drift into scoring against rows retrieval never sees.
        """
        filters = SearchFilters(
            open_at=self.start_time,
            business_status="OPERATIONAL",
            min_rating=self.min_rating,
            price_level_max=self.price_max,
            neighborhood=self.neighborhood,
        )
        if any(term.lower() in VEGETARIAN_TERMS for term in self.dietary):
            filters = filters.model_copy(update={"serves_vegetarian": True})
        family = family_for_request(self.category)
        if family is not None:
            filters = filters.model_copy(update={"primary_type_family": family})
        return filters


def resolve_reference_rows(case: GoldenCase) -> list[dict]:
    """Every place that structurally answers this case, with review columns.

    Ordered by rating then review count so the list reads sensibly to a human
    freezing it; ordering has no effect on scoring, which is set membership.
    """
    where_fragment, params = compile_filters(case.base_filters())
    sql = f"""
        SELECT place_id, name, primary_type, rating, user_rating_count
          FROM place_documents
         WHERE (primary_type = ANY(%s) OR types && %s)
        {where_fragment}
         ORDER BY rating DESC NULLS LAST, user_rating_count DESC NULLS LAST
    """  # noqa: S608
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, [case.reference.primary_types, case.reference.types_any, *params])
        return [dict(row) for row in cur.fetchall()]


def resolve_reference(case: GoldenCase) -> list[str]:
    """The reference set as bare place_ids."""
    return [row["place_id"] for row in resolve_reference_rows(case)]


GOLDEN_FIXTURE = "retrieval_golden.yaml"
FROZEN_FIXTURE = "retrieval_golden_expected.yaml"


def load_golden() -> list[GoldenCase]:
    """The golden set, with each case's frozen expected ids attached.

    The two files are separate because one is written by a human and one by a
    machine. `retrieval_golden.yaml` carries the cases and the reasoning behind
    them, comments and all; `retrieval_golden_expected.yaml` is the reviewed
    snapshot that `freeze_golden.py` regenerates, so a `git diff` on it is
    exactly "what the corpus now says answers these questions". Writing the ids
    back into the authored file would strip its comments on every freeze.

    A case with no frozen entry is an error, not an empty expectation: a golden
    case nobody has frozen would score 0.0 forever and look like a retrieval
    regression.
    """
    cases = [GoldenCase(**raw) for raw in load_fixture(GOLDEN_FIXTURE)["cases"]]
    frozen = load_fixture(FROZEN_FIXTURE)["expected"]
    missing = [case.id for case in cases if case.id not in frozen]
    if missing:
        raise SystemExit(
            f"no frozen expected ids for {missing}; run `make eval-freeze` and review the diff"
        )
    return [
        case.model_copy(update={"expected_place_ids": list(frozen[case.id])})
        for case in cases
    ]
