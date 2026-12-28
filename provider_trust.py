"""A5-T3 provider-trust classification for the prediction pipeline.

The pipeline classifies the trust state of its own result evidence
BEFORE the A5-D7 write path. It never manufactures a verification
signal: ``PROVIDER_VERIFIED`` is returned only when every checkable
piece of evidence is present and passes. Any missing, non-finite, or
failing evidence yields ``PROVIDER_UNVERIFIED``, which the allocator
gate (``allocator_service.allocate_snapshot``, Verification Matrix #10)
fails closed on BEFORE any allocator call - no counter advance, no
snapshot row, no domain row, no dependent value-bet allocation.

``PROVIDER_CONFLICTING`` is NOT produced here: a conflict is a state
relation between this result and a previously ACCEPTED snapshot of the
same identity, observable only against persisted allocator state under
the allocator's own lock (Verification Matrix #11). It remains handled
by the allocator itself.

Evidence checks (ALL must hold for ``verified``; check order is stable):

  1. ``fixture_event_id`` - non-blank string; the fixture identity
     round-tripped from the matches table;
  2. ``timestamp`` - parseable UTC ISO-8601 ending in ``Z``;
  3. ``best_bet_market`` / ``best_bet_selection`` - non-blank strings
     (a selection was actually chosen from the market feed);
  4. ``home_prob`` / ``draw_prob`` / ``away_prob`` - each finite in
     ``[0, 1]`` and summing to 1 within ``1e-9`` (Poisson-grid domain
     contract);
  5. ``over_2_5_prob`` / ``btts_prob`` - each finite in ``[0, 1]``;
  6. ``home_xg`` / ``away_xg`` - finite and ``>= 0``;
  7. ``best_bet_odds`` - finite decimal odds ``> 1.0`` (no real book
     offers ``<= 1.0``; anything at or below the floor is corrupt feed
     data);
  8. ``best_bet_ev`` - finite (may be negative);
  9. ``kelly_percentage`` - finite and ``>= 0``.

The classifier never raises on malformed evidence: absent evidence IS
unverified evidence.
"""
from __future__ import annotations

import math
from datetime import datetime

PROVIDER_VERIFIED = "verified"
PROVIDER_UNVERIFIED = "unverified"

_THREE_WAY_SUM_TOLERANCE = 1.0e-9


def _finite(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _unit_interval(value) -> bool:
    return _finite(value) and 0.0 <= float(value) <= 1.0


def _utc_timestamp(value) -> bool:
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    return True


def _nonblank_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def classify_provider_trust(fixture_event_id, prediction_payload):
    """Classify the pipeline's own result evidence (see module docstring).

    Returns ``(outcome, failed_checks)``: ``outcome`` is
    ``PROVIDER_VERIFIED`` only when ``failed_checks`` is empty;
    otherwise ``PROVIDER_UNVERIFIED`` with each failed/missing evidence
    key in the stable check order. Malformed payloads never raise.
    """
    failed = []
    payload = prediction_payload if isinstance(prediction_payload, dict) else {}

    if not (isinstance(fixture_event_id, str) and fixture_event_id.strip()):
        failed.append("fixture_event_id")
    if not _utc_timestamp(payload.get("timestamp")):
        failed.append("timestamp")
    for key in ("best_bet_market", "best_bet_selection"):
        if not _nonblank_str(payload.get(key)):
            failed.append(key)

    probs = (payload.get("home_prob"), payload.get("draw_prob"), payload.get("away_prob"))
    if not all(_unit_interval(p) for p in probs):
        failed.append("three_way_probs")
    elif abs(float(sum(probs)) - 1.0) > _THREE_WAY_SUM_TOLERANCE:
        failed.append("three_way_prob_sum")

    for key in ("over_2_5_prob", "btts_prob"):
        if not _unit_interval(payload.get(key)):
            failed.append(key)

    for key in ("home_xg", "away_xg"):
        value = payload.get(key)
        if not _finite(value) or value < 0:
            failed.append(key)

    odds = payload.get("best_bet_odds")
    if not _finite(odds) or odds <= 1.0:
        failed.append("best_bet_odds")

    ev = payload.get("best_bet_ev")
    if not _finite(ev):
        failed.append("best_bet_ev")

    kelly = payload.get("kelly_percentage")
    if not _finite(kelly) or kelly < 0:
        failed.append("kelly_percentage")

    if failed:
        return PROVIDER_UNVERIFIED, failed
    return PROVIDER_VERIFIED, []