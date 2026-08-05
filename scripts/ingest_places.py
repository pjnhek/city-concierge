#!/usr/bin/env python3
"""
Ingest Google Places data scoped to San Francisco into Postgres.

This script pulls Places data (with paging), deduplicates by place_id, and
upserts rows into places_raw so you can query locally without repeated
Google API calls.

Ported from v1 `scripts/ingest_places_sf.py`. v2's schema drops
place_query_hits, places_ingest_query_checkpoints, and
places_ingest_query_proposals, so per-query checkpointing, per-hit evidence
recording, and coverage-agent query proposals are all gone with them — a run
interrupted partway through is no longer resumable at the query level; the
next run starts over from the first seed query (upsert_places stays
idempotent, so re-running only re-spends Google API calls, it does not
duplicate rows).

Usage:
    uv run python scripts/ingest_places.py

Required env vars:
    GOOGLE_PLACES_API_KEY      Google Places API key
    DATABASE_URL               Postgres connection URL (or POSTGRES_* parts —
                               see app.config.resolve_database_url)
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

import httpx
import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import Json

from app.config import get_settings, resolve_database_url

load_dotenv()

BASE_URL = "https://places.googleapis.com/v1/places:searchText"
GOOGLE_KEY = get_settings().google_places_api_key
DATABASE_URL = resolve_database_url(os.environ)
MAX_PAGES_PER_QUERY = 1
QUERY_LIMIT = 0  # 0 = no limit; set to sample a subset of seed queries.
MAX_API_CALLS = 2000
MIN_REQUEST_INTERVAL_SECONDS = 0.25
API_MAX_RETRIES = 4
API_BACKOFF_BASE_SECONDS = 1.0
API_BACKOFF_MAX_SECONDS = 20.0
FIELD_MODE = "all"

LEAN_FIELDS = [
    # "Lean" is optimized for lower cost and semantic usefulness.
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.rating",
    "places.userRatingCount",
    "places.priceLevel",
    "places.types",
    "places.location",
    "places.editorialSummary",
]
ENRICHED_EXTRA_FIELDS = [
    "places.primaryTypeDisplayName",
    "places.websiteUri",
    "places.businessStatus",
    "places.googleMapsUri",
    "places.regularOpeningHours",
]
ALL_PLACE_FIELDS = [
    "places.accessibilityOptions",
    "places.addressComponents",
    "places.addressDescriptor",
    "places.adrFormatAddress",
    "places.allowsDogs",
    "places.attributions",
    "places.businessStatus",
    "places.containingPlaces",
    "places.curbsidePickup",
    "places.currentOpeningHours",
    "places.currentSecondaryOpeningHours",
    "places.delivery",
    "places.dineIn",
    "places.displayName",
    "places.editorialSummary",
    "places.evChargeAmenitySummary",
    "places.evChargeOptions",
    "places.formattedAddress",
    "places.fuelOptions",
    "places.generativeSummary",
    "places.goodForChildren",
    "places.goodForGroups",
    "places.goodForWatchingSports",
    "places.googleMapsLinks",
    "places.googleMapsUri",
    "places.iconBackgroundColor",
    "places.iconMaskBaseUri",
    "places.id",
    "places.internationalPhoneNumber",
    "places.liveMusic",
    "places.location",
    "places.menuForChildren",
    "places.name",
    "places.nationalPhoneNumber",
    "places.neighborhoodSummary",
    "places.openingDate",
    "places.outdoorSeating",
    "places.parkingOptions",
    "places.paymentOptions",
    "places.photos",
    "places.plusCode",
    "places.postalAddress",
    "places.priceLevel",
    "places.priceRange",
    "places.primaryType",
    "places.primaryTypeDisplayName",
    "places.pureServiceAreaBusiness",
    "places.rating",
    "places.regularOpeningHours",
    "places.regularSecondaryOpeningHours",
    "places.reservable",
    "places.restroom",
    "places.reviewSummary",
    "places.servesBeer",
    "places.servesBreakfast",
    "places.servesBrunch",
    "places.servesCocktails",
    "places.servesCoffee",
    "places.servesDessert",
    "places.servesDinner",
    "places.servesLunch",
    "places.servesVegetarianFood",
    "places.servesWine",
    "places.shortFormattedAddress",
    "places.subDestinations",
    "places.takeout",
    "places.timeZone",
    "places.types",
    "places.userRatingCount",
    "places.utcOffsetMinutes",
    "places.viewport",
    "places.websiteUri",
]


def build_field_mask() -> str:
    if FIELD_MODE == "all":
        return ",".join(ALL_PLACE_FIELDS)
    if FIELD_MODE == "enriched":
        return ",".join(LEAN_FIELDS + ENRICHED_EXTRA_FIELDS)
    if FIELD_MODE != "lean":
        print(f"Unknown PLACES_FIELD_MODE={FIELD_MODE}; falling back to lean mode.")
    return ",".join(LEAN_FIELDS)


FIELDS = build_field_mask()

SF_CENTER = {"latitude": 37.7749, "longitude": -122.4194}
SF_RADIUS_METERS = 10_000.0

NEIGHBORHOODS = [
    "Mission District",
    "SOMA",
    "North Beach",
    "Chinatown",
    "Financial District",
    "Nob Hill",
    "Russian Hill",
    "Marina District",
    "Cow Hollow",
    "Pacific Heights",
    "Hayes Valley",
    "Castro",
    "Noe Valley",
    "Bernal Heights",
    "Potrero Hill",
    "Dogpatch",
    "Inner Sunset",
    "Outer Sunset",
    "Inner Richmond",
    "Outer Richmond",
    "Presidio Heights",
    "Haight-Ashbury",
    "Western Addition",
    "Japantown",
    "Tenderloin",
    "Union Square",
    "Civic Center",
    "Bayview",
    "Visitacion Valley",
    "Excelsior",
]

CUISINES = [
    "italian",
    "french",
    "spanish",
    "portuguese",
    "greek",
    "turkish",
    "lebanese",
    "persian",
    "moroccan",
    "ethiopian",
    "indian",
    "pakistani",
    "nepalese",
    "thai",
    "vietnamese",
    "chinese",
    "japanese",
    "korean",
    "filipino",
    "indonesian",
    "malaysian",
    "taiwanese",
    "mexican",
    "salvadoran",
    "guatemalan",
    "peruvian",
    "brazilian",
    "argentinian",
    "american",
    "californian",
    "seafood",
    "steakhouse",
    "vegan",
    "vegetarian",
    "gluten free",
    "halal",
    "kosher",
    "ramen",
    "sushi",
    "pizza",
    "burger",
    "bbq",
    "dimsum",
    "taco",
    "mediterranean",
]

EATERY_TYPES = [
    "restaurants",
    "fine dining restaurants",
    "casual restaurants",
    "family restaurants",
    "cafes",
    "coffee shops",
    "espresso bars",
    "tea houses",
    "bakeries",
    "pastry shops",
    "dessert shops",
    "ice cream shops",
    "donut shops",
    "breakfast restaurants",
    "brunch spots",
    "lunch spots",
    "dinner restaurants",
    "late night food",
    "food trucks",
    "sandwich shops",
    "delis",
    "pizzerias",
    "noodle shops",
    "ramen shops",
    "sushi bars",
    "taquerias",
    "poke shops",
    "salad shops",
    "juice bars",
    "vegetarian restaurants",
    "vegan restaurants",
]

BAR_TYPES = [
    "bars",
    "wine bars",
    "cocktail bars",
    "speakeasy bars",
    "sports bars",
    "dive bars",
    "rooftop bars",
    "hotel bars",
    "craft beer bars",
    "breweries",
    "taprooms",
    "gastropubs",
    "pubs",
    "lounges",
    "live music bars",
    "karaoke bars",
]

ATTRACTION_TYPES = [
    "tourist attractions",
    "things to do",
    "museums",
    "art museums",
    "science museums",
    "history museums",
    "art galleries",
    "public parks",
    "botanical gardens",
    "viewpoints",
    "landmarks",
    "historic sites",
    "neighborhood walking tours",
    "shopping districts",
    "waterfront attractions",
    "live music venues",
    "theaters",
    "comedy clubs",
    "bookstores",
    "movie theaters",
]


def build_seed_queries() -> list[str]:
    queries: list[str] = []

    # City-wide category coverage.
    queries.extend([f"{kind} in San Francisco" for kind in EATERY_TYPES])
    queries.extend([f"{kind} in San Francisco" for kind in BAR_TYPES])
    queries.extend([f"{kind} in San Francisco" for kind in ATTRACTION_TYPES])
    queries.extend([f"{cuisine} restaurants in San Francisco" for cuisine in CUISINES])

    # Neighborhood-level coverage for food, bar, and attraction intent.
    for neighborhood in NEIGHBORHOODS:
        queries.extend([f"{kind} in {neighborhood} San Francisco" for kind in EATERY_TYPES])
        queries.extend([f"{kind} in {neighborhood} San Francisco" for kind in BAR_TYPES])
        queries.extend([f"{kind} in {neighborhood} San Francisco" for kind in ATTRACTION_TYPES])
        queries.extend(
            [f"{cuisine} restaurants in {neighborhood} San Francisco" for cuisine in CUISINES]
        )

    # Preserve order while removing accidental duplicates.
    deduped = list(dict.fromkeys(queries))
    if QUERY_LIMIT > 0:
        return deduped[:QUERY_LIMIT]
    return deduped


@dataclass
class PullStats:
    rows_seen: int = 0
    rows_upserted: int = 0
    api_calls: int = 0
    queries_processed: int = 0


def _sleep_for_rate_limit(last_request_at: float | None) -> None:
    if last_request_at is None:
        return

    elapsed = time.time() - last_request_at
    if elapsed < MIN_REQUEST_INTERVAL_SECONDS:
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS - elapsed)


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code < 600


def search_places(query: str, page_token: str | None = None) -> tuple[list[dict], str | None]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_KEY,
        "X-Goog-FieldMask": FIELDS,
    }

    body: dict = {
        "textQuery": query,
        "maxResultCount": 20,
        "locationBias": {
            "circle": {
                "center": SF_CENTER,
                "radius": SF_RADIUS_METERS,
            }
        },
    }

    if page_token:
        body["pageToken"] = page_token

    for attempt in range(1, API_MAX_RETRIES + 1):
        response = httpx.post(BASE_URL, json=body, headers=headers, timeout=30)
        if response.is_success:
            payload = response.json()
            return payload.get("places", []), payload.get("nextPageToken")

        if not _is_retryable_status(response.status_code) or attempt == API_MAX_RETRIES:
            print(f"Google Places API error response: {response.text}")
            response.raise_for_status()

        sleep_seconds = min(
            API_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), API_BACKOFF_MAX_SECONDS
        )
        print(
            f"Retrying query after HTTP {response.status_code} "
            f"(attempt {attempt}/{API_MAX_RETRIES}, sleep {sleep_seconds:.1f}s)"
        )
        time.sleep(sleep_seconds)

    raise RuntimeError("Unexpected API retry flow reached.")


def _place_row(place: dict, source_query: str) -> tuple:
    location = place.get("location") or {}
    display_name = place.get("displayName") or {}
    primary_type_display = place.get("primaryTypeDisplayName") or {}
    editorial_summary = place.get("editorialSummary") or {}

    return (
        place.get("id"),
        display_name.get("text"),
        primary_type_display.get("text"),
        place.get("formattedAddress"),
        location.get("latitude"),
        location.get("longitude"),
        place.get("rating"),
        place.get("userRatingCount"),
        place.get("priceLevel"),
        place.get("websiteUri"),
        place.get("businessStatus"),
        place.get("googleMapsUri"),
        place.get("types") or [],
        editorial_summary.get("text"),
        Json(place.get("regularOpeningHours") or {}),
        source_query,
        Json(place),
    )


def upsert_places(
    conn: psycopg2.extensions.connection, places: list[dict], source_query: str
) -> int:
    if not places:
        return 0

    sql = """
    INSERT INTO places_raw (
        place_id,
        name,
        primary_type,
        formatted_address,
        latitude,
        longitude,
        rating,
        user_rating_count,
        price_level,
        website_uri,
        business_status,
        maps_uri,
        types,
        editorial_summary,
        regular_opening_hours,
        source_query,
        source_json,
        source_updated_at,
        updated_at
    )
    VALUES (
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s,
        NOW(), NOW()
    )
    ON CONFLICT (place_id) DO UPDATE SET
        name = EXCLUDED.name,
        primary_type = EXCLUDED.primary_type,
        formatted_address = EXCLUDED.formatted_address,
        latitude = EXCLUDED.latitude,
        longitude = EXCLUDED.longitude,
        rating = EXCLUDED.rating,
        user_rating_count = EXCLUDED.user_rating_count,
        price_level = EXCLUDED.price_level,
        website_uri = EXCLUDED.website_uri,
        business_status = EXCLUDED.business_status,
        maps_uri = EXCLUDED.maps_uri,
        types = EXCLUDED.types,
        editorial_summary = EXCLUDED.editorial_summary,
        regular_opening_hours = EXCLUDED.regular_opening_hours,
        source_json = EXCLUDED.source_json,
        source_updated_at = NOW(),
        updated_at = NOW()
    WHERE
        places_raw.name IS DISTINCT FROM EXCLUDED.name OR
        places_raw.primary_type IS DISTINCT FROM EXCLUDED.primary_type OR
        places_raw.formatted_address IS DISTINCT FROM EXCLUDED.formatted_address OR
        places_raw.latitude IS DISTINCT FROM EXCLUDED.latitude OR
        places_raw.longitude IS DISTINCT FROM EXCLUDED.longitude OR
        places_raw.rating IS DISTINCT FROM EXCLUDED.rating OR
        places_raw.user_rating_count IS DISTINCT FROM EXCLUDED.user_rating_count OR
        places_raw.price_level IS DISTINCT FROM EXCLUDED.price_level OR
        places_raw.website_uri IS DISTINCT FROM EXCLUDED.website_uri OR
        places_raw.business_status IS DISTINCT FROM EXCLUDED.business_status OR
        places_raw.maps_uri IS DISTINCT FROM EXCLUDED.maps_uri OR
        places_raw.types IS DISTINCT FROM EXCLUDED.types OR
        places_raw.editorial_summary IS DISTINCT FROM EXCLUDED.editorial_summary OR
        places_raw.regular_opening_hours IS DISTINCT FROM EXCLUDED.regular_opening_hours OR
        places_raw.source_json IS DISTINCT FROM EXCLUDED.source_json
    """

    rows_changed = 0
    with conn.cursor() as cur:
        for place in places:
            cur.execute(sql, _place_row(place, source_query))
            rows_changed += cur.rowcount
    conn.commit()
    return rows_changed


def validate_runtime_config() -> None:
    if not GOOGLE_KEY:
        raise RuntimeError("Missing GOOGLE_PLACES_API_KEY in environment.")
    if not DATABASE_URL:
        raise RuntimeError("Missing DATABASE_URL in environment.")


def print_run_header(seed_queries: list[str]) -> None:
    print(f"Generated {len(seed_queries)} seed queries.")
    print(f"Field mode: {FIELD_MODE}; fields requested: {len(FIELDS.split(','))}")


def api_budget_exhausted(stats: PullStats) -> bool:
    return MAX_API_CALLS > 0 and stats.api_calls >= MAX_API_CALLS


def print_api_budget_exhausted() -> None:
    print("Reached PLACES_MAX_API_CALLS budget; stopping run early.")


def process_query_page(
    conn: psycopg2.extensions.connection,
    *,
    query: str,
    page_number: int,
    page_token: str | None,
    stats: PullStats,
    last_request_at: float | None,
) -> tuple[str | None, float | None]:
    _sleep_for_rate_limit(last_request_at)
    places, next_token = search_places(query=query, page_token=page_token)
    last_request_at = time.time()

    stats.api_calls += 1
    if not places:
        return None, last_request_at

    stats.rows_seen += len(places)
    stats.rows_upserted += upsert_places(conn, places, source_query=query)

    print(f"[{query}] page {page_number}: received {len(places)} places")
    return next_token, last_request_at


def process_single_query(
    conn: psycopg2.extensions.connection,
    *,
    query: str,
    stats: PullStats,
    last_request_at: float | None,
) -> float | None:
    stats.queries_processed += 1
    page_token: str | None = None

    for page_number in range(1, MAX_PAGES_PER_QUERY + 1):
        if api_budget_exhausted(stats):
            print_api_budget_exhausted()
            break

        next_token, last_request_at = process_query_page(
            conn,
            query=query,
            page_number=page_number,
            page_token=page_token,
            stats=stats,
            last_request_at=last_request_at,
        )
        if not next_token:
            break

        # Google page tokens may take a short delay before becoming valid.
        time.sleep(2)
        page_token = next_token

    return last_request_at


def process_seed_queries(
    conn: psycopg2.extensions.connection,
    seed_queries: list[str],
    stats: PullStats,
) -> None:
    last_request_at: float | None = None

    for query in seed_queries:
        if api_budget_exhausted(stats):
            print_api_budget_exhausted()
            break

        last_request_at = process_single_query(
            conn,
            query=query,
            stats=stats,
            last_request_at=last_request_at,
        )

        if api_budget_exhausted(stats):
            break


def count_unique_places(conn: psycopg2.extensions.connection) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM places_raw")
        return cur.fetchone()[0]


def print_ingest_summary(stats: PullStats, unique_total: int) -> None:
    print("\nIngestion complete")
    print(f"Queries processed: {stats.queries_processed}")
    print(f"API calls made: {stats.api_calls}")
    print(f"Rows seen this run: {stats.rows_seen}")
    print(f"Rows inserted/updated this run: {stats.rows_upserted}")
    print(f"Unique places currently stored: {unique_total}")


def run() -> None:
    validate_runtime_config()

    stats = PullStats()
    seed_queries = build_seed_queries()

    with psycopg2.connect(DATABASE_URL) as conn:
        print_run_header(seed_queries)
        process_seed_queries(conn, seed_queries, stats)
        unique_total = count_unique_places(conn)

    print_ingest_summary(stats, unique_total)


if __name__ == "__main__":
    run()
