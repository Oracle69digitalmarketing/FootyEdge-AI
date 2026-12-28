# Phase 17L — A5 Transaction and Privilege Contract

## Revision History

| Version | Date | Author | Description |
|---------|------|--------|-------------|
| 1.0 | 2026-12-25 | Phase 17L Working Group | Initial revision based on A4 completion (30/30 tests passing) and technical assessment. |
| 1.1 | 2026-12-27 | Phase 17L Working Group | Record owner approvals for `A5-D1`, `A5-D2`, `A5-D3`, `A5-D4`, `A5-D7`, `A5-D8`; correct SQLSTATE classification; harden SECURITY DEFINER and RLS requirements; resolve D7 vs. A5-D7 naming collision; keep `A5-D5`/`A5-D6` `BLOCKED BY EVIDENCE`. Documentation only. |
| 1.2 | 2026-12-27 | Phase 17L Working Group | Record owner approvals for `A5-D5` (application-generated stable snapshot-instance identifiers; prediction `snapshot_id`, model value-bet `value_bet_id`; typed identities not interchangeable; lineage-only allocator) and `A5-D6` (lineage-scoped integer counters with complete scope `prediction_snapshot` + `model_value_bet_snapshot`; no `entity_id` in counter PK; no delimiter-concatenated composite keys); authorize local implementation and isolated PostgreSQL verification only. |

---

## 1. Introduction

This document defines the A5 transaction and privilege contract for Phase 17L. It reconciles approved Phase 17L architectural decisions (A1, A4, D1, D4, D5, A5, A13) with A5 atomic transaction and backend privilege requirements. All eight A5 decisions (`A5-D1`..`A5-D8`) are approved architecturally (2026-12-27); local implementation and isolated PostgreSQL verification are authorized while production and Git no-go gates remain in force.

**Status label conventions:**
- `APPROVED — ARCHITECTURAL` — Owner-approved decision (2026-12-27 for `A5-D1`..`A5-D8`) authorizing local implementation and isolated PostgreSQL verification; **not** a `CLOSED—VERIFIED` implementation gate.
- `APPROVED — REPOSITORY TRACEABILITY GAP` — Previously approved decision (including original **D7**, approved 2026-12-12, restricted public/client access and least-privilege backend access) whose exact wording/date is not recorded in an inspectable repository file; approval preserved, not reopened.
- `CLOSED—VERIFIED` — Reserved for completed and verified implementation gates; **no A5 decision is in this state**.
- `PROPOSED — NOT APPROVED` — Design recommendation under review.
- `OPEN — OWNER DECISION REQUIRED` — Decision not yet resolved; explicit owner approval needed.
- `BLOCKED BY EVIDENCE` — Cannot proceed without additional canonical evidence; no A5 decision is currently in this state.
- `CONDITIONALLY READY` — All prerequisites met for this step; awaiting next gate.
- `NOT AUTHORIZED FOR IMPLEMENTATION` — Action (e.g., staging/production changes or Git operations) cannot proceed until prerequisite is satisfied.

**Naming collision resolution:** Original approved **D7** (2026-12-12, restricted public/client access and least-privilege backend access) is never overwritten or renamed. The A5 transaction-owning backend boundary decision is **`A5-D7`** (Pattern 1, approved 2026-12-27).

---

## 2. End-to-End Transaction Atomicity (Mandatory Correction 4.1)

### 2.1 Transaction Boundaries

The contract must distinguish three distinct atomic operations that together form a logical write:

| Operation | Description | Transaction Owner |
|-----------|-------------|-------------------|
| **A. Atomic version allocation** | `SELECT ... FOR UPDATE` on `version_counters`, increment counter, prepare new version number. | Allocator backend function (`allocate_next()`). |
| **B. Atomic snapshot registry persistence** | `INSERT INTO snapshot_versions ... ON CONFLICT (lineage, version) DO NOTHING` — persists the immutable snapshot record with allocated version, snapshot_id, content_hash. | Allocator backend function (same transaction as A). |
| **C. Atomic domain record persistence** | Insert of the corresponding domain record (e.g., `predictions`, `value_bets`, ledger recommendation) referencing the allocated lineage, version, and snapshot_id. | Application write path (e.g., `prediction_pipeline`, `ledger/adapters`), but **within the same PostgreSQL transaction** as A and B. |

### 2.2 Logical Write Atomicity

A successful allocation followed by a failed prediction/value-bet/ledger write **must not** leave an accepted snapshot allocation that falsely represents a completed logical operation.

**Transaction architecture (A5-D7 approved 2026-12-27):** The complete logical write is atomic via **Pattern 1** only:

| Pattern | Description | Status |
|---------|-------------|--------|
| **Pattern 1 — Single backend database function in same caller-owned transaction** | One `SECURITY DEFINER` function (`allocate_next()`) performs steps A and B (allocation + snapshot persistence) inside a PostgreSQL transaction. The calling application then performs step C (domain record write) within the **same caller-owned PostgreSQL transaction and connection** (e.g., via `db_connection.transaction()`). Domain-write failure rolls back allocation and snapshot persistence. | ✅ `APPROVED — ARCHITECTURAL` (2026-12-27, A5-D7; not `CLOSED—VERIFIED`) |
| **Pattern 2 — Transaction-owning backend operation** | Not selected. | Not approved |

**Not authorized:** A standalone allocator call followed by an independent Supabase or ledger write sharing no transaction boundary; no independent Supabase write after allocation. The contract explicitly requires steps A+B+C in one transaction.

### 2.3 Transaction Owner

The **caller-owned transaction and connection** is the transaction owner under approved Pattern 1 (`A5-D7`, 2026-12-27). It guarantees that either all three steps commit or none do. No "success" status for allocation/snapshot persistence may be returned unless the enclosing transaction also commits the domain write.

---

## 3. Counter Scope (Mandatory Correction 4.2)

### 3.1 Lineage-Scoped Counters

The complete counter scope is the **canonical snapshot lineage**, not a broad global counter or finer entity scope (`A5-D6`, approved 2026-12-27). Two separate lineages have independent counters:

