# 07 — Deploy + CI on the Oracle box (all free tier)

**Goal:** v2 live on the internet with zero GCP, everything on the one A1 instance from
phase 02: Caddy terminating TLS and serving the built frontend, FastAPI behind it, Postgres
on localhost. CI on GitHub Actions. Then codify the box in Terraform.

**Prereqs:** Phase 02 (box + DB live). Phase 04 (backend deployable). Frontend needs phase 06.

## Topology

| Piece | Where | Caveat |
|---|---|---|
| Postgres 18 + pgvector | A1 box, Docker, bound to `127.0.0.1` | not internet-reachable by design |
| FastAPI backend | A1 box, Docker, same compose stack | reaches the DB over the Docker network |
| Frontend (static Vite build) | served by Caddy from the same box | same origin as the API, so **no CORS at all** |
| TLS + reverse proxy | Caddy, automatic Let's Encrypt | needs a real domain name |
| Backups | OCI Object Storage, nightly (phase 02) | verify restores quarterly |
| CI | GitHub Actions | free for public repos |

Same-origin is worth noticing: the old plan needed `CORSMiddleware` for a Vercel-to-Render
split. Serving both from one Caddy makes that whole class of problem disappear.

## Domain name (the one thing that is not free)

Caddy's automatic HTTPS needs a real hostname. Options:

- **A (recommended): buy a domain**, roughly $10-12/year (Cloudflare Registrar sells at
  cost). For a project you plan to show in interviews, a real URL is worth it.
- **B: free subdomain** via DuckDNS or similar. Works, gets a valid cert, looks like a
  hobby project in a URL bar.
- **C: no domain**, access by IP over plain HTTP. Fine while building, not for sharing.

Point an `A` record at the instance's public IP before configuring Caddy.

## Build strategy: build on the box

The A1 is **arm64**. GitHub Actions runners are x86, so building the image in CI means QEMU
emulation (slow) or a multi-arch buildx setup. For a solo project, skip all of it: the box
builds its own image.

Deploy is `git pull && docker compose up -d --build`. No registry, no cross-arch toolchain,
no image push. If this ever becomes a bottleneck, the upgrade path is GHCR plus a
`linux/arm64` buildx job, not a rewrite.

Watch for arm64 wheels during phase 03 dependency selection: `psycopg2-binary`, `pydantic`,
and the OpenAI SDK all have clean aarch64 builds, so this should be a non-issue, but a
dependency without an arm64 wheel will compile from source and be slow.

## Tasks

