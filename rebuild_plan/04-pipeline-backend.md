# 04 — Pipeline backend (the core rewrite)

**Goal:** Replace the tool-loop agent with a deterministic pipeline serving `/chat` over
SSE: **parse → retrieve → compose → validate/repair → retime**. Two LLM calls per request
typical; composer constrained to server-provided candidates; no LangChain, no adapters,
no revision loop.

**Prereqs:** Phase 03 merged. Executor: read this whole file, then expand each task into
a TDD micro-plan at execution time (test → fail → implement → pass → commit). Enter plan
mode first only if reality conflicts with this spec.

## Interfaces (`app/pipeline/models.py`) — the contract every task shares

```python
from datetime import datetime
from pydantic import BaseModel

class SlotSpec(BaseModel):
    index: int                      # 0-based position in the itinerary
    category: str                   # "restaurant" | "bar" | "cafe" | "dessert" | "attraction" | ...
    query_text: str                 # what to embed, e.g. "omakase sushi dinner"
    price_max: int | None = None    # 1-4, from price_level_rank scale

class PlanSpec(BaseModel):
    neighborhood: str | None
    num_stops: int
    start_time: datetime            # resolved to absolute; "now" injected server-side (v1 date-hallucination lesson, PR #93)
    walking_budget_min: int | None
    slots: list[SlotSpec]

class Candidate(BaseModel):
    place_id: str
    name: str
    primary_type: str
    rating: float | None
    price_level: int | None
    lat: float
    lng: float
    open_at_target: bool            # precomputed via place_is_open at the slot's ETA
    walk_min_from_prev: float | None  # haversine estimate; real routing happens in retime
    summary: str | None             # editorial_summary, truncated ~200 chars

class Stop(BaseModel):
    slot: int
    place_id: str
    arrival_time: datetime
    rationale: str                  # one sentence, grounded in Candidate fields

class Itinerary(BaseModel):
    stops: list[Stop]
    narrative: str                  # the user-facing prose reply

class Violation(BaseModel):
    check: str                      # e.g. "hallucinated_place_id", "closed_at_arrival"
    slot: int | None
    detail: str

class Relaxation(BaseModel):
    slot: int
    step: str                       # "radius" | "specificity" | "price" | "slot_dropped"
    detail: str                     # user-facing: "widened beyond the Mission to ~1.2km"

class RetrievalResult(BaseModel):
    candidates: dict[int, list[Candidate]]
    relaxations: list[Relaxation]   # empty on a clean retrieval
    unfilled_slots: list[int]       # slots with no viable candidate even fully relaxed
```

## Pipeline functions (exact signatures; one module each)

```python
# app/pipeline/parse.py — LLM call #1 (structured output)
async def parse_request(message: str, prior: Itinerary | None, now: datetime) -> PlanSpec: ...
# Uses openai client.chat.completions.parse(response_format=PlanSpec-shaped schema).
# Refinement turns: prior itinerary present + message like "make stop 2 cheaper" →
# PlanSpec that reuses prior stops' categories, marks only the target slot changed
# (add field: SlotSpec.keep_place_id: str | None — set for untouched slots).

# app/pipeline/retrieve.py — NO LLM; parallel per slot
async def retrieve_candidates(spec: PlanSpec) -> RetrievalResult: ...
# Rules (this replaces the agent's tool-choice reasoning):
#   slot 0: vector search (embed query_text) + neighborhood/category/price filters
#   slot n>0: nearby-search anchored on slot n-1's top candidate area + category filter,
#             FALLBACK to vector search if <5 viable nearby
#   All slots run concurrently via asyncio.gather; embeddings for all slots batched
#   into ONE OpenAI embeddings call (input=[...]).
#   Viability pre-filter IN SQL/code before the LLM ever sees candidates:
#   open at ETA, within price_max, business_status=OPERATIONAL. Return top 8/slot.
#   If a slot yields < MIN_CANDIDATES (3), run the relaxation ladder below.

# app/pipeline/compose.py — LLM call #2 (structured output, streamed)
async def compose_itinerary(spec, candidates, *, stream_cb) -> Itinerary: ...
# Prompt = compact candidate tables (id, name, type, rating, price, open?, walk-min,
# summary) + hard rule: choose place_id ONLY from these lists; honor keep_place_id slots
# verbatim. stream_cb receives narrative deltas for SSE passthrough.

# app/pipeline/validate.py — ported checks, pure functions
def validate(it: Itinerary, spec: PlanSpec, candidates: dict[int, list[Candidate]]) -> list[Violation]: ...
# Port from v1 checks.py: hallucinated ids (now = "id not in provided candidates"),
# stop count, category compliance, temporal coherence, geographic coherence/walking
# budget, constraints, rationale alignment, minimal-edit (refinement turns).

# app/pipeline/repair.py — deterministic first, LLM only as last resort
def repair(it, violations, candidates) -> tuple[Itinerary, list[Violation]]: ...
# Substitution: replace a violating stop with the next viable candidate from ITS slot
# list (v1 swap.py core logic). Only if substitution can't clear a violation, caller may
# make ONE bounded compose retry with violations appended; then ship with caveats
# (never loop).

# app/pipeline/retime.py
async def retime(it: Itinerary) -> Itinerary: ...
# One Google Directions call chaining real walking legs → corrected arrival_times
# (port v1 route_legs). Failure = keep haversine estimates, non-fatal.
```

