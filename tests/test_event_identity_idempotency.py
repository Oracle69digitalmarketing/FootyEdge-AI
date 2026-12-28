"""Phase 17L D5 — Event Identity and Idempotency Guard tests (offline only).

No network, no database, no live Supabase calls.

Covers D5 Variant B:
  - Surrogate event identity using "event_identity_id".
  - Composite natural-key identity using "(domain, event_key)".
  - Versioned fingerprint incorporating "contract_version".
  - Separation of explanation fields from fingerprinted semantic payload.
  - Immutable event identity and append-only application/domain records.
  - Atomic duplicate/conflict classification through idempotency_guard.
"""

from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT))

from event_identity_idempotency import (  # noqa: E402
    SurrogateEventIdentity,
    CompositeEventIdentity,
    EventRecord,
    GuardResult,
    idempotency_guard,
    compute_event_content_fingerprint,
    snapshot_to_event_record,
    value_bet_to_event_record,
    CONTRACT_VERSION,
)
from snapshots import CONTRACT_VERSION as SV  # noqa: E402


# ---------------------------------------------------------------------------
# Helper: build a minimal event dict with semantic fields
# ---------------------------------------------------------------------------

def _event(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
    base = {
        "event_type": "prediction_snapshot",
        "domain": "prediction_snapshot",
        "event_key": "pred_001",
        "home_team": "Liverpool",
        "away_team": "Manchester United",
        "match_id": "match_001",
        "prediction_id": "pred_001",
        "value_bet_id": None,
        "odds": 2.10,
        "our_probability": 0.55,
        "ev": 0.155,
        "status": "active",
        "kelly_percentage": 5.0,        # explanation field — excluded from fingerprint
        "confidence": 0.88,             # explanation field — excluded from fingerprint
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


def _vb_event(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
    base = {
        "event_type": "model_value_bet_snapshot",
        "domain": "model_value_bet_snapshot",
        "event_key": "vb_001",
        "home_team": "Liverpool",
        "away_team": "Manchester United",
        "match_id": "match_001",
        "prediction_id": "pred_001",
        "value_bet_id": "vb_001",
        "odds": 2.10,
        "our_probability": 0.45,
        "ev": 0.125,
        "status": "active",
        "kelly_percentage": 2.5,        # explanation field — excluded from fingerprint
        "match_timestamp": "2026-01-15T14:00:00Z",  # explanation field
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Surrogate/composite identity generation and stability
# ---------------------------------------------------------------------------

def test_surrogate_identity_generation():
    """Surrogate identity is generated from event_identity_id."""
    content = _event()
    fingerprint = compute_event_content_fingerprint(content)
    rec = EventRecord(
        event_identity_id="evt_abc123",
        domain=None,
        event_key=None,
        content_hash=fingerprint,
        contract_version=CONTRACT_VERSION,
        payload=content,
        created_at=content["created_at"],
    )
    identity = rec.identity()
    assert isinstance(identity, SurrogateEventIdentity)
    assert identity.event_identity_id == "evt_abc123"


def test_composite_identity_generation():
    """Composite identity is generated from (domain, event_key)."""
    content = _event()
    fingerprint = compute_event_content_fingerprint(content)
    rec = EventRecord(
        event_identity_id=None,
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash=fingerprint,
        contract_version=CONTRACT_VERSION,
        payload=content,
        created_at=content["created_at"],
    )
    identity = rec.identity()
    assert isinstance(identity, CompositeEventIdentity)
    assert identity.domain == "prediction_snapshot"
    assert identity.event_key == "pred_001"


def test_identity_stability_under_same_content():
    """Same content → same identity (surrogate and composite are stable)."""
    content1 = _event()
    content2 = _event()  # identical

    fp1 = compute_event_content_fingerprint(content1)
    fp2 = compute_event_content_fingerprint(content2)
    assert fp1 == fp2  # deterministic

    rec1 = EventRecord(
        event_identity_id="evt_same",
        domain=None,
        event_key=None,
        content_hash=fp1,
        contract_version=CONTRACT_VERSION,
        payload=content1,
        created_at=content1["created_at"],
    )
    rec2 = EventRecord(
        event_identity_id="evt_same",
        domain=None,
        event_key=None,
        content_hash=fp2,
        contract_version=CONTRACT_VERSION,
        payload=content2,
        created_at=content2["created_at"],
    )
    assert rec1.identity() == rec2.identity()


# ---------------------------------------------------------------------------
# Fingerprint versioning
# ---------------------------------------------------------------------------

def test_fingerprint_includes_contract_version():
    """Fingerprint incorporates contract_version — change = different hash."""
    content1 = _event()
    content2 = _event()
    # Modify contract_version in one
    content2["contract_version"] = "2.0.0"
    h1 = compute_event_content_fingerprint(content1)
    h2 = compute_event_content_fingerprint(content2)
    assert h1 != h2


def test_fingerprint_v1_compatibility():
    """CONTRACT_VERSION = '1.0.0' is the approved v1 fingerprint version."""
    assert CONTRACT_VERSION == "1.0.0"


# ---------------------------------------------------------------------------
# Semantic vs explanation-field separation
# ---------------------------------------------------------------------------

def test_fingerprint_ignores_kelly_percentage():
    """Changing kelly_percentage (explanation) does NOT change content fingerprint."""
    content1 = _event()
    content2 = _event({"kelly_percentage": 3.0})
    h1 = compute_event_content_fingerprint(content1)
    h2 = compute_event_content_fingerprint(content2)
    assert h1 == h2


def test_fingerprint_ignores_confidence():
    """Changing confidence (explanation) does NOT change content fingerprint."""
    content1 = _event()
    content2 = _event({"confidence": 0.92})
    h1 = compute_event_content_fingerprint(content1)
    h2 = compute_event_content_fingerprint(content2)
    assert h1 == h2


def test_fingerprint_includes_semantic_fields():
    """Changing semantic fields (home_team, odds, etc.) DOES change fingerprint."""
    content1 = _event()
    content2 = _event({"home_team": "Arsenal", "odds": 3.0})
    h1 = compute_event_content_fingerprint(content1)
    h2 = compute_event_content_fingerprint(content2)
    assert h1 != h2


def test_fingerprint_includes_event_type_and_domain():
    """event_type and domain (semantic) are fingerprinted."""
    content1 = _event()
    content2 = _event({"event_type": "model_value_bet_snapshot"})
    h1 = compute_event_content_fingerprint(content1)
    h2 = compute_event_content_fingerprint(content2)
    assert h1 != h2


# ---------------------------------------------------------------------------
# EventRecord immutability (NamedTuple)
# ---------------------------------------------------------------------------

def test_event_record_immutable():
    """EventRecord fields cannot be modified after creation."""
    rec = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    try:
        rec.event_identity_id = "new_id"  # type: ignore
        assert False, "Should have raised AttributeError"
    except AttributeError:
        pass


# ---------------------------------------------------------------------------
# Idempotency guard — conflict classification
# ---------------------------------------------------------------------------

def test_guard_first_event():
    """First accepted event: guard returns accepted=True, reason='first'."""
    candidate = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    result = idempotency_guard(candidate, None)
    assert result.accepted is True
    assert result.reason == "first"


def test_guard_identical_retry_duplicate():
    """Identical retry: same surrogate ID + same fingerprint → duplicate, no-op."""
    candidate = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is True
    assert result.reason == "duplicate"


def test_guard_identical_retry_different_fingerprint_conflicting():
    """Same surrogate ID but different fingerprint → conflicting, fail closed."""
    candidate = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="new_hash",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is False
    assert result.reason == "conflicting"


def test_guard_same_natural_identity_conflicting_fingerprint():
    """Same (domain, event_key) + different fingerprint → conflicting, fail closed."""
    candidate = EventRecord(
        event_identity_id=None,
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="new_hash",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id=None,
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is False
    assert result.reason == "conflicting"


def test_guard_same_natural_identity_duplicate():
    """Same (domain, event_key) + same fingerprint → duplicate."""
    candidate = EventRecord(
        event_identity_id=None,
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id=None,
        domain="prediction_snapshot",
        event_key="pred_001",
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is True
    assert result.reason == "duplicate"


def test_guard_invalid_identity():
    """Invalid or incomplete identity (both surrogate and composite null) → reject."""
    candidate = EventRecord(
        event_identity_id=None,
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id=None,
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is False
    assert result.reason == "invalid"


def test_guard_identity_mismatch_reject():
    """Mixed identity types or mismatch → reject."""
    candidate = EventRecord(
        event_identity_id="evt_001",  # surrogate
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id=None,  # composite null
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={},
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is False
    assert result.reason == "reject"


def test_guard_conflicting_payload_never_overwrites():
    """Conflicting payload should never overwrite historical evidence."""
    candidate = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="new_hash",
        contract_version=CONTRACT_VERSION,
        payload={"ev": 0.50},  # different ev
        created_at="2026-01-15T10:30:00Z",
    )
    existing = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc",
        contract_version=CONTRACT_VERSION,
        payload={"ev": 0.155},  # original ev
        created_at="2026-01-15T10:00:00Z",
    )
    result = idempotency_guard(candidate, existing)
    assert result.accepted is False
    assert result.reason == "conflicting"


# ---------------------------------------------------------------------------
# D4.2 compatibility: snapshot -> event record conversion
# ---------------------------------------------------------------------------

def test_snapshot_to_event_record():
    """Convert D4.2 snapshot into EventRecord (append-only domain)."""
    content = _event()
    snap_content = {
        "snapshot_id": "snap_001",
        "snapshot_version": 1,
        "prediction_id": "pred_001",
        "content_hash": compute_event_content_fingerprint(content),
        "contract_version": CONTRACT_VERSION,
        "created_at": content["created_at"],
    }
    rec = snapshot_to_event_record("snap_001", "pred_001", snap_content)
    assert rec.event_identity_id == "snap:snap_001"
    assert rec.domain == "prediction_snapshot"
    assert rec.event_key == "pred_001"
    assert rec.content_hash != ""  # deterministic fingerprint
    assert rec.contract_version == "1.0.0"


def test_value_bet_to_event_record():
    """Convert D4.2 model value-bet snapshot into EventRecord."""
    content = _vb_event()
    vb_content = {
        "value_bet_id": "vb_001",
        "value_bet_snapshot_version": 1,
        "prediction_id": "pred_001",
        "content_hash": compute_event_content_fingerprint(content),
        "contract_version": CONTRACT_VERSION,
        "created_at": content["created_at"],
    }
    rec = value_bet_to_event_record("vb_001", "pred_001", vb_content)
    assert rec.event_identity_id == "vb:snap:vb_001"
    assert rec.domain == "model_value_bet_snapshot"
    assert rec.event_key == "pred_001"
    assert rec.content_hash != ""
    assert rec.contract_version == "1.0.0"


# ---------------------------------------------------------------------------
# to_dict serialization
# ---------------------------------------------------------------------------

def test_event_record_to_dict():
    """EventRecord.to_dict() returns the expected shape."""
    rec = EventRecord(
        event_identity_id="evt_001",
        domain=None,
        event_key=None,
        content_hash="abc123",
        contract_version=CONTRACT_VERSION,
        payload={"odds": 2.10, "ev": 0.155},
        created_at="2026-01-15T10:30:00Z",
    )
    d = rec.to_dict()
    assert d == {
        "event_identity_id": "evt_001",
        "domain": None,
        "event_key": None,
        "content_hash": "abc123",
        "contract_version": "1.0.0",
        "payload": {"odds": 2.10, "ev": 0.155},
        "created_at": "2026-01-15T10:30:00Z",
    }


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_fingerprint_with_minimal_fields():
    """Fingerprint works with only required semantic fields present."""
    minimal = {
        "event_type": "prediction_snapshot",
        "domain": "prediction_snapshot",
        "event_key": "pred_minimal",
        "home_team": "Team A",
        "away_team": "Team B",
        "match_id": "match_minimal",
        "prediction_id": "pred_minimal",
        "odds": 2.0,
        "our_probability": 0.5,
        "ev": 0.1,
        "status": "active",
    }
    h = compute_event_content_fingerprint(minimal)
    assert isinstance(h, str)
    assert len(h) == 64  # SHA-256 hex digest


def test_fingerprint_with_vb_semantic_fields():
    """Fingerprint works with value-bet semantic fields."""
    minimal_vb = {
        "event_type": "model_value_bet_snapshot",
        "domain": "model_value_bet_snapshot",
        "event_key": "vb_minimal",
        "home_team": "Team A",
        "away_team": "Team B",
        "match_id": "match_minimal",
        "prediction_id": "pred_minimal",
        "value_bet_id": "vb_minimal",
        "odds": 2.0,
        "our_probability": 0.5,
        "ev": 0.1,
        "status": "active",
    }
    h = compute_event_content_fingerprint(minimal_vb)
    assert isinstance(h, str)
    assert len(h) == 64  # SHA-256 hex digest