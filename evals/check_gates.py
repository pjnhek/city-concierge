"""Compare the newest results file for a layer against `gates.yaml`. Exit 1 on breach.

    uv run python -m evals.check_gates --layer retrieval
    uv run python -m evals.check_gates            # every layer that has results

Three outcomes per metric, and the distinction is the whole point:

    ok      inside the threshold
    BREACH  outside it, and enforced -- exit 1
    miss    outside it, and `enforced: false` in gates.yaml, which requires a
            written `reason`. Printed every run so it cannot fade into
            background noise.

A metric named in gates.yaml but missing from the results is a BREACH, not a
skip: a runner that stopped reporting a score must not read as passing.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

from evals.common import newest_result

GATES = Path(__file__).resolve().parent / "gates.yaml"
LAYERS = ("retrieval", "compose", "e2e")


def _show(value: Any) -> str:
    return f"{value:.3f}" if isinstance(value, float) else str(value)


def _verdict(value: Any, rule: dict) -> tuple[bool, str]:
    """(passed, rendered comparison). Compared at full precision, shown short."""
    if "min" in rule:
        return value >= rule["min"], f"{_show(value)} >= {_show(rule['min'])}"
    if "max" in rule:
        return value <= rule["max"], f"{_show(value)} <= {_show(rule['max'])}"
    raise ValueError(f"gate rule needs a min or a max: {rule}")


def check_layer(layer: str, config: dict) -> tuple[int, int]:
    """Print one layer's verdicts. Returns (breaches, unenforced misses)."""
    found = newest_result(layer)
    if found is None:
        print(f"\n{layer}: NO RESULTS. Run `make eval-{layer}` first.")
        return 1, 0
    path, header = found
    scores = header["scores"]
    print(f"\n{layer}  ({path.name}, git {header['git_sha']}, {header['date']})")

    breaches = misses = 0

    def evaluate(name: str, rule: dict) -> None:
        nonlocal breaches, misses
        enforced = rule.get("enforced", True)
        needs = rule.get("requires") or config.get("requires")
        if name not in scores:
            print(f"  BREACH {name:<34} not reported by the runner")
            breaches += 1
            return
        value = scores[name]
        if value == "n/a":
            # A check nothing exercised. Reported, never counted as a pass.
            print(f"  ----   {name:<34} n/a (no scenario could fail it)")
            return
        if needs and not scores.get(needs):
            # An empty split averages to a flawless 1.0. That is an absence of
            # evidence, and it must not read as evidence of absence.
            print(f"  BREACH {name:<34} gate ran over zero cases ({needs} = 0)")
            breaches += 1
            return
        passed, rendered = _verdict(value, rule)
        if passed:
            print(f"  ok     {name:<34} {rendered}")
        elif enforced:
            print(f"  BREACH {name:<34} {rendered}")
            breaches += 1
        else:
            print(f"  miss   {name:<34} {rendered}   (measured, not gated)")
            print(f"         reason: {' '.join(rule['reason'].split())}")
            misses += 1

    for name, rule in (config.get("metrics") or {}).items():
        evaluate(name, rule)
    for prefix, rule in (config.get("prefixes") or {}).items():
        matched = [name for name in sorted(scores) if name.startswith(prefix)]
        if not matched:
            # A named metric that vanishes from a results file is already a
            # breach. A whole PREFIX that vanishes was not: the loop simply had
            # nothing to iterate and the layer printed "All gates pass". A
            # runner that stopped emitting its per-check scores would have gone
            # green. Found by a cross-AI review; it is the same
            # absence-of-evidence rule this file's own header states.
            print(f"  BREACH {prefix + '*':<34} no metric with this prefix was reported")
            breaches += 1
            continue
        for name in matched:
            evaluate(name, rule)
    return breaches, misses


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layer", choices=LAYERS, default=None)
    args = parser.parse_args()

    with GATES.open() as handle:
        gates = yaml.safe_load(handle)

    layers = [args.layer] if args.layer else list(LAYERS)
    breaches = misses = 0
    for layer in layers:
        layer_breaches, layer_misses = check_layer(layer, gates[layer])
        breaches += layer_breaches
        misses += layer_misses

    print()
    if breaches:
        print(f"{breaches} gate(s) BREACHED.")
        print(
            "Do not lower a threshold to clear this. Either fix it, or write the "
            "reason and the follow-up into rebuild_plan/PROGRESS.md's decisions log\n"
            "and mark the phase task [~] rather than [x]."
        )
        return 1
    if misses:
        print(f"All enforced gates pass. {misses} measured-not-gated target(s) missed above.")
        return 0
    print("All gates pass.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
