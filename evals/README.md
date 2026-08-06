# Evals

Black-box, stage-level, cheap. Every eval calls a public seam: an
`app.pipeline.*` function or `POST /chat/sync`. None reaches into internal
state. Where one needed a seam that did not exist, the pipeline grew the seam
(`compose.propose_itinerary`, `PipelineResult.relaxations`) rather than the
eval growing a private hook.

Results are committed JSONL. No MLflow, no tracking server, no registry.

```bash
make eval-retrieval   # layer 1: free, deterministic
make eval-compose     # layer 2: 48 model calls
make eval-e2e         # layer 3: 14 live requests
make eval-gates       # thresholds; exit 1 on breach
make eval             # all of the above
```

All three need `DATABASE_URL` and a real `OPENAI_API_KEY`. They are **not** part
of `make check`, which must stay runnable with neither.

## The three layers

| | what it isolates | cost | gates |
|---|---|---|---|
| `run_retrieval` | vector search + the relaxation ladder, 32 golden cases | one batched embedding per case (~free) | `hit_at_5 >= 0.8`, `relaxation_restraint >= 0.9` |
| `run_compose` | the composer alone, against frozen candidates | 16 scenarios x 3 runs | `chose_only_provided_ids = 1.0`, every `check.*` `>= 0.9` |
| `run_e2e` | everything, over HTTP, real model | 14 requests | `committed_rate = 1.0`, `relaxation_reported = 1.0`, `max_llm_calls <= 3` |

A full run of all three is well under $0.50 at the configured model.

## The golden set is authored, not observed

The original plan said to mine the ~30 most common real query patterns from
`user_query_log`. **That table is empty** — `count(*) = 0`, verified in phase
01; it was never populated in v1. There is no observed demand distribution to
inherit, and no number produced by these evals may be presented as one.

What the set is instead: v1's `configs/eval_queries.yaml` as the seed, spread
deliberately across the corpus's own distribution — 15 neighborhoods plus a
city-wide split, all four category families plus the no-family path, three
price bands, a rating floor, a dietary requirement, morning through late night.
Authored golden sets are legitimate. Presenting one as real user demand is not.

## Why each metric cannot pass by accident

The failure mode this directory is most exposed to is a metric that reads 1.0
because nothing could have made it read anything else. Three specific defences:

**`hit_at_5` is not scored against the retriever.** A case's `reference` block
says, in the schema's own vocabulary, what a human thinks the query means
("ramen" means `Ramen Restaurant` or `Japanese Restaurant`).
`evals/reference.py` turns that into SQL over `place_documents`. The structural
gate — quality floors, opening hours at `start_time`, price, neighborhood,
category family — is deliberately *shared* with production, because scoring
retrieval against rows it was never allowed to return measures nothing. The
*semantics* are deliberately *not* shared: routing them through
`family_for_request` would let a mis-mapped family move both sides together and
cancel out.

**`chose_only_provided_ids` is measured before hydration.** `compose.hydrate`
drops an unoffered `place_id` before anything downstream can see it, so this
score read on the hydrated itinerary is 1.0 by construction and says nothing
about the prompt. `propose_itinerary` exists so the model's raw picks are
observable at a public seam, rather than the eval keeping a second copy of the
compose call — which is how v1's harness drifted from production twice.

**`relaxation_reported` has two halves that are checked differently.** Half one
asks whether every `Relaxation` the pipeline reported has a caveat telling the
user. On its own that is nearly structural: `run.py` emits one caveat per
relaxation unconditionally, so it is regression protection more than
measurement. Half two is the one with teeth: it takes every stop that actually
shipped, asks `places_raw` whether it breaks a stated constraint, and requires
a relaxation of the right kind for that slot. It reads DB truth about what
shipped against the prose the user got, so it catches a constraint abandoned
through *any* door, not only the ladder's.

**A check nothing could fail reports `n/a`, never 1.0.** `run_compose._can_fail`
decides, per scenario, whether a check was even live — fourteen of sixteen
scenarios have no pinned slot, so `pinned_slot_changed` would otherwise average
to a flawless score with the two that matter buried in it. `check_gates` treats
a gate that ran over zero cases as a breach for the same reason.

## The two frozen fixtures

`retrieval_golden_expected.yaml` and `compose_frozen.yaml` are generated
(`make eval-freeze`) and committed. Regenerating them is a deliberate step with
a reviewable diff, because "the expected answers changed" and "the pipeline got
worse" must not be able to arrive as the same number. `run_retrieval`
re-derives its reference sets every run and reports `golden_set_drift_cases`
rather than silently rescoring against a corpus that moved.

`start_time` is fixed and absolute (2026-08-12, a Wednesday). Opening hours are
keyed by day of week, so a fixed date makes every case reproducible forever.

## What these evals found

Layers 1 and 2 were written before any of it was known, and between them they
turned up four defects in phase-04 code, all confirmed against the live
pipeline. See `rebuild_plan/PROGRESS.md`'s decisions log for the full triage.
The headline: a request that named no neighborhood was being answered from a
1 km ring around the corpus centroid (82 of 5,855 places), silently — "I want
to see an art museum" returned an American restaurant with a narrative calling
it "a nice cultural feel".

## Running one case

Every runner takes `--only <substring>`:

```bash
uv run python -m evals.run_retrieval --only japantown
uv run python -m evals.run_compose --runs 1 --only refinement
uv run python -m evals.run_e2e --only unlocated
```

## CI

Not wired yet; that is phase 07. Layer 1 is the only one cheap enough to run on
every PR, and even it needs a database and an embedding key, so it is a
secrets-bearing job rather than a free one. Layers 2 and 3 belong on demand or
nightly.
