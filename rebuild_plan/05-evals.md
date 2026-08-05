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
    retrieval_golden.yaml      # ~30 cases: {query_text, category, neighborhood, expected_place_ids (any-of), k}
    compose_scenarios.yaml     # ~15 cases: frozen PlanSpec + frozen candidates JSON → expectations
    e2e_scenarios.yaml         # ~10 cases: raw user messages incl. 2 refinement multi-turns
  run_retrieval.py             # deterministic; needs DB + embedding key only
  run_compose.py               # 1 LLM call per case (cheap)
  run_e2e.py                   # full pipeline over HTTP, live keys
  gates.yaml                   # thresholds (below)
  results/                     # committed JSONL, one file per run: {git_sha, date, scores}
```

## The three layers

- [ ] **1. Retrieval evals** (deterministic, free after embeddings): for each golden case,
  call `retrieve_candidates` and score **hit@5 / recall@k** against expected ids. This is
  where v1's populated-metric work carries over conceptually. Build
  `retrieval_golden.yaml` by mining v1's `user_query_log` (now on the Oracle box) for the ~30 most
  common demand patterns + hand-verify expected ids with SQL.
  Gate: `hit@5 >= 0.8` on the golden set.

- [ ] **2. Compose evals** (1 LLM call/case ≈ $0.01 total): frozen candidates in →
  `compose_itinerary` → run `validate()` on the result. Scores = per-check pass rates +
  `chose_only_provided_ids` (must be 1.0 — it's validated server-side, this asserts the
  *model* rarely needs repair) + `minimal_edit` on refinement cases.
  Gate: all deterministic checks ≥ 0.9 mean pass rate over 3 runs.

- [ ] **3. E2E evals** (~10 live requests): `POST /chat/sync`, score with the same
  `validate()` checks + latency + llm_call_count.
  Gates: `committed_rate = 1.0` (pipeline always returns an itinerary — decisiveness is
  now structural, not a model behavior to gate!), `p50 latency < 6s`, `llm_calls <= 3`.

- [ ] **4. `evals/check_gates.py`** — reads newest results JSONL vs `gates.yaml`, exit 1 on
  breach. Wire into Makefile (`make eval`) and CI as a manual/nightly job (layer 1 runs
  on every PR — it's free; layers 2–3 on demand).

- [ ] **5. Run all three, commit the first results JSONL as the baseline. PR.**

## Verification

```bash
uv run python evals/run_retrieval.py && uv run python evals/check_gates.py --layer retrieval
uv run python evals/run_compose.py   && uv run python evals/check_gates.py --layer compose
uv run python evals/run_e2e.py       && uv run python evals/check_gates.py --layer e2e
ls evals/results/*.jsonl   # baseline committed
```

**Exit criteria:** all gates pass (or documented in PROGRESS.md decisions with a why +
follow-up), baseline JSONL committed. Note for the course write-up: the v1→v2 latency and
llm_call_count comparison from this data is your headline MLOps result.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/05-evals.md`. Execute
> phase 05. Mine `user_query_log` on the Oracle box for the retrieval golden set and show me the
> proposed 30 cases before freezing them. Layers 2–3 spend real API money — tell me the
> estimated cost before running, then run.
