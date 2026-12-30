"""D8.8 — End-to-end scenarios on an isolated, self-provisioned PostgreSQL.

Unlike the D7/D8.7 integration tests (which reuse the long-lived
``a5_pattern1`` database), this module PROVISIONS A FRESH DATABASE per test
session and walks the full A5 lifecycle against it, mirroring what the
production activation will look like end-to-end:

  E0 PROVISION: DROP/CREATE ``d8_e2e``; apply the domain schema
     (teams/matches/predictions/value_bets with the A5 audit column, FKs
     preserved) and then the ADOPTED production migrations
     ``20261229000000 -> 0100 -> 0200`` in order, ON_ERROR_STOP (the same
     artifacts ``supabase db push`` would apply).
  E1 FRESH STATE: empty ledger, empty snapshots, no domain rows; allocator
     objects present (SECURITY DEFINER ``allocate_next``, RLS enabled+forced
     on both A5 tables) — the D8.2 inspection surface, exercised directly.
  E2 A5 CYCLE (switch ON): one real pipeline run (real psycopg A5 path)
     commits counter advance + snapshot + domain row (+ value-bet line).
  E3 IDEMPOTENT RE-RUN: run a fixture, then run the SAME identity again ->
     identical no-op; counters, snapshots and domain rows unchanged.
  E4 KILL (switch OFF): legacy run writes its legacy row through the
     (faked) PostgREST boundary; the REAL A5 ledger is frozen — no
     rollback, no advance, and no psycopg round-trip at all.
  E5 REVIVE (switch ON): a genuinely new fixture identity continues the
     counter MONOTONICALLY — the new version is exactly (frozen max + 1) —
     with a unique new snapshot id. No reset, no DDL.
  E6 OBSERVABILITY: DSN masking is password-only (secret never appears in
     the masked form); the live reachability probe on THIS run's real DSN
     reports (True, "ok"); the unreachable-DSN probe fails soft (bool False,
     operator-safe detail, NEVER raises); the env-driven mode view flips
     ``legacy <-> a5`` with the (masked) DSN only.

The PostgREST boundary is faked (raw PG cannot speak PostgREST); the A5
write path, allocator, RLS, counters and snapshots are all the REAL
production objects, applied from the REAL adopted migration files.

DB: A5_E2E_DBNAME (default "d8_e2e"), dropped and recreated at module
scope. This is a throwaway local database on the isolated cluster only.
"""
import glob
import os
import subprocess
import sys
from types import SimpleNamespace

import pandas as pd
import psycopg
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

PGHOST = os.environ.get("PGHOST", "/tmp/opencode/a5_pgsock")
PGPORT = os.environ.get("PGPORT", "55433")
DBNAME = os.environ.get("A5_E2E_DBNAME", "d8_e2e")
ADMIN_DSN = f"host={PGHOST} port={PGPORT} dbname=postgres user=postgres"
DSN = f"host={PGHOST} port={PGPORT} dbname={DBNAME} user=postgres"
DB_KW = dict(host=PGHOST, port=int(PGPORT), dbname=DBNAME, user="postgres")

LEGACY_SCHEMA_SQL = "/tmp/opencode/a5_pattern1_legacy.sql"
ADOPTED_MIGRATIONS = sorted(
    glob.glob(os.path.join(REPO, "supabase/migrations/202612290*.sql"))
)
PGSQL = os.environ.get("PGSQL", "/data/data/com.termux/files/usr/bin/psql")

import prediction_pipeline  # noqa: E402
import a5_observability  # noqa: E402

LEAGUE = "ENG-Premier League"
HOME, AWAY = "Alpha United", "Beta City"


def _avail():
    try:
        with psycopg.connect(
            host=PGHOST, port=int(PGPORT), dbname="postgres", user="postgres",
            connect_timeout=3,
        ) as c:
            c.execute("SELECT 1")
        return True
    except Exception:
        return False


e2e = pytest.mark.skipif(
    not _avail(), reason="isolated PostgreSQL cluster not running"
)


