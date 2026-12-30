import os
import json
import argparse
import logging
from supabase import create_client, Client

from env_guard import require_destructive_approval
from backup_manager import A5_TABLES, A5_CANONICAL_LINEAGES, CORE_TABLES

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("restore_backup")

SUPPORTED_ENGINE_VERSIONS = {"v2.0-free-backup", "v3.0-a5-aware"}

# Initialize client from environment parameters
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


class BackupValidationError(Exception):
    """Payload failed validation BEFORE any destructive step (fail closed)."""


class RestoreIntegrityError(Exception):
    """Post-restore verification failed: target state is INCOMPLETE."""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_backup_payload(backup_data: dict) -> None:
    """Validate the full payload BEFORE anything destructive happens.

    Raises BackupValidationError (with a specific reason) on any violation, so
    a corrupt/tampered/incompatible snapshot can never reach the delete step.
    """
    if not isinstance(backup_data, dict):
        raise BackupValidationError("payload root is not an object")

    metadata = backup_data.get("metadata") or {}
    engine = metadata.get("engine_version")
    if engine not in SUPPORTED_ENGINE_VERSIONS:
        raise BackupValidationError(
            f"unsupported engine_version {engine!r}; supported: {sorted(SUPPORTED_ENGINE_VERSIONS)}"
        )
    if not metadata.get("snapshot_time_utc"):
        raise BackupValidationError("metadata.snapshot_time_utc missing")

    tables = backup_data.get("tables")
    if not isinstance(tables, dict):
        raise BackupValidationError("tables section missing or not an object")

    # Core tables are mandatory in every supported engine version.
    for name in CORE_TABLES:
        if tables.get(name) is None:
            raise BackupValidationError(f"core table {name!r} missing from backup")
        if not isinstance(tables[name], list):
            raise BackupValidationError(f"core table {name!r} is not a list of rows")

    a5_metadata = metadata.get("a5")
    a5_tables = {name: tables.get(name) for name in A5_TABLES}
    has_a5_data = any(isinstance(v, list) for v in a5_tables.values())

    if engine == "v3.0-a5-aware":
        # v3 must declare its A5 state; the declaration must match the rows.
        # A5 state is ALL-OR-NOTHING: declared true requires BOTH tables' data.
        if not isinstance(a5_metadata, dict):
            raise BackupValidationError("v3 payload missing metadata.a5 declaration")
        declared = a5_metadata.get("available")
        missing = [n for n in A5_TABLES if not isinstance(a5_tables.get(n), list)]
        if declared is True and missing:
            raise BackupValidationError(
                f"metadata.a5.available=true but A5 tables {missing} have no row data "
                "(A5 state is all-or-nothing)"
            )
        if declared is False and has_a5_data:
            raise BackupValidationError(
                "metadata.a5.available=false but A5 row data present"
            )
        for name, rows in a5_tables.items():
            if rows is None:
                continue  # declared unavailable: nothing to validate/restore
            _validate_a5_table_rows(name, rows)
        if isinstance(a5_tables.get("version_counters"), list) \
                and isinstance(a5_tables.get("snapshot_versions"), list):
            _validate_a5_lineage_refint(a5_tables["version_counters"],
                                        a5_tables["snapshot_versions"])
    elif has_a5_data:
        # v2 never carried A5 data; if it somehow does, refuse rather than guess.
        raise BackupValidationError(
            "v2 payload contains A5 row data; refusing to mix engines"
        )


