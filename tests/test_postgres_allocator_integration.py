import os
import pytest
import psycopg

from prediction_persistence import execute_with_retry  # A5-D4 production driver (re-exported for matrix tests)

from version_stamp import (
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    PostgresAllocator,
)
from snapshots import (
    generate_prediction_snapshot_id,
    generate_value_bet_snapshot_id,
)

# Verify from the isolated local PostgreSQL instance authorized by the owner decision register.
A5_TEST_DBNAME = os.environ.get("A5_TEST_DBNAME", "a5_isolated_test")
# Connect to isolated test database
DB_CONN_STRING = f"dbname={A5_TEST_DBNAME} user=postgres host=/tmp/opencode/a5_pgsock port=55433"


@pytest.fixture
def pg_conn():
    conn = psycopg.connect(DB_CONN_STRING, autocommit=False)
    yield conn
    conn.close()


def test_postgres_allocator_pattern1_created_and_domain_write(pg_conn):
    """A5-D7 Pattern 1: Allocation + domain write in caller-owned transaction."""
    allocator = PostgresAllocator(pg_conn)
    snap_id = generate_prediction_snapshot_id()
    content_hash = "hash_pattern1_test"

    executed_body = []

    def body(res):
        executed_body.append(res)
        # Simulate domain write in same transaction
        with pg_conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE IF NOT EXISTS temp_domain (id text);")
            cur.execute("INSERT INTO temp_domain VALUES (%s);", (res.snapshot_identity,))

    res = allocator.allocate_next(LINEAGE_PREDICTION, snap_id, content_hash, db_transaction_body=body)
    assert res.outcome == "created"
    assert res.allocated_version is not None
    assert len(executed_body) == 1
    pg_conn.commit()


def test_postgres_allocator_domain_write_failure_rolls_back(pg_conn):
    """A5-D7: Domain-write failure rolls back allocation and snapshot persistence."""
    allocator = PostgresAllocator(pg_conn)
    snap_id = generate_prediction_snapshot_id()
    content_hash = "hash_fail_test"

    def failing_body(res):
        raise ValueError("Domain write failed!")

    with pytest.raises(ValueError, match="Domain write failed!"):
        allocator.allocate_next(LINEAGE_PREDICTION, snap_id, content_hash, db_transaction_body=failing_body)

    pg_conn.rollback()

    # Verify allocation was NOT persisted (snapshot_id not found)
    with pg_conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM public.snapshot_versions WHERE snapshot_id = %s", (snap_id,))
        count = cur.fetchone()[0]
        assert count == 0


def test_postgres_allocator_identical_and_conflicting(pg_conn):
    """A5-D8: Duplicate and conflict handling against real PostgreSQL."""
    allocator = PostgresAllocator(pg_conn)
    snap_id = generate_prediction_snapshot_id()
    hash1 = "hash_v1"
    hash2 = "hash_v2_conflict"

    # 1. Create initial snapshot
    r1 = allocator.allocate_next(LINEAGE_PREDICTION, snap_id, hash1, db_transaction_body=None)
    assert r1.outcome == "created"
    pg_conn.commit()

    # 2. Identical snapshot -> no-op, existing_version returned
    r2 = allocator.allocate_next(LINEAGE_PREDICTION, snap_id, hash1, db_transaction_body=None)
    assert r2.outcome == "identical"
    assert r2.existing_version == r1.allocated_version
    pg_conn.commit()

    # 3. Conflicting content_hash -> rejected with conflicting outcome
    r3 = allocator.allocate_next(LINEAGE_PREDICTION, snap_id, hash2, db_transaction_body=None)
    assert r3.outcome == "conflicting"
    assert r3.failure_reason == "content_hash_conflict"
    pg_conn.commit()


def test_postgres_allocator_typed_identity_validation(pg_conn):
    """A5-D5: Typed identity mismatch rejected at DB boundary."""
    allocator = PostgresAllocator(pg_conn)

    # pred- prefix with model_value_bet_snapshot lineage -> rejected.
    r = allocator.allocate_next(LINEAGE_VALUE_BET, "pred-123456", "hash", db_transaction_body=None)
    assert r.outcome == "rejected"
    assert r.failure_reason == "snapshot_identity_lineage_mismatch"
    pg_conn.commit()


def _counter_version(conn, lineage):
    with conn.cursor() as cur:
        cur.execute("SELECT version FROM public.version_counters WHERE lineage = %s", (lineage,))
        row = cur.fetchone()
    return row[0] if row else 0