## Constraint relaxation ladder (added 2026-08-05 — the one thing the agent loop did for free)

A tool-loop agent could flail its way out of an over-constrained query: loosen something,
search again, repeat. A pipeline gets no such behavior for free, and real city queries
over-constrain constantly ("vegan omakase in Bayview under $30"). Without this, the pipeline
returns an empty or 2-stop itinerary and looks broken. **This is required, not optional.**

Applied **per slot**, inside `retrieve_candidates`, only when a slot has
`< MIN_CANDIDATES (3)` viable results. Steps run in this fixed order, stopping as soon as the
slot clears the threshold:

| # | Step | What changes | Why this order |
|---|---|---|---|
| 1 | `radius` | widen the geographic ring: neighborhood → ~1km → ~2.5km → city-wide | cheapest to the user's intent; people accept walking further |
| 2 | `specificity` | soften `query_text` toward its parent concept ("omakase sushi dinner" → "sushi dinner" → "dinner"); re-embed | vector search degrades gracefully; still the right *kind* of place |
| 3 | `price` | `price_max + 1`, **one level only, never more** | changes what the user can actually afford — loud caveat required |
| 4 | `slot_dropped` | give up on the slot; return a shorter itinerary | honest short answer beats a fabricated stop |

**Never relaxed, at any step:** `open_at_target`, `business_status = OPERATIONAL`, and any
explicit dietary constraint (vegan, halal, gluten-free). Relaxing those doesn't return an
approximate answer, it returns a useless or actively wrong one. A closed restaurant is not a
weaker match, it's a bad recommendation. Dietary constraints are a safety issue, not a preference.

**Every relaxation is recorded and surfaced.** Each step appends a `Relaxation` with
user-facing `detail` text; these ride the `done` event's `caveats` and the composer is told
about them so the narrative can say "I looked a bit beyond the Mission" rather than silently
returning the wrong neighborhood. Silent relaxation is the failure mode to design against —
it is exactly what makes a retrieval system feel like it's lying.

If slot 0 is still unfilled after step 4, the request fails honestly: no itinerary, an
`error`-adjacent `done` with a plain explanation of what couldn't be satisfied. Never emit a
fabricated or empty-shell itinerary.

## HTTP contract (`app/main.py`)

`POST /chat` → `text/event-stream` (SSE over POST — frontend uses fetch + ReadableStream,
not EventSource). Request body (compatible spirit with v1): `{message, history,
conversation_state}` where `conversation_state` is the serialized prior `Itinerary | null`
(opaque to the client, round-tripped verbatim).

