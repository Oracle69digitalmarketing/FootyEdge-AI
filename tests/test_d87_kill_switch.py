"""D8.7 — A5 kill switch & stepwise downgrade (isolated PostgreSQL).

The A5 kill switch is the environment variable A5_PIPELINE_DSN, read at each
fixture boundary inside prediction_pipeline.run_pipeline() (unset/empty =
legacy path, set = A5 transaction path). This test proves the switch on a
real PostgreSQL carrying the real A5 objects (allocator, RLS, counters,
snapshot identity) via the REAL psycopg/persist_prediction stack (same
harness as tests/test_pipeline_pattern1_integration.py):

  K1 ON:     DSN set    -> A5 branch runs: real persist_prediction commits
                           (counter advance + snapshot row + prediction row,
                           plus the dependent value-bet line); the legacy
                           supabase predictions/value-bets insert is NOT used.
  K2 OFF:    DSN unset  -> legacy branch runs: supabase predictions insert IS
                           used with the legacy (A5-column-free) payload;
                           psycopg is NEVER called; the A5 counters stay
                           FROZEN at their pre-pull values (no rollback, no
                           reset, no DDL) and no A5 row appears.
  K3 RESUME: OFF -> ON  -> (a) the SAME logical prediction re-runs as an
                           "identical" no-op (no new version, no new snap-
                           shot, no new row); (b) a genuinely NEW fixture
                           identity continues the counter MONOTONICALLY (v2
                           on top of the frozen v1) — stepwise downgrade and
                           re-enable with no DDL rollback and no counter
                           reset.

The pipeline's PostgREST boundary (team/match upserts, legacy inserts) is
faked — a raw local PostgreSQL cannot speak PostgREST. The fake is FK-faithful:
match upserts round-trip the real seeded match id so A5 domain inserts keep
valid FKs across runs. Team identity resolution is stubbed (orthogonal to the
kill switch; covered by the team-identity tests). The A5 write path itself is
never stubbed.
"""
import os
import sys
from types import SimpleNamespace

import pandas as pd
import psycopg
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

DBNAME = os.environ.get("A5_P1_DBNAME", "a5_pattern1")
PGHOST = os.environ.get("PGHOST", "/tmp/opencode/a5_pgsock")
PGPORT = os.environ.get("PGPORT", "55433")
DSN = f"host={PGHOST} port={PGPORT} dbname={DBNAME} user=postgres"

import prediction_pipeline  # noqa: E402

CONNECTION_KW = dict(host=PGHOST, port=int(PGPORT), dbname=DBNAME, user="postgres")

LEAGUE = "ENG-Premier League"  # target league; the fake feed only serves this
HOME, AWAY = "Alpha United", "Beta City"


