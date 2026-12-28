"""A5-D7 Pattern-1 pipeline write path - isolated PostgreSQL integration test.

Exercises prediction_persistence.persist_prediction() end-to-end on a real
PostgreSQL that carries BOTH the allocator objects (migrations 006/007:
footyedge_allocator role, version_counters, snapshot_versions, RLS,
SECURITY DEFINER public.allocate_next) AND the legacy domain tables
(teams, matches, predictions, value_bets) with live FKs.

Verifies, on ONE caller-owned transaction:
  - success path (A+B for prediction [+ A2+B2+C2 for the dependent value bet])
    commits atomically: domain rows + counter advance + snapshot rows all land;
  - a dependent domain-write failure (FK violation in step C) rolls back the
    WHOLE transaction - no allocation, no snapshot, no domain row is committed
    (A5-D7);
  - provider_outcome "unverified" (A5-T3) fails closed BEFORE the allocator:
    no counter advance, no rows;
  - re-running the SAME prediction is an "identical" no-op: no 2nd domain row,
    counters unchanged (D8 idempotency);
  - A5-D5 identity isolation: the prediction and value-bet snapshot ids are
    lineage-bound and never interchangeable.

DB: A5_P1_DBNAME (default "a5_pattern1"). That DB must already exist with 006 +
007 + the legacy tables applied (see /tmp/opencode/a5_pattern1_legacy.sql). The
tests are self-contained in their data: they recreate the two seed teams and a
single match each run and wipe the allocator/domain rows.
"""
import os

import psycopg
import pytest

DBNAME = os.environ.get("A5_P1_DBNAME", "a5_pattern1")
PGHOST = os.environ.get("PGHOST", "/tmp/opencode/a5_pgsock")
PGPORT = os.environ.get("PGPORT", "55433")

from prediction_persistence import (
    TransactionPersistenceError,
    persist_prediction,
)
from provider_trust import PROVIDER_UNVERIFIED, PROVIDER_VERIFIED, classify_provider_trust
from snapshots import compute_prediction_content_hash

CONNECTION_KW = dict(host=PGHOST, port=int(PGPORT), dbname=DBNAME, user="postgres")


def _conn():
    return psycopg.connect(**CONNECTION_KW, autocommit=False)


def _wipe(cur):
    cur.execute("TRUNCATE value_bets, predictions, version_counters, snapshot_versions RESTART IDENTITY CASCADE")
    cur.execute("DELETE FROM matches")
    cur.execute("DELETE FROM teams")
    cur.execute("INSERT INTO teams (id, name, league_name) VALUES (1, 'Alpha United', 'Test League'), (2, 'Beta City', 'Test League')")
    res = cur.execute(
        "INSERT INTO matches (home_team_id, away_team_id, match_date, league) "
        "VALUES (1, 2, TIMESTAMP '2025-01-01 15:00:00+00', 'Test League') RETURNING id"
    )
    return res.fetchone()[0]


@pytest.fixture()
def db():
    conn = _conn()
    try:
        cur = conn.execute("SELECT 1")
        cur.fetchall()
        match_id = _wipe(conn)
        conn.commit()
        yield match_id
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()


def _prediction(match_id, *, ts="2025-01-01T15:00:00Z"):
    return {
        "timestamp": ts,
        "home_team": "Alpha United",
        "away_team": "Beta City",
        "home_prob": 0.5,
        "draw_prob": 0.25,
        "away_prob": 0.25,
        "home_xg": 1.5,
        "away_xg": 1.1,
        "best_bet_market": "3-Way Result",
        "best_bet_selection": "Home Win",
        "best_bet_odds": 1.9,
        "best_bet_ev": 0.05,
        "confidence": 0.5,
        "kelly_percentage": 0.04,
        "over_2_5_prob": 0.6,
        "btts_prob": 0.55,
    }


def _value_bet():
    return {
        "home_team": "Alpha United",
        "away_team": "Beta City",
        "market": "3-Way Result",
        "selection": "Home Win",
        "odds": 1.9,
        "our_probability": 0.5,
        "ev": 0.05,
        "kelly_percentage": 0.04,
        "status": "active",
    }


def _counters(conn):
    cur = conn.execute("SELECT lineage, version FROM version_counters ORDER BY lineage")
    return {r[0]: (r[1] if r[1] is not None else 0) for r in cur.fetchall()}


