"""Live smoke test: real keys, real database, real model, real latency.

This is the one check in the repo that is not allowed to fake anything. Every
other test stubs the OpenAI calls, which means none of them can tell you
whether the prompts actually work -- whether "tacos in the Mission" really
embeds near taquerias, whether the composer really copies place_ids instead
of inventing them, whether an over-constrained query really comes back with
caveats naming what was relaxed.

Four queries, chosen so that each one can only pass for the right reason:

  ordinary       a plain request that should just work
  refinement     a second turn that must change ONE slot and keep the other
  constrained    over-constrained on purpose; MUST report what it relaxed
  impossible     as close to unanswerable as the corpus gets; MUST either
                 return nothing and say why, or return a fallback it openly
                 labels as one. What it may never do is answer silently.

Targets (from rebuild_plan/04-pipeline-backend.md): at most 3 model calls per
request, p50 under 6 s end to end, first SSE event under 1 s.

    uv run python scripts/smoke_chat.py --queries 4

It starts a real uvicorn server and tears it down again, rather than driving
the ASGI app in-process. That is not incidental: httpx's in-process transport
buffers the whole response, which made every `ttfb` come back exactly equal to
`total` and reported a 9-second time-to-first-byte for a pipeline that really
delivers its first frame in under a fifth of a second. A latency harness that
cannot measure latency is worse than none, because it fails the target it
exists to check and invites you to relax the target.

Point it at an already-running server with --url to include real network hops.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

# The four cases. `expect` is what makes a run a pass rather than just a
# number: a fast wrong answer is a failure.
ORDINARY = "dinner and cocktails in the Mission, around 7pm tomorrow"
REFINEMENT = "keep the dinner spot but find somewhere quieter for drinks"
CONSTRAINED = "vegan omakase in Bayview tomorrow night, under $15 a head"
IMPOSSIBLE = "a vegan dessert place in Bayview open at 3am tonight"


@dataclass
class Outcome:
    label: str
    message: str
    ttfb_s: float = 0.0
    total_s: float = 0.0
    llm_calls: int = 0
    stops: int = 0
    caveats: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    narrative: str = ""
    place_ids: list[str] = field(default_factory=list)
    state: dict[str, Any] | None = None
    failures: list[str] = field(default_factory=list)


async def _run_sse(client: httpx.AsyncClient, message: str, state: dict | None) -> Outcome:
    outcome = Outcome(label="", message=message)
    started = time.perf_counter()
    body = {"message": message, "history": [], "conversation_state": state}

    async with client.stream("POST", "/chat", json=body, timeout=120.0) as response:
        response.raise_for_status()
        event = None
        async for line in response.aiter_lines():
            if not outcome.ttfb_s and line.startswith("event: "):
                outcome.ttfb_s = time.perf_counter() - started
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
                if event == "itinerary":
                    outcome.stops = len(data["stops"])
                    outcome.narrative = data["narrative"]
                    outcome.place_ids = [s["place_id"] for s in data["stops"]]
                elif event == "done":
                    outcome.caveats = data.get("caveats", [])
                    outcome.violations = data.get("unresolved_checks", [])
                    outcome.state = data.get("conversation_state")
                elif event == "error":
                    outcome.failures.append(f"error event: {data.get('detail')}")

    outcome.total_s = time.perf_counter() - started
    return outcome


async def _llm_calls(client: httpx.AsyncClient, message: str, state: dict | None) -> int:
    """The call count, which only /chat/sync reports.

    A second request rather than a header on the stream: the count is not
    known until the pipeline finishes, and SSE trailers are not worth the
    complexity for a number only this script reads. It does mean the run
    spends double, which is fine for four queries.
    """
    response = await client.post(
        "/chat/sync",
        json={"message": message, "history": [], "conversation_state": state},
        timeout=120.0,
    )
    response.raise_for_status()
    return int(response.json().get("llm_calls", 0))


def _check_ordinary(outcome: Outcome) -> None:
    if outcome.stops < 2:
        outcome.failures.append(f"expected a multi-stop itinerary, got {outcome.stops}")
    if not outcome.narrative.strip():
        outcome.failures.append("no narrative")


def _check_constrained(outcome: Outcome) -> None:
    # The point of the ladder: a usable answer, WITH the relaxations named.
    if outcome.stops == 0 and not outcome.caveats:
        outcome.failures.append("no itinerary and no explanation")
    if outcome.stops and not outcome.caveats:
        outcome.failures.append(
            "returned an itinerary for an over-constrained query with no caveats; "
            "a silent relaxation is the exact bug the ladder exists to prevent"
        )


def _check_impossible(outcome: Outcome) -> None:
    """Either nothing, or something the answer openly labels as a compromise.

    This used to demand zero stops. It passed for the wrong reason: the only
    two rows in the corpus that are vegetarian, dessert-family and open at
    03:00 carry those facets in Google's `types[]` array rather than in
    `primary_type`, and `category_matches` read `primary_type` alone -- so the
    stop was dropped as a category violation. The same misreading was deleting
    801 rows' worth of perfectly good stops elsewhere, and fixing it let this
    one through.

    So the bar is what it should always have been: a request this constrained
    may be answered with a fallback, but the answer has to SAY it is a
    fallback. Silence is the failure, not the recommendation. (Product call,
    2026-08-06, put to the user with the corpus evidence; see PROGRESS.md.)
    """
    if not (outcome.caveats or outcome.narrative.strip()):
        outcome.failures.append("returned nothing and explained nothing")
        return
    if outcome.stops and not outcome.caveats:
        outcome.failures.append(
            f"returned {outcome.stops} stop(s) for a near-impossible request with no "
            "caveat; an unlabelled fallback is exactly the silent compromise the "
            "ladder exists to prevent"
        )


def _check_refinement(outcome: Outcome, previous: Outcome) -> None:
    if not previous.place_ids:
        outcome.failures.append("no prior itinerary to refine")
        return
    if outcome.place_ids and outcome.place_ids[0] != previous.place_ids[0]:
        outcome.failures.append(
            "the slot the user asked to KEEP changed: "
            f"{previous.place_ids[0]} -> {outcome.place_ids[0]}"
        )
    if outcome.place_ids == previous.place_ids:
        outcome.failures.append("nothing changed; the refinement had no effect")


def _report(outcome: Outcome) -> None:
    status = "FAIL" if outcome.failures else "ok"
    print(f"\n[{status}] {outcome.label}: {outcome.message}")
    print(
        f"  llm_calls={outcome.llm_calls}  ttfb={outcome.ttfb_s:.2f}s  "
        f"total={outcome.total_s:.2f}s  stops={outcome.stops}  "
        f"violations={outcome.violations or 'none'}"
    )
    if outcome.narrative:
        print(f"  narrative: {outcome.narrative.strip()[:180]}")
    for caveat in outcome.caveats:
        print(f"  caveat: {caveat}")
    for failure in outcome.failures:
        print(f"  FAILURE: {failure}")


_SMOKE_PORT = 8123


def _start_server() -> subprocess.Popen:
    """Launch uvicorn and wait until /health answers."""
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--port", str(_SMOKE_PORT), "--log-level", "warning"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(120):
        try:
            if httpx.get(f"http://127.0.0.1:{_SMOKE_PORT}/health", timeout=1).status_code == 200:
                return process
        except Exception:  # noqa: BLE001 - still starting
            pass
        time.sleep(0.25)
    process.terminate()
    raise RuntimeError("uvicorn did not become healthy within 30s")


def _preflight() -> list[str]:
    """Refuse to run half-configured.

    Without these the script still "runs": every request 500s, every number
    is a timing of an error path, and the output looks like a result. Saying
    so up front is the difference between a deferred check and a fake one.
    """
    from app.config import get_settings

    settings = get_settings()
    missing: list[str] = []
    if not settings.openai_api_key:
        missing.append("OPENAI_API_KEY (the whole point of this script is the real model)")
    if not settings.resolved_database_url:
        missing.append("DATABASE_URL (retrieval needs the real corpus)")
    return missing


async def main(count: int, url: str | None) -> int:
    if not url and (missing := _preflight()):
        print("Cannot run the live smoke test. Missing configuration:")
        for item in missing:
            print(f"  - {item}")
        print("\nSet them in .env (see .env.example) and run again.")
        print("This is a DEFERRED check, not a passing one. Do not report it as green.")
        return 2

    server: subprocess.Popen | None = None
    if not url:
        # A real server, not httpx's in-process ASGI transport.
        #
        # ASGITransport buffers the whole response, so `ttfb` came back exactly
        # equal to `total` on every query and the script reported a 9-second
        # time-to-first-byte for a pipeline that really delivers its first
        # frame in 0.19s. A latency harness that cannot measure latency is
        # worse than none: it fails the target it was built to check, and the
        # obvious "fix" is to relax the target.
        url = f"http://127.0.0.1:{_SMOKE_PORT}"
        server = _start_server()

    client_kwargs: dict[str, Any] = {"base_url": url}

    cases = [
        ("ordinary", ORDINARY, _check_ordinary),
        ("refinement", REFINEMENT, None),
        ("constrained", CONSTRAINED, _check_constrained),
        ("impossible", IMPOSSIBLE, _check_impossible),
    ][:count]

    outcomes: list[Outcome] = []
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            previous: Outcome | None = None
            for label, message, check in cases:
                state = previous.state if label == "refinement" and previous else None
                outcome = await _run_sse(client, message, state)
                outcome.label = label
                outcome.llm_calls = await _llm_calls(client, message, state)
                if check is not None:
                    check(outcome)
                if label == "refinement" and previous is not None:
                    _check_refinement(outcome, previous)
                _report(outcome)
                outcomes.append(outcome)
                if label == "ordinary":
                    previous = outcome
    finally:
        # Tear the server down even when a request raised. A leaked uvicorn
        # stays bound to the port, so the NEXT run's health probe finds the
        # STALE server and benchmarks the previous version of the code while
        # reporting it as the current one. Found by a cross-AI review.
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()

    totals = sorted(o.total_s for o in outcomes)
    p50 = statistics.median(totals)
    worst_ttfb = max(o.ttfb_s for o in outcomes)
    worst_calls = max(o.llm_calls for o in outcomes)

    print("\n" + "=" * 68)
    print(f"p50 total       {p50:.2f}s   (target < 6.00s)")
    print(f"worst ttfb      {worst_ttfb:.2f}s   (target < 1.00s)")
    print(f"max llm_calls   {worst_calls}       (target <= 3)")
    print("=" * 68)

    problems = [f"{o.label}: {f}" for o in outcomes for f in o.failures]
    if p50 >= 6.0:
        problems.append(f"p50 {p50:.2f}s exceeds the 6s target")
    if worst_ttfb >= 1.0:
        problems.append(f"worst ttfb {worst_ttfb:.2f}s exceeds the 1s target")
    if worst_calls > 3:
        problems.append(f"{worst_calls} model calls exceeds the budget of 3")

    if problems:
        print("\nPROBLEMS")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nAll four checks passed and every target was met.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=int, default=4, choices=[1, 2, 3, 4])
    parser.add_argument(
        "--url", default=None, help="Base URL of a running server. Omit to drive the app in-process."
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.queries, args.url)))
