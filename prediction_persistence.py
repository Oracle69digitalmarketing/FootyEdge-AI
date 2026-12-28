"""A5-D7 Pattern 1 pipeline write path: caller-owned transaction.

Executes, on ONE caller-owned PostgreSQL connection/transaction:
  A - public.allocate_next() via PostgresAllocator
  B - snapshot persistence performed by the same function
  C - dependent domain record writes (predictions row, and when a value
      bet is present the dependent value-bet allocation (A2) + snapshot
      (B2) + value_bets row (C2) in the SAME transaction)

A dependent domain-write failure raises inside step C; the caller-owned
transaction is rolled back as a whole, so no allocation or snapshot
persistence is committed (A5-D7). There is no independent domain write
after allocation and no separate allocation transaction.

A5-D4 retry: application-owned whole-transaction retry, at most
max_retries total attempts, retrying ONLY SQLSTATE 40001
(serialization_failure) and 40P01 (deadlock_detected), with bounded
exponential backoff plus jitter (see execute_with_retry).

A5-D5 identity isolation: prediction and value-bet snapshot IDs are
caller-generated, lineage-bound, and never interchangeable.
"""
from __future__ import annotations

import random as _random
import time as _time
from typing import Any, Callable, NamedTuple

import psycopg

from allocator_service import plan_prediction_write, plan_value_bet_write
from snapshots import build_prediction_snapshot_id, build_value_bet_snapshot_id
from version_stamp import (
    AcceptedSnapshotRef,
    PostgresAllocator,
    accepted_snapshot_ref_from_result,
    allocation_result_for_serialization_failure,
)

RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})

_PREDICTION_COLUMNS = (
    "match_id",
    "home_team",
    "away_team",
    "home_prob",
    "draw_prob",
    "away_prob",
    "home_xg",
    "away_xg",
    "confidence",
    "best_bet_market",
    "best_bet_selection",
    "best_bet_odds",
    "kelly_percentage",
    "over_2_5_prob",
    "btts_prob",
    "model_version",
)

_VALUE_BET_COLUMNS = (
    "prediction_id",
    "match_id",
    "home_team",
    "away_team",
    "market",
    "selection",
    "odds",
    "ev",
    "kelly_percentage",
    "status",
)


class TransactionPersistenceError(RuntimeError):
    """Domain/gate failure inside a caller-owned transaction.

    Raised from within step C (or an inner gate) so the whole transaction
    - including any already-performed allocation (A) and snapshot
    persistence (B) - rolls back atomically (A5-D7).
    """

    def __init__(self, message: str, *, sqlstate: str | None = None):
        super().__init__(message)
        self.sqlstate = sqlstate


class PipelinePersistenceResult(NamedTuple):
    """Outcome of one caller-owned Pattern 1 transaction for one prediction."""

    snapshot_id: str
    action: str  # "persist" | "noop" | "reject"
    outcome: str
    committed: bool
    accepted_snapshot_ref: AcceptedSnapshotRef | None
    prediction_id: int | None
    value_bet_row_id: int | None
    model_version: str | None
    failure_reason: str | None


def _ref_model_version(ref: AcceptedSnapshotRef) -> str:
    """Compact accepted-ref pointer that fits predictions.model_version
    (VARCHAR(20)). Form: v{version}:{content_hash prefix}, hard-capped at
    20 chars so a large counter can never overflow the column. The full
    lineage/version/hash/snapshot_id audit trail lives in snapshot_versions.
    """
    return f"v{ref.version}:{ref.content_hash[:16]}"[:20]


def _insert_row(conn, table: str, columns: tuple, row: dict):
    cols = list(columns)
    cur = conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
        tuple(row[c] for c in cols),
    )
    return cur.fetchone()[0]