def _snapshots(conn):
    cur = conn.execute(
        "SELECT lineage, snapshot_id, version, content_hash FROM snapshot_versions ORDER BY lineage, version"
    )
    return cur.fetchall()


def test_pattern1_classifier_drives_unverified_fail_closed(db):
    # A5-T3 wiring (B1): the classifier, not a hardcoded literal, decides
    # provider_outcome. A well-formed payload classifies 'verified'; a feed
    # corruption (odds at/below the 1.0 decimal floor) classifies
    # 'unverified', which the allocator gate fails closed on BEFORE any
    # allocation - no counter, no snapshot, no domain row (Matrix #10).
    good = _prediction(db)
    good_outcome, good_failed = classify_provider_trust(str(db), good)
    assert good_outcome == PROVIDER_VERIFIED
    assert good_failed == []

    corrupted = dict(good)
    corrupted["best_bet_odds"] = 1.0  # corrupt feed: no margin, by-definition invalid
    bad_outcome, bad_failed = classify_provider_trust(str(db), corrupted)
    assert bad_outcome == PROVIDER_UNVERIFIED
    assert "best_bet_odds" in bad_failed

    res = persist_prediction(
        conn_factory=_conn,
        prediction=corrupted,
        match={"fixture_event_id": str(db), "match_id": db},
        best_bet_id=db,
        value_bet_payload=_value_bet(),
        provider_outcome=bad_outcome,
        base_backoff=0.0,
    )
    assert res.action == "reject"
    assert res.committed is False
    assert res.prediction_id is None
    assert res.failure_reason == "unverified_provider_result"
    conn = _conn()
    try:
        assert conn.execute("SELECT count(*) FROM version_counters").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM snapshot_versions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM predictions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM value_bets").fetchone()[0] == 0
    finally:
        conn.close()


def test_pattern1_success_commits_prediction_and_value_bet_atomically(db):
    res = persist_prediction(
        conn_factory=_conn,
        prediction=_prediction(db),
        match={"fixture_event_id": str(db), "match_id": db},
        best_bet_id=db,
        value_bet_payload=_value_bet(),
        provider_outcome="verified",
    )
    assert res.action == "persist"
    assert res.committed is True
    assert res.prediction_id is not None
    assert res.value_bet_row_id is not None
    assert res.model_version is not None and len(res.model_version) <= 20

    conn = _conn()
    try:
        pred = conn.execute(
            "SELECT match_id, home_team, away_prob, kelly_percentage, over_2_5_prob, btts_prob, model_version, actual_result "
            "FROM predictions WHERE id=%s", (res.prediction_id,)
        ).fetchone()
        assert pred is not None
        assert pred[0] == db
        assert pred[1] == "Alpha United"
        assert abs(pred[2] - 0.25) < 1e-9
        assert abs(pred[3] - 0.04) < 1e-9
        assert abs(pred[4] - 0.6) < 1e-9
        assert abs(pred[5] - 0.55) < 1e-9
        assert pred[6] == res.model_version
        assert pred[7] is None  # actual_result intentionally left NULL (settle_bets owns it)

        vb = conn.execute(
            "SELECT prediction_id, match_id, market, selection, odds, ev, kelly_percentage, status "
            "FROM value_bets WHERE id=%s", (res.value_bet_row_id,)
        ).fetchone()
        assert vb is not None
        assert vb[0] == res.prediction_id  # FK to the prediction row
        assert vb[1] == db
        assert vb[2] == "3-Way Result"
        assert vb[3] == "Home Win"
        assert vb[7] == "active"

        # Counters advanced exactly once per lineage (A and A2).
        counters = _counters(conn)
        assert counters.get("prediction_snapshot") == 1
        assert counters.get("model_value_bet_snapshot") == 1

        # One snapshot row per lineage, content-hash matching the contract.
        snaps = _snapshots(conn)
        assert len(snaps) == 2
        by_lineage = {s[0]: s for s in snaps}
        assert set(by_lineage) == {"prediction_snapshot", "model_value_bet_snapshot"}
        assert by_lineage["prediction_snapshot"][3] == compute_prediction_content_hash(_prediction(db))
        # A5-D5: id lineages are isolated and not interchangeable.
        assert by_lineage["prediction_snapshot"][1].startswith("pred-")
        assert by_lineage["model_value_bet_snapshot"][1].startswith("vb-")
    finally:
        conn.close()


