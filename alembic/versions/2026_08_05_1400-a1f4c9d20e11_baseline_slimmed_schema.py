"""baseline slimmed schema

The single baseline migration for v2. It creates, from nothing, exactly the
schema v2 uses:

  tables     places_raw, place_embeddings, user_query_log
  view       place_documents
  functions  neighborhood_of(jsonb), place_is_open(jsonb, timestamptz),
             price_level_rank(text)

Consolidated from v1's `scripts/db/init.sql` plus migrations b932216bf431,
5187c6b09b25, 4c4789a14f8f, c428add573d7 and d1be72aea7d4. v2's
`place_embeddings` is v1's `place_embeddings_v2` under its proper name; v1's
older `place_embeddings` table and its `place_documents` view are gone, along
with `city_chunks`, `place_query_hits`, `places_ingest_query_checkpoints`,
`places_ingest_query_proposals` and `place_relations`.

Two ways to arrive at this schema:

  fresh database        `alembic upgrade head` runs this migration.
  restored Oracle box   the tables already exist under v1 names. Run
                        `scripts/one_time_db_cleanup.sql` once to rename and
                        drop, then `alembic stamp head`. Do NOT run
                        `upgrade head` there — the IF NOT EXISTS guards would
                        make it a no-op, but stamping is the honest record.

Revision ID: a1f4c9d20e11
Revises:
Create Date: 2026-08-05 14:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a1f4c9d20e11"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_EXTENSIONS = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
"""


_PLACES_RAW = """
CREATE TABLE IF NOT EXISTS places_raw (
    place_id              TEXT PRIMARY KEY,
    name                  TEXT,
    primary_type          TEXT,
    formatted_address     TEXT,
    latitude              DOUBLE PRECISION,
    longitude             DOUBLE PRECISION,
    rating                DOUBLE PRECISION,
    user_rating_count     INTEGER,
    price_level           TEXT,
    website_uri           TEXT,
    business_status       TEXT,
    maps_uri              TEXT,
    types                 TEXT[] DEFAULT '{}',
    editorial_summary     TEXT,
    regular_opening_hours JSONB DEFAULT '{}',
    source_query          TEXT,
    source_city           TEXT DEFAULT 'San Francisco',
    source_json           JSONB NOT NULL,
    source_updated_at     TIMESTAMPTZ DEFAULT NOW(),
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    updated_at            TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_places_raw_name ON places_raw(name);
CREATE INDEX IF NOT EXISTS idx_places_raw_types ON places_raw USING gin(types);
CREATE INDEX IF NOT EXISTS idx_places_raw_source_updated_at ON places_raw(source_updated_at);
"""


# vector(1536) matches text-embedding-3-small's output dimension. Changing the
# embedding model to a different dimension is a migration, not a config edit.
_PLACE_EMBEDDINGS = """
CREATE TABLE IF NOT EXISTS place_embeddings (
    place_id              TEXT PRIMARY KEY REFERENCES places_raw(place_id) ON DELETE CASCADE,
    embedding             vector(1536) NOT NULL,
    embedding_model       TEXT NOT NULL,
    embedding_text        TEXT NOT NULL,
    embedded_at           TIMESTAMPTZ DEFAULT NOW(),
    source_updated_at     TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_place_embeddings_vector
    ON place_embeddings
    USING hnsw (embedding vector_cosine_ops);

COMMENT ON TABLE place_embeddings IS
  'Cleaned embeddings: no URLs, no structured facts, with neighborhood and landmark names. v1 called this place_embeddings_v2.';
"""


_USER_QUERY_LOG = """
CREATE TABLE IF NOT EXISTS user_query_log (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    message                 TEXT NOT NULL,
    requested_primary_types TEXT[],
    num_stops               INTEGER,
    rag_label               TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id              TEXT
);

CREATE INDEX IF NOT EXISTS idx_user_query_log_created_at ON user_query_log(created_at);

COMMENT ON TABLE user_query_log IS
  'Raw /chat query text, stored verbatim. v1 declared this table but never wrote to it (0 rows at migration time).';
"""