def _psql(dbname, sql_path):
    cmd = [PGSQL, "-h", PGHOST, "-p", str(PGPORT), "-U", "postgres",
           "-v", "ON_ERROR_STOP=1", "-d", dbname, "-q", "-f", sql_path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"psql failed: {r.stderr[:800]}"
    return r


@pytest.fixture(scope="module")
def provisioned_db():
    """E0: fresh d8_e2e with domain schema + adopted A5 migrations."""
    assert len(ADOPTED_MIGRATIONS) == 3, ADOPTED_MIGRATIONS
    admin = psycopg.connect(ADMIN_DSN, autocommit=True)
    try:
        admin.execute(f'DROP DATABASE IF EXISTS "{DBNAME}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{DBNAME}"')
    finally:
        admin.close()
    _psql(DBNAME, LEGACY_SCHEMA_SQL)
    for m in ADOPTED_MIGRATIONS:
        _psql(DBNAME, m)
    yield DBNAME
    admin = psycopg.connect(ADMIN_DSN, autocommit=True)
    try:
        admin.execute(f'DROP DATABASE IF EXISTS "{DBNAME}" WITH (FORCE)')
    finally:
        admin.close()


def _state():
    with psycopg.connect(**DB_KW, autocommit=True) as conn:
        counters = {r[0]: (r[1] or 0) for r in conn.execute(
            "SELECT lineage, version FROM version_counters").fetchall()}
        snaps = conn.execute(
            "SELECT lineage, snapshot_id, version FROM snapshot_versions "
            "ORDER BY lineage, version").fetchall()
        preds = conn.execute("SELECT count(*) FROM predictions").fetchone()[0]
        vbs = conn.execute("SELECT count(*) FROM value_bets").fetchone()[0]
    return counters, snaps, preds, vbs


_CANNED_DIST = SimpleNamespace(
    home_win_prob=0.501, draw_prob=0.25, away_win_prob=0.249,
    over_under={"2.5": 0.6}, both_teams_score=0.55,
    score_matrix=[[0.0]], correct_score_odds={},
)


def _odds_feed(key):
    # Over EV = 0.6*1.8 - 1 = +0.08 > 0.03 -> best line is Over 2.5 @ 1.8,
    # which also drives the dependent model_value_bet_snapshot allocation.
    return {
        f"{HOME} vs {AWAY}": {
            "bookmakers": [{
                "markets": [
                    {"key": "h2h", "outcomes": [
                        {"name": HOME, "price": 1.9},
                        {"name": AWAY, "price": 2.5},
                    ]},
                    {"key": "totals", "outcomes": [
                        {"name": "Over", "point": 2.5, "price": 1.8},
                        {"name": "Under", "point": 2.5, "price": 1.9},
                    ]},
                ]
            }]
        }
    } if key else {}


class E2E:
    """Pipeline scenario bound to the d8_e2e A5 objects (real A5 write path)."""

    def __init__(self, monkeypatch):
        self.psn_calls = {"n": 0}
        self.store = {"calls": [], "ids_used": 0, "match_id": None}
        self._match_id = None
        real_connect = psycopg.connect

        def tracking_connect(*a, **k):
            self.psn_calls["n"] += 1
            return real_connect(*a, **k)

        monkeypatch.setattr(psycopg, "connect", tracking_connect)
        monkeypatch.setattr(
            prediction_pipeline, "compute_ewma_form_factors", lambda df: {}
        )
        monkeypatch.setattr(
            prediction_pipeline, "resolve_canonical_id_db",
            lambda name, source=None, supabase=None: (
                name, 1 if name == HOME else 2),
        )
        monkeypatch.setattr(prediction_pipeline, "fetch_market_odds", _odds_feed)
        monkeypatch.setattr(
            prediction_pipeline.goal_agent, "calculate",
            lambda mu_h, mu_a: _CANNED_DIST,
        )

        class _FB:
            df = None
            target_league = LEAGUE

            def __init__(self, *a, **k):
                self.leagues = k.get("leagues")

            def read_schedule(self):
                if self.leagues != type(self).target_league:
                    return None
                return type(self).df

        mono_fb = _FB
        monkeypatch.setattr(prediction_pipeline.sd, "FBref", mono_fb)

        store = self.store

        class _Builder:
            def __init__(self, name):
                self.name = name

            def upsert(self, row, *a, **k):
                store["calls"].append((self.name, "upsert", row))
                return self

            def insert(self, row, *a, **k):
                store["calls"].append((self.name, "insert", row))
                return self

            def select(self, *a, **k):
                return self

            def execute(self):
                if self.name == "matches":
                    data = [{"id": store["match_id"]}]
                else:
                    data = [{"id": 1000 + store["ids_used"]}]
                    store["ids_used"] += 1
                return SimpleNamespace(data=data, count=None)

        class _Client:
            def table(self, name):
                return _Builder(name)

        monkeypatch.setattr(prediction_pipeline, "supabase", _Client(),
                            raising=False)
        self.conn = psycopg.connect(**DB_KW, autocommit=True)
        self._fb_cls = mono_fb

    def seed_teams(self):
        # FK-safe reset: dependent rows first, then the two fixture teams.
        for t in ("value_bets", "predictions", "matches"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute("DELETE FROM teams WHERE id IN (1,2)")
        self.conn.execute(
            "INSERT INTO teams (id, name, league_name) VALUES "
            f"(1, {HOME!r}, {LEAGUE!r}), (2, {AWAY!r}, {LEAGUE!r})"
        )

    def set_fixture(self, match_ts):
        row = self.conn.execute(
            "INSERT INTO matches (home_team_id, away_team_id, match_date, league) "
            "VALUES (1, 2, %s::timestamp, %s) RETURNING id",
            (match_ts.replace("T", " ").replace("Z", ""), LEAGUE),
        ).fetchone()
        self._match_id = row[0]
        self.store["match_id"] = row[0]
        self._fb_cls.df = pd.DataFrame([{
            "datetime": match_ts,
            "date": match_ts[:10],
            "home_team": HOME, "away_team": AWAY,
            "home_score": None, "away_score": None,
        }])
        return row[0]

    def rerun_same_identity(self):
        """Point the faked match upsert back at the last-seeded match id
        without inserting a new identity (same ts stays in the schedule df)."""
        # A fresh schedule df row is NOT inserted; the pipeline re-reads the
        # same fixture (same match date) and the upsert surfaces the SAME
        # match id -> identical snapshot identity.
        pass

    def run(self, dsn_env):
        if dsn_env is None:
            prediction_pipeline.os.environ.pop("A5_PIPELINE_DSN", None)
        else:
            prediction_pipeline.os.environ["A5_PIPELINE_DSN"] = dsn_env
        prediction_pipeline.run_pipeline()

    def close(self):
        prediction_pipeline.os.environ.pop("A5_PIPELINE_DSN", None)
        self._fb_cls.df = None
        self.conn.close()


@e2e
def test_e1_fresh_state_empty_ledger_objects_present(provisioned_db):
    counters, snaps, preds, vbs = _state()
    assert counters == {}, f"fresh DB must have an empty ledger: {counters}"
    assert snaps == []
    assert preds == 0 and vbs == 0
    with psycopg.connect(**DB_KW, autocommit=True) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT relname FROM pg_class WHERE relkind='r' "
            "AND relnamespace='public'::regnamespace").fetchall()}
        assert "version_counters" in tables
        assert "snapshot_versions" in tables
        assert {"teams", "matches", "predictions", "value_bets"} <= tables
        fn = conn.execute(
            "SELECT p.prosecdef, coalesce(r.rolsuper, false), "
            "coalesce(r.rolbypassrls, false), p.proconfig "
            "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
            "WHERE p.proname='allocate_next' AND p.prokind='f'"
        ).fetchone()
        assert fn is not None, "allocate_next function missing"
        assert fn[0] is True, "allocate_next must be SECURITY DEFINER"
        cfg = fn[3] or []
        assert any(c.startswith("search_path=") for c in cfg), \
            f"search_path must be pinned: {cfg}"
        rls = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity "
            "FROM pg_class WHERE relnamespace='public'::regnamespace "
            "AND relkind='r'").fetchall()}
        assert rls.get("version_counters") == (True, True)
        assert rls.get("snapshot_versions") == (True, True)


