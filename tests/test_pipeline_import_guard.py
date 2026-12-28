"""A5-D7 Commit-1 regression: prediction_pipeline module-level import guard.

Guards the module-level Supabase client initialization carried by the
Phase-17 candidate lineage:

- A5-only environment (no SUPABASE_URL / SUPABASE_KEY /
  SUPABASE_SERVICE_KEY): importing prediction_pipeline must succeed and must
  NOT construct a Supabase client (no create_client call, no client bound,
  no None-credential construction).
- Configured environment: the module-level client is constructed.

Import-time (module initialization) test only; run_pipeline() is never
invoked by this module.
"""
from __future__ import annotations

import importlib
import sys

import pytest  # noqa: F401  (pytest is the runner)


def _reload_prediction_pipeline():
    for name in [
        m
        for m in sys.modules
        if m == "prediction_pipeline" or m.startswith("prediction_pipeline.")
    ]:
        del sys.modules[name]
    return importlib.import_module("prediction_pipeline")


def test_pipeline_imports_in_a5_only_environment_without_client(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    monkeypatch.setenv("A5_PIPELINE_DSN", "postgresql://integration/a5d7_test")

    module = _reload_prediction_pipeline()

    # The `else:` guard must hold: no client is constructed without
    # credentials (proves create_client(None, None) never happens at import).
    assert module.SUPABASE_URL is None
    assert module.SUPABASE_KEY is None
    assert not hasattr(module, "supabase")


def test_pipeline_constructs_client_when_configured(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-key-not-a-real-secret")
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)

    module = _reload_prediction_pipeline()

    # Configured environment: the module-level client exists (the else:
    # branch executes exactly once at import time).
    assert module.SUPABASE_URL == "https://example.supabase.co"
    assert hasattr(module, "supabase")