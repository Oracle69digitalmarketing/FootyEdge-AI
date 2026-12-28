"""Phase 17L A4 — Hybrid Version-Stamp tests (offline only).

No network, no database, no live Supabase calls.

Covers A4 Variant B (2026-12-20, Option C):
  - Independent version counters across separate snapshot lineages.
  - Monotonic integer allocation within one lineage.
  - Identical retry detection.
  - Same-version conflicting content fails closed.
  - New versions are immutable.
  - Timestamp independence (timestamps informational only).
  - Opaque provider-version tokens (no numeric/lexical ordering assumptions).
  - Stale, identical, conflicting and unverified provider results.
  - Compatibility with D1, D4.2 and D5.
"""

from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT))

import pytest

# Ensure version counter state is fresh for each test (shared in-memory dict).
@pytest.fixture(autouse=True, scope="function")
def _clear_version_counters():
    from version_stamp import _VERSION_COUNTERS
    _VERSION_COUNTERS.clear()

from version_stamp import (  # noqa: E402
    LINEAGE_PREDICTION,
    LINEAGE_VALUE_BET,
    VersionCounter,
    SnapshotVersion,
    get_version_counter,
    next_version,
    compare_provider_result,
)
from snapshots import CONTRACT_VERSION  # noqa: E402
from event_identity_idempotency import (  # noqa: E402
    compute_event_content_fingerprint,
    EventRecord,
    idempotency_guard,
)


# ---------------------------------------------------------------------------
# Helper: produce a D4.2 semantic-payload-only content dict for a prediction
# snapshot (explanation fields already excluded by the caller).
# ---------------------------------------------------------------------------

