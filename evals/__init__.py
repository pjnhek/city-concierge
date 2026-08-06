"""Offline evals for the v2 pipeline.

Run as modules, not as files: `uv run python -m evals.run_retrieval`. The
package is deliberately NOT in `[tool.hatch.build.targets.wheel] packages`, so
eval code never ships in the deploy artifact, and `-m` is what puts the repo
root on `sys.path` without a `sys.path` hack. See `evals/README.md`.
"""
