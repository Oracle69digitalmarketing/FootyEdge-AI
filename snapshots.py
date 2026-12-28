"""Phase 17L D4.2 Snapshot Contracts (application/domain level).

Implements immutable, insert-only snapshot contracts with deterministic
content_hash fingerprints and explicit contract_version.

Two semantic contracts are defined:
  - prediction_snapshot_contract: identity (snapshot_id, snapshot_version)
  - model_value_bet_snapshot_contract: identity (value_bet_id,
    value_bet_snapshot_version)

Content hash calculation distinguishes semantic payload from explanation
fields per the approved design.  Contracts are immutable and insert-only
at the application/domain level; v1 keys and semantics are preserved.
"""

import hashlib
import json
import re
import uuid
from typing import Any, Dict, FrozenSet, NamedTuple, NewType


# ---------------------------------------------------------------------------
# Contract identities (approved)
# ---------------------------------------------------------------------------

PredictionSnapshotId = NewType("PredictionSnapshotId", str)
ModelValueBetSnapshotId = NewType("ModelValueBetSnapshotId", str)

LINEAGE_PREDICTION = "prediction_snapshot"
LINEAGE_VALUE_BET = "model_value_bet_snapshot"


class SnapshotInstanceIdentity(NamedTuple):
    """Lineage-bound, application-generated stable snapshot-instance identity."""
    lineage: str
    snapshot_id: str

    def assert_matches_lineage(self, lineage: str) -> None:
        if self.lineage != lineage:
            raise ValueError("snapshot instance identity lineage mismatch")


class PredictionSnapshotIdentity(NamedTuple):
    snapshot_id: str
    snapshot_version: int

    def instance_identity(self) -> SnapshotInstanceIdentity:
        return SnapshotInstanceIdentity(LINEAGE_PREDICTION, self.snapshot_id)


class ModelValueBetSnapshotIdentity(NamedTuple):
    value_bet_id: str
    value_bet_snapshot_version: int

    def instance_identity(self) -> SnapshotInstanceIdentity:
        return SnapshotInstanceIdentity(LINEAGE_VALUE_BET, self.value_bet_id)


def generate_prediction_snapshot_id() -> PredictionSnapshotId:
    return PredictionSnapshotId(f"pred-{uuid.uuid4().hex}")


def generate_value_bet_snapshot_id() -> ModelValueBetSnapshotId:
    return ModelValueBetSnapshotId(f"vb-{uuid.uuid4().hex}")


# ---------------------------------------------------------------------------
# A5-D5: caller-generated stable snapshot-instance identifiers.
#
# These are DETERMINISTIC builders. Unlike generate_prediction_snapshot_id()
# (random uuid4), a given (fixture_event_id, prediction_timestamp_utc) pair
# always yields the same snapshot_id. That determinism is what lets the
# allocator classify a genuine duplicate / retry of the same logical
# operation as "identical" (no new version, no new domain row) instead of
# silently minting a new version. A5-D5 requirement: pipeline-generated
# snapshot identities are stable and unforgeable with respect to the
# (event + model-timestamp) logical-operation key.
# ---------------------------------------------------------------------------


def build_prediction_snapshot_id(fixture_event_id: str, prediction_timestamp_utc: str) -> PredictionSnapshotId:
    """Deterministic A5-D5 stable prediction snapshot identity.

    A retry / duplicate of the same logical operation (same fixture event,
    same model timestamp) maps to the SAME snapshot_id, so the allocator
    treats it as an exact duplicate ("identical") rather than a new version.
    Format: pred-det-{compact-timestamp}

    ``prediction_timestamp_utc`` is the RFC 3339 model/prediction timestamp.
    ``fixture_event_id`` anchors identity to the stable external fixture id
    so the same model-timestamp across different fixtures never collides.
    """
    if not fixture_event_id or not str(fixture_event_id).strip():
        raise ValueError("fixture_event_id is required for a stable snapshot identity")
    if not prediction_timestamp_utc or not str(prediction_timestamp_utc).strip():
        raise ValueError("prediction_timestamp_utc is required for a stable snapshot identity")

    compact_ts = re.sub(r"[^0-9A-Za-z]", "", str(prediction_timestamp_utc))
    compact_event = re.sub(r"[^0-9A-Za-z_-]", "_", str(fixture_event_id).strip())
    return PredictionSnapshotId(f"pred-det-{compact_event}-{compact_ts}")


