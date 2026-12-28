# Phase 17L — A5 Implementation Specification: Stage 1

## Revision History

| Version | Date | Author | Description |
|---------|------|--------|-------------|
| 1.0 | 2026-12-25 | Phase 17L Working Group | Initial Stage 1 specification converted from A5_TRANSACTION_PRIVILEGE_CONTRACT.md, incorporating all 13 mandatory corrections. |
| 1.1 | 2026-12-27 | Phase 17L Working Group | Record owner approvals for `A5-D1`, `A5-D2`, `A5-D3`, `A5-D4`, `A5-D7`, `A5-D8`; correct SQLSTATE classification; harden `SECURITY DEFINER` and RLS requirements; resolve D7 vs. A5-D7 naming collision; keep `A5-D5`/`A5-D6` `BLOCKED BY EVIDENCE`. Documentation only. |
| 1.2 | 2026-12-27 | Phase 17L Working Group | Record owner approvals for `A5-D5` (application-generated stable snapshot-instance identifiers; prediction `snapshot_id`, model value-bet `value_bet_id`; typed identities not interchangeable; lineage-only allocator) and `A5-D6` (lineage-scoped integer counters with complete scope `prediction_snapshot` + `model_value_bet_snapshot`; no `entity_id` in counter PK; no delimiter-concatenated composite keys); authorize local implementation and isolated PostgreSQL verification only. |
| 1.3 | 2026-12-28 | Phase 17L Working Group | Record local implementation + isolated-PostgreSQL verification progress: production Pattern-1 module `prediction_persistence.py` (A5-D4 whole-transaction retry driver + `persist_prediction` A+B(+C)+[A2+B2+C2]); deterministic A5-D5 builders (`build_prediction_snapshot_id`, `build_value_bet_snapshot_id`) in `snapshots.py`; A5-D7 Pattern-1 branch wired into `prediction_pipeline.run_pipeline()` gated by `A5_PIPELINE_DSN` (default = legacy path unchanged); Verification Matrix #1–#20 implemented green (20/20) on isolated PG plus a new 5-test `test_pipeline_pattern1_integration.py` (real domain writes + FK rollback + unverified fail-closed + identical no-op + 40001 retry); 180-test affected-suite regression green. **Local only — not `CLOSED—VERIFIED`.** |

---

## 1. Overview

This specification converts the revised A5 transaction and privilege contract into a concrete PostgreSQL design for Phase 17L. It preserves all approved architectural decisions (A1, A4, D1, D4, D5, A5, A13, and original **D7**, approved 2026-12-12) and records owner approval received **2026-12-27** for all eight `A5-D1`..`A5-D8` (Section 10). Approved architectural decisions are **not** `CLOSED—VERIFIED` implementation gates; local implementation and isolated PostgreSQL verification are authorized while production and Git no-go conditions remain in force.

**Status label conventions** (from the contract):
- `APPROVED — ARCHITECTURAL` — Owner-approved decision (2026-12-27 for `A5-D1`..`A5-D8`) authorizing local implementation and isolated PostgreSQL verification; **not** `CLOSED—VERIFIED`.
- `APPROVED — REPOSITORY TRACEABILITY GAP` — Previously approved decision (including original **D7**, approved 2026-12-12) whose exact wording/date is pending recovery; approval preserved, not reopened.
- `CLOSED—VERIFIED` — Reserved for completed and verified implementation gates; **no A5 decision is in this state**.
- `PROPOSED — NOT APPROVED` — Design recommendation under review.
- `OPEN — OWNER DECISION REQUIRED` — Not yet resolved; explicit owner approval needed.
- `BLOCKED BY EVIDENCE` — Cannot proceed without additional canonical evidence; no A5 decision is currently in this state.

**Naming collision resolution:** Original approved **D7** (2026-12-12, restricted public/client access and least-privilege backend access) is never overwritten or renamed; the A5 transaction boundary decision is **`A5-D7`** (2026-12-27, Pattern 1).

---

## 2. Entity-Scoped Counter Key (Mandatory Correction 4.2)

### 2.1 D4.2 Snapshot Identities

The counter scope is the **canonical snapshot lineage**, with two distinct lineages:

| Lineage | D4.2 Identity | Counter Key |
|---------|--------------|-------------|
| `prediction_snapshot` (`LINEAGE_PREDICTION`) | `(snapshot_id, snapshot_version)` | `lineage` = `"prediction_snapshot"` |
| `model_value_bet_snapshot` (`LINEAGE_VALUE_BET`) | `(value_bet_id, value_bet_snapshot_version)` | `lineage` = `"model_value_bet_snapshot"` |

### 2.2 Storage Model Mapping

- **`version_counters` table key:** `lineage` (VARCHAR, primary key). Exactly one row per lineage; no cross-lineage contamination.
- **`snapshot_versions` table:** `(lineage, version, snapshot_id, content_hash, contract_version, created_at)`.
  - The allocator's counter (`version`) maps to the D4.2 `snapshot_version` component.
  - `snapshot_id` parameter provenance (`A5-D5`, approved 2026-12-27): **application-generated, stable snapshot-instance identifier**; prediction uses `snapshot_id`, model value-bet uses `value_bet_id`, typed identities must not be interchanged; generated once per new logical snapshot, retained across retries; genuinely new logical snapshots receive new identifiers; the allocator receives the established identity and does not generate or replace it.
  - `content_hash` is the D4.2 SHA-256 fingerprint of the semantic payload (explanation fields excluded), distinct from D5 `compute_event_content_fingerprint()`.
  - Complete entity-level counter scope (`A5-D6`, approved 2026-12-27): **lineage-scoped integer counters** with exactly `prediction_snapshot` and `model_value_bet_snapshot`; counter key is `lineage`, no `entity_id` in the counter PK, no delimiter-concatenated composite keys.