def test_pattern1_domain_write_failure_rolls_back_whole_transaction(db):
    # match_id points at a non-existent match -> FK violation (23503) inside
    # step C. The whole transaction (A+B for prediction, plus nothing else)
    # must roll back: no counter advance, no snapshot row, no domain row.
    with pytest.raises(TransactionPersistenceError):
        persist_prediction(
            conn_factory=_conn,
            prediction=_prediction(db),
            match={"fixture_event_id": "999999", "match_id": 999999},
            best_bet_id=999999,
            value_bet_payload=_value_bet(),
            provider_outcome="verified",
            base_backoff=0.0,
        )
    conn = _conn()
    try:
        assert conn.execute("SELECT count(*) FROM predictions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM value_bets").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM version_counters").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM snapshot_versions").fetchone()[0] == 0
    finally:
        conn.close()


def test_pattern1_unverified_provider_fails_closed_before_allocator(db):
    res = persist_prediction(
        conn_factory=_conn,
        prediction=_prediction(db),
        match={"fixture_event_id": str(db), "match_id": db},
        best_bet_id=db,
        value_bet_payload=_value_bet(),
        provider_outcome="unverified",
        base_backoff=0.0,
    )
    assert res.action == "reject"
    assert res.committed is False
    assert res.prediction_id is None
    conn = _conn()
    try:
        # No allocation occurred: no counter row, no snapshot, no domain rows.
        assert conn.execute("SELECT count(*) FROM version_counters").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM snapshot_versions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM predictions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM value_bets").fetchone()[0] == 0
    finally:
        conn.close()


def test_pattern1_identical_rerun_is_noop_no_duplicate_row(db):
    base = dict(
        conn_factory=_conn,
        prediction=_prediction(db),
        match={"fixture_event_id": str(db), "match_id": db},
        best_bet_id=db,
        value_bet_payload=_value_bet(),
        provider_outcome="verified",
        base_backoff=0.0,
    )
    first = persist_prediction(**base)
    second = persist_prediction(**base)
    assert first.action == "persist"
    assert second.action == "noop"
    assert second.accepted_snapshot_ref == first.accepted_snapshot_ref
    assert second.prediction_id is None  # identical -> no new domain row
    assert second.value_bet_row_id is None
    conn = _conn()
    try:
        # Exactly ONE prediction row and ONE value-bet row despite two calls.
        assert conn.execute("SELECT count(*) FROM predictions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM value_bets").fetchone()[0] == 1
        # Counters advanced exactly once (the second call saw the identical
        # content_hash and did NOT increment - D8).
        counters = _counters(conn)
        assert counters.get("prediction_snapshot") == 1
        assert counters.get("model_value_bet_snapshot") == 1
    finally:
        conn.close()


def test_pattern1_serialization_retry_then_success(db, monkeypatch):
    # Simulate a single 40001 (serialization_failure) on the FIRST attempt,
    # then success on the retry. persist_prediction must retry (A5-D4) and
    # end committed with exactly one row per table.
    real_connect = psycopg.connect
    attempts = {"n": 0}

    def flaky_factory():
        attempts["n"] += 1
        if attempts["n"] == 1:
            c = real_connect(**CONNECTION_KW, autocommit=False)
            # Force the allocate_next call on this connection to raise 40001.
            real_execute = c.execute

            def boom(sql, params=None):
                if sql.strip().upper().startswith("SELECT") and "allocate_next" in sql:
                    err = psycopg.errors.SerializationFailure("simulated 40001")
                    raise err
                return real_execute(sql, params) if params is not None else real_execute(sql)

            c.execute = boom
            return c
        return real_connect(**CONNECTION_KW, autocommit=False)

    res = persist_prediction(
        conn_factory=flaky_factory,
        prediction=_prediction(db),
        match={"fixture_event_id": str(db), "match_id": db},
        best_bet_id=db,
        value_bet_payload=_value_bet(),
        provider_outcome="verified",
        base_backoff=0.0,
    )
    assert attempts["n"] == 2  # one 40001, then a clean retry
    assert res.action == "persist"
    assert res.committed is True
    conn = _conn()
    try:
        assert conn.execute("SELECT count(*) FROM predictions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM value_bets").fetchone()[0] == 1
        counters = _counters(conn)
        assert counters.get("prediction_snapshot") == 1
        assert counters.get("model_value_bet_snapshot") == 1
    finally:
        conn.close()