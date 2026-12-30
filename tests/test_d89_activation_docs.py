"""D8.9 — activation-gate documentation contract (repo-only guard).

Guards the activation GATE artifacts against drift — not the activation
itself (which remains human-authorized and untouched): the single
kill-switch env var name as used by the pipeline/observability code, the
empty placeholders in ``.env.example``, and the numbered human-authorization
list (item 7 must remain the render.yaml re-apply, per the D8.6
cross-reference in docs/phase18-a5d8/D8.6_scheduler_separation_report.md).
"""
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ENV_VAR = "A5_PIPELINE_DSN"


def _read(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


def test_env_example_documents_a5_switch_as_empty_placeholder():
    text = _read(".env.example")
    m = re.search(rf"^{ENV_VAR}=(.*)$", text, re.MULTILINE)
    assert m, ".env.example must document A5_PIPELINE_DSN"
    assert m.group(1).strip() == "", \
        "A5_PIPELINE_DSN placeholder must stay empty (never commit a live DSN)"


def test_env_example_documents_keepalive_knobs():
    text = _read(".env.example")
    for var in ("FOOTYEDGE_ENV=", "FOOTYEDGE_SELF_BASE_URL=",
                "FOOTYEDGE_ENV_KEEPALIVE="):
        assert re.search(rf"^{re.escape(var)}", text, re.MULTILINE), \
            f".env.example missing {var!r}"


def test_kill_switch_env_name_matches_runtime_code():
    src = _read("prediction_pipeline.py")
    assert f'os.environ.get("{ENV_VAR}")' in src, \
        "pipeline must gate the A5 path on A5_PIPELINE_DSN"
    a5obs = _read("a5_observability.py")
    assert f'A5_DSN_ENV = "{ENV_VAR}"' in a5obs, \
        "observability must read the same env var as the pipeline"


def test_d89_authorizations_are_numbered_1_to_9():
    text = _read("docs/phase18-a5d8/D8.9_remaining_authorizations.md")
    items = re.findall(r"^### (\d+)\. ", text, re.MULTILINE)
    assert items == [str(i) for i in range(1, 10)], \
        f"expected items 1..9, got {items}"


def test_d89_covers_every_activation_artifact():
    text = _read("docs/phase18-a5d8/D8.9_remaining_authorizations.md")
    for marker in (
        ENV_VAR,
        "20261229000000",
        "20261229000100",
        "20261229000200",
        "footyedge_pipeline",
        "render.yaml",
        "FOOTYEDGE_SELF_BASE_URL",
        "supabase/inspection/a5_d8_readonly_inspection.sql",
    ):
        assert marker in text, f"D8.9 authorizations doc missing {marker!r}"
    # D8.6 points operators at "D8.9 #7" for removing the running cron
    # service — item 7 must remain the render.yaml re-apply.
    m7 = re.search(r"^### 7\. .*render\.yaml.*$", text,
                   re.MULTILINE | re.IGNORECASE)
    assert m7, "item 7 must be the render.yaml re-apply (D8.6 cross-reference)"