### 2.3 Counter Initialization for New Lineages

**Concurrent first-row allocation** must safely initialize a new counter scope using PostgreSQL upsert:

| Step | SQL | Purpose |
|------|-----|---------|
| 1 | `SELECT version FROM version_counters WHERE lineage = $1 FOR UPDATE;` | Lock the row if it exists; wait for concurrent holder. |
| 2a | If row returned with version `N`: `UPDATE version_counters SET version = N + 1 WHERE lineage = $1;` | Increment existing counter by 1. |
| 2b | If no row returned (first ever for this lineage): `INSERT INTO version_counters (lineage, version) VALUES ($1, 1);` | Atomic insert; initialize at version 1. |
| 2c | If concurrent `INSERT` occurs (Step 2b race): the `ON CONFLICT` clause ensures the first INSERT wins; the competing transaction retries Step 1. | Guarantees exactly one initializer; no lost updates. |

**Recommended PostgreSQL idiom** (single statement, no explicit FOR UPDATE):
```sql
INSERT INTO version_counters (lineage, version)
VALUES ($1, 1)
ON CONFLICT (lineage) DO UPDATE SET version = version + 1
RETURNING version;
```
This single statement atomically inserts or increments and returns the new version. It subsumes the FOR UPDATE + INSERT/UPDATE pattern and is the recommended mechanism **only when paired with A5-D8 duplicate/conflict detection before any counter increment can persist**: detect identity and `content_hash` first, or roll back the tentative increment on non-`created` outcomes. Do not add `UNIQUE (lineage, snapshot_id)` or `UNIQUE (lineage, snapshot_id, content_hash)`; retain `PRIMARY KEY (lineage, version)` as sole uniqueness constraint.

### 2.4 Idempotency Key

The idempotency key for a logical operation is `(lineage, snapshot_id, content_hash)`. This incorporates the full D4.2 snapshot identity (which includes `content_hash` as the fingerprint of the semantic payload). Do **not** assume `(lineage, snapshot_id)` alone is sufficient.

---

## 3. Concurrency-Safe Allocation & Conflict Handling (Mandatory Corrections 4.2, 4.3)

### 3.1 Exact Duplicate vs. New Logical Snapshot

| Condition | Outcome | Counter Action |
|-----------|---------|----------------|
| **New logical snapshot** | `allocate_next()` returns `outcome = "created"`, `allocated_version = N` (new) | Counter advances to N; new `snapshot_versions` row inserted. |
| **Exact retry of the same logical operation** | `allocate_next()` returns `outcome = "identical"`, `existing_version = N` (already exists) | Counter **not** advanced; no new `snapshot_versions` row. |
| **Same logical identity with different semantic content** | `allocate_next()` returns `outcome = "conflicting"`, `existing_version = N` | Counter **not** advanced; fail-closed. |
| **Same lineage/version with different immutable content** | `allocate_next()` returns `outcome = "conflicting"`, `existing_version = N` | Counter **not** advanced; fail-closed. |

### 3.2 "ON CONFLICT DO NOTHING" Detection Logic

The function must detect the following three cases based on `INSERT ... ON CONFLICT (lineage, version) DO NOTHING`:

| Detected Case | Rowcount | Existing `content_hash` | Return Outcome | Counter Action |
|---------------|----------|-------------------------|----------------|----------------|
| **Row inserted** (new version) | 1 (one row affected) | N/A | `"created"`, `allocated_version = N` | Counter already incremented in same transaction — correct. |
| **Existing exact duplicate** | 0 rows affected | Matches incoming hash | `"identical"`, `existing_version = N`, counter **not** advanced | No-op; duplicate detected by content hash match. |
| **Content conflict** | 0 rows affected | Differs from incoming hash | `"conflicting"`, `existing_version = N`, counter **not** advanced | Fail-closed; content conflict reported, counter preserved. |

**The contract must never allow the counter to advance while silently skipping the corresponding snapshot record (A5-D8, approved 2026-12-27).** Duplicate/conflict detection must occur **before any counter increment can persist** (check identity before increment, or roll back the tentative increment on non-`created` outcomes). If the INSERT inserts a new row, the counter was incremented earlier in the same transaction — this is correct. If the INSERT skips (row exists), the counter must not have been incremented for a new snapshot. Preserve D4.2 `content_hash` vs. D5 `compute_event_content_fingerprint()` separation.

### 3.3 Idempotency Enforcement

Because the idempotency key is `(lineage, snapshot_id, content_hash)` and the `INSERT ... ON CONFLICT DO NOTHING` logic checks the existing `content_hash`, retries of the same logical operation will produce `"identical"` outcome and **not** advance the counter or create duplicate snapshots, even if the retry succeeds at the database level.

---

## 4. Atomic Transaction Boundary (Mandatory Correction 4.1)

### 4.1 Transaction Flow

The complete logical write is atomic via **Pattern 1** (**A5-D7 approved 2026-12-27**; distinct from original approved **D7**, 2026-12-12): allocation, snapshot persistence, and domain writing execute within the **same caller-owned PostgreSQL transaction and connection**. A `SECURITY DEFINER` function (`allocate_next()`) performs steps A and B, and the calling application performs step C within the **same** transaction. Domain-write failure rolls back allocation and snapshot persistence; **no independent Supabase write after allocation**.

**Transaction flow (one logical write):**

1. **Client begins** a PostgreSQL database transaction (e.g., `BEGIN;` via `psycopg2`, `asyncpg`, `psycopg3`, or Supabase `rpc` with `transaction`).
2. **Caller invokes** `SELECT allocate_next(lineage, snapshot_id, content_hash)` — the `SECURITY DEFINER` function:
   - **Step A:** `SELECT version FROM version_counters WHERE lineage = $1 FOR UPDATE;` (or single-statement upsert).
    - **Step B:** `INSERT INTO snapshot_versions (lineage, version, snapshot_id, content_hash, contract_version, created_at) VALUES ($1, $2, $3, $4, $5, CURRENT_TIMESTAMP) ON CONFLICT (lineage, version) DO NOTHING;`
   - **Step C:** Return `AllocatorResult` (outcome, allocated_version, existing_version, failure_reason).