_NEIGHBORHOOD_OF_FN = """
CREATE OR REPLACE FUNCTION neighborhood_of(source_json JSONB)
RETURNS TEXT AS $$
DECLARE component JSONB;
BEGIN
  IF source_json IS NULL THEN RETURN ''; END IF;
  FOR component IN
    SELECT * FROM jsonb_array_elements(source_json->'addressComponents')
  LOOP
    IF (component->'types') ? 'neighborhood' THEN
      RETURN COALESCE(component->>'longText', component->>'shortText', '');
    END IF;
  END LOOP;
  RETURN '';
END;
$$ LANGUAGE plpgsql IMMUTABLE;
"""


_PLACE_IS_OPEN_FN = """
CREATE OR REPLACE FUNCTION place_is_open(hours JSONB, at_ts TIMESTAMPTZ)
RETURNS BOOLEAN AS $$
DECLARE
  -- The server's session timezone is UTC, so without AT TIME ZONE a
  -- Friday-22:00-SF call resolves to Saturday 05:00 UTC and the day-of-week
  -- comes back wrong. The app is SF-only (places_raw.source_city =
  -- 'San Francisco'); expanding beyond SF means adding a `tz TEXT` argument.
  local_ts       TIMESTAMP := at_ts AT TIME ZONE 'America/Los_Angeles';
  dow            INT := EXTRACT(DOW FROM local_ts);
  hh             INT := EXTRACT(HOUR FROM local_ts);
  mm             INT := EXTRACT(MINUTE FROM local_ts);
  minutes_of_day INT := hh * 60 + mm;
  period         JSONB;
  open_dow       INT;
  close_dow      INT;
  open_minutes   INT;
  close_minutes  INT;
BEGIN
  -- No hours data means "we don't know", and excluding a place for missing
  -- data would quietly delete most bars from the candidate set.
  IF hours IS NULL OR hours = '{}'::jsonb THEN
    RETURN TRUE;
  END IF;
  FOR period IN SELECT * FROM jsonb_array_elements(hours->'periods') LOOP
    open_dow      := (period->'open'->>'day')::int;
    close_dow     := COALESCE((period->'close'->>'day')::int, open_dow);
    open_minutes  := (period->'open'->>'hour')::int * 60
                   + COALESCE((period->'open'->>'minute')::int, 0);
    close_minutes := (period->'close'->>'hour')::int * 60
                   + COALESCE((period->'close'->>'minute')::int, 0);

    IF open_dow = close_dow AND open_dow = dow THEN
      IF minutes_of_day BETWEEN open_minutes AND close_minutes THEN
        RETURN TRUE;
      END IF;
    -- Overnight period (closes the next day), or a bar would be excluded at
    -- 01:00 on a Saturday it is very much open for.
    ELSIF open_dow <> close_dow THEN
      IF dow = open_dow  AND minutes_of_day >= open_minutes  THEN
        RETURN TRUE;
      END IF;
      IF dow = close_dow AND minutes_of_day <= close_minutes THEN
        RETURN TRUE;
      END IF;
    END IF;
  END LOOP;
  RETURN FALSE;
END;
$$ LANGUAGE plpgsql IMMUTABLE;
"""


# places_raw.price_level holds Google Places v1 enum strings, whose lexical
# order is not price order ('PRICE_LEVEL_EXPENSIVE' < 'PRICE_LEVEL_MODERATE').
# This maps them to Google's documented 0..4 integers so price_level_max can
# do an integer comparison.
_PRICE_LEVEL_RANK_FN = """
CREATE OR REPLACE FUNCTION price_level_rank(price_level TEXT)
RETURNS INT AS $$
BEGIN
  RETURN CASE price_level
    WHEN 'PRICE_LEVEL_FREE'           THEN 0
    WHEN 'PRICE_LEVEL_INEXPENSIVE'    THEN 1
    WHEN 'PRICE_LEVEL_MODERATE'       THEN 2
    WHEN 'PRICE_LEVEL_EXPENSIVE'      THEN 3
    WHEN 'PRICE_LEVEL_VERY_EXPENSIVE' THEN 4
    ELSE NULL
  END;
END;
$$ LANGUAGE plpgsql IMMUTABLE;
"""


