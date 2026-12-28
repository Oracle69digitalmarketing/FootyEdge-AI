"""Phase 17L D5 — Event Identity and Idempotency Guard (application/domain only).

Implements Variant B decisions:
  - Surrogate event identity using "event_identity_id".
  - Composite natural-key identity using "(domain, event_key)".
  - Versioned fingerprint incorporating "contract_version".
  - Separation of explanation fields from fingerprinted semantic payload.
  - Immutable event identity and append-only application/domain records.
  - Atomic duplicate/conflict classification through an application/domain
    "idempotency_guard" abstraction.

No database access, no SQL, no migrations, no RLS, no Supabase persistence.
"""

import hashlib
import json
from typing import Any, Dict, NamedTuple, Optional

from snapshots import CONTRACT_VERSION  # reuse D4.2 contract version


# ---------------------------------------------------------------------------
# Identity regimes (Variant B approved)
# ---------------------------------------------------------------------------

class SurrogateEventIdentity(NamedTuple):
    """Identity via a system-generated surrogate key."""
    event_identity_id: str


class CompositeEventIdentity(NamedTuple):
    """Identity via natural key (domain, event_key)."""
    domain: str
    event_key: str


# ---------------------------------------------------------------------------
# Fingerprint computation
#
# The content fingerprint covers only the "semantic payload" – core data that
# defines the event.  "Explanation fields" (derived/metadata) are deliberately
# excluded so that redeliveries or derived updates do not change the fingerprint.
#
# Per the approved design (mirroring snapshots.py semantics):
#   - Semantic payload fields are fingerprinted.
#   - Explanation fields (kelly_percentage, confidence, etc. for events) are
#     excluded.
#   - The fingerprint is SHA-256 hex of canonical JSON, consistent with the
#     provider_event_id = SHA-256 hex pattern from the webhook migrations.
# ---------------------------------------------------------------------------

_SemanticEventFields = frozenset({
    "event_type",
    "domain",
    "event_key",
    "home_team",
    "away_team",
    "match_id",
    "prediction_id",
    "value_bet_id",
    "odds",
    "our_probability",
    "ev",
    "status",
})


def _canonical_json(value: Any) -> str:
    """Deterministic JSON for fingerprinting (mirrors snapshots.py)."""
    if isinstance(value, float):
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


def compute_event_content_fingerprint(event: Dict[str, Any]) -> str:
    """Compute the versioned content fingerprint for an event.

    Only semantic payload fields are included; explanation fields are
    deliberately excluded.  The fingerprint incorporates the event's own
    contract_version field (if present) to guard against schema drift.
    Falls back to CONTRACT_VERSION ("1.0.0") when the field is absent.
    """
    # Use event's own contract_version if present, else default.
    ev_contract = event.get("contract_version", CONTRACT_VERSION)

    payload = {k: event[k] for k in _SemanticEventFields if k in event}
    payload["contract_version"] = ev_contract
    canonical = _canonical_json(payload)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# -------------------------------------------------------------------------# Event record constructors (immutable / append-only at application level)
# ---------------------------------------------------------------------------


class EventRecord(NamedTuple):
    """Immutable append-only event record.

    Identity is either surrogate (event_identity_id) or composite
    ((domain, event_key)).  Insert-only at the application/domain level;
    fields cannot be modified after creation.
    """

    event_identity_id: Optional[str]
    domain: Optional[str]
    event_key: Optional[str]
    content_hash: str
    contract_version: str = CONTRACT_VERSION
    payload: Dict[str, Any] = {}
    created_at: str = ""

    def identity(self) -> Any:
        """Return the applicable identity object (Surrogate or Composite)."""
        if self.event_identity_id is not None:
            return SurrogateEventIdentity(self.event_identity_id)
        if self.domain is not None and self.event_key is not None:
            return CompositeEventIdentity(self.domain, self.event_key)
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_identity_id": self.event_identity_id,
            "domain": self.domain,
            "event_key": self.event_key,
            "content_hash": self.content_hash,
            "contract_version": self.contract_version,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# Idempotency guard — conflict classification
