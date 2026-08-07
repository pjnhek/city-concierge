"""The daily caps, and the wire shape a refusal has to arrive in.

Two things are worth testing here beyond "does it count". First, that a
**refused** request does not consume the global budget -- a refusal spends no
money, so charging it against the day's allowance would let a client that is
already over its own cap burn the shared one for everybody. Second, that the
429 leaves in exactly the shape `frontend/src/api/chat.ts` classifies as
`rate_limited`: status, `Retry-After`, and a `{"detail": ...}` body. That
contract was pinned in `rebuild_plan/07-deploy.md` task 7 before this code
existed, and a limiter that drifts off it lands in the client's generic fault
register instead of the house notice with the countdown.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, main, ratelimit
from app.ratelimit import (
    DailyRateLimiter,
    _seconds_until_next_utc_midnight,
    client_address,
)

NOON = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)
NEXT_DAY = datetime(2026, 8, 13, 9, 0, tzinfo=timezone.utc)


class TestDisabledByDefault:
    """Both limits 0 means the harnesses are never refused.

    `evals/run_e2e.py` and `scripts/smoke_chat.py` each fire 30+ requests at a
    real uvicorn from 127.0.0.1. A limiter that was on by default would refuse
    a verification run and read as a pipeline regression.
    """

    def test_zero_zero_never_refuses(self):
        limiter = DailyRateLimiter(per_ip_per_day=0, global_per_day=0)
        assert not limiter.enabled
        for _ in range(500):
            assert limiter.check("1.2.3.4", NOON) is None

    def test_settings_default_to_off(self):
        settings = config.Settings(_env_file=None)
        assert settings.chat_rate_limit_per_ip_per_day == 0
        assert settings.chat_rate_limit_global_per_day == 0
        assert settings.trust_proxy_headers is False

    @pytest.mark.parametrize(("per_ip", "globally"), [(1, 0), (0, 1), (1, 1)])
    def test_either_limit_alone_enables_it(self, per_ip, globally):
        assert DailyRateLimiter(per_ip, globally).enabled


class TestPerIpCap:
    def test_allows_exactly_the_cap_then_refuses(self):
        limiter = DailyRateLimiter(per_ip_per_day=3, global_per_day=0)
        assert [limiter.check("1.2.3.4", NOON) for _ in range(3)] == [None, None, None]

        refusal = limiter.check("1.2.3.4", NOON)
        assert refusal is not None
        assert "3 itineraries" in refusal.detail
        assert "this address" in refusal.detail

    def test_one_address_hitting_its_cap_does_not_refuse_another(self):
        limiter = DailyRateLimiter(per_ip_per_day=2, global_per_day=0)
        for _ in range(3):
            limiter.check("1.1.1.1", NOON)

        assert limiter.check("1.1.1.1", NOON) is not None
        assert limiter.check("2.2.2.2", NOON) is None


class TestGlobalCap:
    def test_sums_across_addresses(self):
        limiter = DailyRateLimiter(per_ip_per_day=0, global_per_day=3)
        assert limiter.check("1.1.1.1", NOON) is None
        assert limiter.check("2.2.2.2", NOON) is None
        assert limiter.check("3.3.3.3", NOON) is None

        refusal = limiter.check("4.4.4.4", NOON)
        assert refusal is not None
        assert "daily budget of 3" in refusal.detail

    def test_a_refused_request_does_not_consume_the_global_budget(self):
        """The load-bearing one.

        An address that is already over its own cap must not be able to drain
        the shared allowance by continuing to knock: those requests spend
        nothing, so counting them would let one visitor close the door on
        everyone else for free.
        """
        limiter = DailyRateLimiter(per_ip_per_day=1, global_per_day=5)
        assert limiter.check("1.1.1.1", NOON) is None

        for _ in range(50):
            assert limiter.check("1.1.1.1", NOON) is not None

        # Four of the five remain for everybody else.
        for octet in range(2, 6):
            assert limiter.check(f"{octet}.{octet}.{octet}.{octet}", NOON) is None
        assert limiter.check("9.9.9.9", NOON) is not None

    def test_per_ip_is_checked_before_global(self):
        """The message has to name the reason the caller can act on."""
        limiter = DailyRateLimiter(per_ip_per_day=1, global_per_day=1)
        assert limiter.check("1.1.1.1", NOON) is None

        refusal = limiter.check("1.1.1.1", NOON)
        assert refusal is not None
        assert "this address" in refusal.detail


class TestDayRollover:
    def test_both_counters_reset(self):
        limiter = DailyRateLimiter(per_ip_per_day=1, global_per_day=1)
        assert limiter.check("1.1.1.1", NOON) is None
        assert limiter.check("1.1.1.1", NOON) is not None

        assert limiter.check("1.1.1.1", NEXT_DAY) is None

    def test_rollover_discards_the_address_table(self):
        """This is what bounds memory: one day of unique addresses, never more."""
        limiter = DailyRateLimiter(per_ip_per_day=5, global_per_day=0)
        for octet in range(1, 60):
            limiter.check(f"10.0.0.{octet}", NOON)
        assert len(limiter._per_ip) == 59

        limiter.check("10.0.0.1", NEXT_DAY)
        assert len(limiter._per_ip) == 1


class TestRetryAfter:
    def test_counts_seconds_to_next_utc_midnight(self):
        assert _seconds_until_next_utc_midnight(NOON) == 12 * 3600

    def test_never_zero(self):
        """`Retry-After: 0` reads as 'retry now', which is the opposite of a refusal."""
        midnight = datetime(2026, 8, 12, 23, 59, 59, 999999, tzinfo=timezone.utc)
        assert _seconds_until_next_utc_midnight(midnight) >= 1

    def test_a_non_utc_now_is_converted_not_assumed(self):
        from datetime import timedelta

        pacific_noon = datetime(2026, 8, 12, 5, 0, tzinfo=timezone(timedelta(hours=-7)))
        assert _seconds_until_next_utc_midnight(pacific_noon) == 12 * 3600

    def test_refusal_carries_it(self):
        limiter = DailyRateLimiter(per_ip_per_day=1, global_per_day=0)
        limiter.check("1.1.1.1", NOON)
        refusal = limiter.check("1.1.1.1", NOON)
        assert refusal is not None
        assert refusal.retry_after_seconds == 12 * 3600


class TestClientAddress:
    def test_reads_the_last_forwarded_entry_not_the_first(self):
        """Spoof resistance.

        Caddy appends the address it saw, so with one trusted proxy the real
        client is rightmost and anything the visitor forged is pushed left.
        Reading `[0]` -- the common shorthand -- would let every request claim a
        fresh address and never hit the per-IP cap.
        """
        forged = "9.9.9.9, 8.8.8.8"
        assert client_address("172.18.0.2", forged, trust_proxy=True) == "8.8.8.8"

    def test_single_entry(self):
        assert client_address("172.18.0.2", "8.8.8.8", trust_proxy=True) == "8.8.8.8"

    def test_ignores_the_header_when_not_behind_a_proxy(self):
        assert client_address("1.2.3.4", "9.9.9.9", trust_proxy=False) == "1.2.3.4"

    def test_falls_back_to_the_peer_when_the_header_is_absent_or_empty(self):
        assert client_address("1.2.3.4", None, trust_proxy=True) == "1.2.3.4"
        assert client_address("1.2.3.4", "", trust_proxy=True) == "1.2.3.4"
        assert client_address("1.2.3.4", " , ", trust_proxy=True) == "1.2.3.4"

    def test_falls_back_to_a_placeholder_when_there_is_no_peer_at_all(self):
        assert client_address(None, None, trust_proxy=False) == "unknown"


@pytest.fixture
def spent_client(monkeypatch):
    """A TestClient whose one-per-address allowance is already spent.

    The pipeline is replaced with something that raises, so a request reaching
    it is a test failure rather than a silent pass: the limiter has to refuse
    *before* any money would be spent, and asserting only on the status code
    would not prove that.
    """

    async def fake_run_pipeline(*_args, **_kwargs):
        raise AssertionError("the limiter must refuse before the pipeline is reached")

    async def no_log(*_args, **_kwargs):
        return None

    limiter = DailyRateLimiter(per_ip_per_day=1, global_per_day=0)
    # TestClient presents itself as "testclient"; spend the single allowance so
    # every request the test makes is over the cap.
    assert limiter.check("testclient", datetime.now(timezone.utc)) is None

    monkeypatch.setattr(main, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(main, "log_query", no_log)
    monkeypatch.setattr(main, "get_rate_limiter", lambda: limiter)

    with TestClient(main.app) as client:
        yield client


class TestRefusalOnTheWire:
    """The exact shape `frontend/src/api/chat.ts` classifies as `rate_limited`."""

    BODY = {"message": "dinner then a drink"}

    def test_chat_refuses_with_429_retry_after_and_a_detail_body(self, spent_client):
        response = spent_client.post("/chat", json=self.BODY)

        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) > 0
        assert set(response.json()) == {"detail"}
        assert isinstance(response.json()["detail"], str)
        assert response.json()["detail"].strip()

    def test_chat_sync_is_capped_too(self, spent_client):
        """The cheaper door reaches the same pipeline and spends the same money."""
        response = spent_client.post("/chat/sync", json=self.BODY)

        assert response.status_code == 429
        assert set(response.json()) == {"detail"}

    def test_health_is_never_capped(self, spent_client):
        """The proxy and the deploy step gate on /health; a cap would break both."""
        # 503 is fine here (a unit run has no database); 429 is not.
        assert spent_client.get("/health").status_code in (200, 503)

    def test_the_body_is_not_validation_shaped(self, spent_client):
        """A 422-shaped body would render as raw JSON under the client's notice.

        FastAPI's validation errors put a LIST under `detail`. The client lifts
        messages out of that list; a refusal must not look like one.
        """
        detail = spent_client.post("/chat", json=self.BODY).json()["detail"]
        assert not isinstance(detail, list)


class TestAllowedRequestReachesThePipeline:
    """The limiter must be invisible when the caller is under the cap."""

    def test_under_the_cap_the_pipeline_runs(self, monkeypatch):
        called = False

        async def fake_run_pipeline(*_args, **_kwargs):
            nonlocal called
            called = True
            raise RuntimeError("stop here; reaching this proves the limiter allowed it")

        async def no_log(*_args, **_kwargs):
            return None

        monkeypatch.setattr(main, "run_pipeline", fake_run_pipeline)
        monkeypatch.setattr(main, "log_query", no_log)
        monkeypatch.setattr(
            main,
            "get_rate_limiter",
            lambda: DailyRateLimiter(per_ip_per_day=5, global_per_day=5),
        )

        with TestClient(main.app) as client:
            response = client.post("/chat/sync", json={"message": "dinner"})

        assert called, "an allowed request never reached the pipeline"
        assert response.status_code == 500  # the deliberate RuntimeError, not a 429


def test_module_level_factory_is_still_the_default():
    """Guards the monkeypatch target: main must resolve the limiter lazily."""
    assert main.get_rate_limiter is ratelimit.get_rate_limiter


class TestARejectedBodyDoesNotConsumeTheBudget:
    """Cross-AI review finding 1, reproduced before it was fixed.

    The limiter used to be a `Depends`, and FastAPI resolves dependencies
    BEFORE it validates the request body. So a request that could never reach
    the pipeline still spent one of the day's itineraries: 300 posts of `{}`
    each returned 422 and each consumed a global slot, closing the door on
    every real visitor until midnight UTC for the price of a malformed body.

    It is now called from the handler body, after `ChatRequest` has parsed.
    """

    @pytest.fixture
    def counting(self, monkeypatch):
        async def fake_run_pipeline(*_args, **_kwargs):
            raise RuntimeError("reached the pipeline")

        async def no_log(*_args, **_kwargs):
            return None

        limiter = DailyRateLimiter(per_ip_per_day=0, global_per_day=300)
        monkeypatch.setattr(main, "run_pipeline", fake_run_pipeline)
        monkeypatch.setattr(main, "log_query", no_log)
        monkeypatch.setattr(main, "get_rate_limiter", lambda: limiter)
        with TestClient(main.app) as client:
            yield client, limiter

    @pytest.mark.parametrize(
        ("body", "why"),
        [
            ({}, "missing the required `message`"),
            ({"message": 12345}, "`message` is the wrong type"),
            ({"message": "hi", "history": "not-a-list"}, "`history` is the wrong type"),
        ],
    )
    @pytest.mark.parametrize("path", ["/chat", "/chat/sync"])
    def test_a_422_costs_nothing(self, counting, path, body, why):
        client, limiter = counting

        response = client.post(path, json=body)

        assert response.status_code == 422, why
        assert limiter._global == 0, f"a 422 ({why}) consumed budget"

    @pytest.mark.parametrize("path", ["/chat", "/chat/sync"])
    def test_a_valid_body_does_count(self, counting, path):
        """The other direction: the fix must not stop counting real requests."""
        client, limiter = counting

        client.post(path, json={"message": "dinner then a drink"})

        assert limiter._global == 1


class TestConcurrentCallersCannotExceedTheCap:
    """Cross-AI review finding 2, reproduced before it was fixed.

    The original argued no lock was needed: "uvicorn runs a single event loop
    and `check()` has no `await`, so nothing can interleave". Wrong twice.
    FastAPI runs a *synchronous* dependency in an AnyIO worker thread, so the
    enforcement path was never on the event loop; and the argument was about
    the caller rather than about this class, which is the kind of invariant a
    future caller silently breaks.

    Measured on the unlocked version: 64 threads against a cap of 5 let 9
    through -- both counters read below the cap, both callers passed, both
    proceeded to the paid pipeline.
    """

    @staticmethod
    def _hammer(limiter, threads: int, ip: str = "203.0.113.1") -> int:
        import threading

        barrier = threading.Barrier(threads)
        allowed: list[int] = []
        guard = threading.Lock()

        def run() -> None:
            barrier.wait()
            if limiter.check(ip, NOON) is None:
                with guard:
                    allowed.append(1)

        workers = [threading.Thread(target=run) for _ in range(threads)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        return len(allowed)

    @pytest.mark.parametrize("cap", [1, 5])
    def test_per_ip_cap_holds_under_contention(self, cap):
        import sys

        # Preempt aggressively. At the default switch interval the race window
        # is narrow enough that the unlocked version passed this test, which is
        # exactly what made the bug survive review in the first place.
        original = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            worst = 0
            for _ in range(200):
                limiter = DailyRateLimiter(per_ip_per_day=cap, global_per_day=0)
                worst = max(worst, self._hammer(limiter, threads=32))
        finally:
            sys.setswitchinterval(original)

        assert worst == cap, f"{worst} callers passed a cap of {cap}"

    def test_global_cap_holds_under_contention(self):
        import sys

        original = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            worst = 0
            for _ in range(200):
                limiter = DailyRateLimiter(per_ip_per_day=0, global_per_day=5)
                worst = max(worst, self._hammer(limiter, threads=32))
        finally:
            sys.setswitchinterval(original)

        assert worst == 5, f"{worst} callers passed a global cap of 5"

    def test_no_increments_are_lost(self):
        """The counters must total exactly what was allowed, not approximately."""
        limiter = DailyRateLimiter(per_ip_per_day=10_000, global_per_day=10_000)
        allowed = self._hammer(limiter, threads=32)

        assert allowed == 32
        assert limiter._global == 32
        assert limiter._per_ip["203.0.113.1"] == 32
