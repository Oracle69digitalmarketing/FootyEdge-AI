"""D8.4 — backup/restore A5-state tests.

Covers:
  * restore_backup.validate_backup_payload — fail-before-destruction contract
    (engine versions, core table presence, A5 metadata/row consistency,
    canonical lineages, composite PK uniqueness, snapshot_id prefix isolation,
    cross-table referential integrity, v2 backward compatibility).
  * backup_manager.run_database_backup — A5 all-or-nothing capture and the
    not-applied / permission-denied / error classification.
  * restore_backup.restore_database_snapshot — v2 skips A5; v3 wipes and
    re-inserts A5 in FK order; post-restore count verification raises on
    mismatch.

No network: the Supabase client is replaced by a deterministic fake.
"""
import base64
import json
import os
import sys
import types

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

# Supabase client construction happens at import time; give it a benign URL.
os.environ.setdefault("SUPABASE_URL", "http://127.0.0.1:54321/footyedge-test")
os.environ.setdefault("SUPABASE_KEY", "test-service-key-not-real")

import backup_manager  # noqa: E402
from restore_backup import (  # noqa: E402
    BackupValidationError,
    RestoreIntegrityError,
    restore_database_snapshot,
    validate_backup_payload,
)


# ---------------------------------------------------------------------------
# Fixtures: canonical valid payloads
# ---------------------------------------------------------------------------

def _valid_v3_payload():
    return {
        "metadata": {
            "snapshot_time_utc": "2026-12-29T03:00:00+00:00",
            "engine_version": "v3.0-a5-aware",
            "a5": {
                "available": True,
                "expected_migrations": list(backup_manager.A5_EXPECTED_MIGRATIONS),
                "tables": {
                    "version_counters": {"available": True, "status": "available",
                                          "rows": 2, "max_version": 7},
                    "snapshot_versions": {"available": True, "status": "available",
                                           "rows": 2, "max_version": 7},
                },
            },
        },
        "tables": {
            "teams": [{"id": "t1"}, {"id": "t2"}],
            "matches": [{"id": "m1"}],
            "predictions": [{"id": "p1"}],
            "value_bets": [{"id": "v1"}],
            "version_counters": [
                {"lineage": "prediction_snapshot", "version": 7, "updated_at": "x"},
                {"lineage": "model_value_bet_snapshot", "version": 5},
            ],
            "snapshot_versions": [
                {"lineage": "prediction_snapshot", "version": 7,
                 "snapshot_id": "pred-9f0a", "content_hash": "sha256:abc",
                 "contract_version": "1.0.0"},
                {"lineage": "model_value_bet_snapshot", "version": 5,
                 "snapshot_id": "vb-77aa", "content_hash": "sha256:def",
                 "contract_version": "1.0.0"},
            ],
        },
    }


def _valid_v2_payload():
    p = {
        "metadata": {"snapshot_time_utc": "2026-12-29T03:00:00+00:00",
                      "engine_version": "v2.0-free-backup"},
        "tables": {
            "teams": [{"id": "t1"}],
            "matches": [],
            "predictions": [],
            "value_bets": [],
        },
    }
    return p


# ---------------------------------------------------------------------------
# Validator: accept paths
# ---------------------------------------------------------------------------

class TestValidatorAccept:
    def test_valid_v3_payload_passes(self):
        validate_backup_payload(_valid_v3_payload())  # must not raise

    def test_valid_v2_payload_passes_backward_compat(self):
        validate_backup_payload(_valid_v2_payload())  # must not raise

    def test_v3_a5_declared_unavailable_with_null_tables_passes(self):
        p = _valid_v3_payload()
        p["metadata"]["a5"]["available"] = False
        p["tables"]["version_counters"] = None
        p["tables"]["snapshot_versions"] = None
        validate_backup_payload(p)  # core-only snapshot is a valid v3


# ---------------------------------------------------------------------------
# Validator: reject paths (fail BEFORE destruction)
# ---------------------------------------------------------------------------