3. **Application performs** the domain record write (e.g., `INSERT INTO predictions ...`, `INSERT INTO value_bets ...`, `ledger/adapters.record_recommendation()`) **within the same transaction**, referencing the allocated `lineage`, `version`, and `snapshot_id`.
4. **Client commits** `COMMIT;` — all three steps (allocation, snapshot persistence, domain write) commit atomically, or none do (on error/rollback).

### 4.2 Transaction Owner

The **caller-owned transaction and connection** is the transaction owner under approved Pattern 1 (`A5-D7`, 2026-12-27). It guarantees that either all three steps commit or none do. No "success" status for allocation/snapshot persistence may be returned unless the enclosing transaction also commits the domain write; domain-write failure rolls back allocation and snapshot persistence.

**Not authorized:** A standalone `allocate_next()` call followed by an independent Supabase or ledger write sharing no transaction boundary; no independent Supabase write after allocation.

### 4.3 Domain Write Integration

The domain write (prediction/value-bet/ledger record) must reference the allocated version and snapshot_id. The mapping is:

| Application Path | Domain Table | Referenced Fields |
|-----------------|-------------|-------------------|
| `prediction_pipeline.run_pipeline()` | `predictions` / `value_bets` | `lineage`, `version` (from `allocate_next()`), `snapshot_id`, `content_hash`. |
| `ledger/adapters.record_recommendation()` | `ledger_recommendations` | `lineage`, `version`, `snapshot_id` (from `allocate_next()`). |
| `event_identity_idempotency.idempotency_guard()` | `EventRecord` tables | D5 identity fields (`event_identity_id` or `(domain, event_key)`) — **orthogonal** to FootyEdge snapshot versioning; does not advance the FootyEdge counter. |

**Key constraint:** Do **not** allocate a new prediction version merely because the ledger records an existing recommendation. The ledger and prediction pipeline have separate version scopes.

### 4.4 Distinguishing New Logical Snapshot from Already-Accepted Snapshot

| Path | `allocate_next()` Return | Pipeline Action |
|------|------------------------|-----------------|
| **New logical snapshot** | `outcome = "created"`, `allocated_version = N` (new) | Insert new row with version `N` into the domain table. |
| **Already-accepted snapshot** | `outcome = "identical"`, `existing_version = N` (already exists) | Skip insert or mark the existing record `N` as the accepted version; do **not** allocate a new version. |

The contract explicitly distinguishes these two paths at the application level.

---

## 5. Rollback and Bounded Serialization Retry Behaviour (Mandatory Correction 4.5)

### 5.1 Rollback Behaviour

If any error occurs between the `SELECT FOR UPDATE` (or upsert) and `COMMIT`, a `ROLLBACK` undoes:

- The version counter advance (if any).
- The `snapshot_versions` insert (if any).
- The domain record write (if any — must be within the same transaction).

**Net effect:** The pre-transaction state is fully restored; no partial state is left persisted.

### 5.2 Serialization Failure and Bounded Retry

**Do not claim** that a PostgreSQL function can independently retry the caller's entire transaction after a serialization failure at commit.

**Retry-owning layer:** The **application-level caller** (or backend service transaction manager) is responsible for retrying the complete logical operation (allocation + snapshot persistence + domain write) after a serialization failure.

**Retryable SQLSTATE errors (Corrected — Approved 2026-12-27 under A5-D4):**

| sqlstate | Correct condition name | Action |
|----------|------------------------|--------|
| `40001` | `serialization_failure` — concurrent transaction conflict under `SERIALIZABLE` isolation. | **Retry** the complete logical operation (steps A+B+C). |
| `40P01` | `deadlock_detected` — lock conflict between concurrent transactions. | **Retry** the complete logical operation (steps A+B+C). |
| `40002` | `transaction_integrity_constraint_violation` — **not** a deadlock. | **Do not automatically retry** without state reconciliation. |
| `23505` | `unique_violation`. | **Do not automatically retry** without state reconciliation. |
| `40003` | `statement_completion_unknown` — commit outcome indeterminate. | **Do not automatically retry** without state reconciliation. |

`invalid_cursor` is **not** a Class 40 condition and is removed from the retry set. Prior labels "`40002` deadlock_detected" and "`40P01` invalid_cursor" in this section are corrected here (PostgreSQL Appendix A / §13.5).

**Bounded retry count and backoff (Approved 2026-12-27 under A5-D4):**

- **Maximum attempts:** **3 attempts total** (application-owned whole-transaction retry); no indefinite retries.
- **Backoff strategy:** **Bounded exponential backoff with jitter**. The allocator function itself has no sleep/wait; retries are orchestrated by the application-level caller.
- **When retries are exhausted:** Return `outcome = "rejected"` with `failure_reason = "serialization_exhausted"`. The calling operation fails gracefully; no version counter advancement occurs.

**Idempotency prevents duplicate logical writes during retries:** Because the idempotency key `(lineage, snapshot_id, content_hash)` is checked via `INSERT ... ON CONFLICT DO NOTHING`, retries of the same logical operation produce `"identical"` outcome and **not** advance the counter or create duplicate snapshots, even if the retry succeeds at the database level.

---

## 6. Immutable Snapshot Constraints and Uniqueness Constraints (Mandatory Correction 4.8)

### 6.1 Table Definitions (PostgreSQL DDL)