| Lineage | Identity Scope | Counter Key |
|---------|---------------|-------------|
| `prediction_snapshot` (`LINEAGE_PREDICTION`) | `(snapshot_id, snapshot_version)` per D4.2 | `lineage` = `"prediction_snapshot"` |
| `model_value_bet_snapshot` (`LINEAGE_VALUE_BET`) | `(value_bet_id, value_bet_snapshot_version)` per D4.2 | `lineage` = `"model_value_bet_snapshot"` |

### 3.2 Mapping Storage Identity to Allocator Counter Key

- The allocator's `version_counters` table key is `lineage` (VARCHAR).
- The `snapshot_versions` table stores `(lineage, version, snapshot_id, content_hash)`.
- **Identity preservation (`A5-D5`, approved 2026-12-27):** Application-generated stable snapshot-instance identifiers are established once per new logical snapshot and retained across retries; the allocator receives and never generates or replaces them. D4.2 snapshot identity is `(snapshot_id, snapshot_version)` for predictions and `(value_bet_id, value_bet_snapshot_version)` for value-bets; typed identities must not be interchanged. The allocator's counter (`version`) is the `snapshot_version` / `value_bet_snapshot_version` component. The stable identifier is supplied by the caller as the `snapshot_id` parameter to `allocate_next(lineage, snapshot_id, content_hash)` (stored in `snapshot_versions.snapshot_id`, carrying `snapshot_id` for predictions and `value_bet_id` for value-bets).
- **Contamination prevention:** Separate lineage rows in `version_counters` cannot interact. A `SELECT ... FOR UPDATE` on `lineage = 'prediction_snapshot'` cannot affect `lineage = 'model_value_bet_snapshot'`. This is enforced by the primary key `lineage` on `version_counters` and the composite primary key `(lineage, version)` on `snapshot_versions`.

### 3.3 Counter Initialization for New Lineages

Concurrent first-row allocation must safely initialize a new counter scope. The approved mechanism:

1. `SELECT version FROM version_counters WHERE lineage = $1 FOR UPDATE;` — locks the row if it exists.
2. If no row returned (first allocation ever for this lineage):
   - `INSERT INTO version_counters (lineage, version) VALUES ($1, 1);` — atomic insert.
   - `ON CONFLICT` (if another transaction inserts simultaneously) — the first INSERT wins; the competing transaction retries the SELECT.
3. If row returned with version `N`:
   - `UPDATE version_counters SET version = N + 1 WHERE lineage = $1;` — incremented by 1.

**PostgreSQL mechanism:** `INSERT ... ON CONFLICT (lineage) DO UPDATE SET version = version + 1 RETURNING version;` or the `SELECT ... FOR UPDATE` + `INSERT / UPDATE` pattern above. The contract evaluates **atomic insert/upsert with correct conflict handling** as the recommended approach over `SELECT FOR UPDATE` alone (which does not lock a non-existent row).

### 3.4 Idempotency and Conflict Semantics (Connected to 4.3)

| Condition | Required Outcome |
|-----------|-----------------|
| New logical snapshot | Allocate and persist a new version. |
| Exact retry of the same logical operation | Return the existing accepted result **without advancing the counter**. |
| Same logical identity with different semantic content | Fail closed — do not advance counter; return `"conflicting"`. |
| Same lineage/version with different immutable content | Fail closed — do not advance counter; return `"conflicting"`. |
| Snapshot persistence failure | Roll back the complete logical transaction (allocation + snapshot + domain). |
| Domain write failure | Roll back allocation and snapshot persistence. |
| Unverified provider result | Do not advance accepted snapshot state. |
| Conflicting provider result | Do not advance accepted snapshot state. |
| Identical accepted provider result | No-op — return existing version, counter unchanged. |

**Idempotency key:** Not `(lineage, snapshot_id)` alone (insufficient per approved identity contract). The idempotency key must incorporate the **full D4.2 snapshot identity** plus the **content fingerprint**. Specifically: `(lineage, snapshot_id, content_hash)`. This reconciles with the approved identity contract that snapshot identity includes the content_hash fingerprint (D4.2).

**"ON CONFLICT DO NOTHING" must not be treated as proof of successful persistence or conflict resolution.** The function must detect:
- **Row inserted:** `CTID` or rowcount indicates a new row.
- **Existing exact duplicate:** Row already present with matching `content_hash` → return `"identical"` (no-op, counter unchanged).
- **Content conflict:** Row already present with **different** `content_hash` → return `"conflicting"`; counter **must not** advance.

The contract must never allow the counter to advance while silently skipping the corresponding snapshot record.

---

## 4. Correct Idempotency and Conflict Semantics (Mandatory Correction 4.3)

### 4.1 Duplicate Logical-Operation Retry

**Incorrect existing rule:** An exact duplicate snapshot request must allocate version N+1.

**Correct rule:** An exact duplicate logical operation returns the existing accepted result **without advancing the counter**. The counter only advances for new logical snapshots.

### 4.2 Idempotency Key

The idempotency key for a logical operation is `(lineage, snapshot_id, content_hash)`. This incorporates the approved D4.2 snapshot identity (which includes content_hash as the fingerprint of the semantic payload). Do not assume `(lineage, snapshot_id)` alone is sufficient.

### 4.3 "ON CONFLICT DO NOTHING" Semantics

- **Row inserted:** `INSERT` affected 1 row (new version).
- **Existing exact duplicate:** `INSERT ... ON CONFLICT (lineage, version) DO NOTHING` affected 0 rows, AND the existing row's `content_hash` matches the incoming hash → return `"identical"`, counter **not** advanced.
- **Content conflict:** `INSERT ... ON CONFLICT DO NOTHING` affected 0 rows, AND the existing row's `content_hash` **differs** → return `"conflicting"`; counter **not** advanced.

**The contract must never allow the counter to advance while silently skipping the corresponding snapshot record.** If the `INSERT ON CONFLICT DO NOTHING` inserts a new row, the counter has already been incremented in the same transaction — this is correct. If the `INSERT ON CONFLICT DO NOTHING` skips (row exists), the counter must NOT have been incremented for a new snapshot — it should have been incremented only for truly new snapshots.

---