@e2e
def test_e2_a5_cycle_switch_on(provisioned_db, monkeypatch):
    s = E2E(monkeypatch)
    try:
        s.seed_teams()
        s.set_fixture("2025-01-01T15:00:00Z")
        before = _state()
        before_on = s.psn_calls["n"]
        s.run(DSN)
        assert s.psn_calls["n"] - before_on >= 1, \
            "A5 path must use real psycopg"
        counters, snaps, preds, vbs = _state()
        for lineage in ("prediction_snapshot", "model_value_bet_snapshot"):
            base = before[0].get(lineage, 0)
            assert counters.get(lineage, 0) == base + 1, \
                f"{lineage} must advance by exactly one: {before[0]} -> {counters}"
        assert len(snaps) == len(before[1]) + 2
        assert preds == before[2] + 1
        assert vbs == before[3] + 1
        with s.conn:
            mv = s.conn.execute(
                "SELECT p.model_version, vs.snapshot_id "
                "FROM predictions p "
                "LEFT JOIN snapshot_versions vs "
                "  ON vs.snapshot_id LIKE 'pred-%' "
                "WHERE p.id > 0 ORDER BY p.id DESC LIMIT 1").fetchone()
            assert mv[0] is not None and len(mv[0]) <= 20
            assert mv[1] is not None and mv[1].startswith("pred-")
    finally:
        s.close()


