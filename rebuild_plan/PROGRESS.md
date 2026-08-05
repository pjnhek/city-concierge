# Rebuild Progress

Update this file at the end of every working session (status + one-line note + date).
This replaces GSD's `.planning/STATE.md` — it is the only cross-session state file.

| Phase | Status | Note | Date |
|---|---|---|---|
| 00 Oracle signup + A1 capacity | ☐ not started | run in parallel with 01; region is permanent | |
| 01 Data rescue | ☐ not started | | |
| 02 Oracle box + DB + backups | ☐ not started | | |
| 03 Repo scaffold | ☐ not started | | |
| 04 Pipeline backend | ☐ not started | | |
| 05 Evals | ☐ not started | | |
| 06 Frontend | ☐ not started | | |
| 07 Deploy + CI + Terraform | ☐ not started | | |

Statuses: `☐ not started` · `▶ in progress` · `✅ done (PR #N / commit)` · `⏸ blocked: <why>`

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
