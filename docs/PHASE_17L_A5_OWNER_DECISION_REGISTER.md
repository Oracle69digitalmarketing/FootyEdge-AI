# Phase 17L — A5 Owner Decision Register

## Status

**Owner approval received: 2026-12-27** for all eight A5 implementation decisions: `A5-D1`, `A5-D2`, `A5-D3`, `A5-D4`, `A5-D5`, `A5-D6`, `A5-D7`, `A5-D8`. These are **APPROVED — ARCHITECTURAL** decisions authorizing local implementation and isolated PostgreSQL verification; they are **NOT** `CLOSED—VERIFIED` implementation gates.

`A5-D5` (Snapshot-ID provenance) and `A5-D6` (Complete entity-level counter scope) were approved by the owner on **2026-12-27** after evidence recovery. No A5 decision is `BLOCKED BY EVIDENCE`.

**Implementation authorized only within local scope:** local application code, local SQL/migration files, necessary local dependency changes, isolated local PostgreSQL setup/testing, and local automated tests. Staging/production, live migrations/deployments, settlement writes, secrets/external config, and all Git operations remain unauthorized. No `CLOSED—VERIFIED` implementation gate has been recorded.

### Status label definitions

- `APPROVED — ARCHITECTURAL` — Owner-approved decision authorizing design/implementation prerequisites; **not** proof of a completed, verified implementation (`CLOSED—VERIFIED`).
- `APPROVED — EVIDENCE PRESENT` — Previously approved decision with corroborating in-repository implementation/test evidence.
- `APPROVED — REPOSITORY TRACEABILITY GAP` — Previously approved decision whose exact wording/date is not recorded in an inspectable repository file; approval preserved, not reopened, exact wording pending recovery from the missing closure register / decision briefs.
- `CLOSED—VERIFIED` — Reserved for completed and verified implementation gates; **no A5 decision is in this state**.
- `BLOCKED BY EVIDENCE` — Cannot be resolved without additional canonical evidence; owner approval explicitly withheld. (No A5 decision is currently in this state; retained for historical classification of unresolved earlier-decision wording.)
- `PROPOSED — NOT APPROVED` — Engineering recommendation not approved by owner.

### Naming collision resolution (D7 vs. A5-D7)

The original approved decision **`D7` — restricted public/client access and least-privilege backend access (approved 2026-12-12)** is preserved verbatim in meaning and date and is **never overwritten or renamed**. The A5 transaction-owning backend boundary decision is labeled **`A5-D7`** to distinguish it permanently from the original `D7`. All eight A5 implementation decisions use the `A5-D1`…`A5-D8` namespace. Any prior document occurrence of "Decision 7" referring to the A5 transaction boundary is to be read as `A5-D7`.

## Approved Architectural Baseline (Preserved, Not Reopened)

| Decision | Meaning (as supplied / corroborated) | Approval date | Status |
|----------|--------------------------------------|---------------|--------|
| **D7** | Restricted public/client access and least-privilege backend access | **2026-12-12** | `APPROVED — REPOSITORY TRACEABILITY GAP` (restored approved meaning and date; exact wording pending recovery from missing closure register) |
| A1 | Append-only events and derived projections | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| D1 | Canonical snapshot identity | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| D2 | Separately versioned v2 settlement rules | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| A13 | Canonical entity naming freeze | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| A5 | Designated backend transaction boundary architecture | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| D9 | Append-only settlement/evidence controls | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| A2 | Correction/supersession semantics | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| D4 / D4.2 | Separate snapshot contracts | Not recorded in inspectable repository | `APPROVED — EVIDENCE PRESENT` (`snapshots.py`, `tests/test_snapshot_contracts.py`) |
| A3 | Safeguarded projection rebuild | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| D5 | Event identity and idempotency | Not recorded in inspectable repository | `APPROVED — EVIDENCE PRESENT` (`event_identity_idempotency.py`, `tests/test_event_identity_idempotency.py`) |
| A4 | Hybrid version-stamp | Not recorded in inspectable repository | `APPROVED — EVIDENCE PRESENT` (`A4_COMPLETION_REPORT.md`, `version_stamp.py`, `tests/test_version_stamp.py`) |
| D6 | Time-limited projection-only "open" | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |
| A8 / A9 | Lineage requirements before event writes | Not recorded in inspectable repository | `APPROVED — REPOSITORY TRACEABILITY GAP` |