def execute_with_retry(
    connection_factory: Callable[[], Any],
    lineage: str,
    snapshot_id: str,
    content_hash: str,
    domain_body: Callable | None = None,
    max_retries: int = 3,
    base_backoff: float = 0.0,
    jitter: bool = True,
    rng: Any | None = None,
    sleep_func: Callable[[float], None] | None = None,
):
    """A5-D4 application-owned whole-transaction retry driver.

    Each attempt opens a FRESH connection from connection_factory(), runs
    the complete logical write (allocation + snapshot + optional domain
    body) on it, and commits or rolls back that connection. ONLY SQLSTATE
    40001 (serialization_failure) and 40P01 (deadlock_detected) are
    retried; at most max_retries total attempts; backoff is bounded
    exponential (base_backoff * 2**(attempt-1)) plus uniform jitter.
    On retry exhaustion a final rejected/"serialization_exhausted"
    allocator result is returned (no re-raise). Any other psycopg.Error
    (including non-retryable SQLSTATEs) fails closed on the first attempt.
    A non-psycopg failure raised inside the domain body (e.g. a logical gate
    rejection) is always rolled back + closed and re-raised unchanged, so no
    partial allocation/snapshot state commits and the connection is never
    leaked; it is never retried. base_backoff=0.0 performs no sleeps
    (deterministic tests).
    """
    _sleep = sleep_func or _time.sleep
    _rng = rng if rng is not None else _random
    attempt = 0
    backoff = base_backoff
    while True:
        attempt += 1
        conn = connection_factory()
        try:
            allocator = PostgresAllocator(conn)
            result = allocator.allocate_next(
                lineage,
                snapshot_id,
                content_hash,
                db_transaction_body=domain_body,
            )
            conn.commit()
            conn.close()
            return result
        except psycopg.Error as e:
            try:
                conn.rollback()
            finally:
                conn.close()
            if e.sqlstate in RETRYABLE_SQLSTATES:
                if attempt < max_retries:
                    if backoff > 0:
                        _sleep(backoff + (_rng.random() * backoff if jitter else 0.0))
                    backoff *= 2
                    continue
                return allocation_result_for_serialization_failure(lineage, snapshot_id, content_hash)
            raise
        except Exception:
            # Logical (non-SQL) failure inside the domain body: roll back the
            # whole transaction and re-raise unchanged.
            try:
                conn.rollback()
            finally:
                conn.close()
            raise


def _prediction_domain_row(
    prediction: dict,
    *,
    match_id: int,
    best_bet_id: int | None,
    model_version: str,
) -> dict:
    """Map a pipeline prediction dict onto legacy predictions columns.

    Mirrors the legacy independent insert's column set for data parity;
    ``model_version`` is additionally populated from the accepted snapshot
    ref (A5 audit). ``actual_result`` is intentionally left NULL (as in the
    legacy insert) so settle_bets.py is the only writer of it - setting a
    sentinel here would corrupt api.py accuracy tracking, which counts every
    non-NULL actual_result row. ``created_at`` is left to the schema default
    ``NOW()`` (the transaction time), matching the legacy ``created_at`` value.
    """
    row = {
        "match_id": match_id,
        "home_team": prediction.get("home_team"),
        "away_team": prediction.get("away_team"),
        "home_prob": prediction.get("home_prob"),
        "draw_prob": prediction.get("draw_prob"),
        "away_prob": prediction.get("away_prob"),
        "home_xg": prediction.get("home_xg"),
        "away_xg": prediction.get("away_xg"),
        "confidence": prediction.get("confidence"),
        "best_bet_market": prediction.get("best_bet_market") or "3-Way Result",
        "best_bet_selection": prediction.get("best_bet_selection"),
        "best_bet_odds": prediction.get("best_bet_odds"),
        "kelly_percentage": prediction.get("kelly_percentage"),
        "over_2_5_prob": prediction.get("over_2_5_prob"),
        "btts_prob": prediction.get("btts_prob"),
        "model_version": model_version,
    }
    return row


