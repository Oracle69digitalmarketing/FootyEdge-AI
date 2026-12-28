import sqlite3
import json
import uuid
import math
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

_PROB_ROUND = 6
_ODDS_ROUND = 4
_STAKE_MULT = 100
LEDGER_STATUSES = ("pending", "won", "lost", "void")
DEFAULT_BANKROLL_CENTS = 100000

class DuplicateError(Exception):
    pass

class LedgerDB:
    def __init__(self, db_path=None, bankroll_cents=None):
        if db_path is None:
            db_path = "/tmp/footyedge_ledger_" + uuid.uuid4().hex[:8] + ".db"
        self._db_path = db_path
        self._bankroll_cents = bankroll_cents or DEFAULT_BANKROLL_CENTS
        self._connections = 0
        self._conn = sqlite3.connect(self._db_path)
        self._conn.execute("CREATE TABLE IF NOT EXISTS ledger (id TEXT PRIMARY KEY, fixture_event_id TEXT NOT NULL, competition TEXT, home_team_id TEXT, away_team_id TEXT, kickoff_utc TEXT NOT NULL, prediction_timestamp_utc TEXT NOT NULL, market TEXT NOT NULL, selection TEXT NOT NULL, model_probability REAL NOT NULL, decimal_odds REAL NOT NULL, bookmaker_source TEXT, odds_retrieval_timestamp_utc TEXT NOT NULL, implied_probability REAL, market_overround REAL, proposed_stake_cents INTEGER NOT NULL, bankroll_reference TEXT, status TEXT NOT NULL DEFAULT 'pending', settlement_timestamp_utc TEXT, net_profit_loss_cents INTEGER NOT NULL DEFAULT 0, data_provenance TEXT DEFAULT 'simulated', missing_data_flags TEXT DEFAULT '', model_version TEXT DEFAULT 'unknown', observation_window TEXT DEFAULT 'unknown')")
        self._conn.execute("CREATE TABLE IF NOT EXISTS ledger_settings (key TEXT PRIMARY KEY, value INTEGER)")
        self._conn.execute("INSERT OR IGNORE INTO ledger_settings (key, value) VALUES ('peak_bankroll_cents', ?)", (DEFAULT_BANKROLL_CENTS,))
        self._conn.execute("INSERT OR IGNORE INTO ledger_settings (key, value) VALUES ('max_exposure_cents', ?)", (None,))
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_fixture ON ledger(fixture_event_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_status ON ledger(status)")
        self._conn.commit()
        self._connections += 1

    @property
    def bankroll_cents(self):
        return self._bankroll_cents

    @property
    def bankroll_dollars(self):
        return self._bankroll_cents / _STAKE_MULT

    @property
    def current_bankroll_cents(self):
        total_pl = self._conn.execute("SELECT SUM(net_profit_loss_cents) FROM ledger WHERE status IN ('won', 'lost', 'void')").fetchone()[0]
        return self._bankroll_cents + (total_pl if total_pl else 0)

    @property
    def peak_bankroll_cents(self):
        result = self._conn.execute("SELECT value FROM ledger_settings WHERE key = 'peak_bankroll_cents'").fetchone()
        if result:
            return result[0]
        return self._bankroll_cents

    @property
    def max_exposure_cents(self):
        result = self._conn.execute("SELECT value FROM ledger_settings WHERE key = 'max_exposure_cents'").fetchone()
        return result[0] if result and result[0] is not None else None

    @property
    def current_pending_exposure_cents(self):
        """Aggregate stake (cents) of recommendations still 'pending'.

        Mirrors the exact query the atomic exposure gate uses inside
        record_recommendation (SUM of proposed_stake_cents over
        status='pending'); returns 0 when nothing is pending.
        """
        total = self._conn.execute("SELECT SUM(proposed_stake_cents) FROM ledger WHERE status = 'pending'").fetchone()[0]
        return total if total is not None else 0

    def is_duplicate(self, fixture_event_id, market, selection, model_version='unknown', observation_window='unknown', proposed_stake_cents=0):
        row = self._conn.execute("SELECT 1 FROM ledger WHERE fixture_event_id = ? AND market = ? AND selection = ? AND model_version = ? AND observation_window = ? AND proposed_stake_cents = ?", (fixture_event_id, market, selection, model_version, observation_window, proposed_stake_cents)).fetchone()
        return row is not None

    def record_recommendation(self, *, fixture_event_id, competition=None, home_team_id=None, away_team_id=None, kickoff_utc, prediction_timestamp_utc, odds_retrieval_timestamp_utc, market, selection, model_probability, decimal_odds, bookmaker_source=None, model_version='unknown', observation_window='unknown', proposed_stake_cents=0, bankroll_reference=None):
        if not (0 <= model_probability <= 1):
            raise ValueError(f'Invalid model_probability: {model_probability}')
        if decimal_odds <= 0 or decimal_odds > 1000:
            raise ValueError(f'Invalid decimal_odds: {decimal_odds}')
        if proposed_stake_cents < 0:
            raise ValueError(f'Negative stake: {proposed_stake_cents}')
        try:
            datetime.fromisoformat(kickoff_utc.replace('Z', '+00:00'))
            datetime.fromisoformat(prediction_timestamp_utc.replace('Z', '+00:00'))
            datetime.fromisoformat(odds_retrieval_timestamp_utc.replace('Z', '+00:00'))
        except (ValueError, TypeError) as e:
            raise ValueError(f'Invalid timestamp format: {e}')
        try:
            kk = datetime.fromisoformat(kickoff_utc.replace('Z', '+00:00'))
            pp = datetime.fromisoformat(prediction_timestamp_utc.replace('Z', '+00:00'))
            if kk.tzinfo is not None and pp.tzinfo is not None:
                if pp > kk:
                    raise ValueError('prediction_timestamp_utc must not be after kickoff_utc')
            elif kk.tzinfo is None and pp.tzinfo is None:
                if pp > kk:
                    raise ValueError('prediction_timestamp_utc must not be after kickoff_utc')
        except ValueError as e:
            raise e
        imp = round(1.0 / decimal_odds, _PROB_ROUND) if decimal_odds > 0 else None

        # Atomic exposure check + insert using BEGIN IMMEDIATE
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            # Check duplicate within transaction
            if self.is_duplicate(fixture_event_id, market, selection, model_version, observation_window, proposed_stake_cents):
                self._conn.execute("ROLLBACK")
                raise DuplicateError(f'Duplicate recommendation: fixture_event_id={fixture_event_id}, market={market}, selection={selection}')
            # Calculate current pending exposure
            current_exposure = self._conn.execute("SELECT SUM(proposed_stake_cents) FROM ledger WHERE status = 'pending'").fetchone()[0]
            current_exposure = current_exposure if current_exposure else 0
            # Read configured limit
            limit = self.max_exposure_cents
            # If limit is set and would be exceeded, reject
            if limit is not None and current_exposure + proposed_stake_cents > limit:
                self._conn.execute("ROLLBACK")
                raise ValueError(f'Aggregate exposure would exceed configured limit of {limit}c (current pending: {current_exposure}c, proposed: {proposed_stake_cents}c)')
            # Insert the recommendation
            ledger_id = str(uuid.uuid4())
            self._conn.execute("INSERT INTO ledger (id, fixture_event_id, competition, home_team_id, away_team_id, kickoff_utc, prediction_timestamp_utc, market, selection, model_probability, decimal_odds, bookmaker_source, odds_retrieval_timestamp_utc, implied_probability, market_overround, proposed_stake_cents, bankroll_reference, status, settlement_timestamp_utc, net_profit_loss_cents, data_provenance, missing_data_flags, model_version, observation_window) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (ledger_id, fixture_event_id, competition, home_team_id, away_team_id, kickoff_utc, prediction_timestamp_utc, market, selection, model_probability, decimal_odds, bookmaker_source, odds_retrieval_timestamp_utc, imp, None, proposed_stake_cents, bankroll_reference, 'pending', None, 0, 'simulated', '', model_version, observation_window))
            self._conn.execute("COMMIT")
            return ledger_id
        except DuplicateError:
            # Ensure rollback if BEGIN IMMEDIATE succeeded but duplicate detected
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except ValueError:
            # Ensure rollback if exposure limit check failed
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    class DuplicateSettlementError(Exception):
        pass

    def settle(self, ledger_id, status, settlement_ts_utc):
        if status not in LEDGER_STATUSES:
            raise ValueError(f'Invalid status: {status}')
        row = self._conn.execute("SELECT id, proposed_stake_cents, decimal_odds, net_profit_loss_cents, status FROM ledger WHERE id = ?", (ledger_id,)).fetchone()
        if not row:
            raise ValueError(f'Ledger record {ledger_id} not found')
        _id, _stake_cents, _odds, _current_pl, _current_status = row
        if _current_status in ('won', 'lost', 'void'):
            raise self.DuplicateSettlementError(f'Record {ledger_id} is already in terminal state')
        if status == 'won':
            profit_cents = round(_stake_cents * (_odds - 1))
        elif status == 'lost':
            profit_cents = -_stake_cents
        elif status == 'void':
            profit_cents = 0
        self._conn.execute("UPDATE ledger SET status = ?, settlement_timestamp_utc = ?, net_profit_loss_cents = ? WHERE id = ?", (status, settlement_ts_utc, profit_cents, ledger_id))
        # Update peak bankroll
        new_peak = self.current_bankroll_cents
        existing = self._conn.execute("SELECT value FROM ledger_settings WHERE key = 'peak_bankroll_cents'").fetchone()
        if existing:
            new_peak = max(new_peak, existing[0])
        self._conn.execute("UPDATE ledger_settings SET value = ? WHERE key = 'peak_bankroll_cents'", (new_peak,))
        self._conn.commit()
        return {'ledger_id': ledger_id, 'status': status, 'net_profit_loss_cents': profit_cents, 'settlement_timestamp_utc': settlement_ts_utc}

    def get_pending(self):
        rows = self._conn.execute("SELECT id, fixture_event_id, market, selection, model_probability, decimal_odds, proposed_stake_cents, data_provenance, missing_data_flags FROM ledger WHERE status = 'pending'").fetchall()
        result = []
        for r in rows:
            result.append({'id': r[0], 'fixture_event_id': r[1], 'market': r[2], 'selection': r[3], 'model_probability': r[4], 'decimal_odds': r[5], 'proposed_stake_cents': r[6], 'data_provenance': r[7], 'missing_data_flags': r[8]})
        return result

    def get_by_status(self, status):
        if status not in LEDGER_STATUSES:
            raise ValueError(f'Invalid status: {status}')
        rows = self._conn.execute("SELECT id, fixture_event_id, market, selection, net_profit_loss_cents, settlement_timestamp_utc, model_probability, decimal_odds, proposed_stake_cents FROM ledger WHERE status = ?", (status,)).fetchall()
        result = []
        for r in rows:
            result.append({'id': r[0], 'fixture_event_id': r[1], 'market': r[2], 'selection': r[3], 'net_profit_loss_cents': r[4], 'settlement_timestamp_utc': r[5], 'model_probability': r[6], 'decimal_odds': r[7], 'proposed_stake_cents': r[8]})
        return result

    def get_stats(self):
        n_pending = self._conn.execute("SELECT COUNT(*) FROM ledger WHERE status = 'pending'").fetchone()[0]
        n_won = self._conn.execute("SELECT COUNT(*) FROM ledger WHERE status = 'won'").fetchone()[0]
        n_lost = self._conn.execute("SELECT COUNT(*) FROM ledger WHERE status = 'lost'").fetchone()[0]
        n_void = self._conn.execute("SELECT COUNT(*) FROM ledger WHERE status = 'void'").fetchone()[0]
        total_pl = self._conn.execute("SELECT SUM(net_profit_loss_cents) FROM ledger WHERE status IN ('won', 'lost', 'void')").fetchone()[0]
        return {'n_pending': n_pending, 'n_won': n_won, 'n_lost': n_lost, 'n_void': n_void, 'total_profit_loss_cents': total_pl if total_pl else 0}

    def close(self):
        if self._connections > 0:
            self._connections -= 1
        if self._connections == 0:
            self._conn.close()
