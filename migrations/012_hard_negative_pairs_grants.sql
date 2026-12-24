-- Migration 012: Grant the application role access to hard_negative_pairs (Issue #46)
--
-- Migration 007 created knowledge.hard_negative_pairs without any GRANT. In
-- production the table is owned by `postgres`, so the app role could not read
-- it and get_hard_negatives failed with
--   "permission denied for table hard_negative_pairs".
--
-- APP ROLE: no earlier migration names a database role (the app connects as
-- whatever DB_USER the deployment configures), so the role is explicit here.
-- It defaults to `latvian_user` (what production CT 121 connects as) and can
-- be overridden per session with the custom setting `lore.app_role`.
--
-- HOW TO APPLY: run as the table owner or a superuser (e.g. `postgres`); the
-- app role cannot grant privileges to itself. Always use ON_ERROR_STOP so a
-- failure stops psql with a non-zero exit code:
--
--   psql "host=<pg host> port=<pg port> dbname=<lore db> user=postgres" \
--        -v ON_ERROR_STOP=1 -f migrations/012_hard_negative_pairs_grants.sql
--
-- or, on the database host itself:
--
--   sudo -u postgres psql -d <lore db> -v ON_ERROR_STOP=1 \
--        -f migrations/012_hard_negative_pairs_grants.sql
--
-- To grant to a different role, set lore.app_role through PGOPTIONS. For the
-- remote form, prefix the command:
--   PGOPTIONS='-c lore.app_role=<role>' psql "host=... user=postgres" ...
-- With sudo, PGOPTIONS must be passed through `env` AFTER sudo, because sudo's
-- env_reset drops it (lore.app_role would silently stay unset):
--   sudo -u postgres env PGOPTIONS='-c lore.app_role=<role>' psql -d <lore db> -v ON_ERROR_STOP=1 -f migrations/012_hard_negative_pairs_grants.sql
--
-- Behaviour:
--   * table missing -> NOTICE and skip (migration 007 not applied yet, so
--     there is nothing to fix; re-run this file after it).
--   * role missing  -> RAISE EXCEPTION (psql exits non-zero; nothing granted).
--     A missing role means the table would be left inaccessible to the app,
--     so this fails loudly rather than skipping.
--   * otherwise     -> GRANT. Idempotent: GRANT is a no-op when the privilege
--     is already held, so re-running is safe.
-- The table has a TEXT primary key and owns no sequence today; the sequence
-- loop covers any serial/identity column a later migration might add.

DO $$
DECLARE
    app_role text := coalesce(
        nullif(current_setting('lore.app_role', true), ''),
        'latvian_user'
    );
    seq      record;
BEGIN
    IF to_regclass('knowledge.hard_negative_pairs') IS NULL THEN
        RAISE NOTICE 'knowledge.hard_negative_pairs does not exist; skipping grants';
        RETURN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        RAISE EXCEPTION 'role "%" does not exist; hard_negative_pairs grants NOT applied', app_role
            USING HINT = 'Create the role, or set lore.app_role (PGOPTIONS=''-c lore.app_role=<role>'') to the role the app connects as.';
    END IF;

    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE knowledge.hard_negative_pairs TO %I',
        app_role
    );

    -- Sequences owned by a column of the table (serial: deptype 'a',
    -- identity: deptype 'i').
    FOR seq IN
        SELECT s.oid::regclass AS seq_name
        FROM pg_class s
        JOIN pg_depend d
          ON d.classid = 'pg_class'::regclass
         AND d.objid = s.oid
         AND d.refclassid = 'pg_class'::regclass
         AND d.refobjid = 'knowledge.hard_negative_pairs'::regclass
         AND d.deptype IN ('a', 'i')
        WHERE s.relkind = 'S'
    LOOP
        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO %I', seq.seq_name, app_role);
    END LOOP;

    RAISE NOTICE 'granted hard_negative_pairs privileges to %', app_role;
END
$$;
