# START HERE — the human runbook

The phase files (`01`…`07`) are written for a Claude Code session to execute. This file is
written for **you**: what you personally do, in what order, and what to hand to an agent.

## Division of labor

| You do | The agent does |
|---|---|
| Account signups (Oracle, domain registrar) | Everything in a terminal or an editor |
| Console clicks (OCI instance, VCN, bucket) | Writes all code, config, SQL, tests |
| `gcloud auth login`, SSH sessions | Tells you the exact command to paste |
| Pasting starter prompts | Runs verification and shows you output |
| Merging PRs | Opens PRs, never merges |
| Deciding when a phase is good enough | Updating `PROGRESS.md` at session end |

When a session needs you to run something interactive, type `!` followed by the command in
the Claude Code prompt. The output lands in the conversation and the session picks up from there.

## How one session works

1. Open a **fresh** Claude Code session in `city_concierge_v2/`. One phase per session.
2. Paste the **starter prompt** from the bottom of that phase's file.
3. Work through it. The session runs the Verification block before claiming done.
4. It updates `PROGRESS.md` and opens a PR (phases 03+). You merge.
5. Close the session. Don't chain two phases in one context.

---

## Step 0 — Create the v2 repo — ✅ DONE 2026-08-05

Everything from here lives in the new repo. The v1 repo is never modified again.

Already executed; recorded here for reproducibility. Repo:
https://github.com/pjnhek/city-concierge — **skip to step 0b.**

```bash
cd '/Users/pnhek/usf msds/msds-603-mlops'
mkdir city_concierge_v2 && cd city_concierge_v2
git init -b main
cp -r '../mlops_city_concierge/rebuild_plan' .
printf '.env\n.venv/\n__pycache__/\nnode_modules/\ndist/\ninfra/.terraform/\ninfra/*.tfstate*\n' > .gitignore
git add -A && git commit -m "chore: seed v2 repo with rebuild plan"
gh repo create city-concierge --public --source=. --remote=origin --push
```

Public, so GitHub Actions is free and the repo is linkable from your resume. Nothing secret
goes in it — `.env` is gitignored from commit one.

Then delete the original so there is only ever one copy of the plan. It was never committed
to v1, so there is nothing to clean up in git history:

```bash
rm -rf '../mlops_city_concierge/rebuild_plan'
git -C '../mlops_city_concierge' status --short   # expect: clean
```

- [x] v2 repo exists locally and on GitHub, containing only `rebuild_plan/`
- [x] v1 working tree is clean and will not be touched again

## Step 0b — Oracle signup (30 minutes, then possibly days of retrying)

Do this **now**, in parallel with everything else. A1 capacity is a lottery and you want
your instance held before you need it.

1. Sign up at cloud.oracle.com. A credit card is required for identity verification; Always
   Free resources are not charged. Do not upgrade to Pay As You Go.
2. **Choose the home region carefully — it is permanent.** `us-sanjose-1` or `us-phoenix-1`
   for the Bay Area.
3. Try to create the instance immediately (details in `02-oracle-box-and-db.md` task 1):
   shape `VM.Standard.A1.Flex`, 4 OCPU / 24 GB, Ubuntu 22.04, 100 GB boot volume, your SSH key.
4. If you get **"Out of host capacity"**, retry periodically. It is normal and it clears.
   An idle instance costs nothing, so grab one the moment it succeeds.

- [ ] Oracle account created, home region recorded in `PROGRESS.md`
- [ ] A1 instance running, public IP recorded

## Step 1 — Phase 01: rescue the data (1-2 hours, highest priority)

This is the only irreversible deadline in the whole plan. Cloud SQL has automated backups
**disabled**, so the dump you make is the only copy of ~5,800 places and your real
`user_query_log` telemetry.

Fresh session in `city_concierge_v2/`, paste:

> Read `rebuild_plan/README.md`, `rebuild_plan/PROGRESS.md`, and
> `rebuild_plan/01-data-rescue.md`. The v1 repo is a read-only sibling at
> `../mlops_city_concierge/` — read from it as needed. Execute phase 01. The proxy and
> gcloud login are interactive: tell me the exact commands to run with `!` where you can't
> run them yourself. Verify per the phase file before calling it done.

You will be asked to: `gcloud auth login`, run `cloud-sql-proxy` in a second terminal on
port 5434, and supply the Postgres password from the v1 `.env`.

- [ ] Dump + `user_query_log.sql` + row counts + sizes exist locally
- [ ] All of it copied somewhere off-machine (Drive, iCloud, external disk)
- [ ] `pg_restore -l` shows every core table

**Do not delete anything on GCP yet.** Teardown happens at the end of phase 07.

## Step 2 — Phase 02: stand up the box (half a day)

Needs step 0b done. Fresh session, paste the starter prompt at the bottom of
`rebuild_plan/02-oracle-box-and-db.md`.

You will be SSH'ing a fair amount. Expect the iptables step (task 3) to be the thing that
would have cost you an afternoon on your own.

- [ ] Postgres 18 + pgvector running, dump restored, row counts match
- [ ] `sudo reboot` and everything comes back with no manual step
- [ ] One nightly backup exists in Object Storage **and has been test-restored**

## Step 3 — Buy a domain (15 minutes, any time before phase 07)

Roughly $10-12/year at Cloudflare Registrar (sold at cost). Caddy's automatic HTTPS needs a
real hostname. Point an `A` record at the instance's public IP.

- [ ] Domain registered, `A` record pointing at the box

## Steps 4-8 — Phases 03 through 07

Same pattern each time: fresh session, paste that phase file's starter prompt, review the
PR, merge. Rough effort from `README.md`:

| Phase | What you get | Effort |
|---|---|---|
| 03 Repo scaffold | installs, lints, `/health` hits the real DB | half day |
| 04 Pipeline backend | the actual rewrite: parse → retrieve → compose → validate | 2-3 days |
| 05 Evals | the measurable-quality story for interviews | 1 day |
| 06 Frontend | streaming UI, map, route | 1-2 days |
| 07 Deploy + CI + Terraform | public URL, green CI, importable infra | 1 day |

Phases 05 and 06 both depend only on 04, so you can do them in either order.

## When you get stuck

- **A phase file's assumption is wrong** (a table is missing, a module won't port): fix the
  phase file in the same PR and add a line to `PROGRESS.md`'s decision log. The plan has to
  stay truthful; future sessions trust it.
- **Blocked on an account or a credential**: the session is instructed to stop and hand back
  rather than mock around it. That is correct behavior, not a failure.
- **Coming back after a week away**: read `PROGRESS.md` first. It is the only cross-session
  state file, and it is deliberately the only one.

## The one-line version

Create the repo, start the Oracle signup, then run phase 01 today.
