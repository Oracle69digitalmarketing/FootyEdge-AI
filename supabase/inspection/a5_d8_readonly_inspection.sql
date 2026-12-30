-- ============================================================================
-- FootyEdge AI — Phase A5-D8.2: Production database DISCOVERY (read-only)
-- ============================================================================
-- PURPOSE:  Establish the authoritative production database state BEFORE any
--           A5 migration adoption, role creation, or activation decision.
--           This is the single source of truth for the D8.2 findings.
--
-- SAFETY:   STRICTLY READ-ONLY. No DDL, no DML, no REVOKE/GRANT, no VACUUM,
--           no ANALYZE, no COPY. Every statement is a SELECT against
--           pg_catalog / information_schema (or live business tables for
--           counts). Run inside a read-only transaction for defense in depth:
--
--             SET default_transaction_read_only TO on;
--             \i a5_d8_readonly_inspection.sql
--             SET default_transaction_read_only TO off;
--
-- HOW TO RUN (requires an authorized production connection, D8.2 gate):
--   1. Obtain the production database connection string from the owner
--      (Supabase Dashboard -> Project Settings -> Database -> Connection
--      string, OR the Render/ops secret store). NEVER commit it anywhere.
--   2. psql "$PROD_DATABASE_URL"   (prefer a dedicated read-only login role;
--      the default `postgres` role also works but is privilege-heavy).
--   3. Execute this file. Save the FULL output verbatim to
--      docs/phase18-a5d8/evidence/prod_inspection_<date>.txt
--   4. Fill D8.2 report findings from that evidence file.
--
-- EXPECTED SIZE:  small (a few screens). Safe to re-run any time.
-- ============================================================================

\set ON_ERROR_STOP on
SET default_transaction_read_only TO on;

\echo '==================== 1. SERVER / DATABASE IDENTITY ===================='
SELECT current_setting('server_version')      AS pg_version,
       current_database()                     AS database,
       current_user                           AS connected_as,
       (SELECT string_agg(rolname, ',' ORDER BY rolname)
          FROM pg_roles WHERE rolsuper)       AS superusers_present,
       now() AT TIME ZONE 'utc'               AS captured_utc;

\echo '================ 2. SUPERBASE MIGRATION HISTORY (as recorded) ========='
-- Only Supabase-managed databases expose supabase_migrations.schema_migrations.
DO $$
DECLARE
    r RECORD;
BEGIN
    IF to_regclass('supabase_migrations.schema_migrations') IS NOT NULL THEN
        FOR r IN EXECUTE 'SELECT version, name, applied_at FROM supabase_migrations.schema_migrations ORDER BY version'
        LOOP
            RAISE NOTICE 'version=% name=% applied_at=%', r.version, r.name, r.applied_at;
        END LOOP;
    ELSE
        RAISE NOTICE 'supabase_migrations.schema_migrations: NOT_PRESENT (plain PostgreSQL, not Supabase-managed)';
    END IF;
END $$;

\echo '================ 3. A5 OBJECT PRESENCE (006/007 applied?) =============='
SELECT
  obj.objtype,
  obj.objnamespace,
  obj.objname,
  array_agg(distinct pgr.rolname ORDER BY pgr.rolname) AS owners
FROM (
  SELECT 'table' AS objtype, n.nspname AS objnamespace, c.relname AS objname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relname IN ('version_counters', 'snapshot_versions')
    AND n.nspname = 'public'
  UNION ALL
  SELECT 'function', n.nspname, p.proname
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE p.proname = 'allocate_next' AND n.nspname = 'public'
  UNION ALL
  SELECT 'sequence', n.nspname, c.relname
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relname = 'version_counters_id_seq' AND n.nspname = 'public'
) obj
LEFT JOIN LATERAL (
  SELECT r.rolname
  FROM pg_class c
  JOIN pg_roles r ON r.oid = c.relowner
  WHERE c.oid = (
    SELECT oid FROM pg_class x
    WHERE x.relname = obj.objname AND x.relnamespace =
          (SELECT oid FROM pg_namespace WHERE nspname = obj.objnamespace))
) pgr ON obj.objtype IN ('table', 'sequence')
LEFT JOIN LATERAL (
  SELECT r.rolname
  FROM pg_proc p
  JOIN pg_roles r ON r.oid = p.proowner
  WHERE p.proname = obj.objname
    AND p.pronamespace = (SELECT oid FROM pg_namespace WHERE nspname = obj.objnamespace)
) fnr ON obj.objtype = 'function'
GROUP BY obj.objtype, obj.objnamespace, obj.objname
ORDER BY obj.objtype, obj.objname;

\echo '=== 3b. allocate_next definition metadata (definer / search_path) ======'
SELECT p.proname,
       pg_get_functiondef(p.oid)              AS definition,
       r.rolname                              AS owner_role,
       r.rolsuper                             AS owner_is_superuser,
       r.rolbypassrls                         AS owner_bypasses_rls
FROM pg_proc p
JOIN pg_roles r ON r.oid = p.proowner
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.proname = 'allocate_next' AND n.nspname = 'public';

\echo '====================== 4. ROLE STATE (A5 + pipeline) =================='
SELECT r.rolname,
       r.rolcanlogin                          AS can_login,
       r.rolsuper                             AS superuser,
       r.rolbypassrls                         AS bypass_rls,
(SELECT string_agg(m.rolname, ',' ORDER BY m.rolname)
          FROM pg_auth_members am
          JOIN pg_roles m ON m.oid = am.roleid
          WHERE am.member = r.oid)               AS member_of
FROM pg_roles r
WHERE r.rolname LIKE 'footyedge%'
   OR r.rolname IN ('postgres', 'service_role', 'anon', 'authenticated')