def test_unverified_provider_fails_closed_before_allocator(pg_conn):
    """A5-T3 / Matrix #10: unverified provider outcome never reaches allocate_next."""
    from allocator_service import plan_prediction_write

    snap_id = generate_prediction_snapshot_id()
    before = _counter_version(pg_conn, LINEAGE_PREDICTION)
    plan = plan_prediction_write(
        snapshot_id=snap_id,
        prediction_payload={
            "home_team": "A", "away_team": "B", "home_prob": 0.5, "draw_prob": 0.3, "away_prob": 0.2,
            "home_xg": 1.0, "away_xg": 1.0, "best_bet_market": "m", "best_bet_selection": "s",
            "best_bet_odds": 2.0, "best_bet_ev": 0.1,
        },
        allocator=PostgresAllocator(pg_conn),
        provider_outcome="unverified",
    )
    assert plan.outcome == "unverified"
    assert plan.action == "reject"
    assert plan.may_write_domain_record is False
    assert plan.accepted_snapshot_ref is None
    assert _counter_version(pg_conn, LINEAGE_PREDICTION) == before
    with pg_conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM public.snapshot_versions WHERE snapshot_id = %s", (snap_id,))
        assert cur.fetchone()[0] == 0
    pg_conn.commit()


def test_conflicting_provider_fails_closed_before_allocator(pg_conn):
    """A5-T3: conflicting provider outcome also never reaches allocate_next."""
    from allocator_service import plan_value_bet_write

    vb_id = generate_value_bet_snapshot_id()
    before = _counter_version(pg_conn, LINEAGE_VALUE_BET)
    plan = plan_value_bet_write(
        value_bet_id=vb_id,
        value_bet_payload={
            "market": "o25", "selection": "over", "model_probability": 0.55, "decimal_odds": 1.9,
            "fixture_event_id": "e1", "match_id": "m1", "home_team": "A", "away_team": "B",
            "created_at": "2026-12-27T00:00:00+00:00",
        },
        allocator=PostgresAllocator(pg_conn),
        provider_outcome="conflicting",
    )
    assert plan.outcome == "conflicting"
    assert plan.action == "reject"
    assert plan.may_write_domain_record is False
    assert _counter_version(pg_conn, LINEAGE_VALUE_BET) == before
    with pg_conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM public.snapshot_versions WHERE snapshot_id = %s", (vb_id,))
        assert cur.fetchone()[0] == 0
    pg_conn.commit()


class _FakeAllocResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConnection:
    """Callable connection factory sharing one mutable failure state."""

    class _Conn:
        _state = None

        def __init__(self, state):
            self._c = state

        def execute(self, sql, params=None):
            self._c["calls"] += 1
            if self._c["fails_left"] > 0:
                self._c["fails_left"] -= 1
                err = psycopg.OperationalError("pq: simulated")
                err.sqlstate = self._c["sqlstate"]
                raise err
            row = (self._c["success_outcome"], self._c["lineage"], self._c["snapshot_id"],
                   1, None, self._c["content_hash"], "1.0.0", None)
            return _FakeAllocResult(row)

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    def __init__(self, fails_remaining, sqlstate, *, outcome="created", lineage=None, snapshot_id="pred-x", content_hash="h"):
        self._state = {
            "calls": 0,
            "fails_left": fails_remaining,
            "sqlstate": sqlstate,
            "success_outcome": outcome,
            "lineage": lineage,
            "snapshot_id": snapshot_id,
            "content_hash": content_hash,
        }

    def __call__(self):
        return self._Conn(self._state)


def test_retry_success_after_40001_and_40p01():
    """A5-D4: retry ONLY 40001 (serialization) and 40P01 (deadlock), then succeed."""
    lineage = LINEAGE_PREDICTION
    factory = _FakeConnection(2, "40001", lineage=lineage)
    # Two consecutive 40001 failures must be retried and then succeed.
    result = execute_with_retry(factory, lineage, "pred-x", "h")
    assert result.outcome == "created"
    assert factory._state["calls"] == 3

    factory2 = _FakeConnection(1, "40P01", lineage=lineage)
    result2 = execute_with_retry(factory2, lineage, "pred-x", "h")
    assert result2.outcome == "created"
    assert factory2._state["calls"] == 2


def test_retry_exhaustion_returns_allocator_failed_outcome():
    """A5-D4: bounded retries (max 3 total) then a final allocator-failed outcome, no re-raise."""
    lineage = LINEAGE_PREDICTION
    factory = _FakeConnection(5, "40001", lineage=lineage)
    result = execute_with_retry(factory, lineage, "pred-x", "h", max_retries=3)
    assert result.outcome == "rejected"
    assert result.failure_reason == "serialization_exhausted"
    assert factory._state["calls"] == 3


