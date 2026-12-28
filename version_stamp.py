"""Phase 17L A4 — Hybrid Version-Stamp tests (offline only).

No network, no database, no live Supabase calls.

Covers A4 Variant B (2026-12-20, Option C):
  - Independent version counters across separate snapshot lineages.
  - Monotonic integer allocation within one lineage.
  - Identical retry detection.
  - Same-version conflicting content fails closed.
  - New versions are immutable.
  - Timestamp independence (timestamps informational only).
  - Opaque provider-version tokens (no numeric/lexical ordering assumptions).
  - Stale, identical, conflicting and unverified provider results.
  - Compatibility with D1, D4.2 and D5.
"""

from __future__ import annotations

from collections import namedtuple
from typing import Any, Dict, NamedTuple, Set

# ---------------------------------------------------------------------------
# Lineages / counter scope (A5-D6 approved 2026-12-27)
# ---------------------------------------------------------------------------
# Complete counter scope is lineage-scoped integer counters:
# prediction_snapshot and model_value_bet_snapshot. Counter key is lineage;
# no entity_id in the counter primary key and no delimiter-concatenated keys.

from snapshots import LINEAGE_PREDICTION, LINEAGE_VALUE_BET, validate_snapshot_instance_identity

CANONICAL_LINEAGES = (LINEAGE_PREDICTION, LINEAGE_VALUE_BET)


class CounterScope(NamedTuple):
    """Lineage-only counter scope identity (A5-D6 approved 2026-12-27)."""
    lineage: str

    @property
    def scope_key(self) -> str:
        return self.lineage


def resolve_counter_scope(lineage: str, entity_id: str | None = None) -> CounterScope:
    if not isinstance(lineage, str) or not lineage.strip():
        raise ValueError("lineage must be non-empty")
    if lineage not in CANONICAL_LINEAGES:
        raise ValueError("invalid_identity")
    if entity_id is not None:
        raise ValueError("entity_id is not part of the approved lineage counter scope (A5-D6)")
    return CounterScope(lineage=lineage)


def describe_counter_scope(lineage: str, entity_id: str | None = None) -> dict:
    """Return explicit application-layer lineage-scoped counter representation."""
    scope = resolve_counter_scope(lineage, entity_id)
    return {
        "lineage": scope.lineage,
        "lineage_label": scope.lineage,
        "entity_id": None,
        "scope_key": scope.scope_key,
        "lineage_scoped_counter": True,
        "complete_entity_scope": list(CANONICAL_LINEAGES),
        "decision_6_approved": "2026-12-27",
        "decision_6_complete_entity_scope_open": False,
    }

# ---------------------------------------------------------------------------
# VersionCounter — immutable counter per lineage
# ---------------------------------------------------------------------------

VersionCounter = NamedTuple("VersionCounter", [("lineage", str), ("version", int)])

VersionCounter.with_increment = lambda self: VersionCounter(
    lineage=self.lineage, version=self.version + 1
)

# ---------------------------------------------------------------------------
# _VERSION_COUNTERS — module-level in-memory tracker (test-only).
#    Do NOT use as authoritative source in production.
#    The PostgreSQL-backed allocator (allocate_next SECURITY DEFINER function)
#    is the source of truth.
# ---------------------------------------------------------------------------

_VERSION_COUNTERS: Dict[str, VersionCounter] = {}

# ---------------------------------------------------------------------------
# _allocator_snapshot_registry — module-level registry simulating
#    PostgreSQL snapshot_versions table for test purposes.
#    This is a TEST-ONLY artifact; the real enforcement is in PostgreSQL.
#    MUST NOT become the authoritative uniqueness enforcement mechanism.
# ---------------------------------------------------------------------------

_allocator_snapshot_registry: Dict[str, Set[tuple]] = {}

# ---------------------------------------------------------------------------
# SnapshotVersion — snapshot record representation
# ---------------------------------------------------------------------------