## 5. Stable Allocator/backend Result Contract (Mandatory Correction 4.4)

### 5.1 Result Structure

A stable result structure returned by `allocate_next()` (or equivalent backend function) contains:

| Field | Type | Description |
|-------|------|-------------|
| `outcome` | `TEXT` | One of: `"created"`, `"identical"`, `"conflicting"`, `"rejected"` |
| `lineage` | `TEXT` | Canonical lineage (`"prediction_snapshot"` or `"model_value_bet_snapshot"`). |
| `snapshot_identity` | `TEXT` | The `snapshot_id` supplied by the caller. |
| `allocated_version` | `INTEGER` | The version number allocated (1-based). `NULL` if outcome is not `"created"`. |
| `existing_version` | `INTEGER` | The existing version number for `"identical"` or `"conflicting"` outcomes. `NULL` if outcome is `"created"`. |
| `content_hash` | `TEXT` | The content fingerprint (SHA-256). |
| `contract_version` | `TEXT` | D4.2 `CONTRACT_VERSION` = `"1.0.0"`. |
| `failure_reason` | `TEXT` | Machine-readable reason if outcome is not `"created"` (e.g., `"duplicate"`, `"conflict"`, `"unverified"`, `"serialization_exhausted"`). |

### 5.2 Result Semantics

- A **successful return** (`outcome = "created"`) means the **complete transaction has committed**, not merely that a counter was tentatively incremented.
- If the operation runs inside a larger transaction, the result is **provisional** until the enclosing transaction commits. On rollback, the caller must treat the result as though `"created"` never occurred.
- **Outcome `"identical"`**: The logical operation is an exact retry; the existing version is returned; the counter is **not** advanced.
- **Outcome `"conflicting"`**: Same lineage/version with different content; the existing version is returned; the counter is **not** advanced.
- **Outcome `"rejected"`**: Provider result comparison returned `"unverified"` or `"conflicting"`; the accepted snapshot state is not advanced.

---

## 6. PostgreSQL Retry Semantics (Mandatory Correction 4.5)

### 6.1 Retry Responsibility

**Do not claim** that a PostgreSQL function can independently retry the caller's entire transaction after a serialization failure at commit.

**Retry-owning layer:** The **application-level caller** (or backend service transaction manager) is responsible for retrying the complete logical operation (allocation + snapshot persistence + domain write) after a serialization failure.

### 6.2 Retryable SQLSTATE Errors (Corrected — Approved 2026-12-27 under A5-D4)

**Corrected classification** (PostgreSQL Appendix A / §13.5): only `40001` and `40P01` are automatically retryable as whole-transaction failures. Prior contract text mislabeled `40002` as `deadlock_dected` and `40P01` as `invalid_cursor`; those labels are corrected here.

| sqlstate | Correct condition name | Automatic whole-transaction retry? |
|----------|------------------------|------------------------------------|
| `40001` | `serialization_failure` — concurrent transaction conflict under `SERIALIZABLE` isolation. | **Yes** — retry the complete logical operation (A+B+C). |
| `40P01` | `deadlock_detected` — lock conflict between concurrent transactions. | **Yes** — retry the complete logical operation (A+B+C). |
| `40002` | `transaction_integrity_constraint_violation` — **not** a deadlock. | **No** — do not automatically retry without state reconciliation. |
| `23505` | `unique_violation`. | **No** — do not automatically retry without state reconciliation. |
| `40003` | `statement_completion_unknown` — commit outcome indeterminate. | **No** — do not automatically retry without state reconciliation. |

`invalid_cursor` is **not** a Class 40 condition and is removed from the retry set. Retry ownership is the **application-level caller** (or backend service transaction manager), never the PostgreSQL function.

### 6.3 Bounded Retry Count and Backoff (Approved 2026-12-27 under A5-D4)

- **Maximum attempts:** **3 attempts total** (application-owned whole-transaction retry); no indefinite retries.
- **Backoff strategy:** **Bounded exponential backoff with jitter**. The allocator function itself has no sleep/wait; retries are orchestrated by the caller.
- **When retries are exhausted:** Return `outcome = "rejected"` with `failure_reason = "serialization_exhausted"`. The calling operation fails gracefully; no version counter advancement occurs.

### 6.4 Idempotency Prevents Duplicate Logical Writes During Retries

Because the idempotency key `(lineage, snapshot_id, content_hash)` is checked as part of the `INSERT ... ON CONFLICT DO NOTHING` logic, retries of the same logical operation will produce `"identical"` outcome and **not** advance the counter or create duplicate snapshots, even if the retry succeeds at the database level.

---

## 7. Function Security and Ownership (Mandatory Correction 4.6; A5-D1/A5-D2/A5-D3 Approved 2026-12-27)

**Owner-approved baseline (2026-12-27):** `A5-D1` (`SECURITY DEFINER` with a dedicated non-login least-privilege function owner, hardened pinned `search_path`, schema-qualified references, minimum privileges, restricted `EXECUTE`, no superuser or `BYPASSRLS` owner), `A5-D2` (RLS remains enabled with explicit least-privilege policies; document table ownership, function ownership, RLS bypass considerations and `FORCE ROW LEVEL SECURITY` requirements before implementation), and `A5-D3` (`FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT`, referential integrity only). These are **approved architectural decisions, not `CLOSED—VERIFIED` implementation gates**.

### 7.1 SECURITY INVOKER vs. SECURITY DEFINER Comparison

| Property | SECURITY INVOKER | SECURITY DEFINER |
|----------|-----------------|-----------------|
| **Execution rights** | Runs with caller's privileges. | Runs with function owner's privileges. |
| **Table access** | Caller must have direct `SELECT`/`INSERT`/`UPDATE` on tables. | Function owner's privileges suffice; caller need not have table-level rights. |
| **Search_path sensitivity** | Uses caller's `search_path`; unqualified names resolve in caller's schema. | Uses function's `search_path` (set at creation); recommended to pin to `public`. |
| **RLS evaluation** | Caller's RLS policies evaluated. | Function owner's RLS policies evaluated. |
| **Approved for A5 (2026-12-27, A5-D1)** | ❌ Not approved — privileges depend on caller; unpredictable boundary. | ✅ Approved — consistent privileges regardless of caller, under a dedicated least-privilege owner. |

