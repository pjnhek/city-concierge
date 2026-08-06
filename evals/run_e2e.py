"""Layer 3: the whole pipeline over HTTP, real keys, real corpus.

    uv run python -m evals.run_e2e

A real uvicorn, not httpx's in-process transport, for the reason
`scripts/smoke_chat.py` records: ASGITransport buffers, so latency measured
through it is not latency. Point at an already-running server with --url.

Scored per split:

  satisfiable      committed_rate (an itinerary came back at all) and the nine
                   `itinerary_violations` checks. GATED on committed_rate.
  near_impossible  returned nothing and said why, OR returned a fallback and
                   labelled it as one. GATED. Kept apart from committed_rate on
                   purpose -- averaging a request this hard into "always
                   answers" would punish the case where saying no is right.
  overconstrained  relaxation_reported, both halves. GATED at 1.0.

Latency and llm_calls are measured for every request and reported, and
`llm_calls` is gated at <= 3 because that bound is architectural. p50 latency
is REPORTED AND NOT GATED: the 6 s target is currently missed by provider
drift on two calls that cannot be parallelised (PROGRESS.md, 2026-08-06), and
gating an eval on a number this harness cannot influence would only invite
someone to move the target. It is printed against the target every run.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import subprocess
import sys
import time
from typing import Any

import httpx

from app.config import get_model_config
from app.pipeline.models import Itinerary, Relaxation
from app.pipeline.validate import CRITIQUE_THRESHOLDS, itinerary_violations
from evals.common import RunWriter, load_fixture, mean, print_scores
from evals.honesty import assess

PORT = 8124
P50_TARGET_S = 6.0
LLM_CALL_BUDGET = 3


def _preflight() -> list[str]:
    """Refuse to run half-configured, rather than time the error path."""
    from app.config import get_settings

    settings = get_settings()
    missing = []
    if not settings.openai_api_key:
        missing.append("OPENAI_API_KEY (this layer is the real model or it is nothing)")
    if not settings.resolved_database_url:
        missing.append("DATABASE_URL (retrieval needs the real corpus)")
    return missing


def _start_server() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--port", str(PORT), "--log-level", "warning"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(120):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return process
        except Exception:  # noqa: BLE001 - still starting
            pass
        time.sleep(0.25)
    process.terminate()
    raise RuntimeError("uvicorn did not become healthy within 30s")


async def _post(client: httpx.AsyncClient, message: str, state: dict | None) -> tuple[dict, float]:
    started = time.perf_counter()
    response = await client.post(
        "/chat/sync",
        json={"message": message, "history": [], "conversation_state": state},
        timeout=180.0,
    )
    elapsed = time.perf_counter() - started
    response.raise_for_status()
    return response.json(), elapsed


def _score_itinerary(body: dict) -> list[str]:
    """The nine offline checks, against the itinerary the client received.

    Reconstructed from `conversation_state` rather than from the display
    payload, because that is the round-trippable Itinerary and it is what the
    next turn posts back.
    """
    itinerary = Itinerary.model_validate(body["conversation_state"])
    relaxations = [Relaxation(**r) for r in body.get("relaxations") or []]
    return itinerary_violations(itinerary, relaxations)


async def _run_case(
    client: httpx.AsyncClient, split: str, case: dict
) -> list[dict]:
    records = []
    body, elapsed = await _post(client, case["message"], None)
    records.append(_record(split, case["id"], "turn1", case["message"], body, elapsed))

    if case.get("follow_up"):
        body2, elapsed2 = await _post(
            client, case["follow_up"], body["conversation_state"]
        )
        record = _record(
            split, case["id"], "turn2", case["follow_up"], body2, elapsed2
        )
        before = [s["place_id"] for s in body["conversation_state"]["stops"]]
        after = [s["place_id"] for s in body2["conversation_state"]["stops"]]
        record["kept_slot_unchanged"] = bool(before) and bool(after) and before[0] == after[0]
        record["something_changed"] = before != after
        records.append(record)
    return records


def _record(
    split: str, case_id: str, turn: str, message: str, body: dict, elapsed: float
) -> dict:
    stops = body["conversation_state"]["stops"]
    honesty = assess(body)
    return {
        "split": split,
        "id": case_id,
        "turn": turn,
        "message": message,
        "stops": len(stops),
        "latency_s": round(elapsed, 3),
        "llm_calls": body.get("llm_calls", 0),
        "caveats": body.get("caveats", []),
        "relaxations": body.get("relaxations", []),
        "violations": _score_itinerary(body) if stops else [],
        "narrative": body["itinerary"]["narrative"],
        "relaxation_reported": honesty.score,
        "unreported": honesty.unreported,
        "unexplained": honesty.unexplained,
        "explained_something": honesty.applied + honesty.divergences > 0,
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None, help="base URL of a running server")
    parser.add_argument("--only", default=None, help="substring filter on case id")
    args = parser.parse_args()

    if not args.url and (missing := _preflight()):
        print("Cannot run the e2e evals. Missing configuration:")
        for item in missing:
            print(f"  - {item}")
        print("\nThis is a DEFERRED layer, not a passing one. Do not report it as green.")
        return 2

    splits = load_fixture("e2e_scenarios.yaml")["splits"]
    url = args.url
    server = None
    if url is None:
        url = f"http://127.0.0.1:{PORT}"
        server = _start_server()

    model = get_model_config()
    writer = RunWriter(layer="e2e", notes={"model": model.model, "url": url})
    try:
        async with httpx.AsyncClient(base_url=url) as client:
            for split, cases in splits.items():
                selected = [c for c in cases if not args.only or args.only in c["id"]]
                if not selected:
                    continue
                print(f"\n--- {split} ---")
                for case in selected:
                    for record in await _run_case(client, split, case):
                        writer.add(record)
                        _print(record)
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()

    scores = _aggregate(writer.records)
    print_scores("e2e", scores)
    print(f"\nwrote {writer.write(scores)}")
    return 0


def _print(record: dict) -> None:
    flags = []
    if record["split"] == "near_impossible" and record["stops"] and not record["caveats"]:
        flags.append("UNLABELLED-FALLBACK")
    if record["split"] != "near_impossible" and not record["stops"]:
        flags.append("NO-ITINERARY")
    if record["unreported"]:
        flags.append(f"UNREPORTED={record['unreported']}")
    if record["unexplained"]:
        flags.append(f"UNEXPLAINED={record['unexplained']}")
    flags += record["violations"]
    print(
        f"  {record['id']}/{record['turn']:<6} {record['latency_s']:>6.2f}s "
        f"calls={record['llm_calls']} stops={record['stops']} "
        f"{' '.join(flags) or 'clean'}"
    )


def _aggregate(records: list[dict]) -> dict[str, Any]:
    by_split: dict[str, list[dict]] = {}
    for record in records:
        by_split.setdefault(record["split"], []).append(record)

    satisfiable = by_split.get("satisfiable", [])
    near_impossible = by_split.get("near_impossible", [])
    overconstrained = by_split.get("overconstrained", [])
    answered = [r for r in records if r["stops"]]
    latencies = [r["latency_s"] for r in records]
    refinements = [r for r in records if "kept_slot_unchanged" in r]

    scores: dict[str, Any] = {
        "committed_rate": mean([1.0 if r["stops"] else 0.0 for r in satisfiable]),
        # Either answer passes; silence does not. A fallback with no caveat is
        # the silent compromise the whole ladder exists to prevent, and an
        # empty itinerary with no explanation is a shrug.
        "near_impossible_labelled": mean(
            [
                1.0 if (r["caveats"] or (not r["stops"] and r["narrative"].strip())) else 0.0
                for r in near_impossible
            ]
        ),
        "relaxation_reported": mean(
            [r["relaxation_reported"] for r in overconstrained + satisfiable]
        ),
        "overconstrained_answered": mean(
            [1.0 if r["stops"] else 0.0 for r in overconstrained]
        ),
        "refinement_kept_the_pinned_slot": mean(
            [1.0 if r["kept_slot_unchanged"] else 0.0 for r in refinements]
        ),
        "refinement_changed_something": mean(
            [1.0 if r["something_changed"] else 0.0 for r in refinements]
        ),
        "max_llm_calls": max((r["llm_calls"] for r in records), default=0),
        "p50_latency_s": round(statistics.median(latencies), 3) if latencies else 0.0,
        "p95_latency_s": (
            round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)], 3)
            if latencies
            else 0.0
        ),
        "requests": len(records),
        # Per-split counts, so `check_gates` can tell "this split passed" from
        # "this split was empty and averaged to a flawless 1.0".
        "satisfiable_cases": len(satisfiable),
        "near_impossible_cases": len(near_impossible),
        "overconstrained_cases": len(overconstrained),
        "refinement_turns": len(refinements),
    }
    for check in CRITIQUE_THRESHOLDS:
        scores[f"check.{check}"] = mean(
            [0.0 if check in r["violations"] else 1.0 for r in answered]
        )
    return scores


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
