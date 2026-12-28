"""Verification Matrix #1–#20 (DB-backed) against the isolated local PostgreSQL.

Run against a freshly migrated database:
  1. apply supabase_migrations/006 then 007 to a fresh database
  2. A5_TEST_DBNAME=a5_verify pytest tests/test_verification_matrix_db.py

Row coverage:
  #1, #2, #3  — concurrency / lineage isolation (fresh cold lineage first)
  #4, #5      — idempotency / conflict (A5-D8 duplicate-before-increment)
  #6, #7, #8  — transaction rollback atomicity (A5-D7 Pattern 1)
  #9          — bounded retry (postgres 40001 mechanism proven in
                test_postgres_allocator_integration.py with fault injection)
  #10, #11, #12 — provider outcome gating
  #13, #14, #15, #16 — least-privilege / RLS / append-only negatives
  #17, #18    — see offline suites (D4.2/D5)
  #19         — full offline regression
  #20         — lineage isolation under load
"""
import concurrent.futures
import os
import uuid

import pytest
import psycopg

from version_stamp import (
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    PostgresAllocator,
)
from snapshots import compute_model_value_bet_content_hash, compute_prediction_content_hash
from allocator_service import plan_prediction_write, plan_value_bet_write

A5_TEST_DBNAME = os.environ.get("A5_TEST_DBNAME", "a5_verify")
CONN_STRING = f"dbname={A5_TEST_DBNAME} user=postgres host=/tmp/opencode/a5_pgsock port=55433"


def _conn() -> psycopg.Connection:
    return psycopg.connect(CONN_STRING, autocommit=False)


def _counter(lineage) -> int:
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM public.version_counters WHERE lineage = %s", (lineage,))
            row = cur.fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _rows_for(lineage, snapshot_id):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT version, content_hash FROM public.snapshot_versions "
                "WHERE lineage = %s AND snapshot_id = %s ORDER BY version",
                (lineage, snapshot_id),
            )
            return cur.fetchall()
    finally:
        conn.close()


def _wipe_lineage(lineage) -> None:
    """Superuser-only test fixture state reset (verification DB exclusively)."""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.snapshot_versions WHERE lineage = %s", (lineage,))
            cur.execute("DELETE FROM public.version_counters WHERE lineage = %s", (lineage,))
        conn.commit()
    finally:
        conn.close()


def _alloc(lineage, snapshot_id, content_hash, role="footyedge_service"):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            if role:
                cur.execute("SET ROLE " + role)
        res = PostgresAllocator(conn).allocate_next(lineage, snapshot_id, content_hash, db_transaction_body=None)
        conn.commit()
        return res
    finally:
        conn.close()


def _payload(**overrides):
    base = {
        "home_team": "A", "away_team": "B", "home_prob": 0.5, "draw_prob": 0.3, "away_prob": 2.0,
        "home_xg": 1.0, "away_xg": 1.0, "best_bet_market": "m", "best_bet_selection": "s",
        "best_bet_odds": 2.0, "best_bet_ev": 0.1,
    }
    base.update(overrides)
    return base