# The unified retrieval surface: places_raw joined to its embedding, with the
# boolean amenity flags lifted out of source_json so filters can index and
# compare them instead of digging through JSON at query time.
_PLACE_DOCUMENTS_VIEW = """
CREATE OR REPLACE VIEW place_documents AS
SELECT
    p.place_id,
    p.name,
    p.primary_type,
    p.types,
    p.formatted_address,
    neighborhood_of(p.source_json) AS neighborhood,
    p.latitude,
    p.longitude,
    p.rating,
    p.user_rating_count,
    p.price_level,
    p.business_status,
    p.website_uri,
    p.maps_uri,
    p.editorial_summary,
    p.regular_opening_hours,
    p.source_city,
    COALESCE((p.source_json->>'servesCocktails')::boolean,       FALSE) AS serves_cocktails,
    COALESCE((p.source_json->>'servesBeer')::boolean,            FALSE) AS serves_beer,
    COALESCE((p.source_json->>'servesWine')::boolean,            FALSE) AS serves_wine,
    COALESCE((p.source_json->>'servesCoffee')::boolean,          FALSE) AS serves_coffee,
    COALESCE((p.source_json->>'servesBreakfast')::boolean,       FALSE) AS serves_breakfast,
    COALESCE((p.source_json->>'servesBrunch')::boolean,          FALSE) AS serves_brunch,
    COALESCE((p.source_json->>'servesLunch')::boolean,           FALSE) AS serves_lunch,
    COALESCE((p.source_json->>'servesDinner')::boolean,          FALSE) AS serves_dinner,
    COALESCE((p.source_json->>'servesVegetarianFood')::boolean,  FALSE) AS serves_vegetarian,
    COALESCE((p.source_json->>'outdoorSeating')::boolean,        FALSE) AS outdoor_seating,
    COALESCE((p.source_json->>'reservable')::boolean,            FALSE) AS reservable,
    COALESCE((p.source_json->>'allowsDogs')::boolean,            FALSE) AS allows_dogs,
    COALESCE((p.source_json->>'liveMusic')::boolean,             FALSE) AS live_music,
    COALESCE((p.source_json->>'goodForGroups')::boolean,         FALSE) AS good_for_groups,
    COALESCE((p.source_json->>'goodForChildren')::boolean,       FALSE) AS good_for_children,
    COALESCE((p.source_json->>'goodForWatchingSports')::boolean, FALSE) AS good_for_sports,
    COALESCE(p.source_json->'parkingOptions', '{}'::jsonb)              AS parking_options,
    'google_places'::text AS source,
    e.embedding,
    e.embedding_model,
    e.embedding_text,
    e.source_updated_at AS embedded_source_updated_at
FROM places_raw p
JOIN place_embeddings e ON e.place_id = p.place_id;
"""


def upgrade() -> None:
    op.execute(_EXTENSIONS)
    op.execute(_PLACES_RAW)
    op.execute(_PLACE_EMBEDDINGS)
    op.execute(_USER_QUERY_LOG)
    # Functions before the view: place_documents calls neighborhood_of().
    op.execute(_NEIGHBORHOOD_OF_FN)
    op.execute(_PLACE_IS_OPEN_FN)
    op.execute(_PRICE_LEVEL_RANK_FN)
    op.execute(_PLACE_DOCUMENTS_VIEW)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS place_documents")
    op.execute("DROP FUNCTION IF EXISTS price_level_rank(TEXT)")
    op.execute("DROP FUNCTION IF EXISTS place_is_open(JSONB, TIMESTAMPTZ)")
    op.execute("DROP FUNCTION IF EXISTS neighborhood_of(JSONB)")
    op.execute("DROP TABLE IF EXISTS user_query_log")
    op.execute("DROP TABLE IF EXISTS place_embeddings")
    op.execute("DROP TABLE IF EXISTS places_raw")