> **Status, 2026-08-06.** The A1 box still does not exist ("Out of host capacity"; the
> retry loop's session token expired at attempt 97 on 2026-08-05). Everything writable
> was written and everything verifiable on a laptop was verified. **Nothing is
> deployed.** Tasks needing the box are `[~]`, not `[x]`, and say why.

- [x] **1. Dockerfile** (backend): `python:3.12-slim`, uv install, non-root user,
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`. Verify locally on your Mac first
  (Apple Silicon is also arm64, so a local build is a real test of the target arch):
  `docker build -t ccv2 . && docker run --env-file .env -p 8000:8000 ccv2` then `/health`. Commit.

  Done, two-stage. **Verified on Apple Silicon**: builds, `uname -m` reports `aarch64`,
  runs as uid 10001, and `/health` returns `{"status":"ok","db":"ok"}` against the real
  5,855-place corpus. One uvicorn worker on purpose — `app/ratelimit.py` counts in
  process, and a second worker would double the effective daily cap without making
  anything faster on a box whose bottleneck is provider latency.

- [~] **2. Extend the compose stack** on the box with the `api` and `caddy` services. The API
  reaches the DB by service name, so no password crosses the network:

  Written as `deploy/docker-compose.yml`. `[~]` because it has **never run on the box**.
  It has run on a laptop: `deploy/docker-compose.local.yml` overrides the `db` service
  away and points the API at the existing local Postgres, which is how the Caddy rules
  below were verified against the real corpus. Two deviations from the sketch, both
  deliberate — the `pgdata` volume mounts at `/var/lib/postgresql`, **not**
  `/var/lib/postgresql/data` (PG18 stores its cluster in a major-version subdirectory
  and this image exits 1 on the old path; found in phase 03b), and neither `db` nor
  `api` publishes a host port, so Postgres is unreachable from outside the compose
  network and the un-TLS'd API is not sitting on the internet beside the one with a cert.

```yaml
  api:
    build: .
    restart: unless-stopped
    environment:
      DATABASE_URL: postgresql://cc:${POSTGRES_PASSWORD}@db:5432/city_concierge
      OPENAI_API_KEY: ${OPENAI_API_KEY}
      GOOGLE_DIRECTIONS_API_KEY: ${GOOGLE_DIRECTIONS_API_KEY}
      LLM_PROVIDER: ${LLM_PROVIDER}
      LLM_MODEL: ${LLM_MODEL}
    depends_on:
      db:
        condition: service_healthy

  caddy:
    image: caddy:2
    restart: unless-stopped
    ports: ["80:80", "443:443"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - ./frontend_dist:/srv:ro
      - caddy_data:/data
    depends_on: [api]
```

- [x] **3. Caddyfile** — static frontend at the root, API under `/api`, SPA fallback:

  Written as `deploy/Caddyfile`, and **the `/api` prefix below was not used.** The
  backend serves bare `/chat`, `/chat/sync` and `/health` (see `app/main.py`), so an
  `/api/*` route needs a path rewrite here, and `frontend/vite.config.ts` proxies the
  bare paths in development. Matching dev exactly is what lets `VITE_API_URL` stay empty
  and keeps the SSE stream same-origin, so CORS never enters the one code path whose
  failure mode is silence. Matcher is `path /chat /chat/* /health`.

  `flush_interval -1` is load-bearing and is the reason this task is `[x]` rather than
  `[~]`: `app/main.py` already sends `X-Accel-Buffering: no`, but that is a request to
  the proxy, not a guarantee. **Verified through the real Caddy config against the real
  corpus**: first SSE frame at **0.265s**, 48 frames spread across **5.91s**. Buffered,
  they would all have landed at the end and every other check would still have passed.
  Also verified: `/health` 200 through Caddy, SPA served at `/`, SPA fallback 200 on a
  deep link, security headers present, `Server` header removed.

  TLS itself is **unverified** — automatic HTTPS needs a real hostname pointed at a box
  that does not exist. `{$SITE_ADDRESS}` is `:80` until then, and setting it to a
  hostname is the only change needed.

```
your-domain.com {
  handle /api/* {
    reverse_proxy api:8000
  }
  handle {
    root * /srv
    try_files {path} /index.html
    file_server
  }
}
```

Verify TLS issued: `curl -sI https://your-domain.com | head -1`.

- [x] **4. Frontend build + place** (needs phase 06): `npm run build` produces `dist/`; copy
  or bind-mount it to `~/stack/frontend_dist`. `VITE_API_URL` is now just `/api` (same
  origin). `VITE_GOOGLE_MAPS_API_KEY` is a browser key, HTTP-referrer-restricted to your
  domain — it is client-visible by design and the referrer restriction is the actual control.

  Caddy bind-mounts `../frontend/dist` directly, so `git pull` + `npm run build` is the
  whole update path and there is no copy step to forget. **`VITE_API_URL` is empty, not
  `/api`** — same-origin, per task 3. Verified, because it is the kind of thing that is
  cheaper to check than to assume: shell-exported `VITE_` vars **do** reach
  `import.meta.env` and are baked into the bundle (probe values found in `dist/assets/*.js`),
  which is what lets `deploy.sh` build from `deploy/.env` with no `.env` file on the box.

  **The Maps key is the open trap.** `city-concierge-v2-browser` is still referrer-locked
  to `http://localhost:5173/*` only. The deployed origin must be added to it or the map
  falls back to the printed plate **silently** — that fallback is a designed state, so
  there is no console error and nothing looks broken. Cannot be done now: there is no
  deployed origin to add.

- [~] **5. Deploy script** `~/stack/deploy.sh`: `git -C ~/app pull && docker compose build api
  && docker compose up -d api && docker compose exec -T api alembic upgrade head`. Make it
  idempotent and safe to rerun.

  Written as `deploy/deploy.sh`, shellcheck-clean. `[~]` because it has never run end to
  end — that needs the box. Three deliberate changes from the sketch: it also builds the
  frontend (VITE\_ vars are baked in at build time, so a deploy that skips it ships stale
  configuration); migrations run via `docker compose run --rm api`, not `exec`, so the
  **first** deploy works when no api container exists yet; and it ends by curling
  `/health` **through Caddy** and grepping the SPA, then exits non-zero if either fails.
  A container can be `Up` while the app inside cannot reach Postgres, and a deploy script
  that reports success on container state is exactly how that ships.

- [~] **6. CI** (`.github/workflows/ci.yml`, one file, small): on PR → ruff + mypy +
  `pytest tests/` (unit, no live keys) + retrieval evals against the box's DB (repo secrets
  for an SSH tunnel or a read-only role) + frontend `npm test` + `npm run build`.
  Optionally on push to `main`: SSH to the box and run `deploy.sh` using a deploy key stored
  as a repo secret. Keep the deploy job separate and non-blocking.

  **The four PR jobs have now run for real on PR #5 and all four passed**
  (`backend` 25s, `frontend` 34s, `image` 21s, `scripts` 5s; `deploy` correctly skipped
  on its repo-variable gate). Still `[~]`, because two paths remain unexercised: the
  `deploy` job has never run, and **the retrieval evals are not wired in**: they need a reachable Postgres (blocked) and a real `OPENAI_API_KEY` in
  CI. Pointing them at a mock would make the gate worth nothing, so the workflow carries
  a comment saying what to add and when, rather than a green job that proves nothing.

  Five jobs: `backend` (ruff, mypy, pytest, no-legacy-deps), `frontend` (tsc, eslint,
  vitest, build), `image` (docker build — proves the Dockerfile resolves, does **not**
  prove arm64, which is verified on Apple Silicon instead), `scripts` (shellcheck over
  the deploy path), and `deploy`, which is gated on a repository variable
  `DEPLOY_ENABLED` and has therefore never run either.

- [x] **7. Rate limit `/chat`, and answer a refusal in the shape the frontend already
  expects.** Confirmed product decision, 2026-08-06: the deployment is capped to a bounded
  spend, because every turn spends the owner's OpenAI key and anyone holding the URL can
  spend it. The window (per IP, per day, or both) is still open; the wire contract is not:

  **Window decided 2026-08-06 (user's call): both.** `app/ratelimit.py`, 39 new tests.
  Per-IP (`CHAT_RATE_LIMIT_PER_IP_PER_DAY`, 20 in production) enforces fairness; the
  global ceiling (`CHAT_RATE_LIMIT_GLOBAL_PER_DAY`, 300) **is** the maximum daily bill.
  Per-IP alone is unbounded — the exposure is the cap times however many addresses turn
  up — and global alone lets the first visitor spend the whole day in minutes. A refused
  request counts against **neither**, so an address already over its own cap cannot drain
  the shared allowance by continuing to knock.

  Applied to `/chat/sync` as well as `/chat`: same pipeline, same spend, and capping only
  the door the browser uses would leave the cheaper one to the same key open.

  Two things worth keeping. **Both counters default to 0 (off)**, because
  `evals/run_e2e.py` and `scripts/smoke_chat.py` each fire 30+ requests at a real uvicorn
  from 127.0.0.1 — a default-on limiter would refuse a verification run and read as a
  pipeline regression. And **`X-Forwarded-For` is read last-entry-first**: Caddy appends
  the peer it saw, so the real client is rightmost and anything the visitor forged is
  pushed left. Taking `[0]`, which is the common shorthand, would let any visitor send a
  random address per request and never hit the cap. Verified through the real Caddy
  config: two requests with **different** forged addresses collapsed to the same real
  peer and the second was refused.

  | | |
  |---|---|
  | status | **429** |
  | `Retry-After` | seconds (`120`) or an HTTP-date. Optional, and worth sending: it is the only thing that can tell the visitor when to come back |
  | body | `{"detail": "..."}`, one sentence, user-facing. It is printed verbatim under the notice |

  The frontend (`frontend/src/api/chat.ts`) classifies 429 as `rate_limited` and renders it
  as a house notice with a live countdown, held shut until the deadline — a designed answer,
  never an error. A `Retry-After` beyond six hours is ignored as unusable. Nothing else needs
  to change on the client. A limiter that answers 503, or 429 with a validation-shaped body,
  gets the generic fault register instead and wastes the state that already exists.

  Contract verified on the wire, in the container, through Caddy: **429**, `Retry-After`
  in seconds to the next UTC midnight (floored at 1 — `Retry-After: 0` reads as "retry
  now", which is the opposite of a refusal), body `{"detail": "<one sentence>"}` with
  `detail` a **string**, never the list a FastAPI 422 puts there.

- [~] **8. Smoke the deployed stack** from a phone on cellular (not your laptop, not your
  wifi): open the URL, send a query, get an itinerary with map and route. Record timings in
  `PROGRESS.md` — the whole point of this topology is that there is no cold start to excuse.
  Two states to check on the same trip, because both are one-line fixes on the box and
  invisible from a laptop: the map (a browser key referrer-locked to `localhost:5173` refuses
  on the deployed hostname, and the app falls back to the printed plate saying so), and the
  limiter (hit it deliberately and confirm the house notice, not the fault register).

  **Not done. There is nothing deployed to smoke.** Both states above were checked against
  a *local* Caddy instead, which is worth something and is not the same thing: the
  limiter's house notice was confirmed on the wire, but the **map on the deployed
  hostname cannot be** — that is the referrer restriction in task 4 and it needs a real
  origin. Do this one on a phone, on cellular, exactly as written.

- [ ] **9. Optional: watchdog on a free E2.1.Micro.** The second Always Free AMD instance is
  too small for real work but it is always on. Use it to curl `/health` every 5 minutes and
  alert you (email, ntfy, whatever) when the A1 stops answering. Also keeps the account from
  looking idle.

  Not started, and deliberately left that way: a watchdog for a box that does not exist
  would only ever alert on its own absence.

## Terraform, after the box works (not before)

Decided 2026-08-05: build by hand first, codify second. The justification is not best
practice, it is that Always Free reclaims idle compute and A1 capacity is a lottery, so you
*will* rebuild this instance at some point and want it to be one command.

- [x] **10.** Write `infra/` for OCI: compartment, VCN, subnet, security list (22/80/443),
  the A1 instance, the boot volume, the backup bucket. Roughly 100 lines with the `oci`
  provider. State stays local (gitignored) or in the backup bucket.

  Written: `versions.tf`, `variables.tf`, `main.tf`, `outputs.tf`, `import.sh`,
  `terraform.tfvars.example`, `README.md`. `terraform fmt -check`, `init` and **`validate`
  all pass**, which checks syntax and provider schema and **nothing else** — it does not
  prove these resources match what phase 00 built. State is local, deliberately **not** in
  the backup bucket: this config *manages* that bucket, so state inside it is a
  chicken-and-egg on first apply and unrecoverable if the bucket is lost.

  Two guardrails worth noting. `instance_ocpus` and `instance_memory_gb` carry `validation`
  blocks refusing anything above 2 / 12, because Always Free was halved on 2026-06-15 and
  this tenancy is PAYG — 4 OCPUs would bill, not be refused. And **the compartment is not
  managed here**: it holds the only live copy of a database that took a billing rescue to
  recover, so Terraform must not be able to delete it.

- [~] **11. Import the running box rather than recreating it** — never `destroy`/`apply` your
  live data to test the config:

  **`import.sh` is written; nothing has been imported and `terraform plan` has never run.**
  There is no instance to import and no credentials in this session. The clean plan is the
  exit criterion for this task and it has not been met — see `infra/README.md`, which
  carries the same table.

```bash
terraform import oci_core_instance.app <instance_ocid>
terraform import oci_objectstorage_bucket.backups <bucket_id>
terraform plan    # must report: No changes.
```

A clean plan against imported hand-built infra is the actual proof the config is correct,
and it is a better interview story than a greenfield `apply`.

- [~] **12.** Keep provisioning out of Terraform: a `provision.sh` (or cloud-init) installs
  Docker, restores the compose stack, and pulls the app. Terraform makes the box, the script
  makes it useful.

  `deploy/provision.sh` written and shellcheck-clean; `[~]` because it has never run on a
  box. It installs Docker + compose, Node 22 (the frontend builds on the box), clones the
  repo, and **opens 80/443 in the host iptables**. That last step is not decoration: OCI's
  Ubuntu images ship rules dropping everything but 22, independently of the VCN security
  list, so opening the security list alone leaves Caddy unreachable with a timeout that
  looks identical to a broken app. It is the single most common way an OCI deploy appears
  broken, and this is the one line that prevents it.

## Verification

Rewritten 2026-08-06 to match the routes actually served. The originals below assumed the
`/api` prefix task 3 did not use.

**What actually ran (2026-08-06, laptop, no box):**

```bash
uv run ruff check .                       All checks passed!
uv run mypy app/                          Success: no issues in 24 source files
DATABASE_URL=... uv run pytest tests/     678 passed
make no-legacy-deps                       OK
cd frontend && npx tsc -b && npx eslint . && npm test && npm run build
                                          clean, clean, 123 passed, built
shellcheck deploy/*.sh scripts/*.sh       exit 0
terraform fmt -check && terraform validate    clean, valid
docker build .                            aarch64, non-root uid 10001
curl /health via Caddy                    {"status":"ok","db":"ok"}
curl -N /chat via Caddy                   first frame 0.265s, 48 frames over 5.91s
DATABASE_URL=... scripts/smoke_chat.py    4/4 checks, all 3 targets met (p50 4.88s)
DATABASE_URL=... make eval-e2e            17/17 gates pass
```

**What did NOT run, and why:** every command below. There is no box.

```bash
curl -sI https://your-domain.com | head -1        # HTTP/2 200, valid cert, no warm-up needed
curl -s  https://your-domain.com/health           # {"status":"ok","db":"ok"}  (no /api prefix)
# Browser: full query end to end, itinerary renders with map + route
# Reboot test: sudo reboot, wait 60s, both curls above still pass with no manual step
terraform plan                                     # No changes
# CI: open a trivial PR, all jobs green
```

**Exit criteria:** all of the above, plus `PROGRESS.md` updated with the URL, instance
details, and measured response times. Then archive the v1 repo (README pointer to v2), and
delete the GCP project **only after re-confirming the phase-01 dump exists off-machine**.
MLflow history and Terraform state on GCP are intentionally abandoned (see `01-data-rescue.md`).

**Exit criteria are NOT met.** Tasks 1, 3, 4, 7 and 10 are done and verified; 2, 5, 6, 8,
11 and 12 are `[~]` on the A1 box; 9 is untouched. Phase 07 is **partially delivered** and
must not be recorded as done.

### The four things to do the moment the box exists

In order, because each one is a trap that stays silent:

1. **Add the deployed origin** to browser key `city-concierge-v2-browser`
   (uid `32d2fedb-d696-48a9-91f8-5b73f5b05cc1`, GCP project `poc-scraper-495806`).
   Miss this and the map degrades to the printed plate with **no console error**.
   Do **not** relink `mlops-491820` to fix a Maps key — it auto-resumes a suspended
   `db-custom-2-8192` Cloud SQL instance within ~15 min and starts metering it.
2. **`curl -N` the deployed origin** and watch the frames arrive one at a time.
   Buffering is invisible to every other check.
3. **Set `DEPLOY_ENABLED=true`** plus the three deploy secrets, and let CI deploy once.
4. **Import and plan** (`infra/import.sh`). Fix the config until `plan` says no changes;
   never apply to make reality match.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/07-deploy.md`. Execute
> phase 07. Oracle console, DNS, and SSH are mine — give me exact commands and values to
> paste. Write the Dockerfile, Caddyfile, compose additions, deploy script, CI, and
> Terraform yourself; build locally on Apple Silicon before pushing anything to the box.
> Do the Terraform import last and show me a clean plan. Do not touch GCP teardown; just
> remind me at the end.
