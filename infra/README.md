# infra — OCI, written after the box, reconciled by import

## Status as of phase 07 (2026-08-06): NEVER APPLIED, NEVER PLANNED

The A1 instance does not exist. `scripts/oci_launch_retry.sh` has returned
"Out of host capacity" since phase 00 and the retry loop's session token
expired at attempt 97 on 2026-08-05. Everything else in the compartment
(VCN, subnet, security list, quotas) was built by hand and is running.

What has actually been run against this configuration:

| Command | Result |
|---|---|
| `terraform fmt -check` | clean |
| `terraform init -backend=false` | provider `oracle/oci ~> 7.0` resolves |
| `terraform validate` | **Success! The configuration is valid.** |
| `terraform plan` | **not run** — needs credentials and a real tenancy |
| `terraform import` | **not run** — needs the instance to exist |
| `terraform apply` | **not run, and not the intended path** — see below |

`validate` checks syntax and provider schema. It does **not** prove these
resources match what phase 00 built, and it is not a substitute for the clean
plan that is the actual exit criterion. Task 11 in `rebuild_plan/07-deploy.md`
stays `[~]` for exactly this reason.

## Why import, not apply

Decided 2026-08-05 and unchanged: build by hand first, codify second.

- The compartment holds the only live copy of a database that took a billing
  rescue to recover in phase 01. A `destroy`/`apply` cycle to test the config
  is not a risk worth the tidiness.
- A1 capacity is a lottery. Destroying a running instance to prove a
  configuration risks not getting one back — which is the whole reason this
  configuration is worth having.
- A clean `plan` against imported hand-built infrastructure is the stronger
  claim. It says *the config matches reality*. A greenfield apply says only
  that it creates something.

So: `./import.sh`, then fix the **config** until `plan` reports no changes.
Never apply to make reality match the config.

## Running it, once the instance exists

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars    # fill in tenancy_ocid

export VCN_OCID=... IGW_OCID=... ROUTE_TABLE_OCID=... \
       SECURITY_LIST_OCID=... SUBNET_OCID=... INSTANCE_OCID=... \
       OS_NAMESPACE=...
./import.sh                                      # imports, then plans
```

`import.sh` skips anything already in state, so it is safe to rerun.

## What is deliberately not here

- **The compartment.** Created in phase 00, imported nowhere, managed by hand.
  Terraform must not be able to delete it.
- **Everything on the box.** Docker, Node, the repo, the compose stack and the
  database restore are `deploy/provision.sh` and `deploy/deploy.sh`. Software
  changes daily and infrastructure does not; mixing them means `plan` is never
  clean and stops being a signal.
- **Compartment quota policies.** Phase 00 found that OCI budgets are
  alert-only and cannot cap spend, and that quota policies have three sharp
  edges: family names differ from limits-service names (`compute-memory`, not
  `compute-core`), a blanket `zero` beats a later `set` during enforcement even
  though the read API reports the `set` value, and a *deleted* policy keeps
  being enforced by OCID for minutes. Those are hand-managed and verified by
  attempting a 4-OCPU launch and confirming `QuotaExceeded`. Codifying them
  without being able to test enforcement would be worse than leaving them out.

## State

Local and gitignored. Not in the Object Storage bucket, because this
configuration *manages* that bucket — state inside it is a chicken-and-egg on
first apply and unrecoverable if the bucket is lost.
