"""Shared plumbing: fixtures in, results JSONL out.

Every runner writes the same file shape, so `check_gates.py` reads one format
and a results directory is a comparable time series rather than three
different ones.

    line 1   the run header: git sha, UTC timestamp, layer, model, scores
    line 2+  one record per case, whatever that layer measured

The header carries the scores because that is what the gates read; the
per-case lines are there so a breached gate can be explained without re-running
anything. The git sha is recorded with a `-dirty` suffix when the tree has
uncommitted changes, because a result that cannot be tied to a commit is a
number without a provenance.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RESULTS = Path(__file__).resolve().parent / "results"

# The one clock the fixtures are written against. Opening hours in
# `regular_opening_hours` are keyed by day of week, so a fixed absolute
# datetime makes every case reproducible forever rather than drifting with the
# calendar: 2026-08-12 is a Wednesday.
DEFAULT_START = "2026-08-12T19:00:00-07:00"


def load_fixture(name: str) -> Any:
    with (FIXTURES / name).open() as handle:
        return yaml.safe_load(handle)


def git_sha() -> str:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def mean(values: list[float]) -> float:
    """Mean, or 1.0 for an empty list.

    An empty list here means "no case carried this signal", which is an
    abstention rather than a failure -- the same rule the validators use. Every
    caller that could abstain for a bad reason (zero cases ran at all) reports
    the case count alongside the score, so an empty run cannot masquerade as a
    perfect one.
    """
    return sum(values) / len(values) if values else 1.0


@dataclass
class RunWriter:
    """Accumulates per-case records, then writes header + records atomically."""

    layer: str
    notes: dict[str, Any] = field(default_factory=dict)
    records: list[dict] = field(default_factory=list)

    def add(self, record: dict) -> None:
        self.records.append(record)

    def write(self, scores: dict[str, Any]) -> Path:
        RESULTS.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc)
        header = {
            "record": "header",
            "layer": self.layer,
            "git_sha": git_sha(),
            "date": stamp.isoformat(timespec="seconds"),
            "cases": len(self.records),
            "scores": scores,
            **self.notes,
        }
        path = RESULTS / f"{self.layer}-{stamp:%Y%m%dT%H%M%SZ}.jsonl"
        with path.open("w") as handle:
            handle.write(json.dumps(header, default=str) + "\n")
            for record in self.records:
                handle.write(json.dumps({"record": "case", **record}, default=str) + "\n")
        return path


def newest_result(layer: str) -> tuple[Path, dict] | None:
    """The most recent results file for a layer, with its header parsed."""
    candidates = sorted(RESULTS.glob(f"{layer}-*.jsonl"))
    if not candidates:
        return None
    path = candidates[-1]
    with path.open() as handle:
        return path, json.loads(handle.readline())


def print_scores(title: str, scores: dict[str, Any]) -> None:
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")
    for name, value in scores.items():
        rendered = f"{value:.3f}" if isinstance(value, float) else str(value)
        print(f"  {name:<28} {rendered}")
