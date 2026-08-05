"""Booking URL construction: provider detection and the three-tier fallback
(recognized provider -> venue website -> Google Maps). This is where the real
edge cases live — query-param merging has to survive existing query strings,
fragments, duplicate keys, and venue names with `&`, unicode, apostrophes,
and `+` in them.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.pipeline.retrieve import PlaceDetails
from app.services.booking import (
    BookingProposal,
    detect_provider,
    propose_booking,
)

_PLACE_ID = "ChIJtest_p1_aaaaaaaa"


def _fake_details(
    website_uri: str | None,
    maps_uri: str | None = "https://maps.google.com/?cid=1",
    name: str = "Foo",
) -> PlaceDetails:
    return PlaceDetails(
        place_id=_PLACE_ID,
        name=name,
        source="google_places",
        similarity=0.0,
        website_uri=website_uri,
        maps_uri=maps_uri,
    )


def _propose(monkeypatch, details: PlaceDetails, party_size: int = 2) -> BookingProposal:
    monkeypatch.setattr("app.services.booking.get_details", lambda place_id: details)
    return propose_booking(_PLACE_ID, datetime(2026, 4, 26, 19, 30), party_size=party_size)


# ─── Smoke: models construct ────────────────────────────────────────────────


def test_booking_proposal_constructs_with_required_fields_only():
    """The proposal model accepts the minimum surface — provider, place_id,
    booking_url. Optional fields default cleanly so callers never have to
    pass automation_available or notes to build a valid object."""
    p = BookingProposal(place_id="x", provider="resy", booking_url="https://resy.com/x")
    assert p.automation_available is False
    assert p.notes is None


def test_booking_proposal_rejects_unknown_provider():
    """The BookingProvider literal is the contract with the frontend label
    table. A typo here would surface as a 'no label rendered' bug in the UI."""
    with pytest.raises(ValueError):
        BookingProposal(place_id="x", provider="resyy", booking_url="https://x")  # type: ignore[arg-type]


# ─── Provider detection ─────────────────────────────────────────────────────


class TestDetectProvider:
    @pytest.mark.parametrize(
        "uri,expected",
        [
            ("https://resy.com/cities/sf/foo", "resy"),
            ("https://www.resy.com/cities/sf/foo", "resy"),
            ("https://www.exploretock.com/bar", "tock"),
            ("https://tock.com/bar", "tock"),
            ("https://www.opentable.com/baz", "opentable"),
            ("https://example.com", "unknown"),
            (None, "unknown"),
            ("", "unknown"),
        ],
    )
    def test_detect_provider(self, uri, expected):
        assert detect_provider(uri) == expected


# ─── Per-provider URL construction ──────────────────────────────────────────


class TestProviderUrls:
    def test_resy_url_includes_date_and_seats(self, monkeypatch):
        b = _propose(
            monkeypatch, _fake_details("https://resy.com/cities/sf/foo"), party_size=4
        )
        assert b.provider == "resy"
        assert "date=2026-04-26" in b.booking_url
        assert "seats=4" in b.booking_url
        assert b.booking_url.startswith("https://resy.com/cities/sf/foo?")

    def test_tock_url_includes_date_size_time(self, monkeypatch):
        b = _propose(monkeypatch, _fake_details("https://www.exploretock.com/bar"))
        assert b.provider == "tock"
        # urlencode percent-encodes the colon in 19:30
        assert "time=19%3A30" in b.booking_url
        assert "size=2" in b.booking_url
        assert "date=2026-04-26" in b.booking_url

    def test_opentable_url_includes_covers_and_datetime(self, monkeypatch):
        b = _propose(monkeypatch, _fake_details("https://www.opentable.com/baz"), party_size=3)
        assert b.provider == "opentable"
        assert "covers=3" in b.booking_url
        # T+colon both percent-encoded by urlencode
        assert "dateTime=2026-04-26T19%3A30" in b.booking_url


# ─── Query-string merge edge cases ──────────────────────────────────────────


class TestQueryMerge:
    def test_appends_with_ampersand_when_url_already_has_query(self, monkeypatch):
        b = _propose(monkeypatch, _fake_details("https://resy.com/cities/sf/foo?ref=share"))
        # Existing ?ref=share preserved, our params appended with &
        assert "?ref=share&" in b.booking_url
        assert b.booking_url.count("?") == 1

    def test_preserves_fragment_when_appending_query(self, monkeypatch):
        """A URL fragment (#section) must come AFTER the query string, not
        before it — otherwise the params end up after the fragment and the
        server never sees them. Hand-rolled `?` concatenation got this wrong."""
        b = _propose(monkeypatch, _fake_details("https://resy.com/cities/sf/foo#book"))
        assert b.booking_url.endswith("#book")
        assert "date=2026-04-26" in b.booking_url
        assert "seats=2" in b.booking_url
        # The ? must come BEFORE the # in a valid URL.
        assert b.booking_url.index("?") < b.booking_url.index("#")

    def test_overwrites_existing_param_with_same_key(self, monkeypatch):
        """If the venue's website already has `?date=lunch`, our
        `date=2026-...` must replace it — most providers honor the FIRST
        value of a duplicate key and would silently ignore our deep-link
        params otherwise."""
        b = _propose(monkeypatch, _fake_details("https://resy.com/cities/sf/foo?date=lunch"))
        assert "date=2026-04-26" in b.booking_url
        assert "date=lunch" not in b.booking_url
        # Single `date=` token, not two.
        assert b.booking_url.count("date=") == 1

    def test_handles_trailing_question_mark_cleanly(self, monkeypatch):
        """`https://x?` with no params should produce
        `https://x?date=...&seats=...`, not `https://x?&date=...` (leading
        `&` after `?` is malformed)."""
        b = _propose(monkeypatch, _fake_details("https://resy.com/cities/sf/foo?"))
        assert "?&" not in b.booking_url
        assert "date=2026-04-26" in b.booking_url


# ─── Fallback tiers ──────────────────────────────────────────────────────────


class TestFallbackTiers:
    def test_unknown_provider_with_website_returns_website_unchanged(self, monkeypatch):
        """A venue whose website isn't Resy/Tock/OpenTable still has a
        website that is much more useful than a map pin — it likely hosts a
        reservations page. The website URL is returned as-is (no booking
        params to inject) under the 'unknown' provider label."""
        b = _propose(
            monkeypatch,
            _fake_details(
                website_uri="https://random.cafe",
                maps_uri="https://maps.google.com/?cid=42",
            ),
        )
        assert b.provider == "unknown"
        assert b.booking_url == "https://random.cafe"
        # Notes must steer the user toward finding the reservations page.
        assert b.notes is not None and "website" in b.notes.lower()

    def test_no_provider_no_website_falls_back_to_maps_uri(self, monkeypatch):
        """Without a website, the row's maps_uri is the next best deep-link."""
        b = _propose(
            monkeypatch,
            _fake_details(website_uri=None, maps_uri="https://maps.google.com/?cid=42"),
        )
        assert b.provider == "google_maps"
        assert b.booking_url == "https://maps.google.com/?cid=42"

    def test_no_website_no_maps_uri_falls_back_to_maps_search(self, monkeypatch):
        b = _propose(
            monkeypatch, _fake_details(website_uri=None, maps_uri=None, name="Tony's")
        )
        assert b.provider == "google_maps"
        assert "google.com/maps/search" in b.booking_url
        # urlencode escapes the apostrophe to %27.
        assert "Tony%27s" in b.booking_url

    def test_maps_search_encodes_ampersand_in_venue_name(self, monkeypatch):
        """Raw f-string interpolation of `&` would terminate the query
        string and break the URL. urlencode must escape it to %26."""
        b = _propose(
            monkeypatch,
            _fake_details(
                website_uri=None, maps_uri=None, name="Tartine Manufactory & Bakery"
            ),
        )
        assert b.provider == "google_maps"
        # The literal `&` must NOT appear inside the query token; only `&`
        # joining api=1 and query=... is allowed.
        assert "Bakery" in b.booking_url
        assert b.booking_url.count("&") == 1
        assert "%26" in b.booking_url

    def test_maps_search_encodes_unicode_in_venue_name(self, monkeypatch):
        """Non-ASCII characters must be percent-encoded; raw interpolation
        produces URLs that some clients reject and others mojibake."""
        b = _propose(
            monkeypatch, _fake_details(website_uri=None, maps_uri=None, name="Café Joséphine")
        )
        assert b.provider == "google_maps"
        assert "Caf" in b.booking_url
        assert "Joséphine" not in b.booking_url
        assert "%C3%A9" in b.booking_url  # 'é' encoded

    def test_maps_search_encodes_plus_in_venue_name(self, monkeypatch):
        """A literal '+' in a name (e.g. 'M.Y. China + Hakkasan') means space
        after URL-decoding; encoding must escape it to %2B."""
        b = _propose(
            monkeypatch, _fake_details(website_uri=None, maps_uri=None, name="Mr.+Mrs Bun")
        )
        assert b.provider == "google_maps"
        # '+' inside the venue name escaped as %2B; raw '+' would be misread as space.
        assert "%2B" in b.booking_url

    def test_empty_website_string_treated_as_no_website(self, monkeypatch):
        """An empty website_uri (PostgreSQL NOT NULL with default '') is just
        as useless as None. Don't return an empty URL as a 'website' fallback."""
        b = _propose(
            monkeypatch,
            _fake_details(website_uri="", maps_uri="https://maps.google.com/?cid=99"),
        )
        assert b.provider == "google_maps"
        assert b.booking_url == "https://maps.google.com/?cid=99"


# ─── Error paths and notes ──────────────────────────────────────────────────


def test_unknown_place_id_raises(monkeypatch):
    monkeypatch.setattr("app.services.booking.get_details", lambda place_id: None)
    with pytest.raises(ValueError, match="unknown place_id"):
        propose_booking("nope", datetime(2026, 4, 26, 19, 30), party_size=2)


def test_notes_match_provider(monkeypatch):
    b = _propose(monkeypatch, _fake_details("https://resy.com/cities/sf/foo"))
    assert b.notes is not None
    assert "Resy" in b.notes