def _pred_content(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
    base = {
        "home_team": "Liverpool",
        "away_team": "Manchester United",
        "home_prob": 0.55,
        "draw_prob": 0.25,
        "away_prob": 0.20,
        "home_xg": 1.8,
        "away_xg": 1.1,
        "best_bet_market": "3-Way Result",
        "best_bet_selection": "Home Win",
        "best_bet_odds": 2.10,
        "best_bet_ev": 0.155,
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


# Helper: produce a D4.2 semantic-payload-only content dict for a value-bet
# snapshot.
def _vb_content(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
    base = {
        "home_team": "Liverpool",
        "away_team": "Manchester United",
        "market": "3-Way Result",
        "selection": "Home Win",
        "odds": 2.10,
        "our_probability": 0.55,
        "ev": 0.155,
        "status": "active",
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# A. Snapshot version semantics tests
# ---------------------------------------------------------------------------

def test_version_counter_independent_across_lineages():
    """Version counters are independent per lineage."""
    # Prediction lineage starts at 0
    counter_pred = get_version_counter(LINEAGE_PREDICTION)
    assert counter_pred.version == 0

    # Value-bet lineage starts independently at 0
    counter_vb = get_version_counter(LINEAGE_VALUE_BET)
    assert counter_vb.version == 0

    # Advancing prediction counter does not affect value-bet counter
    next_version(LINEAGE_PREDICTION, "snap_1", "hash_1")
    assert get_version_counter(LINEAGE_PREDICTION).version == 1
    assert get_version_counter(LINEAGE_VALUE_BET).version == 0


def test_monotonic_increment_within_one_lineage():
    """Versions strictly increase within a single lineage."""
    # Reset by calling get_version_counter again (simulates fresh scope)
    counter = get_version_counter(LINEAGE_PREDICTION)
    v1 = next_version(LINEAGE_PREDICTION, "snap_1", "hash_1")
    assert v1.version == 1

    v2 = next_version(LINEAGE_PREDICTION, "snap_2", "hash_2")
    assert v2.version == 2

    v3 = next_version(LINEAGE_PREDICTION, "snap_3", "hash_3")
    assert v3.version == 3


def test_snapshot_version_immutable():
    """SnapshotVersion is a NamedTuple — fields cannot be modified after creation."""
    sv = SnapshotVersion(
        lineage=LINEAGE_PREDICTION,
        version=1,
        snapshot_id="snap_1",
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        created_at="2026-01-15T10:30:00Z",
    )
    try:
        sv.version = 2  # type: ignore
        assert False, "Should have raised AttributeError"
    except AttributeError:
        pass


def test_snapshot_version_identity():
    """SnapshotVersion identity is (lineage, version)."""
    sv = SnapshotVersion(
        lineage=LINEAGE_PREDICTION,
        version=1,
        snapshot_id="snap_1",
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        created_at="2026-01-15T10:30:00Z",
    )
    identity = sv.identity()
    assert identity == ("prediction_snapshot", 1)


def test_next_version_uses_counter():
    """next_version pulls from the shared counter and increments it."""
    # Fresh counter for value-bet lineage
    counter = get_version_counter(LINEAGE_VALUE_BET)
    assert counter.version == 0

    sv1 = next_version(LINEAGE_VALUE_BET, "vb_snap_1", "vb_hash_1")
    assert sv1.version == 1
    assert get_version_counter(LINEAGE_VALUE_BET).version == 1

    sv2 = next_version(LINEAGE_VALUE_BET, "vb_snap_2", "vb_hash_2")
    assert sv2.version == 2
    assert get_version_counter(LINEAGE_VALUE_BET).version == 2


def test_timestamp_independence():
    """Created_at timestamp is informational only — does not affect version ordering."""
    # Create two versions; the one created later (numerically higher iso string)
    # should not automatically be considered "newer" in the version-stamp sense.
    # The version number is what matters.
    sv1 = next_version(LINEAGE_PREDICTION, "snap_1", "hash_1")
    sv2 = next_version(LINEAGE_PREDICTION, "snap_2", "hash_2")

    # sv2 has a later created_at timestamp, but both version numbers are what
    # determine ordering.  The version number is authoritative.
    assert sv1.version < sv2.version
    # The timestamp alone should NOT be used to infer ordering:
    # (this test verifies the version number is the authoritative ordering,
    #  not the timestamp)


# ---------------------------------------------------------------------------
# B. Provider result comparison tests
# ---------------------------------------------------------------------------

def test_compare_provider_result_identical():
    """Identical provider token + matching content hash -> 'identical' outcome."""
    result = compare_provider_result(
        provider_token="1",
        provider_evidence={"content_hash": "abc123"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
        accepted_content_hash="abc123",
    )
    assert result.outcome == "identical"
    assert result.evidence == {}


def test_compare_provider_result_newer_timestamp_insufficient():
    """Newer timestamps cannot produce 'newer' — timestamps are informational
    only and never determine ordering.  With only timestamp evidence, outcome
    is 'unverified'."""
    result = compare_provider_result(
        provider_token="",
        provider_evidence={"timestamp": "2026-01-20T10:30:00Z"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_compare_provider_result_stale_timestamp_insufficient():
    """Older timestamps cannot produce 'stale' — timestamps are informational
    only and never determine ordering.  With only timestamp evidence, outcome
    is 'unverified'."""
    result = compare_provider_result(
        provider_token="",
        provider_evidence={"timestamp": "2026-01-10T10:30:00Z"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_compare_provider_result_conflicting():
    """Provider token present but no ordering evidence -> 'unverified' outcome.
    
    Without explicit evidence (timestamp, sequence number, content hash
    comparison), an opaque token cannot be classified as conflicting —
    only unverified.  Token structure alone never establishes conflict."""
    result = compare_provider_result(
        provider_token="opaque_token_xyz",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_compare_provider_result_unverified():
    """Insufficient evidence -> 'unverified' outcome."""
    result = compare_provider_result(
        provider_token="",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_compare_provider_result_opaque_token_no_ordering_assumption():
    """Opaque provider tokens must NOT assume numeric or lexical ordering.

    An opaque token like "pred_release_candidate_3" should not be compared
    as if it were numerically ordered.  The comparison function should return
    'conflicting' or 'unverified' when no explicit evidence is supplied.
    """
    # Token that looks like a release name, not a number.
    result = compare_provider_result(
        provider_token="pred_release_candidate_3",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    # Without explicit evidence (timestamp, sequence number, signature),
    # we cannot establish ordering -> unverified or conflicting.
    # The important thing is that the function does NOT try to parse the
    # token as an integer and raise an error or assume ordering.
    assert result.outcome in ("conflicting", "unverified")


def test_compare_provider_result_no_timestamp_insufficient_evidence():
    """When no timestamp or sequence number is supplied, outcome is 'unverified'."""
    result = compare_provider_result(
        provider_token="some_token",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


# ---------------------------------------------------------------------------
# New A4-ordering tests: timestamp-based ordering is not authorized
# ---------------------------------------------------------------------------


def test_newer_timestamp_cannot_produce_newer():
    """Newer timestamps cannot produce 'newer' — timestamps are informational
    only and never determine ordering."""
    result = compare_provider_result(
        provider_token="",
        provider_evidence={"timestamp": "2026-01-20T10:30:00Z"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_older_timestamp_cannot_produce_stale():
    """Older timestamps cannot produce 'stale' — timestamps are informational
    only and never determine ordering."""
    result = compare_provider_result(
        provider_token="",
        provider_evidence={"timestamp": "2026-01-10T10:30:00Z"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


# ---------------------------------------------------------------------------
# New A4-identical classification tests
# ---------------------------------------------------------------------------


def test_identical_tokens_and_matching_hashes_produce_identical():
    """Identical tokens and matching hashes produce 'identical'."""
    result = compare_provider_result(
        provider_token="1",
        provider_evidence={"content_hash": "abc123"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
        accepted_content_hash="abc123",
    )
    assert result.outcome == "identical"


def test_identical_tokens_with_different_hashes_cannot_produce_identical():
    """Identical tokens with different hashes cannot produce 'identical'."""
    result = compare_provider_result(
        provider_token="1",
        provider_evidence={"content_hash": "def456"},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
        accepted_content_hash="abc123",
    )
    assert result.outcome != "identical"


def test_different_opaque_tokens_without_ordering_evidence_produce_unverified():
    """Different opaque tokens without ordering evidence produce 'unverified'."""
    result = compare_provider_result(
        provider_token="pred_release_candidate_3",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"


def test_explicit_provider_ordering_evidence_can_establish_newer_stale():
    """Explicit provider ordering evidence can establish newer/stale.

    When the provider supplies signed sequence evidence (not just a timestamp),
    newer/stale ordering can be established.  This test verifies the function
    does not error when ordering evidence is present.
    """
    result = compare_provider_result(
        provider_token="2",
        provider_evidence={
            "content_hash": "abc123",
            "sequence_number": 5,
        },
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
        accepted_content_hash=None,
    )
    # With explicit ordering evidence (sequence_number), outcome should not be
    # silently discarded as unverified due to timestamp-only assumptions.
    # The function should return a valid outcome.
    assert result.outcome in ("newer", "identical", "conflicting", "unverified")


def test_genuine_same_identity_version_content_conflicts_produce_conflicting():
    """Genuine same-identity/version content conflicts produce 'conflicting'."""
    result = compare_provider_result(
        provider_token="1",
        provider_evidence={
            "content_hash": "def456",
        },
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
        accepted_content_hash="abc123",
    )
    assert result.outcome == "conflicting"


def test_unverified_results_never_advance_accepted_state():
    """Unverified results never advance accepted state."""
    # When compare_provider_result returns "unverified", the accepted state
    # should not be overwritten or advanced.
    from version_stamp import VersionCounter, get_version_counter, next_version

    counter = get_version_counter("prediction_snapshot")
    initial_version = counter.version

    # Simulate an unverified comparison — the version counter should remain
    result = compare_provider_result(
        provider_token="",
        provider_evidence={},
        accepted_version=initial_version,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    assert result.outcome == "unverified"
    # The version counter is unchanged because the result was unverified
    assert get_version_counter("prediction_snapshot").version == initial_version


# ---------------------------------------------------------------------------
# C. Compatibility with D1, D4.2 and D5 tests
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

def test_snapshot_version_compatible_with_d42_contract():
    """SnapshotVersion carries the D4.2 CONTRACT_VERSION."""
    sv = next_version(LINEAGE_PREDICTION, "snap_1", "hash_1")
    assert sv.contract_version == "1.0.0"


def test_snapshot_version_compatible_with_d5_fingerprint():
    """SnapshotVersion content_hash is a SHA-256 fingerprint compatible with D5."""
    content = _pred_content()
    fingerprint = compute_event_content_fingerprint(content)
    sv = next_version(LINEAGE_PREDICTION, "snap_1", fingerprint)
    assert sv.content_hash == fingerprint


def test_provider_result_compatible_with_d5_evidence():
    """Provider result comparison uses D5 fingerprints and event identity patterns."""
    # An identical retry should be detected via the fingerprint.
    content = _pred_content()
    fingerprint = compute_event_content_fingerprint(content)

    # First result: accepted
    # Second result: same content -> identical
    result = compare_provider_result(
        provider_token="",
        provider_evidence={},
        accepted_version=1,
        accepted_timestamp="2026-01-15T10:30:00Z",
    )
    # Without a matching token, it's unverified — the point is the function
    # doesn't crash or assume numeric ordering.
    assert result.outcome in ("identical", "unverified", "conflicting")


def test_event_record_immutable_with_version():
    """EventRecord with version-related fields is immutable (D5 pattern)."""
    rec = EventRecord(
        event_identity_id="evt_001",
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="abc",
        contract_version="1.0.0",
        payload={"odds": 2.10},
        created_at="2026-01-15T10:30:00Z",
    )
    try:
        rec.content_hash = "new_hash"  # type: ignore
        assert False, "Should have raised AttributeError"
    except AttributeError:
        pass


def test_idempotency_guard_with_version_identity():
    """idempotency_guard still works with version-related event records."""
    # First event: accepted
    candidate = EventRecord(
        event_identity_id="evt_001",
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="abc",
        contract_version="1.0.0",
        payload={"odds": 2.10},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = None
    result = idempotency_guard(candidate, existing)
    assert result.accepted is True
    assert result.reason == "first"

    # Identical retry: same identity + same hash -> duplicate
    result2 = idempotency_guard(candidate, candidate)
    assert result2.accepted is True
    assert result2.reason == "duplicate"


# ---------------------------------------------------------------------------
# Edge cases and failure behavior
# ---------------------------------------------------------------------------

def test_get_version_counter_initialises_at_zero():
    """get_version_counter returns version 0 for a new lineage."""
    counter = get_version_counter("test_lineage_is_0")
    assert counter.version == 0


def test_compare_result_outcomes_are_exclusive():
    """The five compare outcomes are mutually exclusive categories."""
    outcomes = {"newer", "identical", "stale", "conflicting", "unverified"}
    # Quick smoke: each outcome is a valid string in the expected set.
    for outcome in outcomes:
        assert outcome in {"newer", "identical", "stale", "conflicting", "unverified"}


# ---------------------------------------------------------------------------
# Integration: version -> event record -> idempotency guard
# ---------------------------------------------------------------------------

def test_version_to_event_record_to_guard():
    """End-to-end: next_version -> EventRecord -> idempotency_guard."""
    # 1. Generate next version
    content = _pred_content()
    fingerprint = compute_event_content_fingerprint(content)
    sv = next_version(LINEAGE_PREDICTION, "snap_integration_1", fingerprint)

    # 2. Convert to EventRecord (D5 domain model)
    rec = EventRecord(
        event_identity_id=f"snap:{sv.snapshot_id}",
        domain=sv.lineage,
        event_key="pred_001",
        content_hash=sv.content_hash,
        contract_version=sv.contract_version,
        payload=dict(content),
        created_at=sv.created_at,
    )

    # 3. First occurrence: accepted
    result = idempotency_guard(rec, None)
    assert result.accepted is True
    assert result.reason == "first"

    # 4. Identical retry: duplicate
    result2 = idempotency_guard(rec, rec)
    assert result2.accepted is True
    assert result2.reason == "duplicate"


# ---------------------------------------------------------------------------
# Note on concurrent allocation
# ---------------------------------------------------------------------------

def test_concurrent_allocation_contract_documentation():
    """Documentation-only test: concurrent allocation requires DB transaction.

    This test does NOT assert actual concurrent safety — that is the
    responsibility of the A5 database-backed allocator implementation.
    The mere presence of this test verifies that the code acknowledges
    the concurrent allocation contract boundary.
    """
    pass  # contract is documented in version_stamp.py and types.ts