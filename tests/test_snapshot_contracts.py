"""Phase 17L D4.2 Snapshot Contract tests (offline only).

No network, no database, no live Supabase calls.

Covers:
  - deterministic content_hash fingerprints
  - semantic payload vs explanation field separation
  - identity/version handling for both contracts
  - immutability / insert-only at application/domain level
  - v1 contract compatibility
"""

from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT))

from snapshots import (  # noqa: E402
    PredictionSnapshot,
    ModelValueBetSnapshot,
    compute_prediction_content_hash,
    compute_model_value_bet_content_hash,
    verify_prediction_snapshot,
    verify_model_value_bet_snapshot,
    CONTRACT_VERSION,
    PredictionSnapshotIdentity,
    ModelValueBetSnapshotIdentity,
)


# ---------------------------------------------------------------------------
# Helper: build a minimal prediction dict with all semantic fields
# ---------------------------------------------------------------------------

def _pred(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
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
        "kelly_percentage": 5.0,        # explanation field
        "over_2_5_prob": 0.62,          # explanation field
        "btts_prob": 0.48,              # explanation field
        "confidence": 0.88,             # explanation field
        "correct_scores": [{"score": "1-0", "prob": 0.12}],  # explanation field
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


# Helper: build a minimal value-bet dict with all semantic fields
def _vb(overrides: Dict[str, Any] = None) -> Dict[str, Any]:
    base = {
        "home_team": "Liverpool",
        "away_team": "Manchester United",
        "market": "3-Way Result",
        "selection": "Home Win",
        "odds": 2.10,
        "our_probability": 0.55,
        "ev": 0.155,
        "status": "active",
        "kelly_percentage": 2.5,        # explanation field
        "match_timestamp": "2026-01-15T14:00:00Z",  # explanation field
        "opening_odds": 2.20,           # explanation field
        "line_movement": "stabilized",  # explanation field
        "prediction_id": "pred_001",
        "created_at": "2026-01-15T10:30:00Z",
    }
    if overrides:
        base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Deterministic fingerprint tests
# ---------------------------------------------------------------------------

def test_deterministic_prediction_hash():
    """Same semantic payload → same content_hash every time."""
    pred = _pred()
    h1 = compute_prediction_content_hash(pred)
    h2 = compute_prediction_content_hash(pred)
    assert h1 == h2


def test_deterministic_value_bet_hash():
    """Same semantic payload → same content_hash every time."""
    vb = _vb()
    h1 = compute_model_value_bet_content_hash(vb)
    h2 = compute_model_value_bet_content_hash(vb)
    assert h1 == h2


# ---------------------------------------------------------------------------
# Semantic separation tests
# ---------------------------------------------------------------------------

def test_prediction_hash_ignores_kelly_percentage():
    """Changing kelly_percentage (explanation) does NOT change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"kelly_percentage": 3.0})  # different value
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 == h2  # hash should be identical despite kelly change


def test_prediction_hash_ignores_over_2_5_prob():
    """Changing over_2_5_prob (explanation) does NOT change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"over_2_5_prob": 0.70})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 == h2


def test_prediction_hash_ignores_btts_prob():
    """Changing btts_prob (explanation) does NOT change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"btts_prob": 0.55})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 == h2


def test_prediction_hash_ignores_confidence():
    """Changing confidence (explanation) does NOT change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"confidence": 0.92})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 == h2


def test_prediction_hash_ignores_correct_scores():
    """Changing correct_scores (explanation) does NOT change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"correct_scores": [{"score": "2-1", "prob": 0.08}]})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 == h2


def test_value_bet_hash_ignores_kelly_percentage():
    """Changing kelly_percentage (explanation) does NOT change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"kelly_percentage": 3.0})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 == h2


def test_value_bet_hash_ignores_match_timestamp():
    """Changing match_timestamp (explanation) does NOT change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"match_timestamp": "2026-01-16T14:00:00Z"})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 == h2


def test_value_bet_hash_ignores_opening_odds():
    """Changing opening_odds (explanation) does NOT change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"opening_odds": 2.30})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 == h2


def test_value_bet_hash_ignores_line_movement():
    """Changing line_movement (explanation) does NOT change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"line_movement": "shifted"})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 == h2


# ---------------------------------------------------------------------------
# Semantic payload inclusion tests
# ---------------------------------------------------------------------------

def test_prediction_hash_includes_home_team():
    """Changing home_team (semantic) DOES change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"home_team": "Manchester City"})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 != h2


