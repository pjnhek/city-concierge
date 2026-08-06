"""Layer 1: retrieval quality and ladder restraint. Deterministic, ~free.

    uv run python -m evals.run_retrieval

Every case goes through `retrieve_candidates`, the same function the request
path calls, so what is scored is the ladder's real output rather than a bare
vector query the pipeline never makes.

Three scores:

  hit_at_5            fraction of cases with at least one acceptable place in
                      the top 5 candidates. GATED.
  recall_at_k         how much of the reference set the candidate list covers,
                      capped at k because a list of 8 cannot contain 31 places.
                      Reported, not gated: it is a diagnosis for a hit@5 drop.
  relaxation_restraint fraction of cases the ladder left alone. GATED. If it
                      fires on ordinary queries the base retrieval is too
                      narrow and the ladder is papering over it, which the
                      caveats would then blame on the user's request.

Cost: one batched embedding call per case (a few tokens each), no model call.
Needs DATABASE_URL and OPENAI_API_KEY.
"""

from __future__ import annotations

import argparse
import asyncio

from app.pipeline.retrieve import retrieve_candidates
from evals.common import RunWriter, mean, print_scores
from evals.reference import GoldenCase, load_golden, resolve_reference

HIT_AT = 5


async def score_case(case: GoldenCase) -> dict:
    result = await retrieve_candidates(case.to_plan_spec())
    returned = [c.place_id for c in result.candidates.get(0, [])]
    expected = set(case.expected_place_ids)

    # Re-derive rather than trust the snapshot. A corpus that moved under a
    # frozen fixture shows up as a drift flag rather than as a mysterious
    # retrieval regression -- the two failures look identical in the score and
    # have completely different fixes.
    derived = set(await asyncio.to_thread(resolve_reference, case))

    hit = 1.0 if expected & set(returned[:HIT_AT]) else 0.0
    reachable = min(len(returned), len(expected))
    recall = len(expected & set(returned)) / reachable if reachable else 1.0

    return {
        "id": case.id,
        "tags": case.tags,
        "candidates": len(returned),
        "expected": len(expected),
        "hit_at_5": hit,
        "recall_at_k": recall,
        "relaxations": [r.step for r in result.relaxations],
        "relaxed": bool(result.relaxations),
        "unfilled": result.unfilled_slots,
        "golden_set_drift": sorted(expected ^ derived),
        "top_ids": returned[:HIT_AT],
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", default=None, help="substring filter on case id")
    args = parser.parse_args()

    cases = load_golden()
    if args.only:
        cases = [c for c in cases if args.only in c.id]
    if not cases:
        print("no cases matched")
        return 2

    writer = RunWriter(layer="retrieval", notes={"hit_at": HIT_AT})
    for case in cases:
        record = await score_case(case)
        writer.add(record)
        flag = "ok " if record["hit_at_5"] else "MISS"
        relaxed = ",".join(record["relaxations"]) or "-"
        print(
            f"[{flag}] {case.id:<36} recall={record['recall_at_k']:.2f} "
            f"n={record['candidates']}/{record['expected']:<3} relaxed={relaxed}"
        )

    drifted = [r["id"] for r in writer.records if r["golden_set_drift"]]
    scores = {
        "hit_at_5": mean([r["hit_at_5"] for r in writer.records]),
        "recall_at_k": mean([r["recall_at_k"] for r in writer.records]),
        "relaxation_restraint": mean(
            [0.0 if r["relaxed"] else 1.0 for r in writer.records]
        ),
        "cases": len(writer.records),
        "golden_set_drift_cases": len(drifted),
    }
    print_scores("retrieval", scores)
    if drifted:
        print(
            "\nGOLDEN SET DRIFT: the frozen expected ids no longer match what the\n"
            "corpus derives for: " + ", ".join(drifted) + "\n"
            "Re-run `make eval-freeze` and review the diff BEFORE reading the scores\n"
            "above as a retrieval regression."
        )
    print(f"\nwrote {writer.write(scores)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
