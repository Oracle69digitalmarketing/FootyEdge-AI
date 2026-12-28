"""A5-T3 provider-trust classifier: evidence-grounded, fail-closed.

Unit tests for provider_trust.classify_provider_trust(). The classifier
never manufactures verification: 'verified' requires EVERY checkable
piece of evidence to be present and passing; any missing, non-finite,
or failing evidence yields 'unverified' (which the allocator gate
fails closed on before any allocation - Verification Matrix #10).

Pure stdlib: no third-party imports, no network, no DB.
"""
import copy
import math

import pytest

from provider_trust import PROVIDER_UNVERIFIED, PROVIDER_VERIFIED, classify_provider_trust

MATCH_ID = "42"


def _payload(**overrides):
    p = {
        "timestamp": "2025-01-01T15:00:00Z",
        "home_team": "Alpha United",
        "away_team": "Beta City",
        "home_prob": 0.5,
        "draw_prob": 0.25,
        "away_prob": 0.25,
        "home_xg": 1.5,
        "away_xg": 1.1,
        "best_bet_market": "3-Way Result",
        "best_bet_selection": "Home Win",
        "best_bet_odds": 1.9,
        "best_bet_ev": 0.05,
        "confidence": 0.5,
        "kelly_percentage": 0.04,
        "over_2_5_prob": 0.6,
        "btts_prob": 0.55,
    }
    for key, value in overrides.items():
        p[key] = value
    return p


def test_well_formed_payload_is_verified():
    outcome, failed = classify_provider_trust(MATCH_ID, _payload())
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


def test_exact_pipeline_payload_shape_is_verified():
    # Field-for-field the payload run_pipeline() builds (same key set),
    # proving the real pipeline shape passes unmodified.
    p = copy.deepcopy(_payload())
    assert set(p) == {
        "timestamp", "home_team", "away_team", "home_prob", "draw_prob",
        "away_prob", "home_xg", "away_xg", "best_bet_market",
        "best_bet_selection", "best_bet_odds", "best_bet_ev", "confidence",
        "kelly_percentage", "over_2_5_prob", "btts_prob",
    }
    outcome, failed = classify_provider_trust(MATCH_ID, p)
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


@pytest.mark.parametrize("fixture_id", [None, "", "   ", 42, ["42"]])
def test_fixture_event_id_evidence_must_be_nonblank_string(fixture_id):
    outcome, failed = classify_provider_trust(fixture_id, _payload())
    assert outcome == PROVIDER_UNVERIFIED
    assert failed == ["fixture_event_id"]


@pytest.mark.parametrize(
    "ts",
    [None, 20250101, "2025-01-01T15:00:00", "2025-01-01T15:00:00+00:00", "not-a-date", "2025-01-01T15:00:00Zzz"],
)
def test_timestamp_must_be_parseable_utc_z(ts):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(timestamp=ts))
    assert outcome == PROVIDER_UNVERIFIED
    assert "timestamp" in failed


@pytest.mark.parametrize("key, value", [("best_bet_market", ""), ("best_bet_market", None), ("best_bet_selection", "  "), ("best_bet_selection", 0)])
def test_market_selection_must_be_nonblank_strings(key, value):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(**{key: value}))
    assert outcome == PROVIDER_UNVERIFIED
    assert key in failed


@pytest.mark.parametrize("key", ["home_prob", "draw_prob", "away_prob"])
@pytest.mark.parametrize("value", [None, "0.5", -0.1, 1.2, math.nan, math.inf, True])
def test_three_way_probs_must_be_finite_unit_interval(key, value):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(**{key: value}))
    assert outcome == PROVIDER_UNVERIFIED
    assert "three_way_probs" in failed


