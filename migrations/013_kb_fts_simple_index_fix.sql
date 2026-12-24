-- Migration 013: Replace idx_kb_search_simple with an index the query can use
--
-- Migration 004 built idx_kb_search_simple with the regex '[.,/\:_-]', while
-- fts_search_postgres uses '[.,/\\:_-]'. PostgreSQL uses an expression index only
-- when the expressions are identical, so the 'simple' half of the search's OR had
-- no index and EVERY full-text or hybrid search scanned the whole table, running
-- to_tsvector on each row. The regexes are not equivalent either: in the old one
-- "\:" is just an escaped colon, so it does not split on backslashes. The index is
-- therefore rebuilt to match the query. Matching rows and their scores do not
-- change; which of several rows with EQUAL scores make a top-N cut can, because
-- the query has no tiebreaker and the rows are now read in a different order.
--
-- BEFORE RUNNING: do not start or restart lore, or anything else that initializes
-- this database, and do not run a second copy of this file, until it finishes.
-- Server startup runs ALTER TABLE on kb_entries, which can deadlock with the index
-- build and abort this migration. A server that is already running can stay up:
-- CONCURRENTLY does not block its reads or writes.
--
-- HOW TO APPLY: with psql, as the owner of knowledge.kb_entries or a superuser,
-- without -1/--single-transaction (CONCURRENTLY cannot run in a transaction):
--
--   psql "host=<pg host> port=<pg port> dbname=<lore db> user=<owner>" \
--        -X -v ON_ERROR_STOP=1 -f migrations/013_kb_fts_simple_index_fix.sql
--
-- or, on the database host itself:
--
--   sudo -u postgres psql -X -d <lore db> -v ON_ERROR_STOP=1 \
--        -f migrations/013_kb_fts_simple_index_fix.sql
--
-- CHECK that it exited 0 and that this returns t BEFORE deploying new server code:
--
--   SELECT indisvalid FROM pg_index
--   WHERE indexrelid = to_regclass('knowledge.idx_kb_search_simple_sep');
--
-- (Without the index, new code builds it at startup, blocking writes to kb_entries
-- meanwhile. If it is INVALID, startup only logs a warning and search stays slow.)
-- The running server benefits as soon as this finishes, without a restart.
--
-- IF IT FAILS OR IS INTERRUPTED: run it again. It removes the INVALID index an
-- interrupted build leaves behind, and drops the old index only once the new one
-- is valid. Running it again after success changes nothing.
--
-- AFTER A ROLLBACK: older server code recreates idx_kb_search_simple at startup,
-- blocking writes while it builds. New code never uses or drops it, so once the
-- new code is back, remove the duplicate:
--
--   DROP INDEX CONCURRENTLY IF EXISTS knowledge.idx_kb_search_simple;

-- Stop at the first error even when psql was started without ON_ERROR_STOP=1.
\set ON_ERROR_STOP on

-- IF NOT EXISTS below would skip an INVALID index, so remove it first.
SELECT EXISTS (
    SELECT 1 FROM pg_index
    WHERE indexrelid = to_regclass('knowledge.idx_kb_search_simple_sep')
      AND NOT indisvalid
) AS new_index_invalid \gset
\if :new_index_invalid
    \echo 'Dropping INVALID idx_kb_search_simple_sep left by an interrupted build'
    DROP INDEX CONCURRENTLY knowledge.idx_kb_search_simple_sep;
\endif

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kb_search_simple_sep
    ON knowledge.kb_entries
    USING gin(to_tsvector('simple', regexp_replace(
        coalesce(title,'') || ' ' || coalesce(content,''),
        '[.,/\\:_-]', ' ', 'g')));

SELECT EXISTS (
    SELECT 1 FROM pg_index
    WHERE indexrelid = to_regclass('knowledge.idx_kb_search_simple_sep')
      AND indisvalid
) AS new_index_valid \gset
\if :new_index_valid
    -- No query matches the old index: dropping it only saves space and write cost.
    DROP INDEX CONCURRENTLY IF EXISTS knowledge.idx_kb_search_simple;

    -- A new expression index has no statistics until the table is analyzed.
    ANALYZE knowledge.kb_entries;
\else
    DO $$ BEGIN
        RAISE EXCEPTION 'idx_kb_search_simple_sep is missing or INVALID; kept idx_kb_search_simple'
            USING HINT = 'Run this migration again.';
    END $$;
\endif
