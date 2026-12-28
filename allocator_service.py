"""Application-layer allocator service boundary (A5).

All eight A5 decisions are approved architecturally (2026-12-27).
Application-generated stable identities (A5-D5) and lineage-only counter scope
(A5-D6) are enforced here; PostgreSQL atomicity and transaction ownership are
provided by the caller-owned Pattern 1 transaction (A5-D7).
"""
from __future__ import annotations

from typing import Any, Callable, NamedTuple

from version_stamp import (
    AllocationRequest,
    AllocatorInterface,
    OfflineAllocatorSimulator,
    accepted_snapshot_ref_from_result,
    build_prediction_allocation_request,
    build_value_bet_allocation_request,
    domain_write_decision,
    validate_accepted_snapshot_ref,
)


class AllocationServiceError(ValueError):
    pass


class PipelineWritePlan(NamedTuple):
    """Concrete application-layer plan for a pipeline domain write.

    With PostgresAllocator, the caller-owned db_transaction_body already ran in
    the same transaction when outcome == "created"; this plan reports that result.
    Offline simulators perform no DB writes and provide no atomicity.
    """
    action: str  # "persist" | "noop" | "reject"
    outcome: str
    request: AllocationRequest
    accepted_snapshot_ref: Any
    failure_reason: str | None
    domain_payload: dict

    @property
    def may_write_domain_record(self) -> bool:
        return self.action == "persist"


def _failed_provider_decision(request, provider_outcome: str) -> dict:
    """A5-T3 fail-closed gate: no allocation call, no counter advance, no domain row."""
    return {
        "outcome": provider_outcome,
        "persist_domain_write": False,
        "lineage": request.lineage,
        "snapshot_identity": request.snapshot_id,
        "allocated_version": None,
        "existing_version": None,
        "content_hash": request.content_hash,
        "failure_reason": f"{provider_outcome}_provider_result",
        "accepted_snapshot_ref": None,
        "request": request,
    }


def allocate_snapshot(
    request: AllocationRequest,
    *,
    allocator: AllocatorInterface,
    db_transaction_body: Callable | None = None,
    provider_outcome: str | None = None,
) -> dict:
    """Run allocation through explicit allocator interface and return decision.

    A5-T3 (Matrix #10): unverified/conflicting provider results fail closed
    BEFORE any allocator call — no allocate_next() and no counter advance.
    db_transaction_body executes inside the same caller-owned transaction for
    real allocators only when the allocation outcome is "created".
    """
    if not isinstance(request, AllocationRequest):
        raise AllocationServiceError("request must be AllocationRequest")
    if not isinstance(allocator, AllocatorInterface):
        raise AllocationServiceError("allocator must implement AllocatorInterface")
    if request.scope_entity_id is not None:
        raise AllocationServiceError("entity-scoped counters are not approved (A5-D6)")
    if provider_outcome in ("unverified", "conflicting"):
        return _failed_provider_decision(request, provider_outcome)

    result = allocator.allocate_next(
        request.lineage,
        request.snapshot_id,
        request.content_hash,
        db_transaction_body=db_transaction_body,
    )

    decision = domain_write_decision(result)
    ref = accepted_snapshot_ref_from_result(result)
    decision["accepted_snapshot_ref"] = ref
    decision["request"] = request
    return decision


def plan_prediction_write(
    *,
    snapshot_id: str,
    prediction_payload: dict,
    allocator: AllocatorInterface,
    scope_entity_id: str | None = None,
    db_transaction_body: Callable | None = None,
    provider_outcome: str | None = None,
) -> PipelineWritePlan:
    req = build_prediction_allocation_request(snapshot_id=snapshot_id, prediction_payload=prediction_payload, scope_entity_id=scope_entity_id)
    decision = allocate_snapshot(req, allocator=allocator, db_transaction_body=db_transaction_body, provider_outcome=provider_outcome)
    action = "persist" if decision["persist_domain_write"] else ("noop" if decision["outcome"] == "identical" else "reject")
    if action == "persist" and decision["accepted_snapshot_ref"] is None:
        raise AllocationServiceError("created outcome missing accepted_snapshot_ref")
    return PipelineWritePlan(
        action=action,
        outcome=decision["outcome"],
        request=req,
        accepted_snapshot_ref=decision["accepted_snapshot_ref"],
        failure_reason=decision["failure_reason"],
        domain_payload=prediction_payload,
    )


def plan_value_bet_write(
    *,
    value_bet_payload: dict,
    value_bet_id: str | None = None,
    snapshot_id: str | None = None,
    allocator: AllocatorInterface,
    scope_entity_id: str | None = None,
    db_transaction_body: Callable | None = None,
    provider_outcome: str | None = None,
) -> PipelineWritePlan:
    req = build_value_bet_allocation_request(
        value_bet_id=value_bet_id,
        snapshot_id=snapshot_id,
        value_bet_payload=value_bet_payload,
        scope_entity_id=scope_entity_id,
    )
    decision = allocate_snapshot(req, allocator=allocator, db_transaction_body=db_transaction_body, provider_outcome=provider_outcome)
    action = "persist" if decision["persist_domain_write"] else ("noop" if decision["outcome"] == "identical" else "reject")
    if action == "persist" and decision["accepted_snapshot_ref"] is None:
        raise AllocationServiceError("created outcome missing accepted_snapshot_ref")
    return PipelineWritePlan(
        action=action,
        outcome=decision["outcome"],
        request=req,
        accepted_snapshot_ref=decision["accepted_snapshot_ref"],
        failure_reason=decision["failure_reason"],
        domain_payload=value_bet_payload,
    )


def ensure_ledger_reference(accepted_snapshot_ref: Any) -> Any:
    """Ledger must consume an already-accepted snapshot reference.

    Ledger recording NEVER allocates a prediction version.
    """
    from version_stamp import validate_accepted_snapshot_ref

    ok, reason = validate_accepted_snapshot_ref(accepted_snapshot_ref)
    if not ok:
        raise AllocationServiceError(reason or "invalid accepted_snapshot_ref")
    return accepted_snapshot_ref


def build_ledger_record_from_accepted_snapshot(
    *,
    accepted_snapshot_ref: Any,
    fixture_event_id: str,
    market: str,
    selection: str,
    model_probability: float,
    decimal_odds: float,
    kickoff_utc: str,
    prediction_timestamp_utc: str,
    proposed_stake_cents: int = 0,
    model_version: str | None = None,
) -> dict:
    """Build ledger record payload without allocating versions.

    The accepted snapshot ref is the only version source. This does not write
    to DB and does not call allocator interfaces.
    """
    ref = ensure_ledger_reference(accepted_snapshot_ref)
    mv = model_version or f"{ref.lineage}:v{ref.version}:{ref.content_hash[:12]}"
    return {
        "fixture_event_id": fixture_event_id,
        "market": market,
        "selection": selection,
        "model_probability": model_probability,
        "decimal_odds": decimal_odds,
        "kickoff_utc": kickoff_utc,
        "prediction_timestamp_utc": prediction_timestamp_utc,
        "proposed_stake_cents": proposed_stake_cents,
        "model_version": mv,
        "accepted_snapshot_ref": ref,
    }
