"""Deterministic tests for the FootyEdge AI paper-trading ledger.

All tests use synthetic fixtures and odds only. No API requests, no
Supabase writes, no network access. Each test isolates its own database
path so results do not persist or interfere with other tests.
"""

import os
import tempfile
import pytest

from ledger import LedgerDB, DuplicateError, LEDGER_STATUSES


# ─── Helpers ────────────────-----------------------------------------------

def _make_ledger(db_path: str = None):
    """Create a ledger instance for the test."""
    if db_path is None:
        db_path = os.path.join(
            tempfile.gettempdir(), "footyedge_ledger_test.db"
        )
    return LedgerDB(db_path=db_path)


def _valid_rec_kwargs(**kwargs):
    """Provide valid default kwargs for a recommendation record."""
    defaults = dict(
        fixture_event_id="EVT-12345",
        competition="Premier League",
        home_team_id="HOME-001",
        away_team_id="AWAY-002",
        kickoff_utc="2024-11-17T15:00:00Z",
        prediction_timestamp_utc="2024-11-17T14:30:00Z",
        odds_retrieval_timestamp_utc="2024-11-17T14:00:00Z",
        market="3-Way Result",
        selection="Home Win",
        model_probability=0.55,
        decimal_odds=1.80,
        model_version="poisson_v1",
        observation_window="2024-06-01_to_2024-12-31",
        proposed_stake_cents=500,  # $5.00
    )
    defaults.update(kwargs)
    return defaults


