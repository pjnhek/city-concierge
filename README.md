# City Concierge

**Ask for an evening out in San Francisco. Get a timed, walkable itinerary grounded in 5,855 real places — and an honest account of every compromise it had to make.**

> *"vegan dinner in the Mission around 7, then somewhere quieter for a drink"*
> → two stops, real walking times between them, booking links, and a caveat saying
> it had to look 1.2 km beyond the Mission to fill the second slot.

<!-- DEMO: replace this comment with the recording. See docs/demo.md for how it was made.
     ![City Concierge planning an evening](docs/demo.gif)
-->
![City Concierge planning an evening, streaming, then refining it](docs/demo.gif)

**Status:** the pipeline, evals and frontend are complete and green. The deployment is
built and verified locally but **not live** — it is waiting on Oracle A1 capacity, which
has been unavailable since the project started. See [Status](#status) for exactly what
that means.

---

## The interesting part: this is a rewrite, and the rewrite is the point

v1 was a LangGraph plan-act-critique agent loop with an MLflow model registry in the
request path. It worked, and it was the wrong shape: 3–8 sequential LLM calls per request,
latency nobody could predict, and failure modes that could only be debugged by reading a
transcript.

v2 replaces the loop with a **deterministic pipeline** and puts the model where it belongs
— extraction and prose — while everything checkable is enforced in code:

```
parse ──▶ retrieve ──▶ compose ──▶ validate ──▶ repair ──▶ retime
(LLM)     (parallel,    (LLM)      (pure code +  (no LLM)   (routing)
           no LLM)                  Postgres)
```

**Two LLM calls on the happy path, three at the hard ceiling.** Not a budget the model is
asked to respect — a structural property of the pipeline.

| | v1 | v2 |
|---|---|---|
| LLM calls / request | 3–8, unbounded | 2, hard cap of 3 |
| Orchestration | LangGraph agent loop | deterministic stages |
| Model registry in request path | MLflow | none (`configs/model.yaml`) |
| "Did it hallucinate a place?" | prompt asks it not to | rejected server-side |
| First visible output | after the whole loop | **0.25 s**, streamed |

## Three ideas worth stealing

**1. The model may not invent a place, and this is not enforced by prompting.**
The composer receives candidate lists and may only emit `place_id`s that appeared in them.
Anything else is dropped in `app/pipeline/validate.py` before the user sees it. A prompt
that says "only use the provided IDs" is a hope; this is a guarantee.

**2. Over-constrained requests get a relaxation ladder, not an empty result.**
"Vegan omakase in Bayview under $15" matches nothing. Rather than shrug, retrieval widens
along an explicit ladder — radius → specificity → price → drop the slot — and **every rung
it climbs becomes a caveat the user sees.** Opening hours, business status and dietary
requirements are structurally un-relaxable: they live in the base filter every rung shares,
so no code path can loosen them.

**3. The honesty surface is a feature, not an error state.**
When the plan is compromised, the UI says so: which stop was widened, which constraint
could not be verified, which slot was dropped. Caveats ship as user-facing text *and* as
structured `relaxations` a client can branch on, so nobody has to parse English.

## What the evals caught

A three-layer eval harness (retrieval / compose / end-to-end) with hard gates, run against
the real corpus. **It found six defects in code that 591 passing unit tests were green on.**
The worst one:

> A request naming no neighborhood was answered from a 1 km ring around the **corpus
> centroid** — 82 of 5,855 places, all in Mission Bay. "An art museum this afternoon, then
> coffee" returned an American restaurant on Illinois Street, with narrative prose
> explaining it "gives the outing a nice cultural feel." The corpus holds 197 museums and
> galleries; none were inside the ring. Retrieval hit its candidate floor, so the ladder
> never fired and no caveat was earned.
>
> Fixed: an anchor is now only ever somewhere the user actually named. **hit@5: 0.844 → 0.969.**

Every phase also went through an adversarial cross-AI review before merge, each finding
triaged against the code rather than implemented on reflex — findings that invented a
caller or a scenario were rejected with the evidence written down.

## Measured

Against 5,855 real places with real embeddings, `gpt-5.4-mini`:

| | Result | Target |
|---|---|---|
| p50 latency | **4.88 s** | < 6 s |
| Time to first streamed frame | **0.22 s** | < 1 s |
| LLM calls / request | **2** | ≤ 3 |
| End-to-end eval gates | **17 / 17 pass** | all |
| Tests | **678 backend + 123 frontend** | green |

One gate is deliberately **not** met and ships that way: the walking-budget check sits at
0.769 against a 0.900 threshold on city-wide requests. That is a recorded product decision
— report the overrun rather than enforce it — and the threshold was not lowered to hide it.
[The reasoning is written down.](rebuild_plan/PROGRESS.md)

## Stack

**Backend** · Python 3.12, FastAPI, SSE streaming, psycopg2, Pydantic v2, Alembic, `uv`
**Data** · Postgres 18 + pgvector (HNSW, iterative index scans), 5,855 places
**Models** · OpenAI SDK directly — structured outputs, no orchestration framework
**Frontend** · React 19, TypeScript, Vite, Tailwind v4, Vitest, Google Maps JS
**Infra** · Docker, Docker Compose, Caddy (auto-TLS), GitHub Actions, Terraform (OCI)

## Run it locally

```bash
# 1. Database — Postgres 18 + pgvector
docker run -d --name cc-pg -e POSTGRES_USER=cc -e POSTGRES_PASSWORD=localdev \
  -e POSTGRES_DB=city_concierge -p 127.0.0.1:5435:5432 \
  -v cc-pgdata:/var/lib/postgresql pgvector/pgvector:pg18

# 2. Backend on :8000
uv sync
cp .env.example .env          # add OPENAI_API_KEY
DATABASE_URL=postgresql://cc:localdev@127.0.0.1:5435/city_concierge make dev

# 3. Frontend on :5173
cd frontend && npm ci && npm run dev
```

Then open <http://localhost:5173>.

```bash
make check          # lint + typecheck + 678 tests + the no-legacy-deps guard
make eval-e2e       # the end-to-end eval layer (needs a DB and a real key)
```

## Layout

| Path | What lives there |
|---|---|
| `app/pipeline/` | the stages: parse, retrieve, compose, validate, repair, relax |
| `app/services/` | outbound: Google Routes v2, booking deep-links |
| `app/ratelimit.py` | per-IP and global daily spend caps |
| `evals/` | three eval layers, gates, and the frozen golden set |
| `frontend/src/` | React app — SSE client, streaming reducer, map |
| `deploy/` | Dockerfile, Compose, Caddyfile, deploy + provision scripts |
| `infra/` | Terraform for OCI |
| `rebuild_plan/` | the plan, and [`PROGRESS.md`](rebuild_plan/PROGRESS.md) — every decision, dated |

[`DESIGN.md`](DESIGN.md) covers the visual system; [`PRODUCT.md`](PRODUCT.md) covers what
the product promises and refuses to promise.

## Status

Phases 1 and 3–7 are complete and merged. Phases 0 and 2 — provisioning the box — are
blocked on Oracle A1 **"Out of host capacity,"** which is a hardware lottery in the region,
not a configuration problem. Every phase that depended only on software is done.

The deployment is written and verified as far as a laptop allows: the image builds on arm64
and runs non-root against the real corpus, `/health` answers through Caddy, and SSE was
measured **unbuffered** through the real proxy config (first frame 0.265 s, 48 frames over
5.91 s) — a check worth doing because a buffered stream turns a 0.2 s first frame into a
5 s blank screen while every other check still passes.

Not yet run, and labelled as such throughout: `terraform plan`/`import`, `deploy.sh` and
`provision.sh` end to end, TLS issuance, and the deployed smoke test.