```sql
-- version_counters: one row per canonical lineage
CREATE TABLE IF NOT EXISTS version_counters (
    lineage VARCHAR(64) PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0
);

-- snapshot_versions: append-only immutable snapshot history
CREATE TABLE IF NOT EXISTS snapshot_versions (
    lineage VARCHAR(64) NOT NULL,
    version INTEGER NOT NULL,
    snapshot_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    contract_version TEXT NOT NULL DEFAULT '1.0.0',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (lineage, version),
    CONSTRAINT fk_snapshot_versions_lineage
        FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT
);
```

### 6.2 Constraints and Their Purpose

| Constraint | Purpose | Enforced By |
|------------|---------|-------------|
| `version_counters.lineage PK` | Guarantees exactly one counter row per lineage. | PostgreSQL primary key. |
| `snapshot_versions.(lineage, version) PK` | Guarantees one snapshot per lineage-version pair. | PostgreSQL composite primary key. |
| `snapshot_versions.content_hash NOT NULL` | Ensures every snapshot has a fingerprint; essential for A4 identical/conflict detection. | NOT NULL constraint. |
| `snapshot_versions.contract_version NOT NULL DEFAULT '1.0.0'` | Preserves D4.2 contract version; never null. | NOT NULL with default. |
| `snapshot_versions.created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP` | Audit metadata; informational only, never used for ordering per A4. | NOT NULL with default CURRENT_TIMESTAMP. |
| **Approved FK (A5-D3, 2026-12-27):** `FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT` | Prevents deleting a lineage counter while snapshots reference it; **referential integrity only, not a substitute for transactional allocation**. | PostgreSQL foreign key. |

### 6.3 Immutable Snapshot Enforcement

- **Direct `UPDATE`/`DELETE` on `snapshot_versions`** from application roles must be **revoked**. Only the `allocate_next()` function (running as `SECURITY DEFINER`) has the required privileges.
- **Append-only behavior:** Once a `snapshot_versions` row is committed, it must never be modified or deleted. The `ON CONFLICT DO NOTHING` pattern enforces that if a version already exists, the insert is silently skipped **without** advancing the counter (see 3.2).

### 6.3 Mutable vs. State Distinction

- **Mutable counter state:** `version_counters.version` — updated **only** through the approved `allocate_next()` transaction boundary. Direct `UPDATE`/`DELETE` from application roles is revoked.
- **Immutable snapshot history:** `snapshot_versions` rows — once inserted, never updated or deleted. Append-only.

---

## 7. Least-Privilege Backend Function Ownership and Execution Model (Mandatory Correction 4.6, 7)

### 7.1 Approved Security Model (A5-D1, 2026-12-27): `SECURITY DEFINER` with Hardened Pinned `search_path`

| Property | Approved requirement |
|----------|----------------------|
| **Function owner** | Dedicated, **non-login, least-privilege** role: `footyedge_allocator`. **No superuser and no `BYPASSRLS` owner; not `postgres`.** |
| **`search_path`** | **Hardened, pinned** at function creation (e.g., `SET search_path = public, pg_temp`); **all references schema-qualified** (`public.version_counters`, `public.snapshot_versions`). |
| **Caller privileges** | Application roles need only `EXECUTE` on `allocate_next()`; **no** direct `SELECT`/`INSERT`/`UPDATE` on `version_counters` or `snapshot_versions`. |
| **`PUBLIC` EXECUTE** | **Explicitly revoked**: `REVOKE EXECUTE ON FUNCTION allocate_next(...) FROM PUBLIC;` |
| **Approved backend role EXECUTE** | **Restricted `EXECUTE` grants** only to approved backend role(s), e.g. `GRANT EXECUTE ON FUNCTION allocate_next(...) TO footyedge_service;` |
| **Function owner privileges** | **Minimum privileges:** `GRANT SELECT, UPDATE ON version_counters TO footyedge_allocator;`<br>`GRANT INSERT ON snapshot_versions TO footyedge_allocator;`<br>**Do NOT grant** `UPDATE`/`DELETE` on `snapshot_versions` (immutable). |
| **Migration 006 reconciliation** | Conflicting `anon`/`authenticated` grants in `supabase_migrations/006_version_counters_and_snapshot_versions.sql` (sequence usage; `SELECT, UPDATE` on `version_counters`; `SELECT` on `snapshot_versions`) must be reconciled with approved D7 (2026-12-12), `A5-D1`, `A5-D2` before implementation. |

### 7.2 Function Creation Pattern (SQL)