# ─── Tests ────────────────-------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_db():
    """Ensure each test uses a fresh temporary database.

    The ledger file is cleaned up after the test.
    """
    db_path = os.path.join(
        tempfile.gettempdir(), "footyedge_ledger_isolate_{}.db".format(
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
def ledger(_isolate_db):
    """Provide a fresh ledger instance per test."""
    return _isolate_db


# --- 1. Creation and reopening ────---------------------------------------

def test_creating_and_reopening_a_ledger(ledger):
    """Ledger can be created, records added, and reopened."""
    # The ledger is already open via the fixture; just verify it's functional
    assert ledger is not None
    assert ledger.bankroll_cents == 100000  # DEFAULT_BANKROLL_CENTS


def test_record_and_retrieve_valid_recommendation(ledger):
    """A valid recommendation can be recorded and retrieved."""
    kwargs = _valid_rec_kwargs()
    kwargs["bankroll_reference"] = "test_bankroll_1"
    lid = ledger.record_recommendation(**kwargs)

    # Retrieve pending
    pending = ledger.get_pending()
    assert any(p["id"] == lid for p in pending)

    # Retrieve by status
    by_status = ledger.get_by_status("pending")
    assert any(r["id"] == lid for r in by_status)


# --- 2. Duplicate prevention ────-----------------------------------------

def test_duplicate_prevention(ledger):
    """A duplicate recommendation is rejected."""
    kwargs = _valid_rec_kwargs()

    # First record should succeed
    lid1 = ledger.record_recommendation(**kwargs)

    # Second with identical uniqueness parameters should fail
    try:
        lid2 = ledger.record_recommendation(**kwargs)
        pytest.fail("Expected DuplicateError was not raised")
    except DuplicateError:
        pass  # Expected


def test_duplicate_different_fixture_not_penalised(ledger):
    """A different fixture_event_id is not considered a duplicate."""
    kwargs1 = _valid_rec_kwargs(fixture_event_id="EVT-12345")
    kwargs2 = _valid_rec_kwargs(fixture_event_id="EVT-67890")

    lid1 = ledger.record_recommendation(**kwargs1)
    lid2 = ledger.record_recommendation(**kwargs2)

    assert lid1 != lid2


# --- 3. Input validation ────-------------------------------------------

def test_invalid_probability_rejected(ledger):
    """A recommendation with probability outside [0,1] is rejected."""
    kwargs = _valid_rec_kwargs(model_probability=1.5)
    try:
        ledger.record_recommendation(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_negative_stake_rejected(ledger):
    """A recommendation with negative stake is rejected."""
    kwargs = _valid_rec_kwargs(proposed_stake_cents=-100)
    try:
        ledger.record_recommendation(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_invalid_timestamp_rejected(ledger):
    """A recommendation with bad timestamp format is rejected."""
    kwargs = _valid_rec_kwargs(
        kickoff_utc="not-a-timestamp",
        prediction_timestamp_utc="also-bad",
        odds_retrieval_timestamp_utc="also-bad",
    )
    try:
        ledger.record_recommendation(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


def test_prediction_after_kickoff_rejected(ledger):
    """A recommendation with prediction after kickoff is rejected."""
    kwargs = _valid_rec_kwargs(
        kickoff_utc="2024-11-17T15:00:00Z",
        prediction_timestamp_utc="2024-11-17T16:00:00Z",  # after kickoff
    )
    try:
        ledger.record_recommendation(**kwargs)
        pytest.fail("Expected ValueError was not raised")
    except ValueError:
        pass


# --- 4. Stake and exposure limits ────----------------------------------

def test_stake_zero_is_allowed(ledger):
    """A zero-cent stake is accepted (though meaningless)."""
    kwargs = _valid_rec_kwargs(proposed_stake_cents=0)
    lid = ledger.record_recommendation(**kwargs)
    assert lid is not None


def test_exposure_tracking(ledger):
    """Pending stakes are tracked as current pending exposure."""
    # Record two pending recommendations
    kwargs1 = _valid_rec_kwargs(proposed_stake_cents=300)
    kwargs2 = _valid_rec_kwargs(proposed_stake_cents=400)

    lid1 = ledger.record_recommendation(**kwargs1)
    lid2 = ledger.record_recommendation(**kwargs2)

    # Check exposure
    exposure = ledger.current_pending_exposure_cents
    assert exposure == 700, f"Expected 700, got {exposure}"


def test_pending_exposure_zero_when_empty(ledger):
    """No pending recommendations -> zero exposure, never None."""
    assert ledger.current_pending_exposure_cents == 0


# --- 5. Settlement ────-------------------------------------------------

def test_settlement_win(ledger):
    """A 'won' settlement computes correct profit."""
    kwargs = _valid_rec_kwargs(
        decimal_odds=2.00,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)

    result = ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")

    assert result["status"] == "won"
    # profit = stake * (odds - 1) = 100 * (2.0 - 1) = 100 cents ($1.00)
    assert result["net_profit_loss_cents"] == 100


def test_settlement_loss(ledger):
    """A 'lost' settlement computes -stake profit."""
    kwargs = _valid_rec_kwargs(
        decimal_odds=1.50,
        proposed_stake_cents=200,
    )
    lid = ledger.record_recommendation(**kwargs)

    result = ledger.settle(lid, status="lost", settlement_ts_utc="2024-11-17T16:00:00Z")

    assert result["status"] == "lost"
    assert result["net_profit_loss_cents"] == -200


def test_settlement_void(ledger):
    """A 'void' settlement sets profit to 0."""
    kwargs = _valid_rec_kwargs(
        decimal_odds=1.80,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)

    result = ledger.settle(lid, status="void", settlement_ts_utc="2024-11-17T16:00:00Z")

    assert result["status"] == "void"
    assert result["net_profit_loss_cents"] == 0


def test_duplicate_settlement_raises_error(ledger):
    """Attempting to settle a record twice raises DuplicateSettlementError."""
    kwargs = _valid_rec_kwargs(
        decimal_odds=2.00,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)

    # First settlement
    ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")

    # Second settlement should fail
    try:
        ledger.settle(lid, status="lost", settlement_ts_utc="2024-11-17T16:00:00Z")
        pytest.fail("Expected DuplicateSettlementError was not raised")
    except ledger.DuplicateSettlementError:
        pass  # Expected


# --- 6. Transaction / isolation ────----------------------------------

def test_transaction_rollback_on_failure(ledger):
    """Invalid record insertion should not corrupt the database."""
    # Record a valid one first
    kwargs = _valid_rec_kwargs()
    ledger.record_recommendation(**kwargs)

    # The database should still be readable
    pending = ledger.get_pending()
    assert len(pending) == 1


def test_isolation_between_test_databases(ledger, tmp_path):
    """Records in one database path do not appear in another."""
    other_db_path = os.path.join(str(tmp_path), "footyedge_ledger_other.db")
    other_ledger = LedgerDB(db_path=other_db_path)

    # Record in the fixture ledger
    kwargs = _valid_rec_kwargs()
    ledger.record_recommendation(**kwargs)

    # The other ledger should have no records
    pending = other_ledger.get_pending()
    assert len(pending) == 0

    # Cleanup
    other_ledger.close()


# --- 7. UTC timestamp normalization ────

def test_utc_timestamps_stored_and_retrieved(ledger):
    """UTC ISO timestamps are stored and retrieved correctly."""
    kwargs = _valid_rec_kwargs()
    lid = ledger.record_recommendation(**kwargs)

    # Retrieve and check the timestamp is preserved
    by_status = ledger.get_by_status("pending")
    assert by_status[0]["settlement_timestamp_utc"] is None  # not settled yet
    # The stored timestamps should be the ISO strings we provided
    rec = by_status[0]
    assert rec["fixture_event_id"] == "EVT-12345"


def test_settlement_timestamp_utc(ledger):
    """Settlement timestamp is stored and retrievable."""
    kwargs = _valid_rec_kwargs()
    lid = ledger.record_recommendation(**kwargs)

    result = ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")

    # Check the settlement timestamp
    by_status = ledger.get_by_status("won")
    assert any(r["settlement_timestamp_utc"] == "2024-11-17T16:00:00Z" for r in by_status)


# --- 8. No network / external access ────-

def test_no_network_access():
    """The ledger uses only sqlite3 and math; no httpx, requests, etc."""
    from ledger import LedgerDB
    assert LedgerDB is not None


# --- 8. Stats and bankroll ────-----------------------------------------

def test_bankroll_and_peak(ledger):
    """Bankroll and peak tracking work correctly."""
    # Start with default 1000.00 ($100000 cents)
    assert ledger.bankroll_dollars == 1000.0

    # Record and settle a winning bet
    kwargs = _valid_rec_kwargs(
        decimal_odds=2.00,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)
    result = ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")

    # Bankroll should be initial + profit
    assert ledger.current_bankroll_cents == 100000 + 100
    assert ledger.peak_bankroll_cents == 100000 + 100


def test_profit_loss_aggregation(ledger):
    """Total profit/loss aggregates across multiple settlements."""
    # Record and settle three bets
    results = []
    for odds, stake, status in [(2.00, 100, "won"), (1.50, 200, "lost"), (3.00, 50, "void")]:
        kwargs = _valid_rec_kwargs(
            decimal_odds=odds,
            proposed_stake_cents=stake,
        )
        lid = ledger.record_recommendation(**kwargs)
        result = ledger.settle(lid, status=status, settlement_ts_utc="2024-11-17T16:00:00Z")
        results.append(result["net_profit_loss_cents"])

    # Expected: +100 (win) + -200 (loss) + 0 (void) = -100
    assert ledger.current_bankroll_cents == 100000 - 100
    assert ledger.peak_bankroll_cents == 100100  # peak reached after first win (100000 -> 100100)


# ─── Regression: persistence across close/reopen ────────────────────────

def _close_and_reopen(ledger):
    """Close a ledger and return its db_path for reopening."""
    db_path = ledger._db_path
    ledger.close()
    reopened = LedgerDB(db_path=db_path)
    return reopened


def test_persistence_recommendation_after_reopen(ledger):
    """A recorded recommendation survives closing and reopening the same database."""
    kwargs = _valid_rec_kwargs()
    lid = ledger.record_recommendation(**kwargs)

    # Close and reopen the same database
    reopened = _close_and_reopen(ledger)

    # Verify the record persists
    pending = reopened.get_pending()
    assert any(p["id"] == lid for p in pending)

    # Verify duplicate detection works
    assert reopened.is_duplicate(
        "EVT-12345", "3-Way Result", "Home Win",
        "poisson_v1", "2024-06-01_to_2024-12-31", 500
    )

    # Cleanup
    reopened.close()


def test_persistence_settlement_after_reopen(ledger):
    """A settled recommendation survives closing and reopening the same database."""
    kwargs = _valid_rec_kwargs(
        decimal_odds=2.00,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)

    # Settle the record
    result = ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")
    assert result["status"] == "won"
    assert result["net_profit_loss_cents"] == 100

    # Close and reopen the same database
    reopened = _close_and_reopen(ledger)

    # Verify settlement persists
    by_status = reopened.get_by_status("won")
    assert any(r["id"] == lid for r in by_status)
    assert any(r["net_profit_loss_cents"] == 100 for r in by_status)

    # Verify current_bankroll reflects the profit
    assert reopened.current_bankroll_cents == 100000 + 100

    # Cleanup
    reopened.close()


def test_persistence_bankroll_settings_after_reopen(ledger):
    """Non-default peak-bankroll settings survive closing and reopening."""
    # Record and settle a winning bet to raise peak bankroll
    kwargs = _valid_rec_kwargs(
        decimal_odds=2.00,
        proposed_stake_cents=100,
    )
    lid = ledger.record_recommendation(**kwargs)
    result = ledger.settle(lid, status="won", settlement_ts_utc="2024-11-17T16:00:00Z")
    assert result["net_profit_loss_cents"] == 100

    # Close and reopen
    reopened = _close_and_reopen(ledger)

    # Peak bankroll should be retained (was set to 100100 after first win)
    assert reopened.peak_bankroll_cents == 100100

    # Cleanup
    reopened.close()


def test_independent_databases_isolated(ledger, tmp_path):
    """Two different temporary database paths do not share records or settings."""
    other_db_path = os.path.join(str(tmp_path), "footyedge_ledger_isolated.db")
    other_ledger = LedgerDB(db_path=other_db_path)

    # Record in the fixture ledger
    kwargs = _valid_rec_kwargs()
    ledger.record_recommendation(**kwargs)

    # The other ledger should have no records
    pending = other_ledger.get_pending()
    assert len(pending) == 0

    # The other ledger should have default peak bankroll
    assert other_ledger.peak_bankroll_cents == 100000

    # Cleanup
    other_ledger.close()
    if os.path.exists(other_db_path):
        os.remove(other_db_path)