def test_three_way_prob_sum_must_close_to_one():
    # Each prob individually in [0,1], but the sum does not close on 1.
    outcome, failed = classify_provider_trust(
        MATCH_ID, _payload(home_prob=0.6, draw_prob=0.25, away_prob=0.25)
    )
    assert outcome == PROVIDER_UNVERIFIED
    assert failed == ["three_way_prob_sum"]


def test_three_way_sum_tolerance_is_respected_not_duplicated():
    # A floating-point-closed sum (like the Poisson grid produces) must
    # not report BOTH the interval and the sum checks.
    outcome, failed = classify_provider_trust(
        MATCH_ID, _payload(home_prob=0.10000000000000002, draw_prob=0.2, away_prob=0.7)
    )
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


@pytest.mark.parametrize("key", ["over_2_5_prob", "btts_prob"])
@pytest.mark.parametrize("value", [None, 1.0000001, math.nan])
def test_ancillary_probs_must_be_finite_unit_interval(key, value):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(**{key: value}))
    assert outcome == PROVIDER_UNVERIFIED
    assert key in failed


@pytest.mark.parametrize("key", ["home_xg", "away_xg"])
@pytest.mark.parametrize("value", [None, -0.001, math.nan, math.inf])
def test_xg_must_be_finite_nonnegative(key, value):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(**{key: value}))
    assert outcome == PROVIDER_UNVERIFIED
    assert key in failed


def test_xg_zero_is_admissible():
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(home_xg=0.0, away_xg=0.0))
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


@pytest.mark.parametrize("odds", [None, "1.9", 1.0, 0.999, math.nan, math.inf, True])
def test_odds_must_be_finite_decimal_above_one(odds):
    # 1.0 is the exact floor: a decimal price at or below 1.0 pays no
    # margin and is corrupt feed data by definition.
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(best_bet_odds=odds))
    assert outcome == PROVIDER_UNVERIFIED
    assert "best_bet_odds" in failed


def test_odds_above_floor_is_admissible():
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(best_bet_odds=1.01))
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


@pytest.mark.parametrize("ev", [None, math.nan, math.inf])
def test_ev_must_be_finite_may_be_negative(ev):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(best_bet_ev=ev))
    assert outcome == PROVIDER_UNVERIFIED
    assert "best_bet_ev" in failed


def test_negative_ev_is_admissible():
    # A negative edge is legitimate evidence (the model sees no value);
    # it only gates the dependent value-bet branch.
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(best_bet_ev=-0.15))
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


@pytest.mark.parametrize("kelly", [None, "0.04", -0.001, math.nan, True])
def test_kelly_must_be_finite_nonnegative(kelly):
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(kelly_percentage=kelly))
    assert outcome == PROVIDER_UNVERIFIED
    assert "kelly_percentage" in failed


def test_kelly_zero_is_admissible():
    outcome, failed = classify_provider_trust(MATCH_ID, _payload(kelly_percentage=0.0))
    assert outcome == PROVIDER_VERIFIED
    assert failed == []


def test_multiple_failures_are_all_reported_in_stable_order():
    outcome, failed = classify_provider_trust(
        "", _payload(timestamp="nope", best_bet_ev=math.nan, best_bet_odds=1.0)
    )
    assert outcome == PROVIDER_UNVERIFIED
    assert failed == ["fixture_event_id", "timestamp", "best_bet_odds", "best_bet_ev"]


@pytest.mark.parametrize("payload", [None, [], "payload", 42])
def test_non_dict_payload_never_raises_and_is_unverified(payload):
    outcome, failed = classify_provider_trust(MATCH_ID, payload)
    assert outcome == PROVIDER_UNVERIFIED
    # Every payload-derived check reports its key; the well-formed
    # fixture id does not.
    assert "fixture_event_id" not in failed
    # timestamp, best_bet_market, best_bet_selection, three_way_probs,
    # over_2_5_prob, btts_prob, home_xg, away_xg, best_bet_odds,
    # best_bet_ev, kelly_percentage -> 11 payload-derived failures.
    assert len(failed) == 11