class SnapshotVersion(NamedTuple):
    lineage: str
    version: int
    snapshot_id: str
    content_hash: str
    contract_version: str
    created_at: str  # ISO 8601

    def identity(self) -> tuple:
        return (self.lineage, self.version)


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def get_version_counter(lineage: str) -> VersionCounter:
    """Return the current version counter for *lineage*, initialising at 0."""
    if lineage not in _VERSION_COUNTERS:
        _VERSION_COUNTERS[lineage] = VersionCounter(lineage=lineage, version=0)
    return _VERSION_COUNTERS[lineage]


def next_version(
    lineage: str,
    snapshot_id: str,
    content_hash: str,
) -> SnapshotVersion:
    """Advance the counter and return the next SnapshotVersion for *lineage*.

    The *content_hash* is the event fingerprint used for idempotency
    tracking (A4 / D4.2).
    """
    from datetime import datetime, timezone

    counter = get_version_counter(lineage)
    new_counter = counter.with_increment()
    _VERSION_COUNTERS[lineage] = new_counter
    return SnapshotVersion(
        lineage=lineage,
        version=new_counter.version,
        snapshot_id=snapshot_id,
        content_hash=content_hash,
        contract_version="1.0.0",
        created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )


class ProviderResultComparison(NamedTuple):
    outcome: str
    evidence: dict

def compare_provider_result(
    provider_token: str,
    provider_evidence: dict,
    accepted_version: int,
    accepted_timestamp: str,
    accepted_content_hash: str = "",
) -> ProviderResultComparison:
    """Compare provider result and return outcome.

    Outcomes (exclusive):
    - "newer"    — explicit ordering evidence establishes newer
    - "stale"    — explicit ordering evidence establishes stale
    - "identical" — identical token and matching content hash
    - "conflicting" — same identity but different content (when explicit)
    - "unverified" — insufficient evidence to determine ordering

    Timestamps are informational only and never determine ordering.
    """
    evidence: Dict[str, str] = {}

    # No token at all -> unverified
    if not provider_token:
        evidence["reason"] = "no_provider_token"
        return ProviderResultComparison(outcome="unverified", evidence=evidence)

    content_hash = provider_evidence.get("content_hash", "")

    # Identical token + matching content hash -> identical
    if content_hash and accepted_content_hash and content_hash == accepted_content_hash:
        return ProviderResultComparison(outcome="identical", evidence={})

    # Same token but different content hash -> conflicting (if explicit evidence)
    if content_hash and accepted_content_hash and content_hash != accepted_content_hash:
        evidence["reason"] = "content_hash_mismatch"
        return ProviderResultComparison(outcome="conflicting", evidence=evidence)

    # Has sequence_number evidence -> can establish ordering
    if "sequence_number" in provider_evidence:
        seq = provider_evidence.get("sequence_number")
        if isinstance(seq, int) and seq > accepted_version:
            evidence["reason"] = "sequence_number_newer"
            return ProviderResultComparison(outcome="newer", evidence=evidence)
        elif isinstance(seq, int) and seq < accepted_version:
            evidence["reason"] = "sequence_number_stale"
            return ProviderResultComparison(outcome="stale", evidence=evidence)
        else:
            evidence["reason"] = "sequence_number_equal_or_unknown"
            return ProviderResultComparison(outcome="unverified", evidence=evidence)

    # Only timestamp or no evidence -> unverified (timestamps are informational only)
    evidence["reason"] = "no_ordering_evidence"
    return ProviderResultComparison(outcome="unverified", evidence=evidence)

# ---------------------------------------------------------------------------
# AllocatorInterface — with allocate_next method
# ---------------------------------------------------------------------------

class AllocatorResult(NamedTuple):
    """Stable A5 allocator result contract (application-layer).

    `outcome` is the canonical field. Legacy fields (`version_counter`,
    `accepted`, `reason`) are preserved for backward compatibility with the
    existing offline tests.
    """
    outcome: str
    lineage: str
    snapshot_identity: str
    allocated_version: int | None
    existing_version: int | None
    content_hash: str
    contract_version: str
    failure_reason: str | None
    # Legacy compatibility (offline tests / prior interface)
    version_counter: VersionCounter
    accepted: bool
    reason: str

    @property
    def is_created(self) -> bool:
        return self.outcome == "created"

    @property
    def is_duplicate(self) -> bool:
        return self.outcome == "identical"

    @property
    def is_conflict(self) -> bool:
        return self.outcome == "conflicting"


