import os
import json
import logging
from datetime import datetime, timezone
from supabase import create_client, Client

logger = logging.getLogger("backup_manager")

# ---------------------------------------------------------------------------
# D8.4 — A5 state awareness.
#
# The legacy backup covered teams / matches / predictions / value_bets only.
# A5 allocator state (version_counters, snapshot_versions) was invisible, so a
# restore could roll the business tables back while leaving the allocator
# counters/snapshot history at a NEWER position than the restored business
# rows reference — i.e. the durability story (A5-D8) was incomplete. D8.4
# extends the snapshot to include A5 state, and the restore path validates and
# re-applies it (see restore_backup.py).
#
# The A5 tables are read through the same PostgREST path the other tables use
# (service_role key), which requires migration 008
# (supabase_migrations/008_a5_backup_read_access.sql) to have been applied.
# Until then, an A5 table read fails:
#   - before 006/007 applied  -> "not_applied"        (42P01 / PGRST202/204 / 404)
#   - after 006/007, before 008 -> "permission_denied" (42501 / 403)
# In BOTH cases the core backup still succeeds (fail-soft for A5, fail-hard for
# core); the metadata.a5 block records exactly which state the database was in
# at snapshot time so a restore can reason about it.
# ---------------------------------------------------------------------------

A5_TABLES = ("version_counters", "snapshot_versions")
A5_CANONICAL_LINEAGES = ("prediction_snapshot", "model_value_bet_snapshot")
A5_EXPECTED_MIGRATIONS = (
    "20261229000000_a5_version_counters_and_snapshot_versions",
    "20261229000100_a5_allocator_security_and_transaction",
    "20261229000200_a5_backup_read_access",
)
ENGINE_VERSION = "v3.0-a5-aware"
CORE_TABLES = ("teams", "matches", "predictions", "value_bets")

# Initialize clients using existing environment parameters
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY")
if SUPABASE_URL and SUPABASE_KEY:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
else:
    supabase = None
    print("⚠️ Supabase credentials not set. Backup manager will be disabled.")


def _a5_read_state(exc) -> dict:
    """Classify why an A5 table read failed, into the fixed vocabulary used in
    metadata.a5.tables.<name>.status.  The classify is intentionally
    conservative: anything not clearly 'not_applied' or 'permission_denied'
    is 'error' (restore then refuses to touch A5 state and a human looks)."""
    code = getattr(exc, "code", None)
    message = (getattr(exc, "message", "") or "")
    message_lc = message.lower()
    if code in ("42P01", "42884", "PGRST202", "PGRST204") or \
            "does not exist" in message_lc or "not exposed" in message_lc or \
            "could not find" in message_lc:
        return {"available": False, "status": "not_applied", "detail": message}
    if code in ("42501",) or "permission" in message_lc or \
            "insufficient" in message_lc or "not enough" in message_lc:
        return {"available": False, "status": "permission_denied_no_008", "detail": message}
    return {"available": False, "status": "error", "detail": str(exc)[:400]}


def _fetch_table(client, name: str):
    """Read one table fully. Returns (rows, error_state_or_None).

    A5 tables fail-soft (recorded state, core backup continues); core tables
    fail HARD and is surfaced as an exception by the caller."""
    try:
        rows = client.table(name).select("*").execute().data
        return rows or [], None
    except Exception as e:  # noqa: BLE001 - classified below into a fixed vocabulary
        if name not in A5_TABLES:
            raise
        return None, _a5_read_state(e)


def run_database_backup():
    """
    Automated free-tier database snapshot manager.
    Aggregates table data rows and archives them directly into Supabase Storage.

    D8.4:
      - core tables (teams/matches/predictions/value_bets) are mandatory and
        fail the whole backup on error (unchanged semantics);
      - A5 state (version_counters/snapshot_versions) is included when
        readable via PostgREST with the service_role key, and recorded with an
        explicit status (available / not_applied / permission_denied_no_008 /
        error) when it is not — never silently dropped;
      - payload carries engine_version + metadata.a5 so restore can validate.
    """
    if supabase is None:
        logger.error("❌ Backup disabled: Supabase credentials not set.")
        return False

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    filename = f"footyedge_backup_{timestamp}.json"
    logger.info(f"💾 Initiating secure table archive serialization for: {filename}")

    try:
        tables = {}
        a5_meta = {}

        # 1. Fetch deep copies of the core production tables (fail hard).
        for name in CORE_TABLES:
            rows, err_state = _fetch_table(supabase, name)
            if err_state is not None:
                logger.error(f"❌ Core table {name} read failed: {err_state['detail']}")
                return False
            tables[name] = rows
            logger.info(f"   core:{name:<14} rows={len(rows)}")

        # 2. Fetch A5 state (fail soft, classified).
        a5_available = True
        for name in A5_TABLES:
            rows, err_state = _fetch_table(supabase, name)
            if err_state is None:
                tables[name] = rows
                max_version = max((int(r.get("version", -1)) for r in rows), default=-1)
                a5_meta[name] = {"available": True, "status": "available",
                                 "rows": len(rows), "max_version": max_version}
                logger.info(f"   a5:{name:<18} rows={len(rows)} max_version={max_version}")
            else:
                a5_available = False
                a5_meta[name] = err_state
                tables[name] = None
                if err_state["status"] == "not_applied":
                    logger.warning(
                        f"⚠️ A5 table {name} not applied yet; backing up core only. "
                        "Apply supabase_migrations/006–007 (managed 20261229000000/0100) "
                        "for A5 durability."
                    )
                elif err_state["status"] == "permission_denied_no_008":
                    logger.warning(
                        f"⚠️ A5 table {name} exists but service_role cannot read it; "
                        "apply supabase_migrations/008 (managed 20261229000200) to "
                        "include A5 state in the backup."
                    )
                else:
                    logger.error(f"❌ A5 table {name} unexpectedly unavailable: {err_state['detail']}")

        # A5 restore is ALL-OR-NOTHING (counters and snapshot history form one
        # allocator state; half of it is inconsistent). A partial capture therefore
        # degrades to a core-only snapshot — never a half-A5 snapshot.
        if not a5_available:
            for name in A5_TABLES:
                if tables.get(name) is not None:
                    tables[name] = None
                    logger.warning(
                        f"⚠️ Dropped partially-captured A5 table {name} from payload "
                        "(A5 state is restored all-or-nothing)."
                    )

        # 3. Package snapshot (core mandatory + A5 when available).
        backup_payload = {
            "metadata": {
                "snapshot_time_utc": datetime.now(timezone.utc).isoformat(),
                "engine_version": ENGINE_VERSION,
                "a5": {
                    "available": a5_available,
                    "expected_migrations": list(A5_EXPECTED_MIGRATIONS),
                    "tables": a5_meta,
                },
            },
            "tables": tables,
        }

        json_data = json.dumps(backup_payload, indent=2, default=str).encode("utf-8")

        # 4. Securely upload to the private backup bucket.
        response = supabase.storage.from_("database-backups").upload(
            path=filename,
            file=json_data,
            file_options={"content-type": "application/json"}
        )

        core_summary = {n: len(tables[n]) for n in CORE_TABLES}
        logger.info(f"✅ Database backup uploaded: {filename} "
                    f"(core={core_summary} a5_available={a5_available})")
        return True

    except Exception as e:  # fail hard, never upload a partial/partial-A5 payload
        logger.error(f"❌ Automated database backup routine failed: {str(e)}")
        return False


if __name__ == "__main__":
    run_database_backup()