### 7.2 Approved Model (A5-D1, 2026-12-27): `SECURITY DEFINER` with Hardened Pinned `search_path`

**Function owner:** A dedicated, **non-login, least-privilege** role (e.g., `footyedge_allocator`). **Not `postgres`, not superuser, not `BYPASSRLS`.**

**Function creation pattern:**

```sql
-- 1. Create the least-privilege function-owner role
CREATE ROLE footyedge_allocator NOLOGIN;

-- 2. Grant minimal privileges to the role
GRANT CONNECT ON DATABASE footyedge TO footyedge_allocator;
GRANT USAGE ON SCHEMA public TO footyedge_allocator;
GRANT SELECT, INSERT ON version_counters TO footyedge_allocator;
GRANT INSERT ON snapshot_versions TO footyedge_allocator;  -- ON CONFLICT DO NOTHING path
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
-- All references schema-qualified: public.version_counters, public.snapshot_versions
-- Duplicate/conflict detection BEFORE any counter increment can persist (A5-D8)
$$;
```

**Hardening requirements (approved A5-D1, 2026-12-27):** pinned `search_path`, all references **schema-qualified**, **minimum privileges**, and **restricted `EXECUTE`** (`REVOKE EXECUTE ... FROM PUBLIC`; grant `EXECUTE` only to approved backend roles). **No superuser or `BYPASSRLS` owner.**

**Why not `postgres` as function owner:** Using `postgres` (or any superuser / `BYPASSRLS` role) as the function owner violates least-privilege and approved D7 (2026-12-12). The `postgres` role has unrestricted access by default; binding the allocator to it expands the attack surface. A dedicated non-login role limits privileges to exactly what is needed.

### 7.3 Exact Privileges Required by the Function Owner

| Object | Required Privilege | Justification |
|--------|-------------------|---------------|
| `version_counters` | `SELECT`, `UPDATE` | The function reads the current version (`SELECT ... FOR UPDATE`) and increments it (`UPDATE ... SET version = version + 1`). |
| `snapshot_versions` | `INSERT` | The function inserts new snapshot records. `UPDATE`/`DELETE` are **not** granted — snapshots are append-only. |
| `PUBLIC` `EXECUTE` on `allocate_next()` | **Explicitly revoked** | No role should inherit `EXECUTE` from `PUBLIC`. Only approved backend roles receive `EXECUTE`. |
| `footyedge_service` (app role) | `EXECUTE` on `allocate_next()` | The application role needs only `EXECUTE`; it must NOT have direct table access. |

### 7.4 RLS and the Security Boundary (A5-D2 Approved 2026-12-27)

- **RLS remains enabled** on `version_counters` and `snapshot_versions` with **explicit least-privilege policies**; disabling RLS is **not approved**.
- **RLS bypass considerations:** With `SECURITY DEFINER`, RLS is evaluated based on the **function owner's** role. Document **table ownership vs. function ownership**, confirm the function owner is subject to RLS, and record why **no `BYPASSRLS` or RLS bypass is relied upon** before granting `EXECUTE`.
- **`FORCE ROW LEVEL SECURITY` requirements:** Because a table owner is otherwise exempt from RLS, document whether `FORCE ROW LEVEL SECURITY` is required on both tables so ownership does not create a silent bypass, consistent with approved D7 (2026-12-12).
- **Protection against object-shadowing:** The hardened pinned `search_path` plus **schema-qualified references** (`public.version_counters`, `public.snapshot_versions`) prevent an attacker from placing a malicious table with the same name in another schema.

**Approved RLS baseline (A5-D2, 2026-12-27):** RLS enabled + explicit least-privilege policies; table ownership, function ownership, RLS bypass considerations, and `FORCE ROW LEVEL SECURITY` requirements must be documented **before implementation**. Concrete policies and negative RLS tests are pre-implementation deliverables, **not `CLOSED—VERIFIED`**.

### 7.5 Referential Integrity (A5-D3 Approved 2026-12-27)

`FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT` on `snapshot_versions` is approved for **referential integrity only**; it is **not** a substitute for transactional allocation guaranteed by the `A5-D7` transaction boundary (Pattern 1).

---

## 8. Data Model (Mandatory Correction 4.8)

### 8.1 Table Definitions

| Table | Primary Key | Unique Constraints | NOT NULL | Default |
|-------|-------------|--------------------|----------|---------|
| `version_counters` | `lineage` (VARCHAR, PK) | None required (lineage is unique by PK) | `lineage`, `version` | `version` = 0 |
| `snapshot_versions` | `(lineage, version)` (composite PK) | `UNIQUE (lineage, version)` (implicit from PK) | `lineage`, `version`, `snapshot_id`, `content_hash`, `contract_version` | `contract_version` = `'1.0.0'` <br> `created_at` = `TIMESTAMPTZ` (see 4.13) |

### 8.2 Column Details

| Column | Type | NOT Null | Default | Description |
|--------|------|----------|---------|-------------|
| `version_counters.lineage` | `VARCHAR` | YES | — | Canonical lineage identifier. |
| `version_counters.version` | `INTEGER` | YES | `0` | FootyEdge-assigned, strictly increasing counter. |
| `snapshot_versions.lineage` | `VARCHAR` | YES | — | Must match a row in `version_counters`. |
| `snapshot_versions.version` | `INTEGER` | YES | — | allocated version number; part of composite PK. |
| `snapshot_versions.snapshot_id` | `TEXT` | YES | — | D4.2 snapshot identity component. |
| `snapshot_versions.content_hash` | `TEXT` | YES | — | SHA-256 fingerprint of semantic payload (explanation fields excluded). |
| `snapshot_versions.contract_version` | `TEXT` | YES | `'1.0.0'` | D4.2 contract version; preserved from snapshots.py. |
| `snapshot_versions.created_at` | `TIMESTAMPTZ` | YES | `CURRENT_TIMESTAMP` | Audit metadata; **informational only**, never used for ordering per A4. |

### 8.3 Foreign Key Evaluation

