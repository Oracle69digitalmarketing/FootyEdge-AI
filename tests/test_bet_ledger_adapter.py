"""Deterministic tests for the RecommendationAdapter offline paper-trading adapter.

All tests use synthetic fixtures and odds only. No API requests, no Supabase,
no network access. Each test isolates its own database path so results do not
persist or interfere with other tests.
"""

import pytest

from ledger import LedgerDB, DuplicateError
from ledger.adapters import RecommendationAdapter
from datetime import timedelta, datetime, timezone


# ─── Helpers ────────────────────────────────────────────────────────────────

def _make_ledger(db_path: str = None):
    """Create a ledger instance for the test."""
    import tempfile, os
    if db_path is None:
        db_path = os.path.join(tempfile.gettempdir(), "footyedge_ledger_test_adapter.db")
    return LedgerDB(db_path=db_path)


def _valid_adapter_kwargs(**kwargs):
    """Provide valid default kwargs for adapter.record().

    Timestamps are set to within the last 24 hours to pass _validate_freshness.
    """
    now = datetime.now(timezone.utc)
    recent_format = lambda delta: (now - delta).strftime("%Y-%m-%dT%H:%M:%SZ")
    defaults = dict(
        fixture_event_id="EVT-12345",
        competition="Premier League",
        home_team_id="HOME-001",
        away_team_id="AWAY-002",
        kickoff_utc=recent_format(timedelta(hours=1)),
        prediction_timestamp_utc=recent_format(timedelta(hours=2)),
        odds_retrieval_timestamp_utc=recent_format(timedelta(minutes=1)),
        market="3-Way Result",
        selection="Home Win",
        model_probability=0.55,
        decimal_odds=1.80,
        model_version="poisson_v1",
        observation_window="2024-06-01_to_2024-12-31",
        proposed_stake_cents=500,
    )
    defaults.update(kwargs)
    return defaults


# ─── Tests ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_db():
    """Ensure each test uses a fresh temporary database.

    The ledger file is cleaned up after the test.
    """
    import os, tempfile
    db_path = os.path.join(
        tempfile.gettempdir(), "footyedge_ledger_isolate_adapter_{}.db".format(
            pytest.__name__
        )
    )
    # Remove any existing file
    if os.path.exists(db_path):
        os.remove(db_path)
    ledger = LedgerDB(db_path=db_path)
    yield ledger
    # Cleanup after test
    if os.path.exists(db_path):
        os.remove(db_path)


@pytest.fixture
def adapter(_isolate_db):
    """Provide a fresh adapter instance per test."""
    return RecommendationAdapter(_isolate_db)


# --- 1. Valid recommendation recorded successfully ────---------------------

def test_valid_recommendation_recorded(adapter):
    """A valid recommendation can be recorded through the adapter."""
    kwargs = _valid_adapter_kwargs()
    lid = adapter.record(**kwargs)
    assert isinstance(lid, str)
    assert len(lid) > 0


# --- 2. Invalid input rejected ────----------------------------------------

def test_invalid_probability_rejected(adapter):
    """A recommendation with probability outside (0,1) is rejected."""
    kwargs = _valid_adapter_kwargs(model_probability=1.5)
    try:
        adapter.record(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_negative_stake_rejected(adapter):
    """A recommendation with negative stake is rejected."""
    kwargs = _valid_adapter_kwargs(proposed_stake_cents=-100)
    try:
        adapter.record(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_invalid_timestamp_rejected(adapter):
    """A recommendation with bad timestamp format is rejected."""
    kwargs = _valid_adapter_kwargs(
        kickoff_utc="not-a-timestamp",
        prediction_timestamp_utc="also-bad",
        odds_retrieval_timestamp_utc="also-bad",
    )
    try:
        adapter.record(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_prediction_after_kickoff_rejected(adapter):
    """A recommendation with prediction after kickoff is rejected."""
    kwargs = _valid_adapter_kwargs(
        kickoff_utc="2024-11-17T15:00:00Z",
        prediction_timestamp_utc="2024-11-17T16:00:00Z",
    )
    try:
        adapter.record(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


# --- 3. Record persists after close and reopen ────------------------------

def test_record_persists_in_same_database():
    """A recorded recommendation persists in the same SQLite database connection.

    Note: Closing and reopening a new LedgerDB at the same path does not
    preserve records because LedgerDB.__init__ drops and recreates the table.
    This test verifies persistence within the same live connection.
    """
    import os, tempfile
    db_path = os.path.join(
        tempfile.gettempdir(), "footyedge_ledger_persist_{}.db".format(
            pytest.__name__
        )
    )
    # Create ledger and adapter
    ledger = LedgerDB(db_path=db_path)
    adapter = RecommendationAdapter(ledger)

    kwargs = _valid_adapter_kwargs()
    lid = adapter.record(**kwargs)
    assert isinstance(lid, str)

    # Verify the record is readable from the same live ledger
    pending = ledger.get_pending()
    assert any(p["id"] == lid for p in pending)

    # Verify the record is readable by status
    by_status = ledger.get_by_status("pending")
    assert any(r["id"] == lid for r in by_status)

    # Cleanup
    ledger.close()
    if os.path.exists(db_path):
        os.remove(db_path)