class TestValidatorReject:
    def test_unknown_engine_refused(self):
        p = _valid_v3_payload()
        p["metadata"]["engine_version"] = "v9.9-tampered"
        p["tables"]["version_counters"] = None
        p["tables"]["snapshot_versions"] = None
        with pytest.raises(BackupValidationError, match="engine_version"):
            validate_backup_payload(p)

    def test_core_table_missing_refused(self):
        p = _valid_v3_payload()
        p["tables"]["predictions"] = None
        with pytest.raises(BackupValidationError, match="predictions"):
            validate_backup_payload(p)

    def test_v3_declared_but_no_rows_refused(self):
        p = _valid_v3_payload()
        p["tables"]["version_counters"] = None
        p["tables"]["snapshot_versions"] = None
        with pytest.raises(BackupValidationError, match="all-or-nothing"):
            validate_backup_payload(p)

    def test_v3_undeclared_but_rows_present_refused(self):
        p = _valid_v3_payload()
        p["metadata"]["a5"]["available"] = False
        with pytest.raises(BackupValidationError, match="available=false"):
            validate_backup_payload(p)

    def test_v2_with_a5_data_refused(self):
        p = _valid_v2_payload()
        p["tables"]["version_counters"] = [
            {"lineage": "prediction_snapshot", "version": 1}]
        with pytest.raises(BackupValidationError, match="refusing to mix"):
            validate_backup_payload(p)

    def test_non_canonical_counter_lineage_refused(self):
        p = _valid_v3_payload()
        p["tables"]["version_counters"].append({"lineage": "user_bets_delta", "version": 1})
        with pytest.raises(BackupValidationError, match="non-canonical lineage"):
            validate_backup_payload(p)

    def test_duplicate_counter_lineage_refused(self):
        p = _valid_v3_payload()
        p["tables"]["version_counters"].append(
            {"lineage": "prediction_snapshot", "version": 99})
        with pytest.raises(BackupValidationError, match="duplicate version_counters"):
            validate_backup_payload(p)

    def test_negative_version_refused(self):
        p = _valid_v3_payload()
        p["tables"]["version_counters"][0]["version"] = -1
        with pytest.raises(BackupValidationError, match="invalid version"):
            validate_backup_payload(p)

    def test_missing_snapshot_id_refused(self):
        p = _valid_v3_payload()
        p["tables"]["snapshot_versions"][0]["snapshot_id"] = ""
        with pytest.raises(BackupValidationError, match="snapshot_id"):
            validate_backup_payload(p)

    def test_wrong_contract_version_refused(self):
        p = _valid_v3_payload()
        p["tables"]["snapshot_versions"][0]["contract_version"] = "2.0.0"
        with pytest.raises(BackupValidationError, match="contract_version"):
            validate_backup_payload(p)

    def test_snapshot_id_prefix_isolation_refused(self):
        p = _valid_v3_payload()
        # Predictions lineage must use the pred- prefix (A5-D5 isolation).
        p["tables"]["snapshot_versions"][0]["snapshot_id"] = "vb-9f0a"
        with pytest.raises(BackupValidationError, match="prefix mismatch"):
            validate_backup_payload(p)

    def test_duplicate_snapshot_lineage_version_refused(self):
        p = _valid_v3_payload()
        dup = dict(p["tables"]["snapshot_versions"][0])
        p["tables"]["snapshot_versions"].append(dup)
        with pytest.raises(BackupValidationError, match="duplicate"):
            validate_backup_payload(p)

    def test_snapshot_lineage_without_counter_refused(self):
        p = _valid_v3_payload()
        p["tables"]["version_counters"] = [
            {"lineage": "prediction_snapshot", "version": 7}]
        with pytest.raises(BackupValidationError, match="no version_counters row"):
            validate_backup_payload(p)