The contract evaluates the proposed lineage foreign key `snapshot_versions.lineage → version_counters.lineage` as a **referential-integrity constraint**, not as proof of correct allocation or version-counter consistency.

- **If included:** `FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT` — prevents deleting a lineage counter while snapshots reference it.
- **If omitted:** Not claiming that absence causes incorrect allocation; the allocator's transactional guarantees (within `SERIALIZABLE` isolation) ensure consistency regardless.
- **Contract stance (`A5-D3`, approved 2026-12-27):** The foreign key **is included** for referential integrity only; it is not a substitute for transactional allocation.

### 8.4 Immutable vs. Mutable State Distinction

- **Mutable counter state:** `version_counters.version` — updated **only** through the approved `allocate_next()` transaction boundary. Direct `UPDATE`/`DELETE` from application roles is revoked.
- **Immutable snapshot history:** `snapshot_versions` rows — once inserted, never updated or deleted. Append-only. The `ON CONFLICT DO NOTHING` pattern ensures that if a version already exists, the insert is silently skipped **without** advancing the counter (see 4.3).

### 8.5 D4.2 and D5 Fingerprint Separation (Mandatory Correction 4.10)

- **Snapshot `content_hash`:** SHA-256 of the D4.2 semantic payload (explanation fields excluded). This is the fingerprint for version-level identity within the snapshot contract.
- **D5 event fingerprint:** `compute_event_content_fingerprint()` — SHA-256 of canonical JSON of an `EventRecord`, including surrogate/composite identity fields and both semantic and explanation fields per the D5 regime.
- **Interchangeability:** The two **must not** be treated as interchangeable merely because both use SHA-256. They have separate semantic payloads, contract identities, and validation rules.
- **Validation rules preserved:** D4.2 rules for `content_hash` inclusion/exclusion of explanation fields are unchanged. D5 fingerprint rules for event records are unchanged.

---

## 9. Application Write-Path Integration (Mandatory Correction 4.11)

### 9.1 Write-Path Mapping Table

| Application Path | Logical Entity | Canonical Identity | Lineage | Counter Scope | Allocation Owner | Persistence Owner | Retry Behaviour |
|-----------------|---------------|-------------------|---------|---------------|------------------|-------------------|-----------------|
| `prediction_pipeline.run_pipeline()` | New prediction/value-bet | `(lineage, version, snapshot_id)` | `prediction_snapshot` or `model_value_bet_snapshot` | Lineage-scoped (1 per lineage per run) | `allocate_next()` called from pipeline | Pipeline transaction (same DB txn) | Idempotent if same `(lineage, snapshot_id, content_hash)` returns `"identical"`; counter not advanced. |
| `ledger/adapters.record_recommendation()` | Recommendation record | `(lineage, version, snapshot_id)` | Same as above | Same | `allocate_next()` called from adapter | Adapter transaction | Same idempotency rules; ledger records an existing recommendation does NOT allocate a new prediction version. |
| `event_identity_idempotency.idempotency_guard()` | Event record | D5 identity (`event_identity_id` or `(domain, event_key)`) | N/A (orthogonal to snapshot versioning) | N/A | Not applicable (no version allocation) | Not applicable | Returns `"first"`, `"duplicate"`, `"conflicting"`, `"invalid"`, `"reject"` — does not advance FootyEdge snapshot counter. |

**Key constraints:**
- **Do not allocate a new prediction version merely because the ledger records an existing recommendation.** The ledger and prediction pipeline have separate version scopes.
- **Do not assign independent versions to two representations of the same logical snapshot.** The `(lineage, snapshot_id, content_hash)` idempotency key prevents this.
- **Do not assume every row inserted by the prediction pipeline requires a new version.** If the same `(lineage, snapshot_id, content_hash)` is being inserted, the `allocate_next()` call returns `"identical"` and the counter is not advanced.

### 9.2 Distinguishing New Logical Snapshot from Already-Accepted Snapshot

- **New logical snapshot:** `allocate_next()` returns `outcome = "created"`, `allocated_version = N` (new), and the pipeline inserts a new row with version `N`.
- **Already-accepted snapshot:** `allocate_next()` returns `outcome = "identical"`, `existing_version = N` (already exists), and the pipeline either skips the insert or marks the existing record as the accepted version.

The contract explicitly distinguishes these two paths at the application level.

---

## 10. Verification Matrix (Mandatory Correction 4.12)