def _avail():
    try:
        with psycopg.connect(**CONNECTION_KW, autocommit=True, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


needs_pg = pytest.mark.skipif(
    not _avail(),
    reason="isolated PostgreSQL (A5_P1_DBNAME) not running",
)


# ---------------------------------------------------------------------------
# Fake PostgREST boundary (supabase client as used by prediction_pipeline)
# ---------------------------------------------------------------------------

class FakeBuilder:
    def __init__(self, store, name):
        self.store = store
        self.name = name

    def upsert(self, row, *a, **k):
        self.store["calls"].append((self.name, "upsert", row))
        return self

    def insert(self, row, *a, **k):
        self.store["calls"].append((self.name, "insert", row))
        return self

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def execute(self):
        if self.name == "matches":
            # FK-faithful: the upsert surfaces the real seeded match row id.
            data = [{"id": self.store["match_id"]}]
        else:
            data = [{"id": 1000 + self.store["ids_used"]}]
            self.store["ids_used"] += 1
        return SimpleNamespace(data=data, count=None)


class FakeSupabase:
    def __init__(self, match_id):
        self.store = {"calls": [], "ids_used": 0, "match_id": match_id}

    def table(self, name):
        return FakeBuilder(self.store, name)


def _wipe_all(conn):
    conn.execute(
        "TRUNCATE value_bets, predictions, version_counters, snapshot_versions "
        "RESTART IDENTITY CASCADE"
    )
    conn.execute("DELETE FROM matches")
    conn.execute("DELETE FROM teams")
    conn.execute(
        "INSERT INTO teams (id, name, league_name) VALUES "
        f"(1, {HOME!r}, {LEAGUE!r}), (2, {AWAY!r}, {LEAGUE!r})"
    )


def _state():
    with psycopg.connect(**CONNECTION_KW, autocommit=True) as conn:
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
    # Home EV = .501*1.9-1 = -0.048; Over EV = .6*1.8-1 = +0.08 > 0.03, so the
    # best (and only value) line is Over 2.5 @ 1.8 -> exercises the dependent
    # model_value_bet_snapshot allocation as well.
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


class Scenario:
    def __init__(self, monkeypatch):
        self.psn_calls = {"n": 0}
        self.match_ids = []
        self.fake_supabase = None
        real_connect = psycopg.connect

        def tracking_connect(*a, **k):
            self.psn_calls["n"] += 1
            return real_connect(*a, **k)

        monkeypatch.setattr(psycopg, "connect", tracking_connect)
        # Module global created at import (line ~34); pin it so teardown
        # restores the original and per-fixture fakes swap below.
        monkeypatch.setattr(prediction_pipeline, "supabase", None, raising=False)
        monkeypatch.setattr(
            prediction_pipeline, "compute_ewma_form_factors", lambda df: {}
        )
        monkeypatch.setattr(
            prediction_pipeline, "resolve_canonical_id_db",
            lambda name, source=None, supabase=None: (name, 1 if name == HOME else 2),
        )
        monkeypatch.setattr(
            prediction_pipeline, "fetch_market_odds", _odds_feed
        )
        monkeypatch.setattr(
            prediction_pipeline.goal_agent, "calculate",
            lambda mu_h, mu_a: _CANNED_DIST,
        )

        # League-aware fake feed: the pipeline constructs one FBref per league
        # and loops all of LEAGUES. Only the target league serves the fixture;
        # every other league gets an empty schedule and is skipped cleanly.
        # This mirrors real isolations (per-league fixtures) and prevents the
        # same identity from being processed (and deduped as a no-op) across
        # seven leagues in one run.
        class _FB:
            df = None            # set per fixture by Scenario
            target_league = LEAGUE

            def __init__(self, *a, **k):
                self.leagues = k.get("leagues")

            def read_schedule(self):
                if self.leagues != type(self).target_league:
                    return None
                return type(self).df

        monkeypatch.setattr(prediction_pipeline.sd, "FBref", _FB)
        self._fb = _FB

        self.conn = psycopg.connect(**CONNECTION_KW, autocommit=True)
        _wipe_all(self.conn)
        self.conn.commit()

    def set_fixture(self, match_ts):
        row = self.conn.execute(
            "INSERT INTO matches (home_team_id, away_team_id, match_date, league) "
            "VALUES (1, 2, %s::timestamp, %s) RETURNING id",
            (match_ts.replace("T", " ").replace("Z", ""), LEAGUE),
        ).fetchone()
        self.match_ids.append(row[0])
        self.fake_supabase = FakeSupabase(row[0])
        prediction_pipeline.supabase = self.fake_supabase  # restored on teardown
        self._fb.df = pd.DataFrame([{
            "datetime": match_ts,
            "date": match_ts[:10],
            "home_team": HOME, "away_team": AWAY,
            "home_score": None, "away_score": None,
        }])

    def run(self, dsn_env):
        if dsn_env is None:
            prediction_pipeline.os.environ.pop("A5_PIPELINE_DSN", None)
        else:
            prediction_pipeline.os.environ["A5_PIPELINE_DSN"] = dsn_env
        prediction_pipeline.run_pipeline()

    def close(self):
        prediction_pipeline.os.environ.pop("A5_PIPELINE_DSN", None)
        self.conn.close()


@needs_pg
def test_k1_switch_on_uses_real_a5_path(monkeypatch):
    s = Scenario(monkeypatch)
    try:
        s.set_fixture("2025-01-01T15:00:00Z")
        before_on = s.psn_calls["n"]
        s.run(DSN)
        a5_delta = s.psn_calls["n"] - before_on

        counters, snaps, preds, vbs = _state()
        assert counters.get("prediction_snapshot") == 1, counters
        assert counters.get("model_value_bet_snapshot") == 1, counters
        assert len(snaps) == 2
        by_lineage = {r[0]: r for r in snaps}
        assert by_lineage["prediction_snapshot"][1].startswith("pred-")
        assert by_lineage["model_value_bet_snapshot"][1].startswith("vb-")
        assert preds == 1 and vbs == 1

        # Real psycopg was used by the A5 transaction (delta isolates the pipeline
        # from the _state() probes).
        assert a5_delta >= 1, "A5 path did not open a psycopg connection"

        # The legacy insert path was NOT used; the A5 audit landed in the DB.
        calls = s.fake_supabase.store["calls"]
        assert [c for c in calls if c[0] == "predictions" and c[1] == "insert"] == []
        assert [c for c in calls if c[0] == "value_bets" and c[1] == "insert"] == []
        assert sum(1 for c in calls if c[0] == "teams" and c[1] == "upsert") == 2
        match_calls = [c for c in calls if c[0] == "matches" and c[1] == "upsert"]
        assert len(match_calls) == 1
        # On the persisted A5 row the audit column carries the accepted ref.
        with s.conn:
            row = s.conn.execute(
                "SELECT model_version, home_prob FROM predictions LIMIT 1"
            ).fetchone()
            assert row[0] is not None and len(row[0]) <= 20
            assert abs(float(row[1]) - 0.501) < 1e-9
    finally:
        s.close()


@needs_pg
def test_k2_switch_off_legacy_writes_counters_frozen(monkeypatch):
    s = Scenario(monkeypatch)
    try:
        s.set_fixture("2025-01-01T15:00:00Z")
        s.run(DSN)  # A5 run: v1 on both lineages + prediction + value bet
        counters1, snaps1, preds1, vbs1 = _state()
        assert counters1["prediction_snapshot"] == 1
        assert counters1["model_value_bet_snapshot"] == 1

        # Baseline for the delta measured around the OFF run only (the _state()
        # probes also open connections; a delta isolates the pipeline's OWN use).
        before_off = s.psn_calls["n"]
        s.run(None)  # PULL THE SWITCH, same logical fixture
        assert s.psn_calls["n"] == before_off, \
            "psycopg was used by the pipeline while the kill switch was OFF"

        counters2, snaps2, preds2, vbs2 = _state()
        # Counters FROZEN at pre-pull values: no rollback, no reset, no advance.
        assert counters2 == counters1, f"counters moved after kill: {counters2}"
        assert snaps2 == snaps1
        # A5 domain rows untouched in the real DB. (NOTE ON PLANE: A5 writes
        # land in the real PostgreSQL via psycopg; the legacy path writes
        # through the PostgREST boundary, which is faked here — so evidence of
        # the legacy row lives in the fake's call log, and evidence that the
        # kill switch stopped A5 is that the REAL A5 tables/predictions did
        # not grow.)
        assert preds2 == preds1, "new A5 prediction row appeared after kill"
        assert vbs2 == vbs1, "new A5 value-bet row appeared after kill"

        # The legacy path wrote its own prediction row (legacy schema: no A5
        # audit columns), and the legacy value-bet insert happened too.
        inserts = {name: [c[2] for c in s.fake_supabase.store["calls"]
                          if c[0] == name and c[1] == "insert"]
                   for name in ("predictions", "value_bets")}
        assert len(inserts["predictions"]) == 1
        assert len(inserts["value_bets"]) == 1
        payload = inserts["predictions"][0]
        assert payload["match_id"] == s.match_ids[0]
        assert payload["home_team"] == HOME and payload["away_team"] == AWAY
        assert payload["best_bet_selection"] == "Over 2.5 Goals"
        assert payload["best_bet_odds"] == 1.8
        # Legacy payload carries no A5 audit columns (A5 columns only exist on
        # the A5-branch row dict; the legacy insert is the pre-A5 shape).
        assert "model_version" not in payload, \
            "legacy payload leaked the A5 audit column"
    finally:
        s.close()


@needs_pg
def test_k3_stepwise_downgrade_and_monotonic_resume(monkeypatch):
    s = Scenario(monkeypatch)
    try:
        s.set_fixture("2025-01-01T15:00:00Z")  # identity #1 (match id 1)
        s.run(DSN)     # A5: v1 on both lineages + real prediction/value-bet rows
        s.run(None)    # legacy gap: legacy row goes to the fake, real DB frozen

        counters, snaps, preds, vbs = _state()
        assert counters["prediction_snapshot"] == 1
        assert preds == 1 and vbs == 1, "real A5 rows must be frozen in legacy mode"
        legacy_ins = [c for c in s.fake_supabase.store["calls"]
                      if c[0] == "predictions" and c[1] == "insert"]
        assert len(legacy_ins) == 1, "legacy run must have written its row"

        # (a) Re-enable: SAME identity (same fixture, same prediction ts) must
        # be an identical no-op: no new version, no new snapshot, no row.
        s.run(DSN)
        counters, snaps, preds, vbs = _state()
        assert counters["prediction_snapshot"] == 1, \
            f"identical rerun must not re-allocate: {counters}"
        assert counters["model_value_bet_snapshot"] == 1
        assert len(snaps) == 2
        assert preds == 1 and vbs == 1, "identical rerun must be a true no-op"
        legacy_ins = [c for c in s.fake_supabase.store["calls"]
                      if c[0] == "predictions" and c[1] == "insert"]
        assert len(legacy_ins) == 1, "A5 mode must not use the legacy insert"

        # (b) A genuinely NEW fixture identity (different match date ->
        # different fixture_event_id AND prediction ts) continues the counters
        # MONOTONICALLY on top of the frozen state — no truncate, no reset.
        s.set_fixture("2025-01-02T15:00:00Z")  # identity #2 (match id 2)
        s.run(DSN)
        counters, snaps, preds, vbs = _state()
        assert counters["prediction_snapshot"] == 2, \
            f"new identity must continue the counter monotonically: {counters}"
        assert counters["model_value_bet_snapshot"] == 2
        pred_snaps = [r for r in snaps if r[0] == "prediction_snapshot"]
        assert sorted(r[2] for r in pred_snaps) == [1, 2]
        assert len({r[1] for r in pred_snaps}) == 2, "snapshot ids must be unique"
        assert preds == 2 and vbs == 2
    finally:
        s.close()