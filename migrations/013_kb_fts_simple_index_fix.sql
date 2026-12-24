-- Migration 013: Replace idx_kb_search_simple with an index the query can use
--
-- Migration 004 built idx_kb_search_simple with the regex '[.,/\:_-]', while
-- fts_search_postgres uses '[.,/\\:_-]'. PostgreSQL uses an expression index only
-- when the expressions are identical, so the 'simple' half of the search's OR had
-- no index and EVERY full-text or hybrid search scanned the whole table, running
-- to_tsvector on each row. The regexes are not equivalent either: in the old one
-- "\:" is just an escaped colon, so it does not split on backslashes. The index is
-- therefore rebuilt to match the query; search results do not change.
--
-- HOW TO APPLY: run as the owner of knowledge.kb_entries or a superuser, OUTSIDE a
-- transaction block (no -1/--single-transaction):
--   psql "host=<pg host> port=<pg port> dbname=<lore db> user=<owner>" \
--        -v ON_ERROR_STOP=1 -f migrations/013_kb_fts_simple_index_fix.sql
--
-- Safe on a live database: CONCURRENTLY does not block reads or writes. Idempotent.
-- Run it BEFORE starting a server version that includes it: otherwise startup
-- builds the index non-concurrently, blocking writes to kb_entries meanwhile.
-- The running server benefits as soon as this finishes, without a restart.
--
-- If the build is interrupted it leaves an INVALID index that IF NOT EXISTS would
-- skip. Drop it and re-run this file:
--   DROP INDEX CONCURRENTLY IF EXISTS knowledge.idx_kb_search_simple_sep;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kb_search_simple_sep
    ON knowledge.kb_entries
    USING gin(to_tsvector('simple', regexp_replace(
        coalesce(title,'') || ' ' || coalesce(content,''),
        '[.,/\\:_-]', ' ', 'g')));

-- No query matches the old index, so dropping it only saves space and write cost.
DROP INDEX CONCURRENTLY IF EXISTS knowledge.idx_kb_search_simple;

-- A new expression index has no statistics until the table is analyzed.
ANALYZE knowledge.kb_entries;