def _result(
    *,
    outcome: str,
    lineage: str,
    snapshot_id: str,
    content_hash: str,
    allocated_version: int | None,
    existing_version: int | None,
    failure_reason: str | None,
) -> AllocatorResult:
    # Legacy mapping: preserve old reason names used by existing offline tests.
    legacy_reason = {
        "created": "new_snapshot",
        "identical": "exact_duplicate",
        "conflicting": "conflict",
        "rejected": "invalid_identity" if failure_reason in {"invalid_identity", "invalid_snapshot_id", "invalid_content_hash"} else "rejected",
        "unverified": "unverified",
    }.get(outcome, outcome)
    version_num = allocated_version if allocated_version is not None else (existing_version or 0)
    accepted = outcome in ("created", "identical")
    return AllocatorResult(
        outcome=outcome,
        lineage=lineage,
        snapshot_identity=snapshot_id,
        allocated_version=allocated_version,
        existing_version=existing_version,
        content_hash=content_hash,
        contract_version="1.0.0",
        failure_reason=failure_reason,
        version_counter=VersionCounter(lineage=lineage, version=version_num),
        accepted=accepted,
        reason=legacy_reason,
    )


class AllocatorInterface:
    """Production allocator interface (no DB implementation here).

    The real allocation must run in PostgreSQL (migration 006 / allocate_next
    SECURITY DEFINER function) inside an owner-approved transaction boundary.
    This interface does NOT execute SQL and MUST NOT be treated as production
    atomicity.
    """

    def allocate_next(
        self,
        lineage: str,
        snapshot_id: str,
        content_hash: str,
        *,
        db_transaction_body: callable,
    ) -> AllocatorResult:
        raise NotImplementedError(
            "Production allocation requires an approved PostgreSQL transaction "
            "boundary. Use OfflineAllocatorSimulator for deterministic offline tests only."
        )


def validate_allocator_identity(lineage: str, snapshot_id: str, content_hash: str) -> str | None:
    """Return failure_reason when identity is invalid, else None.

    Enforces A5-D5 typed snapshot-instance identity (prediction `snapshot_id`,
    model value-bet `value_bet_id`, no interchange) and A5-D6 canonical lineage scope.
    """
    instance_failure = validate_snapshot_instance_identity(lineage, snapshot_id)
    if instance_failure is not None:
        return instance_failure
    if not isinstance(content_hash, str) or not content_hash.strip():
        return "invalid_content_hash"
    return None


