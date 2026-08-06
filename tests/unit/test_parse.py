"""LLM call #1: turn a free-text request into a PlanSpec.

No network, no database -- the LLM client is faked at the `app.pipeline.parse`
module's `get_llm` binding, following the fake-client style in test_embed.py.
There is no respx or pytest-mock in this repo, so every fake is a plain
SimpleNamespace/class wired up with `monkeypatch`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.pipeline import parse
from app.pipeline.models import Itinerary, Stop
from app.pipeline.parse import (
    CITY_TZ,
    DEFAULT_START_DELAY_MIN,
    MAX_DAY_OFFSET,
    ParsedRequest,
    ParsedSlot,
    TimeHint,
    resolve_start_time,
    to_plan_spec,
)
from app.prompts import PARSE_SYSTEM_PROMPT, render_parse_user_prompt

# Two distinct, well-formed Google Place IDs (20-255 chars, [A-Za-z0-9_-]).
VALID_PID = "ChIJIQBpAG2ahYAR_6128GcTUEo"
VALID_PID_2 = "ChIJtest_second_place_bbbbbb"


# ---------------------------------------------------------------------------
# resolve_start_time
# ---------------------------------------------------------------------------


class TestResolveStartTime:
    def test_none_hint_returns_now_plus_default_delay(self):
        # No time named at all: start a little ahead of now, not exactly at
        # it, so the first stop is somewhere the user can actually reach.
        now = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)

        result = resolve_start_time(None, now)

        expected = now.astimezone(CITY_TZ) + timedelta(minutes=DEFAULT_START_DELAY_MIN)
        assert result == expected

    def test_a_refinement_that_names_no_time_keeps_the_plans_own_time(self):
        """The user said "7pm tomorrow" once. They should not have to say it again.

        Without this, "keep the dinner spot but find somewhere quieter for
        drinks" fell through to now + 30 minutes and moved a Thursday 19:00
        dinner to Wednesday 13:00. The bar slot then found a CAFE, because
        bars are shut at 14:30, and the only trace was a caveat saying the kept
        restaurant "may not be open at the time this itinerary now starts".
        Found by the phase-05 e2e evals: both refinement turns failed
        temporal_coherence on every single run.
        """
        now = datetime(2026, 8, 12, 12, 30, tzinfo=CITY_TZ)  # Wednesday lunchtime
        prior_start = datetime(2026, 8, 13, 19, 0, tzinfo=CITY_TZ)  # Thursday 19:00

        assert resolve_start_time(None, now, prior_start) == prior_start

    def test_a_stated_time_still_beats_the_plans_own_time(self):
        # "actually, let's go tonight instead" has to win, or a refinement
        # could never move an evening at all.
        now = datetime(2026, 8, 12, 12, 30, tzinfo=CITY_TZ)
        prior_start = datetime(2026, 8, 13, 19, 0, tzinfo=CITY_TZ)
        hint = TimeHint(day_offset=0, hour=20, minute=0)

        result = resolve_start_time(hint, now, prior_start)

        assert result == datetime(2026, 8, 12, 20, 0, tzinfo=CITY_TZ)

    def test_a_naive_prior_time_from_the_client_does_not_crash(self):
        """`conversation_state` is round-tripped verbatim and is not trusted.

        `Stop.arrival_time` has no timezone validator, so a client that
        serialises "2026-08-12T19:00:00" without an offset gets it back as a
        naive datetime. Comparing that with an aware `now` raises TypeError,
        which is a 500 on a refinement turn. Found by a cross-AI review and
        reproduced before fixing. Attached to San Francisco rather than
        rejected, the same call `SearchFilters._ensure_tz_aware` makes.
        """
        now = datetime(2026, 8, 12, 12, 30, tzinfo=CITY_TZ)
        naive = datetime(2026, 8, 13, 19, 0)  # no tzinfo

        result = resolve_start_time(None, now, naive)

        assert result == datetime(2026, 8, 13, 19, 0, tzinfo=CITY_TZ)

    def test_a_naive_prior_time_in_the_past_still_falls_back(self):
        # The tz repair must not accidentally bypass the already-passed guard.
        now = datetime(2026, 8, 12, 22, 0, tzinfo=CITY_TZ)
        naive = datetime(2026, 8, 12, 19, 0)  # three hours ago, no tzinfo

        result = resolve_start_time(None, now, naive)

        assert result == now + timedelta(minutes=DEFAULT_START_DELAY_MIN)

    def test_a_prior_time_that_has_already_passed_is_not_inherited(self):
        # Re-planning an evening into the past is worse than moving it: every
        # opening-hours check would then be answered for a time nobody can go.
        now = datetime(2026, 8, 12, 22, 0, tzinfo=CITY_TZ)
        prior_start = datetime(2026, 8, 12, 19, 0, tzinfo=CITY_TZ)  # three hours ago

        result = resolve_start_time(None, now, prior_start)

        assert result == now + timedelta(minutes=DEFAULT_START_DELAY_MIN)

    def test_hint_resolves_to_absolute_local_time(self):
        # A same-day hint later than "now" applies directly, no rollover.
        now = datetime(2026, 8, 5, 10, 0, tzinfo=CITY_TZ)  # Wednesday 10:00
        hint = TimeHint(day_offset=0, hour=19, minute=30)

        result = resolve_start_time(hint, now)

        assert result == datetime(2026, 8, 5, 19, 30, tzinfo=CITY_TZ)

    def test_day_offset_one_is_tomorrow(self):
        now = datetime(2026, 8, 5, 10, 0, tzinfo=CITY_TZ)
        hint = TimeHint(day_offset=1, hour=9, minute=0)

        result = resolve_start_time(hint, now)

        assert result == datetime(2026, 8, 6, 9, 0, tzinfo=CITY_TZ)

    def test_rollover_to_tomorrow_when_wall_clock_time_already_passed(self):
        # At 22:00 Friday, "brunch at 11" with no explicit day means Saturday,
        # not an 11:00 that already happened eleven hours ago.
        now = datetime(2026, 8, 7, 22, 0, tzinfo=CITY_TZ)  # Friday 22:00
        hint = TimeHint(day_offset=0, hour=11, minute=0)

        result = resolve_start_time(hint, now)

        assert result == datetime(2026, 8, 8, 11, 0, tzinfo=CITY_TZ)  # Saturday 11:00

    def test_rollover_does_not_double_apply_with_explicit_day_offset(self):
        # Same "wall-clock time earlier than now" shape as the rollover case
        # above, but day_offset=1 already states tomorrow explicitly. The
        # rollover guard must not add a SECOND day on top of that -- it may
        # only fire when the model gave no day at all.
        now = datetime(2026, 8, 7, 22, 0, tzinfo=CITY_TZ)  # Friday 22:00
        hint = TimeHint(day_offset=1, hour=11, minute=0)

        result = resolve_start_time(hint, now)

        assert result == datetime(2026, 8, 8, 11, 0, tzinfo=CITY_TZ)  # Saturday, not Sunday

    def test_utc_now_is_converted_to_sf_local_day_before_hour_is_applied(self):
        # 2026-08-06 03:00 UTC is 2026-08-05 20:00 PDT (UTC-7): a different
        # calendar day. If the hour were applied to the UTC date instead of
        # the converted SF date, this would resolve to Aug 6, not Aug 5.
        now = datetime(2026, 8, 6, 3, 0, tzinfo=timezone.utc)
        hint = TimeHint(day_offset=0, hour=21, minute=0)  # 21:00 > 20:00 SF-local now

        result = resolve_start_time(hint, now)

        assert result == datetime(2026, 8, 5, 21, 0, tzinfo=CITY_TZ)


class TestTimeHintValidation:
    """`TimeHint` is the entire defence against a hallucinated date: it can
    only express an offset and a wall-clock time, and pydantic must reject
    anything outside that shape before it ever reaches `resolve_start_time`.
    """

    def test_rejects_hour_24(self):
        with pytest.raises(ValidationError):
            TimeHint(day_offset=0, hour=24, minute=0)

    def test_rejects_minute_60(self):
        with pytest.raises(ValidationError):
            TimeHint(day_offset=0, hour=10, minute=60)

    def test_rejects_negative_day_offset(self):
        with pytest.raises(ValidationError):
            TimeHint(day_offset=-1, hour=10, minute=0)

    def test_rejects_day_offset_beyond_the_max(self):
        # MAX_DAY_OFFSET bounds how far ahead a request may be planned; one
        # past it is exactly the boundary a typo or a misparse would hit.
        with pytest.raises(ValidationError):
            TimeHint(day_offset=MAX_DAY_OFFSET + 1, hour=10, minute=0)

    def test_accepts_day_offset_at_the_max(self):
        # The boundary itself must still be valid -- only ABOVE it is rejected.
        hint = TimeHint(day_offset=MAX_DAY_OFFSET, hour=10, minute=0)
        assert hint.day_offset == MAX_DAY_OFFSET


# ---------------------------------------------------------------------------
# to_plan_spec
# ---------------------------------------------------------------------------


def _slot(category="restaurant", query_text="dinner", **kw) -> ParsedSlot:
    return ParsedSlot(category=category, query_text=query_text, **kw)


NOW = datetime(2026, 8, 5, 18, 0, tzinfo=CITY_TZ)


class TestToPlanSpec:
    def test_requested_primary_types_equals_slot_categories_in_order(self):
        parsed = ParsedRequest(
            slots=[_slot(category="restaurant"), _slot(category="bar"), _slot(category="cafe")]
        )

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.constraints.requested_primary_types == ["restaurant", "bar", "cafe"]

    def test_num_stops_equals_slot_count(self):
        parsed = ParsedRequest(slots=[_slot(), _slot(category="bar")])

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.constraints.num_stops == 2

    def test_num_stops_is_none_for_zero_slots(self):
        # `or None` on `len(slots)`: zero stops must not become the constraint
        # "exactly zero stops", which validate.py would read very differently
        # from "the request did not name a slot count."
        parsed = ParsedRequest(slots=[])

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.constraints.num_stops is None

    def test_slot_price_max_falls_back_to_whole_trip_budget(self):
        parsed = ParsedRequest(
            price_level_max=3,
            slots=[_slot(price_max=None)],
        )

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.slots[0].price_max == 3

    def test_slot_level_price_max_wins_over_whole_trip_budget(self):
        parsed = ParsedRequest(
            price_level_max=3,
            slots=[_slot(price_max=1)],
        )

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.slots[0].price_max == 1

    def test_walking_budget_converts_minutes_to_metres_at_80_per_minute(self):
        parsed = ParsedRequest(walking_budget_min=20, slots=[])

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.constraints.walking_budget_m == 1600

    def test_walking_budget_none_leaves_user_constraints_default(self):
        # UserConstraints.walking_budget_m defaults to 2400 (~30 min). When
        # the model gives no minutes, that default must survive untouched
        # rather than being overwritten with a converted None/0.
        parsed = ParsedRequest(walking_budget_min=None, slots=[])

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.constraints.walking_budget_m == 2400

    def test_keep_existing_copies_place_id_from_prior_itinerary(self):
        # The model is never given a place_id field to fill in -- ParsedSlot
        # has none. The only way `keep_place_id` can be populated is the
        # server copying it from the PRIOR itinerary at the matching slot.
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0,
                    place_id=VALID_PID,
                    name="Existing Place",
                    rationale="kept from last turn",
                    source="google_places",
                )
            ]
        )
        parsed = ParsedRequest(slots=[_slot(keep_existing=True)])

        spec = to_plan_spec(parsed, prior, NOW)

        assert spec.slots[0].keep_place_id == VALID_PID

    def test_a_refinement_inherits_the_start_time_from_the_prior_itinerary(self):
        # End to end through `to_plan_spec`, not just `resolve_start_time`:
        # the prior start is read off the first stop that has an arrival time,
        # so an Itinerary that never gained a scheduling field of its own
        # still carries the answer.
        when = datetime(2026, 8, 13, 19, 0, tzinfo=CITY_TZ)
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0,
                    place_id=VALID_PID,
                    name="Dinner",
                    rationale="r",
                    source="google_places",
                    arrival_time=when,
                )
            ]
        )
        parsed = ParsedRequest(slots=[_slot(keep_existing=True)])  # no start_time

        spec = to_plan_spec(parsed, prior, NOW)

        assert spec.start_time == when

    def test_a_prior_itinerary_with_no_arrival_times_falls_back_to_now(self):
        # A prior state that was never scheduled has nothing to inherit; the
        # default has to still apply rather than raise or produce None.
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0,
                    place_id=VALID_PID,
                    name="Dinner",
                    rationale="r",
                    source="google_places",
                )
            ]
        )
        parsed = ParsedRequest(slots=[_slot(keep_existing=True)])

        spec = to_plan_spec(parsed, prior, NOW)

        assert spec.start_time == resolve_start_time(None, NOW)

    def test_keep_existing_matches_by_slot_index_not_position(self):
        # Two prior stops; the refinement turn only asks to keep slot 1. The
        # kept id must come from the prior stop with slot == 1, not from
        # whichever stop happens to be first in the prior list.
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0, place_id=VALID_PID, name="Dinner", rationale="r", source="google_places"
                ),
                Stop(
                    slot=1,
                    place_id=VALID_PID_2,
                    name="Drinks",
                    rationale="r",
                    source="google_places",
                ),
            ]
        )
        parsed = ParsedRequest(
            slots=[_slot(category="restaurant"), _slot(category="bar", keep_existing=True)]
        )

        spec = to_plan_spec(parsed, prior, NOW)

        assert spec.slots[0].keep_place_id is None
        assert spec.slots[1].keep_place_id == VALID_PID_2

    def test_keep_existing_with_no_prior_itinerary_leaves_place_id_none(self):
        # A first turn has no prior itinerary at all. The model can still be
        # (wrongly, or optimistically) marking keep_existing=True; that must
        # not raise, it is just an open slot.
        parsed = ParsedRequest(slots=[_slot(keep_existing=True)])

        spec = to_plan_spec(parsed, None, NOW)

        assert spec.slots[0].keep_place_id is None

    def test_keep_existing_with_no_matching_prior_stop_leaves_place_id_none(self):
        # A prior itinerary exists but has no stop at this slot index (e.g.
        # the itinerary grew a slot since the last turn).
        prior = Itinerary(stops=[])
        parsed = ParsedRequest(slots=[_slot(keep_existing=True)])

        spec = to_plan_spec(parsed, prior, NOW)

        assert spec.slots[0].keep_place_id is None

    def test_slot_index_always_matches_position(self):
        parsed = ParsedRequest(
            slots=[_slot(category="restaurant"), _slot(category="bar"), _slot(category="cafe")]
        )

        spec = to_plan_spec(parsed, None, NOW)

        assert [slot.index for slot in spec.slots] == [0, 1, 2]


# ---------------------------------------------------------------------------
# parse_request
# ---------------------------------------------------------------------------


class _FakeParseCall:
    """Mimics `AsyncOpenAI().chat.completions.parse`.

    Records every call so tests can assert on how it was invoked, and returns
    whatever `parsed` object it was built with -- including None, to exercise
    the refusal/truncation path.
    """

    def __init__(self, parsed: ParsedRequest | None, calls: list[dict]) -> None:
        self._parsed = parsed
        self._calls = calls

    async def __call__(self, *, messages, response_format, model, temperature):
        self._calls.append(
            {
                "messages": messages,
                "response_format": response_format,
                "model": model,
                "temperature": temperature,
            }
        )
        message = SimpleNamespace(parsed=self._parsed)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _fake_llm(parsed: ParsedRequest | None, calls: list[dict]) -> SimpleNamespace:
    completions = SimpleNamespace(parse=_FakeParseCall(parsed, calls))
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return SimpleNamespace(client=client, model="gpt-parse-test", temperature=0.15)


@pytest.fixture
def calls() -> list[dict]:
    return []


class TestParseRequest:
    async def test_returns_the_mapped_plan_spec(self, monkeypatch, calls):
        parsed = ParsedRequest(slots=[_slot(category="restaurant", query_text="omakase")])
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(parsed, calls))

        spec = await parse.parse_request("omakase dinner", None, NOW)

        assert spec.slots[0].category == "restaurant"
        assert spec.slots[0].query_text == "omakase"
        assert spec.start_time == resolve_start_time(None, NOW)

    async def test_calls_the_model_exactly_once(self, monkeypatch, calls):
        parsed = ParsedRequest(slots=[])
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(parsed, calls))

        await parse.parse_request("anything", None, NOW)

        assert len(calls) == 1

    async def test_passes_response_format_and_configured_model_and_temperature(
        self, monkeypatch, calls
    ):
        parsed = ParsedRequest(slots=[])
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(parsed, calls))

        await parse.parse_request("anything", None, NOW)

        assert calls[0]["response_format"] is ParsedRequest
        assert calls[0]["model"] == "gpt-parse-test"
        assert calls[0]["temperature"] == 0.15

    async def test_none_parsed_raises_instead_of_returning_a_default_spec(
        self, monkeypatch, calls
    ):
        # A refusal or a truncated response comes back as parsed=None. Every
        # later pipeline stage needs a real PlanSpec, so inventing an empty
        # one here would silently answer a question the user never asked.
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(None, calls))

        with pytest.raises(ValueError, match="no structured plan"):
            await parse.parse_request("anything", None, NOW)

    async def test_user_prompt_contains_the_injected_now(self, monkeypatch, calls):
        parsed = ParsedRequest(slots=[])
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(parsed, calls))

        await parse.parse_request("dinner for two", None, NOW)

        user_message = calls[0]["messages"][1]
        assert user_message["content"] == render_parse_user_prompt("dinner for two", None, NOW)

    async def test_system_prompt_is_sent_with_role_system(self, monkeypatch, calls):
        parsed = ParsedRequest(slots=[])
        monkeypatch.setattr(parse, "get_llm", lambda stage: _fake_llm(parsed, calls))

        await parse.parse_request("anything", None, NOW)

        system_message = calls[0]["messages"][0]
        assert system_message == {"role": "system", "content": PARSE_SYSTEM_PROMPT}


# ---------------------------------------------------------------------------
# render_parse_user_prompt
# ---------------------------------------------------------------------------


class TestRenderParseUserPrompt:
    def test_includes_the_current_date_and_time(self):
        rendered = render_parse_user_prompt("dinner", None, NOW)

        assert NOW.strftime("%A %d %B %Y, %H:%M") in rendered

    def test_refinement_turn_lists_prior_stops_by_slot_index(self):
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0,
                    place_id=VALID_PID,
                    name="Foo Restaurant",
                    rationale="r",
                    source="google_places",
                ),
                Stop(
                    slot=1,
                    place_id=VALID_PID_2,
                    name="Bar Baz",
                    rationale="r",
                    source="google_places",
                ),
            ]
        )

        rendered = render_parse_user_prompt("make it fancier", prior, NOW)

        assert "slot 0: Foo Restaurant" in rendered
        assert "slot 1: Bar Baz" in rendered

    def test_first_turn_with_no_prior_itinerary_mentions_no_slots(self):
        rendered = render_parse_user_prompt("dinner for two", None, NOW)

        assert "slot" not in rendered.lower()

    def test_never_contains_a_place_id(self):
        # The model must never be handed an id to echo back -- that is the
        # whole reason keep_existing exists instead of a free-text place_id
        # field on ParsedSlot. Assert the actual id string is absent from the
        # rendered prompt, not just that the field name "place_id" is absent.
        prior = Itinerary(
            stops=[
                Stop(
                    slot=0,
                    place_id=VALID_PID,
                    name="Foo Restaurant",
                    rationale="r",
                    source="google_places",
                )
            ]
        )

        rendered = render_parse_user_prompt("keep dinner, change the bar", prior, NOW)

        assert VALID_PID not in rendered
        assert "place_id" not in rendered


class TestPriceCoercion:
    """Regression: a dollar figure in a rank field crashed the request.

    "under $15 a head" came back from the real model as `price_max=15`.
    `SlotSpec` correctly rejects that (the scale is 0-4), so the whole request
    died with a 500. OpenAI's structured outputs do NOT enforce
    `minimum`/`maximum` -- the strict schema subset ignores them -- so the
    prompt saying "0-4" is guidance, never a guarantee.

    Found by the live smoke test on its first over-constrained query. No
    faked-model test could have found it, because a fake sends what the schema
    says rather than what a model actually does.
    """

    @pytest.mark.parametrize("rank", [0, 1, 2, 3, 4])
    def test_a_valid_rank_passes_through_untouched(self, rank):
        assert parse.coerce_price_rank(rank) == rank

    def test_none_stays_none(self):
        assert parse.coerce_price_rank(None) is None

    @pytest.mark.parametrize(
        ("dollars", "expected_rank"),
        [(5, 1), (10, 1), (15, 2), (25, 2), (30, 3), (50, 3), (80, 4), (500, 4)],
    )
    def test_a_dollar_amount_is_read_as_dollars_not_clamped(self, dollars, expected_rank):
        # Clamping 15 to 4 would turn "cheap" into "very expensive" and answer
        # the opposite of the question the user asked. Converting is the only
        # reading that preserves intent.
        assert parse.coerce_price_rank(dollars) == expected_rank

    def test_a_cheap_budget_never_becomes_an_expensive_one(self):
        # The property that actually matters, stated directly.
        assert parse.coerce_price_rank(15) < 4

    def test_a_negative_is_treated_as_unstated(self):
        assert parse.coerce_price_rank(-1) is None

    def test_an_out_of_range_price_no_longer_crashes_the_request(self):
        # The end-to-end shape of the bug: this used to raise ValidationError
        # out of to_plan_spec and become a 500.
        parsed = ParsedRequest(
            price_level_max=15,
            slots=[ParsedSlot(category="restaurant", query_text="dinner", price_max=15)],
        )
        spec = parse.to_plan_spec(parsed, None, NOW)

        assert spec.slots[0].price_max == 2
        assert spec.constraints.price_level_max == 2

    def test_the_dollar_figure_is_kept_rather_than_discarded(self):
        # The rank is lossy, so the original number is preserved where it
        # actually belongs instead of being thrown away.
        parsed = ParsedRequest(price_level_max=15, slots=[])
        spec = parse.to_plan_spec(parsed, None, NOW)
        assert spec.constraints.budget_per_person_max == 15

    def test_a_real_rank_is_not_mistaken_for_dollars(self):
        parsed = ParsedRequest(price_level_max=2, slots=[])
        spec = parse.to_plan_spec(parsed, None, NOW)
        assert spec.constraints.price_level_max == 2
        assert spec.constraints.budget_per_person_max is None


class TestNowIsRenderedInCityTime:
    """Regression: the injected `now` was rendered in UTC.

    The caller passes a UTC instant. Rendering it verbatim told the model
    "Right now it is Thursday 06 August 2026, 02:58 in San Francisco" when it
    was 19:58 on the Wednesday -- the wrong hour AND the wrong day, injected
    into the single input the whole TimeHint design exists to stop the model
    guessing at. It produced small-hours start times, which then drove the
    opening-hours filter and the itinerary the user saw.

    Caught by reading a live smoke narrative that said "around 02:58" for an
    evening request. Every faked-model test passed throughout, because the
    fake does not read the prompt.
    """

    def test_an_evening_in_sf_is_not_rendered_as_the_next_morning(self):
        from app.prompts import render_parse_user_prompt

        # 02:58 UTC on Thursday is 19:58 on Wednesday in San Francisco.
        utc_now = datetime(2026, 8, 6, 2, 58, tzinfo=timezone.utc)
        prompt = render_parse_user_prompt("dinner", None, utc_now)

        assert "19:58" in prompt
        assert "Wednesday" in prompt
        assert "02:58" not in prompt
        assert "Thursday" not in prompt

    def test_a_naive_reading_would_have_failed_this(self):
        # Guards the guard: if someone reverts to strftime on the raw UTC
        # value, the assertions above must be the thing that fails.
        from app.prompts import render_parse_user_prompt

        utc_now = datetime(2026, 8, 6, 2, 58, tzinfo=timezone.utc)
        assert utc_now.strftime("%H:%M") == "02:58"
        assert "02:58" not in render_parse_user_prompt("dinner", None, utc_now)

    def test_a_time_already_in_city_tz_is_unchanged(self):
        from app.pipeline.parse import CITY_TZ
        from app.prompts import render_parse_user_prompt

        local = datetime(2026, 8, 5, 19, 58, tzinfo=CITY_TZ)
        assert "19:58" in render_parse_user_prompt("dinner", None, local)


class TestDietaryNegation:
    """Regression: "non-vegetarian" registered as a requirement FOR vegetarian.

    It normalises to "non vegetarian", which contains the whole word
    "vegetarian", so the scanner bound `serves_vegetarian=True` and caveated
    about a constraint that is the opposite of what was asked. Found by a
    cross-AI review.
    """

    @pytest.mark.parametrize(
        "message",
        [
            "find a non-vegetarian dinner",
            "somewhere not vegan please",
            "no gluten free nonsense, just steak",
            "anti vegan steakhouse",
            "dinner without vegan options",
        ],
    )
    def test_a_negated_term_is_not_a_requirement(self, message):
        assert parse.detect_dietary(message) == []

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("a vegan dinner", ["vegan"]),
            ("gluten free bakery", ["gluten free"]),
            ("halal dinner tonight", ["halal"]),
            ("vegetarian and gluten-free", ["vegetarian", "gluten free"]),
        ],
    )
    def test_a_real_requirement_is_still_found(self, message, expected):
        # The negation guard must not turn the detector off.
        assert parse.detect_dietary(message) == expected

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("not vegan but my partner is vegan", ["vegan"]),
            ("no gluten free nonsense, but halal matters", ["halal"]),
            ("vegan vegan vegan", ["vegan"]),
        ],
    )
    def test_a_later_un_negated_mention_still_counts(self, message, expected):
        """The negation guard checked only the FIRST occurrence of a term.

        A message that negates a term once and states it again as a real
        requirement ("not vegan but my partner is vegan") had the whole
        constraint dropped -- the exact failure the scanner exists to prevent,
        reintroduced by the fix for the opposite one. A term counts if it
        appears un-negated anywhere.
        """
        assert parse.detect_dietary(message) == expected
