# 02 — Oracle box + DB migration: Postgres 18 + pgvector on OCI Always Free

**Goal:** One Oracle Ampere A1 instance running Postgres 18 + pgvector in Docker, holding
the full dataset, proven equivalent to the source, with nightly backups to OCI Object
Storage. After this phase, GCP is no longer needed for anything.

**Prereqs:** Phase 01 dump + `source_row_counts.txt` + `source_sizes.txt`. An Oracle Cloud
account (user signs up; agent stops and hands back if none exists).

**Why one box instead of managed services:** the source is Postgres 18 (`infra/sql.tf:3`)
and `pg_restore` does not support restoring into an older major version, so a managed
target stuck on 17 is a non-starter without a lossy plain-SQL round-trip. Running
`postgres:18` yourself sidesteps it entirely. Secondary wins: no scale-to-zero cold start,
200 GB of disk instead of 0.5 GB, Postgres on localhost for the API (no pooler, no TLS
handshake per connection), and one vendor instead of three.

## Start the signup NOW, before phase 01 finishes

A1 capacity is a lottery. "Out of host capacity" is chronic and can take days of retries in
a busy region. Two things to do the moment you read this, in parallel with the dump:

1. **Sign up.** Requires a credit card for identity verification; Always Free resources are
   not charged. Do not upgrade to Pay As You Go unless you decide you want to.
2. **Pick the home region deliberately — it cannot be changed later.** `us-sanjose-1` or
   `us-phoenix-1` for the Bay Area. If the A1 shape is unavailable there for days, that is
   the cost of the choice, so check availability before committing if you can.
3. **Grab the A1 instance as soon as one is available**, even before the dump is verified.
   An idle instance costs nothing and holds your capacity.

## Free-tier budget (stay inside these)

| Resource | Always Free ceiling | This project |
|---|---|---|
| Ampere A1 | **2 OCPU + 12 GB RAM total** (halved 2026-06-15) | 1 VM, 2 OCPU / 12 GB |
| AMD E2.1.Micro | 2 instances | 0 here (optional watchdog in phase 07) |
| Block storage | 200 GB total, across all volumes | 50 GB boot on the A1 (47 GB already used by poc-scraper) |
| Object storage | 10 GB Standard on a paid/PAYG account (20 GB total only on pure Free Tier) | backup bucket, lifecycle-expired |
| Egress | 10 TB/month | not a constraint |

## Tasks

- [ ] **1. Create the A1 instance**: shape `VM.Standard.A1.Flex`, **2 OCPU / 12 GB**,
  image **Ubuntu 22.04 aarch64**, boot volume **50 GB**, SSH key
  `~/.ssh/city_concierge_oracle`. Assign a public IPv4. Record the public IP in `PROGRESS.md`.

  **2 OCPU / 12 GB is the whole Always Free A1 allowance as of 2026-06-15**, when Oracle
  halved it from 4/24 (1,500 OCPU-hours + 9,000 GB-hours per month, down from 3,000 +
  18,000) with no announcement. On a Pay As You Go tenancy, asking for 4/24 bills roughly
  $25-30/month. Do not copy the 4/24 figure from older guides.

- [ ] **2. Open ports in the VCN security list** (user, in console): ingress `0.0.0.0/0` on
  TCP **80** and **443**. Port 22 is open by default. **Do not open 5432.**

- [ ] **3. Fix the instance firewall** — this is the single most common Oracle Cloud
  stumbling block. Oracle's Ubuntu images ship iptables rules that drop traffic even after
  the security list allows it:

```bash
ssh ubuntu@<PUBLIC_IP>
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save
sudo iptables -L INPUT -n --line-numbers   # confirm the ACCEPT rules sit above the REJECT
```

- [ ] **4. Install Docker** and enable it at boot (the v1 MLflow VM died on every reboot
  because it was started with `nohup`; everything here runs under systemd or Docker restart
  policies, never `nohup`):

```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu && exec sudo su - ubuntu
sudo systemctl enable --now docker
```

- [ ] **5. Bring up Postgres 18 + pgvector.** Create `~/stack/docker-compose.yml`. Note
  that the port is bound to `127.0.0.1` only — Postgres is never reachable from the
  internet, and the API will reach it over the Docker network:

```yaml
services:
  db:
    image: pgvector/pgvector:pg18
    restart: unless-stopped
    environment:
      POSTGRES_USER: cc
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: city_concierge
    ports:
      - "127.0.0.1:5432:5432"
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U cc -d city_concierge"]
      interval: 10s
      timeout: 5s
      retries: 5
volumes:
  pgdata:
```

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -base64 24)" > ~/stack/.env   # save it to your password manager
cd ~/stack && docker compose up -d && docker compose ps
```

- [ ] **6. Copy the dump to the box and restore there** (faster than restoring over the
  network, and it needs no exposed port):

```bash
scp ~/db_backups/city_concierge/city_concierge_*.dump ubuntu@<PUBLIC_IP>:~/
ssh ubuntu@<PUBLIC_IP>

docker compose -f ~/stack/docker-compose.yml exec -T db \
  psql -U cc -d city_concierge -c 'CREATE EXTENSION IF NOT EXISTS vector;'
docker compose -f ~/stack/docker-compose.yml exec -T db \
  psql -U cc -d city_concierge -c 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";'

docker cp ~/city_concierge_*.dump "$(docker compose -f ~/stack/docker-compose.yml ps -q db)":/tmp/cc.dump
docker compose -f ~/stack/docker-compose.yml exec -T db \
  pg_restore -U cc -d city_concierge --no-owner --no-privileges --exit-on-error \
  --exclude-table=place_relations /tmp/cc.dump
