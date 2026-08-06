"""Compose scenarios: the authored intent, and the frozen retrieval behind it.

Two files again, for the same reason as the golden set: `compose_scenarios.yaml`
is written by a human and explains itself, `compose_frozen.yaml` is regenerated
by `freeze_compose.py` and is the reviewable snapshot. Freezing the candidate
lists is what makes a three-run mean a measurement of the MODEL: retrieval is
held constant, so the only thing varying between runs is the one call under
test.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.pipeline.models import (
    Candidate,
    PlanSpec,
    Relaxation,
    SlotSpec,
    UserConstraints,
)
from evals.common import load_fixture

SCENARIO_FIXTURE = "compose_scenarios.yaml"
FROZEN_FIXTURE = "compose_frozen.yaml"


class ScenarioSlot(BaseModel):
    category: str
    query_text: str
    price_max: int | None = Field(default=None, ge=0, le=4)
    dietary: list[str] = Field(default_factory=list)


class Scenario(BaseModel):
    """One authored compose case. No place_ids: those come from retrieval."""

    id: str
    message: str
    start_time: datetime
    neighborhood: str | None = None
    price_level_max: int | None = Field(default=None, ge=0, le=4)
    min_rating: float | None = None
    walking_budget_m: int | None = None
    pin_slots: list[int] = Field(default_factory=list)
    slots: list[ScenarioSlot]
    notes: str = ""

    def to_plan_spec(self) -> PlanSpec:
        constraints = UserConstraints(
            neighborhood=self.neighborhood,
            price_level_max=self.price_level_max,
            min_rating=self.min_rating,
            num_stops=len(self.slots),
            # Same single-sourcing `parse.to_plan_spec` does, so
            # `category_mismatched_slots` can index it by slot.
            requested_primary_types=[slot.category for slot in self.slots],
        )
        if self.walking_budget_m is not None:
            constraints = constraints.model_copy(
                update={"walking_budget_m": self.walking_budget_m}
            )
        return PlanSpec(
            start_time=self.start_time,
            constraints=constraints,
            slots=[
                SlotSpec(
                    index=index,
                    category=slot.category,
                    query_text=slot.query_text,
                    # A slot that states no price inherits the trip's, exactly
                    # as `parse.to_plan_spec` does. Leaving it None here made
                    # the fixture diverge from production in a way that showed
                    # up as a composer failure: a "nothing fancy, under $$"
                    # scenario retrieved a $$$ bar for the slot that had not
                    # restated the ceiling, and `constraints_satisfied` -- which
                    # reads the TRIP ceiling -- flagged a stop the composer was
                    # never offered an alternative to.
                    price_max=slot.price_max if slot.price_max is not None else self.price_level_max,
                    dietary=slot.dietary,
                )
                for index, slot in enumerate(self.slots)
            ],
        )


class FrozenScenario(BaseModel):
    """An authored scenario plus the retrieval that was captured for it."""

    id: str
    message: str
    notes: str = ""
    spec: PlanSpec
    candidates: dict[int, list[Candidate]] = Field(default_factory=dict)
    relaxations: list[Relaxation] = Field(default_factory=list)
    unfilled_slots: list[int] = Field(default_factory=list)


def load_scenarios() -> list[Scenario]:
    return [Scenario(**raw) for raw in load_fixture(SCENARIO_FIXTURE)["scenarios"]]


def load_frozen() -> list[FrozenScenario]:
    """The frozen scenarios, in the authored file's order.

    Ordered by the authored file rather than by the frozen one so a reader
    following `compose_scenarios.yaml` sees results in the same sequence, and
    so a scenario added but not frozen is an error rather than a silent
    omission from the run.
    """
    frozen = load_fixture(FROZEN_FIXTURE)["scenarios"]
    scenarios = load_scenarios()
    missing = [s.id for s in scenarios if s.id not in frozen]
    if missing:
        raise SystemExit(
            f"no frozen candidates for {missing}; run `make eval-freeze` and review the diff"
        )
    return [FrozenScenario(**frozen[s.id]) for s in scenarios]