def build_value_bet_snapshot_id(prediction_snapshot_id: str, best_bet_id: int | None) -> ModelValueBetSnapshotId:
    """Deterministic A5-D5 stable value-bet snapshot identity.

    Derived from the PARENT prediction snapshot_id (itself deterministic)
    plus the stable best_bet_id, so a value bet for the same prediction +
    best bet always maps to the same value_bet_id. Format:
    vb-{parent-snapshot-id}-bb{best_bet_id}.
    """
    if not prediction_snapshot_id or not str(prediction_snapshot_id).strip():
        raise ValueError("prediction_snapshot_id is required for a stable value-bet identity")
    if best_bet_id is None:
        raise ValueError("best_bet_id is required for a stable value-bet identity")
    return ModelValueBetSnapshotId(f"vb-{prediction_snapshot_id}-bb{best_bet_id}")


def validate_snapshot_instance_identity(lineage: str, snapshot_id: str) -> str | None:
    if lineage not in (LINEAGE_PREDICTION, LINEAGE_VALUE_BET):
        return "invalid_identity"
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        return "invalid_snapshot_id" if lineage == LINEAGE_PREDICTION else "invalid_value_bet_id"
    expected_prefix = "pred-" if lineage == LINEAGE_PREDICTION else "vb-"
    if isinstance(snapshot_id, str) and (
        snapshot_id.startswith("pred-") or snapshot_id.startswith("vb-")
    ) and not snapshot_id.startswith(expected_prefix):
        return "snapshot_identity_lineage_mismatch"
    return None


def snapshot_instance_identity_for_lineage(lineage: str, snapshot_id: str) -> SnapshotInstanceIdentity:
    failure = validate_snapshot_instance_identity(lineage, snapshot_id)
    if failure is not None:
        raise ValueError(failure)
    return SnapshotInstanceIdentity(lineage=lineage, snapshot_id=snapshot_id)


# ---------------------------------------------------------------------------
# contract_version is shared across both contracts – bump only on structural
# schema changes, not payload changes.
# ---------------------------------------------------------------------------

CONTRACT_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# Deterministic content_hash computation
#
# The hash covers the "semantic payload" – the core data that defines the
# prediction or value-bet – and deliberately excludes "explanation fields"
# (derived/metadata that describes but does not define the payload).
#
# Per the approved design:
#   - Prediction: hashes home_team, away_team, home_prob, draw_prob,
#     away_prob, home_xg, away_xg, best_bet_market, best_bet_selection,
#     best_bet_odds, best_bet_ev.  kelly_percentage, over_2_5_prob,
#     btts_prob, confidence, correct_scores are explanation fields.
#   - Model value-bet: hashes home_team, away_team, market, selection,
#     odds, our_probability, ev, status.  kelly_percentage,
#     match_timestamp, opening_odds, line_movement are explanation fields.
# ---------------------------------------------------------------------------

_SEMANTIC_FIELDS_PREDICTION = frozenset({
    "home_team",
    "away_team",
    "home_prob",
    "draw_prob",
    "away_prob",
    "home_xg",
    "away_xg",
    "best_bet_market",
    "best_bet_selection",
    "best_bet_odds",
    "best_bet_ev",
})

_SemanticFieldsValueBet = frozenset({
    "home_team",
    "away_team",
    "market",
    "selection",
    "odds",
    "our_probability",
    "ev",
    "status",
})


