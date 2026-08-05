# 01 — Data rescue: pg_dump from Cloud SQL

**Goal:** A verified local dump of the production database before GCP access lapses.
This is the only phase with a deadline risk — the data (especially `user_query_log`,
which is real user telemetry) is unreproducible if the instance is suspended.

**This dump is the only copy.** Automated backups are *disabled* on the instance
(`infra/sql.tf:33-35`: `backup_configuration.enabled = false`, PITR off). There is no
snapshot to fall back on. Run this phase before anything else in the rebuild.

**Prereqs:** `gcloud` authenticated with project access; `cloud-sql-proxy` binary
(already used by `make test-integration-cloud`, see v1 `Makefile:369-392`); Postgres 18
client tools. The server is `POSTGRES_18` (`infra/sql.tf:3`) and `pg_dump` cannot dump
from a server newer than itself, so check `pg_dump --version` first and if it is below 18:

```bash
brew install postgresql@18
export PATH="$(brew --prefix postgresql@18)/bin:$PATH"
pg_dump --version   # must report 18.x
```

**Not being rescued (decided 2026-08-05):** MLflow experiment history on the
`mlflow-server` VM (v2 has no MLflow, and the program is over) and the Terraform state in
`gs://mlops-491820-terraform-state` (v2 infra is Oracle, written fresh). Both are
intentionally abandoned. If you later want the GCP resources torn down cleanly rather
than deleted with the project, do the `terraform destroy` before the bucket goes away.

**Port note (this machine):** 5432 is squatted by Postgres.app, 5433 is the local Docker
DB. Run the proxy on **5434**.

## Tasks

- [x] **1. Identify the instance and database names** (don't trust memory — verify):

```bash
gcloud sql instances list --project mlops-491820
gcloud sql databases list --instance <INSTANCE_NAME> --project mlops-491820
```

Expected: instance `mlops--city-concierge` (double dash), region visible in output.
Record the exact `<PROJECT>:<REGION>:<INSTANCE>` connection name and `<DB_NAME>`.

- [x] **2. Start the proxy** (separate terminal, leave running):

```bash
cloud-sql-proxy <PROJECT>:<REGION>:<INSTANCE> --port 5434
```

- [x] **3. Dump — custom format (full) + plain SQL of the irreplaceable table:**

```bash
mkdir -p ~/db_backups/city_concierge
cd ~/db_backups/city_concierge

# Full dump, custom format (compressed, selective-restore capable)
pg_dump -Fc -h 127.0.0.1 -p 5434 -U <DB_USER> -d <DB_NAME> \
  -f city_concierge_$(date +%F).dump

# Belt-and-suspenders: plain SQL copy of the unreproducible demand signal
pg_dump -h 127.0.0.1 -p 5434 -U <DB_USER> -d <DB_NAME> \
  --data-only --table=user_query_log \
  -f user_query_log_$(date +%F).sql
```

Password: the `POSTGRES_PASSWORD` from the v1 `.env`. If IAM-auth is the only working
path, mirror the token flow in v1 `Makefile:369-392` (`gcloud sql generate-login-token`
as the password, user = the IAM account).

- [x] **4. Capture row counts AND sizes from the source** (row counts verify the restore in
  phase 02; sizes tell you how much disk the Oracle volume needs and confirm the corpus is
  the size we think it is):

```bash
psql -h 127.0.0.1 -p 5434 -U <DB_USER> -d <DB_NAME> -c "
SELECT relname, n_live_tup FROM pg_stat_user_tables ORDER BY relname;" \
  | tee ~/db_backups/city_concierge/source_row_counts_$(date +%F).txt

psql -h 127.0.0.1 -p 5434 -U <DB_USER> -d <DB_NAME> -c "
SELECT pg_size_pretty(pg_database_size(current_database())) AS total_db_size;
SELECT relname,
       pg_size_pretty(pg_total_relation_size(relid)) AS total,
       pg_size_pretty(pg_relation_size(relid))       AS heap,
       pg_size_pretty(pg_indexes_size(relid))        AS indexes
FROM pg_catalog.pg_statio_user_tables
ORDER BY pg_total_relation_size(relid) DESC;" \
  | tee ~/db_backups/city_concierge/source_sizes_$(date +%F).txt
```

The interesting number is `place_embeddings_v2`'s index size — that is the HNSW index, and
it is the one thing that grows faster than the row count suggests.

- [x] **5. Copy the dump somewhere off-machine** (Drive/iCloud/external disk). A dump that
  exists in one place doesn't exist.

## Verification

```bash
# Dump is structurally valid and contains the load-bearing tables:
pg_restore -l city_concierge_*.dump | grep -E "places_raw|place_embeddings_v2|user_query_log|place_relations"
```

Expected: one TABLE (and TABLE DATA) entry per grep'd name. Also confirm the dump file
size is plausibly tens of MB, not KB.

**Exit criteria:** dump + `user_query_log.sql` + row-count file + size file exist locally
AND in one off-machine location; `pg_restore -l` shows all core tables. Record the total DB
size in `PROGRESS.md` (phase 02 sizes the Oracle block volume from it). Update `PROGRESS.md`.

## Starter prompt

> Read `rebuild_plan/README.md`, `rebuild_plan/PROGRESS.md`, and
> `rebuild_plan/01-data-rescue.md` in this repo, then execute phase 01. The proxy and
> gcloud login are interactive — tell me the exact commands to run with `!` where you
> can't run them yourself. Verify per the phase file before calling it done.
