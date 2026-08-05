# Rebuild Progress

Update this file at the end of every working session (status + one-line note + date).
This replaces GSD's `.planning/STATE.md` — it is the only cross-session state file.

| Phase | Status | Note | Date |
|---|---|---|---|
| 00 Oracle signup + A1 capacity | ⏸ blocked: **Out of host capacity** | compartment/VCN/subnet/security-list/quotas all done; only the A1 launch is blocked. Retry with `scripts/oci_launch_retry.sh` | 2026-08-05 |
| 01 Data rescue | ✅ done | dump verified, 2 locations. Source DB **1163 MB** (size the Oracle volume from this) | 2026-08-05 |
| 02 Oracle box + DB + backups | ☐ not started | | |
| 03 Repo scaffold | ☐ not started | | |
| 04 Pipeline backend | ☐ not started | | |
| 05 Evals | ☐ not started | | |
| 06 Frontend | ☐ not started | | |
| 07 Deploy + CI + Terraform | ☐ not started | | |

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

**API-key auth is now set up** (2026-08-05): profile `[APIKEY]` in `~/.oci/config`, key at
`~/.oci/keys/city_concierge_api.pem`, fingerprint `d7:df:76:...`. It does not expire. The
retry script defaults to it. Run detached so it outlives any terminal or Claude session:

```bash
nohup ./scripts/oci_launch_retry.sh --allow-fallback > /tmp/a1-launch.log 2>&1 &
tail -f /tmp/a1-launch.log
```

Note: a freshly uploaded API key takes ~1 minute to propagate before it authenticates.

## Decisions log

Record any deviation from the plan files here (what changed, why), so later sessions
don't re-litigate. Keep it to one line per decision.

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
