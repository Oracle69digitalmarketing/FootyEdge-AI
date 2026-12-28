from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

import math

from ledger import LedgerDB, DuplicateError


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MIN_PROBABILITY = 0.0
_MAX_PROBABILITY = 1.0
_MIN_ODDS = 1.0
_MAX_ODDS = 1000.0
_FRESHNESS_SECONDS = 86400  # 24 hours


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _validate_probability(value: Any, field: str) -> float:
    """Validate model_probability: finite, strictly in (0, 1)."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: must be numeric, not bool")
    if not isinstance(value, (int, float)):
        raise ValueError(f"{field}: must be numeric, got {type(value).__name__}")
    if not math.isfinite(value):
        raise ValueError(f"{field}: must be finite, got {value!r}")
    if not (_MIN_PROBABILITY < value < _MAX_PROBABILITY):
        raise ValueError(f"{field}: must be strictly between 0 and 1, got {value!r}")
    return float(value)


def _validate_odds(value: Any, field: str) -> float:
    """Validate decimal_odds: finite, > 1.0."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: odds must be a number, not bool")
    if not isinstance(value, (int, float)):
        raise ValueError(f"{field}: must be numeric, got {type(value).__name__}")
    if not math.isfinite(value):
        raise ValueError(f"{field}: must be finite, got {value!r}")
    if value <= _MIN_ODDS:
        raise ValueError(f"{field}: must be greater than 1.0, got {value!r}")
    if value > _MAX_ODDS:
        raise ValueError(f"{field}: odds exceed maximum allowed ({_MAX_ODDS}), got {value!r}")
    return float(value)


def _validate_timestamp(value: Any, field: str) -> str:
    """Validate that a value is a parsable ISO timestamp with UTC timezone."""
    if not isinstance(value, str):
        raise ValueError(f"{field}: must be a string, got {type(value).__name__}")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError(f"{field}: timestamp must include UTC timezone")
        return value
    except (ValueError, TypeError) as e:
        raise ValueError(f"{field}: invalid ISO timestamp, got {value!r}") from e


