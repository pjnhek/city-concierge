"""Daily caps on the endpoints that spend money.

Every `/chat` turn spends the owner's OpenAI key on two or three model calls
plus an embedding per slot, and the deployment is a public URL. Anyone holding
it can spend that key. This is the cap.

**Two counters, not one.** A per-IP cap alone is unbounded -- the exposure is
the cap times however many addresses show up -- and a global cap alone lets the
first visitor consume the whole day in a few minutes and hand everyone after
them a closed door. Together the per-IP counter enforces fairness and the
global counter is the actual bill.

**Refused requests cost nothing, so they must not consume the budget.** The
per-IP check runs first and returns before the global counter is touched, and
neither counter increments on a refusal.

**Disabled by default (both limits 0).** The eval harness (`evals/run_e2e.py`)
and the smoke script both spawn a real uvicorn and fire 30+ requests at it from
127.0.0.1, so a limiter that was on by default would refuse a verification run
and look like a pipeline regression. The exposure exists on the deployed box,
so that is where the numbers are set -- see `deploy/stack.env.example`.

`check()` holds a lock. An earlier version argued it did not need one -- "uvicorn
runs a single event loop, and there is no `await` between the read and the
write, so nothing can interleave" -- and that was **wrong twice over**. FastAPI
runs a *synchronous* dependency in an AnyIO worker thread, so the enforcement
path was never on the event loop at all; and even on it, the argument only holds
for callers that happen to be coroutines, which is a property of every future
caller rather than of this class. Reproduced before fixing: 64 threads against a
cap of 5 let **9** through, because two threads both read a count below the cap,
both pass, and both proceed to the paid pipeline. The lock is uncontended in
normal operation and costs nanoseconds.

A multi-worker deploy would still need a shared store -- a lock is process-local.
The box deliberately runs one worker, which `Dockerfile` states and this depends
on.

State is in-process and resets when the process does, so a deploy hands back
the day's global allowance. That is accepted: deploys are rare and manual here,
and the alternative (a counter row in Postgres, written on the hot path) buys
durability for a bill this size that it does not earn.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from threading import Lock

from app.config import get_settings

# The window is a UTC calendar day. Deliberately not a rolling 24h window: a
# rolling window cannot answer "when may I come back" with a single number, and
# `Retry-After` is the one thing that turns a refusal into a designed state on
# the client instead of a dead end.
_UTC = timezone.utc


@dataclass(frozen=True)
class RateLimitRefusal:
    """A refusal, in the exact shape `rebuild_plan/07-deploy.md` task 7 fixed.

    `detail` is printed verbatim to the visitor under the house notice, so it
    is one user-facing sentence and never mentions a counter name or a header.
    """

    detail: str
    retry_after_seconds: int


def _seconds_until_next_utc_midnight(now: datetime) -> int:
    """Whole seconds until the counters reset.

    Floors at 1: `Retry-After: 0` reads as "retry immediately", which is the
    opposite of what a refusal means, and the client would spin.
    """
    tomorrow = (now.astimezone(_UTC) + timedelta(days=1)).date()
    reset_at = datetime.combine(tomorrow, datetime.min.time(), tzinfo=_UTC)
    return max(1, int((reset_at - now.astimezone(_UTC)).total_seconds()))


class DailyRateLimiter:
    """Per-IP and global request counts over a UTC day."""

    def __init__(self, per_ip_per_day: int, global_per_day: int) -> None:
        self.per_ip_per_day = per_ip_per_day
        self.global_per_day = global_per_day
        self._day: date | None = None
        self._per_ip: dict[str, int] = {}
        self._global = 0
        self._lock = Lock()

    @property
    def enabled(self) -> bool:
        return self.per_ip_per_day > 0 or self.global_per_day > 0

    def _roll(self, now: datetime) -> None:
        """Reset both counters when the UTC day changes.

        This is also what bounds memory: `_per_ip` is discarded wholesale at
        the rollover, so it can only ever hold one day of unique addresses.
        """
        today = now.astimezone(_UTC).date()
        if self._day != today:
            self._day = today
            self._per_ip = {}
            self._global = 0

    def check(self, client_ip: str, now: datetime) -> RateLimitRefusal | None:
        """Consume one request, or explain why it was refused.

        Returns `None` when the request may proceed, having counted it. Returns
        a refusal without counting anything when it may not.

        The whole check-then-act sequence is under one lock. Splitting it --
        reading the counters, deciding, then incrementing -- is what let two
        callers both see room and both proceed.
        """
        if not self.enabled:
            return None

        with self._lock:
            self._roll(now)
            retry_after = _seconds_until_next_utc_midnight(now)

            if self.per_ip_per_day > 0 and self._per_ip.get(client_ip, 0) >= self.per_ip_per_day:
                return RateLimitRefusal(
                    detail=(
                        f"You have used today's {self.per_ip_per_day} itineraries from this "
                        "address. The allowance resets at midnight UTC."
                    ),
                    retry_after_seconds=retry_after,
                )

            if self.global_per_day > 0 and self._global >= self.global_per_day:
                return RateLimitRefusal(
                    detail=(
                        f"City Concierge has reached its daily budget of {self.global_per_day} "
                        "itineraries. It resets at midnight UTC."
                    ),
                    retry_after_seconds=retry_after,
                )

            self._per_ip[client_ip] = self._per_ip.get(client_ip, 0) + 1
            self._global += 1
            return None


def client_address(
    peer: str | None, forwarded_for: str | None, *, trust_proxy: bool
) -> str:
    """The address to count against, given the socket peer and `X-Forwarded-For`.

    **Reads the LAST entry, not the first.** Caddy appends the address it saw
    to whatever the client sent, so with exactly one trusted proxy in front the
    real client is the rightmost entry and anything the client forged is pushed
    left. Taking `[0]` -- which is the common shorthand -- lets any visitor send
    `X-Forwarded-For: <random>` on every request and never hit the per-IP cap.

    `trust_proxy` gates the whole thing off, because reading the header when
    nothing overwrites it is exactly that spoofable case. It is set true only in
    the compose stack, where Caddy is the only way in.
    """
    if trust_proxy and forwarded_for:
        candidates = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if candidates:
            return candidates[-1]
    return peer or "unknown"


@lru_cache
def get_rate_limiter() -> DailyRateLimiter:
    settings = get_settings()
    return DailyRateLimiter(
        per_ip_per_day=settings.chat_rate_limit_per_ip_per_day,
        global_per_day=settings.chat_rate_limit_global_per_day,
    )
