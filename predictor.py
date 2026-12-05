"""
FootyEdge AI - Core Prediction Engine (Optimized for The-Odds-API)
"""
import httpx
import numpy as np
import math
from datetime import datetime, timedelta, timezone
import os
import json
from typing import Dict, List, Any, Tuple
import logging
from pathlib import Path

from agents.team_strength import TeamStrengthAgent
from agents.tactical_agent import TacticalAgent
from agents.player_impact import PlayerImpactAgent
from agents.models import TeamStrength, ValueBet
from agents.goal_distribution_agent import GoalDistributionAgent
from agents.kelly_agent import KellyAgent
from football_api_client import FootballAPIClient
from team_identity import resolve_canonical_id_db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Predictor inputs are internal/user-facing display names (API callers and
# Odds-API display names surfaced through find_all_value_bets), not a single
# provider feed. No stable external team IDs exist at this boundary, so
# resolution is by canonical/alias identity and unknown teams fail closed.
PREDICTOR_TEAM_SOURCE = "internal"
MIN_PREDICTION_HISTORY = 3
DATA_STATUS_DATA_BACKED = "data_backed"
DATA_STATUS_DEGRADED = "degraded"


def resolve_predictor_team_id(team_name, supabase, source=PREDICTOR_TEAM_SOURCE,
                              external_team_id=None):
    """Resolve a predictor team name to (canonical_name, canonical_id).

    Returns (None, None) when identity resolution fails, mirroring the
    historical team-absent path (empty matches, None team_id) without
    fabricating a team, statistics, or inputs. Never falls back to a
    raw-name row lookup. external_team_id is accepted for callers that
    hold a stable provider ID; the predictor's own call sites leave it
    None (no IDs exist at this boundary).
    """
    if supabase is None:
        return None, None
    try:
        return resolve_canonical_id_db(
            team_name, source=source, supabase=supabase,
            external_team_id=external_team_id,
        )
    except ValueError as e:
        logger.warning(f"Predictor team identity unresolved for {team_name!r}: {e}")
        return None, None


def _prediction_provenance(home_id, away_id, home_matches, away_matches):
    reasons = []
    if home_id is None:
        reasons.append("home_identity_unresolved")
    if away_id is None:
        reasons.append("away_identity_unresolved")
    if not home_matches:
        reasons.append("home_history_missing")
    elif len(home_matches) < MIN_PREDICTION_HISTORY:
        reasons.append("home_history_insufficient")
    if not away_matches:
        reasons.append("away_history_missing")
    elif len(away_matches) < MIN_PREDICTION_HISTORY:
        reasons.append("away_history_insufficient")
    if bool(home_matches) != bool(away_matches):
        reasons.append("one_sided_data")
    eligible = not reasons
    status = DATA_STATUS_DATA_BACKED if eligible else DATA_STATUS_DEGRADED
    return status, eligible, reasons


def _ineligible_prediction_result(home_team, away_team, reasons):
    return {
        "home_team": home_team,
        "away_team": away_team,
        "data_status": DATA_STATUS_DEGRADED,
        "prediction_eligible": False,
        "ineligible_reasons": list(reasons),
        "home_xg": None,
        "away_xg": None,
        "home_prob": None,
        "draw_prob": None,
        "away_prob": None,
        "kelly_percentage": None,
        "over_2_5_prob": None,
        "btts_prob": None,
        "probabilities": {},
        "value_bets": [],
        "confidence": None,
        "best_bet_market": None,
        "best_bet_selection": None,
        "best_bet_odds": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


class FootyEdgePredictor:
    
    def __init__(self, supabase_url: str = None, supabase_key: str = None, football_client=None):
        self.supabase_url = supabase_url or os.environ.get('SUPABASE_URL')
        self.supabase_key = supabase_key or os.environ.get('SUPABASE_KEY')
        
        # Initialize Supabase client
        if self.supabase_url and self.supabase_key:
            from supabase import create_client
            try:
                self.supabase = create_client(self.supabase_url, self.supabase_key)
            except Exception as e:
                logger.error(f"Failed to connect to Supabase: {e}")
                self.supabase = None
        else:
            self.supabase = None

        self.football_client = football_client or FootballAPIClient()
        self.cache = {}
        self.cache_ttl = 3600
        self.team_strength_agent = TeamStrengthAgent(supabase_client=self.supabase)
        self.tactical_agent = TacticalAgent()
        self.player_agent = PlayerImpactAgent(football_client=self.football_client, team_agent=self.team_strength_agent)
        self.goal_agent = GoalDistributionAgent()
        self.kelly_agent = KellyAgent()


    async def get_team_matches(self, team_name: str, limit: int = 40) -> List[Dict]:
        """
        Fetches historical matches from Supabase.
        The-Odds-API doesn't provide history, so we rely on DB.
        """
        if not self.supabase: return []

        try:
            _, team_id = resolve_predictor_team_id(team_name, self.supabase)
            if team_id is None: return []
            h_res = self.supabase.table("matches").select("*").eq("home_team_id", team_id).order("match_date", desc=True).limit(limit).execute()
            a_res = self.supabase.table("matches").select("*").eq("away_team_id", team_id).order("match_date", desc=True).limit(limit).execute()

            db_matches = []
            for m in (h_res.data or []) + (a_res.data or []):
                is_home = m['home_team_id'] == team_id
                opp_id = m['away_team_id'] if is_home else m['home_team_id']
                
                # Fetch opponent name for Elo context
                opp_res = self.supabase.table("teams").select("name").eq("id", opp_id).execute()
                opp_name = opp_res.data[0]['name'] if opp_res.data else "Unknown"

                db_matches.append({
                    'date': m['match_date'].split('T')[0],
                    'is_home': is_home,
                    'goals_scored': m.get('home_goals', 0) if is_home else m.get('away_goals', 0),
                    'goals_conceded': m.get('away_goals', 0) if is_home else m.get('home_goals', 0),
                    'result': 'win' if (is_home and m['home_goals'] > m['away_goals']) or (not is_home and m['away_goals'] > m['home_goals']) else ('draw' if m['home_goals'] == m['away_goals'] else 'loss'),
                    'opponent_id': opp_id,
                    'opponent_name': opp_name
                })
            return sorted(db_matches, key=lambda x: x['date'], reverse=True)[:limit]
        except Exception as e:
            logger.error(f"DB match fetch failed: {e}")
            return []

    async def find_all_value_bets(self) -> List[Dict]:
        """
        Scans all upcoming matches from The-Odds-API and calculates value.
        """
        all_value_bets = []
        matches_data = await self.football_client.get_matches_by_date(datetime.now().strftime("%Y-%m-%d"))
        matches = matches_data.get('response', [])

        for m in matches:
            home_team = m.get('teams', {}).get('home', {}).get('name')
            away_team = m.get('teams', {}).get('away', {}).get('name')
            odds = m.get('live_odds', {})

            if not odds or not home_team or not away_team: continue

            try:
                prediction = await self.predict_match(home_team, away_team, odds)
                if prediction.get("prediction_eligible") is not True:
                    continue
                if prediction.get('value_bets'):
                    for bet in prediction['value_bets']:
                        bet['home_team'] = home_team
                        bet['away_team'] = away_team
                        all_value_bets.append(bet)
            except Exception as e:
                logger.error(f"Prediction failed for {home_team} vs {away_team}: {e}")
        return all_value_bets

    async def predict_match(self, home_team: str, away_team: str, odds: Dict) -> Dict:
        # Resolve canonical team IDs for accurate Elo lookups
        _, home_id = resolve_predictor_team_id(home_team, self.supabase)
        _, away_id = resolve_predictor_team_id(away_team, self.supabase)

        home_matches = await self.get_team_matches(home_team)
        away_matches = await self.get_team_matches(away_team)

        data_status, prediction_eligible, reasons = _prediction_provenance(
            home_id, away_id, home_matches, away_matches)
        if prediction_eligible is not True or data_status != DATA_STATUS_DATA_BACKED:
            return _ineligible_prediction_result(home_team, away_team, reasons)

        home_strength = await self.team_strength_agent.assess(home_team, home_matches, team_id=home_id)
        away_strength = await self.team_strength_agent.assess(away_team, away_matches, team_id=away_id)

        # Poisson distribution model
        h_att = home_strength.attack_strength
        a_def = away_strength.defense_strength
        a_att = away_strength.attack_strength
        h_def = home_strength.defense_strength

        home_xG = max(0.5, h_att * a_def * 1.1)
        away_xG = max(0.5, a_att * h_def * 0.9)

        # Use shared GoalDistributionAgent (AR-008)
        dist = self.goal_agent.calculate(home_xG, away_xG)
        probs = {
            "home_win": dist.home_win_prob,
            "draw": dist.draw_prob,
            "away_win": dist.away_win_prob,
            "Over 2.5": dist.over_under["2.5"],
            "BTTS Yes": dist.both_teams_score
        }

        value_bets = []
        mapping = [
            ("Match Winner", "Home", "home_win"), 
            ("Match Winner", "Draw", "draw"), 
            ("Match Winner", "Away", "away_win"),
            ("Over/Under 2.5", "Over 2.5 Goals", "Over 2.5"),
            ("Both Teams to Score", "BTTS Yes", "BTTS Yes")
        ]
        for market, selection, odd_key in mapping:
            if odd_key in odds and odds[odd_key] > 1.0:
                prob = probs.get(odd_key)
                if prob and prob * odds[odd_key] > 1.05:
                    ev = (prob * odds[odd_key]) - 1
                    # Use shared KellyAgent (CR-014)
                    kelly_stake = self.kelly_agent.calculate_stake(prob, odds[odd_key])
                    
                    value_bets.append({
                        "market_name": market,
                        "selection": selection,
                        "odds": odds[odd_key],
                        "our_probability": prob,
                        "ev": ev,
                        "kelly_percentage": kelly_stake,
                        "tier": "Hot 🔥" if ev > 0.15 else "Solid",
                        "recommended_stake_percentage": kelly_stake
                    })

        return {
            "home_team": home_team,
            "away_team": away_team,
            "data_status": data_status,
            "prediction_eligible": prediction_eligible,
            "ineligible_reasons": [],
            "home_xg": home_xG,
            "away_xg": away_xG,
            "home_prob": probs["home_win"],
            "draw_prob": probs["draw"],
            "away_prob": probs["away_win"],
            "kelly_percentage": value_bets[0]['kelly_percentage'] if value_bets else 0.0,
            "over_2_5_prob": probs["Over 2.5"],
            "btts_prob": probs["BTTS Yes"],
            "probabilities": probs,
            "value_bets": value_bets,
            "confidence": (probs["home_win"] + probs["away_win"]) / 1.5,
            "best_bet_market": value_bets[0]['market_name'] if value_bets else "Match Winner",
            "best_bet_selection": value_bets[0]['selection'] if value_bets else "Draw",
            "best_bet_odds": value_bets[0]['odds'] if value_bets else 3.40,
            "created_at": datetime.now(timezone.utc).isoformat()
        }

    async def analyze_custom_bet(self, home_team: str, away_team: str, market: str, selection: str, odds: float) -> Dict:
        prediction = await self.predict_match(home_team, away_team, {})
        base_data_status = prediction.get("data_status", DATA_STATUS_DEGRADED)
        base_eligible = prediction.get("prediction_eligible") is True
        base_reasons = list(prediction.get("ineligible_reasons", []))

        invalid_odds = (odds is None or not isinstance(odds, (int, float)) or isinstance(odds, bool)
                        or not math.isfinite(odds) or odds <= 0)

        if not base_eligible or base_data_status != DATA_STATUS_DATA_BACKED or invalid_odds:
            reasons = list(base_reasons)
            if invalid_odds and "invalid_odds" not in reasons:
                reasons.append("invalid_odds")
            return {
                "home_team": home_team,
                "away_team": away_team,
                "market": market,
                "selection": selection,
                "odds": odds,
                "data_status": base_data_status,
                "prediction_eligible": False,
                "ineligible_reasons": reasons,
                "our_probability": None,
                "ev": None,
                "tier": None,
                "recommended_stake_percentage": None,
            }
        probs = prediction.get('probabilities')
        if not isinstance(probs, dict):
            return {
                "home_team": home_team,
                "away_team": away_team,
                "market": market,
                "selection": selection,
                "odds": odds,
                "data_status": base_data_status,
                "prediction_eligible": False,
                "ineligible_reasons": base_reasons + ["probabilities_missing"],
                "our_probability": None,
                "ev": None,
                "tier": None,
                "recommended_stake_percentage": None,
            }
        prob = None
        market_supported = True
        selection_supported = True

        if market == "Match Winner":
            if selection == home_team:
                prob = probs.get("home_win")
            elif selection == away_team:
                prob = probs.get("away_win")
            elif selection in ("Draw", "draw"):
                prob = probs.get("draw")
            else:
                selection_supported = False
        elif market == "Over/Under 2.5":
            over_prob = probs.get("Over 2.5")
            if selection in ("Over 2.5", "Over", "over"):
                prob = over_prob
            elif selection in ("Under 2.5", "Under", "under"):
                if (over_prob is not None and isinstance(over_prob, (int, float)) and not isinstance(over_prob, bool)
                        and math.isfinite(over_prob) and 0.0 <= over_prob <= 1.0):
                    prob = 1.0 - over_prob
                else:
                    prob = None
            else:
                selection_supported = False
        elif market == "Both Teams to Score":
            btts_yes = probs.get("BTTS Yes")
            if selection in ("BTTS Yes", "Yes", "yes"):
                prob = btts_yes
            elif selection in ("BTTS No", "No", "no"):
                if (btts_yes is not None and isinstance(btts_yes, (int, float)) and not isinstance(btts_yes, bool)
                        and math.isfinite(btts_yes) and 0.0 <= btts_yes <= 1.0):
                    prob = 1.0 - btts_yes
                else:
                    prob = None
            else:
                selection_supported = False
        else:
            market_supported = False

        ineligible_reasons = list(base_reasons)
        if not market_supported:
            ineligible_reasons.append("unsupported_market")
        elif not selection_supported:
            ineligible_reasons.append("unsupported_selection")

        if (not market_supported or not selection_supported or prob is None
                or not isinstance(prob, (int, float)) or isinstance(prob, bool)
                or not math.isfinite(prob) or prob < 0.0 or prob > 1.0):
            if market_supported and selection_supported and "probability_unavailable" not in ineligible_reasons:
                ineligible_reasons.append("probability_unavailable")
            return {
                "home_team": home_team,
                "away_team": away_team,
                "market": market,
                "selection": selection,
                "odds": odds,
                "data_status": base_data_status,
                "prediction_eligible": False,
                "ineligible_reasons": ineligible_reasons,
                "our_probability": None,
                "ev": None,
                "tier": None,
                "recommended_stake_percentage": None,
            }
        ev = (prob * odds) - 1
        return {
            "home_team": home_team,
            "away_team": away_team,
            "market": market,
            "selection": selection,
            "odds": odds,
            "data_status": base_data_status,
            "prediction_eligible": True,
            "ineligible_reasons": [],
            "our_probability": prob,
            "ev": ev,
            "tier": "Hot 🔥" if ev > 0.15 else "Solid",
            "recommended_stake_percentage": max(1.0, min(10.0, ev * 15))
        }