# ---------------------------------------------------------------------------


class GuardResult(NamedTuple):
    """Result from idempotency_guard.evaluate()."""

    accepted: bool
    reason: str  # one of: "first", "duplicate", "conflicting", "invalid", "reject"
    existing: Optional[EventRecord] = None


def idempotency_guard(
    candidate: EventRecord,
    existing: Optional[EventRecord],
) -> GuardResult:
    """Classify duplicate / conflict for an incoming event record.

    Rules (Variant B):
      - First accepted event -> accepted, reason="first"
      - Identical surrogate/composite identity + identical fingerprint ->
        duplicate, reason="duplicate" (no-op)
      - Same natural identity (domain, event_key) + DIFFERENT fingerprint ->
        fail closed, reason="conflicting"
      - Invalid or incomplete identity (both surrogate and composite null) ->
        reason="invalid"
      - Conflicting payload should never overwrite historical evidence.
    """
    if existing is None:
        return GuardResult(accepted=True, reason="first")

    # Check identity compatibility
    cand_id = candidate.identity()
    exist_id = existing.identity()

    # Both None -> invalid identity
    if cand_id is None and exist_id is None:
        return GuardResult(accepted=False, reason="invalid")

    # Surrogate identity handling
    if isinstance(cand_id, SurrogateEventIdentity) and isinstance(
        exist_id, SurrogateEventIdentity
    ):
        if cand_id.event_identity_id == exist_id.event_identity_id:
            # Identical surrogate ID + same fingerprint -> duplicate
            if candidate.content_hash == existing.content_hash:
                return GuardResult(
                    accepted=True, reason="duplicate"
                )
            # Same surrogate ID but different fingerprint -> conflicting
            return GuardResult(
                accepted=False, reason="conflicting"
            )

    # Composite identity handling (domain, event_key)
    if (
        isinstance(cand_id, CompositeEventIdentity)
        and isinstance(exist_id, CompositeEventIdentity)
    ):
        if cand_id.domain == exist_id.domain and cand_id.event_key == exist_id.event_key:
            # Same natural identity + same fingerprint -> duplicate
            if candidate.content_hash == existing.content_hash:
                return GuardResult(accepted=True, reason="duplicate")
            # Same natural identity but different fingerprint -> conflicting
            return GuardResult(accepted=False, reason="conflicting")

    # Fallback: identity mismatch or mixed types -> reject
    return GuardResult(accepted=False, reason="reject")


# ---------------------------------------------------------------------------
# Compatibility with D4.2 snapshot contracts
# ---------------------------------------------------------------------------


def snapshot_to_event_record(
    snapshot_id: str,
    prediction_id: str,
    content: Dict[str, Any],
) -> EventRecord:
    """Convert a D4.2 snapshot into an EventRecord (append-only domain)."""
    return EventRecord(
        event_identity_id=f"snap:{snapshot_id}",
        domain="prediction_snapshot",
        event_key=prediction_id,
        content_hash=compute_event_content_fingerprint(content),
        payload=content,
        created_at=content.get("created_at", ""),
    )


def value_bet_to_event_record(
    value_bet_id: str,
    prediction_id: str,
    content: Dict[str, Any],
) -> EventRecord:
    """Convert a D4.2 model value-bet snapshot into an EventRecord."""
    return EventRecord(
        event_identity_id=f"vb:snap:{value_bet_id}",
        domain="model_value_bet_snapshot",
        event_key=prediction_id,
        content_hash=compute_event_content_fingerprint(content),
        payload=content,
        created_at=content.get("created_at", ""),
    )


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

__all__ = [
    "SurrogateEventIdentity",
    "CompositeEventIdentity",
    "EventRecord",
    "GuardResult",
    "idempotency_guard",
    "compute_event_content_fingerprint",
    "snapshot_to_event_record",
    "value_bet_to_event_record",
    "CONTRACT_VERSION",
]