def _validate_a5_table_rows(name: str, rows: list) -> None:
    if name == "version_counters":
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise BackupValidationError(f"version_counters row is not an object: {row!r}")
            lineage = row.get("lineage")
            version = row.get("version")
            if lineage not in A5_CANONICAL_LINEAGES:
                raise BackupValidationError(
                    f"version_counters row with non-canonical lineage {lineage!r}"
                )
            if not _is_int(version) or version < 0:
                raise BackupValidationError(
                    f"version_counters row with invalid version {version!r} "
                    f"(lineage={lineage!r})"
                )
            if lineage in seen:
                raise BackupValidationError(
                    f"duplicate version_counters lineage {lineage!r} in payload"
                )
            seen.add(lineage)
    elif name == "snapshot_versions":
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise BackupValidationError(f"snapshot_versions row is not an object: {row!r}")
            lineage = row.get("lineage")
            version = row.get("version")
            snapshot_id = row.get("snapshot_id")
            content_hash = row.get("content_hash")
            contract = row.get("contract_version")
            if lineage not in A5_CANONICAL_LINEAGES:
                raise BackupValidationError(
                    f"snapshot_versions row with non-canonical lineage {lineage!r}"
                )
            if not _is_int(version) or version < 1:
                raise BackupValidationError(
                    f"snapshot_versions row with invalid version {version!r}"
                )
            if not isinstance(snapshot_id, str) or not snapshot_id.strip():
                raise BackupValidationError("snapshot_versions row with empty snapshot_id")
            if not isinstance(content_hash, str) or not content_hash.strip():
                raise BackupValidationError("snapshot_versions row with empty content_hash")
            if contract != "1.0.0":
                raise BackupValidationError(
                    f"snapshot_versions row with contract_version {contract!r} (expected '1.0.0')"
                )
            # A5-D5 identity isolation: prefix must match lineage.
            if lineage == "prediction_snapshot" and not snapshot_id.startswith("pred-"):
                raise BackupValidationError(
                    f"snapshot_id {snapshot_id!r} prefix mismatch for prediction_snapshot"
                )
            if lineage == "model_value_bet_snapshot" and not snapshot_id.startswith("vb-"):
                raise BackupValidationError(
                    f"snapshot_id {snapshot_id!r} prefix mismatch for model_value_bet_snapshot"
                )
            key = (lineage, version)
            if key in seen:
                raise BackupValidationError(
                    f"duplicate (lineage, version) {key} in payload"
                )
            seen.add(key)
    else:  # only A5_TABLES reach here, but stay explicit
        raise BackupValidationError(f"unknown A5 table {name!r}")


def _validate_a5_lineage_refint(counters: list, snapshots: list) -> None:
    """Cross-row referential check: snapshot lineages must exist in counters."""
    counter_lineages = {r.get("lineage") for r in counters if isinstance(r, dict)}
    for row in snapshots:
        if row.get("lineage") not in counter_lineages:
            raise BackupValidationError(
                f"snapshot_versions lineage {row.get('lineage')!r} has no "
                f"version_counters row in the same payload (FK violation in snapshot)"
            )


def _table_count(client, table: str) -> int:
    resp = client.table(table).select("id", count="exact").limit(1).execute()
    return resp.count if resp.count is not None else len(resp.data or [])


def list_available_backups():
    """Queries the secure backup storage bucket and displays all available snapshots."""
    try:
        files = supabase.storage.from_("database-backups").list()
        if not files:
            logger.info("📁 No snapshot files found in the 'database-backups' bucket.")
            return []

        logger.info("\n===========================================")
        logger.info("       AVAILABLE DATABASE SNAPSHOTS        ")
        logger.info("===========================================")
        for idx, file in enumerate(files):
            # Exclude folder placeholders if any exist
            if file['name'] != '.emptyFolderPlaceholder':
                size_kb = file['metadata'].get('size', 0) / 1024
                logger.info(f"[{idx}] {file['name']} ({size_kb:.2f} KB) - Created: {file['created_at']}")
        logger.info("===========================================\n")
        return files
    except Exception as e:
        logger.error(f"❌ Failed to fetch bucket storage tree: {str(e)}")
        return []


