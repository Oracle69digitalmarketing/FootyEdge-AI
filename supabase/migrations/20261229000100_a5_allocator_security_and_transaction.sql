-- ============================================================================
-- FootyEdge AI — Phase A5-D8.3 migration ADOPTION (adopted, body verbatim)
-- ============================================================================
-- Original source : supabase_migrations/007_a5_allocator_security_and_transaction.sql
-- Adoption rationale:
--   The repository's production migration history (supabase/migrations/)
--   records a schema-only baseline at 20260930000000_production_baseline and
--   adopted migrations through 20261114000000. The A5 allocator migrations
--   006/007 existed ONLY as manual SQL-Editor artifacts and were never
--   recorded in the managed history. This adoption moves them into the
--   managed history with timestamps AFTER the latest existing migration
--   (20261114000000), preserving the original bodies VERBATIM below.
-- Determinism / re-execution safety (fixed-point):
--   Every statement converges: CREATE ... IF NOT EXISTS, conditional DO
--   blocks guarded by pg_catalog existence checks, CREATE OR REPLACE
--   FUNCTION, idempotent GRANT/REVOKE, ALTER TABLE ... (RE)ENABLE/FORCE RLS.
--   Applying this migration over a database where the manual 006/007 were
--   already applied (partially or fully) re-converges the objects to the
--   same final state and records the version in
--   supabase_migrations.schema_migrations.
-- APPLIED TO PRODUCTION ONLY WITH SEPARATE HUMAN AUTHORIZATION (D8.3 gate):
--   `supabase db push` via the .github/workflows/supabase-migrations.yml
--   path requires configured secrets + production environment approval.
--   Nothing in this repository activates it automatically.
-- ============================================================================
-- ================================================================
-- A5.3 — Allocator function, lineage FK, RLS, and least-privilege grants
-- Migration number: 007 (remediates 006; local implementation only)
-- ================================================================
-- Owner approval: 2026-12-27 for A5-D1..A5-D8 (APPROVED — ARCHITECTURAL;
-- not CLOSED—VERIFIED). Authorized for isolated local PostgreSQL only.
--
-- Security model (A5-D1 / A5-D2):
--   Table owner: migration executor (e.g. postgres in local isolated DB).
--   Function owner: footyedge_allocator (NOLOGIN, NOBYPASSRLS, non-superuser).
--   Caller role: footyedge_service (NOLOGIN) receives EXECUTE only; no direct
--   table privileges. RLS is enabled and FORCED on both tables; the function
--   owner is subject to RLS and no BYPASSRLS bypass is relied upon.
--   Pinned search_path + schema-qualified references prevent object shadowing.
--
-- Counter scope (A5-D6): lineage only (prediction_snapshot,
-- model_value_bet_snapshot); no entity_id in PK; no delimiter-concatenated keys.
-- Snapshot identity (A5-D5): application-generated and supplied by caller;
-- allocator never generates or replaces it.
-- Idempotency (A5-D8): duplicate/conflict detection before counter increment;
-- no UNIQUE (lineage, snapshot_id) or UNIQUE (lineage, snapshot_id, content_hash).
-- ================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'footyedge_allocator') THEN
        CREATE ROLE footyedge_allocator NOLOGIN NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'footyedge_service') THEN
        CREATE ROLE footyedge_service NOLOGIN NOBYPASSRLS;
    END IF;
END $$;

-- Remove the optional surrogate sequence from 006 (A5-D6 uses lineage PK only).
DROP SEQUENCE IF EXISTS public.version_counters_id_seq;

-- Ensure lineage foreign key exists (A5-D3, referential integrity only).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conname = 'fk_snapshot_versions_lineage'
          AND conrelid = 'public.snapshot_versions'::regclass
    ) THEN
        ALTER TABLE public.snapshot_versions
            ADD CONSTRAINT fk_snapshot_versions_lineage
            FOREIGN KEY (lineage) REFERENCES public.version_counters(lineage)
            ON DELETE RESTRICT;
    END IF;
END $$;

-- RLS enabled and FORCED on both tables (table owner is not exempt).
ALTER TABLE public.version_counters ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.version_counters FORCE ROW LEVEL SECURITY;
ALTER TABLE public.snapshot_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.snapshot_versions FORCE ROW LEVEL SECURITY;

