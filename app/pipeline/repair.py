"""Deterministic candidate-substitution repair. Stub — lands in phase 04.

Ports the candidate-substitution core of v1 `app/agent/swap.py`: when a stop
fails a check (closed at arrival time, hallucinated place_id, etc.), find a
same-family replacement from `places_raw` and swap it in. Out of scope for
this phase.
"""

from __future__ import annotations