def test_prediction_hash_includes_away_team():
    """Changing away_team (semantic) DOES change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"away_team": "Arsenal"})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 != h2


def test_prediction_hash_includes_probabilities():
    """Changing probability fields (semantic) DOES change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"home_prob": 0.70, "draw_prob": 0.15, "away_prob": 0.15})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 != h2


def test_prediction_hash_includes_xg():
    """Changing xG fields (semantic) DOES change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"home_xg": 2.5, "away_xg": 1.5})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 != h2


def test_prediction_hash_includes_best_bet():
    """Changing best_bet fields (semantic) DOES change content_hash."""
    pred1 = _pred()
    pred2 = _pred({"best_bet_selection": "Away Win", "best_bet_odds": 3.20})
    h1 = compute_prediction_content_hash(pred1)
    h2 = compute_prediction_content_hash(pred2)
    assert h1 != h2


def test_value_bet_hash_includes_semantic_fields():
    """Changing semantic fields (home_team, market, odds, etc.) DOES change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"home_team": "Arsenal", "odds": 3.0})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 != h2


def test_value_bet_hash_includes_market():
    """Changing market (semantic) DOES change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"market": "Both Teams to Score"})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 != h2


def test_value_bet_hash_includes_selection():
    """Changing selection (semantic) DOES change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"selection": "Away Win"})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 != h2


def test_value_bet_hash_includes_ev():
    """Changing ev (semantic) DOES change content_hash."""
    vb1 = _vb()
    vb2 = _vb({"ev": 0.25})
    h1 = compute_model_value_bet_content_hash(vb1)
    h2 = compute_model_value_bet_content_hash(vb2)
    assert h1 != h2


# ---------------------------------------------------------------------------
# Identity / version handling tests
# ---------------------------------------------------------------------------

def test_prediction_snapshot_identity():
    """Prediction snapshot identity is (snapshot_id, snapshot_version)."""
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    identity = PredictionSnapshotIdentity(snap.snapshot_id, snap.snapshot_version)
    assert identity == ("snap_001", 1)


def test_model_value_bet_snapshot_identity():
    """Model value-bet snapshot identity is (value_bet_id, value_bet_snapshot_version)."""
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=2,
        prediction_id="pred_001",
        content_hash="abc",
    )
    identity = ModelValueBetSnapshotIdentity(snap.value_bet_id, snap.value_bet_snapshot_version)
    assert identity == ("vb_001", 2)


def test_prediction_snapshot_contract_version():
    """All prediction snapshots have explicit contract_version = "1.0.0"."""
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    assert snap.contract_version == "1.0.0"


def test_model_value_bet_snapshot_contract_version():
    """All model value-bet snapshots have explicit contract_version = "1.0.0"."""
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    assert snap.contract_version == "1.0.0"


def test_contract_version_is_shared_across_contracts():
    """Both contracts use the same CONTRACT_VERSION constant."""
    from snapshots import CONTRACT_VERSION
    pred_snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    vb_snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    assert pred_snap.contract_version == CONTRACT_VERSION
    assert vb_snap.contract_version == CONTRACT_VERSION


# ---------------------------------------------------------------------------
# Verification tests
# ---------------------------------------------------------------------------

def test_verify_prediction_snapshot_matches():
    """verify_prediction_snapshot returns True when hash matches."""
    pred = _pred()
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash=compute_prediction_content_hash(pred),
    )
    assert verify_prediction_snapshot(snap, pred) is True


def test_verify_prediction_snapshot_mismatch():
    """verify_prediction_snapshot returns False when hash does not match."""
    pred = _pred()
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="wrong_hash",
    )
    assert verify_prediction_snapshot(snap, pred) is False


def test_verify_model_value_bet_snapshot_matches():
    """verify_model_value_bet_snapshot returns True when hash matches."""
    vb = _vb()
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash=compute_model_value_bet_content_hash(vb),
    )
    assert verify_model_value_bet_snapshot(snap, vb) is True


def test_verify_model_value_bet_snapshot_mismatch():
    """verify_model_value_bet_snapshot returns False when hash does not match."""
    vb = _vb()
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="wrong_hash",
    )
    assert verify_model_value_bet_snapshot(snap, vb) is False