D7 (2026-12-12) governs restricted public/client access and least-privilege backend access across all A5 privilege and RLS decisions. It is an approved input to `A5-D1` and `A5-D2`, never an awaiting-approval item and never replaced by `A5-D7`.

## A5 Implementation Decision Register

Approval date for `A5-D1` through `A5-D8`: **2026-12-27**.

### A5-D1 — Function security mode and dedicated function-owner role

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** `SECURITY DEFINER` with a dedicated **non-login least-privilege function owner** role (e.g., `footyedge_allocator`).
- **Corrected technical conditions:**
  - Hardened, pinned `search_path` and **schema-qualified** table references inside the function body.
  - Minimum privileges for the function owner: `SELECT, UPDATE` on `version_counters`; `INSERT` only on `snapshot_versions` (no `UPDATE`/`DELETE`, preserving append-only).
  - `REVOKE EXECUTE ON FUNCTION allocate_next(...) FROM PUBLIC`; grant `EXECUTE` only to approved backend roles. Callers hold no direct table privileges.
  - **No superuser and no `BYPASSRLS` owner.**
  - Migration 006's conflicting `anon`/`authenticated` grants (sequence usage; `SELECT, UPDATE` on `version_counters`; `SELECT` on `snapshot_versions`) must be reconciled with this decision and approved D7 before any implementation.
