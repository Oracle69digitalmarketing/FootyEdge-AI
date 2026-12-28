"""A5 application-layer contract tests (offline only).

These tests verify the stable allocator result contract and deterministic
offline simulator behavior. They do NOT prove PostgreSQL atomicity,
privileges, RLS, or transaction ownership.
"""
import pytest

from version_stamp import (
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    OfflineAllocatorSimulator,
    PostgresAllocator,
    ALLOCATION_OUTCOMES,
    allocation_result_for_serialization_failure,
    get_version_counter,
    validate_allocator_identity,
)


@pytest.fixture(autouse=True)
def _clear_state():
    from version_stamp import _VERSION_COUNTERS, _allocator_snapshot_registry
    _VERSION_COUNTERS.clear()
    _allocator_snapshot_registry.clear()


def test_outcome_set_matches_contract():
    assert ALLOCATION_OUTCOMES == {"created", "identical", "conflicting", "unverified", "rejected"}


def test_created_result_has_stable_contract_fields():
    r = OfflineAllocatorSimulator().allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    assert r.outcome == "created"
    assert r.lineage == LINEAGE_PREDICTION
    assert r.snapshot_identity == "s1"
    assert r.allocated_version == 1
    assert r.existing_version is None
    assert r.content_hash == "h1"
    assert r.contract_version == "1.0.0"
    assert r.failure_reason is None
    # legacy compatibility
    assert r.accepted is True
    assert r.reason == "new_snapshot"
    assert r.version_counter.version == 1


def test_identical_retry_does_not_advance_counter():
    sim = OfflineAllocatorSimulator()
    r1 = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    r2 = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    assert r1.outcome == "created"
    assert r2.outcome == "identical"
    assert r2.allocated_version is None
    assert r2.existing_version == 1
    assert r2.accepted is True
    assert r2.reason == "exact_duplicate"
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_conflicting_content_does_not_advance_or_overwrite():
    sim = OfflineAllocatorSimulator()
    r1 = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    r2 = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h2")
    r3 = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    assert r1.outcome == "created"
    assert r2.outcome == "conflicting"
    assert r2.failure_reason == "content_hash_conflict"
    assert r2.allocated_version is None
    assert r2.existing_version == 1
    assert r2.accepted is False
    assert r3.outcome == "identical"  # original not overwritten
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_invalid_lineage_rejected():
    r = OfflineAllocatorSimulator().allocate_next("bad_lineage", "s1", "h1")
    assert r.outcome == "rejected"
    assert r.failure_reason == "invalid_identity"
    assert r.accepted is False


def test_invalid_snapshot_id_rejected():
    r = OfflineAllocatorSimulator().allocate_next(LINEAGE_PREDICTION, "", "h1")
    assert r.outcome == "rejected"
    assert r.failure_reason == "invalid_snapshot_id"


def test_invalid_content_hash_rejected():
    r = OfflineAllocatorSimulator().allocate_next(LINEAGE_PREDICTION, "s1", "")
    assert r.outcome == "rejected"
    assert r.failure_reason == "invalid_content_hash"


def test_unverified_provider_preserves_state():
    sim = OfflineAllocatorSimulator()
    sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    r = sim.allocate_next(LINEAGE_PREDICTION, "s2", "h2", provider_outcome="unverified")
    assert r.outcome == "unverified"
    assert r.allocated_version is None
    assert r.existing_version == 1
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_conflicting_provider_preserves_state():
    sim = OfflineAllocatorSimulator()
    sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    r = sim.allocate_next(LINEAGE_PREDICTION, "s2", "h2", provider_outcome="conflicting")
    assert r.outcome == "conflicting"
    assert r.failure_reason == "conflicting_provider_result"
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_serialization_exhausted_result():
    sim = OfflineAllocatorSimulator()
    sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    r = allocation_result_for_serialization_failure(LINEAGE_PREDICTION, "s2", "h2")
    assert r.outcome == "rejected"
    assert r.failure_reason == "serialization_exhausted"
    assert r.allocated_version is None
    assert r.existing_version == 1
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_lineage_scopes_independent():
    sim = OfflineAllocatorSimulator()
    a = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    b = sim.allocate_next(LINEAGE_VALUE_BET, "s1", "h1")
    assert a.allocated_version == 1
    assert b.allocated_version == 1
    assert get_version_counter(LINEAGE_PREDICTION).version == 1
    assert get_version_counter(LINEAGE_VALUE_BET).version == 1