def _validate_freshness(odds_ts: str, max_age_seconds: int = _FRESHNESS_SECONDS) -> None:
    """Reject odds older than max_age_seconds."""
    odds_dt = datetime.fromisoformat(odds_ts.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    age = (now - odds_dt).total_seconds()
    if age > max_age_seconds:
        raise ValueError(f"odds retrieval timestamp is {age:.0f}s old (max {max_age_seconds}s)")


def _validate_stake(stake: Any, field: str, bankroll_cents: Optional[int] = None) -> int:
    """Validate non-negative stake; optionally check against bankroll."""
    if not isinstance(stake, int):
        raise ValueError(f"{field}: stake must be an integer (cents), got {type(stake).__name__}")
    if stake < 0:
        raise ValueError(f"{field}: stake must be non-negative, got {stake!r}")
    if bankroll_cents is not None and stake > bankroll_cents:
        raise ValueError(f"{field}: stake ({stake}c) exceeds available bankroll ({bankroll_cents}c)")


# ---------------------------------------------------------------------------
# Adapter class
# ---------------------------------------------------------------------------

class RecommendationAdapter:
    """Minimal offline adapter for recording FootyEdge AI recommendations.

    Uses the existing LedgerDB.record_recommendation() API. No network calls,
    no API-Football, no The-Odds-API, no Supabase, no predictions pipeline.

    Ledger recording NEVER allocates a prediction version. When a caller has an
    accepted snapshot reference, pass it to record_with_accepted_snapshot();
    this adapter validates the reference but does not allocate versions.
    """

    def __init__(self, ledger: LedgerDB, bankroll_cents: Optional[int] = None):
        self._ledger = ledger
        self._bankroll_cents = bankroll_cents or ledger.bankroll_cents

    def record(
        self,
        *,
        fixture_event_id: str,
        competition: str,
        home_team_id: str,
        away_team_id: str,
        kickoff_utc: str,
        prediction_timestamp_utc: str,
        odds_retrieval_timestamp_utc: str,
        market: str,
        selection: str,
        model_probability: float,
        decimal_odds: float,
        bookmaker_source: Optional[str] = None,
        model_version: str = "unknown",
        observation_window: str = "unknown",
        proposed_stake_cents: int = 0,
        bankroll_reference: Optional[str] = None,
    ) -> str:
        """Record a single validated recommendation.

        Returns the ledger_id on success. Raises ValueError or DuplicateError
        if validation or duplicate checks fail.
        """
        # Validate fixture/event identity
        if not fixture_event_id or not isinstance(fixture_event_id, str):
            raise ValueError("fixture_event_id: must be a non-empty string")

        # Validate team identifiers
        if not home_team_id or not isinstance(home_team_id, str):
            raise ValueError("home_team_id: must be a non-empty string")
        if not away_team_id or not isinstance(away_team_id, str):
            raise ValueError("away_team_id: must be a non-empty string")
        if home_team_id == away_team_id:
            raise ValueError("home_team_id and away_team_id must differ")

        # Validate market and selection
        if not market or not isinstance(market, str):
            raise ValueError("market: must be a non-empty string")
        if not selection or not isinstance(selection, str):
            raise ValueError("selection: must be a non-empty string")

        # Validate model probability
        prob = _validate_probability(model_probability, "model_probability")

        # Validate decimal odds
        odds = _validate_odds(decimal_odds, "decimal_odds")

        # Validate timestamps
        kickoff = _validate_timestamp(kickoff_utc, "kickoff_utc")
        prediction = _validate_timestamp(prediction_timestamp_utc, "prediction_timestamp_utc")
        retrieval = _validate_timestamp(odds_retrieval_timestamp_utc, "odds_retrieval_timestamp_utc")

        # Validate odds freshness
        _validate_freshness(retrieval, _FRESHNESS_SECONDS)

        # Validate model version and observation window
        if not model_version or not isinstance(model_version, str):
            raise ValueError("model_version: must be a non-empty string")
        if not observation_window or not isinstance(observation_window, str):
            raise ValueError("observation_window: must be a non-empty string")

        # Validate stake
        _validate_stake(proposed_stake_cents, "proposed_stake_cents", self._bankroll_cents)

        # Record via existing LedgerDB API
        try:
            ledger_id = self._ledger.record_recommendation(
                fixture_event_id=fixture_event_id,
                competition=competition,
                home_team_id=home_team_id,
                away_team_id=away_team_id,
                kickoff_utc=kickoff,
                prediction_timestamp_utc=prediction,
                odds_retrieval_timestamp_utc=retrieval,
                market=market,
                selection=selection,
                model_probability=prob,
                decimal_odds=odds,
                bookmaker_source=bookmaker_source,
                model_version=model_version,
                observation_window=observation_window,
                proposed_stake_cents=proposed_stake_cents,
                bankroll_reference=bankroll_reference,
            )
        except DuplicateError as e:
            raise ValueError(f"Duplicate recommendation: {e}") from e

        return ledger_id

    def record_minimal(
        self,
        fixture_event_id: str,
        market: str,
        selection: str,
        model_probability: float,
        decimal_odds: float,
        kickoff_utc: str,
        prediction_timestamp_utc: str,
        proposed_stake_cents: int = 0,
    ) -> str:
        """Record with only the essential fields; others use defaults."""
        return self.record(
            fixture_event_id=fixture_event_id,
            competition=None,
            home_team_id=None,
            away_team_id=None,
            kickoff_utc=kickoff_utc,
            prediction_timestamp_utc=prediction_timestamp_utc,
            odds_retrieval_timestamp_utc=kickoff_utc,
            market=market,
            selection=selection,
            model_probability=model_probability,
            decimal_odds=decimal_odds,
            proposed_stake_cents=proposed_stake_cents,
        )

    def record_with_accepted_snapshot(
        self,
        *,
        accepted_snapshot_ref: Any,
        fixture_event_id: str,
        market: str,
        selection: str,
        model_probability: float,
        decimal_odds: float,
        kickoff_utc: str,
        prediction_timestamp_utc: str,
        proposed_stake_cents: int = 0,
        competition: str = None,
        home_team_id: str = None,
        away_team_id: str = None,
        bookmaker_source: Optional[str] = None,
        observation_window: str = "unknown",
        bankroll_reference: Optional[str] = None,
    ) -> str:
        """Record a recommendation tied to an accepted snapshot ref.

        Validates ref and never allocates versions. Preserves D5 separation:
        this is a ledger recommendation record, not a D5 event identity/fingerprint.
        """
        from allocator_service import ensure_ledger_reference

        ref = ensure_ledger_reference(accepted_snapshot_ref)
        model_version = f"{ref.lineage}:v{ref.version}:{ref.content_hash[:12]}"
        return self.record(
            fixture_event_id=fixture_event_id,
            competition=competition,
            home_team_id=home_team_id,
            away_team_id=away_team_id,
            kickoff_utc=kickoff_utc,
            prediction_timestamp_utc=prediction_timestamp_utc,
            odds_retrieval_timestamp_utc=kickoff_utc,
            market=market,
            selection=selection,
            model_probability=model_probability,
            decimal_odds=decimal_odds,
            bookmaker_source=bookmaker_source,
            model_version=model_version,
            observation_window=observation_window,
            proposed_stake_cents=proposed_stake_cents,
            bankroll_reference=bankroll_reference,
        )


# ---------------------------------------------------------------------------
# Module-level convenience
# ---------------------------------------------------------------------------

def record_recommendation(
    ledger: LedgerDB,
    *,
    fixture_event_id: str,
    competition: str,
    home_team_id: str,
    away_team_id: str,
    kickoff_utc: str,
    prediction_timestamp_utc: str,
    odds_retrieval_timestamp_utc: str,
    market: str,
    selection: str,
    model_probability: float,
    decimal_odds: float,
    bookmaker_source: Optional[str] = None,
    model_version: str = "unknown",
    observation_window: str = "unknown",
    proposed_stake_cents: int = 0,
    bankroll_reference: Optional[str] = None,
    bankroll_cents: Optional[int] = None,
) -> str:
    """Top-level convenience function."""
    adapter = RecommendationAdapter(ledger, bankroll_cents=bankroll_cents)
    return adapter.record(
        fixture_event_id=fixture_event_id,
        competition=competition,
        home_team_id=home_team_id,
        away_team_id=away_team_id,
        kickoff_utc=kickoff_utc,
        prediction_timestamp_utc=prediction_timestamp_utc,
        odds_retrieval_timestamp_utc=odds_retrieval_timestamp_utc,
        market=market,
        selection=selection,
        model_probability=model_probability,
        decimal_odds=decimal_odds,
        bookmaker_source=bookmaker_source,
        model_version=model_version,
        observation_window=observation_window,
        proposed_stake_cents=proposed_stake_cents,
        bankroll_reference=bankroll_reference,
    )
