-- ============================================================================
-- FootyEdge AI — Phase A5-D8.3 migration ADOPTION (adopted, body verbatim)
-- ============================================================================
-- Original source : supabase_migrations/008_a5_backup_read_access.sql
-- Adoption rationale:
--   New A5 operational migration (backup read access) introduced in D8.4.
--   Adopted into the managed history alongside 006/007; see the 006/007
--   adoption headers and the D8.3 governance report for the full story.
-- Determinism / re-execution safety (fixed-point):
--   Policies guarded by pg_policies existence checks; GRANT is idempotent;
--   service_role absence is a NO-OP NOTICE (non-Supabase instances).
-- APPLIED TO PRODUCTION ONLY WITH SEPARATE HUMAN AUTHORIZATION (D8.3 gate).
-- ============================================================================
-- ================================================================
-- A5.4b — Backup read access for service_role (JSON backup workflow)
-- Migration number: 008 (follows 007_a5_allocator_security_and_transaction.sql)
-- ================================================================
-- Purpose:
--   The operational backup workflow (backup_manager.py ->
--   Supabase Storage) reads row data through PostgREST with the
--   service_role key. Migration 007 enforces RLS (ENABLE + FORCE) on
--   version_counters / snapshot_versions and revokes all direct
--   service_role privileges, so the backup CANNOT see A5 state today.
--   008 grants the backup workflow a strict READ-ONLY view of A5 state
--   so the backup/restore story covers the A5 allocator state required
--   by D8.4/A5-D8 durability.
--
-- What 008 changes (minimum, reversible):
--   1. GRANT SELECT (and ONLY SELECT) on both A5 tables to service_role.
--      No INSERT/UPDATE/DELETE, no TRUNCATE, no RLS bypass, no EXECUTE on
--      allocate_next, no PUBLIC grants, no new roles, no new login
--      credentials. service_role is a Supabase-internal NOLOGIN role, so
--      this exposes A5 state ONLY to the existing PostgREST backup path
--      already used for the other business tables.
--   2. Because RLS is FORCED on both tables, a bare GRANT SELECT is
--      insufficient (service_role would see 0 rows). 008 adds exactly
--      two SELECT policies, scoped to the two canonical lineages, so the
--      backup can read exactly and only the A5 state rows.
--
-- Determinism / re-execution safety (fixed-point):
--   - Policies are created only if not already present (pg_policies guard),
--     keeping the original 007 policies intact.
--   - GRANT/REVOKE are idempotent.
--   - Re-running 008 (or dropping the policies + revoke, then re-running)
--     converges to the same state.
--
-- Reversibility (manual, requires the same human authorization as 008):
--   DROP POLICY IF EXISTS a5_backup_service_role_counters   ON public.version_counters;
--   DROP POLICY IF EXISTS a5_backup_service_role_snapshots   ON public.snapshot_versions;
--   REVOKE SELECT ON public.version_counters, public.snapshot_versions FROM service_role;
--   (This returns the database to the exact 007 state.)
--
-- Apply ONLY to a VERIFIED database. NOT applied in this phase; see the
-- D8.3/D8.4 reports and the authorization gates in the governance report.
-- ================================================================

-- ---- 1. READ-ONLY table privileges for the backup role ---------------
-- service_role always exists on Supabase; the guard keeps the migration
-- safe on any PostgreSQL instance (and fails loudly-if-absent is NOT wanted:
-- a plain dev instance simply gets no backup-role grants, not an error).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT ON public.version_counters, public.snapshot_versions TO service_role;

        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_policies
            WHERE policyname = 'a5_backup_service_role_counters'
              AND schemaname = 'public' AND tablename = 'version_counters'
        ) THEN
            CREATE POLICY a5_backup_service_role_counters
                ON public.version_counters
                FOR SELECT
                TO service_role
                USING (lineage IN ('prediction_snapshot', 'model_value_bet_snapshot'));
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_policies
            WHERE policyname = 'a5_backup_service_role_snapshots'
              AND schemaname = 'public' AND tablename = 'snapshot_versions'
        ) THEN
            CREATE POLICY a5_backup_service_role_snapshots
                ON public.snapshot_versions
                FOR SELECT
                TO service_role
                USING (lineage IN ('prediction_snapshot', 'model_value_bet_snapshot'));
        END IF;
    ELSE
        RAISE NOTICE '008: role service_role absent (non-Supabase instance); no backup-role grants applied.';
    END IF;
END $$;

COMMENT ON POLICY a5_backup_service_role_counters ON public.version_counters IS
    'A5-D8 backup workflow: read-only visibility of counter state for the service_role backup path (008).';
COMMENT ON POLICY a5_backup_service_role_snapshots ON public.snapshot_versions IS
    'A5-D8 backup workflow: read-only visibility of immutable snapshot history for the service_role backup path (008).';

-- ---- end of migration 008 ---------------------------------------------
-- Verify:
--   SELECT policyname, roles, cmd FROM pg_policies
--   WHERE tablename IN ('version_counters','snapshot_versions');
--   SELECT has_table_privilege('service_role','public.version_counters','SELECT') AS vc_select,
--          has_table_privilege('service_role','public.snapshot_versions','SELECT') AS sv_select;
