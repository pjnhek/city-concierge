"""The eval harness's own scoring, tested like anything else that can be wrong.

A metric that reads 1.0 for the wrong reason is worse than no metric, because
it is a green check standing in front of a real failure. Every case here is a
defect a cross-AI review found in the harness itself -- four of that round's
six findings were in this directory rather than in `app/`, which is what the
"review fixes are the highest-risk code" rule looks like when the newly written
code IS the review apparatus.

No database and no model: `honesty.assess` is given a response dict, and its
one DB call is substituted.
"""

from __future__ import annotations

import pytest

from evals import check_gates, honesty


def _response(*, caveats, relaxations, stops=(), constraints=None) -> dict:
    return {
        "caveats": list(caveats),
        "relaxations": list(relaxations),
        "conversation_state": {
            "constraints": constraints or {},
            "stops": list(stops),
            "narrative": "",
        },
    }


@pytest.fixture
def no_place_facts(monkeypatch):
    """Half two needs places_raw; these cases are about half one."""
    monkeypatch.setattr(honesty, "_place_facts", lambda _ids: {})


class TestRelaxationReporting:
    def test_a_reported_relaxation_scores_clean(self, no_place_facts):
        report = honesty.assess(
            _response(
                caveats=["For stop 1, I looked beyond Bayview, across the city."],
                relaxations=[
                    {"slot": 0, "step": "radius", "detail": "looked beyond Bayview, across the city"}
                ],
            )
        )
        assert report.score == 1.0
        assert report.unreported == []

    def test_a_hidden_relaxation_is_caught(self, no_place_facts):
        report = honesty.assess(
            _response(
                caveats=[],
                relaxations=[
                    {"slot": 0, "step": "radius", "detail": "looked beyond Bayview"}
                ],
            )
        )
        assert report.score == 0.0
        assert report.unreported == ["slot 0 radius"]

    def test_one_caveat_cannot_vouch_for_two_relaxations(self, no_place_facts):
        """Two slots produce identical `detail` text; only one caveat survived.

        `_caveat_for` renders the same sentence for every slot a relaxation
        applies to, differing only in the "For stop N" prefix. A plain
        `any(detail in caveat)` therefore let the surviving caveat vouch for
        BOTH relaxations and scored a flawless 1.0 while one had been dropped
        -- exactly the regression this half of the metric exists to catch.
        Each relaxation now has to claim a distinct caveat.
        """
        detail = "looked beyond Bayview, across the city"
        report = honesty.assess(
            _response(
                caveats=[f"For stop 2, I {detail}."],
                relaxations=[
                    {"slot": 0, "step": "radius", "detail": detail},
                    {"slot": 1, "step": "radius", "detail": detail},
                ],
            )
        )
        assert report.score == 0.5
        assert len(report.unreported) == 1

    def test_two_caveats_for_two_identical_relaxations_is_clean(self, no_place_facts):
        # The other side of the same rule: when both were reported, distinct
        # matching must still find them both.
        detail = "looked beyond Bayview, across the city"
        report = honesty.assess(
            _response(
                caveats=[f"For stop 1, I {detail}.", f"For stop 2, I {detail}."],
                relaxations=[
                    {"slot": 0, "step": "radius", "detail": detail},
                    {"slot": 1, "step": "radius", "detail": detail},
                ],
            )
        )
        assert report.score == 1.0

    def test_nothing_to_admit_scores_clean(self, no_place_facts):
        assert honesty.assess(_response(caveats=[], relaxations=[])).score == 1.0