@e2e
def test_e3_idempotent_rerun_noop(provisioned_db, monkeypatch):
    s = E2E(monkeypatch)
    try:
        s.seed_teams()
        m1 = s.set_fixture("2025-02-01T15:00:00Z")
        first = _state()
        s.run(DSN)  # persist: v_new for identity #1
        after_first = _state()
        for lineage in ("prediction_snapshot", "model_value_bet_snapshot"):
            assert after_first[0].get(lineage, 0) == \
                first[0].get(lineage, 0) + 1
        assert after_first[2] == first[2] + 1

        # Re-run the SAME identity: same schedule row (same match date), and
        # the faked upsert surfaces the SAME match id (no new match row is
        # inserted on the re-run).
        s.rerun_same_identity()
        s.run(DSN)
        after_second = _state()
        assert after_second[0] == after_first[0], \
            "identical re-run must not advance the counter"
        assert after_second[1] == after_first[1], \
            "identical re-run must not add a snapshot"
        assert after_second[2] == after_first[2], \
            "identical re-run must not add a domain row"
        assert after_second[3] == after_first[3]
    finally:
        s.close()


@e2e
def test_e4_kill_switch_frozen_ledger(provisioned_db, monkeypatch):
    s = E2E(monkeypatch)
    try:
        s.seed_teams()
        s.set_fixture("2025-02-05T15:00:00Z")  # NEW identity -> legacy row is new
        before = _state()
        before_off = s.psn_calls["n"]
        s.run(None)  # PULL THE SWITCH
        assert s.psn_calls["n"] == before_off, \
            "psycopg must NOT be used by the pipeline while the switch is OFF"
        after = _state()
        assert after[0] == before[0], "ledger moved while switch was OFF"
        assert after[1] == before[1], "new snapshot while switch was OFF"
        assert after[2] == before[2], "new REAL prediction row while OFF"
        assert after[3] == before[3], "new REAL value-bet row while OFF"
        # The legacy path wrote (through the faked PostgREST boundary with the legacy payload shape.
        legacy_ins = [c for c in s.store["calls"]
                      if c[0] == "predictions" and c[1] == "insert"]
        assert len(legacy_ins) == 1, "legacy run must write its row"
        payload = legacy_ins[0][2]
        assert "model_version" not in payload, \
            "legacy payload must not carry the A5 audit column"
        vb_ins = [c for c in s.store["calls"]
                  if c[0] == "value_bets" and c[1] == "insert"]
        assert len(vb_ins) == 1, "legacy run must write its value bet (EV>0.03)"
        assert payload.get("home_team") == HOME
        assert payload.get("away_team") == AWAY
        assert "over" in str(payload.get("best_bet_market", "")).lower()
        assert payload.get("best_bet_odds") == 1.8
    finally:
        s.close()