class OfflineAllocatorSimulator(AllocatorInterface):
    """Deterministic OFFLINE simulator for unit tests only.

    NOT production-safe: uses in-memory state, no DB locks, no transaction,
    no RLS/privilege enforcement, no cross-process atomicity.
    """

    def allocate_next(
        self,
        lineage: str,
        snapshot_id: str,
        content_hash: str,
        *,
        db_transaction_body: callable | None = None,
        provider_outcome: str | None = None,
    ) -> AllocatorResult:
        # db_transaction_body is accepted for interface parity but NOT executed.
        # This simulator provides no transaction/atomicity guarantees.
        """Simulate A5 allocation outcomes deterministically.

        provider_outcome: when "unverified" or "conflicting", accepted state is
        preserved and no counter advances (A4/A5 rule). "identical" is handled
        by content identity check.
        """
        failure = validate_allocator_identity(lineage, snapshot_id, content_hash)
        if failure is not None:
            return _result(outcome="rejected", lineage=lineage, snapshot_id=snapshot_id,
                           content_hash=content_hash or "", allocated_version=None,
                           existing_version=None, failure_reason=failure)

        # Provider-result gate (A4): unverified/conflicting provider evidence
        # must preserve accepted state and never advance counters.
        if provider_outcome == "unverified":
            counter = get_version_counter(lineage)
            return _result(outcome="unverified", lineage=lineage, snapshot_id=snapshot_id,
                           content_hash=content_hash, allocated_version=None,
                           existing_version=counter.version or None, failure_reason="unverified_provider_result")
        if provider_outcome == "conflicting":
            counter = get_version_counter(lineage)
            return _result(outcome="conflicting", lineage=lineage, snapshot_id=snapshot_id,
                           content_hash=content_hash, allocated_version=None,
                           existing_version=counter.version or None, failure_reason="conflicting_provider_result")

        counter = get_version_counter(lineage)
        lineage_registry = _allocator_snapshot_registry.setdefault(lineage, set())

        existing_for_identity = [
            (ch, ver) for (l, sid, ch, ver) in lineage_registry
            if l == lineage and sid == snapshot_id
        ]
        if existing_for_identity:
            existing_hash, existing_version = max(existing_for_identity, key=lambda item: item[1])
            if existing_hash != content_hash:
                return _result(outcome="conflicting", lineage=lineage, snapshot_id=snapshot_id,
                               content_hash=content_hash, allocated_version=None,
                               existing_version=existing_version, failure_reason="content_hash_conflict")
            return _result(outcome="identical", lineage=lineage, snapshot_id=snapshot_id,
                           content_hash=content_hash, allocated_version=None,
                           existing_version=existing_version, failure_reason=None)

        # New snapshot: advance counter (in-memory simulation only).
        new_counter = counter.with_increment()
        _VERSION_COUNTERS[lineage] = new_counter
        lineage_registry.add((lineage, snapshot_id, content_hash, new_counter.version))
        return _result(outcome="created", lineage=lineage, snapshot_id=snapshot_id,
                       content_hash=content_hash, allocated_version=new_counter.version,
                       existing_version=None, failure_reason=None)

# ---------------------------------------------------------------------------
# A5 database-backed allocator: see supabase_migrations/006 and the local
# remediation migration for the concrete SECURITY DEFINER allocate_next()
# function. Duplicate/conflict detection always precedes counter increment
# (A5-D8); lineage-only counter key (A5-D6); stable caller-supplied identity
# (A5-D5).
# ---------------------------------------------------------------------------

class PostgresAllocator(AllocatorInterface):
    """PostgreSQL-backed allocator using the caller-owned transaction (Pattern 1).

    Runs public.allocate_next() through the caller's psycopg connection/transaction
    and executes db_transaction_body within the same transaction; any domain-write
    failure raises and the caller rolls back both allocation and snapshot
    persistence (A5-D7). This class never commits or rolls back.
    """
    def __init__(self, connection: Any):
        if connection is None or not hasattr(connection, "execute"):
            raise TypeError("PostgresAllocator requires a psycopg connection with execute()")
        self._connection = connection

    def allocate_next(self, lineage: str, snapshot_id: str, content_hash: str, *, db_transaction_body: callable) -> AllocatorResult:
        row = self._connection.execute(
            "SELECT outcome, lineage, snapshot_identity, allocated_version, "
            "existing_version, content_hash, contract_version, failure_reason "
            "FROM public.allocate_next(%s, %s, %s)",
            (lineage, snapshot_id, content_hash),
        ).fetchone()
        if row is None:
            raise RuntimeError("public.allocate_next returned no row")

        outcome, db_lineage, db_identity, allocated_version, existing_version, db_hash, contract_version, failure_reason = row
        if outcome not in ALLOCATION_OUTCOMES:
            raise RuntimeError(f"unexpected allocator outcome: {outcome}")

        result = _result(
            outcome=outcome,
            lineage=db_lineage,
            snapshot_id=db_identity,
            content_hash=db_hash,
            allocated_version=allocated_version,
            existing_version=existing_version,
            failure_reason=failure_reason,
        )
        if outcome == "created" and db_transaction_body is not None:
            db_transaction_body(result)
        return result


ALLOCATION_OUTCOMES = {"created", "identical", "conflicting", "unverified", "rejected"}