```sql
-- 1. Create the least-privilege function-owner role
CREATE ROLE footyedge_allocator NOLOGIN;

-- 2. Grant minimal privileges to the role
GRANT CONNECT ON DATABASE footyedge TO footyedge_allocator;
GRANT USAGE ON SCHEMA public TO footyedge_allocator;
GRANT SELECT, UPDATE ON version_counters TO footyedge_allocator;
GRANT INSERT ON snapshot_versions TO footyedge_allocator;
-- DO NOT grant UPDATE/DELETE on snapshot_versions (immutable)

-- 3. Create the function with SECURITY DEFINER and pinned search_path
CREATE OR REPLACE FUNCTION allocate_next(
    lineage_in TEXT,
    snapshot_id_in TEXT,
    content_hash_in TEXT,
    OUT outcome TEXT,
    OUT allocated_version INTEGER,
    OUT existing_version INTEGER,
    OUT failure_reason TEXT
)
RETURNS RECORD
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
-- All table references schema-qualified; duplicate/conflict detection BEFORE counter increment persists (A5-D8)
DECLARE
    existing_row public.snapshot_versions%ROWTYPE;
    new_version INTEGER;
BEGIN
    IF lineage_in NOT IN ('prediction_snapshot', 'model_value_bet_snapshot') THEN
        outcome := 'rejected';
        failure_reason := 'invalid_identity';
        RETURN;
    END IF;

    -- Detect identity reuse BEFORE any counter increment can persist.
    SELECT s.* INTO existing_row
    FROM public.snapshot_versions AS s
    WHERE s.lineage = lineage_in AND s.snapshot_id = snapshot_id_in
    ORDER BY s.version DESC
    LIMIT 1;

    IF FOUND THEN
        existing_version := existing_row.version;
        IF existing_row.content_hash = content_hash_in THEN
            outcome := 'identical';
            failure_reason := NULL;
        ELSE
            outcome := 'conflicting';
            failure_reason := 'content_hash_conflict';
        END IF;
        RETURN;
    END IF;

    -- Lock the lineage counter row (initialize at 0 for a new lineage), then
    -- increment exactly once for a genuinely new logical snapshot.
    INSERT INTO public.version_counters (lineage, version)
    VALUES (lineage_in, 0)
    ON CONFLICT (lineage) DO NOTHING;
    SELECT vc.version INTO new_version
    FROM public.version_counters AS vc
    WHERE vc.lineage = lineage_in
    FOR UPDATE;
    UPDATE public.version_counters
    SET version = new_version + 1
    WHERE lineage = lineage_in;
    new_version := new_version + 1;

    INSERT INTO public.snapshot_versions (lineage, version, snapshot_id, content_hash, contract_version, created_at)
    VALUES (lineage_in, new_version, snapshot_id_in, content_hash_in, '1.0.0', CURRENT_TIMESTAMP)
    ON CONFLICT (lineage, version) DO NOTHING;

    outcome := 'created';
    allocated_version := new_version;
    existing_version := NULL;
    failure_reason := NULL;
END;
$$;
```

**Note:** The exact PL/pgSQL logic for detecting whether the `ON CONFLICT DO NOTHING` inserted a new row or skipped is implementation-detail; the contract specifies the *behavioral outcomes* (see Section 3.2), not the exact SQL foraging mechanism. The function body must implement the detection logic described in 3.2.

### 7.3 RLS Treatment (A5-D2 Approved 2026-12-27)

**Approved decision:** **RLS remains enabled** on `version_counters` and `snapshot_versions` with **explicit least-privilege policies**. Disabling RLS is **not approved**. This is an approved architectural decision, **not** a `CLOSED—VERIFIED` implementation gate.

**Required pre-implementation documentation:**
- **Table ownership** (which role owns `version_counters` and `snapshot_versions`) vs. **function ownership** (`footyedge_allocator`).
- **RLS bypass considerations:** With `SECURITY DEFINER`, RLS is evaluated as the function owner's role; document explicitly that the function owner is subject to RLS and why no `BYPASSRLS` or RLS bypass is relied upon before granting `EXECUTE`.
- **`FORCE ROW LEVEL SECURITY` requirements:** Because a table owner is otherwise exempt from RLS, document whether `FORCE ROW LEVEL SECURITY` is required on both tables so ownership does not create a silent bypass, consistent with approved D7 (2026-12-12).
- Concrete policies and negative RLS tests remain pre-implementation deliverables.

### 7.4 Protection Against Object-Shadowing

- The hardened pinned `search_path` ensures that unqualified table references resolve in `public` schema only.
- **All table references in the function body must be schema-qualified** (`public.version_counters`, `public.snapshot_versions`) in addition to the pinned `search_path`.
- No other schema that the caller might have in their `search_path` should contain tables with these names.

---

## 8. Existing Application Write-Path Integration Map (Mandatory Correction 4.11)

### 8.1 Mapping Table

| Application Path | Logical Entity | Canonical Identity | Lineage | Counter Scope | Allocation Owner | Persistence Owner | Retry Behaviour |
|-----------------|---------------|-------------------|---------|---------------|------------------|-------------------|-----------------|
| `prediction_pipeline.run_pipeline()` | New prediction/value-bet | `(lineage, version, snapshot_id)` | `prediction_snapshot` or `model_value_bet_snapshot` | Lineage-scoped (1 per lineage per run) | `allocate_next()` called from pipeline | Pipeline transaction (same DB txn) | Idempotent if same `(lineage, snapshot_id, content_hash)` returns `"identical"`; counter not advanced. |
| `ledger/adapters.record_recommendation()` | Recommendation record | `(lineage, version, snapshot_id)` | Same as above | Same | `allocate_next()` called from adapter | Adapter transaction | Same idempotency rules; ledger records an existing recommendation does **NOT** allocate a new prediction version. |
| `event_identity_idempotency.idempotency_guard()` | Event record | D5 identity (`event_identity_id` or `(domain, event_key)`) | N/A (orthogonal to snapshot versioning) | N/A | Not applicable (no version allocation) | Not applicable | Returns `"first"`, `"duplicate"`, `"conflicting"`, `"invalid"`, `"reject"` — does **not** advance FootyEdge snapshot counter. |

### 8.2 Key Constraints (Reiterate)

- **Do not allocate a new prediction version merely because the ledger records an existing recommendation.** The ledger and prediction pipeline have separate version scopes.
- **Do not assign independent versions to two representations of the same logical snapshot.** The `(lineage, snapshot_id, content_hash)` idempotency key prevents this.
- **Do not assume every row inserted by the prediction pipeline requires a new version.** If the same `(lineage, snapshot_id, content_hash)` is being inserted, `allocate_next()` returns `"identical"` and the counter is not advanced.

### 8.3 Distinguishing New vs. Already-Accepted Snapshot

| `allocate_next()` Return | Pipeline Action |
|-------------------------|-----------------|
| `outcome = "created"`, `allocated_version = N` (new) | Insert new row with version `N` into the domain table. |
| `outcome = "identical"`, `existing_version = N` (already exists) | Skip insert or mark the existing record `N` as the accepted version; do **not** allocate a new version. |

