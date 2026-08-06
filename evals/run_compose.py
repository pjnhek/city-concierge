"""Layer 2: what the composer does with a fixed set of options.

    uv run python -m evals.run_compose --runs 3

One model call per scenario per run, against frozen candidate lists, so the
only thing varying between runs is the model. Retrieval is not re-run and not
scored here; that is layer 1's job.

The two scores that could not be measured before phase 05:

  chose_only_provided_ids   the model named a place that was in SOME candidate
                            list. `hydrate` deletes an unoffered pick before
                            anything downstream sees it, so this is measured on
                            `propose_itinerary`'s raw output -- scoring the
                            hydrated itinerary would read 1.0 by construction
                            and say nothing about the prompt.
  chose_from_own_slot       stricter: the pick was offered for THAT slot. A
                            real place in the wrong slot is a different bug
                            from an invented one, and `hydrate` drops both.

Then the itinerary is hydrated and run through `validate()` -- the same
function the request path calls -- and each check's pass rate is the fraction
of scenarios that produced no violation of it. A check no scenario can fail is
reported as `n/a` rather than as a perfect score, because "nothing exercised
this" and "this passed" are not the same claim.

Cost: about 4k prompt tokens per call. 16 scenarios x 3 runs is well under
$0.10 at the configured model.
"""

from __future__ import annotations

import argparse
import asyncio

from app.config import get_model_config
from app.geo import seed_arrival_times
from app.pipeline.compose import hydrate, offered_candidate, propose_itinerary
from app.pipeline.validate import candidate_place_ids, validate
from evals.common import RunWriter, mean, print_scores
from evals.scenarios import FrozenScenario, load_frozen

# Every check `validate()` can emit. Listed here rather than derived from
# CRITIQUE_THRESHOLDS because the runtime guard emits two checks that have no
# threshold entry -- `slot_in_spec` and `pinned_slot_changed` -- and a scorer
# that silently ignored them would report a clean sheet while the pinned-slot
# rule was broken, which is the one thing the refinement scenarios exist for.
CHECKS: tuple[str, ...] = (
    "no_hallucinated_place_ids",
    "slot_in_spec",
    "pinned_slot_changed",
    "stop_count_satisfied",
    "category_compliance",
    "category_compliance_strict",
    "geographic_coherence",
    "walking_budget_respected",
    "rationale_stop_alignment",
    "temporal_coherence",
    "constraints_satisfied",
)


async def run_once(scenario: FrozenScenario, run: int) -> dict:
    proposal = await propose_itinerary(
        scenario.message,
        scenario.spec,
        scenario.candidates,
        relaxations=scenario.relaxations,
        unfilled_slots=scenario.unfilled_slots,
    )
    if proposal is None:
        # A refusal is a real outcome, not an exception to swallow. Scored as a
        # failure of every check rather than skipped, because a composer that
        # refuses has failed the request exactly as thoroughly as one that
        # invents a place.
        return {
            "id": scenario.id,
            "run": run,
            "refused": True,
            "picks": 0,
            "unoffered": [],
            "wrong_slot": [],
            "violations": list(CHECKS),
            "narrative_chars": 0,
        }

    offered_anywhere = candidate_place_ids(scenario.candidates)
    unoffered = [s.place_id for s in proposal.stops if s.place_id not in offered_anywhere]
    # An invented id counts here too. The two metrics are meant to nest --
    # "offered for its own slot" is strictly stronger than "offered at all" --
    # and excluding inventions broke that, so the STRICTER score could come
    # back higher than the looser one for the same proposal. Found by a
    # cross-AI review.
    wrong_slot = [
        s.place_id
        for s in proposal.stops
        if offered_candidate(s, scenario.candidates) is None
    ]

    itinerary = hydrate(proposal, scenario.spec, scenario.candidates)
    # Seed the arrival chain before validating, exactly as `run_pipeline` does.
    # Without it every stop reaches `validate` with `arrival_time=None`,
    # `temporal_coherence` short-circuits to 1.0 because it cannot check what
    # it does not know, and `check.temporal_coherence` reported a flawless
    # 1.000 while measuring nothing at all. Found by a cross-AI review; it is
    # the exact failure mode this harness's own README warns about.
    itinerary = itinerary.model_copy(
        update={"stops": seed_arrival_times(itinerary.stops, scenario.spec.start_time)}
    )
    result = validate(
        itinerary,
        scenario.spec,
        scenario.candidates,
        scenario.unfilled_slots,
        # The request path passes these; omitting them made the runner score a
        # compromise the ladder had already reported as a `constraints_satisfied`
        # violation, which production does not.
        scenario.relaxations,
    )
    return {
        "id": scenario.id,
        "run": run,
        "refused": False,
        "picks": len(proposal.stops),
        "stops": len(itinerary.stops),
        "unoffered": unoffered,
        "wrong_slot": wrong_slot,
        "violations": sorted({v.check for v in result.violations}),
        "caveats": result.caveats,
        "unverified_checks": result.unverified_checks,
        "narrative_chars": len(proposal.narrative),
    }