def should_persist_domain_write(result: AllocatorResult) -> bool:
    """Application-layer decision helper.

    True only for a newly created allocation. Identical/conflicting/unverified/
    rejected outcomes must NOT create a new domain row or advance accepted state.
    This helper does NOT provide transaction safety.
    """
    return result.outcome == "created"


class AllocationRequest(NamedTuple):
    """Application-layer allocation request (DB-independent).

    `snapshot_id` carries the application-generated stable instance identifier
    (A5-D5): `snapshot_id` for prediction snapshots, `value_bet_id` for model
    value-bet snapshots. Counter scope is lineage-only (A5-D6); `scope_entity_id`
    is rejected when non-None.
    """
    lineage: str
    snapshot_id: str
    content_hash: str
    contract_version: str = "1.0.0"
    scope_entity_id: str | None = None

    @property
    def scope(self) -> CounterScope:
        return resolve_counter_scope(self.lineage, self.scope_entity_id)

    @property
    def idempotency_key(self) -> tuple[str, str, str]:
        """Application-layer idempotency key (A5-D8 approved 2026-12-27).

        Uses (lineage, snapshot_id, content_hash). Same snapshot_id with different
        content_hash is NOT the same idempotency key and must fail closed as
        conflicting identity reuse, not as a duplicate retry.
        """
        return (self.lineage, self.snapshot_id, self.content_hash)

    @property
    def scope_description(self) -> dict:
        return describe_counter_scope(self.lineage, self.scope_entity_id)


def build_allocation_request(*, lineage: str, snapshot_id: str, content_hash: str, scope_entity_id: str | None = None) -> AllocationRequest:
    failure = validate_allocator_identity(lineage, snapshot_id, content_hash)
    if failure is not None:
        raise ValueError(f"invalid allocation identity: {failure}")
    resolve_counter_scope(lineage, scope_entity_id)
    return AllocationRequest(lineage=lineage, snapshot_id=snapshot_id, content_hash=content_hash, contract_version="1.0.0", scope_entity_id=scope_entity_id)


def build_allocation_request_from_normalized_payload(
    *,
    lineage: str,
    snapshot_id: str,
    normalized_payload: dict,
    content_hash: str | None = None,
    scope_entity_id: str | None = None,
) -> AllocationRequest:
    """Build request from an explicit normalized payload.

    Caller provides normalized_payload and may provide a precomputed content_hash.
    If content_hash is omitted, caller must supply it separately; this function
    does not guess D4.2 hashing for unknown lineages.
    """
    if not isinstance(normalized_payload, dict):
        raise ValueError("normalized_payload must be a dict")
    if content_hash is None:
        raise ValueError("content_hash is required when lineage hash function is not specified")
    return build_allocation_request(lineage=lineage, snapshot_id=snapshot_id, content_hash=content_hash, scope_entity_id=scope_entity_id)

def build_prediction_allocation_request(*, snapshot_id: str, prediction_payload: dict, scope_entity_id: str | None = None) -> AllocationRequest:
    """Build allocation request for prediction snapshot (D4.2 semantic hash).

    Caller supplies the application-generated stable prediction `snapshot_id`
    (A5-D5); allocator never generates or replaces it.
    """
    from snapshots import compute_prediction_content_hash
    content_hash = compute_prediction_content_hash(prediction_payload)
    return build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id=snapshot_id, content_hash=content_hash, scope_entity_id=scope_entity_id)


def build_value_bet_allocation_request(
    *,
    value_bet_payload: dict,
    value_bet_id: str | None = None,
    snapshot_id: str | None = None,
    scope_entity_id: str | None = None,
) -> AllocationRequest:
    """Build allocation request for model value-bet snapshot (D4.2 semantic hash).

    Caller supplies the application-generated stable `value_bet_id` (A5-D5);
    allocator never generates or replaces it. `snapshot_id` is accepted as a
    backward-compatible alias for `value_bet_id`.
    """
    if value_bet_id is not None and snapshot_id is not None:
        raise ValueError("provide either value_bet_id or snapshot_id, not both")
    identifier = value_bet_id if value_bet_id is not None else snapshot_id
    if identifier is None:
        raise ValueError("value_bet_id is required")
    from snapshots import compute_model_value_bet_content_hash
    content_hash = compute_model_value_bet_content_hash(value_bet_payload)
    return build_allocation_request(lineage=LINEAGE_VALUE_BET, snapshot_id=identifier, content_hash=content_hash, scope_entity_id=scope_entity_id)