Events, in order:
```
event: phase      data: {"phase": "parsing" | "retrieving" | "composing" | "validating" | "routing"}
event: candidates data: {"slot": 0, "places": [{place_id, name, lat, lng}, ...]}   # as each slot resolves; map can render immediately
event: delta      data: {"text": "..."}                                            # composer narrative tokens
event: narrative_replaced data: {"text": "..."}                          # the streamed prose is superseded; replace it
event: itinerary  data: {Itinerary JSON + per-stop display fields + booking urls}
event: done       data: {"conversation_state": "...", "caveats": [...]}
event: error      data: {"detail": "..."}                                          # terminal
```

Also keep a non-streaming `POST /chat/sync` returning the final JSON (for tests/evals).

## Model config (replaces MLflow)

`configs/model.yaml`:
```yaml
parse:   {provider: openai, model: gpt-4o-mini, temperature: 1.0}
compose: {provider: openai, model: gpt-4o-mini, temperature: 1.0}
```
**Superseded — the checked-in default is `gpt-5.4-mini`**, chosen by benchmark (see "The
model was chosen by measurement" below). `gpt-4o-mini` misses p50 and `gpt-4.1-nano` fails
the refinement turn. Do not "correct" `configs/model.yaml` back to match this snippet.
Env overrides: `LLM_PROVIDER`, `LLM_MODEL` apply to both stages. One tiny factory
(`app/llm.py`, <60 loc): returns an `AsyncOpenAI` client + model name; provider `openai`
only in this phase — the interface (messages in, parsed pydantic out) is what keeps other
providers pluggable later. **No per-provider adapter framework. YAGNI.**

## Task order (each = branch-internal commits, TDD)

- [x] **1.** `models.py` + serialization round-trip tests.
- [x] **2.** `retrieve.py` (pure-SQL parts first, embed batching second) — test against the Oracle DB
  with recorded fixtures for the embedding call. This de-risks the phase: retrieval quality
  is the product.
- [x] **2b.** Relaxation ladder in `retrieve.py`, returning `RetrievalResult`. TDD it with
  deliberately unsatisfiable specs against the real corpus. Tests must cover, at minimum:
  a clean retrieval emits **zero** relaxations; each ladder step fires in isolation and in
  order; `price` never relaxes more than one level; `open_at_target`, `business_status`, and
  dietary constraints are **never** relaxed at any step; an unsatisfiable slot 0 produces an
  honest failure rather than an empty itinerary; every applied relaxation reaches the `done`
  event's `caveats`. Assert on the emitted `Relaxation` list, not just the candidate counts —
  a relaxation that works but isn't reported is the bug this whole section exists to prevent.
- [x] **3.** `parse.py` with schema-forced output; tests use a stubbed client (respx or a
  fake) + 5 recorded real transcripts committed as fixtures.
- [x] **4.** `validate.py` port + table-driven tests (steal v1's check test cases).
- [x] **5.** `repair.py` substitution + tests (violating stop → next viable; unrepairable →
  caveat).
- [x] **6.** `compose.py` incl. streaming callback; fake-client tests assert
  candidates-only selection is *validated*, not assumed.
- [x] **7.** `retime.py` port + recorded-response test.
- [x] **8.** `main.py` SSE orchestration + `/chat/sync`; e2e test with all LLM calls faked
  asserting the full event sequence.
- [~] **9.** Live smoke (real keys, **4** queries: one ordinary, one refinement turn, one
  deliberately over-constrained that must trigger the ladder, one impossible that must fail
  honestly): record latency + LLM-call count. Target: **≤3 LLM calls, p50 < 6s end-to-end,
  first SSE event < 1s.** The over-constrained query must return a usable itinerary *with*
  caveats naming what was relaxed; the impossible one must return no itinerary and say why.
  **`[~]` because the p50 target is currently missed** — all four behavioural checks pass on
  every run, but p50 sits at 6.10-6.45s. Measured, not waived; see below.
- [x] **10.** `user_query_log` insert as a background task (port v1 behavior). PR.

## Live smoke results (2026-08-05, real keys, real corpus, real model)

`uv run python scripts/smoke_chat.py --queries 4`, against a real uvicorn (not the
in-process ASGI transport, which buffers and cannot measure TTFB).

| query | llm_calls | ttfb | total | outcome |
|---|---|---|---|---|
| ordinary | 2 | 0.24s | ~4.4s | 2 stops, no violations |
| refinement | 2 | 0.01s | 4.52s | kept the pinned stop, changed the other |
| over-constrained | 2 | 0.01s | 4.05s | 1 stop **with** caveats naming the relaxation |
| impossible | 3 | 0.01s | 6.01s | **no itinerary**, explains why |

| target | result |
|---|---|
| <= 3 LLM calls | **3** max, 2 typical ✅ |
| first SSE event < 1s | **0.25s** worst ✅ |
| p50 < 6s end-to-end | **4.05-4.64s** over five runs ✅ |

**All four checks passed and every target was met.**

### Re-measured 2026-08-06 after the third review: p50 now MISSED ❌

The same harness on the shipping commit reports **p50 6.10 / 6.29 / 6.45s over three runs**.
All four behavioural checks still pass on every run; ttfb 0.24-0.31s and the call budget are
unchanged. The target itself is **not** being relaxed, and the number is not being reported as
green.

It is provider drift, not the phase-04 code, and that was established by measurement rather
than by argument:

| what was measured | p50 |
|---|---|
| `554ae09` (pre-review-3), recorded 2026-08-05 | 4.05-4.99s |
| `554ae09`, **re-run 2026-08-06**, identical code | 5.60 / 5.87 / 6.21 / 8.45s |
| `5991653` (shipping), 2026-08-06 | 6.10 / 6.29 / 6.45s |

Interleaved A/B pairs run back to back on the same afternoon put the post-fix code **ahead**
of the pre-fix code twice (base 6.21 vs head 5.52; base 8.45 vs head 5.24), and the LLM call
count per query is byte-identical across every run (2, 3, 2, 3). A ~1.5s upward shift on
unchanged code is the whole story; the review-3 fixes add no model calls and no network work.

Accepted for now (user's call, 2026-08-06): ship it and record the number. The levers when it
matters are the frontend's own streaming — the first SSE frame still lands in ~0.25s, so the
user sees progress long before the total — and caching. Both belong to phases 06/07, not here.
`scripts/smoke_chat.py` correctly still **exits 1** on this; that is the harness working.

### The model was chosen by measurement, not by default

The first passing run used `gpt-4o-mini` and missed p50 at 6.44s. A breakdown showed
~93% of a request is provider latency on two sequential calls that cannot be
parallelised (parse 1.8-2.6s, compose 2.8-3.7s, retrieval 0.4-0.9s, everything else
0.05s), so the only honest levers were a different model or a worse answer.

Benchmarked on the four smoke queries:

| model | p50 | outcome |
|---|---|---|
| `gpt-4o-mini` | 6.44s | all pass, misses the target |
| `gpt-4.1-nano` | 5.19s | **FAILS the refinement turn** |
| `gpt-5.4-mini` | 3.97-4.99s | all pass, over three runs |
| `gpt-5-mini` / `gpt-5-nano` | 27-40s per request | reasoning models; disqualified |

`gpt-4.1-nano` is fast but did not reliably mark which slot to keep, so a refinement
silently changed nothing. Speed is worth nothing if the refinement turn breaks.
`gpt-5.4-mini` is now the checked-in default. This is exactly the swap v2's config
was built for: one line of YAML, no code change, because there is no registry and no
adapter layer.

## Verification

```bash
uv run pytest tests/ -v                          # green
uv run ruff check . && uv run mypy app/
# Live smoke (needs .env keys):
uv run python scripts/smoke_chat.py --queries 3   # written in task 9; prints per-request: llm_calls, ttfb, total_s, violations
grep -rE "langchain|langgraph|mlflow" app/        # no matches
```

**Exit criteria:** tests green; live smoke hits the latency/call-count targets; refinement
turn changes only the targeted slot; the over-constrained query returns an itinerary whose
caveats name every relaxation applied, and the impossible query returns no itinerary with a
plain explanation. PR with smoke output pasted.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/04-pipeline-backend.md`.
> Execute phase 04 task-by-task with strict TDD; the Interfaces section is the contract —
> don't drift from those signatures without logging a decision in PROGRESS.md. Use Sonnet
> subagents for test-writing volume; you own compose.py and main.py yourself. Stop and
> show me the live smoke numbers before opening the PR.