def _vb_payload(**overrides):
    base = {
        "market": "o25", "selection": "over", "model_probability": 0.55, "decimal_odds": 1.9,
        "fixture_event_id": "e1", "match_id": "m1", "home_team": "A", "away_team": "B",
        "created_at": "2026-12-27T00:00:00+00:00",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# #1 Concurrent first allocation (cold lineage).
# Under approved A5-D8 (duplicate detection BEFORE counter increment):
#   - same (lineage, snapshot_id, content_hash) racing  → exactly ONE 'created',
#     the other returns 'identical'; NO duplicate logical row; counter = 1.
#   - pairwise-distinct identities in the same race     → versions are unique
#     (no lost update) — the failure condition in spec §9.1 #1.
# ---------------------------------------------------------------------------
def test_matrix_01_concurrent_first_allocation():
    _wipe_lineage(LINEAGE_PREDICTION)
    snap = f"pred-mx1-{uuid.uuid4().hex[:8]}"

    def race_same_identity(_i):
        return _alloc(LINEAGE_PREDICTION, snap, "hash_mx1_same")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f = ex.map(race_same_identity, range(2))
        results = list(f)

    outcomes = sorted(r.outcome for r in results)
    assert outcomes == ["created", "identical"], outcomes
    created = next(r for r in results if r.outcome == "created")
    identical = next(r for r in results if r.outcome == "identical")
    assert created.allocated_version == 1
    assert identical.existing_version == 1
    assert len(_rows_for(LINEAGE_PREDICTION, snap)) == 1
    assert _counter(LINEAGE_PREDICTION) == 1

    # Distinct identities: no lost update (spec #1 failure condition).
    def race_distinct(i):
        return _alloc(LINEAGE_PREDICTION, f"pred-mx1-d{i}-{uuid.uuid4().hex[:6]}", f"hash_mx1_d{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        d = list(ex.map(race_distinct, range(2)))
    versions = sorted(r.allocated_version for r in d)
    assert sorted(x.outcome for x in d) == ["created", "created"]
    assert len(set(versions)) == 2, versions
    assert _counter(LINEAGE_PREDICTION) == 3


# ---------------------------------------------------------------------------
# #2 Concurrent allocation within existing counter scope.
# ---------------------------------------------------------------------------
def test_matrix_02_concurrent_within_existing_counter():
    before = _counter(LINEAGE_PREDICTION)
    assert before >= 1, "requires warm lineage (matrix ordering)"

    def race(i):
        return _alloc(LINEAGE_PREDICTION, f"pred-mx2-{uuid.uuid4().hex[:8]}", f"hash_mx2_{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        r = list(ex.map(race, range(2)))
    assert sorted(x.outcome for x in r) == ["created", "created"]
    assert sorted(x.allocated_version for x in r) == [before + 1, before + 2]
    assert _counter(LINEAGE_PREDICTION) == before + 2


# ---------------------------------------------------------------------------
# #3 Independent lineage scopes (no cross-contamination).
# ---------------------------------------------------------------------------
def test_matrix_03_independent_lineage_scopes():
    before_p = _counter(LINEAGE_PREDICTION)
    before_v = _counter(LINEAGE_VALUE_BET)

    def race(i):
        lineage = LINEAGE_PREDICTION if i % 2 == 0 else LINEAGE_VALUE_BET
        prefix = "pred" if i % 2 == 0 else "vb"
        sid = f"{prefix}-mx3-{uuid.uuid4().hex[:8]}"
        return lineage, _alloc(lineage, sid, f"hash_mx3_{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        out = list(ex.map(race, range(4)))
    for lineage, res in out:
        assert res.outcome == "created"
    assert _counter(LINEAGE_PREDICTION) == before_p + 2
    assert _counter(LINEAGE_VALUE_BET) == before_v + 2


# ---------------------------------------------------------------------------
# #4 Exact duplicate retry → identical, counter NOT advanced.
# ---------------------------------------------------------------------------
def test_matrix_04_exact_duplicate_retry():
    sid = f"pred-mx4-{uuid.uuid4().hex[:8]}"
    h = compute_prediction_content_hash(_payload())
    first = _alloc(LINEAGE_PREDICTION, sid, h)
    assert first.outcome == "created"
    before = _counter(LINEAGE_PREDICTION)
    retry1 = _alloc(LINEAGE_PREDICTION, sid, h)
    retry2 = _alloc(LINEAGE_PREDICTION, sid, h)
    assert retry1.outcome == "identical" and retry1.existing_version == first.allocated_version
    assert retry2.outcome == "identical" and retry2.existing_version == first.allocated_version
    assert _counter(LINEAGE_PREDICTION) == before
    assert len(_rows_for(LINEAGE_PREDICTION, sid)) == 1


# ---------------------------------------------------------------------------
# #5 Conflicting content for existing identity → conflicting, counter NOT advanced.
# ---------------------------------------------------------------------------
def test_matrix_05_conflicting_content():
    sid = f"pred-mx5-{uuid.uuid4().hex[:8]}"
    h_a = compute_prediction_content_hash(_payload(home_xg=1.0))
    h_b = compute_prediction_content_hash(_payload(home_xg=9.9))
    first = _alloc(LINEAGE_PREDICTION, sid, h_a)
    assert first.outcome == "created"
    before = _counter(LINEAGE_PREDICTION)
    conflict = _alloc(LINEAGE_PREDICTION, sid, h_b)
    assert conflict.outcome == "conflicting"
    assert conflict.failure_reason == "content_hash_conflict"
    assert conflict.existing_version == first.allocated_version
    assert _counter(LINEAGE_PREDICTION) == before
    assert len(_rows_for(LINEAGE_PREDICTION, sid)) == 1


# ---------------------------------------------------------------------------
# #6 Failure between allocation and snapshot persistence → ROLLBACK undoes both.
#    (In the approved Pattern 1 body, B and C share one transaction and commit
#     atomically; a fault injected before commit must revert everything.)
# ---------------------------------------------------------------------------
def test_matrix_06_failure_before_commit():
    sid = f"pred-mx6-{uuid.uuid4().hex[:8]}"
    h = compute_prediction_content_hash(_payload())
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET ROLE footyedge_service")
        counter_before = _counter(LINEAGE_PREDICTION)
        def body(res):
            with conn.cursor() as c2:
                c2.execute("SELECT 1 FROM nonexistent_relation_mx6")  # fault before commit
        try:
            PostgresAllocator(conn).allocate_next(LINEAGE_PREDICTION, sid, h, db_transaction_body=body)
            raise AssertionError("fault did not propagate")
        except psycopg.Error:
            pass
    finally:
        conn.rollback()
        conn.close()
    assert _counter(LINEAGE_PREDICTION) == counter_before
    assert _rows_for(LINEAGE_PREDICTION, sid) == []


def test_matrix_07_failure_after_snapshot_before_domain_rolls_back():
    """Same Pattern 1 transaction: B (snapshot) persists inside allocate_next();
    C (domain) fault in body → both rolled back."""
    sid = f"pred-mx7-{uuid.uuid4().hex[:8]}"
    h = compute_prediction_content_hash(_payload())
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET ROLE footyedge_service")
        counter_before = _counter(LINEAGE_PREDICTION)
        def body(res):
            assert res.outcome == "created"  # B executed inside the transaction
            raise RuntimeError("domain write failed")
        try:
            PostgresAllocator(conn).allocate_next(LINEAGE_PREDICTION, sid, h, db_transaction_body=body)
            raise AssertionError("domain fault did not propagate")
        except RuntimeError:
            pass
    finally:
        conn.rollback()
        conn.close()
    assert _counter(LINEAGE_PREDICTION) == counter_before
    assert _rows_for(LINEAGE_PREDICTION, sid) == []


# ---------------------------------------------------------------------------
# #8 Complete transaction rollback (fault at every stage → no side effects).
# ---------------------------------------------------------------------------
def test_matrix_08_full_rollback_no_side_effects():
    counter_before = {LINEAGE_PREDICTION: _counter(LINEAGE_PREDICTION),
                      LINEAGE_VALUE_BET: _counter(LINEAGE_VALUE_BET)}
    failures = 0
    for i in range(3):
        lineage = LINEAGE_PREDICTION if i % 2 == 0 else LINEAGE_VALUE_BET
        sid = f"{'pred' if i % 2 == 0 else 'vb'}-mx8-{uuid.uuid4().hex[:8]}"
        h = compute_prediction_content_hash(_payload(i=i)) if i % 2 == 0 \
            else compute_model_value_bet_content_hash(_vb_payload(ev=i))
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SET ROLE footyedge_service")
            def body(res, _i=i):
                raise RuntimeError(f"fault-{_i}")
            try:
                PostgresAllocator(conn).allocate_next(lineage, sid, h, db_transaction_body=body)
            except RuntimeError:
                failures += 1
        finally:
            conn.rollback()
            conn.close()
    assert failures == 3
    assert _counter(LINEAGE_PREDICTION) == counter_before[LINEAGE_PREDICTION]
    assert _counter(LINEAGE_VALUE_BET) == counter_before[LINEAGE_VALUE_BET]


# ---------------------------------------------------------------------------
# #9 Bounded whole-operation retry (mechanism with real postgres 40001 fault
#    injection lives in test_postgres_allocator_integration.py).
# ---------------------------------------------------------------------------
def test_matrix_09_bounded_retry_mechanism_documented():
    from tests.test_postgres_allocator_integration import execute_with_retry
    import psycopg as _psycopg

    state = {"calls": 0}

    class _Conn:
        def execute(self, sql, params=None):
            state["calls"] += 1
            if state["calls"] <= 2:
                err = _psycopg.OperationalError("pq: simulated serialization_failure")
                err.sqlstate = "40001"
                raise err
            return _FakeRow(("created", LINEAGE_PREDICTION, "pred-mx9", 1, None, "h9", "1.0.0", None))

        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    res = execute_with_retry(lambda: _Conn(), LINEAGE_PREDICTION, "pred-mx9", "h9", max_retries=3)
    assert res.outcome == "created"
    assert state["calls"] == 3

    state2 = {"calls": 0}

    class _ConnFatal:
        def execute(self, sql, params=None):
            state2["calls"] += 1
            err = _psycopg.OperationalError("pq: simulated unique_violation")
            err.sqlstate = "23505"
            raise err
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    with pytest.raises(_psycopg.OperationalError):
        execute_with_retry(lambda: _ConnFatal(), LINEAGE_PREDICTION, "pred-mx9b", "h9", max_retries=3)
    assert state2["calls"] == 1


class _FakeRow:
    def __init__(self, row):
        self._row = row
    def fetchone(self):
        return self._row


# ---------------------------------------------------------------------------
# #10 / #11 / #12 — provider gating (DB-backed proof: no allocate_next at all).
# ---------------------------------------------------------------------------
def test_matrix_10_unverified_provider_no_counter_advance():
    sid = f"pred-mx10-{uuid.uuid4().hex[:8]}"
    before = _counter(LINEAGE_PREDICTION)
    conn = _conn()
    plan = plan_prediction_write(snapshot_id=sid, prediction_payload=_payload(),
                                 allocator=PostgresAllocator(conn), provider_outcome="unverified")
    conn.close()
    assert plan.outcome == "unverified"
    assert plan.action == "reject"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref is None
    assert plan.failure_reason == "unverified_provider_result"
    assert _counter(LINEAGE_PREDICTION) == before
    assert _rows_for(LINEAGE_PREDICTION, sid) == []


def test_matrix_11_conflicting_provider_no_counter_advance():
    vb_id = f"vb-mx11-{uuid.uuid4().hex[:8]}"
    before = _counter(LINEAGE_VALUE_BET)
    conn = _conn()
    plan = plan_value_bet_write(value_bet_id=vb_id, value_bet_payload=_vb_payload(),
                                allocator=PostgresAllocator(conn), provider_outcome="conflicting")
    conn.close()
    assert plan.outcome == "conflicting"
    assert plan.action == "reject"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref is None
    assert plan.failure_reason == "conflicting_provider_result"
    assert _counter(LINEAGE_VALUE_BET) == before
    assert _rows_for(LINEAGE_VALUE_BET, vb_id) == []


def test_matrix_12_identical_provider_true_noop():
    """Provider says 'identical' → allocation runs, returns existing version,
    no domain insert, counter NOT advanced."""
    sid = f"pred-mx12-{uuid.uuid4().hex[:8]}"
    h = compute_prediction_content_hash(_payload())
    first = _alloc(LINEAGE_PREDICTION, sid, h)
    assert first.outcome == "created"
    before = _counter(LINEAGE_PREDICTION)
    before_rows = _rows_for(LINEAGE_PREDICTION, sid)
    conn = _conn()
    plan = plan_prediction_write(snapshot_id=sid, prediction_payload=_payload(),
                                 allocator=PostgresAllocator(conn), provider_outcome="identical")
    conn.close()
    assert plan.outcome == "identical"
    assert plan.action == "noop"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref is not None
    assert plan.accepted_snapshot_ref.version == first.allocated_version
    assert _counter(LINEAGE_PREDICTION) == before
    assert _rows_for(LINEAGE_PREDICTION, sid) == before_rows


# ---------------------------------------------------------------------------
# #13 Direct table privilege-negative (footyedge_service: no table access).
# #14 Function EXECUTE privilege-negative (anon/authenticated: no EXECUTE).
# #15 RLS behaviour under SECURITY DEFINER model.
# #16 Immutable snapshot enforcement (append-only).
# ---------------------------------------------------------------------------
def test_matrix_13_service_role_no_direct_table_access():
    from tests.test_postgres_allocator_integration import _deny_one
    _deny_one("footyedge_service",
              "SELECT version FROM public.version_counters WHERE lineage = %s",
              (LINEAGE_PREDICTION,))
    _deny_one("footyedge_service",
              "UPDATE public.version_counters SET version = version + 1 WHERE lineage = %s",
              (LINEAGE_PREDICTION,))
    _deny_one("footyedge_service",
              "INSERT INTO public.snapshot_versions "
              "(lineage, version, snapshot_id, content_hash, contract_version) "
              "VALUES (%s, 999998, 'sv-mx13', 'deadbeef', '1.0.0')",
              (LINEAGE_PREDICTION,))
    _deny_one("footyedge_service",
              "SELECT snapshot_id FROM public.snapshot_versions")
    _deny_one("footyedge_service",
              "UPDATE public.snapshot_versions SET contract_version = 'x' "
              "WHERE snapshot_id = 'sv-mx13'")
    _deny_one("footyedge_service",
              "DELETE FROM public.snapshot_versions WHERE snapshot_id = 'sv-mx13'")


def test_matrix_14_anon_authenticated_cannot_execute_allocator():
    from tests.test_postgres_allocator_integration import _deny_one
    for role in ("anon", "authenticated"):
        _deny_one(role,
                  "SELECT * FROM public.allocate_next(%s, %s, %s)",
                  (LINEAGE_PREDICTION, f"pred-mx14-{uuid.uuid4().hex[:6]}", "hashx"))
    # Positive control: footyedge_service HAS EXECUTE on allocate_next.
    res = _alloc(LINEAGE_PREDICTION, f"pred-mx14p-{uuid.uuid4().hex[:6]}", "hashsvc")
    assert res.outcome == "created"


def test_matrix_15_rls_bindings_under_definer_function():
    from tests.test_postgres_allocator_integration import _deny_one
    # 1. Function owner direct INSERT with a non-canonical lineage is
    #    rejected by the policy WITH CHECK.
    _deny_one("footyedge_allocator",
              "INSERT INTO public.snapshot_versions "
              "(lineage, version, snapshot_id, content_hash, contract_version) "
              "VALUES ('__bogus_lineage__', 999997, 'rls-mx15', 'baddbabe', '1.0.0')",
              rls_match=True)

    # 2. Superuser-planted control rows outside the lineage policy are
    #    invisible to footyedge_allocator (RLS applies to the owner too,
    #    FORCE ROW LEVEL SECURITY, no BYPASSRLS).
    bogus = f"__bogus_mx15_{uuid.uuid4().hex[:6]}"
    sup = _conn()
    try:
        with sup.cursor() as cur:
            cur.execute(
                "INSERT INTO public.version_counters (lineage, version) VALUES (%s, 42)",
                (bogus,))
            cur.execute(
                "INSERT INTO public.snapshot_versions "
                "(lineage, version, snapshot_id, content_hash, contract_version) "
                "VALUES (%s, 42, 'rls-mx15-ctl', 'baddbabe', '1.0.0')",
                (bogus,))
        sup.commit()
    finally:
        sup.close()

    def visible(role, lineage, table):
        conn = _conn()
        try:
            with conn.cursor() as cur:
                if role:
                    cur.execute("SET ROLE " + role)
                try:
                    cur.execute(
                        f"SELECT 1 FROM public.{table} WHERE lineage = %s LIMIT 1",
                        (lineage,))
                    return cur.fetchone() is not None
                except psycopg.Error as e:
                    if e.sqlstate == "42501":
                        # insufficient_privilege → the row is NOT visible via
                        # any path; denial is the expected security outcome.
                        conn.rollback()
                        return False
                    conn.rollback()
                    raise
        finally:
            conn.close()

    assert visible(None, bogus, "version_counters")
    assert visible(None, bogus, "snapshot_versions")
    assert not visible("footyedge_allocator", bogus, "version_counters")
    assert not visible("footyedge_allocator", bogus, "snapshot_versions")
    assert not visible("footyedge_service", bogus, "version_counters")

    # Cleanup: superuser (RLS-exempt) removes the control rows.
    sup = _conn()
    try:
        with sup.cursor() as cur:
            cur.execute("DELETE FROM public.snapshot_versions WHERE lineage = %s", (bogus,))
            cur.execute("DELETE FROM public.version_counters WHERE lineage = %s", (bogus,))
        sup.commit()
    finally:
        sup.close()

    # 3. footyedge_service has NO table privileges at all.
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET ROLE footyedge_service")
            with pytest.raises(psycopg.Error, match="permission denied"):
                cur.execute("SELECT 1 FROM public.snapshot_versions LIMIT 1")
        conn.rollback()
    finally:
        conn.close()

    # 4. The SECURITY DEFINER function (runs as footyedge_allocator, RLS-bound)
    #    is still fully functional for canonical lineages.
    res = _alloc(LINEAGE_VALUE_BET, f"vb-mx15p-{uuid.uuid4().hex[:6]}", "rlsokhash")
    assert res.outcome == "created"


def test_matrix_16_snapshot_versions_is_append_only():
    from tests.test_postgres_allocator_integration import _deny_one
    # No UPDATE/DELETE grant exists for ANY non-superuser role.
    _deny_one("footyedge_service",
              "UPDATE public.snapshot_versions SET content_hash = 'x' "
              "WHERE snapshot_id = %s",
              (f"pred-mx16-{uuid.uuid4().hex[:6]}",))
    _deny_one("footyedge_service",
              "DELETE FROM public.snapshot_versions WHERE snapshot_id = %s",
              (f"pred-mx16b-{uuid.uuid4().hex[:6]}",))
    _deny_one("footyedge_allocator",
              "UPDATE public.snapshot_versions SET version = version + 1 "
              "WHERE snapshot_id = 'sv-mx16'")
    _deny_one("footyedge_allocator",
              "DELETE FROM public.snapshot_versions WHERE snapshot_id = 'sv-mx16'")
    # Counter table: only SELECT + UPDATE (no DELETE); DELETE denied for owner role.
    _deny_one("footyedge_allocator",
              "DELETE FROM public.version_counters WHERE lineage = %s",
              (LINEAGE_PREDICTION,))
    # Positive: the allocator path still writes via the function.
    res = _alloc(LINEAGE_PREDICTION, f"pred-mx16p-{uuid.uuid4().hex[:6]}", "appendhash")
    assert res.outcome == "created"


# ---------------------------------------------------------------------------
# #17 D4.2 identity and fingerprint preservation.
# #18 D5 event identity and fingerprint separation.
# ---------------------------------------------------------------------------
def test_matrix_17_d42_semantic_hash_stable_and_scope_delimited():
    base = _payload()
    a = compute_prediction_content_hash(base)
    b = compute_prediction_content_hash(dict(base))
    assert a == b, "same semantic payload must hash identically"
    c = compute_prediction_content_hash({**base, "home_xg": 7.7})
    assert c != a, "semantic field change must change the hash"
    d = compute_prediction_content_hash({**base, "explanation": "irrelevant",
                                         "kelly_percentage": 0.5})
    assert d == a, "explanation fields are excluded from the D4.2 hash"
    # A stored snapshot_versions row carries exactly the D4.2 hash submitted.
    sid = f"pred-mx17-{uuid.uuid4().hex[:8]}"
    res = _alloc(LINEAGE_PREDICTION, sid, a)
    rows = _rows_for(LINEAGE_PREDICTION, sid)
    assert res.outcome == "created"
    assert rows == [(res.allocated_version, a)]


def test_matrix_18_d5_event_fingerprint_not_swappable_with_snapshot_hash():
    from event_identity_idempotency import (
        EventRecord,
        compute_event_content_fingerprint,
        idempotency_guard,
    )

    snap_id = f"pred-mx18-{uuid.uuid4().hex[:8]}"
    content = {
        **_payload(),
        "event_type": "prediction_finalized",
        "domain": "prediction_snapshot",
        "event_key": snap_id,
        "prediction_id": snap_id,
        "created_at": "2026-12-27T00:00:00+00:00",
    }
    fp = compute_event_content_fingerprint(content)
    snap_hash = compute_prediction_content_hash(content)
    assert fp != snap_hash, "D5 fingerprint and D4.2 content_hash must be distinct"

    existing = EventRecord(
        event_identity_id=f"snap:{snap_id}",
        domain="prediction_snapshot",
        event_key=snap_id,
        content_hash=fp,
        payload=content,
    )
    # Exact redelivery of the D5 event -> duplicate (accepted no-op).
    dup = EventRecord(event_identity_id=f"snap:{snap_id}", domain="prediction_snapshot",
                      event_key=snap_id, content_hash=fp, payload=content)
    res = idempotency_guard(dup, existing)
    assert res.accepted and res.reason == "duplicate"

    # A redelivery carrying the D4.2 snapshot hash as the event fingerprint is
    # a DIFFERENT fingerprint under the same natural identity -> conflicting.
    swapped = EventRecord(event_identity_id=f"snap:{snap_id}", domain="prediction_snapshot",
                          event_key=snap_id, content_hash=snap_hash, payload=content)
    res2 = idempotency_guard(swapped, existing)
    assert not res2.accepted and res2.reason == "conflicting"

    # The write path NEVER uses the D5 fingerprint as content_hash: the
    # planner derives the D4.2 hash from the semantic payload itself.
    conn = _conn()
    plan = plan_prediction_write(snapshot_id=snap_id, prediction_payload=content,
                                 allocator=PostgresAllocator(conn))
    conn.close()
    assert plan.request.content_hash == snap_hash
    assert plan.request.content_hash != fp


# ---------------------------------------------------------------------------
# #19 Regression for affected application write paths (offline).
# ---------------------------------------------------------------------------
def test_matrix_19_offline_regression_of_affected_write_paths():
    import subprocess

    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = "/data/data/com.termux/files/usr/lib"
    out = subprocess.run(
        ["/data/data/com.termux/files/usr/bin/python3", "-m", "pytest", "-q",
         "tests/test_version_stamp.py",
         "tests/test_event_identity_idempotency.py",
         "tests/test_snapshot_contracts.py",
         "tests/test_version_stamp_a5_contract.py",
         "tests/test_a5_application_integration_contract.py",
         "tests/test_ledger_adapter.py",
         "tests/test_pipeline_selection.py",
         "tests/test_allocator_service.py"],
        capture_output=True, text=True, env=env, cwd="/home/oracle69/FootyEdge-AI",
    )
    assert out.returncode == 0, f"offline regression failed:\n{out.stdout}\n{out.stderr}"
    assert "passed" in out.stdout


# ---------------------------------------------------------------------------
# #20 Lineage isolation under load.
# ---------------------------------------------------------------------------
def test_matrix_20_lineage_isolation_many_concurrent():
    before_p = _counter(LINEAGE_PREDICTION)
    before_v = _counter(LINEAGE_VALUE_BET)
    n = 8

    def worker(i):
        is_pred = i < n // 2
        lineage = LINEAGE_PREDICTION if is_pred else LINEAGE_VALUE_BET
        prefix = "pred" if is_pred else "vb"
        sid = f"{prefix}-mx20-{i}-{uuid.uuid4().hex[:6]}"
        return lineage, _alloc(lineage, sid, f"isohash-{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
        out = list(ex.map(worker, range(n)))
    for lineage, res in out:
        assert res.outcome == "created"
    assert _counter(LINEAGE_PREDICTION) == before_p + n // 2
    assert _counter(LINEAGE_VALUE_BET) == before_v + n // 2