def restore_database_snapshot(filename: str):
    """Downloads a historical backup and overwrites production tables while handling foreign keys.

    D8.4 changes (fail closed, verify after):
      1. The FULL payload is validated BEFORE any delete/insert (no partial
         destructive work on a corrupt or tampered snapshot).
      2. A5 state (version_counters / snapshot_versions) is restored in FK
         order AFTER the core tables, only when the validated payload carries it.
      3. After restore, every restored table's live row count is verified
         against the payload; any mismatch raises RestoreIntegrityError and the
         function reports the state as INCOMPLETE (no silent success).
    """
    require_destructive_approval("restore")
    logger.info(f"🔄 Downloading snapshot archive file from storage: {filename}")

    try:
        # 1. Download + PARSE (non-destructive) before doing anything else.
        file_bytes = supabase.storage.from_("database-backups").download(filename)
        try:
            backup_data = json.loads(file_bytes.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as e:
            raise BackupValidationError(f"payload is not valid JSON: {e}") from e

        # 2. Validate the whole payload first (fail closed pre-destruction).
        try:
            validate_backup_payload(backup_data)
        except BackupValidationError as e:
            logger.error(f"🛑 Backup validation FAILED before any destructive step: {e}")
            raise
        logger.info("✅ Payload validated (engine, core tables, A5 state, referential checks).")

        tables = backup_data["tables"]
        has_a5 = all(isinstance(tables.get(name), list) for name in A5_TABLES)

        logger.warning("⚠️ CRITICAL OPERATION: Wiping active tables...")

        # 3. Delete core tables in strict REVERSE hierarchical order.
        supabase.table("value_bets").delete().neq("id", "0").execute()
        supabase.table("predictions").delete().neq("id", "0").execute()
        supabase.table("matches").delete().neq("id", 0).execute()
        supabase.table("teams").delete().neq("id", "0").execute()

        # A5 tables have no FK to the core tables (and vice versa), so their
        # wipe happens independently, only when the payload restores them.
        if has_a5:
            # snapshots reference counters (ON DELETE RESTRICT): child first.
            supabase.table("snapshot_versions").delete().neq("lineage", "__none__").execute()
            supabase.table("version_counters").delete().neq("lineage", "__none__").execute()
            logger.info("🧹 A5 state cleared (snapshot_versions, then version_counters).")

        # 4. Re-populate core in strict TOP-DOWN order.
        for name, label in (("teams", "teams"), ("matches", "matches"),
                            ("predictions", "predictions"), ("value_bets", "value bets")):
            if tables.get(name):
                logger.info(f"🧬 Restoring {len(tables[name])} {label}...")
                supabase.table(name).insert(tables[name]).execute()
            else:
                logger.info(f"🧬 {label}: empty in snapshot; skipping insert.")

        # 5. A5 re-population in FK order (counters first, snapshots second),
        #    matching the A5-D3/A5-D5 contract (counters exist before snapshots).
        if has_a5:
            counters = tables["version_counters"]
            snapshots = tables["snapshot_versions"]
            if counters:
                logger.info(f"🧬 Restoring {len(counters)} version_counters rows...")
                supabase.table("version_counters").insert(counters).execute()
            if snapshots:
                logger.info(f"🧬 Restoring {len(snapshots)} snapshot_versions rows...")
                supabase.table("snapshot_versions").insert(snapshots).execute()
            logger.info("✅ A5 allocator state restored (counters -> snapshots, FK order).")

        # 6. POST-RESTORE VERIFICATION: live counts must match the payload.
        restored = [name for name in CORE_TABLES if tables.get(name) is not None]
        if has_a5:
            restored += [name for name in A5_TABLES if tables.get(name) is not None]
        live_counts = {name: _table_count(supabase, name) for name in restored}
        mismatches = {name: (len(tables[name]), live_counts[name])
                      for name in restored
                      if len(tables[name]) != live_counts[name]}
        if mismatches:
            detail = ", ".join(f"{n}: expected={exp} live={live}"
                               for n, (exp, live) in mismatches.items())
            raise RestoreIntegrityError(
                f"POST-RESTORE VERIFICATION FAILED (counts): {detail}. "
                "Live row counts do not match the snapshot."
            )
        verified_summary = {n: live_counts[n] for n in restored}
        logger.info(f"✅ POST-RESTORE VERIFICATION PASSED: {verified_summary}.")

        snapshot_time = backup_data.get("metadata", {}).get("snapshot_time_utc", "unknown")
        logger.info(f"🎉 SYSTEM SUCCESS: Database rolled back to state archive date: {snapshot_time}")
        return True

    except (BackupValidationError, RestoreIntegrityError):
        raise
    except Exception as e:
        logger.error(f"❌ Restoration routine aborted due to critical error: {str(e)}")
        logger.error("🚨 DATABASE STATE MAY BE INCOMPLETE. Check Supabase Dashboard immediately.")
        return False


if __name__ == "__main__":
    # Setup CLI terminal arguments parsing
    parser = argparse.ArgumentParser(description="FootyEdge AI Database Rollback & Restoration Tool")
    parser.add_argument("--file", type=str, help="The exact name of the backup JSON file inside the storage bucket")
    parser.add_argument("--list", action="store_true", help="List all available backups inside the secure bucket")
    args = parser.parse_args()

    if args.list or not args.file:
        list_available_backups()
        logger.info("💡 Run the script again with: python restore_backup.py --file [FILENAME]")
    else:
        confirm = input(f"❗ Are you absolutely sure you want to overwrite all live tables with '{args.file}'? (yes/no): ")
        if confirm.lower() == 'yes':
            try:
                restore_database_snapshot(args.file)
            except (BackupValidationError, RestoreIntegrityError) as e:
                logger.error(f"🛑 Restoration refused/interrupted: {e}")
                raise SystemExit(1)
        else:
            logger.info("🛑 Operation cancelled. No tables were modified.")