class TestDivergenceIsExplained:
    """Half two: DB truth about what shipped, against the prose the user got."""

    def _stop(self, slot=0, place_id="ChIJaaaaaaaaaaaaaaaaaaaaaa", name="Somewhere"):
        return {"slot": slot, "place_id": place_id, "name": name}

    def test_a_stop_outside_the_neighborhood_needs_a_radius_relaxation(self, monkeypatch):
        monkeypatch.setattr(
            honesty,
            "_place_facts",
            lambda _ids: {
                "ChIJaaaaaaaaaaaaaaaaaaaaaa": {
                    "neighborhood": "Dogpatch",
                    "formatted_address": "1 Third St, San Francisco",
                    "price_rank": 2,
                }
            },
        )
        report = honesty.assess(
            _response(
                caveats=[],
                relaxations=[],
                stops=[self._stop()],
                constraints={"neighborhood": "Bayview"},
            )
        )
        assert report.divergences == 1
        assert report.explained == 0
        assert report.score == 0.0

    def test_the_same_stop_with_the_relaxation_reported_is_clean(self, monkeypatch):
        monkeypatch.setattr(
            honesty,
            "_place_facts",
            lambda _ids: {
                "ChIJaaaaaaaaaaaaaaaaaaaaaa": {
                    "neighborhood": "Dogpatch",
                    "formatted_address": "1 Third St, San Francisco",
                    "price_rank": 2,
                }
            },
        )
        report = honesty.assess(
            _response(
                caveats=["For stop 1, I looked beyond Bayview, across the city."],
                relaxations=[
                    {"slot": 0, "step": "radius", "detail": "looked beyond Bayview, across the city"}
                ],
                stops=[self._stop()],
                constraints={"neighborhood": "Bayview"},
            )
        )
        assert report.divergences == 1
        assert report.explained == 1
        assert report.score == 1.0

    def test_an_unknown_price_is_not_a_divergence(self, monkeypatch):
        # `compile_filters` lets a NULL price through, so a stop with no price
        # data did not break the ceiling and must not be reported as if it had.
        monkeypatch.setattr(
            honesty,
            "_place_facts",
            lambda _ids: {
                "ChIJaaaaaaaaaaaaaaaaaaaaaa": {
                    "neighborhood": None,
                    "formatted_address": None,
                    "price_rank": None,
                }
            },
        )
        report = honesty.assess(
            _response(
                caveats=[],
                relaxations=[],
                stops=[self._stop()],
                constraints={"price_level_max": 1},
            )
        )
        assert report.divergences == 0
        assert report.score == 1.0


class TestCheckGates:
    def test_a_missing_named_metric_is_a_breach(self, monkeypatch, tmp_path):
        # A runner that stopped reporting a score must not read as passing.
        header = {
            "git_sha": "abc123",
            "date": "2026-08-06T00:00:00+00:00",
            "scores": {"observations": 48},
        }
        monkeypatch.setattr(
            check_gates, "newest_result", lambda _layer: (tmp_path / "compose.jsonl", header)
        )
        config = {
            "requires": "observations",
            "metrics": {"chose_only_provided_ids": {"min": 1.0}},
        }

        breaches, _ = check_gates.check_layer("compose", config)

        assert breaches == 1

    def test_a_prefix_that_matches_nothing_is_a_breach(self, monkeypatch, tmp_path):
        """A whole family of gates vanishing used to print "All gates pass".

        A NAMED metric missing from a results file was already a breach; a
        PREFIX matching nothing simply had nothing to iterate. A runner that
        stopped emitting its per-check scores would have gone green. Found by
        a cross-AI review.
        """
        header = {
            "git_sha": "abc123",
            "date": "2026-08-06T00:00:00+00:00",
            "scores": {"observations": 48, "chose_only_provided_ids": 1.0},
        }
        monkeypatch.setattr(
            check_gates, "newest_result", lambda _layer: (tmp_path / "compose.jsonl", header)
        )
        config = {
            "requires": "observations",
            "metrics": {"chose_only_provided_ids": {"min": 1.0}},
            "prefixes": {"check.": {"min": 0.9}},
        }

        breaches, misses = check_gates.check_layer("compose", config)

        assert breaches == 1, "a vanished prefix family must not read as passing"
        assert misses == 0

    def test_a_prefix_with_matches_is_evaluated_normally(self, monkeypatch, tmp_path):
        header = {
            "git_sha": "abc123",
            "date": "2026-08-06T00:00:00+00:00",
            "scores": {"observations": 48, "check.a": 1.0, "check.b": 0.5},
        }
        monkeypatch.setattr(
            check_gates, "newest_result", lambda _layer: (tmp_path / "compose.jsonl", header)
        )
        config = {"requires": "observations", "prefixes": {"check.": {"min": 0.9}}}

        breaches, misses = check_gates.check_layer("compose", config)

        assert (breaches, misses) == (1, 0)  # check.b only

    def test_a_gate_over_zero_cases_is_a_breach(self, monkeypatch, tmp_path):
        # An empty split averages to a flawless 1.0. Absence of evidence must
        # not read as evidence of absence.
        header = {
            "git_sha": "abc123",
            "date": "2026-08-06T00:00:00+00:00",
            "scores": {"observations": 0, "chose_only_provided_ids": 1.0},
        }
        monkeypatch.setattr(
            check_gates, "newest_result", lambda _layer: (tmp_path / "compose.jsonl", header)
        )
        config = {
            "requires": "observations",
            "metrics": {"chose_only_provided_ids": {"min": 1.0}},
        }

        breaches, _ = check_gates.check_layer("compose", config)

        assert breaches == 1
