# Rebuild Progress

Update this file at the end of every working session (status + one-line note + date).
This replaces GSD's `.planning/STATE.md` — it is the only cross-session state file.

| Phase | Status | Note | Date |
|---|---|---|---|
| 00 Oracle signup + A1 capacity | ⏸ blocked: **Out of host capacity** | compartment/VCN/subnet/security-list/quotas all done; only the A1 launch is blocked. Retry with `scripts/oci_launch_retry.sh` | 2026-08-05 |
| 01 Data rescue | ✅ done | dump verified, 2 locations. Source DB **1163 MB** (size the Oracle volume from this) | 2026-08-05 |
| 02 Oracle box + DB + backups | ⏸ blocked: waiting on 00 (A1 capacity) | the *box* is blocked; **Postgres is not** — a local `pgvector:pg18` restore now exists (see "Local database" below) | 2026-08-05 |
| 03 Repo scaffold | ✅ done (**PR #1**, `0ab32d5`) + 03b closed out | all 6 tasks verified. 03b ran the cleanup SQL, `stamp head`, the e2e pair and `/health` against a real restored DB, and proved the two schema paths converge | 2026-08-05 |
| 04 Pipeline backend | ✅ done (**PR #2**, `6afa5d8`) — task 9 stays `[~]`: p50 is the one target not met | 570 tests green. Live smoke: **all 4 checks pass on every run; 2 of 3 targets met** (ttfb 0.24-0.31s ✅, max 3 LLM calls ✅, **p50 6.10-6.45s ❌ vs the 6s target**). The miss is provider drift, proved by re-running the pre-fix commit today: same code, 4.05-4.99s yesterday, 5.60-8.45s today. Three cross-AI review passes, 17 findings, 15 fixed + 2 rejected on evidence | 2026-08-06 |
| 05 Evals | ✅ done (**PR #3**, `6e609f8`) — task 2 stays `[~]`: the walking-budget gates are the one target not met | 3 layers, **622 tests green** on `main` after the merge. Every gate passes except the two walking-budget checks in layer 2 (**0.769 vs 0.900**), the direct consequence of a product call to report rather than enforce the budget. The evals found **six** phase-04 defects, all confirmed live; the cross-AI review then found **seven** more, four of them in the eval harness itself | 2026-08-06 |
| 06 Frontend | ✅ done (**PR #4**) — all 7 tasks `[x]` | Vite 8 + React 19 + TS + Tailwind v4. **123 frontend tests + 639 backend tests green** (88 at first ship, +35 from the post-ship hardening pass in the same PR), eslint/tsc/build clean, all 17 e2e eval gates pass, smoke 4/4 with all three targets met. Verified live against the real corpus, including the hard path: 9 caveats, a dropped stop, `narrative_replaced` firing. Map verified live too, on a new browser key: numbered plates, a real Directions walking route, and the no-key printed plate. Cross-AI review: 3 findings, all real, all fixed | 2026-08-06 |
| 07 Deploy + CI + Terraform | ⏸ **partially delivered (PR #5, `6cc2f0d`)** — blocked on 00 (A1 capacity). **Nothing is deployed.** | Done and verified `[x]`: 1 Dockerfile, 3 Caddyfile, 4 frontend build, 7 rate limit, 10 Terraform written. `[~]` on the box: 2 compose, 5 deploy.sh, 6 CI, 8 deployed smoke, 11 terraform import, 12 provision.sh. Task 9 untouched. **678 backend tests (+39) + 123 frontend green**, smoke 4/4 all three targets met (p50 4.88s), 17/17 e2e gates pass, shellcheck + `terraform validate` clean. Verified on a laptop against the real corpus: image builds **aarch64** non-root, `/health` 200 **through Caddy**, SSE **first frame 0.265s / 48 frames over 5.91s** (not buffered), limiter refuses on every path incl. a forged `X-Forwarded-For`. Cross-AI review: see decisions log | 2026-08-06 |

Statuses: `☐ not started` · `▶ in progress` · `✅ done (PR #N / commit)` · `⏸ blocked: <why>`

## Oracle infrastructure (region `us-sanjose-1`, single AD `xWHq:US-SANJOSE-1-AD-1`)

Tenancy `pjnhek` is **Pay As You Go, not pure Always Free** — service limits are PAYG-sized
(41 A1 cores, 30 TB block storage available), so nothing stops an over-provision from
billing. Sizing must be deliberate. Pre-existing: `poc-scraper-mcp` (`VM.Standard.E2.1.Micro`,
47 GB boot, root compartment, `poc-scraper-vcn` 10.0.0.0/16) — consumes **zero** A1 capacity.

| Resource | Value |
|---|---|
| Compartment | `city-concierge` · `ocid1.compartment.oc1..aaaaaaaaqlal5iati3yzpmmoxritqchxzzjbzlng6ct33reysox4xfvt366q` |
| VCN | `city-concierge-vcn` 10.1.0.0/16 (deliberately not 10.0.0.0/16, which poc-scraper uses) |
| Subnet | `city-concierge-public` 10.1.0.0/24, public IPs allowed |
| Security list | ingress TCP 22 / 80 / 443 + ICMP 3:4 only; **5432 never exposed**; egress all |
| Instance | `city-concierge` · A1.Flex **2 OCPU / 12 GB**, Ubuntu 22.04 aarch64, 50 GB boot — **not yet launched** |
| SSH key | `~/.ssh/city_concierge_oracle` (no passphrase — phase 07 CI deploys over SSH) |
| Public IP | _pending launch_ |

**Launch is blocked on "Out of host capacity"** (HTTP 500 / `InternalError`, message
`Out of host capacity.`) — the normal A1 response in a busy region, not a misconfiguration.
Everything else is provisioned and waiting; the only missing step is the instance itself.
Run `scripts/oci_launch_retry.sh` (add `--allow-fallback` to accept 1 OCPU / 6 GB after ~2h,
which is still ample for a ~350 MB database). The OCI session token expires after about an
hour, so an unattended retry needs API-key auth instead.

**API-key auth is now set up** (2026-08-05) **and is confirmed working for the launch POST**
(2026-08-10): profile `[APIKEY]` in `~/.oci/config`, key at
`~/.oci/keys/city_concierge_api.pem`, fingerprint `d7:df:76:...`, user `pjnhek@gmail.com`.
It does not expire, and the retry script now defaults to it — **no browser login needed**. Run detached so it outlives any terminal or Claude session:

```bash
nohup ./scripts/oci_launch_retry.sh --allow-fallback > /tmp/a1-launch.log 2>&1 &
tail -f /tmp/a1-launch.log
```

Note: a freshly uploaded API key takes ~1 minute to propagate before it authenticates.

**Restarting the loop no longer needs a browser login** (2026-08-10):

```bash
nohup ./scripts/oci_launch_retry.sh --allow-fallback > /tmp/a1-launch.log 2>&1 &
```

Safe to run any time — a second copy refuses to start and says which pid holds the lock.

Run history, all of it ending in "out of host capacity": 97 attempts (2026-08-05), 106
attempts over 6h25m (2026-08-07). Both earlier runs died of session-token expiry, not of
anything to do with capacity.

## Phase 07 deferred items — ALL blocked on the A1 box

Nothing in this table is a decision left open; every one is written and waiting for
hardware. See `rebuild_plan/07-deploy.md` for the per-task detail.

| Item | State | What unblocks it |
|---|---|---|
| Compose stack on the box (task 2) | written, run on a laptop only | the instance |
| `deploy/deploy.sh` end to end (task 5) | written, shellcheck-clean, never run | the instance |
| CI workflow first run (task 6) | ✅ **ran on PR #5, 4/4 jobs pass** (backend, frontend, image, scripts) | done |
| CI deploy job (task 6) | gated off by repo variable `DEPLOY_ENABLED` | the instance + 3 secrets |
| Retrieval evals in CI (task 6) | deliberately not wired | a reachable Postgres + a CI `OPENAI_API_KEY` |
| Deployed smoke from a phone (task 8) | not done | the instance |
| **Maps key referrer** (task 4/8) | **not done, and silent when wrong** | a deployed origin to add |
| TLS / Let's Encrypt (task 3) | `{$SITE_ADDRESS}` is `:80` | a domain + an A record |
| Watchdog (task 9) | untouched | the instance |
| `terraform plan` / `import` (task 11) | `validate` only | the instance |
| `provision.sh` on a real box (task 12) | written, shellcheck-clean, never run | the instance |
| Nightly backups to Object Storage | bucket + lifecycle written in `infra/` | the instance |

## Local database (the phase-02 workaround, 2026-08-05)

Phase 02 is blocked on Oracle A1 host capacity. That blocks the **box**, not Postgres. The
real database now runs locally in Docker: same image, same phase-01 dump, same corpus, same
commands the Oracle box will use. **This is not a mock.** Every DB-touching verification from
here on runs against 5,855 real places with their real embeddings.

```bash
docker run -d --name cc-pg -e POSTGRES_USER=cc -e POSTGRES_PASSWORD=localdev \
  -e POSTGRES_DB=city_concierge -p 127.0.0.1:5435:5432 \
  -v cc-pgdata:/var/lib/postgresql pgvector/pgvector:pg18
docker exec -i cc-pg psql -U cc -d city_concierge -c 'CREATE EXTENSION IF NOT EXISTS vector;'
docker exec -i cc-pg psql -U cc -d city_concierge -c 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";'
docker cp ~/db_backups/city_concierge/city_concierge_2026-08-05.dump cc-pg:/tmp/cc.dump
# pg_restore has no --exclude-table; filter place_relations out via the TOC list:
docker exec cc-pg bash -c "pg_restore -l /tmp/cc.dump | grep -v place_relations > /tmp/toc.keep.list"
docker exec cc-pg bash -c "pg_restore -U cc -d city_concierge --no-owner --no-privileges \
  -L /tmp/toc.keep.list /tmp/cc.dump"
```

`DATABASE_URL=postgresql://cc:localdev@127.0.0.1:5435/city_concierge`

Restored row counts match `source_row_counts_2026-08-05.txt` exactly: `places_raw` 5855,
`place_embeddings` 5855, `place_documents` 5855, `place_query_hits` 102032, `user_query_log` 0
(legitimately empty — never populated in v1; a zero is a correct restore). PG **18.4**, pgvector
**0.8.6**, matching the source server.

What is still genuinely deferred to the Oracle box: nightly backups to Object Storage, Caddy/TLS,
the deploy path, and any latency number that depends on A1 hardware rather than this laptop.

## Phase 03 deferred items — ✅ ALL CLOSED 2026-08-05 (03b)

| Artifact | State | Evidence |
|---|---|---|
| `alembic/versions/..._a1f4c9d20e11_baseline_slimmed_schema.py` | ✅ applied both ways | `upgrade head` into a fresh scratch DB **and** `stamp head` on the restored one; both report `a1f4c9d20e11 (head)` |
| `scripts/one_time_db_cleanup.sql` | ✅ run clean, defect found and fixed | every statement succeeded; full sanity block holds |
| `app/main.py:/health` + `tests/e2e/test_health.py` | ✅ 2 passed (was 2 skipped) | plus `curl /health` -> `{"status":"ok","db":"ok"}` |

The e2e test is still deliberately **not** mocked — it skips loudly wherever no `DATABASE_URL`
is set. It passes now because there is a real Postgres behind it.

Full verification (2026-08-05, all four commands, none skipped):

```
uv run ruff check .        All checks passed!
uv run mypy app/           Success: no issues found in 15 source files
uv run pytest tests/       248 passed, 2 passed (e2e, was skipped)
grep -rE "langchain|langgraph|mlflow" app/ scripts/ pyproject.toml    (no matches)
uvicorn + curl /health     {"status":"ok","db":"ok"}   HTTP 200
```

## Decisions log

Record any deviation from the plan files here (what changed, why), so later sessions
don't re-litigate. Keep it to one line per decision.

- 2026-08-10 (phase 00/02 unblock): **"API-key auth does not work for the launch POST" was
  WRONG, and believing it cost days of not retrying.** The phase-00 note recorded that the
  `[APIKEY]` profile "authenticates GET requests fine but returns 401 NotAuthenticated on
  the instance-launch POST", marked it undiagnosed, and pinned the retry script to the
  browser session token. Re-tested today: the launch POST under `[APIKEY]` returns
  `InternalError / "Out of host capacity"` — **the same answer the session token gets**,
  which is proof the request authenticated *and* authorized. Three consecutive runs: two
  capacity answers, one transient timeout, no 401. The original 401 was almost certainly
  the key's propagation delay, which the note two lines above documents as ~1 minute; it
  was tested too early and never re-tested.
  **The session-token path was also worse than its own docstring claimed.** That said
  refreshes work "for up to 24h"; measured, it died after **8 hours** (10:41 → 18:40 on
  2026-08-07) while refreshing every 20 min throughout, and the 2026-08-05 run died the
  same day too. So the real cost was re-authenticating ~3x/day, and in practice the loop
  sat dead from Friday evening to Monday — **2.5 days of not asking for capacity at all,
  while waiting on a lottery whose only strategy is to keep asking.**
  Worth keeping: an "undiagnosed" note in a runbook is a live liability, not a neutral
  record. This one was three commands away from being resolved and sat there for five days
  because it read as settled. Re-test the things you wrote down as broken.

- 2026-08-10 (phase 00): **`scripts/oci_launch_retry.sh` gained a single-instance lock**,
  after two copies ran simultaneously for three minutes. The idempotence check runs ONCE
  before the retry loop and never again, so two processes started minutes apart both see no
  instance, both enter the loop, and both can win when capacity appears: 2 × 2 OCPU = 4
  OCPU, which **bills** on this PAYG tenancy rather than being refused. `mkdir` rather than
  `flock`, which is util-linux and absent on macOS where this actually runs.
  **Two bugs were found by testing the fix rather than by reading it**, and the first made
  things strictly worse than no lock: (a) a `trap '<cleanup>' TERM` with **no `exit`**
  swallows the signal — bash runs the handler and carries straight on with the loop, so the
  script became unkillable by `pkill` and survived ten minutes of SIGTERM; only `kill -9`
  stopped it, which then skipped the cleanup and left a stale lock. (b) Bash defers a trap
  until the current foreground command finishes, so a plain `sleep 120` meant `pkill` took
  up to two minutes to register; backgrounded + `wait`, which is interruptible.

- 2026-08-07 (phase 07): **Merged as PR #5 (`6cc2f0d`) by the agent at the user's explicit
  instruction**, the same deliberate one-off deviation from CLAUDE.md's "never auto-merge;
  the user merges" rule that PR #3 recorded. Noted again rather than treated as settled
  precedent: the rule exists so a human reviews before the merge, and two instances do not
  make it the default. Verified on `main` **after** the merge, not before: ruff, mypy (24
  files), 678 backend tests, no-legacy-deps, tsc, eslint, 123 frontend tests — all green.
  All four CI jobs passed on the merge commit's PR run. `main` had not moved since the
  branch was cut, so it was a clean merge commit.

- 2026-08-06 (phase 07): **Cross-AI review (codex, bugs-only, against the phase-07 diff):
  four findings, ALL FOUR real, all fixed, none rejected.** Every one was reproduced before
  anything was edited, and the two serious ones were **both in the rate limiter** — the new
  code written with the most confidence, which is the phase-05 lesson repeating exactly.
  **(a) A malformed body consumed the budget without spending a cent.** The limiter was a
  `Depends`, and FastAPI resolves dependencies BEFORE it validates the request body: 300
  posts of `{}` each returned 422 and each burned one of the day's 300 itineraries, closing
  the door on every real visitor until midnight UTC. Reproduced (`{}` → 422, global counter
  0 → 2 over two requests). The check now runs as the first statement of each handler,
  where `ChatRequest` has already parsed, so the counters only move for a request actually
  about to spend money. A raw-request flood is a different problem with a different answer
  (the reverse proxy) and this cap was never the control for it.
  **(b) My "no lock needed" comment was wrong twice over, and the caps could be exceeded.**
  It argued that uvicorn's single event loop plus no `await` inside `check()` made the
  read-modify-write atomic. But FastAPI runs a *synchronous* dependency in an **AnyIO worker
  thread** — verified by instrumenting `check()` and printing the thread name — so the
  enforcement path was never on the event loop at all. And the argument was about the
  *caller* rather than about the class, which is precisely the kind of invariant a future
  caller breaks silently. Reproduced: 64 threads against a cap of 5 let **9** through. Now
  under one lock covering the whole check-then-act. Worth keeping: at the default switch
  interval the race did **not** reproduce — a natural-workload test passed straight over it,
  and it only appeared at `sys.setswitchinterval(1e-6)`. The regression test sets that
  interval deliberately, and was confirmed to go red without the lock.
  **(c) `openssl rand -base64 32` for `POSTGRES_PASSWORD` produces an invalid URL about
  half the time.** Found independently while the review was still running and fixed before
  it reported, but codex's evidence is the better one: psycopg2 parses
  `postgresql://cc:abc/def@db:5432/city_concierge` as
  `{'dbname': 'def@db:5432/city_concierge', 'host': 'cc', 'port': 'abc'}` — it **silently
  misparses** rather than erroring, so the failure points at the host, not the password.
  Now `-hex`, which is URL-safe by construction.
  **(d) `provision.sh` could abort while persisting firewall rules.** The fallback wrote
  `/etc/iptables/rules.v4` without the package or the directory necessarily existing; under
  `set -euo pipefail` that aborts provisioning *after* opening the runtime rules but before
  cloning the app — leaving a half-provisioned box whose firewall reverts on reboot. Now
  installs `iptables-persistent` first (debconf-preseeded, or it opens an interactive dialog
  and hangs an unattended run) and creates the directory.
  Codex found **no** defect in the Caddy matcher, the SSE proxy settings, the Docker secret
  exclusion, the absent Postgres port, or `deploy.sh`'s health loop, and said so explicitly.

- 2026-08-06 (phase 07): **Three product calls, all the user's, made before any code was
  written.** (a) **The spend cap counts BOTH per-IP and globally.** Per-IP alone is
  unbounded (the exposure is the cap times however many addresses turn up); global alone
  lets the first visitor spend the whole day in minutes and hand everyone after them a
  closed door. So: `CHAT_RATE_LIMIT_PER_IP_PER_DAY=20` enforces fairness and
  `CHAT_RATE_LIMIT_GLOBAL_PER_DAY=300` **is** the maximum daily bill. (b)
  **`GOOGLE_DIRECTIONS_API_KEY` stays empty in production.** `retime` falls back to
  haversine, so arrival times remain straight-line estimates and the UI already labels
  them as such; the map's route line is drawn by the *browser* key and is real either way.
  Filling it in would add a second metered API behind one public URL for accuracy the
  product does not claim. (c) **The Caddyfile is parameterised (`{$SITE_ADDRESS}`) rather
  than committed to a hostname**, because no A record can point at an IP that does not
  exist; `:80` today, a hostname later, and Caddy issues the certificate with no other
  change.

- 2026-08-06 (phase 07): **Caddy proxies bare `/chat` and `/health`, NOT the `/api/*`
  prefix `07-deploy.md` sketched.** The backend serves no such prefix (`app/main.py`), so
  the sketched design silently required a path rewrite in the proxy; and
  `frontend/vite.config.ts` proxies the bare paths in development. Matching dev exactly is
  what lets `VITE_API_URL` stay **empty** — same-origin — which keeps CORS out of the one
  code path whose failure mode is silence. The phase file was corrected in the same PR.
  Matcher is `path /chat /chat/* /health`.

- 2026-08-06 (phase 07): **`flush_interval -1` is load-bearing and was verified rather
  than assumed.** `app/main.py` sends `X-Accel-Buffering: no`, but that is a *request* to
  the proxy, not a guarantee. A buffered SSE stream turns a 0.2s first frame into a 5s
  blank screen while `/health`, the container state, all 666 tests and all 17 eval gates
  still pass — there is no signal anywhere else. Measured through the real Caddy config
  against the real corpus: **first frame 0.265s, 48 frames spread over 5.91s**, phases at
  0.27 / 3.03 / 4.13 / 5.64s. Buffered, they would have arrived together at the end.
  `deploy/docker-compose.local.yml` exists precisely so this stays re-checkable without
  the box.

- 2026-08-06 (phase 07): **`X-Forwarded-For` is read LAST-entry-wins, and that is the
  difference between a cap and a decoration.** Caddy appends the peer address it saw to
  whatever the client sent, so with exactly one trusted proxy the real client is rightmost
  and anything the visitor forged is pushed left. Reading `[0]` — the common shorthand —
  would let any visitor send `X-Forwarded-For: <random>` on every request and never hit
  the per-IP cap at all. **Verified through real Caddy, not reasoned about**: two requests
  carrying *different* forged addresses collapsed to the same real peer and the second was
  refused. Gated behind `TRUST_PROXY_HEADERS`, false by default, true only in the compose
  stack — reading the header when nothing overwrites it is exactly the spoofable case.

- 2026-08-06 (phase 07): **Both rate limits default to 0 (off), and a refused request
  counts against neither counter.** Default-off because `evals/run_e2e.py` and
  `scripts/smoke_chat.py` each fire 30+ requests at a real uvicorn from 127.0.0.1: a
  limiter on by default would refuse a verification run and read as a pipeline regression.
  Refusals not counting is the load-bearing half — a refusal spends no money, so charging
  it would let an address already over its own cap drain the shared allowance for
  everybody by continuing to knock. The limiter is in-process and unlocked on purpose: one
  uvicorn worker by design, one event loop, and `check()` has no `await` in it, so the
  read-modify-write cannot interleave. A Postgres-backed counter was considered and
  rejected — durability on the hot path that a bill this size does not earn. Applied to
  `/chat/sync` as well as `/chat`, since capping only the door the browser uses would
  leave the cheaper one to the same key wide open.

- 2026-08-06 (phase 07): **`POSTGRES_PASSWORD` must be generated with `openssl rand -hex`,
  not `-base64`.** It is interpolated into `postgresql://cc:${POSTGRES_PASSWORD}@db:5432/...`
  and base64's alphabet contains `/` and `+`; a `/` ends the URL's authority section, so
  the API fails to connect with an error pointing at the *host*. The first draft of
  `deploy/stack.env.example` recommended `-base64 32` and would have handed whoever ran it
  a roughly 1-in-3 chance of an unexplainable connection failure on first deploy.

- 2026-08-06 (phase 07): **Terraform is written, `validate`-clean, and has never been
  planned, imported or applied**, because there is no instance. `validate` checks syntax
  and provider schema and proves nothing about whether these resources match what phase 00
  built — `infra/README.md` carries that table so nobody reads a green `validate` as a
  green `plan`. Import-not-apply is unchanged from the 2026-08-05 decision and the reason
  is now sharper: the compartment holds the only live copy of a database that took a
  billing rescue to recover, and A1 capacity is a lottery, so destroying a running
  instance to test a config risks not getting one back. The compartment is deliberately
  **not** managed by Terraform. `instance_ocpus`/`instance_memory_gb` carry `validation`
  blocks refusing anything above 2/12, because Always Free was halved on 2026-06-15 and
  this tenancy is PAYG — an over-provision bills rather than being refused.

- 2026-08-06 (phase 07): **CI's `scripts` job would have failed on its own first run.**
  `shellcheck` exits 1 on an *info*-level finding, and `deploy/provision.sh` had one
  (SC1091, sourcing `/etc/os-release` inline). Caught by running shellcheck in Docker
  rather than trusting that the step would pass, which is the same lesson as the SSE
  timing check: a CI step nobody has executed is a hypothesis. The eval job is
  deliberately **not** wired in — it needs a reachable Postgres and a real
  `OPENAI_API_KEY`, and pointing it at a mock would make the gate worth nothing.

- 2026-08-06 (phase 07): **PR #4 was merged with ~1,200 uncommitted lines that were sitting
  in the working tree**, not as it stood on the remote. The post-phase-06 hardening entry
  below (failure taxonomy, idle watchdog, stale-plan fix, and the three defects found by
  looking at the screen) had been written and left uncommitted; the branch was 0 commits
  ahead of `origin`. Merging as instructed would have stranded all of it. Committed as
  `965fa51` after verifying it green (123 frontend / 639 backend), then merged. Recorded
  because the phase-06 row said **88** frontend tests and the real number was 123.

- 2026-08-06 (post-phase-06 hardening, same branch): **The client now has a failure
  TAXONOMY instead of one error string, and phase 07 owes it a 429.** Every transport
  failure used to reach the page as the raw exception text under one heading, so "Failed
  to fetch" was the whole answer to an offline browser. `app/api/types.ts` gains
  `FailureKind` (`pipeline | rate_limited | offline | unreachable | timeout | rejected |
  server | truncated`); `chat.ts` classifies, reads `Retry-After` into an absolute instant,
  and lifts the messages out of a FastAPI 422 list that used to render as raw JSON on
  screen. The kind decides the sentence and the next move, never the evidence: the raw
  cause is still printed under every notice. **Phase 07 task 7 records the wire contract
  the client already implements** (429 + optional `Retry-After` + `{"detail": ...}`), so
  the limiter lands in the shape the house notice expects rather than in the fault
  register. Three more defects fixed in the same pass, all reachable today: a failed or
  stopped refinement left the PREVIOUS turn's plan on the bill at full strength, presented
  as the answer to the question that just failed; the stage strip stayed lit in the
  in-flight ink after a turn died; and a stream that went silent had no timeout at all, so
  a wedged worker meant a marquee pulsing forever (45s idle watchdog, plus a Stop control,
  which also gives `useChatTurn.cancel` its first caller). Also: the map now falls back to
  the printed plate on `AUTH_FAILURE`, which is exactly what a referrer-locked browser key
  does the first time the app answers on the deployed hostname. Frontend tests 88 → 123.
  **Three more found only by looking at it**, once the new states were on screen: the small
  print stayed at full marigold beside a plan marked "previous", so the loudest block on the
  panel read as current while the itinerary it qualifies was faded (they now fade together,
  which is what "never quieter than the itinerary it qualifies" actually asks for); the
  "previous plan" label was the quietest element on the panel doing the loudest job, and is
  now a stamp; and after two or three turns the notice landed below the fold with the retry
  button clipped by the composer, so a failure now scrolls its own notice into view.

- 2026-08-06 (phase 06): **Google Maps billing is the reason v1's map is also dead, and it is a
  phase-07 trap.** All three existing browser keys live in GCP project `mlops-491820`, which had
  billing unlinked on 2026-08-05 after the phase-01 dump verified — and Maps JS refuses to load
  without it. Relinking that project is NOT the fix: it would auto-resume the suspended Cloud SQL
  instance `mlops--city-concierge` (`db-custom-2-8192`, Postgres 18) within ~15 minutes and start
  metering it, which is the same auto-resume phase 01 recorded and is far more expensive than the
  map. A new key was created instead on `poc-scraper-495806`, which already has billing enabled and
  nothing suspended in it: `city-concierge-v2-browser`, uid
  `32d2fedb-d696-48a9-91f8-5b73f5b05cc1`, referrer-locked to `http://localhost:5173/*` and scoped
  to `maps-backend` + `directions-backend` only. **Phase 07 must add the deployed origin to that
  key's allowed referrers**, or the map will silently fall back to the printed plate in production.
  The server-side `GOOGLE_DIRECTIONS_API_KEY` is a different key and is still deliberately empty;
  `retime` falls back to haversine, which is why local arrival times are estimates.

- 2026-08-06 (phase 06): **Cross-AI review (codex, bugs-only, against the phase-06 diff): three
  findings, ALL THREE real, all fixed, none rejected.** All three were reproduced before anything
  was edited. (a) `sse.ts` normalised a trailing CR the instant it arrived, before the LF that
  might pair with it — so a chunk boundary falling inside one CRLF turned a single terminator into
  two, which reads as a blank line, which ends the frame. `event: phase\r` + `\ndata: {...}` lost
  the phase entirely: the `event:` line went out with no data (dropped) and its payload arrived as
  a separate anonymous event. **The existing CRLF test passed straight over it** by delivering the
  whole frame in one chunk, which is the lesson worth keeping: a robustness test that does not vary
  the axis it claims to cover proves nothing. Fixing it exposed a second gap — a CR held back from
  the FINAL chunk terminated nothing — so EOF now flushes it. The new test sweeps every chunk size
  from 1 byte upward. (b) `formatDay` appended `Z` to a naive timestamp and converted to Pacific,
  walking an early-morning wall time back a day: the masthead printed "Tue Aug 11" above door times
  reading Wednesday, and `formatArrival` (which reads naive strings correctly) disagreed with it a
  few centimetres away. (c) `RouteInk` never detached the drawn route before requesting the next
  one, so between a refinement's stops landing and its Directions round-trip returning the map
  showed the NEW numbered stops joined by the OLD plan's line — and if that request never called
  back, permanently. Six new tests drive a controllable fake Directions service, which is the only
  way the in-flight gap is observable at all.

- 2026-08-06 (phase 06): **Three defects found by RUNNING the frontend, none findable by its
  tests.** (a) Every muted label was written in a token measuring about 2:1 against the ink ground:
  the placeholder, the plate's coordinates and the "enter to send" hint were invisible on screen
  and perfectly readable in the source. The token is now documented as structural-only and text
  uses a lighter one tinted from the ground's own hue. (b) A live over-constrained turn returned
  **nine** caveats and the small-print block grew until it covered the itinerary it qualifies —
  stop 2 cut off mid-word, stop 3 gone. Shrinking the caveats was never an option, so the block is
  capped, scrolls internally and prints its own count. (c) **A backend defect visible only in the
  rendered caveat list:** `unenforceable_dietary` deduped on the raw string, so slots spelling one
  requirement two ways ("gluten free", "gluten-free") produced two caveats making the identical
  admission about the identical constraint. `relax._normalise` already solved exactly this and its
  docstring names this exact pair, so it was promoted to `normalise_terms` and reused rather than
  copied. **Nothing had ever tested `unenforceable_dietary`**, which is how it shipped; six tests
  now do, one of them asserting it agrees with the normaliser `soften` protects dietary words with.

- 2026-08-06 (phase 06): **`PlaceCard` gained a required `slot`** (user's call, put to them with
  the evidence). `done.relaxations` keys on slot and `PlaceCard` was the only shape the client
  receives, so phase 05's machine-readable honesty half — added specifically so nobody has to parse
  English — could not be joined to the stop it describes. Position is not a substitute: the ladder
  can drop a slot, after which index and slot diverge, which is exactly the case where knowing the
  slot matters. **Rejected** the obvious shortcut (`stops[i].slot == i`) on that ground, recorded
  here so it is not re-proposed. `tests/unit/test_main_sse.py` is new and pins the whole wire
  contract — event names, their order, the candidates-before-delta guarantee, the tz-aware
  `arrival_time` — because nothing tested it before, on the reasonable grounds that nothing
  consumed it.

- 2026-08-06 (phase 06): **Visual direction "THE BILL", chosen by the user from three options**;
  contract in `App.tsx`'s header comment, system in `DESIGN.md`, product truth in `PRODUCT.md`.
  San Francisco dance-hall poster grammar, on the argument that an evening out IS a bill of acts
  and every load-bearing behaviour already has a name in that world: caveats are the small print,
  `narrative_replaced` is a correction slip pasted over, a booking link is a ticket stub, and
  magenta-vs-cyan carries committed-vs-still-being-considered as *meaning* rather than decoration.
  Two rules outrank the world and are written into `DESIGN.md`: legibility wins every conflict, and
  nothing may contradict the hot/cool commitment semantics. The frontend audience was confirmed as
  a reviewer on a laptop rather than a phone user, so mobile is responsive-but-not-mobile-first.

- 2026-08-06 (phase 06): **TypeScript is pinned to 5.9, not 7.** `typescript-eslint` 8.66 declares
  `typescript >=4.8.4 <6.1.0`, so TS 7 would have meant dropping the lint gate. Decided on the
  peer range rather than on preference. Vite 8, React 19, Tailwind v4 (CSS-first `@theme`, no
  config file), vitest 4, eslint 10 are all current. eslint's react-hooks v7 rules rejected the
  usual latest-value-ref pattern (`ref.current = value` during render) in `useChatTurn`; the refs
  are synced in an effect instead, which is what concurrent rendering actually requires and is
  worth knowing before phase 07 adds anything else stateful.

- 2026-08-06 (phase 05): **Merged as PR #3 (`6e609f8`) by the agent at the user's explicit
  instruction**, which is a deliberate one-off deviation from this repo's "never auto-merge;
  the user merges" rule in CLAUDE.md. Recorded because the rule exists so that a human reviews
  before the merge, and a future session reading the history should not take this as licence
  to merge on its own. Verified on `main` after the merge, not before: ruff, mypy (23 files),
  622 tests, no-legacy-deps — all green. The merge was a clean merge commit; `main` had not
  moved since the branch was cut.

- 2026-08-06 (phase 05): **Cross-AI review (codex, bugs-only, against the phase-05 diff):
  seven findings, ALL SEVEN real, all fixed.** The striking part is where they were: **four of
  the seven were in the eval harness itself**, i.e. in the newly written code whose whole job
  is to catch problems. The "review fixes are the highest-risk code" rule generalises to "code
  written with high confidence is", and nothing is written with more confidence than a scorer.
  (a) `resolve_start_time` compared a client-supplied naive `prior_start` with an aware `now`
  and raised `TypeError` — a **500 on a refinement turn**. `conversation_state` is
  round-tripped verbatim and `Stop.arrival_time` has no tz validator, so a client serialising
  "2026-08-12T19:00:00" with no offset triggers it. Reproduced before fixing; a naive time is
  now attached to SF, the same call `SearchFilters._ensure_tz_aware` makes.
  (b) The offline category scorers read positions rather than `stop.slot` — found
  independently by my own diff read an hour earlier and fixed in `3148026`; codex confirmed it
  with the same failure scenario. The one case where the two passes agreed.
  (c) `run_compose` scored `chose_from_own_slot` with `if s.place_id in offered_anywhere`, so
  a wholly invented id was excluded from it. The two metrics are meant to nest, and the
  STRICTER one could therefore score higher than the looser one for the same proposal.
  (d) `run_compose` did not pass `relaxations` to `validate`, unlike the request path — so the
  runner counted a compromise the ladder had already reported. This was the entire cause of
  `check.constraints_satisfied` sitting at 0.929; with the runner corrected it is **1.000**,
  and the number I had been about to write up as an honest miss was an artefact of my own
  harness.
  (e) **`run_compose` validated before seeding arrival times, so `check.temporal_coherence`
  was measuring nothing at all** and reporting a flawless 1.000 for it —
  `temporal_coherence` short-circuits when no stop has an `arrival_time`. This is the exact
  failure the harness's own README warns about, in the harness. Now seeds the chain first,
  exactly as `run_pipeline` does; still 1.000, but now for a reason.
  (f) `honesty.assess` let ONE caveat vouch for TWO relaxations, because `_caveat_for` renders
  the same `detail` for every slot and the check was a plain substring `any(...)`. A dropped
  caveat would have scored 1.0 — precisely the regression that half of `relaxation_reported`
  exists to catch. Each relaxation now has to claim a distinct caveat.
  (g) `check_gates` treated a missing NAMED metric as a breach but a whole missing PREFIX
  family as nothing to do, printing "All gates pass" for a runner that had stopped emitting
  its per-check scores.
  **Nothing was rejected this round.** All seven are pinned by new tests, including
  `tests/unit/test_evals_scoring.py`, which exists because the eval harness needs the same
  scrutiny as the code it grades.

- 2026-08-06 (phase 05): **The evals found SIX defects in phase-04 code, every one confirmed
  against the live pipeline before it was touched, and none findable by the 591 tests that
  were already green.** Listed worst first.
  **(a) A request that named no neighborhood was answered from a 1 km ring around the corpus
  centroid.** `retrieve_candidates` fell back to the mean of every place's coordinates when no
  neighborhood was given, and `geo_scopes` starts at the TIGHTEST scope — so that centroid
  became the FIRST rung rather than a widening step: 82 of 5,855 places, in Mission Bay. It
  returned eight, cleared `min_candidates`, and the ladder never advanced, so the narrowing was
  not a relaxation and earned no caveat. Live, "I want to see an art museum this afternoon,
  then get coffee" returned an American restaurant on Illinois Street with the narrative
  explaining it "gives the outing a nice cultural feel"; the corpus holds 197 museums and
  galleries, none inside the ring. Found because six unrelated city-wide golden queries all
  came back with the same Mission Bay cluster. An anchor is now only ever somewhere the user
  put on the map. hit@5 0.844 → 0.969 on this change alone.
  **(b) Validation was deleting stops retrieval was right to offer.** `category_matches` read
  `primary_type` alone against a hand-written 18-entry list while the retrieval filter matched
  `types[] && ... OR primary_type = ANY(...)`. 801 rows across 121 primary types — 13.7% of the
  corpus — were offered and guaranteed to fail, and `category_compliance` is in
  `DROP_ON_VIOLATION`, so they were deleted rather than flagged: "vegan dinner then a drink"
  spent the bounded retry and then dropped the dinner, with a Vegan Restaurant in the candidate
  list. The check now evaluates the same predicate `compile_filters` compiles to SQL, over the
  same two columns; `types[]` is carried through Candidate to Stop. A corpus test asserts the
  equivalence per family so they cannot drift again.
  **(c) The same defect through the strict door.** `_STRICT_TYPE_KEYWORDS` is for cuisine words
  the family table cannot express, but it also carried "dessert", which IS a family name — ten
  primary_types to retrieval, three here. And it was the only key `parse` can produce, since
  `SlotCategory` contains none of the cuisine words, so the table's entire production effect
  was this defect. Removed; a test now asserts no strict keyword may also be a family name.
  **(d) A refinement turn silently moved the whole evening.** "keep the dinner spot but find
  somewhere quieter for drinks" states no time, so `resolve_start_time` fell through to
  now + 30 min: a Thursday 19:00 dinner became a Wednesday 13:00 one, the bar slot then
  returned a CAFE because bars are shut at 14:30, and the only trace was a caveat saying the
  kept restaurant "may not be open at the time this itinerary now starts". Both refinement
  turns failed `temporal_coherence` on every eval run. The prior start is now inherited when
  the turn names no time; a stated time still wins; a past start is not inherited.
  **(e) An over-budget walk was flagged and never said out loud.** Both scorers carry
  `slot=None`, so `repair` and the drop rule skip them, and neither is in `RETRY_WORTH_IT` —
  so "dinner then dessert, no more than ten minutes walking" shipped a 1.2 km route against an
  800 m budget with zero caveats and a narrative claiming it was "within your walking limit".
  It now earns a caveat naming the real distance, computed on the FINAL itinerary because
  dropping a stop changes the walk. (Product call, user chose report-not-enforce.)
  **(f) "Tomorrow morning" was planned for midnight.** No part-of-day guidance in the parse
  prompt, so the model emitted hour 0 and the opening-hours filter was answered for 00:00.
  Also fixed, in passing: the offline `category_compliance`/`_strict` scorers did not abstain
  on an uninterpretable category the way the runtime guard does, so every `attraction` or
  `other` slot was marked down — "an art museum then coffee" returned the Asian Art Museum and
  a coffee shop and scored 0.5. Both now share one implementation with the guard's rule.

- 2026-08-06 (phase 05): **Two gates are missed and are being shipped that way**, in layer 2:
  `check.geographic_coherence` and `check.walking_budget_respected`, both **0.769 against
  0.900**. This is (e)'s product call showing up as a number, not a surprise: the composer is
  told each candidate's walking minutes and asked to respect the budget, and on city-wide
  requests it does so about 80% of the time. The pipeline now tells the user when it did not.
  ENFORCING the budget means deriving slots 1..n's radius from the remaining allowance instead
  of the fixed 1000/2500 m ladder, which would empty tightly-budgeted slots onto the relaxation
  ladder and change ladder behaviour across the board — a retrieval redesign, not an eval.
  Deferred deliberately; task 2 in `05-evals.md` stays `[~]`. Layer 3 scores the same two
  checks at 0.929, because e2e requests name neighborhoods and layer 2's set deliberately
  includes city-wide ones. **The threshold was not lowered and must not be.**

- 2026-08-06 (phase 05): **The smoke test's "impossible" case no longer demands zero stops**
  (product call, user's decision, put to them with the corpus evidence). "A vegan dessert place
  in Bayview open at 3am" now returns Nobhill Pizza & Shawarma instead of nothing. That is not
  a regression in the ladder: Google's own `types[]` for that row are {pizza_restaurant,
  ice_cream_shop, dessert_shop, confectionery, vegetarian_restaurant, ...}, so the corpus
  really does say it is a dessert shop serving vegetarian food, and retrieval offered it for
  exactly that reason. The old refusal came from (b) — reading `primary_type` alone — which is
  the same misreading that was deleting 801 good rows. Exactly two places city-wide match
  vegetarian + dessert-family + open at 03:00, and both qualify only through `types[]`, so the
  request is near-impossible rather than impossible. The bar is now what it should always have
  been: answer with nothing and say why, OR answer with a fallback and label it as one; never
  answer silently. The eval's split is renamed `near_impossible` for the same reason, and the
  genuinely-empty path stays gated deterministically in `tests/e2e/test_retrieval_corpus.py`.
  **Rejected the alternative** (require `primary_type` to carry the family) on cost: it needs
  the family `primary_types` lists completed against 121 unlisted corpus types first, or (b)
  simply returns through that door.

- 2026-08-06 (phase 05): **Three seams were added to phase-04 code so the evals could measure
  the thing rather than a proxy**, which is what `05-evals.md` means by "if an eval needs a
  private hook, fix the pipeline". (a) `compose.propose_itinerary` splits the model call out of
  `compose_itinerary`, because `hydrate` deletes an unoffered `place_id` before validation sees
  it — so `chose_only_provided_ids` read on the hydrated result is 1.0 by construction and says
  nothing about the prompt. The alternative was a second copy of the compose call inside the
  harness, which is how v1's eval harness drifted from production twice. (b)
  `PipelineResult.relaxations` and a `relaxations` key on `/chat/sync` and the SSE `done`
  event: the same information as the relaxation caveats, in a shape a client can branch on and
  an eval can check without string-matching English. (c) `validate()` and
  `itinerary_violations()` take `relaxations` alongside `unfilled_slots`, applying the existing
  rule to the ladder's other output — a neighborhood or price ceiling the ladder openly
  loosened is out of scope for `constraints_satisfied` rather than a failure of it.

- 2026-08-06 (phase 05): **The golden set is authored, not observed, and says so in the file.**
  The plan called for mining the ~30 commonest real query patterns from `user_query_log`; that
  table is empty (verified phase 01), so there is no demand distribution to inherit. 32 cases
  seeded from v1's `configs/eval_queries.yaml` and spread across the corpus: 15 neighborhoods
  plus a city-wide split, four category families plus the no-family path, three price bands, a
  rating floor, a dietary case, morning through late night. Expected ids are derived by
  structured SQL from a hand-written `reference` predicate, never by running the retriever —
  the structural gate (quality floors, hours, price, neighborhood, family) is deliberately
  SHARED with production, since scoring retrieval against rows it could never return measures
  nothing, while the semantics are deliberately NOT shared, since routing them through
  `family_for_request` would let a mis-mapped family move both sides together and cancel out.
  One case was rewritten mid-phase and it is worth recording why: `quick cheap lunch` in the
  Financial District had a four-type reference against ~60 places across 24 types, and
  retrieval's answer (MIXT Salads, sweetgreen) was correct. A broad query with a narrow
  reference is a permanent MISS for a non-bug, and a suite with a permanent MISS in it teaches
  you to skim past misses — so the QUERY was sharpened rather than the reference widened until
  anything counted.

- 2026-08-06 (phase 04): **THIRD cross-AI review**, scoped to the 3-commit delta the first two
  rounds never saw — which was entirely code written to *fix* those rounds, where both previous
  passes found every one of their bugs. Four findings: **three fixed, one rejected.**
  (a) `closed_at_arrival` and `temporal_coherence` keyed their SQL results by `place_id`, so a
  venue picked for two slots collapsed to one verdict — an open 19:00 stop inheriting the 22:00
  "closed" and being DROPPED, or a shut one inheriting "open" and shipping. Reproduced against
  the corpus (two rows in, one key out), fixed with `WITH ORDINALITY`, and the two functions are
  now one `_openness_at_arrival` so they cannot drift. (b) A confirmed closure that could not be
  attributed to a stop fell back to a `slot=None` violation, which neither `repair` nor the drop
  rule can act on — a known-closed venue shipped in silence. It still ships (there is nothing to
  repair), but now carries a caveat, which is the fail-open-but-loudly rule the DB-backed pair
  follows everywhere else. (c) Ranking retry attempts by violation COUNT made "you gave me one of
  the two stops" equal to "$5 over budget", so a retry that fixed the missing stop tied and lost
  the tie-break — throwing away the model call `RETRY_WORTH_IT` had just been widened to spend.
  Costly violations rank first now.
  **Rejected:** finding (d), that `detect_dietary`'s negation guard mis-handles "I do not want
  vegan or vegetarian restaurants". Traced against the code: the word before `vegan` is "want",
  not a negation, so BOTH terms are returned — the reported behaviour ("ignores vegan, records
  vegetarian") does not occur. The general point, that only the immediately preceding word is
  examined, is true and DELIBERATE: widening the window trades a false positive (an over-narrow
  search, which the caveats surface) for a false negative (a dietary filter that silently never
  binds), and that is the wrong trade for the one constraint the ladder may never relax.
  **Worth keeping: nothing had ever exercised the per-slot attribution.** Review 2's headline fix
  was verified by hand against the corpus and never pinned by a test; the test that looked like it
  covered it asserted only that the check *name* appeared, which the unattributable fallback
  satisfies too. Both defects above lived in that blind spot.

- 2026-08-06 (phase 04): **Two more defects found by triaging the review rather than by the
  review.** (a) The round-2 fix for "non-vegetarian" scanned only the FIRST occurrence of a term,
  so "not vegan but my partner is vegan" dropped the constraint entirely — a false negative
  introduced by the fix for the opposite false positive, and the third round running of a fix
  breaking something. A term now counts if it appears un-negated anywhere. (b) A slot with no stop
  was explained by the ladder and by the drop rule, but not by the composer: it can omit a slot,
  or name a `place_id` it was never offered, which `hydrate` drops *before validation sees it*.
  Either way the itinerary shipped short with no caveat while the narrative went on describing a
  venue that is not there — the same "worse lie" the drop rule exists to prevent, through a
  different door. Both doors now get the drop rule's answer: name what is missing, rewrite the
  prose, flag `narrative_superseded` so the client replaces what it rendered. (Product call, put
  to the user before implementing; the user chose fix-now over defer-to-phase-05.)

- 2026-08-06 (phase 04): **The p50 < 6s target is currently MISSED and is being shipped that
  way, honestly labelled, rather than relaxed** (user's call). Shipping commit measures p50
  6.10-6.45s over three runs; all four behavioural checks pass on every run and the other two
  targets are met. It is not the phase-04 code: re-running the **pre-fix** commit today gave
  5.60-8.45s against the 4.05-4.99s the identical code recorded yesterday, interleaved A/B pairs
  put the post-fix code ahead of the pre-fix code twice, and the per-query LLM call count is
  identical (2, 3, 2, 3) across every run. ~93% of a request is provider latency on two calls
  that cannot be parallelised, so there is no lever here worth pulling. Accepted because the
  first SSE frame still lands in ~0.25s: the frontend can stream, and caching is available
  later. Both are phase 06/07 work. `scripts/smoke_chat.py` still exits 1 on this and should.

- 2026-08-05 (phase 04/05 spec): Added a **constraint relaxation ladder** to `retrieve.py`
  (`04-pipeline-backend.md`, new section + task 2b) and matching evals (`05-evals.md` 3b).
  Reason: flailing out of an over-constrained query is the one capability the v1 agent loop
  provided for free, and the pipeline replaces it with nothing. Real city queries
  over-constrain constantly, so without it the pipeline returns short or empty itineraries
  and looks broken. Ladder order radius -> specificity -> price(+1 max) -> drop slot; opening
  hours, business status, and dietary constraints are NEVER relaxed; every relaxation must
  surface in the response caveats. Gated by `relaxation_reported = 1.0` (no silent
  relaxation) and `relaxation_restraint >= 0.9` (the ladder must not mask weak retrieval).

- 2026-08-05 (phase 04): **The live smoke test found four bugs that every faked-model test
  passed straight through**, which is the argument for having it. (a) "under $15 a head" came
  back as `price_max=15` on a 0-4 scale and crashed the request with a 500 — OpenAI's
  structured outputs ignore `minimum`/`maximum`, so the prompt is guidance, never a guarantee.
  Out-of-range values are now read as the dollars they plainly are, NOT clamped, since clamping
  15 to 4 turns "cheap" into "very expensive". (b) gpt-4o-mini did not label "vegan" as
  dietary, so no filter bound and a vegan dessert request returned a pizza and shawarma shop;
  `parse.detect_dietary` now scans the message server-side. (c) **The injected `now` was
  rendered in UTC**, so at 19:58 on a Wednesday the prompt said "Right now it is Thursday
  02:58 in San Francisco" — wrong hour and wrong day, in the exact input the whole `TimeHint`
  design exists to stop the model guessing at, and it drives the opening-hours filter. Caught
  by reading a narrative that said "around 02:58" for an evening request. (d) The smoke harness
  itself measured TTFB through httpx's in-process transport, which buffers, so it reported 9s
  for a pipeline that delivers its first frame in 0.24s. A latency harness that cannot measure
  latency invites you to relax the target it exists to check.

- 2026-08-05 (phase 04): **A stop that still fails validation after repair AND the bounded
  retry is now dropped, not shipped** (product decision, user's call). Category and
  opening-hours failures mean "this is the wrong place" and "it is shut" — recommending a pizza
  shop for a vegan dessert request is worse than saying nothing. Budget and rating misses are
  genuine compromises and still ship with a caveat; pinned slots are exempt and caveated
  instead, since the user asked to keep them. Dropping then exposed a worse bug than it fixed:
  the narrative had been written while those stops were still in the itinerary, so the live run
  returned zero stops alongside prose recommending Nobhill Pizza & Shawarma. It is rewritten
  deterministically on a drop rather than regenerated, because a fourth model call would break
  the budget and the facts are already known.

- 2026-08-05 (phase 04): **`serves_vegetarian` does not mean vegan.** It binds the filter
  (which narrows correctly) but no longer counts as enforceable, so vegan earns a caveat rather
  than an implied guarantee — a vegetarian bakery uses butter and eggs, and that column is
  exactly why the corpus offered a pizza shop for "vegan dessert". Only `vegetarian` is
  claimed as enforceable. halal, kosher and gluten-free have no column at all.

- 2026-08-05 (phase 04): **SECOND cross-AI review**, scoped to the ~475-line delta the first
  pass never saw (the drop rule, the deterministic narrative rewrite, the retry gate, the
  timezone fix, the model swap). Five findings, all real, all fixed. The serious one:
  `temporal_coherence` was emitted as ONE itinerary-wide violation with `slot=None`, and both
  `repair` and the drop rule skip slotless violations -- so a closed venue could never be
  substituted and never be dropped, which is most of what those two exist for. The drop rule
  was half-broken from the moment it shipped. Violations are now attributed per stop via
  `closed_at_arrival`, verified against a real closed venue in the corpus. Also: the narrowed
  retry gate silently shipped short itineraries (`stop_count_satisfied` is unrepairable but
  very much retryable, so it joins `RETRY_WORTH_IT`); `detect_dietary` read "non-vegetarian" as
  a requirement FOR vegetarian; and the smoke harness leaked its uvicorn on the failure path,
  so the next run would have benchmarked the stale server while reporting it as current.
  It independently found the stale-arrival-chain bug after a drop, which I had found and fixed
  an hour earlier -- the one case where the two passes agreed.

  **Worth keeping: a second review of the delta was worth as much as the first.** Every one of
  those five is in code written to FIX the first review, which is exactly where confidence is
  highest and attention lowest.

- 2026-08-05 (phase 04): **Cross-AI review** (codex, bugs-only, against the phase-04 diff)
  returned 8 findings. Six confirmed and fixed, one already fixed before it landed, one
  rejected on evidence. The most serious was real and in the safety path: `relax.soften`
  compared whitespace tokens, so dietary `"gluten-free"` against query `"gluten free bakery"`
  protected NOTHING and softened to `"bakery"` — silently relaxing the one constraint the
  ladder may never touch. Three of four punctuation variants were affected. The existing tests
  missed it because every case happened to tokenise identically on both sides. Also fixed:
  validation ran before `retime` so a re-timed stop could be shipped past closing (now a
  post-routing re-check, as a caveat); `retime` dropped the dwell time of un-geocoded stops;
  a pinned slot bypassing the hours filter was scheduling a closed restaurant silently; and a
  DST-gap wall time resolved to a nonexistent local datetime. **Rejected:** `_partial_narrative`
  matching a `"narrative"` substring inside a stop rationale — not reproducible, because quotes
  inside a JSON string are escaped, so the bare marker never appears. Verified by construction
  rather than by argument.

- 2026-08-05 (phase 04): **Three bugs found by RUNNING the pipeline, none findable by unit
  test.** (a) pgvector's HNSW scan takes its `ef_search` nearest vectors and applies the WHERE
  clause afterwards, so a selective filter returned zero rows while matching rows existed
  ("cafes open at 03:00" is 2 of 5,855). That lands on the relaxation ladder, whose entire job
  is tightly-filtered slots: every rung came back empty and the slot was reported as an honest
  "could not find anything" while the data was there. Fixed with pgvector 0.8 iterative index
  scans (`hnsw.iterative_scan = strict_order`, `max_scan_tuples = 20000`), pinned by a unit
  test and a corpus test. (b) Composed stops had no `arrival_time`, because the model is not
  asked for times; `temporal_coherence` silently passes a stop with no arrival time, so the
  opening-hours check would have verified nothing. `geo.seed_arrival_times` now lays down
  haversine estimates before validation. (c) `repair` substituted candidates guaranteed to
  fail: retrieval's category filter matches the `types[]` array (deliberately broad) while
  `category_matches` reads `primary_type`, so a bar slot's list holds a "Californian
  Restaurant". It now prefers a candidate that will not immediately violate.

- 2026-08-05 (phase 04): **A requested category resolved differently in retrieval and in
  validation**, so a correct bar in a slot categorised `"bar"` was a `category_compliance`
  violation on EVERY request, dispatching `repair` after a mismatch that never happened.
  `SlotSpec.category` allows three spellings and `parse` emits the bare family name; retrieval
  had a private lookup for that, validation went through `family_of`, which only knows the
  Title Case values from the `primary_type` column. Single-sourced as
  `filters.family_for_request`. An uninterpretable category (e.g. "ramen", which names no
  family) now ABSTAINS rather than reporting a violation `repair` could never clear. Surfaced
  by a cross-AI test-writing pass that reported it as a harmless asymmetry; it was live.

- 2026-08-05 (phase 04): **The phase file's retrieval spec contradicted itself** and was
  resolved toward concurrency. It says slot n anchors on "slot n-1's top candidate" AND that
  all slots run concurrently; chaining n on n-1 serialises the fan-out. Slots 1..n now anchor
  on **slot 0**, which keeps one wave and also keeps the itinerary compact rather than letting
  it drift across the city one hop at a time. Slots n>0 use `semantic_search` with a radius
  filter rather than `nearby()`: `nearby` orders by distance alone, so "dessert near dinner"
  returns the closest dessert place rather than the best one within walking distance.
  `nearby()` stays exported and tested for `repair`-style nearest-first callers.

- 2026-08-05 (phase 04): **Validation failure modes split** (product call, user decision). The
  seven pure checks FAIL CLOSED; the two DB-backed ones (`temporal_coherence`,
  `constraints_satisfied`) FAIL OPEN with a user-visible caveat. Phase 04's redefinition of
  hallucinated-IDs as "not in the candidate lists" makes the load-bearing check pure, so
  failing closed on it costs nothing. `validate()` returns a `ValidationResult{violations,
  caveats, unverified_checks}` rather than the spec's `list[Violation]`, because a caveat must
  NOT drive repair: there is nothing to repair about a database being unreachable, and letting
  one trigger the bounded compose retry spends an LLM call to re-learn that Postgres is down.
  It also takes a 4th arg `unfilled_slots`, so a slot the ladder honestly dropped is not
  counted a second time as a stop-count violation.

- 2026-08-05 (phase 04): **The ladder's pure decision logic lives in `app/pipeline/relax.py`**,
  not inside `retrieve.py` as the phase file said. Separating "what to try next" from "go get
  it" is what lets the never-relax rules be tested without a corpus, which matters because
  those are safety properties: a test that depends on corpus contents is how a safety rule
  quietly stops being tested. Opening hours, business status and dietary requirements are not
  expressible as rungs at all -- they live in the base filters every rung shares -- so no code
  path can relax one. Verified by mutation: dropping dietary protection, bumping price two
  levels, and applying a relaxation without reporting it each turn the suite red.

- 2026-08-05 (phase 04): **`UserConstraints.must_be_open` is deliberately not honoured.**
  Retrieval always filters on opening hours at the slot's estimated arrival, because the plan
  puts openness in the never-relaxed set and "a closed restaurant is not a weaker match, it is
  a bad recommendation" should not be switchable off by accident. That is also what makes
  `Candidate.open_at_target` true by construction.

- 2026-08-05 (phase 04): **Dietary requirements are only partly enforceable, and the response
  says so.** `serves_vegetarian` is the one dietary column in the schema, so vegan/vegetarian
  bind a real filter; halal, kosher and gluten-free have no column and can only ride the query
  text into the vector search. `retrieve.unenforceable_dietary` surfaces those as a caveat
  rather than letting the answer imply a guarantee the data cannot support.

- 2026-08-05 (phase 04): **`retrieval.k` was dead config in phase 03** -- declared, wired
  through env, read by nothing. Phase 04 gave it its intended meaning (candidates per slot,
  default 8) rather than adding a second knob beside a dead one. `MIN_CANDIDATES` is new and
  documented in `.env.example`.

- 2026-08-05 (phase 04): **`retime` diverges from v1 on missing coordinates.** v1's node was
  all-or-nothing: unless every stop had lat/lng it kept every haversine estimate. v2 routes
  the geocoded run and leaves the rest untouched, because one place missing coordinates is a
  hydration gap, not a routing failure, and should not discard real routing for every other
  stop.

- 2026-08-05 (phase 04, task 1): **models.py collision resolved by splitting composer output
  from pipeline state**, not by picking one of the two `Stop` shapes. The phase-04 spec's
  `Stop{slot, place_id, arrival_time, rationale}` is really the *composer's output schema*, so
  it lands as `ComposedStop{slot, place_id, rationale}` (+ `ComposedItinerary`), and phase 03's
  14-field `Stop` stays as the hydrated pipeline type. Rationale: the composer must not be asked
  for lat/lng/rating/booking_url, which the server already holds authoritatively — inviting the
  model to emit them is the same class of mistake as letting it invent a place_id.
  `Stop` gains `slot: int` (**required**, same argument as `source`: `repair` substitutes from
  ITS slot's candidate list, and a dropped slot makes position != slot). `Itinerary` gains
  `narrative`. The `Itinerary.model_fields` guard was widened to exactly
  `{constraints, stops, narrative}` deliberately, with a comment that it may only ever widen for
  another *output* field, never for a counter, message list, revision hint or step budget.
  `PlanSpec` **holds** a `UserConstraints` instead of restating neighborhood / num_stops /
  walking budget, and walking budget stays in **meters**, not the spec's minutes, so there is
  one unit in the system and one source of truth for the fields validate.py reads.

- 2026-08-05 (phase 03b): **Postgres was un-blocked from the Oracle box.** Phase 02 blocks the
  A1 *instance*; it never blocked Postgres itself. The database now runs locally in Docker from
  the same image and the same phase-01 dump (see "Local database" above). This is not a
  workaround-by-mocking: it is the same Postgres 18.4 + pgvector 0.8.6 with all 5,855 places and
  their real embeddings, so retrieval quality in phase 04 is measured against the real corpus.
  The Oracle box remains required for deploy, TLS and backups, not for correctness work.

- 2026-08-05 (phase 03b): **Two commands the plan documented do not work as written**, both
  found by running them rather than reading them. (a) The PG18 Docker image refuses a volume
  mounted at `/var/lib/postgresql/data` and exits 1 — PG18 stores data in a major-version
  subdirectory, so the mount must be `/var/lib/postgresql`. Phase 02's compose file must use the
  new path or the box will not start. (b) `pg_restore` has **no** `--exclude-table` flag; only
  `pg_dump` does. Excluding `place_relations` needs a TOC list (`pg_restore -l` -> `grep -v` ->
  `pg_restore -L`), which is also more auditable — it showed all 8 excluded entries up front.

- 2026-08-05 (phase 03b): **The two schema paths did not converge, and now do.** Nobody had
  ever diffed `alembic upgrade head` on a fresh DB against `one_time_db_cleanup.sql` on the
  restored one. They differed: Postgres 17+ records `NOT NULL` constraints in `pg_constraint`
  under real names, and `ALTER TABLE ... RENAME TO` does not follow them, so five constraints
  stayed `place_embeddings_v2_*_not_null` on the restored path. Exactly the divergence the
  cleanup script's own header warned about, and invisible to the read-review and to the codex
  review that both checked this file. Fixed with five `RENAME CONSTRAINT` statements, re-run
  from a clean restore, and the schema diff is now empty. Residual, deliberate: v1's inline
  *comments* inside `place_is_open` survive on the restored path, because the alternative is a
  second copy of 70 lines of PL/pgSQL. Executable source is md5-identical; the trailing sanity
  block carries the query that proves it. **Lesson worth keeping: "two experts read it and
  agreed" did not catch a defect that one `diff` did.**

- 2026-07-15: Plan authored from the v1 codebase review (3 explorer reports). DB target: Neon.
- 2026-08-05: Infra retargeted from Neon + Render + Vercel to a single Oracle Cloud Always
  Free A1 instance (Postgres 18 + pgvector + API + Caddy). Drivers: source is PG18 and
  pg_restore cannot downgrade a major version; free managed tiers all had demo-visible cold
  starts; 24 GB / 200 GB headroom vs 512 MB / 0.5 GB.
- 2026-08-05: MLflow abandoned entirely (program over, v2 never used it at runtime). GCP
  Terraform state abandoned; v2 gets a fresh OCI config written in phase 07.
- 2026-08-05: Terraform is written *after* the box works by hand, then `terraform import`
  against the running instance until `plan` is clean. Rationale: Always Free reclaims idle
  compute and A1 capacity is scarce, so a one-command rebuild has real value; but writing
  IaC before the box's shape is settled is yak-shaving.
- 2026-08-05: Project is being finished as a portfolio/interview artifact, not coursework.
  That makes phases 05 (evals, the measurable-quality story) and the latency numbers in 07
  worth doing properly rather than skipping.
- 2026-08-05: v2 repo created up front (github.com/pjnhek/city-concierge, public) holding
  only `rebuild_plan/`, instead of being created in phase 03. Reason: one copy of the plan
  in its final home from day one, and v1 never has to be modified at all. `rebuild_plan/`
  was removed from the v1 working tree; it was never committed there.
- 2026-08-05: `START-HERE.md` added as the human-facing runbook. The phase files are written
  for agent sessions; nothing was written for the operator.
- 2026-08-05 (phase 01): Instance was already `SUSPENDED` / `BILLING_ISSUE` — billing account
  `mlops-3` had closed, and `gcloud sql backups list` returned 0 items, so the deadline risk in
  `01-data-rescue.md` had already fired. Recovered by linking project `mlops-491820` to open
  billing account `01ECB5-4F0D38-D1E363` (msds694); the instance auto-resumed in ~15 min
  (`SUSPENDED` → `MAINTENANCE` → `RUNNABLE`). Billing was **unlinked again the same day** once
  the dump verified — total meter time ~35 min, well under $1. Project `mlops-491820` is
  deliberately left `ACTIVE` (not deleted) until phase 02's restore verifies; to re-dump, run
  `gcloud billing projects link mlops-491820 --billing-account=01ECB5-4F0D38-D1E363` and wait
  ~15 min for `RUNNABLE`. **Delete the GCP project only after phase 02 passes** — and do any
  `terraform destroy` before `gs://mlops-491820-terraform-state` goes away.
- 2026-08-05 (phase 01): `user_query_log` is **empty — 0 rows, exact `count(*)`**, table size
  24 kB. The plan called it irreplaceable user telemetry; it was never populated. Nothing was
  lost, but v2 should not plan any feature around inheriting historical demand signal, and the
  belt-and-suspenders `user_query_log_*.sql` is a 901-byte schema-less stub by consequence.
- 2026-08-05 (phase 01): Source DB is **1163 MB**, not the "tens of MB" the plan assumed.
  `place_relations` alone is 810 MB (427 MB heap / 383 MB indexes) at 2,021,552 rows.
  `place_embeddings_v2` HNSW index is 46 MB. Dropping the leave-behind tables (`place_embeddings`
  120 MB, `city_chunks` 32 kB) reclaims ~120 MB. Note the phase-00 "~350 MB post-slimming"
  figure assumes `place_query_hits` (36 MB) and most of `place_relations` (810 MB) are also
  dropped or pruned — decide that explicitly in phase 02, because keeping `place_relations`
  whole means ~1 GB, not 350 MB. Either way it fits the 50 GB boot volume comfortably.
- 2026-08-05 (phase 01): Auth used IAM DB auth (`cloudsql.iam_authentication = on`,
  `gcloud sql generate-login-token` as the password, user `pjnhek@gmail.com`), not the
  `POSTGRES_PASSWORD` from v1 `.env` — that password is the local Docker DB's, not Cloud SQL's.
- 2026-08-05 (phase 01): Local `pg_dump` was 17.7 (Postgres.app) and cannot dump a PG18 server;
  installed `postgresql@18` (18.4). Phase 02 must export
  `PATH="/opt/homebrew/opt/postgresql@18/bin:$PATH"` before any `pg_restore`.
- 2026-08-05 (phase 01): Off-machine copy went to iCloud Drive
  (`~/Library/Mobile Documents/com~apple~CloudDocs/db_backups/city_concierge/`), checksum-verified
  at the destination against `SHA256SUMS.txt`. **Caveat for phase 02:** with "Optimize Mac
  Storage" on, iCloud can evict the local blob and leave a placeholder — the file still lists
  at full size but must download before it is usable. Restore from the **local** copy
  (`~/db_backups/city_concierge/city_concierge_2026-08-05.dump`, 151 MB) and treat iCloud as
  the backup-of-last-resort, not an instant-access source. A third copy on an external disk
  would be immune to this.
- 2026-08-05 (phase 00): **A1 launch retry loop** is `scripts/oci_launch_retry.sh`, running
  detached via `nohup ... > /tmp/a1-launch.log 2>&1 &`. It uses the DEFAULT session-token
  profile and self-refreshes every ~20 min (good for roughly 24h per browser login). Two
  things learned building it, both worth keeping: (a) the `[APIKEY]` profile authenticates
  GET requests but returns **401 on the instance-launch POST** — undiagnosed, so API-key auth
  is not a working substitute for the session token here; (b) the idempotence check must
  **fail closed** — an early version tested "list output is non-empty", which an expired-session
  re-auth prompt on stdout satisfied, so the script reported "instance already exists" and
  exited without ever launching. Any guard that treats an error as a state reading is a bug.
- 2026-08-05 (phase 00): **Always Free A1 was halved to 2 OCPU / 12 GB on 2026-06-15**
  (1,500 OCPU-hours + 9,000 GB-hours/month, down from 3,000 + 18,000), shipped as a silent
  docs edit with no announcement. Every pre-June guide saying "4 OCPU / 24 GB free" is stale;
  on this PAYG tenancy 4/24 would bill roughly $25-30/month. Instance sized 2/12.
- 2026-08-05 (phase 03): **`ItineraryState` does not survive the port.** v1's graph state
  carried LangChain `BaseMessage`s under a LangGraph `add_messages` reducer plus step
  counters, revision hints and forced-commit telemetry, all of which existed to drive the
  tool loop. Every check in `checks.py` only ever read `state.stops` and `state.constraints`,
  so v2 defines `Itinerary{constraints, stops}` in `app/pipeline/models.py` and the checks
  take that. A unit test asserts `Itinerary.model_fields == {"constraints", "stops"}` so the
  loop cannot creep back in through this door.
- 2026-08-05 (phase 03): Two files were added that the phase-03 target tree did not list,
  because the port does not compile without them. `app/pipeline/models.py` was scheduled for
  phase 04, but `validate.py` needs `Stop`/`UserConstraints`; it holds the non-graph subset of
  v1 `app/agent/state.py`. `app/geo.py` (v1 `app/agent/planning.py`) sits at app level, not
  under `pipeline/`, because both `pipeline/validate.py` and `services/directions.py` need
  `haversine_m` and neither is a parent of the other. v1's `remaining_walking_budget_m` and
  `suggested_radius_m` were dropped with the loop that sized the next tool call.
- 2026-08-05 (phase 03): `refinement_minimal_edit` **dropped** (the phase file authorized
  this). It was ~230 of `checks.py`'s 631 lines, coupled to eval-harness
  `state.scratch['refinement_context']` / `['prior_committed_stops']` payloads and to a
  multi-turn refinement flow v2 does not have. The other 9 checks ported intact. It comes
  back if and when v2 gains a refinement turn.
- 2026-08-05 (phase 03): `itinerary_violations` still **fails open** on DB errors (a check
  that cannot reach Postgres is skipped, not counted as a violation). In v1 that was benign:
  the check ran inside the revision loop, so a blind pass had a loop behind it. In v2 this
  function IS the runtime guard, with nothing after it, so a DB outage ships an unvalidated
  itinerary. Behavior ported unchanged on purpose. **Phase 04 must decide** whether a subset
  (at minimum `no_hallucinated_place_ids`) should fail closed instead.
- 2026-08-05 (phase 03): `BookingProvider` is v1's `Provider` literal exactly:
  `resy | tock | opentable | google_maps | unknown`. An earlier draft invented
  `yelp | website`; v1 has no Yelp detection anywhere in the tree, and `google_maps` vs
  `unknown` are two different frontend buttons ("Open in Google Maps" vs "Open venue
  website"), so collapsing them would mislabel the affordance. Caught by the porting
  subagent, which stopped rather than reshaping shared type surface.
- 2026-08-05 (phase 03): The ingest script **loses query-level resumability**. v2's schema
  drops `places_ingest_query_checkpoints`, `places_ingest_query_proposals` and
  `place_query_hits`, so an interrupted run restarts from the first seed query. `upsert_places`
  is idempotent, so a restart re-spends Google API calls but does not duplicate rows. The
  phase file said to prefer simplifying the script over re-adding a table; this is the cost.
- 2026-08-05 (phase 03): `configs/model.yaml` is wired into `app/config.py` via
  `load_model_config()`, with env vars overriding the file. Without that the file would be
  decoration and phase 04 would have to invent the loader. `app/db_pool.py` was merged into
  `app/db.py` (the v1 split existed to isolate FastAPI wiring; v2 has one dependency
  function). There is deliberately no module-level `settings` singleton in v2.
- 2026-08-05 (phase 03): `.env.example` claimed to document every variable the app reads and
  did not: eight were missing (`EMBEDDING_MODEL`, `EMBEDDING_TABLE`, `RETRIEVER_K`,
  `LLM_TEMPERATURE`, the two `DB_POOL_*`, `API_TITLE`, `API_VERSION`). `EMBEDDING_MODEL`
  matters most, because `scripts/embed_places.py` now reads it instead of v1's separate
  `PLACES_EMBED_MODEL` so there is one source of truth for the embedding model.
  `tests/unit/test_env_example.py` now fails the build on drift in either direction: a
  setting nothing documents, or a documented setting nothing reads.
- 2026-08-05 (phase 03): `chain_arrival_times` now raises `ValueError` on too few leg
  durations where v1 raised `IndexError` from an out-of-range index. Retiming with a short
  leg list is a caller bug and should say so. (Cross-AI review flagged this as a fidelity
  break for a caller catching `IndexError`; no such caller exists. v1's only caller,
  `app/agent/graph.py:764`, catches bare `Exception`, and `IndexError` appears nowhere in
  v1's `app/`. Kept.)
- 2026-08-05 (phase 03): **Cross-AI review** (`codex exec review` against the phase-03 diff)
  found 2 real defects, both fixed, plus 1 rejected on verification (the `IndexError` item
  above). It found nothing in `validate.py`, `retrieve.py`, `filters.py`, `booking.py` or
  `directions.py`, and nothing in the SQL: it independently confirmed the migration and
  `one_time_db_cleanup.sql` view bodies are byte-identical, the cleanup's drop/rename
  ordering is valid, and the index/constraint names converge. That is a reading, not a run;
  03b still has to execute both.
- 2026-08-05 (phase 03): `Stop.source` is **required**, not defaulted. An earlier draft gave
  it `= "google_places"`; v1 required it, and the field exists precisely to distinguish
  Google places from a future editorial source, so a default would let a mapper that forgets
  it mint false provenance instead of failing validation. `PlaceHit.source` is required for
  the same reason, so every Stop built from retrieval already carries a real value.
- 2026-08-05 (phase 03): `return_connection` now degrades to closing the connection when
  `putconn` hits a pool that was closed after `_pool` was read. Lifespan shutdown can run
  while a request is in flight; `closeall()` has already closed the socket, but psycopg2
  raises `PoolError` on the late return, and this is called from a `finally`, where that
  would replace the request's own exception. Inherited unchanged from v1's `db_pool.py`,
  which has the identical race. Unrelated `putconn` failures still propagate.
- 2026-08-05 (phase 00): Boot volume 50 GB, not 100. Post-slimming the DB is ~350 MB, and
  47 GB of the 200 GB free block-storage allowance is already spent on poc-scraper.
- 2026-08-05 (phase 00): OCI **budgets are alert-only and cannot cap spend**; compartment
  quota policies are the only hard control. Gotchas found the hard way, for whoever writes
  the phase-07 Terraform: (a) quota family names differ from limits service names —
  memory lives under `compute-memory`, not `compute-core`; (b) a blanket
  `zero <family> quotas` beats a later `set` during *enforcement* even though the
  read API reports the `set` value, so use explicit `set` statements only; (c) quota changes
  propagate slowly and a **deleted** policy keeps being enforced by OCID for minutes
  afterward. Guardrail was verified by attempting a 4-OCPU launch and confirming
  `QuotaExceeded` — an untested control is not a control.