# ---------------------------------------------------------------------------
# Immutability / insert-only pattern tests (NamedTuple frozen behavior)
# ---------------------------------------------------------------------------

def test_prediction_snapshot_immutable():
    """PredictionSnapshot fields cannot be modified after creation (NamedTuple)."""
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    try:
        # NamedTuple is immutable; this should raise AttributeError
        snap = snap._replace(snapshot_version=2)  # this is fine (_replace returns new)
        # But direct assignment should fail
        snap.snapshot_version = 2  # type: ignore  # noqa: F811
        assert False, "Should have raised AttributeError"
    except AttributeError:
        pass  # expected


def test_model_value_bet_snapshot_immutable():
    """ModelValueBetSnapshot fields cannot be modified after creation."""
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    try:
        snap.snapshot_version = 2  # type: ignore  # noqa: F811
        assert False, "Should have raised AttributeError"
    except AttributeError:
        pass  # expected


def test_prediction_snapshot_to_dict():
    """PredictionSnapshot.to_dict() returns the expected shape."""
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
        created_at="2026-01-15T10:30:00Z",
    )
    d = snap.to_dict()
    assert d == {
        "snapshot_id": "snap_001",
        "snapshot_version": 1,
        "prediction_id": "pred_001",
        "content_hash": "abc",
        "contract_version": "1.0.0",
        "created_at": "2026-01-15T10:30:00Z",
    }


def test_model_value_bet_snapshot_to_dict():
    """ModelValueBetSnapshot.to_dict() returns the expected shape."""
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
        created_at="2026-01-15T10:30:00Z",
    )
    d = snap.to_dict()
    assert d == {
        "value_bet_id": "vb_001",
        "value_bet_snapshot_version": 1,
        "prediction_id": "pred_001",
        "content_hash": "abc",
        "contract_version": "1.0.0",
        "created_at": "2026-01-15T10:30:00Z",
    }


# ---------------------------------------------------------------------------
# v1 compatibility tests
# ---------------------------------------------------------------------------

def test_contract_version_is_v1_compatible():
    """contract_version "1.0.0" is the approved v1 fingerprint version."""
    assert CONTRACT_VERSION == "1.0.0"


def test_prediction_snapshot_v1_identity_preserved():
    """Prediction snapshot v1 identity (snapshot_id, snapshot_version) is preserved."""
    snap = PredictionSnapshot(
        snapshot_id="snap_001",
        snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    # v1 contract: identity is the pair; no other identity fields exist
    assert snap.snapshot_id == "snap_001"
    assert snap.snapshot_version == 1


def test_model_value_bet_snapshot_v1_identity_preserved():
    """Model value-bet snapshot v1 identity (value_bet_id, value_bet_snapshot_version) is preserved."""
    snap = ModelValueBetSnapshot(
        value_bet_id="vb_001",
        value_bet_snapshot_version=1,
        prediction_id="pred_001",
        content_hash="abc",
    )
    # v1 contract: identity is the pair; no other identity fields exist
    assert snap.value_bet_id == "vb_001"
    assert snap.value_bet_snapshot_version == 1


# ---------------------------------------------------------------------------
# Edge case: empty / missing fields produce deterministic hash
# ---------------------------------------------------------------------------

def test_prediction_hash_with_minimal_fields():
    """Content hash works with only the required semantic fields present."""
    pred = {
        "home_team": "Team A",
        "away_team": "Team B",
        "home_prob": 0.5,
        "draw_prob": 0.3,
        "away_prob": 0.2,
        "home_xg": 1.0,
        "away_xg": 0.8,
        "best_bet_market": "3-Way Result",
        "best_bet_selection": "Home Win",
        "best_bet_odds": 2.0,
        "best_bet_ev": 0.1,
    }
    h = compute_prediction_content_hash(pred)
    assert isinstance(h, str)
    assert len(h) == 64  # SHA-256 hex digest length


def test_value_bet_hash_with_minimal_fields():
    """Content hash works with only the required semantic fields present."""
    vb = {
        "home_team": "Team A",
        "away_team": "Team B",
        "market": "3-Way Result",
        "selection": "Home Win",
        "odds": 2.0,
        "our_probability": 0.5,
        "ev": 0.1,
        "status": "active",
    }
    h = compute_model_value_bet_content_hash(vb)
    assert isinstance(h, str)
    assert len(h) == 64  # SHA-256 hex digest length