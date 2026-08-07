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

- [ ] **1. Dockerfile** (backend): `python:3.12-slim`, uv install, non-root user,
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`. Verify locally on your Mac first
  (Apple Silicon is also arm64, so a local build is a real test of the target arch):
  `docker build -t ccv2 . && docker run --env-file .env -p 8000:8000 ccv2` then `/health`. Commit.

- [ ] **2. Extend the compose stack** on the box with the `api` and `caddy` services. The API
  reaches the DB by service name, so no password crosses the network:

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

- [ ] **3. Caddyfile** — static frontend at the root, API under `/api`, SPA fallback:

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

- [ ] **4. Frontend build + place** (needs phase 06): `npm run build` produces `dist/`; copy
  or bind-mount it to `~/stack/frontend_dist`. `VITE_API_URL` is now just `/api` (same
  origin). `VITE_GOOGLE_MAPS_API_KEY` is a browser key, HTTP-referrer-restricted to your
  domain — it is client-visible by design and the referrer restriction is the actual control.

- [ ] **5. Deploy script** `~/stack/deploy.sh`: `git -C ~/app pull && docker compose build api
  && docker compose up -d api && docker compose exec -T api alembic upgrade head`. Make it
  idempotent and safe to rerun.

- [ ] **6. CI** (`.github/workflows/ci.yml`, one file, small): on PR → ruff + mypy +
  `pytest tests/` (unit, no live keys) + retrieval evals against the box's DB (repo secrets
  for an SSH tunnel or a read-only role) + frontend `npm test` + `npm run build`.
  Optionally on push to `main`: SSH to the box and run `deploy.sh` using a deploy key stored
  as a repo secret. Keep the deploy job separate and non-blocking.

- [ ] **7. Rate limit `/chat`, and answer a refusal in the shape the frontend already
  expects.** Confirmed product decision, 2026-08-06: the deployment is capped to a bounded
  spend, because every turn spends the owner's OpenAI key and anyone holding the URL can
  spend it. The window (per IP, per day, or both) is still open; the wire contract is not:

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

- [ ] **8. Smoke the deployed stack** from a phone on cellular (not your laptop, not your
  wifi): open the URL, send a query, get an itinerary with map and route. Record timings in
  `PROGRESS.md` — the whole point of this topology is that there is no cold start to excuse.
  Two states to check on the same trip, because both are one-line fixes on the box and
  invisible from a laptop: the map (a browser key referrer-locked to `localhost:5173` refuses
  on the deployed hostname, and the app falls back to the printed plate saying so), and the
  limiter (hit it deliberately and confirm the house notice, not the fault register).

- [ ] **9. Optional: watchdog on a free E2.1.Micro.** The second Always Free AMD instance is
  too small for real work but it is always on. Use it to curl `/health` every 5 minutes and
  alert you (email, ntfy, whatever) when the A1 stops answering. Also keeps the account from
  looking idle.

## Terraform, after the box works (not before)

Decided 2026-08-05: build by hand first, codify second. The justification is not best
practice, it is that Always Free reclaims idle compute and A1 capacity is a lottery, so you
*will* rebuild this instance at some point and want it to be one command.

- [ ] **10.** Write `infra/` for OCI: compartment, VCN, subnet, security list (22/80/443),
  the A1 instance, the boot volume, the backup bucket. Roughly 100 lines with the `oci`
  provider. State stays local (gitignored) or in the backup bucket.
- [ ] **11. Import the running box rather than recreating it** — never `destroy`/`apply` your
  live data to test the config:

```bash
terraform import oci_core_instance.app <instance_ocid>
terraform import oci_objectstorage_bucket.backups <bucket_id>
terraform plan    # must report: No changes.
```

A clean plan against imported hand-built infra is the actual proof the config is correct,
and it is a better interview story than a greenfield `apply`.

- [ ] **12.** Keep provisioning out of Terraform: a `provision.sh` (or cloud-init) installs
  Docker, restores the compose stack, and pulls the app. Terraform makes the box, the script
  makes it useful.

## Verification

```bash
curl -sI https://your-domain.com | head -1        # HTTP/2 200, valid cert, no warm-up needed
curl -s  https://your-domain.com/api/health       # {"status":"ok","db":"ok"}
# Browser: full query end to end, itinerary renders with map + route
# Reboot test: sudo reboot, wait 60s, both curls above still pass with no manual step
terraform plan                                     # No changes
# CI: open a trivial PR, all jobs green
```

**Exit criteria:** all of the above, plus `PROGRESS.md` updated with the URL, instance
details, and measured response times. Then archive the v1 repo (README pointer to v2), and
delete the GCP project **only after re-confirming the phase-01 dump exists off-machine**.
MLflow history and Terraform state on GCP are intentionally abandoned (see `01-data-rescue.md`).

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/07-deploy.md`. Execute
> phase 07. Oracle console, DNS, and SSH are mine — give me exact commands and values to
> paste. Write the Dockerfile, Caddyfile, compose additions, deploy script, CI, and
> Terraform yourself; build locally on Apple Silicon before pushing anything to the box.
> Do the Terraform import last and show me a clean plan. Do not touch GCP teardown; just
> remind me at the end.