```

**Why `--exclude-table=place_relations`** (decided 2026-08-05 from phase-01 measurements):
the source DB is 1163 MB, of which `place_relations` is 810 MB (427 heap / 383 indexes)
across 2,021,552 rows — and the v2 slimmed schema drops it anyway (see `03`'s drop list).
Skipping it cuts the restore to ~350 MB and saves the index build. The full table is still
in the archived dump; if phase 04 turns out to need it, restore just that table with
`pg_restore --table=place_relations`.

`--no-owner --no-privileges` is required: the dump carries Cloud SQL role grants (including
the `github-actions-deployer@...iam` role from migration `a1b2c3d4e5f6`) that do not exist
here. If `--exit-on-error` trips on an ACL or extension-comment item, rerun without it and
review the error list by hand — table, data, and index errors matter, ownership noise does not.

- [ ] **7. Verify row counts match the source:**

```bash
docker compose -f ~/stack/docker-compose.yml exec -T db psql -U cc -d city_concierge -c "
SELECT relname, n_live_tup FROM pg_stat_user_tables ORDER BY relname;"
# exact spot-checks against source_row_counts.txt:
docker compose -f ~/stack/docker-compose.yml exec -T db psql -U cc -d city_concierge -c "
SELECT count(*) FROM places_raw;          -- expect 5855
SELECT count(*) FROM place_embeddings_v2; -- expect 5855
SELECT count(*) FROM user_query_log;"     -- expect 0, see note
```

**`user_query_log` is legitimately empty** (verified phase 01: `count(*) = 0`, 24 kB). It was
never populated in v1. A zero here is a correct restore, not a failed one. This also removes
the golden-set source phase 05 originally assumed — see the correction in `05-evals.md`.
`place_relations` is intentionally absent per the exclude above.

- [ ] **8. Verify pgvector, the view, and the functions actually survived:**

```sql
SELECT indexname FROM pg_indexes WHERE tablename = 'place_embeddings_v2';
SELECT p.name FROM place_embeddings_v2 e JOIN places_raw p USING (place_id)
ORDER BY e.embedding <=> (SELECT embedding FROM place_embeddings_v2 LIMIT 1) LIMIT 5;

SELECT count(*) FROM place_documents_v2;
SELECT place_is_open(regular_opening_hours, now()) FROM places_raw LIMIT 3;
SELECT neighborhood_of(source_json) FROM places_raw LIMIT 3;
SELECT price_level_rank('PRICE_LEVEL_MODERATE');
```

If the HNSW index did not come across (it is large and occasionally skipped), rebuild it
rather than shrugging: `CREATE INDEX ... USING hnsw (embedding vector_cosine_ops)`.

- [ ] **9. Nightly backups to Object Storage.** Do this in the same phase as the restore,
  not later. The box has no managed backups and this DB is still the only copy.

  - Create a bucket `cc-backups` (Standard tier) in the console.
  - Create a **pre-authenticated request** (PAR) with write-only access, or install the OCI
    CLI on the box with an instance principal. PAR is simpler for a solo project.
  - `~/stack/backup.sh`: `pg_dump -Fc` inside the container, write to `/tmp`, `curl -T` to
    the PAR URL with a dated object name, delete the local file.
  - systemd timer (not cron, so failures show up in `journalctl`): daily at 09:00 UTC.
  - Bucket lifecycle rule: delete objects older than 30 days.
  - **Verify by restoring one backup into a throwaway database on the box.** A backup you
    have not restored is not a backup.

- [ ] **10. Point the v1 app at the box** (smoke test — proves the app path, not just SQL).
  Postgres is not exposed publicly, so tunnel:

```bash
ssh -N -L 5435:127.0.0.1:5432 ubuntu@<PUBLIC_IP> &   # leave running
```

In the v1 `.env`: `DATABASE_URL=postgresql://cc:<pw>@127.0.0.1:5435/city_concierge`, and
ensure `CLOUD_SQL_INSTANCE_CONNECTION_NAME` is unset. Then:

```bash
make dev-detached   # or: uvicorn app.main:app --port 8000
curl -s localhost:8000/health
APP_ENV=integration pytest tests/integration/test_db.py tests/integration/test_place_documents_view.py -v
```

Expected: health OK; both DB-only integration files pass. (`/chat` needs the MLflow tunnel
— don't bother, MLflow is abandoned; the integration tests are the real DB gate.)

## Verification

- Exact row counts match `source_row_counts.txt` for `places_raw`, `place_embeddings_v2`,
  `user_query_log`.
- Vector similarity query returns 5 plausible neighbors; HNSW index present.
- `place_documents_v2` view and all three plpgsql functions return rows.
- `docker compose restart` and a full `sudo reboot` both bring Postgres back automatically.
- One backup object exists in `cc-backups` and has been restored into a scratch DB successfully.
- v1 DB integration tests pass through the tunnel.

**Exit criteria:** all six above. Record in `PROGRESS.md`: instance public IP, region,
shape, boot volume size, bucket name, and the DB connection string *shape* (not the
password). Then confirm the phase-01 dump still exists off-machine before touching GCP.

## Starter prompt

> Read `rebuild_plan/README.md`, `rebuild_plan/PROGRESS.md`, and
> `rebuild_plan/02-oracle-box-and-db.md`, then execute phase 02. Oracle console steps and
> SSH are mine — give me exact commands and exact values to paste, and tell me when to run
> them with `!`. Run every Verification item and show me the outputs. Do not skip the
> backup task or the reboot test.