---

## 9. Test and Acceptance Criteria (Mandatory Correction 4.12)

### 9.1 Test Matrix (20 Tests)

| # | Test Category | Preconditions | Operation | Expected DB State | Expected Return/Result | Failure Condition |
|---|--------------|---------------|-----------|-------------------|------------------------|-------------------|
| 1 | Concurrent first allocation | Two sessions simultaneously call `allocate_next('prediction_snapshot', 'snap_A', 'hash_X')` | Both enter `SELECT ... FOR UPDATE` / upsert | One gets version 1, other gets version 2; both `snapshot_versions` rows persisted | Session 1: `outcome = "created"`, `allocated_version = 1` <br> Session 2: `outcome = "created"`, `allocated_version = 2` | Counter lost; both sessions got version 1 (monotonicity violation). |
| 2 | Concurrent allocation within existing counter scope | `version_counters` has `lineage = 'prediction_snapshot', version = 5` | Two sessions call `allocate_next()` concurrently | One gets version 6, other gets version 7; both rows persisted | Version gap or lost update. |
| 3 | Independent entity-level counter scopes | `version_counters` has rows for both lineages at their current versions | Call `allocate_next('prediction_snapshot')` and `allocate_next('model_value_bet_snapshot')` concurrently | Prediction gets version N+1; value-bet gets version M+1; no cross-contamination | Cross-lineage counter corruption. |
| 4 | Exact duplicate logical-operation retry | `snapshot_versions` has `(lineage, version, snapshot_id, content_hash)` already present | Call `allocate_next(lineage, snapshot_id, content_hash)` | `outcome = "identical"`, `existing_version = N`, **counter NOT advanced** | Counter advanced despite duplicate — idempotency violation. |
| 5 | Conflicting content for existing logical identity | `snapshot_versions` has `(lineage, version, snapshot_id, hash_A)` | Call `allocate_next(lineage, snapshot_id, hash_B)` where `hash_B ≠ hash_A` | `outcome = "conflicting"`, `existing_version = N`, **counter NOT advanced** | Counter advanced despite conflict — fail-closed violation. |
| 6 | Failure after allocation but before snapshot persistence | Transaction: `allocate_next()` allocates version N, error before `INSERT INTO snapshot_versions` commits | `ROLLBACK` | `version_counters` reverted to pre-transaction value; no `snapshot_versions` row for version N | Snapshot "leaked" without durable record. |
| 7 | Failure after snapshot persistence but before domain persistence | `allocate_next()` allocates version N and inserts `snapshot_versions`, error before domain insert commits | `ROLLBACK` | `snapshot_versions` row for version N **rolled back** (not persisted); `version_counters` reverted | Snapshot persisted but domain write failed; partial state left. |
| 8 | Complete transaction rollback | Full transaction (allocate + snapshot + domain) fails at any point | `ROLLBACK` | All state reverted to pre-transaction version; no persistent side effects | Incomplete rollback leaves partial state. |
| 9 | Serialization failure and bounded whole-operation retry | Two concurrent transactions under `SERIALIZABLE` both attempt `allocate_next()` | One retries after `serialization_failure`; max 3 attempts | After retries, successful commit with correct version, or `outcome = "rejected"`, `failure_reason = "serialization_exhausted"` | Indefinite retries; no bound on attempts. |
| 10 | Unverified provider result preserving accepted state | `compare_provider_result()` returns `"unverified"` | No `allocate_next()` call or returns without advancing state | Version counter unchanged; accepted snapshot state preserved | Unverified result incorrectly advanced counter. |
| 11 | Conflicting provider result preserving accepted state | `compare_provider_result()` returns `"conflicting"` | No `allocate_next()` call or returns without advancing state | Version counter unchanged; accepted snapshot state preserved | Conflicting result incorrectly advanced counter. |
| 12 | Identical provider result producing true no-op | `compare_provider_result()` returns `"identical"`; same `(lineage, snapshot_id, content_hash)` | `allocate_next()` called; returns `"identical"`, existing version, counter not advanced | Version counter unchanged; no new snapshot row | No-op incorrectly treated as creation. |
| 13 | Direct table privilege-negative tests | Application role with only `EXECUTE` on `allocate_next()` | Attempt `SELECT version FROM version_counters` or `INSERT INTO snapshot_versions ...` | Permission denied (SQL error) | Role could bypass allocator via direct table access. |
| 14 | Function EXECUTE privilege-negative tests | Role without `EXECUTE` on `allocate_next()` | Attempt `SELECT allocate_next(...)` | Permission denied | Role bypasses allocator via function execution. |
| 15 | RLS behaviour under selected security model | `allocate_next()` with `SECURITY DEFINER`; RLS enabled/disabled on tables | Execute as different roles; verify RLS policies apply correctly | RLS policies evaluated consistently; no unexpected row exposure | RLS misconfiguration allows unauthorized row access. |
| 16 | Immutable snapshot enforcement | `snapshot_versions` rows exist; application attempts `UPDATE` or `DELETE` | Attempt direct UPDATE/DELETE on `snapshot_versions` | Operation blocked (no privilege) | Snapshot mutable via direct DB writes — append-only violation. |
| 17 | D4.2 identity and fingerprint preservation | `snapshot_versions` created with D4.2 `content_hash`; validation later | Verify `content_hash` matches D4.2 semantic payload fingerprint | `content_hash` validated against D4.2 rules; explanation fields excluded | `content_hash` includes explanation fields or deviates from D4.2. |
| 18 | D5 event identity and fingerprint separation | `EventRecord` with D5 fingerprint; `snapshot_versions.content_hash` distinct | Compare D5 fingerprint vs. snapshot `content_hash` | Distinct semantics preserved; not interchangeable | Fingerprints conflated or treated as same. |
| 19 | Regression tests for all affected application write paths | `prediction_pipeline`, `ledger/adapters`, `event_identity_idempotency` | Run full test suite; verify no regressions | All existing tests pass; no new failures | Regression in any write path. |
| 20 | Lineage isolation test | `allocate_next('prediction_snapshot')` and `allocate_next('model_value_bet_snapshot')` called concurrently many times | Each lineage's counter advances independently; no cross-contamination | Each lineage's counter advances by exactly 1 per call; no cross-lineage interference | Counter cross-contamination between lineages. |