def domain_write_decision(result: AllocatorResult) -> dict:
    """Deterministic caller-facing decision (no DB side effects).

    - created: persist domain row in SAME approved DB transaction as allocation.
    - identical: no-op; return existing version/identity.
    - conflicting/unverified/rejected: do not persist; surface failure_reason.
    """
    return {
        "outcome": result.outcome,
        "persist_domain_write": should_persist_domain_write(result),
        "lineage": result.lineage,
        "snapshot_identity": result.snapshot_identity,
        "allocated_version": result.allocated_version,
        "existing_version": result.existing_version,
        "content_hash": result.content_hash,
        "failure_reason": result.failure_reason,
    }

class AcceptedSnapshotRef(NamedTuple):
    """Reference to an already-accepted snapshot allocation.

    Ledger/pipeline integration must consume this; ledger must NOT allocate a
    new prediction version.
    """
    lineage: str
    snapshot_id: str
    version: int
    content_hash: str
    contract_version: str = "1.0.0"


def accepted_snapshot_ref_from_result(result: AllocatorResult):
    """Return accepted snapshot ref for created/identical outcomes only."""
    if result.outcome == "created" and result.allocated_version is not None:
        v = result.allocated_version
    elif result.outcome == "identical" and result.existing_version is not None:
        v = result.existing_version
    else:
        return None
    return AcceptedSnapshotRef(
        lineage=result.lineage, snapshot_id=result.snapshot_identity, version=v,
        content_hash=result.content_hash, contract_version=result.contract_version,
    )


def validate_accepted_snapshot_ref(ref: object) -> tuple[bool, str | None]:
    """Application-layer validation for ledger/pipeline handoff."""
    if ref is None:
        return False, "missing_accepted_snapshot_ref"
    if not isinstance(ref, AcceptedSnapshotRef):
        return False, "invalid_accepted_snapshot_ref_type"
    if ref.lineage not in CANONICAL_LINEAGES:
        return False, "invalid_lineage"
    if not isinstance(ref.snapshot_id, str) or not ref.snapshot_id.strip():
        return False, "invalid_snapshot_id"
    if not isinstance(ref.version, int) or ref.version < 1:
        return False, "invalid_version"
    if not isinstance(ref.content_hash, str) or not ref.content_hash.strip():
        return False, "invalid_content_hash"
    if ref.contract_version != "1.0.0":
        return False, "invalid_contract_version"
    return True, None


def classify_request_identity(request: AllocationRequest, *, existing_content_hash: str | None) -> str:
    """Classify request against an existing accepted identity.

    - 'new' when no existing content hash.
    - 'exact_duplicate' when same idempotency identity (including content hash).
    - 'conflicting_reuse' when same lineage+snapshot_id but different content hash.

    This prevents confusing a legitimate new version (different snapshot_id) with
    conflicting reuse of an existing identity.
    """
    if existing_content_hash is None:
        return "new"
    if existing_content_hash == request.content_hash:
        return "exact_duplicate"
    return "conflicting_reuse"



def allocation_result_for_serialization_failure(lineage: str, snapshot_id: str, content_hash: str) -> AllocatorResult:
    """Caller-owned retry exhausted (SQLSTATE 40001/40P01 only). No counter advance."""
    existing = get_version_counter(lineage).version if lineage in _VERSION_COUNTERS else None
    return _result(outcome="rejected", lineage=lineage, snapshot_id=snapshot_id,
                   content_hash=content_hash, allocated_version=None,
                   existing_version=existing, failure_reason="serialization_exhausted")

# The Python test-simulation above mirrors this logic for unit-testing
# without a live database connection.

