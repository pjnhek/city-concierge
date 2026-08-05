# 00 — Workflow: how to execute this plan with Claude Code

This replaces GSD for the rebuild. It keeps GSD's disciplines (one phase = one branch =
one PR, verification before merge, written state) without its apparatus (no `.planning/`,
no phase-planning subagent chains, no checker/verifier ceremony).

## The loop, per phase

1. **Fresh session** in the v2 repo (`city_concierge_v2/`), with the v1 repo as a read-only
   sibling the session may read from. One phase per session — don't chain phases in one context.
2. **Paste the starter prompt** from the bottom of the phase file. It tells the session to
   read `README.md`, `PROGRESS.md`, and the phase file, then execute.
3. **Model split:** orchestrator on Fable 5; dispatch Sonnet subagents for parallelizable
   legwork (exploration, bulk file porting, test writing). The orchestrator writes the
   instructions and makes decisions; subagents do volume work.
4. **Plan mode only when ambiguous.** Phases 1–3 and 7 are mechanical — just execute.
   Phase 4 (pipeline backend) and 6 (frontend): enter plan mode first if anything in the
   phase file conflicts with reality, otherwise execute task-by-task with TDD.
5. **TDD for product code** (phases 4–6): failing test → minimal implementation → pass →
   commit. Small, single-line-message commits.
6. **Verification gate:** run the phase file's Verification section verbatim. All commands
   must pass before opening a PR. Paste outputs into the PR description.
7. **Review:** run `/code-review` on the diff before opening the PR.
8. **PR → user merges** (never auto-merge). Update `PROGRESS.md` (this can go straight to
   the default branch).

## Repo/branch conventions

- The v2 repo `city_concierge_v2/` is created up front (step 0 of `START-HERE.md`) as a
  **sibling directory** of the v1 repo, with its own git history and GitHub repo. It holds
  `rebuild_plan/` from day one — there is only ever one copy of the plan.
- Phases 1–2 produce no application code (artifacts: a dump file + a live Oracle box).
  They still run from the v2 repo, and record results in its `PROGRESS.md`.
- Phase 3 scaffolds the application tree into that existing repo.
- Phases 4–7: branch names `phase-04-pipeline`, `phase-05-evals`, etc.

## Rules of engagement

- If a phase file's assumption turns out wrong (a table is missing, a port target doesn't
  compile), **fix the plan file in the same PR** and note it in `PROGRESS.md`'s decisions
  log — the plan must stay truthful, next sessions rely on it.
- **Never modify the v1 repo at all.** It is read-only reference material for every phase.
- Don't add dependencies not listed in the phase file without noting the decision.
- If blocked on credentials/accounts (Oracle signup, domain registrar), stop and hand back to
  the user — don't work around with mocks.