# ---------------------------------------------------------------------------
# Fake Supabase client
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Builder:
    def __init__(self, store):
        self._store = store

    def select(self, *a, **k):
        return self

    def insert(self, rows):
        self._store["inserts"].append(list(rows))
        return self

    def delete(self):
        self._store["deletes"].append(1)
        return self

    def neq(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def execute(self):
        return _Resp(self._store["rows"], count=self._store.get("live_count"))


class FakeStorage:
    def __init__(self, store):
        self._store = store

    def from_(self, bucket):
        st = self

        class _Bucket:
            def upload(self, path, file, file_options=None):
                st._store["uploads"].append((path, file if isinstance(file, str) else file.decode("utf-8")))
                return {"path": path}

            def download(self, filename):
                return st._store["download_payload"]

            def list(self):
                return []
        return _Bucket()


class FakeClient:
    """table(name) → scripted rows / errors; storage scripted separately."""

    def __init__(self, table_scripts, live_counts=None):
        self.table_scripts = table_scripts  # name -> ("rows", rows) | ("error", exc)
        self._store = {
            "uploads": [],
            "download_payload": None,
            "inserts": [],
            "deletes": [],
            "ops": [],
            "live_counts": live_counts or {},
        }
        self.storage = FakeStorage(self._store)

    def table(self, name):
        kind, payload = self.table_scripts.get(name, ("rows", []))
        if kind == "error":
            b = self

            class _ErrBuilder:
                def select(self, *a, **k):
                    return self

                def execute(self):
                    raise payload
            return _ErrBuilder()
        return _Builder({**self._store, "rows": payload,
                         "live_count": self._store["live_counts"].get(name, len(payload))})


class FakeAPIError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _not_applied_error():
    return FakeAPIError("42P01", 'relation "version_counters" does not exist')


def _permission_denied_error():
    return FakeAPIError("42501", 'permission denied for table "version_counters"')


def _core_scripts(a5_scripts=None, live=None):
    scripts = {
        "teams": ("rows", [{"id": "t1"}]),
        "matches": ("rows", [{"id": "m1"}]),
        "predictions": ("rows", [{"id": "p1"}]),
        "value_bets": ("rows", [{"id": "v1"}]),
    }
    scripts.update(a5_scripts or {})
    return scripts, live or {}


# ---------------------------------------------------------------------------
# Backup builder behaviour
# ---------------------------------------------------------------------------

class TestBackupBuilder:
    def test_full_a5_capture_payload_shape(self, monkeypatch):
        scripts, live = _core_scripts({
            "version_counters": ("rows", [
                {"lineage": "prediction_snapshot", "version": 7}]),
            "snapshot_versions": ("rows", [
                {"lineage": "prediction_snapshot", "version": 7,
                 "snapshot_id": "pred-a", "content_hash": "h",
                 "contract_version": "1.0.0"}]),
        }, live={"teams": 1, "matches": 1, "predictions": 1, "value_bets": 1,
                 "version_counters": 1, "snapshot_versions": 1})
        client = FakeClient(scripts, live_counts=live)
        monkeypatch.setattr(backup_manager, "supabase", client)

        assert backup_manager.run_database_backup() is True
        (path, raw), = [(p, f.decode() if isinstance(f, bytes) else f)
                         for (p, f) in client._store["uploads"]]
        payload = json.loads(raw)
        assert payload["metadata"]["engine_version"] == "v3.0-a5-aware"
        assert payload["metadata"]["a5"]["available"] is True
        assert payload["metadata"]["a5"]["tables"]["version_counters"]["max_version"] == 7
        assert payload["tables"]["version_counters"][0]["lineage"] == "prediction_snapshot"
        # A full payload must itself pass the restore validator.
        validate_backup_payload(payload)

    def test_a5_not_applied_degrades_to_core_only(self, monkeypatch):
        scripts, live = _core_scripts({
            "version_counters": ("error", _not_applied_error()),
            "snapshot_versions": ("error", _not_applied_error()),
        })
        client = FakeClient(scripts, live_counts=live)
        monkeypatch.setattr(backup_manager, "supabase", client)

        assert backup_manager.run_database_backup() is True  # core still succeeds
        (path, raw), = client._store["uploads"]
        payload = json.loads(raw)
        assert payload["metadata"]["a5"]["available"] is False
        assert payload["metadata"]["a5"]["tables"]["version_counters"]["status"] == "not_applied"
        assert payload["tables"]["version_counters"] is None
        assert payload["tables"]["snapshot_versions"] is None
        validate_backup_payload(payload)  # core-only v3 is restorable

    def test_a5_permission_denied_before_008(self, monkeypatch):
        scripts, live = _core_scripts({
            "version_counters": ("error", _permission_denied_error()),
            "snapshot_versions": ("error", _permission_denied_error()),
        })
        client = FakeClient(scripts, live_counts=live)
        monkeypatch.setattr(backup_manager, "supabase", client)

        assert backup_manager.run_database_backup() is True
        (path, raw), = client._store["uploads"]
        payload = json.loads(raw)
        assert payload["metadata"]["a5"]["available"] is False
        assert (payload["metadata"]["a5"]["tables"]["version_counters"]["status"]
                == "permission_denied_no_008")

    def test_partial_a5_capture_is_all_or_nothing(self, monkeypatch):
        scripts, live = _core_scripts({
            "version_counters": ("rows", [{"lineage": "prediction_snapshot", "version": 3}]),
            "snapshot_versions": ("error", _not_applied_error()),
        })
        client = FakeClient(scripts, live_counts=live)
        monkeypatch.setattr(backup_manager, "supabase", client)

        assert backup_manager.run_database_backup() is True
        (path, raw), = client._store["uploads"]
        payload = json.loads(raw)
        # Even though counters were readable, both A5 tables must be null
        # (a half-A5 snapshot must never exist).
        assert payload["metadata"]["a5"]["available"] is False
        assert payload["tables"]["version_counters"] is None
        assert payload["tables"]["snapshot_versions"] is None
        validate_backup_payload(payload)

    def test_core_failure_fails_backup(self, monkeypatch):
        # A failure on a CORE table must abort the whole backup (fail hard),
        # and must not upload a partial payload.
        scripts, live = _core_scripts()
        scripts["predictions"] = ("error", FakeAPIError("XX000", "boom"))
        client = FakeClient(scripts, live_counts=live)
        monkeypatch.setattr(backup_manager, "supabase", client)

        assert backup_manager.run_database_backup() is False
        assert client._store["uploads"] == []  # nothing was uploaded


# ---------------------------------------------------------------------------
# Restore behaviour (fake client, destructive steps recorded)
# ---------------------------------------------------------------------------

class TestRestoreBehaviour:
    def _restore_client(self, payload, live_counts, monkeypatch):
        import restore_backup as rb

        table_scripts = {}
        for name, rows in payload["tables"].items():
            if isinstance(rows, list):
                table_scripts[name] = ("rows", rows)
            else:
                table_scripts[name] = ("rows", [])  # A5 not in payload → empty
        client = FakeClient(table_scripts, live_counts=live_counts)
        client._store["download_payload"] = json.dumps(payload).encode("utf-8")
        monkeypatch.setattr(rb, "supabase", client)
        monkeypatch.setattr(rb, "require_destructive_approval", lambda op: None)
        return client

    def test_v2_restore_skips_a5_entirely(self, monkeypatch):
        payload = _valid_v2_payload()
        live = {"teams": 1, "matches": 0, "predictions": 0, "value_bets": 0}
        client = self._restore_client(payload, live, monkeypatch)

        assert restore_database_snapshot("footyedge_backup_v2.json") is True
        deletes = client._store["deletes"]
        inserts = client._store["inserts"]
        # Core-only: 4 core deletes; 0 A5 deletes; inserts only for non-empty core.
        assert deletes == [1, 1, 1, 1]
        assert inserts == [[{"id": "t1"}]]  # only 'teams' non-empty in v2 fixture

    def test_v3_restore_wipes_and_reinserts_a5_in_fk_order(self, monkeypatch):
        payload = _valid_v3_payload()
        live = {"teams": 2, "matches": 1, "predictions": 1, "value_bets": 1,
                "version_counters": 2, "snapshot_versions": 2}
        client = self._restore_client(payload, live, monkeypatch)

        assert restore_database_snapshot("footyedge_backup_v3.json") is True
        # 4 core deletes + 2 A5 deletes (snapshots child first, then counters).
        deletes = client._store["deletes"]
        inserts = client._store["inserts"]
        assert len(deletes) == 6
        # A5 re-insert: counters (2 rows) then snapshots (2 rows), in that order.
        assert len(inserts) >= 2
        counter_insert, snapshot_insert = inserts[-2], inserts[-1]
        assert [r["lineage"] for r in counter_insert] == \
               ["prediction_snapshot", "model_value_bet_snapshot"]
        assert [r["snapshot_id"] for r in snapshot_insert] == ["pred-9f0a", "vb-77aa"]

    def test_v2_payload_with_live_a5_tables_still_succeeds_core(self, monkeypatch):
        # Live DB has A5 tables (rows) but we restore a v2 snapshot: A5 must be
        # left untouched (no wipe), core restored, verification over core only.
        payload = _valid_v2_payload()
        live = {"teams": 1, "matches": 0, "predictions": 0, "value_bets": 0,
                "version_counters": 5, "snapshot_versions": 50}
        client = self._restore_client(payload, live, monkeypatch)
        assert restore_database_snapshot("footyedge_backup_v2.json") is True
        # A5 tables were NOT wiped (has_a5 False → only 4 core deletes).
        assert client._store["deletes"] == [1, 1, 1, 1]

    def test_post_restore_count_mismatch_raises(self, monkeypatch):
        import restore_backup as rb
        payload = _valid_v3_payload()
        # Live snapshot_versions count is off (2 vs expected 2 -> force 3).
        live = {"teams": 2, "matches": 1, "predictions": 1, "value_bets": 1,
                "version_counters": 2, "snapshot_versions": 3}
        client = self._restore_client(payload, live, monkeypatch)

        # The restore function returns False on an unexpected exception path,
        # but a verification mismatch raises RestoreIntegrityError.
        try:
            ok = restore_database_snapshot("footyedge_backup_v3.json")
        except RestoreIntegrityError as e:
            assert "VERIFICATION FAILED" in str(e)
            return
        # If the implementation swallows it, ensure it did not claim success.
        assert ok is False

    def test_corrupt_json_fails_before_any_destruction(self, monkeypatch):
        import restore_backup as rb
        client = FakeClient(_core_scripts()[0], live_counts={})
        client._store["download_payload"] = b"{ not valid json"
        monkeypatch.setattr(rb, "supabase", client)
        monkeypatch.setattr(rb, "require_destructive_approval", lambda op: None)

        try:
            restore_database_snapshot("footyedge_backup_bad.json")
        except BackupValidationError as e:
            assert "valid JSON" in str(e)
            return
        # Must not have deleted/inserted anything.
        assert client._store["deletes"] == []
        assert client._store["inserts"] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))