**For every test**, the following must be defined:
- **Preconditions** (DB state, caller privileges, isolation level).
- **Operation** (exact SQL or function call).
- **Expected database state** (counter values, row presence).
- **Expected return/result** (outcome, version, failure_reason).
- **Failure condition** (what constitutes a test failure). 

**Implementation status (2026-12-28):** Matrix #1–#20 are implemented and **green (20/20)** in `tests/test_verification_matrix_db.py` against isolated local PostgreSQL (`A5_TEST_DBNAME`, default `a5_verify`), per the approved A5-D8 "duplicate/conflict detected and handled *before* any counter increment" behaviour (rows #1/#2 reflect real first-version allocation / no-lost-update under the `allocate_next()` lock, not separate increment-first semantics). #19 (regression) is satisfied by the 180-test affected-suite run. This is local evidence only — **not** `CLOSED—VERIFIED`.

### 9.2 Acceptance Criteria for the Specification

The specification documentation revision is complete only when:
- The entire contract is internally consistent.
- End-to-end transaction atomicity is explicitly defined.
- A4 entity-level counter scope is preserved.
- Concurrent first-row initialization is addressed.
- Exact retries and conflicting retries have distinct, correct outcomes.
- Provider tokens and local snapshot counters are not conflated.
- Security ownership, grants, search path and RLS are properly specified.
- D4.2 and D5 semantics remain intact.
- All affected application write paths have an explicit allocation/persistence mapping.
- The verification matrix tests the actual guarantees.
- Implementation and production authorization gates remain intact.
- Approved architectural decisions (2026-12-27, all eight) are distinguished from `CLOSED—VERIFIED` implementation gates (Section 10).

---

## 10. Owner Decisions (All Eight Approved 2026-12-27)

Owner approval received **2026-12-27** for `A5-D1`..`A5-D8`. These are **approved architectural decisions**, **not** `CLOSED—VERIFIED` implementation gates. Original approved **D7** (2026-12-12, restricted public/client access and least-privilege backend access) is preserved and distinct from **`A5-D7`**.

| ID | Decision | Status (approval date) | Approved terms / corrected conditions |
|----|----------|------------------------|---------------------------------------|
| **A5-D1** | Function security mode and dedicated function-owner role | `APPROVED — ARCHITECTURAL` (2026-12-27) | `SECURITY DEFINER` + dedicated non-login least-privilege owner (`footyedge_allocator`); hardened pinned `search_path`, schema-qualified references, minimum privileges, restricted `EXECUTE` grants; **no superuser or `BYPASSRLS` owner** (§7.1, §7.2). |
| **A5-D2** | RLS treatment | `APPROVED — ARCHITECTURAL` (2026-12-27) | **RLS remains enabled** with explicit least-privilege policies; document table ownership, function ownership, RLS bypass considerations and `FORCE ROW LEVEL SECURITY` requirements before implementation (§7.3). |
| **A5-D3** | Foreign-key choice | `APPROVED — ARCHITECTURAL` (2026-12-27) | `FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT`; referential integrity only, not a substitute for transactional allocation (§6.1, §6.2). |
| **A5-D4** | Bounded serialization retry policy | `APPROVED — ARCHITECTURAL` (2026-12-27) | Application-owned whole-transaction retry, **max 3 attempts total**, **bounded exponential backoff with jitter**; retry **only** `40001` and `40P01`; **do not auto-retry** `40002`, `23505`, `40003` without state reconciliation (§5.2). |
| **A5-D5** | Snapshot-ID provenance | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Application-generated, stable snapshot-instance identifiers**; prediction `snapshot_id`, model value-bet `value_bet_id`; typed identities not interchangeable; generated once per new logical snapshot and retained across retries; allocator receives established identity and does not generate or replace it; D4.2 `content_hash` vs. D5 event fingerprint separation preserved (§2.2). |
| **A5-D6** | Complete entity-level counter scope | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Lineage-scoped integer counters**; complete scope `prediction_snapshot` + `model_value_bet_snapshot`; counter key `lineage`; **no `entity_id` in counter PK**; **no delimiter-concatenated composite keys**; independent monotonic counters per lineage; preserve `A5-D3` FK; provider opaque tokens are not FootyEdge counters (§2.1–§2.2). |
| **A5-D7** | Exact transaction-owning backend boundary (distinct from original approved **D7**, 2026-12-12) | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Pattern 1:** allocation, snapshot persistence, and domain writing in the **same caller-owned PostgreSQL transaction and connection**; domain-write failure rolls back allocation and snapshot persistence; **no independent Supabase write after allocation** (§4.1). |
| **A5-D8** | Idempotency key and duplicate/conflict semantics | `APPROVED — ARCHITECTURAL` (2026-12-27) | Key `(lineage, snapshot_id, content_hash)`; **duplicate/conflict detection before any counter increment can persist**; identical requests return existing accepted reference; conflicting reuse fails closed; legitimate new snapshot identities remain possible; preserve D4.2/D5 fingerprint separation; no `UNIQUE (lineage, snapshot_id)` or `UNIQUE (lineage, snapshot_id, content_hash)` (§2.4, §3.1–§3.3). |

**No decision is marked `CLOSED—VERIFIED`.** All eight `A5-D1`..`A5-D8` are `APPROVED — ARCHITECTURAL` (2026-12-27); production and Git no-go conditions (§12) remain in force.