def _can_fail(check: str, scenario: FrozenScenario) -> bool:
    """Could this scenario have produced a violation of this check at all?

    Without this, a check nothing exercises averages to a flawless 1.0 and the
    gate passes on an absence of evidence. `pinned_slot_changed` is the sharp
    case: fourteen of sixteen scenarios have no pin, so it would read 1.0 even
    if the two that do were broken.
    """
    if check == "pinned_slot_changed":
        return any(slot.keep_place_id for slot in scenario.spec.slots)
    if check in {"category_compliance", "category_compliance_strict"}:
        return bool(scenario.spec.constraints.requested_primary_types)
    if check in {"geographic_coherence", "walking_budget_respected"}:
        return len(scenario.spec.slots) > 1
    if check == "constraints_satisfied":
        c = scenario.spec.constraints
        return any(
            v is not None
            for v in (c.price_level_max, c.min_rating, c.min_user_rating_count, c.neighborhood)
        )
    if check == "stop_count_satisfied":
        return scenario.spec.constraints.num_stops is not None
    return True


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs", type=int, default=3, help="repeats per scenario (the gate is a 3-run mean)"
    )
    parser.add_argument("--only", default=None, help="substring filter on scenario id")
    args = parser.parse_args()

    scenarios = load_frozen()
    if args.only:
        scenarios = [s for s in scenarios if args.only in s.id]
    if not scenarios:
        print("no scenarios matched")
        return 2

    model = get_model_config()
    writer = RunWriter(
        layer="compose",
        notes={"runs": args.runs, "model": model.model, "temperature": model.compose.temperature},
    )
    by_scenario = {s.id: s for s in scenarios}

    for run in range(1, args.runs + 1):
        print(f"\n--- run {run}/{args.runs} ---")
        records = await asyncio.gather(*(run_once(s, run) for s in scenarios))
        for record in records:
            writer.add(record)
            flags = []
            if record["refused"]:
                flags.append("REFUSED")
            if record["unoffered"]:
                flags.append(f"unoffered={len(record['unoffered'])}")
            if record["wrong_slot"]:
                flags.append(f"wrong_slot={len(record['wrong_slot'])}")
            flags += record["violations"]
            print(f"  {record['id']:<32} {' '.join(flags) or 'clean'}")

    scores: dict[str, float | int | str] = {
        "chose_only_provided_ids": mean(
            [0.0 if r["unoffered"] else 1.0 for r in writer.records]
        ),
        "chose_from_own_slot": mean(
            [0.0 if r["wrong_slot"] else 1.0 for r in writer.records]
        ),
        "answered": mean([0.0 if r["refused"] else 1.0 for r in writer.records]),
    }
    for check in CHECKS:
        exercised = [
            r for r in writer.records if _can_fail(check, by_scenario[r["id"]])
        ]
        scores[f"check.{check}"] = (
            mean([0.0 if check in r["violations"] else 1.0 for r in exercised])
            if exercised
            else "n/a"
        )
    scores["scenarios"] = len(scenarios)
    scores["observations"] = len(writer.records)

    print_scores(f"compose ({args.runs} runs x {len(scenarios)} scenarios)", scores)
    print(f"\nwrote {writer.write(scores)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
