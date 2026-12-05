"""B1 /api/predict route-contract tests.

Review labels below come from PHASE17H_B1_OWNER_REVIEW_BRIEF.md and are not
new requirements. Route-integration cases use the real FastAPI application,
real request parsing, real authentication dependencies and the real predictor
control flow. Only external or configured-data boundaries are injected.
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import api
import entitlements
import predictor
import supabase

USER_A = "user-aaaa-0001"
USER_A_EMAIL = "user-a@example.test"
USER_B = "user-bbbb-0002"
USER_B_EMAIL = "user-b@example.test"
TOKEN_A = "verified-user-a-token"
TOKEN_B = "verified-user-b-token"
SERVICE_KEY = "test-service-key"
FIXED_NOW = datetime(2026, 1, 15, 12, 30, 0, tzinfo=timezone.utc)
SAFE_ERROR = {
    "status": "error",
    "message": "Prediction data unavailable. Please try again.",
}

SUCCESS_KEYS = {
    "home_team", "away_team", "data_status", "prediction_eligible",
    "ineligible_reasons", "home_xg", "away_xg", "home_prob", "draw_prob",
    "away_prob", "kelly_percentage", "over_2_5_prob", "btts_prob",
    "probabilities", "value_bets", "confidence", "best_bet_market",
    "best_bet_selection", "best_bet_odds", "created_at",
}

INELIGIBLE_KEYS = set(SUCCESS_KEYS)

EMPTY_CANONICAL_FIELDS = {
    "home_xg", "away_xg", "home_prob", "draw_prob", "away_prob",
    "kelly_percentage", "over_2_5_prob", "btts_prob", "confidence",
    "best_bet_market", "best_bet_selection", "best_bet_odds",
    "probabilities", "value_bets",
}

FORBIDDEN_ALIASES = {
    "odds", "ev", "expectedvalue", "edge", "stake", "suggestedstake",
    "recommendedstake", "recommendedstakepercentage", "kelly",
    "kellypercentage", "kellystake", "tier", "pick", "picks",
    "enginepicks", "selection", "bestbet", "bestbetmarket",
    "bestbetselection", "bestbetodds", "bestbete", "valuebet",
    "valuebets", "probability", "probabilities", "confidence",
    "prediction", "wager", "bookmaker",
}

FORBIDDEN_TOKENS = (
    "best bet", "engine pick", "pick", "wager", "stake", "kelly",
    "expected value", "odds", "probability", "confidence", "guaranteed",
    "sure bet", "bet now",
)

DIAGNOSTIC_KEYS = {
    "rawscores", "rawscore", "supabase", "provider", "apikey", "token",
    "secret", "traceback", "stack", "exception", "debug", "sql",
    "databaseurl", "filesystempath", "path",
}

SENSITIVE_TOKENS = (
    "traceback", "secret", "api_key", "postgres", "supabase_url",
    "/home/", "/tmp/", "c:\\",
)


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = dict(payload)

    def json(self):
        return dict(self._payload)


class _FakeRepo:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return _FakeTable(self, name)


class _FakeTable:
    def __init__(self, repo, name):
        self._repo = repo
        self._name = name
        self._rows = [dict(row) for row in repo.tables.get(name, [])]

    def select(self, *args, **kwargs):
        return self

    def eq(self, column, value):
        self._rows = [row for row in self._rows if row.get(column) == value]
        return self

    def limit(self, count, *args, **kwargs):
        self._rows = self._rows[:count]
        return self

    def execute(self):
        rows = [dict(row) for row in self._rows]
        return SimpleNamespace(data=rows, count=len(rows))


class _FixedDateTime:
    @staticmethod
    def now(tz=None):
        return FIXED_NOW


def _normalized(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _auth_get_factory(state):
    def fake_get(url, headers=None, timeout=None):
        request_headers = dict(headers or {})
        state["auth_calls"].append({"url": str(url), "headers": request_headers})
        assert str(url).endswith("/auth/v1/user")
        assert request_headers.get("apikey") == SERVICE_KEY
        authorization = request_headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return _FakeResponse(401, {})
        token = authorization.split(" ", 1)[1].strip()
        user = state["tokens"].get(token)
        if user is None:
            return _FakeResponse(401, {})
        return _FakeResponse(200, {"id": user["id"], "email": user["email"]})

    return fake_get


def _make_get_team_matches(state):
    async def fake_get_team_matches(self, team_name, limit=40):
        failure = state.get("team_match_failure")
        if failure is not None:
            raise failure
        return [dict(row) for row in state["matches"].get(team_name, [])][:limit]

    return fake_get_team_matches


def _make_assess(state):
    async def fake_assess(self, team_name, matches, team_id=None):
        state["assess_calls"].append((team_name, len(matches), team_id))
        return SimpleNamespace(attack_strength=1.2, defense_strength=1.0)

    return fake_assess


def _make_calculate(state):
    def fake_calculate(self, home_xg, away_xg):
        state["goal_calls"].append((home_xg, away_xg))
        return SimpleNamespace(
            home_win_prob=0.45,
            draw_prob=0.25,
            away_win_prob=0.30,
            over_under={"2.5": 0.55},
            both_teams_score=0.50,
        )

    return fake_calculate


def _make_kelly(state):
    def fake_kelly(self, probability, odds):
        state["kelly_calls"].append((probability, odds))
        return 1.0

    return fake_kelly


def _match(day):
    return {
        "date": f"2025-12-{day:02d}",
        "is_home": True,
        "goals_scored": 1,
        "goals_conceded": 0,
        "result": "win",
        "opponent_id": 9,
        "opponent_name": "Fixture Opponent",
    }


def _set_eligible(state):
    state["ids"] = {
        "Arsenal": ("Arsenal", 1),
        "Chelsea": ("Chelsea", 2),
    }
    state["matches"] = {
        "Arsenal": [_match(day) for day in (1, 2, 3, 4)],
        "Chelsea": [_match(day) for day in (1, 2, 3, 4)],
    }
    state["team_match_failure"] = None


@pytest.fixture()
def b1_client(monkeypatch):
    state = {
        "tokens": {
            TOKEN_A: {"id": USER_A, "email": USER_A_EMAIL},
            TOKEN_B: {"id": USER_B, "email": USER_B_EMAIL},
        },
        "auth_calls": [],
        "assess_calls": [],
        "goal_calls": [],
        "kelly_calls": [],
        "usage": [],
        "ids": {},
        "matches": {},
        "team_match_failure": None,
    }
    repo = _FakeRepo({
        "profiles": [
            {"id": USER_A, "role": "user"},
            {"id": USER_B, "role": "user"},
        ],
        "subscriptions": [],
    })
    state["repo"] = repo

    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", SERVICE_KEY)
    monkeypatch.setenv("SUPABASE_KEY", SERVICE_KEY)
    monkeypatch.setattr(httpx, "get", _auth_get_factory(state))
    monkeypatch.setattr(entitlements, "_get_supabase_client", lambda: lambda: repo)
    monkeypatch.setattr(supabase, "create_client", lambda *args, **kwargs: repo)
    monkeypatch.setattr(
        predictor,
        "resolve_canonical_id_db",
        lambda team_name, **kwargs: state["ids"].get(team_name, (None, None)),
    )
    monkeypatch.setattr(predictor.FootyEdgePredictor, "get_team_matches", _make_get_team_matches(state))
    monkeypatch.setattr(predictor.TeamStrengthAgent, "assess", _make_assess(state))
    monkeypatch.setattr(predictor.GoalDistributionAgent, "calculate", _make_calculate(state))
    monkeypatch.setattr(predictor.KellyAgent, "calculate_stake", _make_kelly(state))
    monkeypatch.setattr(predictor, "datetime", _FixedDateTime)
    monkeypatch.setattr(
        api,
        "record_usage",
        lambda user_id, capability: state["usage"].append((user_id, capability)),
    )
    state["client"] = TestClient(api.app, raise_server_exceptions=False)
    _set_eligible(state)
    return state


def _post(state, *, token=TOKEN_A, body=None, headers=None, params=None):
    request_headers = {}
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    if headers:
        request_headers.update(headers)
    payload = body if body is not None else {
        "home_team": "Arsenal",
        "away_team": "Chelsea",
        "odds": {"home_win": 2.0},
    }
    return state["client"].post(
        "/api/predict",
        json=payload,
        headers=request_headers,
        params=params or {},
    )


def _assert_no_sensitive_details(response):
    text = response.text.lower()
    for token in SENSITIVE_TOKENS:
        assert token not in text


def _assert_no_betting_content(payload):
    assert isinstance(payload, dict)
    for key in EMPTY_CANONICAL_FIELDS:
        if key in payload:
            value = payload[key]
            if key == "probabilities":
                assert value == {}
            elif key == "value_bets":
                assert value == []
            else:
                assert value is None

    def visit(node, path, nested):
        if isinstance(node, dict):
            for key, value in node.items():
                if nested and _normalized(key) in FORBIDDEN_ALIASES:
                    pytest.fail(f"forbidden betting alias at {path}.{key}")
                visit(value, f"{path}.{key}", True)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                visit(value, f"{path}[{index}]", True)
        elif isinstance(node, str):
            lowered = node.lower()
            for token in FORBIDDEN_TOKENS:
                assert token not in lowered, f"forbidden token {token!r} at {path}"

    for key, value in payload.items():
        if key not in EMPTY_CANONICAL_FIELDS:
            visit(value, key, False)
        else:
            visit(value, key, False)


def _assert_unavailable_payload(response):
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, dict)
    assert set(payload) == INELIGIBLE_KEYS
    assert payload["home_team"] == "Arsenal"
    assert payload["away_team"] == "Chelsea"
    assert payload["data_status"] == "degraded"
    assert payload["prediction_eligible"] is False
    assert isinstance(payload["ineligible_reasons"], list)
    assert payload["probabilities"] == {}
    assert payload["value_bets"] == []
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", payload["created_at"])
    _assert_no_betting_content(payload)
    _assert_no_sensitive_details(response)


def _assert_success_payload(response):
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, dict)
    assert set(payload) == SUCCESS_KEYS
    assert payload["home_team"] == "Arsenal"
    assert payload["away_team"] == "Chelsea"
    assert payload["data_status"] == "data_backed"
    assert payload["prediction_eligible"] is True
    assert payload["ineligible_reasons"] == []
    assert set(payload["probabilities"]) == {
        "home_win", "draw", "away_win", "Over 2.5", "BTTS Yes",
    }
    assert isinstance(payload["value_bets"], list)
    numeric_fields = (
        "home_xg", "away_xg", "home_prob", "draw_prob", "away_prob",
        "kelly_percentage", "over_2_5_prob", "btts_prob", "confidence",
        "best_bet_odds",
    )
    for key in numeric_fields:
        assert isinstance(payload[key], (int, float))
        assert math.isfinite(payload[key])
    for value in payload["probabilities"].values():
        assert isinstance(value, (int, float))
        assert math.isfinite(value)
    assert payload["created_at"] == FIXED_NOW.isoformat()

    def assert_no_diagnostics(node):
        if isinstance(node, dict):
            for key, value in node.items():
                assert _normalized(key) not in DIAGNOSTIC_KEYS
                assert_no_diagnostics(value)
        elif isinstance(node, list):
            for value in node:
                assert_no_diagnostics(value)

    assert_no_diagnostics(payload)
    _assert_no_sensitive_details(response)
    return payload


def _assert_safe_error(response):
    assert response.status_code == 503
    assert response.json() == SAFE_ERROR
    _assert_no_betting_content(response.json())
    _assert_no_sensitive_details(response)


def _configure_ineligible(state, monkeypatch, case):
    if case == "missing-provenance":
        state["ids"] = {}
        state["matches"] = {}
        return "route-integration"
    if case == "contradictory-provenance":
        state["ids"] = {
            "Arsenal": ("Arsenal", 1),
            "Chelsea": ("Chelsea", 2),
        }
        state["matches"] = {
            "Arsenal": [_match(day) for day in (1, 2, 3)],
            "Chelsea": [],
        }
        return "route-integration"
    if case == "degraded-state":
        state["ids"] = {
            "Arsenal": ("Arsenal", 1),
            "Chelsea": ("Chelsea", 2),
        }
        state["matches"] = {
            "Arsenal": [_match(1)],
            "Chelsea": [_match(2), _match(3), _match(4)],
        }
        return "route-integration"

    outcomes = {
        "unknown-status": ("unknown", False, ["unknown_provenance_status"]),
        "malformed-eligibility": ("data_backed", "truthy-not-true", []),
        "malformed-int": ("data_backed", 1, []),
        "malformed-list": ("data_backed", ["item"], []),
        "malformed-dict": ("data_backed", {"key": "value"}, []),
        "malformed-none": ("data_backed", None, []),
        "eligible-not-true": ("data_backed", False, ["eligibility_not_true"]),
        "data-backed-not-eligible": ("data_backed", False, ["business_rule_block"]),
    }
    monkeypatch.setattr(
        predictor,
        "_prediction_provenance",
        lambda home_id, away_id, home_matches, away_matches: outcomes[case],
    )
    return "unit-boundary"


class TestB1RuntimeRoute:
    def test_real_route_and_real_predictor_success_path(self, b1_client):
        """B1-R-01, B1-R-02, B1-R-03, B1-R-04, B1-P-01, B1-P-02, B1-E-01."""
        assert any(getattr(route, "path", None) == "/api/predict" for route in api.app.routes) or any(getattr(route, "path", None) == "/api/predict" for route in api.router.routes)
        response = _post(b1_client)
        payload = _assert_success_payload(response)
        assert payload["confidence"] == 0.5
        assert b1_client["goal_calls"]
        assert b1_client["assess_calls"]
        assert b1_client["auth_calls"]

    def test_real_request_parsing_ignores_unapproved_identity_fields(self, b1_client):
        """B1-R-02, B1-E-02."""
        response = _post(
            b1_client,
            body={
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "odds": {"home_win": 2.0},
                "user_id": USER_B,
                "email": USER_B_EMAIL,
            },
            headers={"X-User-Id": USER_B, "X-Email": USER_B_EMAIL},
            params={"user_id": USER_B},
        )
        _assert_success_payload(response)
        assert b1_client["usage"] == [(USER_A, "predictions")]

    def test_no_final_endpoint_or_response_mock(self, b1_client):
        """B1-R-05, B1-R-06, B1-R-07."""
        source = Path(__file__).read_text(encoding="utf-8")
        assert "monkeypatch.setattr(api, \"predict_endpoint\"" not in source
        assert "monkeypatch.setattr(api.app, \"post\"" not in source
        assert api.predict_endpoint.__module__ == "api"
        response = _post(b1_client)
        payload = _assert_success_payload(response)
        assert payload["created_at"] == FIXED_NOW.isoformat()


class TestB1IneligibleStates:
    @pytest.mark.parametrize(
        "case",
        [
            "missing-provenance",
            "contradictory-provenance",
            "unknown-status",
            "malformed-eligibility",
            "malformed-int",
            "malformed-list",
            "malformed-dict",
            "malformed-none",
            "degraded-state",
            "eligible-not-true",
            "data-backed-not-eligible",
        ],
    )
    def test_ineligible_states_return_unavailable_without_betting_content(
        self, b1_client, monkeypatch, case
    ):
        """B1-I-01 through B1-I-07, B1-P-03, B1-O-01."""
        evidence_class = _configure_ineligible(b1_client, monkeypatch, case)
        assert evidence_class in {"route-integration", "unit-boundary"}
        response = _post(b1_client)
        _assert_unavailable_payload(response)


class TestB1IdentityAndAuthorization:
    def test_missing_authorization_is_rejected(self, b1_client):
        """B1-R-06 auth-boundary evidence."""
        response = _post(b1_client, token=None)
        assert response.status_code == 401
        assert response.json() == {"detail": "Authentication required"}
        assert b1_client["usage"] == []
        _assert_no_sensitive_details(response)

    def test_invalid_authorization_is_rejected(self, b1_client):
        """B1-R-06 auth-boundary evidence."""
        response = _post(b1_client, token="invalid-token")
        assert response.status_code == 401
        assert response.json() == {"detail": "Authentication required"}
        assert b1_client["usage"] == []
        _assert_no_sensitive_details(response)

    def test_capability_denial_blocks_prediction(self, b1_client, monkeypatch):
        """Authorization-boundary evidence; entitlement configuration is injected."""
        monkeypatch.setattr(entitlements, "STARTER_CAPS", frozenset())
        response = _post(b1_client)
        assert response.status_code == 403
        assert response.json() == {
            "detail": {
                "error": {
                    "code": "FEATURE_NOT_ENTITLED",
                    "feature": "predictions",
                }
            }
        }
        assert b1_client["usage"] == []
        _assert_no_betting_content(response.json())
        _assert_no_sensitive_details(response)

    def test_verified_identity_controls_usage_recording(self, b1_client):
        """B1-E-02."""
        response = _post(
            b1_client,
            token=TOKEN_B,
            body={
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "odds": {"home_win": 2.0},
                "user_id": USER_A,
                "owner_id": USER_A,
            },
            headers={"X-User-Id": USER_A, "X-Email": USER_A_EMAIL},
        )
        _assert_success_payload(response)
        assert b1_client["usage"] == [(USER_B, "predictions")]
        assert b1_client["auth_calls"][0]["headers"]["Authorization"] == f"Bearer {TOKEN_B}"


class TestB1SafeErrors:
    def test_dependency_failure_returns_documented_safe_error(self, b1_client):
        """B1-S-01, B1-S-02, B1-S-03, B1-S-04."""
        secret = "postgresql://user:password@db.internal/footyedge /home/app/secret traceback"
        b1_client["team_match_failure"] = RuntimeError(secret)
        first = _post(b1_client)
        second = _post(b1_client)
        _assert_safe_error(first)
        _assert_safe_error(second)
        assert first.json() == second.json()
        assert b1_client["usage"] == [(USER_A, "predictions"), (USER_A, "predictions")]

    def test_usage_recording_failure_does_not_block_prediction(self, b1_client, monkeypatch):
        """B1-S-05 – record_usage is best-effort: failure does not block a valid prediction."""
        def failing_record(user_id, capability):
            raise RuntimeError("usage failure secret")
        monkeypatch.setattr(api, "record_usage", failing_record)
        response = _post(b1_client)
        payload = _assert_success_payload(response)
        # usage should not have been recorded due to failure
        assert b1_client["usage"] == []

    def test_predictor_construction_failure_returns_documented_safe_error(self, b1_client, monkeypatch):
        """B1-S-06 – FootyEdgePredictor constructor raises an exception."""
        class BadPredictor:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("constructor failure secret")
        monkeypatch.setattr(predictor, "FootyEdgePredictor", BadPredictor)
        response = _post(b1_client)
        _assert_safe_error(response)
        # usage should have been recorded before constructor failure
        assert b1_client["usage"] == [(USER_A, "predictions")]


class TestF02FocusedMarketMappingAndSafeguards:
    @staticmethod
    def _mock_prediction_result(
        eligible=True,
        status="data_backed",
        reasons=None,
        probabilities=None,
    ):
        if reasons is None:
            reasons = []
        if probabilities is None:
            probabilities = {
                "home_win": 0.55,
                "draw": 0.25,
                "away_win": 0.20,
                "Over 2.5": 0.60,
                "BTTS Yes": 0.50,
            }
        return {
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "data_status": status,
            "prediction_eligible": eligible,
            "ineligible_reasons": reasons,
            "probabilities": probabilities,
            "home_xg": 1.8,
            "away_xg": 0.9,
            "home_prob": probabilities.get("home_win"),
            "draw_prob": probabilities.get("draw"),
            "away_prob": probabilities.get("away_win"),
            "kelly_percentage": 2.5,
            "over_2_5_prob": probabilities.get("Over 2.5"),
            "btts_prob": probabilities.get("BTTS Yes"),
            "value_bets": [],
            "confidence": 0.65,
            "best_bet_market": "Match Winner",
            "best_bet_selection": "Arsenal",
            "best_bet_odds": 2.0,
            "created_at": "2026-01-01T00:00:00+00:00",
        }

    def test_1_valid_home_win_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == 0.55
        assert res["ev"] == (0.55 * 2.0) - 1
        assert res["tier"] is not None
        assert res["recommended_stake_percentage"] is not None

    def test_2_valid_away_win_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Chelsea", 3.0))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == 0.20
        assert res["ev"] == (0.20 * 3.0) - 1

    def test_3_valid_draw_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Draw", 3.5))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == 0.25

    def test_4_invalid_match_winner_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Tottenham", 2.0))
        assert res["prediction_eligible"] is False
        assert "unsupported_selection" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None
        assert res["tier"] is None
        assert res["recommended_stake_percentage"] is None

    def test_5_valid_over_2_5(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Over/Under 2.5", "Over 2.5", 1.8))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == 0.60

    def test_6_valid_under_2_5_complement(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result(probabilities={"Over 2.5": 0.60})
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Over/Under 2.5", "Under 2.5", 2.1))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == pytest.approx(0.40)

    def test_7_invalid_over_under_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Over/Under 2.5", "Exactly 3", 2.0))
        assert res["prediction_eligible"] is False
        assert "unsupported_selection" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None

    def test_8_valid_btts_yes(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Both Teams to Score", "BTTS Yes", 1.9))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == 0.50

    def test_9_valid_btts_no_complement(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result(probabilities={"BTTS Yes": 0.50})
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Both Teams to Score", "BTTS No", 2.0))
        assert res["prediction_eligible"] is True
        assert res["our_probability"] == pytest.approx(0.50)

    def test_10_invalid_btts_selection(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Both Teams to Score", "Maybe", 2.0))
        assert res["prediction_eligible"] is False
        assert "unsupported_selection" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None

    def test_11_missing_probability(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result(probabilities={"draw": 0.3})
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
        assert res["prediction_eligible"] is False
        assert "probability_unavailable" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None

    def test_12_boolean_probability(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result(probabilities={"home_win": True, "draw": 0.2, "away_win": 0.2})
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
        assert res["prediction_eligible"] is False
        assert res["our_probability"] is None
        assert res["ev"] is None

    def test_13_nan_and_infinity_probability(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            async def fake_predict(h, a, o, bv=bad_val):
                return self._mock_prediction_result(probabilities={"home_win": bv, "draw": 0.2, "away_win": 0.2})
            monkeypatch.setattr(engine, "predict_match", fake_predict)
            res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
            assert res["prediction_eligible"] is False
            assert res["our_probability"] is None
            assert res["ev"] is None

    def test_14_probability_out_of_bounds(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        for bad_val in (-0.1, 1.1):
            async def fake_predict(h, a, o, bv=bad_val):
                return self._mock_prediction_result(probabilities={"home_win": bv, "draw": 0.2, "away_win": 0.2})
            monkeypatch.setattr(engine, "predict_match", fake_predict)
            res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
            assert res["prediction_eligible"] is False
            assert res["our_probability"] is None
            assert res["ev"] is None

    def test_15_missing_provenance(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            res = self._mock_prediction_result()
            res.pop("data_status")
            res.pop("prediction_eligible")
            return res
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
        assert res["prediction_eligible"] is False
        assert res["our_probability"] is None
        assert res["ev"] is None

    @pytest.mark.parametrize("bad_eligible", [False, None, "true", 1, []])
    def test_16_prediction_eligible_malformed(self, monkeypatch, bad_eligible):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result(eligible=bad_eligible)
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", 2.0))
        assert res["prediction_eligible"] is False
        assert res["our_probability"] is None
        assert res["ev"] is None

    def test_17_unsupported_market(self, monkeypatch):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "First Goalscorer", "Player X", 5.0))
        assert res["prediction_eligible"] is False
        assert "unsupported_market" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None

    @pytest.mark.parametrize("bad_odds", [None, 0.0, -1.5, float("inf"), float("nan"), True, "2.0"])
    def test_18_invalid_odds(self, monkeypatch, bad_odds):
        engine = predictor.FootyEdgePredictor.__new__(predictor.FootyEdgePredictor)
        async def fake_predict(h, a, o):
            return self._mock_prediction_result()
        monkeypatch.setattr(engine, "predict_match", fake_predict)
        res = asyncio.run(engine.analyze_custom_bet("Arsenal", "Chelsea", "Match Winner", "Arsenal", bad_odds))
        assert res["prediction_eligible"] is False
        assert "invalid_odds" in res["ineligible_reasons"]
        assert res["our_probability"] is None
        assert res["ev"] is None
        assert res["tier"] is None
        assert res["recommended_stake_percentage"] is None