| # | Test Category | Preconditions | Operation | Expected DB State | Expected Return/Result | Failure Condition |
|---|--------------|---------------|-----------|-------------------|------------------------|-------------------|
| 1 | Concurrent first allocation | Two sessions simultaneously call `allocate_next('prediction_snapshot', 'snap_A', 'hash_X')` | Both sessions enter `SELECT ... FOR UPDATE` / `INSERT ... ON CONFLICT` | One session gets version 1, the other gets version 2; both snapshot_versions rows persisted with respective versions | Session 1: `outcome = "created"`, `allocated_version = 1` <br> Session 2: `outcome = "created"`, `allocated_version = 2` | Counter lost; both sessions got version 1 (violation of monotonicity). |
| 2 | Concurrent allocation within existing counter scope | `version_counters` already has `lineage = 'prediction_snapshot', version = 5` | Two sessions call `allocate_next()` concurrently | One gets version 6, other gets version 7; both rows persisted | Version gap or lost update. |
| 3 | Independent entity-level counter scopes | `version_counters` has rows for both `prediction_snapshot` (version 3) and `model_value_bet_snapshot` (version 1) | Call `allocate_next('prediction_snapshot')` and `allocate_next('model_value_bet_snapshot')` concurrently | Prediction gets version 4; value-bet gets version 2; no cross-contamination | Cross-lineage counter corruption. |
| 4 | Exact duplicate logical-operation retry | `snapshot_versions` has `(lineage, version, snapshot_id, content_hash)` already present | Call `allocate_next(lineage, snapshot_id, content_hash)` | `outcome = "identical"`, `existing_version = N`, **counter NOT advanced** | Counter advanced despite duplicate — violation of idempotency. |
| 5 | Conflicting content for existing logical identity | `snapshot_versions` has `(lineage, version, snapshot_id, hash_A)` | Call `allocate_next(lineage, snapshot_id, hash_B)` where `hash_B ≠ hash_A` | `outcome = "conflicting"`, `existing_version = N`, **counter NOT advanced** | Counter advanced despite conflict — violation of fail-closed. |
| 6 | Conflicting content for existing lineage/version | Same as #5 but from perspective of lineage-level conflict | — | Same as #5 | — |
| 7 | Failure after allocation but before snapshot persistence | Transaction: `allocate_next()` allocates version N, but then error before `INSERT INTO snapshot_versions` commits | `ROLLBACK` | `version_counters` reverted to pre-transaction value; no `snapshot_versions` row for version N | Snapshot allocation "leaked" without durable record. |
| 8 | Failure after snapshot persistence but before domain persistence | Transaction: `allocate_next()` allocates version N and inserts `snapshot_versions`, but error before domain record insert commits | `ROLLBACK` | `snapshot_versions` row for version N **rolled back** (not persisted); `version_counters` reverted | Snapshot persisted but domain write failed; partial state left. |
| 9 | Complete transaction rollback | Full transaction (allocate + snapshot + domain) fails at any point | `ROLLBACK` | All state reverted to pre-transaction version; no persistent side effects | Incomplete rollback leaves partial state. |
| 10 | Serialization failure and bounded whole-operation retry | Two concurrent transactions under `SERIALIZABLE` both attempt `allocate_next()` | One retries after `serialization_failure`; bounded retries (max 3) | After retries, successful commit with correct version, or `outcome = "rejected"`, `failure_reason = "serialization_exhausted"` | Indefinite retries; no bound on attempts. |
| 11 | Unverified provider result preserving accepted state | `compare_provider_result()` returns `"unverified"` | No `allocate_next()` call or allocate_next returns without advancing state | Version counter unchanged; accepted snapshot state preserved | Unverified result incorrectly advanced counter. |
| 12 | Conflicting provider result preserving accepted state | `compare_provider_result()` returns `"conflicting"` | No `allocate_next()` call or allocate_next returns without advancing state | Version counter unchanged; accepted snapshot state preserved | Conflicting result incorrectly advanced counter. |
| 13 | Identical provider result producing true no-op | `compare_provider_result()` returns `"identical"`; same `(lineage, snapshot_id, content_hash)` | `allocate_next()` called; returns `"identical"`, existing version, counter not advanced | Version counter unchanged; no new snapshot row | No-op incorrectly treated as creation. |
| 14 | Direct table privilege-negative tests | Application role with only `EXECUTE` on `allocate_next()` | Attempt `SELECT version FROM version_counters` or `INSERT INTO snapshot_versions ...` | Permission denied (SQL error) | Role could bypass allocator via direct table access. |
| 15 | Function EXECUTE privilege-negative tests | Role without `EXECUTE` on `allocate_next()` | Attempt `SELECT allocate_next(...)` | Permission denied | Role bypasses allocator via function execution. |
| 16 | RLS behaviour under selected security model | Function `allocate_next()` with `SECURITY DEFINER`; RLS enabled/disabled on tables | Execute as different roles; verify RLS policies apply correctly per function owner or caller | RLS policies evaluated consistently; no unexpected row exposure | RLS misconfiguration allows unauthorized row access. |
| 17 | Immutable snapshot enforcement | `snapshot_versions` rows exist; application attempts `UPDATE` or `DELETE` | Attempt direct UPDATE/DELETE on `snapshot_versions` | Operation blocked (no privilege) | Snapshot mutable via direct DB writes — violation of append-only. |
| 18 | D4.2 identity and fingerprint preservation | `snapshot_versions` created with D4.2 `content_hash`; validation later | Verify `content_hash` matches D4.2 semantic payload fingerprint | `content_hash` validated against D4.2 rules; explanation fields excluded | `content_hash` includes explanation fields or deviates from D4.2. |
| 19 | D5 event identity and fingerprint separation | `EventRecord` with D5 fingerprint; `snapshot_versions.content_hash` distinct | Compare D5 fingerprint vs. snapshot `content_hash` | Distinct semantics preserved; not interchangeable | Fingerprints conflated or treated as same. |
| 20 | Regression tests for all affected application write paths | `prediction_pipeline`, `ledger/adapters`, `event_identity_idempotency` | Run full test suite; verify no regressions | All existing tests pass; no new failures | Regression in any write path. |

**For every test, the contract defines:**
- Preconditions (DB state, caller privileges, isolation level).
- Operation (exact SQL or function call).
- Expected database state (counter values, row presence).
- Expected return/result (outcome, version, failure_reason).
- Failure condition (what constitutes a test failure).

---

## 11. Owner Decision Register (All Eight Approved 2026-12-27)

Approval of a decision below is **architectural authorization for local implementation and isolated PostgreSQL verification only**; **no A5 decision is `CLOSED—VERIFIED`**. Production and Git no-go conditions in §14 remain in force.

