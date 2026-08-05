"""Routes API v2 client: haversine fallback, request construction, response
parsing, and error/timeout handling.

No pytest-mock in this project's dev deps, so httpx.AsyncClient.post is
patched directly with unittest.mock.AsyncMock via monkeypatch.
"""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import get_settings
from app.geo import WALKING_SPEED_M_PER_MIN, haversine_m
from app.services.directions import (
    DEFAULT_MODE,
    DirectionsLeg,
    DirectionsResult,
    route_legs,
)

# Two known SF coords ~1 km apart (Mission Dolores -> 16th St BART)
_A = (37.7596, -122.4269)
_B = (37.7651, -122.4194)


def test_models_construct():
    leg = DirectionsLeg(duration_s=300, distance_m=420.0)
    result = DirectionsResult(legs=[leg], total_duration_s=300, mode="walk", source="google")
    assert result.legs[0].duration_s == 300
    assert result.total_duration_s == 300
    assert result.source == "google"
    assert DEFAULT_MODE == "walk"


class TestNoApiKeyFallback:
    """conftest does not set GOOGLE_DIRECTIONS_API_KEY -> '' -> fallback,
    and no HTTP is attempted."""

    async def test_missing_key_uses_fallback(self):
        result = await route_legs([_A, _B], mode="walk")
        assert result.source == "haversine_fallback"
        assert result.mode == "walk"
        assert len(result.legs) == 1

    async def test_fallback_durations_match_haversine(self):
        result = await route_legs([_A, _B], mode="walk")
        expected_s = round(haversine_m(_A, _B) / WALKING_SPEED_M_PER_MIN * 60)
        assert result.legs[0].duration_s == expected_s
        assert result.total_duration_s == expected_s
        assert math.isclose(result.legs[0].distance_m, haversine_m(_A, _B), rel_tol=1e-9)

    async def test_fallback_handles_three_stops(self):
        result = await route_legs([_A, _B, _A], mode="walk")
        assert result.source == "haversine_fallback"
        assert len(result.legs) == 2  # N-1 legs for N stops

    async def test_single_stop_returns_empty_legs(self):
        """The <2-stops early return is a distinct path: empty legs, zero
        total, fallback source — not a haversine computation."""
        result = await route_legs([_A], mode="walk")
        assert result.legs == []
        assert result.total_duration_s == 0
        assert result.source == "haversine_fallback"
        assert result.mode == "walk"


async def test_unknown_mode_raises_before_network():
    with pytest.raises(ValueError, match="unknown mode"):
        await route_legs([_A, _B], mode="teleport")


def _set_key(monkeypatch) -> None:
    """Set a non-empty key so route_legs takes the network path."""
    monkeypatch.setenv("GOOGLE_DIRECTIONS_API_KEY", "test-directions-key")
    get_settings.cache_clear()


def _ok_response(legs: list[dict]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"routes": [{"legs": legs}]},
        request=httpx.Request("POST", "https://x"),
    )


class TestGoogleRequestAndParse:
    async def test_route_legs_walk_parses_legs(self, monkeypatch):
        _set_key(monkeypatch)
        post = AsyncMock(return_value=_ok_response([{"duration": "780s", "distanceMeters": 1040}]))
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        result = await route_legs([_A, _B], mode="walk")

        assert result.source == "google"
        assert result.mode == "walk"
        assert result.legs == [DirectionsLeg(duration_s=780, distance_m=1040.0)]
        assert result.total_duration_s == 780
        headers = post.call_args.kwargs["headers"]
        assert headers["X-Goog-FieldMask"] == "routes.legs.duration,routes.legs.distanceMeters"
        assert headers["X-Goog-Api-Key"] == "test-directions-key"

    async def test_route_legs_transit_maps_travelmode(self, monkeypatch):
        _set_key(monkeypatch)
        post = AsyncMock(return_value=_ok_response([{"duration": "600s", "distanceMeters": 900}]))
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        await route_legs([_A, _B], mode="transit")

        # 2 stops => single point-to-point request even for transit.
        body = post.call_args.kwargs["json"]
        assert body["travelMode"] == "TRANSIT"

    async def test_route_legs_drive_maps_travelmode(self, monkeypatch):
        _set_key(monkeypatch)
        post = AsyncMock(return_value=_ok_response([{"duration": "300s", "distanceMeters": 2000}]))
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        await route_legs([_A, _B], mode="drive")

        assert post.call_args.kwargs["json"]["travelMode"] == "DRIVE"

    async def test_walk_three_stops_single_request_with_intermediates(self, monkeypatch):
        _set_key(monkeypatch)
        post = AsyncMock(
            return_value=_ok_response(
                [
                    {"duration": "400s", "distanceMeters": 500},
                    {"duration": "500s", "distanceMeters": 600},
                ]
            )
        )
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        result = await route_legs([_A, _B, _A], mode="walk")

        assert post.call_count == 1  # one multi-leg request
        assert "intermediates" in post.call_args.kwargs["json"]
        assert len(result.legs) == 2
        assert result.total_duration_s == 900

    async def test_transit_with_intermediates_routes_per_leg(self, monkeypatch):
        """Routes API TRANSIT/DRIVE + intermediates is unreliable. For those
        modes with intermediates, route per-leg point-to-point and stitch."""
        _set_key(monkeypatch)
        post = AsyncMock(
            side_effect=[
                _ok_response([{"duration": "400s", "distanceMeters": 500}]),
                _ok_response([{"duration": "500s", "distanceMeters": 600}]),
            ]
        )
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        result = await route_legs([_A, _B, _A], mode="transit")

        assert post.call_count == 2  # N-1 point-to-point requests
        assert len(result.legs) == 2
        assert result.total_duration_s == 900


class TestErrorHandling:
    async def test_timeout_falls_back(self, monkeypatch):
        _set_key(monkeypatch)
        monkeypatch.setattr(
            httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.TimeoutException("slow"))
        )
        result = await route_legs([_A, _B], mode="walk")
        assert result.source == "haversine_fallback"

    async def test_non_200_falls_back(self, monkeypatch):
        _set_key(monkeypatch)
        monkeypatch.setattr(
            httpx.AsyncClient,
            "post",
            AsyncMock(
                return_value=httpx.Response(
                    500, text="err", request=httpx.Request("POST", "https://x")
                )
            ),
        )
        result = await route_legs([_A, _B], mode="walk")
        assert result.source == "haversine_fallback"

    async def test_malformed_body_falls_back(self, monkeypatch):
        _set_key(monkeypatch)
        monkeypatch.setattr(
            httpx.AsyncClient,
            "post",
            AsyncMock(
                return_value=httpx.Response(
                    200,
                    json={"no_routes": True},
                    request=httpx.Request("POST", "https://x"),
                )
            ),
        )
        result = await route_legs([_A, _B], mode="walk")
        assert result.source == "haversine_fallback"

    async def test_empty_routes_list_falls_back(self, monkeypatch):
        """Routes API returns {"routes": []} (HTTP 200) for an unroutable
        pair — must degrade to haversine, NOT raise IndexError."""
        _set_key(monkeypatch)
        monkeypatch.setattr(
            httpx.AsyncClient,
            "post",
            AsyncMock(
                return_value=httpx.Response(
                    200,
                    json={"routes": []},
                    request=httpx.Request("POST", "https://x"),
                )
            ),
        )
        result = await route_legs([_A, _B], mode="walk")
        assert result.source == "haversine_fallback"
