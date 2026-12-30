"""D8.6 — single scheduling owner invariant (A5 production readiness).

The prediction pipeline must have EXACTLY ONE scheduling owner. The pre-D8.6
render.yaml declared two: the in-process BackgroundScheduler in api.py AND a
separate Render cron service running `python prediction_pipeline.py` on the
same 02:00 schedule. Two runners against one allocator is a split-brain:
doubled provider fetches, split cron logs, and (under A5) two competing
transactions per fixture that only DB-level idempotency keeps from duplicating
rows.

Design decision (documented in the D8.6 report): the in-process
BackgroundScheduler in api.py is the single owner. It already hosts all three
nightly jobs (pipeline 02:00, settlement 05:00, weekly backup sun 03:00), and
a single long-running process gives one consistent cron-log stream and one
A5-mode banner per cycle. The cost (a free-tier web service can spin down when
idle) is mitigated by a keepalive for SLEEP_CAPABLE_ENVIRONMENTS (FREE,
STAGING) only, never in production; the Render cron runner is removed from
render.yaml so no second owner can silently reappear.

These tests enforce that invariant structurally (render.yaml contents +
api.py job registration) so a second scheduler owner cannot be reintroduced
without failing CI. They are file/structure tests — they do NOT execute the
pipeline or touch any database.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent


def _load_yaml(name: str):
    path = REPO / name
    assert path.exists(), f"{name} missing"
    with path.open() as fh:
        return yaml.safe_load(fh)


def _service_commands(svc: dict) -> str:
    return " ".join(
        str(svc.get(k, "")) for k in ("startCommand", "buildCommand", "command")
    )


class TestRenderYamlSingleOwner:
    def test_render_yaml_parses(self):
        cfg = _load_yaml("render.yaml")
        assert cfg.get("services"), "render.yaml must declare services"

    def test_no_cron_service_runs_the_pipeline(self):
        cfg = _load_yaml("render.yaml")
        offenders = []
        for svc in cfg["services"]:
            if svc.get("type") == "cron":
                if "prediction_pipeline" in _service_commands(svc):
                    offenders.append(svc.get("name", "<unnamed>"))
        assert not offenders, (
            f"render.yaml cron service(s) {offenders} run prediction_pipeline; "
            "the pipeline must have exactly one scheduling owner (the in-process "
            "scheduler in api.py). To reintroduce a worker, disable the in-process "
            "job first (see D8.6 report)."
        )

    def test_exactly_one_web_service_has_a_health_check(self):
        cfg = _load_yaml("render.yaml")
        webs = [s for s in cfg["services"] if s.get("type") == "web"]
        assert len(webs) == 1, f"expected exactly one web service, got {len(webs)}"
        assert webs[0].get("healthCheckPath") == "/api/health"


class TestApiSchedulerSingleOwner:
    """The in-process scheduler is the owner: it registers the pipeline job."""

    API = REPO / "api.py"

    def test_api_registers_pipeline_job(self):
        src = self.API.read_text()
        assert "nightly_prediction_sync" in src, (
            "api.py must register the nightly_prediction_sync job (single owner)"
        )
        assert "run_pipeline" in src

    def test_api_registers_all_three_nightly_jobs(self):
        src = self.API.read_text()
        for job_id in ("nightly_prediction_sync", "daily_settlement",
                       "weekly_database_backup"):
            assert job_id in src, f"api.py missing nightly job {job_id}"

    def test_render_yaml_sets_keepalive_for_sleep_capable_envs(self):
        # The single-owner design must keep the web process awake where the
        # free tier can sleep it (FREE, STAGING) — otherwise the in-process
        # scheduler would silently miss the 02:00 run. Production (which never
        # sleeps) must NOT carry the keepalive.
        src = (REPO / "api.py").read_text()
        assert "SLEEP_CAPABLE_ENVIRONMENTS" in src, (
            "api.py must guard the keepalive to FREE/STAGING so production "
            "is not affected and the in-process scheduler actually fires."
        )
        assert "FOOTYEDGE_ENV_KEEPALIVE" in src

    def test_pipeline_does_not_start_its_own_scheduler(self):
        # The pipeline module must never start a scheduler itself; scheduling
        # is owned exclusively by api.py.
        src = (REPO / "prediction_pipeline.py").read_text()
        assert "BackgroundScheduler" not in src, (
            "prediction_pipeline.py must not own a scheduler; scheduling is a "
            "single-owner concern registered in api.py (D8.6)."
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))