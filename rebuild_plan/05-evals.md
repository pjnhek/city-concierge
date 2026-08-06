# 05 — Evals (black-box, stage-level, cheap)

**Goal:** Replace v1's tightly-coupled eval harness (in-process graph imports, prod-threading
replication, subprocess matrix) with evals that test the pipeline **at its public seams**:
each stage as a function, plus a small end-to-end set over HTTP. Results are committed
JSONL — no MLflow.

**Prereqs:** Phase 04 merged. Can run in parallel with phase 06.

**Design rule:** an eval may import `app.pipeline.*` public functions and `POST /chat/sync`
— never internal state dicts, never message-construction internals. If an eval needs a
private hook, that's a design smell in the pipeline; fix the pipeline.

## Structure

```
evals/
  fixtures/
    retrieval_golden.yaml            # 32 authored cases + their `reference` predicates
    retrieval_golden_expected.yaml   # GENERATED: the frozen reference sets
    compose_scenarios.yaml           # 16 authored scenarios
    compose_frozen.yaml              # GENERATED: real retrieval, frozen per scenario
    e2e_scenarios.yaml               # 14 requests over 3 splits, incl. 2 refinement turns
  reference.py / scenarios.py        # fixture loading + the reference-set SQL
  honesty.py                         # relaxation_reported, both halves
  common.py                          # results JSONL shape, shared by all runners
  freeze_golden.py / freeze_compose.py
  run_retrieval.py                   # deterministic; DB + embedding key only
  run_compose.py                     # 1 LLM call per scenario per run
  run_e2e.py                         # full pipeline over HTTP, live keys
  check_gates.py / gates.yaml
  results/                           # committed JSONL: header {git_sha, date, scores} + cases
  README.md                          # why each metric cannot pass by accident
```

**Two fixtures per layer, one authored and one generated.** A human writes the
cases and the reasoning; `make eval-freeze` writes the snapshot. Regenerating
is a deliberate step with a reviewable diff, so "the expected answers changed"
and "the pipeline got worse" can never arrive as the same number.

**Run as modules, not as files:** `uv run python -m evals.run_retrieval`. `-m`
is what puts the repo root on `sys.path` without a `sys.path` hack, and
`evals` is deliberately not in the wheel's packages so eval code never ships.

## The three layers

- [x] **1. Retrieval evals** (deterministic, free after embeddings): for each golden case,
  call `retrieve_candidates` and score **hit@5 / recall@k** against expected ids. This is
  where v1's populated-metric work carries over conceptually.
  Gate: `hit@5 >= 0.8` on the golden set.

  **Golden-set source — corrected 2026-08-05.** The original plan said to mine
  `user_query_log` for the ~30 most common real demand patterns. **That table is empty**
  (`count(*) = 0`, 24 kB, verified during phase 01) — it was never populated in v1, so
  there is no observed query distribution to inherit. Build the golden set instead from:
  1. the v1 eval scenarios (`configs/eval_matrix*.yaml` in the v1 repo) as the seed, and
  2. coverage of the real `places_raw` distribution — sample across neighborhood, cuisine,
     and price band so the set exercises the corpus rather than one dense pocket of it.

  Hand-verify expected ids with SQL either way. **Say plainly in the eval writeup that these
  queries are authored, not observed** — an authored golden set is legitimate, silently
  presenting it as real user demand is not.

- [~] **2. Compose evals** (1 LLM call/case ≈ $0.01 total): frozen candidates in →
  `compose_itinerary` → run `validate()` on the result. Scores = per-check pass rates +
  `chose_only_provided_ids` (must be 1.0 — it's validated server-side, this asserts the
  *model* rarely needs repair) + `minimal_edit` on refinement cases.
  Gate: all deterministic checks ≥ 0.9 mean pass rate over 3 runs.