def test_retry_rejects_nonretryable_sqlstate_immediately():
    """A5-D4: SQLSTATEs like 23505/40003 are NOT retried — fail closed once."""
    lineage = LINEAGE_PREDICTION
    for sqlstate in ("23505", "40003"):
        factory = _FakeConnection(5, sqlstate, lineage=lineage)
        with pytest.raises(psycopg.OperationalError):
            execute_with_retry(factory, lineage, "pred-x", "h", max_retries=3)
        assert factory._state["calls"] == 1


def _set_role(cur, role: str):
    cur.execute("SET ROLE " + role)


def _conn_new() -> psycopg.Connection:
    return psycopg.connect(DB_CONN_STRING, autocommit=False)


def _deny_one(role: str, sql: str, params=None, match="permission denied", rls_match=False):
    """Run a single forbidden statement on its own connection; expect denial."""
    conn = _conn_new()
    try:
        with conn.cursor() as cur:
            if role:
                cur.execute("SET ROLE " + role)
            pattern = match if not rls_match else "row-level security"
            with pytest.raises(psycopg.Error, match=pattern):
                cur.execute(sql, params) if params else cur.execute(sql)
        conn.rollback()
    finally:
        conn.close()


def test_service_role_has_no_direct_table_writes():
    """A5-D1/D2: footyedge_service must NOT read/write counter/snapshot tables directly."""
    _deny_one("footyedge_service",
              "UPDATE public.version_counters SET version = version + 1 WHERE lineage = %s",
              (LINEAGE_PREDICTION,))
    _deny_one("footyedge_service",
              "INSERT INTO public.snapshot_versions "
              "(lineage, version, snapshot_id, content_hash, contract_version) "
              "VALUES (%s, 999999, 'sv-deny', 'deadbeef', '1.0.0')",
              (LINEAGE_PREDICTION,))
    _deny_one("footyedge_service", "SELECT version, snapshot_id FROM public.snapshot_versions")


def test_func_owner_rls_blocks_noncanonical_direct_insert():
    """A5-D2: even the function owner is RLS-bound — non-canonical lineage direct insert blocked."""
    _deny_one("footyedge_allocator",
              "INSERT INTO public.snapshot_versions "
              "(lineage, version, snapshot_id, content_hash, contract_version) "
              "VALUES ('__bogus_lineage__', 999999, 'rls-deny', 'baddbabe', '1.0.0')",
              rls_match=True)


def test_anon_authenticated_cannot_execute_allocator():
    """A5-D1: no PUBLIC anon/client EXECUTE on allocate_next."""
    for role in ("anon", "authenticated"):
        _deny_one(role,
                  "SELECT * FROM public.allocate_next(%s, %s, %s)",
                  (LINEAGE_PREDICTION, "pred-anon-x", "hashx"))


def test_concurrent_creates_yield_unique_versions():
    """A5-D4/D7: concurrent allocations serialize on the counter row; versions unique, no gaps relative to created set."""
    import concurrent.futures

    def worker(i: int):
        snap = f"pred-conc-{i}-{__import__('uuid').uuid4().hex[:8]}"
        conn = _conn_new()
        try:
            with conn.cursor() as cur:
                cur.execute("SET ROLE footyedge_service")
            allocator = PostgresAllocator(conn)
            res = allocator.allocate_next(LINEAGE_PREDICTION, snap, f"conchash-{i}", db_transaction_body=None)
            conn.commit()
            return res.outcome, res.allocated_version
        finally:
            conn.rollback()
            conn.close()

    before = None
    c = _conn_new()
    with c.cursor() as cur:
        cur.execute("SELECT version FROM public.version_counters WHERE lineage=%s", (LINEAGE_PREDICTION,))
        r = cur.fetchone()
        before = r[0] if r else 0
    c.close()

    n = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
        results = list(ex.map(worker, range(n)))

    created_versions = [v for (oc, v) in results if oc == "created"]
    assert created_versions, "expected at least one created"
    assert len(created_versions) == n, f"all {n} should be created, got {created_versions}"
    assert len(set(created_versions)) == n, f"versions not unique: {created_versions}"

    c2 = _conn_new()
    with c2.cursor() as cur:
        cur.execute("SELECT version FROM public.version_counters WHERE lineage=%s", (LINEAGE_PREDICTION,))
        r = cur.fetchone()
        after = r[0] if r else 0
    c2.close()
    assert after - before == n, f"counter should advance by exactly {n} (before={before} after={after})"
