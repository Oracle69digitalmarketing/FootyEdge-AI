"""D8.5 observability tests.

Covers the A5 operational-state surface:
- sanitize_dsn / a5_mode_info: secret safety (password never leaks), stable
  shape for /api/health and cron logs.
- a5_reachability: best-effort, never raises; unreachable classes surface as
  data (connect-failed / query-failed / import failure).
- /api/health: the `a5` section is present in both modes; an unreachable A5
  DSN must NOT mark the web service unhealthy, and must NEVER echo the DSN.
- run_pipeline mode logging: the cron log opens in the right mode and ends
  with a greppable "A5 cycle summary" line (legacy and A5).

Hermetic: no external network (closed local port only) and no production
database. A5_TEST_PG_DSN (set by D8.8 E2E) enables the live-reachable probe.
"""
import os
import re

import pytest
from fastapi.testclient import TestClient

import api
from a5_observability import a5_mode_info, a5_reachability, sanitize_dsn

SECRET = "hunter2-secret"
DSN = f"postgresql://footyedge_pipeline:{SECRET}@db.example.com:5432/footyedge"
A5_ENV = "A5_PIPELINE_DSN"


# ---------------------------------------------------------------------------
# sanitize_dsn
# ---------------------------------------------------------------------------

class TestSanitizeDsn:
    def test_password_masked(self):
        out = sanitize_dsn(DSN)
        assert SECRET not in out
        assert "footyedge_pipeline:***@" in out
        assert "db.example.com:5432/footyedge" in out
        assert out.startswith("postgresql://")

    def test_no_password_no_mask(self):
        out = sanitize_dsn("postgresql://onlyuser@db.example.com:5433/dbx")
        assert "***" not in out
        assert "onlyuser@db.example.com:5433/dbx" in out

    def test_empty(self):
        assert sanitize_dsn("") == ""
        assert sanitize_dsn(None) == ""

    def test_unparseable_does_not_leak_or_raise(self):
        out = sanitize_dsn(":::totally-not-a-dsn:::")
        assert SECRET not in out
        assert out  # non-empty, safe fallback


# ---------------------------------------------------------------------------
# a5_mode_info
# ---------------------------------------------------------------------------

class TestModeInfo:
    def test_legacy_mode_when_dsn_unset(self, monkeypatch):
        monkeypatch.delenv(A5_ENV, raising=False)
        info = a5_mode_info()
        assert info["enabled"] is False
        assert info["dsn_configured"] is False
        assert info["mode"] == "legacy"
        assert info["dsn_masked"] is None
        assert info["reachable"] is None

    def test_a5_mode_masked_when_dsn_set(self, monkeypatch):
        monkeypatch.setenv(A5_ENV, DSN)
        info = a5_mode_info()
        assert info["enabled"] is True
        assert info["mode"] == "a5"
        assert info["dsn_masked"] is not None
        assert SECRET not in info["dsn_masked"]
        assert "db.example.com:5432" in info["dsn_masked"]
        assert info["reachable"] is None  # config-only view


# ---------------------------------------------------------------------------
# a5_reachability (never raises)
# ---------------------------------------------------------------------------

class TestReachability:
    def test_garbage_dsn_returns_data_not_exception(self):
        reachable, detail = a5_reachability("not-a-dsn-at-all")
        assert reachable is False
        assert detail

    def test_closed_local_port_unreachable(self):
        dsn = f"postgresql://nobody:{SECRET}@127.0.0.1:1/void"
        reachable, detail = a5_reachability(dsn, timeout=2)
        assert reachable is False
        assert SECRET not in detail

    @pytest.mark.skipif(
        not os.environ.get("A5_TEST_PG_DSN"),
        reason="A5_TEST_PG_DSN not set (provided by D8.8 E2E on the isolated PG)",
    )
    def test_reachable_when_dsn_works(self):
        reachable, detail = a5_reachability(os.environ["A5_TEST_PG_DSN"], timeout=5)
        assert reachable is True
        assert detail == "ok"


# ---------------------------------------------------------------------------
# /api/health `a5` section
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    client = TestClient(api.app)

    def test_health_legacy_mode_shape(self, monkeypatch):
        monkeypatch.delenv(A5_ENV, raising=False)
        res = self.client.get("/api/health")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "operational"
        assert body["a5"]["enabled"] is False
        assert body["a5"]["mode"] == "legacy"
        assert body["a5"]["dsn_masked"] is None

    def test_health_a5_enabled_unreachable_still_operational(self, monkeypatch):
        monkeypatch.setenv(A5_ENV, f"postgresql://nobody:{SECRET}@127.0.0.1:1/void")
        res = self.client.get("/api/health")
        assert res.status_code == 200
        body = res.json()
        # A5 being down is DATA, not a web-service health failure.
        assert body["status"] == "operational"
        assert body["a5"]["enabled"] is True
        assert body["a5"]["mode"] == "a5"
        assert body["a5"]["reachable"] is False
        assert body["a5"]["detail"]
        # The credential must never appear in the response.
        assert SECRET not in res.text
        assert body["a5"]["dsn_masked"].count("***") >= 1

    @pytest.mark.skipif(
        not os.environ.get("A5_TEST_PG_DSN"),
        reason="A5_TEST_PG_DSN not set (provided by D8.8 E2E on the isolated PG)",
    )
    def test_health_a5_reachable(self, monkeypatch):
        monkeypatch.setenv(A5_ENV, os.environ["A5_TEST_PG_DSN"])
        body = self.client.get("/api/health").json()
        assert body["a5"]["reachable"] is True
        assert body["a5"]["detail"] == "ok"


# ---------------------------------------------------------------------------
# run_pipeline mode banner + cycle summary (no network: patch the feed)
# ---------------------------------------------------------------------------

class TestPipelineLogging:
    def _run_with_empty_feeds(self, monkeypatch, prediction_pipeline, caplog):
        """Drive run_pipeline with an empty schedule so it executes the
        mode banner, the per-league loop (no fixtures), and the summary."""
        import pandas as pd

        class EmptyFBref:
            def __init__(self, *a, **k):
                pass

            def read_schedule(self):
                return pd.DataFrame()

        monkeypatch.setattr(prediction_pipeline.sd, "FBref", EmptyFBref)
        import logging as _logging
        with caplog.at_level(_logging.INFO, logger="pipeline"):
            prediction_pipeline.run_pipeline()
        return caplog.text

    def test_legacy_mode_banner_and_summary(self, monkeypatch, caplog):
        import prediction_pipeline
        monkeypatch.delenv(A5_ENV, raising=False)
        text = self._run_with_empty_feeds(monkeypatch, prediction_pipeline, caplog)
        assert "A5 pipeline mode: legacy (A5_PIPELINE_DSN not set)" in text
        assert "A5 cycle summary: mode=legacy (A5 path skipped; counters untouched)" in text
        assert "A5_PIPELINE_DSN not set" in text

    def test_a5_mode_banner_is_masked(self, monkeypatch, caplog):
        import prediction_pipeline
        monkeypatch.setenv(A5_ENV, DSN)
        text = self._run_with_empty_feeds(monkeypatch, prediction_pipeline, caplog)
        assert text.count("A5 pipeline mode: a5") == 1
        assert "footyedge_pipeline:***@db.example.com:5432/footyedge" in text
        assert SECRET not in text
        assert "A5 cycle summary:" in text
        assert "persist=0 noop=0 rejected=0 fixture_errors=0" in text
        assert "mode=a5" in text