def _canonical_json(value: Any) -> str:
    """Produce a deterministic JSON representation for hashing."""
    if isinstance(value, float):
        # Fixed precision so that floating-point representation does not
        # vary across runs / platforms.
        return f"{value:.10g}"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (str, int)):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, default=_canonical_json)
    if isinstance(value, (list, tuple)):
        return json.dumps([_canonical_json(v) for v in value], sort_keys=True)
    return str(value)


def compute_prediction_content_hash(prediction: Dict[str, Any]) -> str:
    """Compute the content_hash for a prediction snapshot.

    Only semantic payload fields are included; explanation fields are
    deliberately excluded so that derived quantities (e.g. kelly_stake,
    confidence summaries) do not affect fingerprint stability.
    """
    payload = {k: prediction[k] for k in _SEMANTIC_FIELDS_PREDICTION if k in prediction}
    canonical = _canonical_json(payload)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_model_value_bet_content_hash(value_bet: Dict[str, Any]) -> str:
    """Compute the content_hash for a model value-bet snapshot.

    Only semantic payload fields are included; explanation fields are
    deliberately excluded so that market-metadata and derived stakes do
    not affect fingerprint stability.
    """
    payload = {k: value_bet[k] for k in _SemanticFieldsValueBet if k in value_bet}
    canonical = _canonical_json(payload)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Snapshot record constructors (immutable / insert-only at application level)
# ---------------------------------------------------------------------------


class PredictionSnapshot(NamedTuple):
    """Immutable snapshot of a prediction.

    Identity: (snapshot_id, snapshot_version)
    Insert-only at the application/domain level.
    """

    snapshot_id: str
    snapshot_version: int
    prediction_id: str
    content_hash: str
    contract_version: str = CONTRACT_VERSION
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "snapshot_version": self.snapshot_version,
            "prediction_id": self.prediction_id,
            "content_hash": self.content_hash,
            "contract_version": self.contract_version,
            "created_at": self.created_at,
        }


class ModelValueBetSnapshot(NamedTuple):
    """Immutable snapshot of a model value-bet.

    Identity: (value_bet_id, value_bet_snapshot_version)
    Insert-only at the application/domain level.
    """

    value_bet_id: str
    value_bet_snapshot_version: int
    prediction_id: str
    content_hash: str
    contract_version: str = CONTRACT_VERSION
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value_bet_id": self.value_bet_id,
            "value_bet_snapshot_version": self.value_bet_snapshot_version,
            "prediction_id": self.prediction_id,
            "content_hash": self.content_hash,
            "contract_version": self.contract_version,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# Contract verification helpers
# ---------------------------------------------------------------------------

def verify_prediction_snapshot(
    snapshot: PredictionSnapshot,
    prediction: Dict[str, Any],
) -> bool:
    """Verify that a prediction snapshot's content_hash matches the
    current prediction payload (semantic fields only)."""
    expected = compute_prediction_content_hash(prediction)
    return snapshot.content_hash == expected


def verify_model_value_bet_snapshot(
    snapshot: ModelValueBetSnapshot,
    value_bet: Dict[str, Any],
) -> bool:
    """Verify that a model value-bet snapshot's content_hash matches the
    current value-bet payload (semantic fields only)."""
    expected = compute_model_value_bet_content_hash(value_bet)
    return snapshot.content_hash == expected


# ---------------------------------------------------------------------------
# Exports
# -------------------------------------------------------------------------__

__all__ = [
    "LINEAGE_PREDICTION",
    "LINEAGE_VALUE_BET",
    "PredictionSnapshotId",
    "ModelValueBetSnapshotId",
    "SnapshotInstanceIdentity",
    "PredictionSnapshotIdentity",
    "ModelValueBetSnapshotIdentity",
    "generate_prediction_snapshot_id",
    "generate_value_bet_snapshot_id",
    "validate_snapshot_instance_identity",
    "snapshot_instance_identity_for_lineage",
    "CONTRACT_VERSION",
    "PredictionSnapshot",
    "ModelValueBetSnapshot",
    "compute_prediction_content_hash",
    "compute_model_value_bet_content_hash",
    "verify_prediction_snapshot",
    "verify_model_value_bet_snapshot",
]