def persist_prediction(
    *,
    conn_factory: Callable[[], Any],
    prediction: dict,
    match: dict,
    best_bet_id: int | None,
    value_bet_payload: dict | None = None,
    provider_outcome: str = "verified",
    max_retries: int = 3,
    base_backoff: float = 0.1,
    jitter: bool = True,
) -> PipelinePersistenceResult:
    """Run one prediction's A+B+C in a single caller-owned transaction.

    A: allocate_next (prediction_snapshot lineage)
    B: snapshot_versions row (same SQL function call)
    C: predictions row, and - only when value_bet_payload is supplied -
       the dependent value-bet allocation (A2, model_value_bet_snapshot
       lineage) + snapshot (B2) + value_bets row (C2), all in the SAME
       caller-owned transaction.

    - provider_outcome "unverified"/"conflicting" (A5-T3): fails closed
      BEFORE any allocator call; no counter advance, no rows, no A2.
    - outcome "identical": no-op; existing accepted ref returned; no new
      domain rows; counters unchanged.
    - Any C/gate failure raises TransactionPersistenceError and the whole
      transaction rolls back (A+B, plus A2+B2+C2 when reached); it is not
      retried (logical failure, not serialization state).
    - A5-D4 whole-transaction retry (fresh connection per attempt) applies
      to SQLSTATE 40001/40P01 only.
    """
    fixture_event_id = match["fixture_event_id"]
    prediction_timestamp = prediction["timestamp"]
    snapshot_id = build_prediction_snapshot_id(fixture_event_id, prediction_timestamp)
    state: dict = {}

    def transaction_op():
        conn = conn_factory()

        def domain_body(alloc_result):
            ref = accepted_snapshot_ref_from_result(alloc_result)
            model_version = _ref_model_version(ref)
            row = _prediction_domain_row(
                prediction, match_id=match["match_id"], best_bet_id=best_bet_id, model_version=model_version
            )
            prediction_row_id = _insert_row(conn, "predictions", _PREDICTION_COLUMNS, row)
            state["prediction_id"] = prediction_row_id
            state["model_version"] = model_version
            state["prediction_ref"] = ref

            if value_bet_payload is not None:
                value_bet_id = str(build_value_bet_snapshot_id(snapshot_id, best_bet_id))

                def vb_body(vb_alloc_result, _payload=value_bet_payload):
                    vb_row = {
                        "prediction_id": prediction_row_id,
                        "match_id": match["match_id"],
                        "home_team": _payload.get("home_team"),
                        "away_team": _payload.get("away_team"),
                        "market": _payload.get("market"),
                        "selection": _payload.get("selection"),
                        "odds": _payload.get("odds"),
                        "ev": _payload.get("ev"),
                        "kelly_percentage": _payload.get("kelly_percentage"),
                        "status": _payload.get("status") or "active",
                    }
                    row_id = _insert_row(conn, "value_bets", _VALUE_BET_COLUMNS, vb_row)
                    state["value_bet_row_id"] = row_id
                    state["value_bet_ref"] = accepted_snapshot_ref_from_result(vb_alloc_result)

                vb_plan = plan_value_bet_write(
                    value_bet_payload=value_bet_payload,
                    value_bet_id=value_bet_id,
                    allocator=PostgresAllocator(conn),
                    db_transaction_body=vb_body,
                    provider_outcome=provider_outcome,
                )
                if not vb_plan.may_write_domain_record:
                    raise TransactionPersistenceError(
                        f"value-bet write rejected: {vb_plan.failure_reason or vb_plan.outcome}"
                    )

        try:
            plan = plan_prediction_write(
                snapshot_id=snapshot_id,
                prediction_payload=prediction,
                allocator=PostgresAllocator(conn),
                db_transaction_body=domain_body,
                provider_outcome=provider_outcome,
            )
            conn.commit()
            conn.close()
            return plan
        except psycopg.Error as e:
            try:
                conn.rollback()
            finally:
                conn.close()
            raise
        except TransactionPersistenceError:
            try:
                conn.rollback()
            finally:
                conn.close()
            raise
        except Exception as e:
            try:
                conn.rollback()
            finally:
                conn.close()
            raise TransactionPersistenceError(str(e)) from e

    attempt = 0
    backoff = base_backoff
    while True:
        attempt += 1
        try:
            plan = transaction_op()
            return _to_result(snapshot_id, plan, state)
        except psycopg.Error as e:
            if e.sqlstate in RETRYABLE_SQLSTATES and attempt < max_retries:
                if backoff > 0:
                    _time.sleep(backoff + (_random.random() * backoff if jitter else 0.0))
                backoff *= 2
                continue
            if e.sqlstate in RETRYABLE_SQLSTATES:
                return PipelinePersistenceResult(
                    snapshot_id=snapshot_id,
                    action="reject",
                    outcome="rejected",
                    committed=False,
                    accepted_snapshot_ref=None,
                    prediction_id=None,
                    value_bet_row_id=None,
                    model_version=None,
                    failure_reason="serialization_exhausted",
                )
            raise TransactionPersistenceError(str(e), sqlstate=e.sqlstate) from e
        # TransactionPersistenceError from a C/gate/domain failure is a
        # logical failure: fail closed immediately, no retry.


def _to_result(snapshot_id: str, plan, state: dict) -> PipelinePersistenceResult:
    return PipelinePersistenceResult(
        snapshot_id=snapshot_id,
        action=plan.action,
        outcome=plan.outcome,
        committed=plan.action in ("persist", "noop"),
        accepted_snapshot_ref=plan.accepted_snapshot_ref,
        prediction_id=state.get("prediction_id"),
        value_bet_row_id=state.get("value_bet_row_id"),
        model_version=state.get("model_version"),
        failure_reason=plan.failure_reason,
    )