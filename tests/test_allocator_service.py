import pytest

from allocator_service import (
    AllocationServiceError,
    PipelineWritePlan,
    allocate_snapshot,
    ensure_ledger_reference,
    plan_prediction_write,
)
from version_stamp import (
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    OfflineAllocatorSimulator,
    PostgresAllocator,
    build_allocation_request,
    get_version_counter,
)


@pytest.fixture(autouse=True)
def _clear_state():
    from version_stamp import _VERSION_COUNTERS, _allocator_snapshot_registry
    _VERSION_COUNTERS.clear()
    _allocator_snapshot_registry.clear()


def _payload(**overrides):
    base = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
    }
    base.update(overrides)
    return base


def test_plan_prediction_write_created_exposes_ref():
    sim = OfflineAllocatorSimulator()
    plan = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=sim)
    assert isinstance(plan, PipelineWritePlan)
    assert plan.outcome == "created"
    assert plan.may_write_domain_record is True
    ref = plan.accepted_snapshot_ref
    assert ref is not None
    assert ref.lineage == LINEAGE_PREDICTION
    assert ref.snapshot_id == "snap-1"
    assert ref.version == 1


def test_plan_prediction_write_identical_returns_existing_ref_no_write():
    sim = OfflineAllocatorSimulator()
    plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=sim)
    plan = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=sim)
    assert plan.outcome == "identical"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref.version == 1
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_plan_prediction_write_conflict_blocks_write():
    sim = OfflineAllocatorSimulator()
    plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(home_xg=1.2), allocator=sim)
    plan = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(home_xg=9.9), allocator=sim)
    assert plan.outcome == "conflicting"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref is None
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_unverified_and_rejected_block_write():
    sim = OfflineAllocatorSimulator()
    plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=sim)
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-2", content_hash="h2")
    unverified = allocate_snapshot(req, allocator=sim, provider_outcome="unverified")
    assert unverified["persist_domain_write"] is False
    assert unverified["outcome"] == "unverified"
    with pytest.raises(Exception):
        build_allocation_request(lineage="bad", snapshot_id="s", content_hash="h")


def test_rejected_invalid_identity_blocks_write():
    sim = OfflineAllocatorSimulator()
    res = sim.allocate_next("bad", "s1", "h1")
    d = {"outcome": res.outcome, "persist_domain_write": res.outcome == "created"}
    assert d["persist_domain_write"] is False


def test_ledger_reference_required_and_validated():
    sim = OfflineAllocatorSimulator()
    plan = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=sim)
    ref = plan.accepted_snapshot_ref
    assert ensure_ledger_reference(ref) == ref
    with pytest.raises(AllocationServiceError):
        ensure_ledger_reference(None)
    with pytest.raises(AllocationServiceError):
        ensure_ledger_reference("bad")


def test_production_allocator_requires_connection():
    with pytest.raises(TypeError, match="PostgresAllocator requires a psycopg connection"):
        plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(), allocator=PostgresAllocator(None))


def test_counter_scope_is_lineage_only_and_rejects_entity_id():
    from version_stamp import resolve_counter_scope
    scope = resolve_counter_scope(LINEAGE_PREDICTION)
    assert scope.scope_key == LINEAGE_PREDICTION
    with pytest.raises(ValueError):
        resolve_counter_scope(LINEAGE_PREDICTION, "entity-123")


def test_entity_scope_request_is_rejected():
    sim = OfflineAllocatorSimulator()
    with pytest.raises(ValueError):
        plan_prediction_write(
            snapshot_id="snap-1",
            prediction_payload=_payload(),
            allocator=sim,
            scope_entity_id="entity-123",
        )


def test_duplicate_returns_existing_ref_after_new_version_exists():
    sim = OfflineAllocatorSimulator()
    d1 = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(home_xg=1.0), allocator=sim)
    d2 = plan_prediction_write(snapshot_id="snap-2", prediction_payload=_payload(home_xg=2.0), allocator=sim)
    d1_retry = plan_prediction_write(snapshot_id="snap-1", prediction_payload=_payload(home_xg=1.0), allocator=sim)
    assert d1.accepted_snapshot_ref.version == 1
    assert d2.accepted_snapshot_ref.version == 2
    assert d1_retry.outcome == "identical"
    assert d1_retry.accepted_snapshot_ref.version == 1
    assert get_version_counter(LINEAGE_PREDICTION).version == 2