-- Explicit least-privilege policies for the function owner only.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies
        WHERE policyname = 'a5_allocator_version_counters'
          AND schemaname = 'public'
          AND tablename = 'version_counters'
    ) THEN
        CREATE POLICY a5_allocator_version_counters
            ON public.version_counters
            FOR ALL
            TO footyedge_allocator
            USING (lineage IN ('prediction_snapshot', 'model_value_bet_snapshot'))
            WITH CHECK (lineage IN ('prediction_snapshot', 'model_value_bet_snapshot'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies
        WHERE policyname = 'a5_allocator_snapshot_versions_select'
          AND schemaname = 'public' AND tablename = 'snapshot_versions'
    ) THEN
        CREATE POLICY a5_allocator_snapshot_versions_select
            ON public.snapshot_versions
            FOR SELECT
            TO footyedge_allocator
            USING (lineage IN ('prediction_snapshot', 'model_value_bet_snapshot'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies
        WHERE policyname = 'a5_allocator_snapshot_versions_insert'
          AND schemaname = 'public' AND tablename = 'snapshot_versions'
    ) THEN
        CREATE POLICY a5_allocator_snapshot_versions_insert
            ON public.snapshot_versions
            FOR INSERT
            TO footyedge_allocator
            WITH CHECK (
                lineage IN ('prediction_snapshot', 'model_value_bet_snapshot')
                AND snapshot_id <> ''
                AND content_hash <> ''
                AND contract_version = '1.0.0'
            );
    END IF;
END $$;

-- Reconcile migration 006 grants: remove all public/application direct access.
REVOKE ALL ON TABLE public.version_counters, public.snapshot_versions FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO footyedge_allocator;

DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role', 'footyedge_service', 'footyedge_allocator'] LOOP
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON TABLE public.version_counters, public.snapshot_versions FROM %I', r);
        END IF;
    END LOOP;
END $$;

-- Minimum privileges for the function owner (no UPDATE/DELETE on snapshots).
GRANT SELECT, UPDATE ON TABLE public.version_counters TO footyedge_allocator;
GRANT INSERT ON TABLE public.version_counters TO footyedge_allocator;
GRANT SELECT, INSERT ON TABLE public.snapshot_versions TO footyedge_allocator;

-- Concrete SECURITY DEFINER allocator (A+B in caller-owned transaction; A5-D7).
CREATE OR REPLACE FUNCTION public.allocate_next(
    p_lineage      TEXT,
    p_snapshot_id  TEXT,
    p_content_hash TEXT,
    OUT outcome           TEXT,
    OUT lineage           TEXT,
    OUT snapshot_identity TEXT,
    OUT allocated_version INTEGER,
    OUT existing_version  INTEGER,
    OUT content_hash      TEXT,
    OUT contract_version  TEXT,
    OUT failure_reason    TEXT
)
RETURNS RECORD
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    current_version  INTEGER;
    existing_version_found INTEGER;
    existing_hash    TEXT;
    inserted_rows    INTEGER;
BEGIN
    lineage := p_lineage;
    snapshot_identity := p_snapshot_id;
    content_hash := p_content_hash;
    contract_version := '1.0.0';
    allocated_version := NULL;
    existing_version := NULL;
    failure_reason := NULL;

    IF p_lineage NOT IN ('prediction_snapshot', 'model_value_bet_snapshot') THEN
        outcome := 'rejected';
        failure_reason := 'invalid_identity';
        RETURN;
    END IF;
    IF p_snapshot_id IS NULL OR btrim(p_snapshot_id) = '' THEN
        outcome := 'rejected';
        failure_reason := CASE WHEN p_lineage = 'prediction_snapshot'
                               THEN 'invalid_snapshot_id' ELSE 'invalid_value_bet_id' END;
        RETURN;
    END IF;
    IF p_content_hash IS NULL OR btrim(p_content_hash) = '' THEN
        outcome := 'rejected';
        failure_reason := 'invalid_content_hash';
        RETURN;
    END IF;
    IF (p_snapshot_id LIKE 'pred-%' AND p_lineage <> 'prediction_snapshot')
       OR (p_snapshot_id LIKE 'vb-%' AND p_lineage <> 'model_value_bet_snapshot') THEN
        outcome := 'rejected';
        failure_reason := 'snapshot_identity_lineage_mismatch';
        RETURN;
    END IF;

    -- Serialize per lineage on the counter row before detecting duplicates.
    -- Initializing at 0 does not advance the counter for duplicate/conflict.
    INSERT INTO public.version_counters (lineage, version)
    VALUES (p_lineage, 0)
    ON CONFLICT DO NOTHING;

    SELECT vc.version INTO current_version
    FROM public.version_counters AS vc
    WHERE vc.lineage = p_lineage
    FOR UPDATE;

    -- A5-D8: detect duplicate/conflict BEFORE any counter increment persists.
    SELECT sv.version, sv.content_hash
      INTO existing_version_found, existing_hash
    FROM public.snapshot_versions AS sv
    WHERE sv.lineage = p_lineage
      AND sv.snapshot_id = p_snapshot_id
    ORDER BY sv.version DESC
    LIMIT 1;

    IF FOUND THEN
        existing_version := existing_version_found;
        IF existing_hash = p_content_hash THEN
            outcome := 'identical';
            failure_reason := NULL;
        ELSE
            outcome := 'conflicting';
            failure_reason := 'content_hash_conflict';
        END IF;
        RETURN;
    END IF;

    -- Genuinely new logical snapshot: advance the lineage counter once.
    UPDATE public.version_counters vc
       SET version = current_version + 1
     WHERE vc.lineage = p_lineage;
    allocated_version := current_version + 1;

    INSERT INTO public.snapshot_versions VALUES
        (p_lineage, allocated_version, p_snapshot_id, p_content_hash, '1.0.0', CURRENT_TIMESTAMP)
    ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS inserted_rows = ROW_COUNT;

    IF inserted_rows <> 1 THEN
        RAISE EXCEPTION 'snapshot_versions insert conflict for lineage=% version=%', p_lineage, allocated_version;
    END IF;

    outcome := 'created';
    existing_version := NULL;
    failure_reason := NULL;
END;
$$;

-- Function owned by dedicated non-login least-privilege role (A5-D1).
ALTER FUNCTION public.allocate_next(TEXT, TEXT, TEXT) OWNER TO footyedge_allocator;

-- Restricted EXECUTE (A5-D1); no PUBLIC or client-role execution.
REVOKE ALL ON FUNCTION public.allocate_next(TEXT, TEXT, TEXT) FROM PUBLIC;

DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON FUNCTION public.allocate_next(TEXT, TEXT, TEXT) FROM %I', r);
        END IF;
    END LOOP;
END $$;

GRANT EXECUTE ON FUNCTION public.allocate_next(TEXT, TEXT, TEXT) TO footyedge_service;

COMMENT ON FUNCTION public.allocate_next(TEXT, TEXT, TEXT) IS
    'A5 allocator (A5-D1..A5-D8): SECURITY DEFINER footyedge_allocator, pinned search_path, lineage-only counter key, duplicate/conflict check before increment.';

-- ---- end of migration 007 ----
-- Apply ONLY to an isolated local PostgreSQL database for verification.