ORDER BY r.rolname;

\echo '================ 5. A5 TABLE PRIVILEGES (per relevant role) ============'
SELECT n.nspname || '.' || c.relname            AS table_name,
       r.rolname                              AS role_name,
       has_table_privilege(r.oid, c.oid, 'SELECT')    AS can_select,
       has_table_privilege(r.oid, c.oid, 'INSERT')    AS can_insert,
       has_table_privilege(r.oid, c.oid, 'UPDATE')    AS can_update,
       has_table_privilege(r.oid, c.oid, 'DELETE')    AS can_delete
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN pg_roles r
WHERE c.relname IN ('version_counters', 'snapshot_versions', 'predictions', 'value_bets')
  AND n.nspname = 'public'
  AND r.rolname IN ('postgres', 'service_role', 'anon', 'authenticated',
                    'footyedge_allocator', 'footyedge_service', 'footyedge_pipeline')
ORDER BY table_name, role_name;

\echo '=== 5b. allocate_next EXECUTE privileges ================================='
-- Catalog-driven so a not-yet-applied database reports NOT_PRESENT (no error).
DO $$
DECLARE
    foid oid;
    r RECORD;
BEGIN
    SELECT p.oid INTO foid FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE p.proname = 'allocate_next' AND n.nspname = 'public';
    IF foid IS NULL THEN
        RAISE NOTICE 'allocate_next: NOT_PRESENT';
        RETURN;
    END IF;
    FOR r IN SELECT rolname, oid FROM pg_roles
        WHERE rolname IN ('postgres', 'service_role', 'anon', 'authenticated',
                          'footyedge_allocator', 'footyedge_service', 'footyedge_pipeline')
        ORDER BY rolname
    LOOP
        RAISE NOTICE 'role=% can_execute=%', r.rolname,
             has_function_privilege(r.oid, foid, 'EXECUTE');
    END LOOP;
END $$;

\echo '========================= 6. RLS STATE + POLICIES ====================='
SELECT n.nspname || '.' || c.relname           AS table_name,
       c.relrowsecurity                         AS rls_enabled,
       c.relforcerowsecurity                    AS rls_forced
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname IN ('version_counters', 'snapshot_versions')
  AND n.nspname = 'public';

SELECT schemaname, tablename, policyname, permissive, roles, cmd, qual, with_check
FROM pg_policies
WHERE tablename IN ('version_counters', 'snapshot_versions')
ORDER BY tablename, policyname;

\echo '==================== 7. A5 REFERENTIAL INTEGRITY ======================'
SELECT conname,
       pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conname = 'fk_snapshot_versions_lineage';

\echo '==================== 8. BUSINESS STATE SANITY (READ) =================='
-- A5 tables: report counts/max version ONLY when present, else NOT_APPLIED.
-- (Dynamic SQL so a not-yet-applied database yields a clean report, not an error.)
DO $$
DECLARE
    r RECORD;
BEGIN
    IF to_regclass('public.version_counters') IS NOT NULL THEN
        EXECUTE 'SELECT count(*) AS rows, coalesce(max(version),0) AS max_version FROM public.version_counters'
            INTO r;
        RAISE NOTICE 'version_counters: APPLIED rows=% max_version=%', r.rows, r.max_version;
    ELSE
        RAISE NOTICE 'version_counters: NOT_APPLIED';
    END IF;
    IF to_regclass('public.snapshot_versions') IS NOT NULL THEN
        EXECUTE 'SELECT count(*) AS rows, coalesce(max(version),0) AS max_version FROM public.snapshot_versions'
            INTO r;
        RAISE NOTICE 'snapshot_versions: APPLIED rows=% max_version=%', r.rows, r.max_version;
        IF to_regclass('public.snapshot_versions') IS NOT NULL THEN
            FOR r IN EXECUTE 'SELECT lineage, count(*) AS rows, max(version) AS max_version, min(created_at) AT TIME ZONE ''utc'' AS first_utc, max(created_at) AT TIME ZONE ''utc'' AS last_utc FROM public.snapshot_versions GROUP BY lineage ORDER BY lineage'
            LOOP
                RAISE NOTICE 'lineage=% rows=% max_version=% first=% last=%', r.lineage, r.rows, r.max_version, r.first_utc, r.last_utc;
            END LOOP;
        END IF;
    ELSE
        RAISE NOTICE 'snapshot_versions: NOT_APPLIED';
    END IF;
END $$;

\echo '=== 8c. core table row counts (restore baseline reference) ============='
DO $$
DECLARE
    r RECORD;
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['teams', 'matches', 'predictions', 'value_bets', 'user_bets'] LOOP
        IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('SELECT count(*) FROM public.%I', t) INTO r;
            RAISE NOTICE '%: % rows', t, r.count;
        ELSE
            RAISE NOTICE '%: NOT_PRESENT', t;
        END IF;
    END LOOP;
END $$;

\echo '======================= 9. STORAGE / OBJECT SIZE ======================'
SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) AS total_size
FROM pg_class
WHERE relname IN ('version_counters', 'snapshot_versions', 'predictions',
                  'value_bets', 'matches', 'teams')
ORDER BY relname;

\echo '===================== 10. CONNECTION / POOL SETTINGS =================='
SELECT name, setting, unit, source
FROM pg_settings
WHERE name IN ('max_connections', 'shared_buffers', 'statement_timeout',
               'idle_in_transaction_session_timeout', 'log_min_duration_statement')
ORDER BY name;

SET default_transaction_read_only TO off;
\echo '==================== DISCOVERY COMPLETE (read-only) ==================='