- **Dependencies:** D7 (2026-12-12), D9, `A5-D2`, `A5-D7`.
- **Implementation consequences after approval:** Authorized to implement role/grant/function DDL in local SQL/migration files and verify negative privilege tests against isolated local PostgreSQL (Verification Matrix #14, #15, #17); staging/production and Git actions remain prohibited.

### A5-D2 — RLS treatment

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** **RLS remains enabled** on `version_counters` and `snapshot_versions` with **explicit least-privilege policies**. Disabling RLS is **not** approved.
- **Corrected technical conditions / pre-implementation documentation required:**
  - Document **table ownership** (which role owns `version_counters` and `snapshot_versions`) separately from **function ownership** (`footyedge_allocator`).
  - Document **RLS bypass considerations** for `SECURITY DEFINER`: the function executes with the function owner's role, so RLS is evaluated as that role; record explicitly whether the function owner is subject to RLS and why no bypass is relied upon.
  - Document **`FORCE ROW LEVEL SECURITY` requirements** (table owner is otherwise exempt from RLS; specify whether `FORCE ROW LEVEL SECURITY` is required on both tables so that ownership does not create a silent bypass).
  - Negative RLS tests per Verification Matrix #16; reconcile migration 006 `anon`/`authenticated` grants with D7 (2026-12-12).
- **Dependencies:** D7 (2026-12-12), D9, `A5-D1`, migration 006 grant reconciliation.
- **Implementation consequences after approval:** Authorized to implement policies, `FORCE ROW LEVEL SECURITY` determination, and Matrix #16 tests against isolated local PostgreSQL.

### A5-D3 — Foreign-key design

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** Include `FOREIGN KEY (lineage) REFERENCES version_counters(lineage) ON DELETE RESTRICT` on `snapshot_versions`.
- **Corrected technical condition:** Referential integrity only; **not** a substitute for transactional allocation or counter consistency, which remain guaranteed by the `A5-D7` transaction boundary.
- **Dependencies:** A13, D9, `A5-D6` (lineage key), `A5-D7`.
- **Implementation consequences after approval:** FK included in local SQL/migration implementation; no staging/production migration applied.

### A5-D4 — Bounded serialization retry policy

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** **Application-owned whole-transaction retry**, **maximum three attempts total**, **bounded exponential backoff with jitter**.
- **Corrected technical conditions:**
  - Retry **only** SQLSTATE `40001` (`serialization_failure`) and `40P01` (`deadlock_detected`).
  - **Do not automatically retry** `40002` (`transaction_integrity_constraint_violation`), `23505` (`unique_violation`), or `40003` (`statement_completion_unknown`) without state reconciliation.
  - Retry ownership is the application-level caller (or backend service transaction manager), never the PostgreSQL function; each attempt is a complete allocation + snapshot persistence + domain write (`A5-D7`); bounded attempts only; on exhaustion return `outcome = "rejected"`, `failure_reason = "serialization_exhausted"` with no counter advance.
  - The SQLSTATE tables in `A5_TRANSACTION_PRIVILEGE_CONTRACT.md` §6.2 and `docs/PHASE_17L_A5_IMPLEMENTATION_SPEC.md` §5.2 are corrected to match.
- **Dependencies:** `A5-D7`, `A5-D8`; corrected SQLSTATE classification.
- **Implementation consequences after approval:** Authorized to implement the application retry wrapper and Matrix #10 test; no function-side retry logic.

### A5-D5 — Snapshot-ID provenance

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** **Application-generated, stable snapshot-instance identifiers.** Prediction snapshots use `snapshot_id`; model value-bet snapshots use `value_bet_id`. Typed identities must not be interchanged between lineages.
- **Corrected technical conditions:**
  - Identifiers are generated **once per new logical snapshot** by the application and **retained across retries**; genuinely new logical snapshots receive new identifiers.
  - The allocator **receives the established identity** and does **not** generate or replace it.
  - D4.2 `content_hash` (semantic payload fingerprint) and D5 `compute_event_content_fingerprint()` (event record fingerprint) remain distinct and are not interchangeable.
  - Snapshot instance identity is distinct from `prediction_id`, canonical team/fixture identifiers, provider opaque result-version tokens, and allocator integer versions.
- **Evidence basis (recovered 2026-12-27):** `snapshots.py:25-33` (`PredictionSnapshotIdentity`, `ModelValueBetSnapshotIdentity`), `snapshots.py:134-181` (`PredictionSnapshot`, `ModelValueBetSnapshot`), `snapshots.py:40` (`CONTRACT_VERSION = "1.0.0"`), `event_identity_idempotency.py:218-247` (`f"snap:{snapshot_id}"`, `f"vb:snap:{value_bet_id}"`, `event_key=prediction_id`), `version_stamp.py:487-517` (`AllocationRequest`, `build_*`), `supabase_schema.sql:54-91`, `team_identity.py:29-32`, A5-D8 key `(lineage, snapshot_id, content_hash)`; authoritative Phase 17L.1–17L.6 docs and closure registers absent locally and from approved read-only repositories.
- **Dependencies:** A13, D4.2, D1, A8/A9, `A5-D6`, `A5-D8`, `A5-D7`.
- **Implementation consequences after approval:** Authorized to implement typed identity generation/validation in application code, fix `value_bet_id` naming/schema mapping, and verify Matrix #18/#19.

### A5-D6 — Complete entity-level counter scope

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** **Lineage-scoped integer counters.** Complete scope is exactly `prediction_snapshot` (`LINEAGE_PREDICTION`) and `model_value_bet_snapshot` (`LINEAGE_VALUE_BET`).
- **Corrected technical conditions:**
  - Counter key is **`lineage`**; **no `entity_id` in the counter primary key** and **no delimiter-concatenated composite keys**.
  - Independent monotonic integer counters per lineage; preserve `A5-D3` FK `snapshot_versions(lineage) → version_counters(lineage) ON DELETE RESTRICT`.
  - Provider opaque result-version tokens are never FootyEdge counters and are never used for numeric or lexical ordering.
- **Evidence basis (recovered 2026-12-27):** `version_stamp.py:25-34` (`LINEAGE_PREDICTION`, `LINEAGE_VALUE_BET`, `CANONICAL_LINEAGES`), `version_stamp.py:37-75` (`CounterScope`, `scope_key` lineage default), `version_stamp.py:487-517` (`AllocationRequest.scope_entity_id` optional), `allocator_service.py:68` (drops `scope_entity_id`), `supabase_migrations/006_version_counters_and_snapshot_versions.sql` (`version_counters(lineage VARCHAR(64) NOT NULL PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0)`, `snapshot_versions PRIMARY KEY (lineage, version)`, no `entity_id`), `version_stamp.py:309-321` (validates only two lineages); authoritative Phase 17L.1–17L.6 docs and closure registers absent locally and from approved read-only repositories.
- **Dependencies:** A4, A13, D1, D4.2, A8/A9, `A5-D5`, `A5-D8`, `A5-D3`.
- **Implementation consequences after approval:** Authorized to finalize `version_counters` lineage PK, remove/reject non-approved entity-scope key concatenation, enforce lineage validation, and verify Matrix #3/#20.

### A5-D7 — Exact transaction-owning backend boundary

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`. (Distinct from original approved **D7**, 2026-12-12.)
- **Approved decision:** **Pattern 1.** Allocation, snapshot persistence, and domain writing must execute **within the same caller-owned PostgreSQL transaction and connection**.
- **Corrected technical conditions:**
  - Domain-write failure **rolls back** allocation and snapshot persistence.
  - **No independent Supabase write after allocation**; a standalone allocator call followed by an independent Supabase or ledger write is explicitly not authorized.
  - Transaction owner guarantee: all three steps (A+B+C) commit or none do; `allocate_next()` must not report success for allocation/snapshot persistence unless the enclosing transaction commits the domain write.
- **Dependencies:** Approved A5 (designated backend transaction boundary architecture), D7 (2026-12-12), D9, A1, A2, `A5-D1`, `A5-D4`, `A5-D8`, `A5-D6`.
- **Implementation consequences after approval:** Authorized to implement the transaction-handle interface and write-path integration across `prediction_pipeline`, `ledger/adapters`, and `event_identity_idempotency` (orthogonal, no allocation), plus Matrix #7–#9.

### A5-D8 — Idempotency key and duplicate/conflict semantics

- **Status:** `APPROVED — ARCHITECTURAL` (2026-12-27); **NOT** `CLOSED—VERIFIED`.
- **Approved decision:** Proposed idempotency and conflict semantics approved **with corrected ordering and constraint conditions**.
- **Corrected technical conditions:**
  - Idempotency key `(lineage, snapshot_id, content_hash)` incorporating full D4.2 snapshot identity plus content fingerprint.
  - **Duplicate/conflict detection must occur before any counter increment can persist** (check identity before increment, or roll back the tentative increment on non-`created` outcomes). `ON CONFLICT (lineage, version) DO NOTHING` must be paired with `content_hash` comparison; it must never allow the counter to advance while silently skipping the snapshot record.
  - **Identical requests return the existing accepted snapshot reference** (`outcome = "identical"`, `existing_version = N`, counter not advanced).
  - **Conflicting reuse fails closed** (`outcome = "conflicting"`, counter not advanced, no overwrite; A2/D9 append-only).
  - **Legitimate new snapshot identities remain possible** (distinct `snapshot_id` yields a new version). Do **not** add `UNIQUE (lineage, snapshot_id)` or `UNIQUE (lineage, snapshot_id, content_hash)`; `PRIMARY KEY (lineage, version)` remains the sole uniqueness constraint, with conflict detection enforced in allocator logic.
  - **Preserve D4.2/D5 fingerprint separation:** D4.2 `content_hash` (semantic payload only; explanation fields excluded) and D5 `compute_event_content_fingerprint()` are distinct and not interchangeable.
  - **Preserve FootyEdge snapshot counters vs. provider-supplied result-version tokens:** A4 opaque provider tokens are never treated as numeric/lexical ordering or as the local version counter; `unverified`/`conflicting` provider results never advance accepted state.
- **Dependencies:** D4.2, D5, A4, A2, A1, D9, A13, `A5-D5`, `A5-D6`, `A5-D7`, `A5-D4`.
- **Implementation consequences after approval:** Authorized to implement allocator detection logic and Matrix #4, #5, #10–#13 against isolated local PostgreSQL; staging/production and Git actions remain prohibited.

## Summary of Decision Statuses After Update

| Decision | Status | Approval date |
|----------|--------|---------------|
| D7 (original, restricted access / least privilege) | `APPROVED — REPOSITORY TRACEABILITY GAP` (meaning and date restored) | 2026-12-12 |
| A5-D1 Function security mode / owner role | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D2 RLS treatment | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D3 Foreign-key design | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D4 Bounded serialization retry | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D5 Snapshot-ID provenance | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D6 Complete entity-level counter scope | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D7 Transaction-owning backend boundary (Pattern 1) | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| A5-D8 Idempotency and duplicate/conflict semantics | `APPROVED — ARCHITECTURAL` (not `CLOSED—VERIFIED`) | 2026-12-27 |
| All `CLOSED—VERIFIED` implementation gates | **NONE** | — |

## Security Concern — Existing Grants in Migration 006 (Flagged, Not Changed)

Read-only inspection of `supabase_migrations/006_version_counters_and_snapshot_versions.sql` found grants that conflict with approved D7 (2026-12-12), `A5-D1`, and `A5-D2`. **These were not modified.**

| Line | Statement | Concern |
|------|-----------|---------|
| 29 | `GRANT USAGE ON SEQUENCE "public"."version_counters_id_seq" TO "anon", "authenticated";` | Exposes sequence usage to public application roles. |
| 58 | `GRANT SELECT, UPDATE ON "public"."version_counters" TO "anon", "authenticated";` | **Critical:** direct `UPDATE` on the version counter by `anon`/`authenticated` allows bypassing the allocator entirely and violates "direct UPDATE/DELETE from application roles is revoked" and D7 least-privilege. |
| 103 | `GRANT SELECT ON "public"."snapshot_versions" TO "anon", "authenticated";` | Read access for application roles; must be reconciled with the approved RLS-enabled least-privilege policy model (`A5-D2`) and D7. |
| 31–32, 60–61, 105–106 | `REVOKE ALL ... FROM "postgres"; GRANT ... TO "postgres";` | Redundant/odd treatment of the superuser role; review alongside `A5-D1` (no superuser or `BYPASSRLS` owner). |

These grants are flagged for reconciliation under approved D7, `A5-D1`, and `A5-D2` and must **not** be silently altered.

## Implementation Prerequisites and No-Go Conditions (Still in Force)

1. All eight `A5-D1`..`A5-D8` decisions are `APPROVED — ARCHITECTURAL` (2026-12-27); no `CLOSED—VERIFIED` implementation gate is recorded.
2. Local implementation and isolated local PostgreSQL verification are authorized; staging/production access, live migrations, deployments, settlement writes, secrets/external config, and all Git operations remain prohibited.
3. All seven Phase 1 checklists / Verification Matrix #1–#20 must be green against isolated local PostgreSQL before production authorization. **Current local state (2026-12-28):** Matrix #1–#20 green (20/20) on isolated PG plus Pattern-1 integration (5/5) and 180-test affected-suite regression; this is local evidence only and does not by itself authorize production (see "Implementation Progress Record").
4. Exact approved wording/dates for earlier decisions (including D7's original text) remain `APPROVED — REPOSITORY TRACEABILITY GAP` pending recovery of `docs/PHASE_17L_8_DECISION_CLOSURE_REGISTER.md`, `docs/PHASE_17L_OUTSTANDING_ARCHITECTURE_DECISION_BRIEFS.md`, and Phase 17L.1–17L.6 architecture documents; approvals are preserved, not reopened.
5. Before any DB test, prove the target is an isolated local PostgreSQL database/container that cannot point to staging/production.
6. Offline Python artifacts (`version_stamp.py`, `allocator_service.py`, test simulators) are not proof of PostgreSQL atomicity or `CLOSED—VERIFIED` status.

## Preserved State (Implementation Authorized, Local Scope Only)

- Owner approvals recorded for `A5-D1`..`A5-D8`; local implementation starts from the current dirty/staged/untracked/ignored state with all pre-existing files preserved (including the known unrelated `tests/test_ledger.py::test_exposure_tracking` failure).
- No staging/production, live migration, deployment, settlement-write, secret/external config, or Git operation performed.

## Implementation Progress Record (Local Only — 2026-12-28)

Local implementation and isolated-PostgreSQL verification of the approved A5 decisions have advanced as follows. **All of this is local scope only. No `CLOSED—VERIFIED` gate is recorded; staging/production and Git remain prohibited.**

- **A5-D4 (bounded retry):** `prediction_persistence.execute_with_retry` — application-owned whole-transaction retry, fresh connection per attempt, retry **only** SQLSTATE `40001`/`40P01`, **max 3 attempts**, bounded exponential backoff + jitter; on exhaustion returns `rejected`/`serialization_exhausted` (no counter advance). Verified by Matrix #9 and a forced-`40001`-then-success test.
- **A5-D5 (typed identity):** deterministic builders `build_prediction_snapshot_id(fixture_event_id, prediction_timestamp_utc) → pred-det-…` and `build_value_bet_snapshot_id(prediction_snapshot_id, best_bet_id) → vb-…` in `snapshots.py`; prediction and value-bet identities are lineage-bound and not interchangeable. Verified by Matrix #18 and the Pattern-1 suite.
- **A5-D6 (lineage-only counters):** `version_counters(lineage PK, version)`; the two lineages advance independently. Verified by Matrix #3/#20.
- **A5-D7 (Pattern 1):** `prediction_persistence.persist_prediction` runs A+B+C and (when a value bet is present) A2+B2+C2 in ONE caller-owned transaction; a dependent domain-write failure (e.g., FK violation) rolls back the whole transaction — allocation, snapshot, and domain rows all absent. Wired into `prediction_pipeline.run_pipeline()` behind `A5_PIPELINE_DSN`; when the env var is unset the **legacy independent-write path runs unchanged** (no default runtime change). Verified by `tests/test_pipeline_pattern1_integration.py` (5 tests) against a `006`+`007`+legacy-schema DB (`a5_pattern1`).
- **A5-D8 (idempotency/conflict):** identical reuse returns the existing accepted reference as a no-op (no new domain row, counter not advanced); conflicting reuse fails closed. Verified by Matrix #4–#5, #10–#13 and a re-run-is-noop test.
- **Verification:** Matrix #1–#20 **green (20/20)** on isolated PG (`a5_verify`); Pattern-1 integration **5/5**; affected-suite regression **180 passed**. Isolation evidence: local socket `/tmp/opencode/a5_pgsock`, port `55433`, data dir `/tmp/opencode/a5_pgdata`; `footyedge_allocator` `NOLOGIN`/`NOBYPASSRLS`/non-superuser; `allocate_next` `SECURITY DEFINER` with pinned `search_path`; RLS `ENABLE`+`FORCE` on `version_counters`/`snapshot_versions`.
- **Preserved known failure (out of A5 scope):** `tests/test_ledger.py::test_exposure_tracking` (`AssertionError: Expected 700, got None`) — unrelated, intentionally not touched.

**Open items requiring OWNER decision before any production cutover (not resolved locally):**
1. **A5-D7 production cutover** — setting `A5_PIPELINE_DSN` to the live Supabase Postgres DSN and granting the pipeline role `INSERT`/`SELECT` on `predictions`/`value_bets`/`matches` plus `EXECUTE` on `public.allocate_next` is a live-DB/deployment change; until then the pipeline default remains the legacy path.
2. **A5-T3 provider-trust wiring** — the pipeline branch currently passes `provider_outcome="verified"`; the unverified/conflicting gate mechanism is implemented and tested (Matrix #10/#11, Pattern-1 #3), but mapping the model provider's actual classification into `provider_outcome` is a follow-up requiring owner direction.
3. **Migration 006 `anon`/`authenticated` grant reconciliation** (flagged in "Security Concern" above) and the A5-D2 table-ownership / `FORCE ROW LEVEL SECURITY` documentation remain pre-production documentation/prerequisite work.

## Next Step

Local Stage 1 implementation + isolated-PostgreSQL verification of `A5-D1`..`A5-D8` is complete (Matrix #1–#20 green, Pattern-1 integration green, 180-test regression green; local only, no `CLOSED—VERIFIED`). The next actions are **owner decisions / pre-production documentation**, not further local coding: (1) decide the A5-D7 production-cutover ordering, DSN, and pipeline-role grants; (2) direct the A5-T3 provider-outcome wiring; (3) reconcile the migration-006 grants and complete the A5-D2 ownership/`FORCE RLS` documentation. Staging/production, live migration, deployment, settlement-write, secret/external-config, and all Git operations remain prohibited until the owner authorizes them.
