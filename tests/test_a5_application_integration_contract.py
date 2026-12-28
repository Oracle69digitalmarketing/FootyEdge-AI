"""Targeted A5 application integration contract tests (offline only).

Covers:
- snapshot identity/counter scope representation (A5-D5/A5-D6 approved 2026-12-27)
- idempotency exact-duplicate vs conflicting hash semantics
- duplicate returns existing accepted snapshot ref
- retries/concurrent simulation (deterministic, no DB)
- pipeline service boundary decisions
- ledger accepted snapshot ref validation and no-allocation contract
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from allocator_service import (
    AllocationServiceError,
    PipelineWritePlan,
    allocate_snapshot,
    build_ledger_record_from_accepted_snapshot,
    ensure_ledger_reference,
    plan_prediction_write,
    plan_value_bet_write,
)
from ledger import LedgerDB
from ledger.adapters import RecommendationAdapter
from version_stamp import (
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    AllocationRequest,
    OfflineAllocatorSimulator,
    accepted_snapshot_ref_from_result,
    build_allocation_request,
    build_prediction_allocation_request,
    classify_request_identity,
    describe_counter_scope,
    validate_accepted_snapshot_ref,
)


@pytest.fixture(autouse=True)
def _clear_state():
    from version_stamp import _VERSION_COUNTERS, _allocator_snapshot_registry
    _VERSION_COUNTERS.clear()
    _allocator_snapshot_registry.clear()


def test_counter_scope_is_lineage_only_per_approved_decision_6():
    d = describe_counter_scope(LINEAGE_PREDICTION)
    assert d["lineage_label"] == LINEAGE_PREDICTION
    assert d["entity_id"] is None
    assert d["scope_key"] == LINEAGE_PREDICTION
    assert d["lineage_scoped_counter"] is True
    assert set(d["complete_entity_scope"]) == {LINEAGE_PREDICTION, LINEAGE_VALUE_BET}
    assert d["decision_6_complete_entity_scope_open"] is False

    with pytest.raises(ValueError):
        describe_counter_scope(LINEAGE_PREDICTION, entity_id="match:123")


def test_allocation_request_exposes_idempotency_key_and_lineage_scope():
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")
    assert req.scope.scope_key == LINEAGE_PREDICTION
    assert req.idempotency_key == (LINEAGE_PREDICTION, "snap-1", "hash-1")
    assert req.scope_description["decision_6_complete_entity_scope_open"] is False


def test_exact_duplicate_retry_returns_existing_accepted_snapshot_ref_and_does_not_advance():
    sim = OfflineAllocatorSimulator()
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")
    first = allocate_snapshot(req, allocator=sim)
    second = allocate_snapshot(req, allocator=sim)

    assert first["outcome"] == "created"
    assert first["persist_domain_write"] is True
    assert first["accepted_snapshot_ref"].version == 1

    assert second["outcome"] == "identical"
    assert second["persist_domain_write"] is False
    assert second["accepted_snapshot_ref"] == first["accepted_snapshot_ref"]
    assert second["existing_version"] == 1
    # no counter advance
    from version_stamp import get_version_counter
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_conflicting_hash_same_snapshot_identity_fails_closed_and_returns_no_accepted_ref():
    sim = OfflineAllocatorSimulator()
    req1 = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")
    req2 = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-2")
    first = allocate_snapshot(req1, allocator=sim)
    conflict = allocate_snapshot(req2, allocator=sim)

    assert first["outcome"] == "created"
    assert conflict["outcome"] == "conflicting"
    assert conflict["persist_domain_write"] is False
    assert conflict["accepted_snapshot_ref"] is None
    assert conflict["failure_reason"] == "content_hash_conflict"
    # accepted state preserved
    again = allocate_snapshot(req1, allocator=sim)
    assert again["outcome"] == "identical"
    assert again["accepted_snapshot_ref"].version == 1


def test_legitimate_new_version_with_different_snapshot_id_is_not_conflict():
    sim = OfflineAllocatorSimulator()
    req1 = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")
    req2 = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-2", content_hash="hash-2")
    d1 = allocate_snapshot(req1, allocator=sim)
    d2 = allocate_snapshot(req2, allocator=sim)

    assert d1["outcome"] == "created"
    assert d2["outcome"] == "created"
    assert d1["accepted_snapshot_ref"].version == 1
    assert d2["accepted_snapshot_ref"].version == 2
    assert d2["accepted_snapshot_ref"].snapshot_id == "snap-2"


def test_identity_classifier_distinguishes_new_duplicate_and_conflicting_reuse():
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")
    assert classify_request_identity(req, existing_content_hash=None) == "new"
    assert classify_request_identity(req, existing_content_hash="hash-1") == "exact_duplicate"
    assert classify_request_identity(req, existing_content_hash="hash-2") == "conflicting_reuse"


def test_concurrent_duplicate_simulation_returns_single_created_and_duplicates():
    # Deterministic offline simulation: same idempotency key retried concurrently.
    # This does NOT prove DB atomicity.
    sim = OfflineAllocatorSimulator()
    req = build_allocation_request(lineage=LINEAGE_PREDICTION, snapshot_id="snap-1", content_hash="hash-1")

    def run():
        return allocate_snapshot(req, allocator=sim)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: run(), range(16)))

    created = [r for r in results if r["outcome"] == "created"]
    identical = [r for r in results if r["outcome"] == "identical"]
    assert len(created) == 1
    assert len(identical) == 15
    assert all(r["accepted_snapshot_ref"].version == 1 for r in results)
    from version_stamp import get_version_counter
    assert get_version_counter(LINEAGE_PREDICTION).version == 1


def test_pipeline_plan_created_identical_conflicting_unverified_rejected():
    sim = OfflineAllocatorSimulator()
    payload = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
        "confidence": 0.9,
    }
    created = plan_prediction_write(snapshot_id="pred-1", prediction_payload=payload, allocator=sim)
    assert isinstance(created, PipelineWritePlan)
    assert created.action == "persist"
    assert created.may_write_domain_record is True
    assert created.accepted_snapshot_ref.version == 1

    identical = plan_prediction_write(snapshot_id="pred-1", prediction_payload=payload, allocator=sim)
    assert identical.action == "noop"
    assert identical.may_write_domain_record is False
    assert identical.accepted_snapshot_ref.version == 1

    # conflicting: same snapshot_id, different semantic payload
    bad_payload = {**payload, "home_prob": 0.51, "draw_prob": 0.29}
    conflict = plan_prediction_write(snapshot_id="pred-1", prediction_payload=bad_payload, allocator=sim)
    assert conflict.action == "reject"
    assert conflict.outcome == "conflicting"
    assert conflict.accepted_snapshot_ref is None

    unverified = plan_prediction_write(snapshot_id="pred-2", prediction_payload=payload, allocator=sim, provider_outcome="unverified")
    assert unverified.action == "reject"
    assert unverified.outcome == "unverified"
    assert unverified.accepted_snapshot_ref is None

    # rejected by invalid identity
    with pytest.raises(ValueError):
        plan_prediction_write(snapshot_id="", prediction_payload=payload, allocator=sim)


def test_value_bet_plan_exposes_accepted_ref_for_downstream():
    sim = OfflineAllocatorSimulator()
    vb = {
        "home_team":"A","away_team":"B","market":"m","selection":"s","odds":2.0,"our_probability":0.55,
        "ev":0.1,"status":"active","kelly_percentage":0.02,
    }
    plan = plan_value_bet_write(snapshot_id="vb-1", value_bet_payload=vb, allocator=sim)
    assert plan.outcome == "created"
    assert plan.accepted_snapshot_ref.lineage == LINEAGE_VALUE_BET
    assert plan.accepted_snapshot_ref.version == 1


def test_ledger_ref_validation_rejects_missing_invalid_and_accepts_valid():
    sim = OfflineAllocatorSimulator()
    payload = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
    }
    created = plan_prediction_write(snapshot_id="pred-1", prediction_payload=payload, allocator=sim)
    ref = created.accepted_snapshot_ref

    ok, reason = validate_accepted_snapshot_ref(ref)
    assert ok is True and reason is None
    assert ensure_ledger_reference(ref) == ref

    ok2, reason2 = validate_accepted_snapshot_ref(None)
    assert ok2 is False and reason2 == "missing_accepted_snapshot_ref"
    with pytest.raises(AllocationServiceError):
        ensure_ledger_reference(None)

    ok3, reason3 = validate_accepted_snapshot_ref("bad")
    assert ok3 is False and reason3 == "invalid_accepted_snapshot_ref_type"
    with pytest.raises(AllocationServiceError):
        ensure_ledger_reference("bad")


def test_ledger_record_builder_uses_accepted_ref_and_never_allocates(monkeypatch):
    sim = OfflineAllocatorSimulator()
    payload = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
    }
    plan = plan_prediction_write(snapshot_id="pred-1", prediction_payload=payload, allocator=sim)
    ref = plan.accepted_snapshot_ref

    # prove no allocator call happens
    def boom(*args, **kwargs):
        raise AssertionError("allocator must not be called by ledger builder")
    monkeypatch.setattr(OfflineAllocatorSimulator, "allocate_next", boom)

    rec = build_ledger_record_from_accepted_snapshot(
        accepted_snapshot_ref=ref,
        fixture_event_id="EVT-1",
        market="3-Way Result",
        selection="Home Win",
        model_probability=0.55,
        decimal_odds=1.8,
        kickoff_utc="2026-01-01T10:00:00Z",
        prediction_timestamp_utc="2026-01-01T09:00:00Z",
        proposed_stake_cents=100,
    )
    assert rec["accepted_snapshot_ref"] == ref
    assert rec["model_version"].startswith(f"{ref.lineage}:v{ref.version}:")


def test_ledger_adapter_records_with_accepted_snapshot_ref(tmp_path):
    sim = OfflineAllocatorSimulator()
    payload = {
        "home_team":"A","away_team":"B","home_prob":0.5,"draw_prob":0.3,"away_prob":0.2,
        "home_xg":1.2,"away_xg":1.0,"best_bet_market":"m","best_bet_selection":"s","best_bet_odds":2.0,"best_bet_ev":0.1,
    }
    ref = plan_prediction_write(snapshot_id="pred-1", prediction_payload=payload, allocator=sim).accepted_snapshot_ref
    db = LedgerDB(db_path=str(tmp_path / "ledger.db"))
    try:
        adapter = RecommendationAdapter(db)
        lid = adapter.record_with_accepted_snapshot(
            accepted_snapshot_ref=ref,
            fixture_event_id="EVT-LEDGER-1",
            competition="Test League",
            home_team_id="HOME-1",
            away_team_id="AWAY-1",
            market="3-Way Result",
            selection="Home Win",
            model_probability=0.55,
            decimal_odds=1.8,
            kickoff_utc="2099-01-01T10:00:00Z",
            prediction_timestamp_utc="2099-01-01T09:00:00Z",
            proposed_stake_cents=100,
        )
        rows = db.get_by_status("pending")
        assert any(r["id"] == lid for r in rows)
    finally:
        db.close()


def test_ledger_adapter_rejects_missing_or_invalid_ref(tmp_path):
    db = LedgerDB(db_path=str(tmp_path / "ledger2.db"))
    try:
        adapter = RecommendationAdapter(db)
        with pytest.raises(AllocationServiceError):
            adapter.record_with_accepted_snapshot(
                accepted_snapshot_ref=None,
                fixture_event_id="EVT-LEDGER-2",
                market="3-Way Result",
                selection="Home Win",
                model_probability=0.55,
                decimal_odds=1.8,
                kickoff_utc="2099-01-01T10:00:00Z",
                prediction_timestamp_utc="2099-01-01T09:00:00Z",
            )
        with pytest.raises(AllocationServiceError):
            adapter.record_with_accepted_snapshot(
                accepted_snapshot_ref={"bad": True},
                fixture_event_id="EVT-LEDGER-3",
                market="3-Way Result",
                selection="Home Win",
                model_probability=0.55,
                decimal_odds=1.8,
                kickoff_utc="2099-01-01T10:00:00Z",
                prediction_timestamp_utc="2099-01-01T09:00:00Z",
            )
    finally:
        db.close()