def test_postgres_allocator_requires_connection_not_fake_atomic():
    with pytest.raises(TypeError, match="PostgresAllocator requires a psycopg connection"):
        PostgresAllocator(None).allocate_next(LINEAGE_PREDICTION, "s1", "h1", db_transaction_body=lambda: None)


def test_validate_identity():
    assert validate_allocator_identity("bad", "s", "h") == "invalid_identity"
    assert validate_allocator_identity(LINEAGE_PREDICTION, "", "h") == "invalid_snapshot_id"
    assert validate_allocator_identity(LINEAGE_PREDICTION, "s", " ") == "invalid_content_hash"
    assert validate_allocator_identity(LINEAGE_PREDICTION, "s", "h") is None

def test_domain_write_decision_for_created_duplicate_conflict_unverified_rejected():
    from version_stamp import domain_write_decision, allocation_result_for_serialization_failure
    sim = OfflineAllocatorSimulator()
    created = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    identical = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    conflict = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h2")
    unverified = sim.allocate_next(LINEAGE_PREDICTION, "s2", "h2", provider_outcome="unverified")
    rejected = OfflineAllocatorSimulator().allocate_next("bad", "s1", "h1")
    exhausted = allocation_result_for_serialization_failure(LINEAGE_PREDICTION, "s3", "h3")

    assert domain_write_decision(created)["persist_domain_write"] is True
    assert domain_write_decision(created)["allocated_version"] == 1
    assert domain_write_decision(identical) == {
        "outcome": "identical", "persist_domain_write": False, "lineage": LINEAGE_PREDICTION,
        "snapshot_identity": "s1", "allocated_version": None, "existing_version": 1,
        "content_hash": "h1", "failure_reason": None,
    }
    d = domain_write_decision(conflict)
    assert d["persist_domain_write"] is False and d["failure_reason"] == "content_hash_conflict"
    assert domain_write_decision(unverified)["persist_domain_write"] is False
    assert domain_write_decision(rejected)["persist_domain_write"] is False
    assert domain_write_decision(exhausted)["failure_reason"] == "serialization_exhausted"


def test_build_allocation_request_validates_identity():
    from version_stamp import build_allocation_request
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="s1", content_hash="h1")
    assert req.lineage == LINEAGE_PREDICTION and req.snapshot_id == "s1" and req.content_hash == "h1"
    with pytest.raises(ValueError):
        build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="", content_hash="h1")

def test_accepted_snapshot_ref_only_for_accepted_outcomes():
    from version_stamp import accepted_snapshot_ref_from_result
    sim = OfflineAllocatorSimulator()
    created = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    identical = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    conflict = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h2")
    rejected = OfflineAllocatorSimulator().allocate_next("bad", "s1", "h1")
    ref = accepted_snapshot_ref_from_result(created)
    assert ref is not None and ref.version == 1 and ref.snapshot_id == "s1"
    ref2 = accepted_snapshot_ref_from_result(identical)
    assert ref2 is not None and ref2.version == 1
    assert accepted_snapshot_ref_from_result(conflict) is None
    assert accepted_snapshot_ref_from_result(rejected) is None

def test_prediction_allocation_request_uses_d42_semantic_hash():
    from version_stamp import build_prediction_allocation_request
    base = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
    }
    req1 = build_prediction_allocation_request(snapshot_id="snap-1", prediction_payload={**base, "confidence": 0.9, "kelly_percentage": 0.02})
    req2 = build_prediction_allocation_request(snapshot_id="snap-1", prediction_payload={**base, "confidence": 0.1, "kelly_percentage": 0.99})
    assert req1.content_hash == req2.content_hash  # explanation fields excluded
    assert req1.lineage == LINEAGE_PREDICTION

def test_should_persist_domain_write_only_on_created():
    from version_stamp import should_persist_domain_write
    sim = OfflineAllocatorSimulator()
    created = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    identical = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h1")
    conflicting = sim.allocate_next(LINEAGE_PREDICTION, "s1", "h2")
    unverified = sim.allocate_next(LINEAGE_PREDICTION, "s2", "h2", provider_outcome="unverified")
    rejected = OfflineAllocatorSimulator().allocate_next("bad", "s1", "h1")
    assert should_persist_domain_write(created) is True
    assert should_persist_domain_write(identical) is False
    assert should_persist_domain_write(conflicting) is False
    assert should_persist_domain_write(unverified) is False
    assert should_persist_domain_write(rejected) is False
