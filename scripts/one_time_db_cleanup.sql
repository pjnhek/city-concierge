-- One-time cleanup: turn the restored v1 database into the v2 slimmed schema.
--
-- Run this ONCE, on the Oracle box, against the database restored in phase 02.
-- It is the counterpart to alembic migration a1f4c9d20e11: a fresh database
-- gets that schema from `alembic upgrade head`, and the restored database gets
-- it from this script followed by `alembic stamp head`. Both paths must end at
-- the same schema, including index and constraint names, or a later migration
-- that references one of those names will work on one box and fail on the other.
--
--   docker compose -f ~/stack/docker-compose.yml exec -T db \
--     psql -U cc -d city_concierge -v ON_ERROR_STOP=1 < one_time_db_cleanup.sql
--
-- Then, from the repo with DATABASE_URL pointing at the box:
--
--   make stamp-head        # alembic stamp head
--   uv run alembic current # expect a1f4c9d20e11 (head)
--
-- RUN AND VERIFIED 2026-08-05, against a local pgvector/pgvector:pg18 restore
-- of the same phase-01 dump the Oracle box will get. Every statement succeeded
-- and the schema it produces was diffed against a fresh `alembic upgrade head`
-- until the two matched. It has still never run on the Oracle box, because
-- phase 02 is blocked on A1 capacity. See PROGRESS.md.

BEGIN;

-- 1. Views first: v1's place_documents reads the old place_embeddings table,
--    so nothing below can be dropped or renamed while they exist.
DROP VIEW IF EXISTS place_documents_v2;
DROP VIEW IF EXISTS place_documents;

-- 2. Drop v1's original embeddings table. place_embeddings_v2 superseded it
--    (cleaned embedding text: no URLs, no structured facts, neighborhood and
--    landmark names included) and only v2 was ever queried in production.
DROP TABLE IF EXISTS place_embeddings;

-- 3. Promote place_embeddings_v2 to the name it should always have had.
--    ALTER TABLE ... RENAME leaves index and constraint names pointing at the
--    old name, so rename those too, to match what the baseline migration creates.
ALTER TABLE place_embeddings_v2 RENAME TO place_embeddings;
ALTER INDEX IF EXISTS idx_place_embeddings_v2_vector RENAME TO idx_place_embeddings_vector;
ALTER INDEX IF EXISTS place_embeddings_v2_pkey RENAME TO place_embeddings_pkey;
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_place_id_fkey TO place_embeddings_place_id_fkey;

-- Postgres 17+ records NOT NULL constraints in pg_constraint under a real
-- name, and RENAME TO does not follow them either. A fresh `alembic upgrade
-- head` gets the default `<table>_<column>_not_null` names; without these five
-- renames the restored box keeps `place_embeddings_v2_*_not_null` forever, so
-- the two paths diverge on exactly the constraint names this script's header
-- promises converge. Found by diffing the two schemas for the first time
-- (2026-08-05); see PROGRESS.md.
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_place_id_not_null
                   TO place_embeddings_place_id_not_null;
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_embedding_not_null
                   TO place_embeddings_embedding_not_null;
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_embedding_model_not_null
                   TO place_embeddings_embedding_model_not_null;
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_embedding_text_not_null
                   TO place_embeddings_embedding_text_not_null;
ALTER TABLE place_embeddings
    RENAME CONSTRAINT place_embeddings_v2_source_updated_at_not_null
                   TO place_embeddings_source_updated_at_not_null;

COMMENT ON TABLE place_embeddings IS
  'Cleaned embeddings: no URLs, no structured facts, with neighborhood and landmark names. v1 called this place_embeddings_v2.';

-- 4. Recreate the retrieval view against the renamed table. This body is
--    identical to _PLACE_DOCUMENTS_VIEW in migration a1f4c9d20e11; if you edit
--    one, edit both.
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

-- 5. Drop the tables v2 does not use.
--    place_relations was already excluded from the phase-02 restore
--    (--exclude-table, 810 MB / 2,021,552 rows); the IF EXISTS covers both cases.
--    The ingest checkpoint/proposal tables go with the simplified ingest script.
DROP TABLE IF EXISTS place_relations;
DROP TABLE IF EXISTS place_query_hits;
DROP TABLE IF EXISTS places_ingest_query_proposals;
DROP TABLE IF EXISTS places_ingest_query_checkpoints;
DROP TABLE IF EXISTS city_chunks;

-- 6. Forget v1's migration history. v2's baseline is a single revision with no
--    ancestor, so leaving v1's version rows would make `alembic current`
--    report a revision this repo has never heard of.
DROP TABLE IF EXISTS alembic_version;

COMMIT;

-- Sanity checks. Run after COMMIT; every one should hold.
--
--   \d place_embeddings                       -- expect idx_place_embeddings_vector
--   SELECT count(*) FROM places_raw;          -- expect 5855
--   SELECT count(*) FROM place_embeddings;    -- expect 5855
--   SELECT count(*) FROM place_documents;     -- expect 5855
--   SELECT count(*) FROM user_query_log;      -- expect 0 (never populated in v1)
--   SELECT price_level_rank('PRICE_LEVEL_MODERATE');            -- expect 2
--   SELECT place_is_open(regular_opening_hours, now()) FROM places_raw LIMIT 3;
--   SELECT neighborhood_of(source_json) FROM places_raw LIMIT 3;
--   SELECT p.name FROM place_embeddings e JOIN places_raw p USING (place_id)
--     ORDER BY e.embedding <=> (SELECT embedding FROM place_embeddings LIMIT 1) LIMIT 5;
--   SELECT to_regclass('city_chunks'), to_regclass('place_relations'),
--          to_regclass('place_query_hits');                      -- expect three NULLs
--
--   -- No v1 name may survive on the promoted table. This is the check that
--   -- caught the five NOT NULL constraints; it returns 0 rows when clean.
--   SELECT conname FROM pg_constraint
--    WHERE conrelid = 'place_embeddings'::regclass AND conname LIKE '%\_v2\_%';
--   SELECT indexname FROM pg_indexes
--    WHERE tablename = 'place_embeddings' AND indexname LIKE '%\_v2\_%';
--
-- KNOWN, BOUNDED DIVERGENCE (2026-08-05). This script does not recreate
-- neighborhood_of / place_is_open / price_level_rank, so the restored database
-- keeps v1's *inline comments* inside those function bodies while a fresh
-- `alembic upgrade head` gets the rewritten ones. The executable source is
-- identical -- deliberately not "fixed" by pasting 70 lines of PL/pgSQL into a
-- second file, which would create exactly the two-copies-drift problem this
-- header warns about. Re-verify with (expect matching md5s on both databases):
--
--   SELECT p.proname,
--          md5(regexp_replace(regexp_replace(p.prosrc,'--[^\n]*','','g'),'\s+',' ','g'))
--     FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
--    WHERE n.nspname = 'public'
--      AND p.proname IN ('place_is_open','neighborhood_of','price_level_rank')
--    ORDER BY 1;
