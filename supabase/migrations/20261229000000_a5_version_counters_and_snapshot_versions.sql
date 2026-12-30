-- ============================================================================
-- FootyEdge AI — Phase A5-D8.3 migration ADOPTION (adopted, body verbatim)
-- ============================================================================
-- Original source : supabase_migrations/006_version_counters_and_snapshot_versions.sql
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
-- A5.2 — Version counters and snapshot versions
-- Migration number: 006 (follows 005_player_identity.sql)
-- ================================================================
-- Purpose: Creates the persistent storage model for A5 atomic allocator.
--   - version_counters: one row per canonical snapshot lineage.
--   - snapshot_versions: append-only immutable snapshot history.
--   - Counters and snapshots are completely separate from the
--     Supabase auth/profiles layer; no auth.table dependencies.
-- ---------------------------------------------------------------------------
-- CAUTION: This migration creates tables that are managed by the
-- A5 allocator. Do not create or alter these tables in any other
-- migration, and do not drop them without a full reassessment of
-- A5 state.  See A5.1–A5.4 for privilege and RLS guidance.
-- ---------------------------------------------------------------------------

-- ---- sequence: version_counters_id_seq (optional, for separate ID tracks)
-- The allocator uses lineage as primary key; this sequence is offered
-- only for callers that need a separate surrogate ID.
CREATE SEQUENCE IF NOT EXISTS "public"."version_counters_id_seq"
    AS bigint
    INCREMENT BY 1
    MINVALUE 1
    MAXVALUE 9223372036854775807
    START WITH 1
    CACHE 1
    NO CYCLE;

GRANT USAGE ON SEQUENCE "public"."version_counters_id_seq" TO "anon", "authenticated";
GRANT USAGE ON SEQUENCE "public"."version_counters_id_seq" TO "service_role";
REVOKE ALL ON SEQUENCE "public"."version_counters_id_seq" FROM "postgres";
GRANT USAGE ON SEQUENCE "public"."version_counters_id_seq" TO "postgres";

-- ---- table: version_counters
--
-- Granularity: one row per canonical lineage (prediction_snapshot,
-- model_value_bet_snapshot).  The lineage column is the primary key;
-- no two rows may share a lineage.
--
-- Behaviour:
--   - Initial row for a new lineage has version = 0.
--   - Incremented exclusively through the allocate_next() function.
--   - Direct UPDATE/DELETE from application roles is revoked (see 007).
--

CREATE TABLE IF NOT EXISTS "public"."version_counters" (
    lineage          VARCHAR(64) NOT NULL PRIMARY KEY,
    version          INTEGER     NOT NULL DEFAULT 0
);

-- Grant application roles only the privileges they need; the allocator
-- function owns the privileges it needs via SECURITY DEFINER.
GRANT SELECT, UPDATE ON "public"."version_counters" TO "anon", "authenticated";
GRANT SELECT, UPDATE ON "public"."version_counters" TO "service_role";
REVOKE ALL ON "public"."version_counters" FROM "postgres";
GRANT SELECT, UPDATE ON "public"."version_counters" TO "postgres";

-- Comment to document the intended usage
COMMENT ON TABLE "public"."version_counters" IS
    'A5 allocator counter table: one row per canonical lineage (prediction_snapshot / model_value_bet_snapshot).';
COMMENT ON COLUMN "public"."version_counters".lineage IS
    'Canonical lineage identifier: "prediction_snapshot" or "model_value_bet_snapshot".';
COMMENT ON COLUMN "public"."version_counters".version IS
    'FootyEdge-assigned integer version counter; strictly increasing within lineage.';

-- ---- table: snapshot_versions
--
-- Append-only immutable snapshot records.  Once inserted, rows are
-- never updated or deleted.  The allocator guarantees that exactly
-- one row exists per (lineage, version) pair.
--
-- Behaviour:
--   - Inserted via allocate_next() within an atomic transaction.
--   - ON CONFLICT (lineage, version) DO NOTHING ensures idempotency.
--   - content_hash is the D4.2 SHA-256 fingerprint of the semantic
--     payload (explanation fields excluded).
--   - created_at is TIMESTAMPTZ informational only; never used for
--     ordering or conflict resolution (A4 principle).
--

CREATE TABLE IF NOT EXISTS "public"."snapshot_versions" (
    lineage          VARCHAR(64) NOT NULL,
    version          INTEGER     NOT NULL,
    snapshot_id      TEXT        NOT NULL,
    content_hash     TEXT        NOT NULL,
    contract_version TEXT        NOT NULL DEFAULT '1.0.0',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "snapshot_versions_pkey" PRIMARY KEY (lineage, version)
);

-- Index for lineage-only lookups (useful for admin tools).
CREATE INDEX IF NOT EXISTS "idx_snapshot_versions_lineage"
    ON "public"."snapshot_versions" (lineage);

-- Grant application roles read-only access; the allocator function
-- owns INSERT via SECURITY DEFINER.
GRANT SELECT ON "public"."snapshot_versions" TO "anon", "authenticated";
GRANT SELECT ON "public"."snapshot_versions" TO "service_role";
REVOKE ALL ON "public"."snapshot_versions" FROM "postgres";
GRANT SELECT ON "public"."snapshot_versions" TO "postgres";

-- No UPDATE/DELETE grants on snapshot_versions for application roles;
-- the table is append-only per A4 principle.
-- GRANT ... TO application_roles is omitted entirely.

-- Comment to document the intended usage
COMMENT ON TABLE "public"."snapshot_versions" IS
    'A5 allocator snapshot history: append-only records (lineage, version, snapshot_id, content_hash).';
COMMENT ON COLUMN "public"."snapshot_versions".lineage IS
    'Canonical lineage identifier matching a row in version_counters.';
COMMENT ON COLUMN "public"."snapshot_versions".version IS
    'FootyEdge-assigned version number; part of composite primary key.';
COMMENT ON COLUMN "public"."snapshot_versions".snapshot_id IS
    'D4.2 snapshot identity component supplied by the caller.';
COMMENT ON COLUMN "public"."snapshot_versions".content_hash IS
    'SHA-256 fingerprint of the semantic payload (explanation fields excluded);
    used for A4 identical/conflict detection.';
COMMENT ON COLUMN "public"."snapshot_versions".contract_version IS
    'D4.2 contract version; preserved as "1.0.0".';
COMMENT ON COLUMN "public"."snapshot_versions".created_at IS
    'Audit metadata; informational only; never used for ordering per A4.';

-- ---- function: allocate_next
-- The concrete PostgreSQL SECURITY DEFINER function is created in
-- 007_a5_allocator_security_and_transaction.sql together with RLS, the
-- A5-D3 foreign key, and least-privilege grants.
-- The function signature and behavioural guarantees are specified in
-- A5_TRANSACTION_PRIVILEGE_CONTRACT.md and PHASE_17L_A5_IMPLEMENTATION_SPEC.md.

-- ---- end of migration 006 ----
-- To apply:  psql -h <host> -U <user> -d <isolated_test_db> -f 006_version_counters_and_snapshot_versions.sql
-- Verify:    psql -h <host> -U <user> -d <isolated_test_db> -c "\dt public.version_counters public.snapshot_versions"
-- Do NOT execute against staging or production databases.