| ID | Decision | Status (approval date) | Approved terms / corrected conditions | Dependencies | What Approval Authorizes (design prerequisites only) |
|----|----------|------------------------|---------------------------------------|--------------|-------------------------------------------------------|
| **A5-D1** | Function security mode and dedicated function-owner role | `APPROVED — ARCHITECTURAL` (2026-12-27) | `SECURITY DEFINER` + dedicated non-login least-privilege owner (`footyedge_allocator`); hardened pinned `search_path`, schema-qualified references, minimum privileges, restricted `EXECUTE` grants (`REVOKE ... FROM PUBLIC`); **no superuser or `BYPASSRLS` owner**. | D7 (2026-12-12), D9, A5-D2, A5-D7 | Design role/grant/function DDL and negative privilege tests; reconcile migration 006 grants. |
| **A5-D2** | RLS treatment | `APPROVED — ARCHITECTURAL` (2026-12-27) | **RLS remains enabled** with explicit least-privilege policies; document table ownership, function ownership, RLS bypass considerations, and `FORCE ROW LEVEL SECURITY` requirements **before implementation**. | D7 (2026-12-12), D9, A5-D1, migration 006 reconciliation | Design policies, `FORCE ROW LEVEL SECURITY` determination, and negative RLS tests. |
| **A5-D3** | Foreign-key choice | `APPROVED — ARCHITECTURAL` (2026-12-27) | `FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT`; referential integrity only, **not** a substitute for transactional allocation. | A13, D9, A5-D6, A5-D7 | Include FK in approved migration design. |
| **A5-D4** | Bounded serialization retry policy | `APPROVED — ARCHITECTURAL` (2026-12-27) | Application-owned whole-transaction retry, **max 3 attempts total**, **bounded exponential backoff with jitter**; retry **only** `40001` and `40P01`; **do not auto-retry** `40002`, `23505`, `40003` without state reconciliation. | A5-D7, A5-D8, corrected §6.2 SQLSTATE table | Design application retry wrapper and failure-exhaustion behavior. |
| **A5-D5** | Snapshot-ID provenance | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Application-generated, stable snapshot-instance identifiers**; prediction `snapshot_id`, model value-bet `value_bet_id`; typed identities not interchangeable; generated once per new logical snapshot and retained across retries; allocator receives established identity and does not generate/replace it; D4.2 `content_hash` vs. D5 event fingerprint separation preserved. | A13, D4.2, D1, A8/A9, A5-D6, A5-D8 | Implement typed identity generation/validation and value-bet `value_bet_id` mapping; verify Matrix #18/#19. |
| **A5-D6** | Complete entity-level counter scope | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Lineage-scoped integer counters**; complete scope `prediction_snapshot` + `model_value_bet_snapshot`; counter key `lineage`; **no `entity_id` in counter PK**; **no delimiter-concatenated composite keys**; independent monotonic counters per lineage; preserve `A5-D3` FK; provider opaque tokens are not FootyEdge counters. | A4, A13, D1, D4.2, A8/A9, A5-D5, A5-D8, A5-D3 | Finalize lineage PK and lineage validation; reject non-approved entity-scope keys; verify Matrix #3/#20. |
| **A5-D7** | Exact transaction-owning backend boundary (distinct from original approved **D7**, 2026-12-12) | `APPROVED — ARCHITECTURAL` (2026-12-27) | **Pattern 1:** allocation, snapshot persistence, and domain writing in the **same caller-owned PostgreSQL transaction and connection**; domain-write failure rolls back allocation and snapshot persistence; **no independent Supabase write after allocation**. | Approved A5, D7 (2026-12-12), D9, A1, A2, A5-D1, A5-D4, A5-D8, A5-D6 | Design transaction-handle interface and write-path integration. |
| **A5-D8** | Idempotency key and duplicate/conflict semantics | `APPROVED — ARCHITECTURAL` (2026-12-27) | Key `(lineage, snapshot_id, content_hash)`; **duplicate/conflict detection before any counter increment can persist**; identical requests return existing accepted reference; conflicting reuse fails closed; legitimate new snapshot identities remain possible; preserve D4.2/D5 fingerprint separation; no `UNIQUE (lineage, snapshot_id)` or `UNIQUE (lineage, snapshot_id, content_hash)`. | D4.2, D5, A4, A2, A1, D9, A13, A5-D5, A5-D6, A5-D7, A5-D4 | Design allocator detection logic and Matrix #4/#5/#10–#13. |

---

## 12. Documentation Quality Requirements

- **Historical record preserved:** The revision identifies the original contract source (`version_stamp.py:297-383`, `A4_COMPLETION_REPORT.md:156-179`) where practical.
- **Revised version and date:** Version 1.1, 2026-12-27.
- **Approved architecture vs. `CLOSED—VERIFIED` implementation gates clearly distinguished:** All eight `APPROVED — ARCHITECTURAL` decisions (2026-12-27) and original approved D7 (2026-12-12) are explicitly labeled; no `CLOSED—VERIFIED` gate is recorded.
- **Design recommendations vs. unresolved owner decisions distinguished:** Section 11 records approved terms and what approval authorizes for all eight decisions; exact wording of earlier decisions remains a repository traceability gap, not reopened.
- **PostgreSQL terminology used precisely:** `SERIALIZABLE`, `serialization_failure`, `transaction_integrity_constraint_violation`, `deadlock_detected`, `statement_completion_unknown`, `FOR UPDATE`, `ON CONFLICT DO NOTHING`, `SECURITY DEFINER`, `search_path`, `FORCE ROW LEVEL SECURITY`, `TIMESTAMPTZ`, `sqlstate`, etc.
- **No contradictory transaction descriptions:** The three-step atomic boundary (allocation, snapshot persistence, domain write) is consistently defined across sections.
- **No guarantees claimed that mechanisms cannot provide:** Retry policies are explicitly bounded; no indefinite retries guaranteed.
- **No pseudocode presented as executable SQL:** All SQL examples are illustrative; the contract specifies behavior, not runnable code.
- **No invented schema, function, or entity names conflicting with authoritative documents:** All names (`version_counters`, `snapshot_versions`, `allocate_next`, `LINEAGE_PREDICTION`, `LINEAGE_VALUE_BET`) match existing codebase.
- **Concise change summary and list of remaining blockers included in Section 11.**

**Status labels used consistently throughout:** As defined in Section 1.

---

## 12. Change Summary