---

## 11. Authorization Boundary

**Authorized (local scope only):** local application code, local SQL/migration files, necessary local dependency changes for PostgreSQL integration, isolated local PostgreSQL setup/testing, and local automated tests/verification.

**Not authorized:** staging/production access or DB modification, live/shared Supabase migrations, deployments, settlement writes, secrets/credentials/external config, and all Git operations. All existing dirty, staged, untracked, and ignored files must be preserved.

**Documentation files updated in this 2026-12-27 approval-recording milestone:** `docs/PHASE_17L_A5_IMPLEMENTATION_SPEC.md`, `A5_TRANSACTION_PRIVILEGE_CONTRACT.md`, `docs/PHASE_17L_A5_OWNER_DECISION_REGISTER.md`.

---

## 12. Final Status

**A5 Stage 1 Implementation Specification: IMPLEMENTATION AUTHORIZED (LOCAL ONLY) — all eight owner decisions approved architecturally; no `CLOSED—VERIFIED` implementation gate**

Owner approval received **2026-12-27** for `A5-D1`..`A5-D8` with the corrected technical conditions in Section 10, §5.2, §6, §7, §3 and §4.1. Original approved **D7** (2026-12-12, restricted public/client access and least-privilege backend access) is preserved and distinct from **`A5-D7`** (2026-12-27, Pattern 1). SQLSTATE classifications, hardened `SECURITY DEFINER` / RLS requirements, application-generated stable snapshot-instance identifiers (`A5-D5`), and complete lineage-scoped counter key (`A5-D6`) are recorded.

**Implementation status (local only, 2026-12-28) — NOT `CLOSED—VERIFIED`:**
- Production Pattern-1 module `prediction_persistence.py`: `execute_with_retry` (A5-D4 application-owned whole-transaction retry: fresh connection per attempt, retry only SQLSTATE `40001`/`40P01`, max 3 attempts, bounded exponential backoff + jitter, exhaustion → rejected/`serialization_exhausted`) and `persist_prediction` (A+B+C and, when a value bet is present, A2+B2+C2 in ONE caller-owned transaction; any C/gate failure rolls the whole transaction back — A5-D7).
- A5-D5 deterministic identity builders (`build_prediction_snapshot_id`, `build_value_bet_snapshot_id`) in `snapshots.py`.
- A5-D7 Pattern-1 branch wired into `prediction_pipeline.run_pipeline()`, gated by `A5_PIPELINE_DSN`; when unset the pre-A5 legacy independent-write path runs unchanged (no default runtime change).
- Verification Matrix #1–#20 implemented and **green (20/20)** against isolated local PostgreSQL; a new `tests/test_pipeline_pattern1_integration.py` (5 tests) exercises the full Pattern-1 write path against a `006`+`007`+legacy-schema DB (committed A+B+C atomically, FK-rollback of the whole transaction on domain failure, `unverified` fail-closed before allocation, `identical` no-op with no duplicate row, and a `40001` retry then success). Affected-suite regression **180 passed**.
- Isolation evidence: verification ran against a local cluster (socket `/tmp/opencode/a5_pgsock`, port `55433`, local data dir `/tmp/opencode/a5_pgdata`) and databases `a5_verify` / `a5_pattern1` — not staging/production. Migrations `006`/`007` applied clean; `footyedge_allocator` is `NOLOGIN`/`NOBYPASSRLS`/non-superuser; `allocate_next` is `SECURITY DEFINER` with pinned `search_path`; RLS enabled + `FORCE` on `version_counters`/`snapshot_versions`.

**Known integration gaps requiring owner decision before any production cutover:**
- **A5-D7 production cutover is a deployment decision (out of local scope):** pointing `A5_PIPELINE_DSN` at the live Supabase Postgres, and granting the pipeline role `INSERT`/`SELECT` on `predictions`/`value_bets`/`matches` plus `EXECUTE` on `public.allocate_next`, is a live-DB change. Until then the pipeline default remains the legacy path.
- **Provider-trust classification is not yet wired to A5-T3:** the pipeline branch currently passes `provider_outcome="verified"`; the A5-T3 unverified/conflicting gate mechanism itself is implemented and tested (Matrix #10/#11, Pattern-1 #3), but mapping the model provider's actual classification into `provider_outcome` is a follow-up requiring owner direction.

**Still remaining before production authorization:**
1. Exact approved wording/dates for earlier decisions pending recovery of `docs/PHASE_17L_8_DECISION_CLOSURE_REGISTER.md`, `docs/PHASE_17L_OUTSTANDING_ARCHITECTURE_DECISION_BRIEFS.md`, and Phase 17L.1–17L.6 architecture documents.
2. Reconciliation of migration 006 conflicting `anon`/`authenticated` grants with approved D7 (2026-12-12), `A5-D1`, `A5-D2`.
3. Documentation of table ownership, function ownership, RLS bypass considerations, and `FORCE ROW LEVEL SECURITY` requirements under `A5-D2`.
4. ~~Proof that test PostgreSQL target is isolated local and cannot point to staging/production.~~ Evidence recorded above (local socket/data dir/port; `a5_verify`/`a5_pattern1`).
5. ~~Completion of all seven Phase 1 checklists / Verification Matrix #1–#20 (all green against isolated local PostgreSQL).~~ Matrix #1–#20 **green (20/20)** on isolated PG; Pattern-1 integration + 180-test regression green. **No `CLOSED—VERIFIED` implementation gate recorded.**

**Production authorization requires:** pre-implementation security documentation and all seven Phase 1 checklists green. **No-go conditions remain in force for staging/production and Git.** Offline artifacts are not proof of PostgreSQL atomicity or `CLOSED—VERIFIED` status.