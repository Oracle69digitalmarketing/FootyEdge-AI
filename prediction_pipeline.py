import os
import numpy as np
import pandas as pd
import soccerdata as sd
import requests
from datetime import datetime, timezone
from scipy.stats import poisson
from supabase import create_client, Client
import logging

from agents.goal_distribution_agent import GoalDistributionAgent
from agents.kelly_agent import KellyAgent
from bet_selection import select_best_bet
from team_identity import generate_canonical_id, resolve_canonical_id_db
from a5_observability import sanitize_dsn

# Setup Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pipeline")

# Initialize Shared Agents
goal_agent = GoalDistributionAgent()
kelly_agent = KellyAgent()

# Initialize Environment Elements
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    logger.warning("SUPABASE_URL and SUPABASE_KEY not set. Pipeline will run in limited mode.")
    # No-op or mock logic could go here
else:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Active international and domestic target registry matrix
LEAGUES = [
    "ENG-Premier League", "ESP-La Liga", "GER-Bundesliga", "ITA-Serie A",
    "FRA-Ligue 1", "INT-World Cup", "INT-Euro"
]
CURRENT_SEASON = "2425" # Using 2425 as current active season format for soccerdata

ODDS_API_LEAGUE_MAP = {
    "ENG-Premier League": "soccer_epl",
    "ESP-La Liga": "soccer_spain_la_liga",
    "GER-Bundesliga": "soccer_germany_bundesliga",
    "ITA-Serie A": "soccer_italy_serie_a",
    "FRA-Ligue 1": "soccer_france_ligue_one",
    "INT-World Cup": "soccer_fifa_world_cup"
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def generate_deterministic_id(name: str) -> int:
    """Backward-compatibility shim: delegates to the team_identity policy.

    NOT used for pipeline team resolution (see ensure_fixture_teams, which
    resolves via the DB-backed resolver and fails closed on unknowns).
    """
    return generate_canonical_id(name)


# Provider represented by this pipeline's fixture feed (soccerdata FBref).
# FBref schedule payloads carry team names only — no stable external team
# ID — so resolution is by canonical/alias identity; unknown teams fail
# rather than minting a new identity during prediction.
PIPELINE_TEAM_SOURCE = "fbref"


def ensure_fixture_teams(home_name, away_name, league_name, supabase, source=PIPELINE_TEAM_SOURCE):
    """Resolve both fixture teams to canonical identity and reuse team rows.

    Uses resolve_canonical_id_db with allow_create=False: unknown or
    conflicting identities raise (UnknownTeamIdentityError /
    TeamIdentityConflictError) and the caller follows the existing
    controlled per-fixture failure path. teams.name is always the
    canonicalized name returned by the identity policy — never a raw
    provider spelling — and teams.id is always the canonical SHA ID,
    never a provider ID.
    """
    home_canonical, home_id = resolve_canonical_id_db(
        home_name, source=source, supabase=supabase
    )
    away_canonical, away_id = resolve_canonical_id_db(
        away_name, source=source, supabase=supabase
    )
    supabase.table("teams").upsert(
        {"id": home_id, "name": home_canonical, "league_name": league_name}
    ).execute()
    supabase.table("teams").upsert(
        {"id": away_id, "name": away_canonical, "league_name": league_name}
    ).execute()
    return (home_canonical, home_id), (away_canonical, away_id)

def fetch_market_odds(league_key: str):
    """Fetches real-time market data directly from The Odds API."""
    if not ODDS_API_KEY or not league_key: return {}
    url = f"https://api.the-odds-api.com/v4/sports/{league_key}/odds/"
    try:
        res = requests.get(url, params={"apiKey": ODDS_API_KEY, "regions": "uk,us", "markets": "h2h,totals", "oddsFormat": "decimal"})
        if res.status_code == 200:
            return {f"{g['home_team']} vs {g['away_team']}": g for g in res.json()}
    except Exception: pass
    return {}

def compute_ewma_form_factors(df_matches, alpha=0.35):
    """
    Feature: Exponentially Weighted Moving Average (EWMA).
    Gives a 35% heavier mathematical model weight to recent matches over distant ones.
    """
    df_sorted = df_matches.dropna(subset=['home_score', 'away_score']).sort_values(by='date', ascending=True)
    teams = pd.concat([df_sorted['home_team'], df_sorted['away_team']]).unique()
    form_registry = {team: {"att": 1.0, "def": 1.0} for team in teams}

    for _, row in df_sorted.iterrows():
        h, a = row['home_team'], row['away_team']
        h_score, a_score = float(row['home_score']), float(row['away_score'])

        # Calculate recent game variations against baseline model expectations
        h_perf_att = h_score / 1.35
        a_perf_def = h_score / 1.15
        a_perf_att = a_score / 1.15
        h_perf_line_def = a_score / 1.35

        # Apply exponential decay update constraints rule
        form_registry[h]["att"] = (alpha * h_perf_att) + ((1 - alpha) * form_registry[h]["att"])
        form_registry[h]["def"] = (alpha * h_perf_line_def) + ((1 - alpha) * form_registry[h]["def"])
        form_registry[a]["att"] = (alpha * a_perf_att) + ((1 - alpha) * form_registry[a]["att"])
        form_registry[a]["def"] = (alpha * a_perf_def) + ((1 - alpha) * form_registry[a]["def"])

    return form_registry

def run_pipeline():
    logger.info("🚀 Initiating Production Multi-Market Analytics Optimization Pipeline...")
    render_cache = os.path.join("/tmp", "soccerdata_cache")
    # D8.5 observability: the cron log states the A5 mode AND finishes with a
    # machine-greppable per-run A5 outcome summary (persist/noop/rejected/errors).
    a5_enabled = bool(os.environ.get("A5_PIPELINE_DSN"))
    a5_dsn_masked = sanitize_dsn(os.environ.get("A5_PIPELINE_DSN") or "")
    logger.info(
        f"A5 pipeline mode: {('a5 [dsn=' + a5_dsn_masked + ']') if a5_enabled else 'legacy (A5_PIPELINE_DSN not set)'}"
    )
    a5_stats = {"persist": 0, "noop": 0, "rejected": 0, "fixture_errors": 0}

    for league in LEAGUES:
        try:
            logger.info(f"📦 Processing {league} data feeds...")
            fbref = sd.FBref(leagues=league, seasons=CURRENT_SEASON, data_dir=render_cache)
            schedule = fbref.read_schedule()

            if schedule is None or schedule.empty:
                logger.warning(f"No schedule found for {league}")
                continue

            schedule = schedule.reset_index()
            schedule['match_date'] = pd.to_datetime(schedule['date'])

            # Compute advanced performance form weights
            team_strengths = compute_ewma_form_factors(schedule)
            odds_feed = fetch_market_odds(ODDS_API_LEAGUE_MAP.get(league))

            for _, row in schedule.iterrows():
                try:
                    a5_attempt = False  # D8.5: True once the A5 transaction is attempted
                    h_name, a_name = row['home_team'], row['away_team']
                    (h_canonical, h_id), (a_canonical, a_id) = ensure_fixture_teams(
                        h_name, a_name, league, supabase, source=PIPELINE_TEAM_SOURCE
                    )

                    match_payload = {
                        "home_team_id": h_id, "away_team_id": a_id, "match_date": row['match_date'].isoformat(),
                        "league": league, "season": CURRENT_SEASON,
                        "home_goals": int(row['home_score']) if pd.notna(row['home_score']) else None,
                        "away_goals": int(row['away_score']) if pd.notna(row['away_score']) else None,
                    }
                    match_res = supabase.table("matches").upsert(match_payload, on_conflict="home_team_id,away_team_id,match_date").execute()

                    if pd.isna(row['home_score']) and match_res.data:
                        db_match_id = match_res.data[0]['id']

                        h_form = team_strengths.get(h_name, {"att": 1.45, "def": 1.15})
                        a_form = team_strengths.get(a_name, {"att": 1.45, "def": 1.15})

                        # Compute expected goals grid using dynamic EWMA form factors
                        mu_h = h_form["att"] * a_form["def"] * 1.14
                        mu_a = a_form["att"] * h_form["def"]

                        # Use shared GoalDistributionAgent (AR-008)
                        dist = goal_agent.calculate(mu_h, mu_a)
                        p_home = dist.home_win_prob
                        p_draw = dist.draw_prob
                        p_away = dist.away_win_prob
                        p_over_25 = dist.over_under["2.5"]
                        p_btts_yes = dist.both_teams_score

                        # Helper to get current market price
                        def get_market_price(market_key, selection_name, point=None):
                            match_odds = odds_feed.get(f"{h_name} vs {a_name}")
                            if not match_odds or 'bookmakers' not in match_odds: return None

                            for bookmaker in match_odds['bookmakers']:
                                for market in bookmaker.get('markets', []):
                                    if market['key'] == market_key:
                                        for outcome in market.get('outcomes', []):
                                            if outcome['name'] == selection_name:
                                                if point is None or outcome.get('point') == point:
                                                    return float(outcome['price'])
                            return None

                        # Update best selection logic using actual market prices
                        potential_bets = [
                            {"market": "3-Way Result", "sel": "Home Win", "prob": p_home, "price": get_market_price('h2h', h_name)},
                            {"market": "3-Way Result", "sel": "Away Win", "prob": p_away, "price": get_market_price('h2h', a_name)},
                            {"market": "Over/Under 2.5", "sel": "Over 2.5 Goals", "prob": p_over_25, "price": get_market_price('totals', 'Over', 2.5)},
                        ]
                        
                        # Filter for bets where market price is available
                        best_bet = select_best_bet(potential_bets)

                        if best_bet is None:
                            logger.warning(f"No valid market odds for {league} | {h_name} vs {a_name} — skipping fixture (reason: no valid market odds).")
                            continue

                        best_market = best_bet['market']
                        best_selection = best_bet['sel']
                        best_prob = best_bet['prob']
                        actual_odds = best_bet['price']

                        # Calculate Kelly Stake (CR-014)
                        kelly_stake = kelly_agent.calculate_stake(best_prob, actual_odds)

                        # CLOSING LINE VALUE TRACKER (CLV)
                        ev_edge = (best_prob * actual_odds) - 1

                        a5_dsn = os.environ.get("A5_PIPELINE_DSN")
                        if a5_dsn:
                            # A5-D7 Pattern 1: allocation (A) + snapshot
                            # persistence (B) + dependent domain writes (C)
                            # in ONE caller-owned PostgreSQL transaction,
                            # with A5-D4 bounded whole-transaction retry.
                            # Domain write failure rolls back A+B+C.
                            import psycopg

                            from prediction_persistence import persist_prediction
                            from provider_trust import (
                                PROVIDER_VERIFIED,
                                classify_provider_trust,
                            )

                            md = row['match_date']
                            if getattr(md, "tzinfo", None) is None:
                                md_utc = md.tz_localize("UTC")
                            else:
                                md_utc = md.tz_convert("UTC")
                            prediction_ts = md_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

                            prediction_payload = {
                                "timestamp": prediction_ts,
                                "home_team": h_name,
                                "away_team": a_name,
                                "home_prob": p_home,
                                "draw_prob": p_draw,
                                "away_prob": p_away,
                                "home_xg": mu_h,
                                "away_xg": mu_a,
                                "best_bet_market": best_market,
                                "best_bet_selection": best_selection,
                                "best_bet_odds": actual_odds,
                                "best_bet_ev": ev_edge,
                                "confidence": best_prob,
                                "kelly_percentage": kelly_stake,
                                "over_2_5_prob": p_over_25,
                                "btts_prob": p_btts_yes,
                            }
                            value_bet_payload = None
                            if ev_edge > 0.03:
                                value_bet_payload = {
                                    "home_team": h_name,
                                    "away_team": a_name,
                                    "market": best_market,
                                    "selection": best_selection,
                                    "odds": actual_odds,
                                    "our_probability": best_prob,
                                    "ev": ev_edge,
                                    "kelly_percentage": kelly_stake,
                                    "status": "active",
                                }

                            def a5_conn_factory():
                                return psycopg.connect(a5_dsn, autocommit=False)

                            # A5-T3 (owner-directed): classify the pipeline's own
                            # result evidence before the write path. Never
                            # manufactures a verification signal - any missing
                            # or failing evidence classifies 'unverified', and
                            # the allocator gate fails closed BEFORE any
                            # allocation (Matrix #10): no counter advance, no
                            # rows, no dependent value-bet allocation.
                            provider_outcome, failed_evidence = classify_provider_trust(
                                str(db_match_id), prediction_payload
                            )

                            a5_attempt = True
                            a5_res = persist_prediction(
                                conn_factory=a5_conn_factory,
                                prediction=prediction_payload,
                                match={"fixture_event_id": str(db_match_id), "match_id": db_match_id},
                                best_bet_id=db_match_id,
                                value_bet_payload=value_bet_payload,
                                provider_outcome=provider_outcome,
                            )
                            if a5_res.action == "persist":
                                a5_stats["persist"] += 1
                                a5_ref = a5_res.accepted_snapshot_ref
                                a5_hash16 = ((a5_ref.content_hash if a5_ref else "") or "")[:16]
                                logger.info(
                                    f"A5 persist committed: fixture={db_match_id} "
                                    f"prediction_id={a5_res.prediction_id} "
                                    f"snapshot_id={a5_res.snapshot_id} "
                                    f"ref={a5_ref.lineage if a5_ref else '?'}:v{a5_ref.version if a5_ref else '?'} "
                                    f"content_hash16={a5_hash16} "
                                    f"value_bet={'yes' if a5_res.value_bet_row_id else 'no'}"
                                )
                            elif a5_res.action == "noop":
                                a5_stats["noop"] += 1
                                a5_ref = a5_res.accepted_snapshot_ref
                                a5_hash16 = ((a5_ref.content_hash if a5_ref else "") or "")[:16]
                                logger.info(
                                    f"A5 duplicate detected (no-op, counter unchanged): fixture={db_match_id} "
                                    f"existing snapshot_id={a5_res.snapshot_id} "
                                    f"ref={a5_ref.lineage if a5_ref else '?'}:v{a5_ref.version if a5_ref else '?'} "
                                    f"content_hash16={a5_hash16}"
                                )
                            else:
                                a5_stats["rejected"] += 1
                                evidence = f" failed_evidence={','.join(failed_evidence)}" if failed_evidence else ""
                                logger.error(
                                    f"A5 persist rejected (no write, fail-closed): fixture={db_match_id} "
                                    f"snapshot_id={a5_res.snapshot_id} reason={a5_res.failure_reason}{evidence}"
                                )
                        else:
                            # Legacy independent-write path (pre-A5).
                            # Insert full multi-market probability payload
                            pred_res = supabase.table("predictions").insert({
                                "match_id": db_match_id,
                                "home_team": h_name,
                                "away_team": a_name,
                                "home_prob": p_home,
                                "draw_prob": p_draw,
                                "away_prob": p_away,
                                "home_xg": mu_h,
                                "away_xg": mu_a,
                                "confidence": best_prob,
                                "best_bet_market": best_market,
                                "best_bet_selection": best_selection,
                                "best_bet_odds": actual_odds,
                                "kelly_percentage": kelly_stake,
                                "over_2_5_prob": p_over_25,
                                "btts_prob": p_btts_yes,
                                "created_at": datetime.now(timezone.utc).isoformat()
                            }).execute()

                            if ev_edge > 0.03 and pred_res.data:
                                supabase.table("value_bets").insert({
                                    "prediction_id": pred_res.data[0]['id'], "match_id": db_match_id,
                                    "home_team": h_name, "away_team": a_name,
                                    "market": best_market, "selection": best_selection,
                                    "odds": actual_odds, "ev": ev_edge,
                                    "kelly_percentage": kelly_stake,
                                    "status": "active",
                                    "created_at": datetime.now(timezone.utc).isoformat()
                                }).execute()
                except Exception as fixture_error:
                    # D8.5: classify the fixture failure by A5 involvement so the
                    # cron log is grep-able and the A5 transaction outcome is explicit.
                    if a5_attempt:
                        a5_stats["fixture_errors"] += 1
                        logger.error(
                            f"⚠️ A5 fixture failure (whole-transaction path; ledger "
                            f"allocation A+B rolled back with C per A5-D7): "
                            f"{league} | {locals().get('h_name', '?')} vs {locals().get('a_name', '?')}: {fixture_error}"
                        )
                    else:
                        logger.error(
                            f"⚠️ Fixture sync warning ({league} | {locals().get('h_name', '?')} vs {locals().get('a_name', '?')}): {fixture_error}"
                        )
                    continue

        except Exception as e:
            logger.error(f"⚠️ League sync interruption loop warning ({league}): {str(e)}")
            continue

    # D8.5: A5 cycle outcome is part of the verifiable operational state —
    # one summary line per nightly run (absent/zero in legacy mode).
    if a5_enabled:
        logger.info(
            "A5 cycle summary: "
            f"persist={a5_stats['persist']} noop={a5_stats['noop']} "
            f"rejected={a5_stats['rejected']} fixture_errors={a5_stats['fixture_errors']} "
            f"mode=a5"
        )
        if a5_stats["rejected"] > 0 or a5_stats["fixture_errors"] > 0:
            logger.warning(
                "A5 cycle completed with non-clean outcomes; review "
                f"rejected={a5_stats['rejected']} fixture_errors={a5_stats['fixture_errors']} "
                "against the D8.8 scenario matrix before the next run."
            )
    else:
        logger.info("A5 cycle summary: mode=legacy (A5 path skipped; counters untouched)")

    logger.info("✅ All Multiple Betting Markets Processed and Synced!")

if __name__ == "__main__":
    run_pipeline()