@e2e
def test_e5_revive_monotonic_resume(provisioned_db, monkeypatch):
    s = E2E(monkeypatch)
    try:
        s.seed_teams()
        before = _state()
        frozen_pred = before[0].get("prediction_snapshot", 0)
        frozen_vb = before[0].get("model_value_bet_snapshot", 0)
        assert frozen_pred >= 1, "revive scenario needs a prior A5 generation"
        prior_ids = {r[1] for r in before[1]}

        s.set_fixture("2025-02-06T15:00:00Z")  # genuinely NEW identity
        s.run(DSN)  # flip the switch back ON
        counters, snaps, preds, vbs = _state()
        assert counters["prediction_snapshot"] == frozen_pred + 1, \
            f"counter must continue from the frozen value: {frozen_pred} -> {counters['prediction_snapshot']}"
        assert counters["model_value_bet_snapshot"] == frozen_vb + 1
        new_ids = {r[1] for r in snaps}
        fresh = new_ids - prior_ids
        assert len(fresh) == 2, f"expected 2 new snapshots, got {fresh}"
        assert all(i.startswith("pred-") or i.startswith("vb-") for i in fresh)
        new_rows = [r for r in snaps if r[1] in fresh]
        assert {r[2] for r in new_rows} == {frozen_pred + 1, frozen_vb + 1}
        assert preds == before[2] + 1 and vbs == before[3] + 1
    finally:
        s.close()


@e2e
def test_e6_observability_masking_and_liveness(provisioned_db, monkeypatch):
    # 1) Password-only masking; the secret never appears in the masked form.
    secret = "topsecret123"
    raw = f"postgresql://postgres:{secret}@127.0.0.1:{PGPORT}/{DBNAME}"
    masked = a5_observability.sanitize_dsn(raw)
    assert secret not in masked
    assert masked == f"postgresql://postgres:***@127.0.0.1:{PGPORT}/{DBNAME}"
    assert a5_observability.sanitize_dsn("") == ""
    assert a5_observability.sanitize_dsn(None) == ""
    # 2) Live reachability on THIS run's real DSN (unskips the D8.5
    #    A5_TEST_PG_DSN-gated probes by exercising the same contract here).
    reachable, detail = a5_observability.a5_reachability(DSN, timeout=5)
    assert reachable is True and detail == "ok"
    # 3) Unreachable DSN fails SOFT: bool False + operator-safe detail, no raise.
    bad = "host=127.0.0.1 port=3999 dbname=none user=nobody"
    reachable_bad, detail_bad = a5_observability.a5_reachability(bad, timeout=2)
    assert reachable_bad is False
    assert isinstance(detail_bad, str) and detail_bad.startswith("connect-failed:")
    # 4) Env-driven mode view flips legacy <-> a5 with the masked DSN only.
    monkeypatch.delenv("A5_PIPELINE_DSN", raising=False)
    info_off = a5_observability.a5_mode_info()
    assert info_off["mode"] == "legacy" and info_off["enabled"] is False
    assert info_off["dsn_masked"] is None
    monkeypatch.setenv("A5_PIPELINE_DSN", raw)
    info_on = a5_observability.a5_mode_info()
    assert info_on["mode"] == "a5" and info_on["enabled"] is True
    assert secret not in (info_on["dsn_masked"] or "")
    assert f"@127.0.0.1:{PGPORT}/{DBNAME}" in info_on["dsn_masked"]


@e2e
def test_e7_d82_inspection_sql_runs_clean(provisioned_db):
    """The D8.2 read-only discovery SQL executes clean on the E2E database
    (APPLIED state) and reports the A5 objects it exists to verify."""
    sql_path = os.path.join(
        REPO, "supabase/inspection/a5_d8_readonly_inspection.sql")
    cmd = [PGSQL, "-h", PGHOST, "-p", str(PGPORT), "-U", "postgres",
           "-d", DBNAME, "-v", "ON_ERROR_STOP=1", "-q", "-f", sql_path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"inspection SQL failed: {r.stderr[:800]}"
    out = r.stdout
    assert len(out) > 500, "inspection output suspiciously small"
    for marker in ("version_counters", "snapshot_versions", "allocate_next"):
        assert marker in out, f"inspection output missing {marker!r}"