- [x] **3. E2E evals** (~10 live requests): `POST /chat/sync`, score with the same
  `validate()` checks + latency + llm_call_count.
  Gates: `committed_rate = 1.0` (pipeline always returns an itinerary — decisiveness is
  now structural, not a model behavior to gate!), `p50 latency < 6s`, `llm_calls <= 3`.

  **Caveat:** `committed_rate = 1.0` is only honest if unsatisfiable queries are excluded
  from it. Phase 04's ladder deliberately returns *no* itinerary for a genuinely impossible
  request, and that is correct behavior, not a failure. Keep those cases in a separate
  `unsatisfiable` split gated on "returned no itinerary AND explained why".

- [x] **3b. Relaxation honesty** (deterministic, free): a small split of over-constrained
  queries run through `/chat/sync`. Two scores:
  - `relaxation_reported` — every `Relaxation` the pipeline applied appears in the response
    caveats. **Gate: 1.0.** A silent relaxation is the system lying about what it searched.
  - `relaxation_restraint` — fraction of *ordinary* golden-set queries that trigger zero
    relaxations. **Gate: ≥ 0.9.** If the ladder fires constantly on reasonable queries, the
    base retrieval is too narrow and the ladder is masking it rather than rescuing it.

  These two pull against each other on purpose: the first stops the system hiding what it
  did, the second stops it papering over bad retrieval.

- [x] **4. `evals/check_gates.py`** — reads newest results JSONL vs `gates.yaml`, exit 1 on
  breach. Wire into Makefile (`make eval`) and CI as a manual/nightly job (layer 1 runs
  on every PR — it's free; layers 2–3 on demand).

- [x] **5. Run all three, commit the first results JSONL as the baseline. PR.**

## Verification

```bash
make eval-retrieval && uv run python -m evals.check_gates --layer retrieval
make eval-compose   && uv run python -m evals.check_gates --layer compose
make eval-e2e       && uv run python -m evals.check_gates --layer e2e
make eval           # all three plus every gate
ls evals/results/*.jsonl   # baseline committed
```

All three need `DATABASE_URL` and a real `OPENAI_API_KEY`. They are
deliberately NOT part of `make check`, which has to stay runnable with
neither.

**Exit criteria:** all gates pass (or documented in PROGRESS.md decisions with a why +
follow-up), baseline JSONL committed. Note for the course write-up: the v1→v2 latency and
llm_call_count comparison from this data is your headline MLOps result.

## Outcome (2026-08-06)

Every gate passes except two, both in layer 2 and both the same measurement:
`check.geographic_coherence` and `check.walking_budget_respected` at **0.769
against 0.900**. That is the direct, expected consequence of a product call
taken during this phase — the walking budget is now *reported* when it is
exceeded, and deliberately not *enforced*, because enforcing it means deriving
slot radii from the remaining budget, which is a retrieval redesign rather than
an eval. Task 2 stays `[~]`. Follow-up and full reasoning: PROGRESS.md's
decisions log, 2026-08-06. The same two checks score 0.929 in layer 3, where
requests name a neighborhood and candidates stay close; layer 2's scenario set
deliberately includes city-wide requests, which is where the composer's
disregard for the budget shows up.

**These evals were worth writing.** Layers 1-3 found **six** defects in
phase-04 code, every one confirmed against the live pipeline before it was
touched, and none of them findable by the 591 tests that were already green.
The headline: a request naming no neighborhood was answered from a 1 km ring
around the corpus centroid — 82 of 5,855 places — silently.

**And the harness needed the same scrutiny as the code it grades.** The
cross-AI review returned seven findings, all real; FOUR were in `evals/`
itself, including a `check.temporal_coherence` of 1.000 that was measuring
nothing (the runner validated before seeding arrival times) and a
`constraints_satisfied` of 0.929 that was an artefact of the runner not passing
`relaxations` to `validate`. `tests/unit/test_evals_scoring.py` exists because
of that round.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/05-evals.md`. Execute
> phase 05. Mine `user_query_log` on the Oracle box for the retrieval golden set and show me the
> proposed 30 cases before freezing them. Layers 2–3 spend real API money — tell me the
> estimated cost before running, then run.