| Section | Change | Reason |
|---------|--------|--------|
| 1-2 | End-to-end transaction atomicity | Corrected from "standalone allocator call + independent write" to explicit three-operation boundary with transaction owner. |
| 3 | Counter scope | Reconciled with D4.2 identities; separate lineages; initialization mechanism for new lineages. |
| 4 | Idempotency and conflict semantics | Corrected duplicate retry rule; defined idempotency key as `(lineage, snapshot_id, content_hash)`; `"ON CONFLICT DO NOTHING"` semantics clarified. |
| 5 | Stable allocator result contract | Defined consistent result structure with `outcome`, `allocated_version`, `existing_version`, `failure_reason`. |
| 6 | PostgreSQL retry semantics | Corrected from "function independently retries" to "application-level caller retries"; max 3 attempts total, bounded exponential backoff with jitter; corrected SQLSTATE table (`40001`/`40P01` only; no auto-retry of `40002`/`23505`/`40003`). |
| 7 | Function security and ownership | Approved `SECURITY DEFINER` with hardened pinned `search_path`, schema-qualified references, dedicated non-login least-privilege owner, restricted `EXECUTE`, no superuser/`BYPASSRLS`; RLS remains enabled with explicit least-privilege policies; documented table/function ownership, RLS bypass considerations, `FORCE ROW LEVEL SECURITY`; FK `ON DELETE RESTRICT`. |
| 8 | Data model and immutability | Specified table definitions, PKs, FK evaluation, NOT NULL, `TIMESTAMPTZ` for timestamps; D4.2/D5 fingerprint separation. |
| 9 | Application write-path integration | Mapped all write paths; distinguished new logical snapshot vs. already-accepted; explicit allocation/persistence ownership. |
| 10 | Verification matrix | 20 test categories with preconditions, operations, expected states, and failure conditions; all incorrect expectations corrected. |
| 11 | Owner decision register | All 8 decisions `APPROVED — ARCHITECTURAL` (2026-12-27); original D7 (2026-12-12) preserved; A5-D7 naming collision resolved; no `CLOSED—VERIFIED` gate. |
| 12 | Documentation quality | Version/revision identified; approved vs. proposed distinguished; precise PostgreSQL terminology; no guarantees beyond mechanisms; no pseudocode-as-SQL; no conflicting names. |

**Critical contradictions resolved:**
- Transaction atomicity: Three-operation boundary with single owner, not independent calls.
- Counter scope: Lineage-scoped, not global; initialized via upsert pattern.
- Idempotency: Duplicate retries do NOT advance counter; key is `(lineage, snapshot_id, content_hash)`.
- Provider tokens vs. FootyEdge counters: Opaque tokens; no numeric/lexical ordering.
- Function security: `SECURITY DEFINER` approved with hardened pinned `search_path` and dedicated non-login least-privilege role, not `postgres`/superuser/`BYPASSRLS`.
- RLS: Approved to remain enabled with explicit least-privilege policies; table/function ownership, bypass considerations and `FORCE ROW LEVEL SECURITY` documented before implementation; not assumed disabled.
- SQLSTATE: Corrected `40002`=`transaction_integrity_constraint_violation`, `40P01`=`deadlock_detected`; retry only `40001`/`40P01`; no auto-retry of `40002`/`23505`/`40003`.
- Counter vs. snapshot immutability: Mutable counters only via allocator; immutable snapshots append-only.
- D4.2/D5 fingerprint separation: Distinct semantic payloads, not interchangeable.
- Naming: original approved D7 (2026-12-12) preserved; A5 transaction boundary labeled `A5-D7` (2026-12-27).

**Approved decisions preserved:** A1, A4, D1, D4, D5, A5 (architectural boundary), A13 (canonical entity naming), D7 (2026-12-12, restricted public/client access and least-privilege backend access).

**Owner decisions approved 2026-12-27 (architectural, not `CLOSED—VERIFIED`):** `A5-D1`, `A5-D2`, `A5-D3`, `A5-D4`, `A5-D5`, `A5-D6`, `A5-D7`, `A5-D8`.

**Still `BLOCKED BY EVIDENCE`:** None among A5 decisions.

**Remaining evidence gaps:** exact approved wording/dates for earlier decisions pending missing closure register / decision briefs; migration 006 grant reconciliation; pre-implementation table/function ownership, RLS bypass and `FORCE ROW LEVEL SECURITY` documentation.

---

## 13. Authorization Boundary

**Authorized (local scope only):** local application code, local SQL/migration files, necessary local dependency changes for PostgreSQL integration, isolated local PostgreSQL setup/testing, and local automated tests/verification.

**Not authorized:** staging/production access or DB modification, applying migrations to live/shared Supabase projects, staging/production deployments, settlement writes/financial operations, secrets/credentials/external environment configuration, and all Git operations (`status`, `diff`, `add`, `commit`, `checkout`, `branch`, `reset`, `push`, `pull`, `merge`, `rebase`). All existing dirty, staged, untracked, and ignored files must be preserved.

**Documentation files updated in the 2026-12-27 approval-recording milestone:** `A5_TRANSACTION_PRIVILEGE_CONTRACT.md`, `docs/PHASE_17L_A5_OWNER_DECISION_REGISTER.md`, `docs/PHASE_17L_A5_IMPLEMENTATION_SPEC.md`.

---

## 14. Final Status

**A5 readiness: IMPLEMENTATION AUTHORIZED (LOCAL ONLY) — all eight owner decisions approved architecturally; no `CLOSED—VERIFIED` implementation gate**

Owner approval received **2026-12-27** for `A5-D1`..`A5-D8` with the corrected technical conditions above. Original approved **D7** (2026-12-12, restricted public/client access and least-privilege backend access) is preserved and distinct from **`A5-D7`** (2026-12-27, Pattern 1). SQLSTATE classifications in §6.2, hardened `SECURITY DEFINER` / RLS requirements in §7, application-generated stable snapshot-instance identifiers (`A5-D5`), and complete lineage-scoped counter key (`A5-D6`) are recorded.

**Still remaining before production authorization:**
1. Exact approved wording/dates for earlier decisions pending recovery of `docs/PHASE_17L_8_DECISION_CLOSURE_REGISTER.md`, `docs/PHASE_17L_OUTSTANDING_ARCHITECTURE_DECISION_BRIEFS.md`, and Phase 17L.1–17L.6 architecture documents.
2. Reconciliation of migration 006 conflicting `anon`/`authenticated` grants with approved D7 (2026-12-12), `A5-D1`, `A5-D2`.
3. Documentation of table ownership, function ownership, RLS bypass considerations, and `FORCE ROW LEVEL SECURITY` requirements under `A5-D2` before implementation.
4. Proof that test PostgreSQL target is isolated local and cannot point to staging/production.
5. All seven Phase 1 checklists / Verification Matrix #1–#20 green against isolated local PostgreSQL; no `CLOSED—VERIFIED` implementation gate recorded until then.

**No-go conditions remain in force for staging/production and Git.** Offline artifacts are not proof of PostgreSQL atomicity or `CLOSED—VERIFIED` status.

---