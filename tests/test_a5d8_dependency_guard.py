"""D8.1 regression: the A5 psycopg runtime dependency is declared and the
legacy import path does not require it.

- requirements.txt must pin a psycopg3 driver (psycopg 3.x with the [binary]
  wheel extra) so the Docker image and any `pip install -r requirements.txt`
  environment can import the A5 persistence path. This is the exact gap D7
  identified (A5 code imports psycopg, which was absent from requirements.txt).
- Importing prediction_pipeline with psycopg unavailable must still succeed
  (module-level import guard): psycopg is imported lazily inside the A5 branch
  of run_pipeline, so the legacy path never requires the driver at import time.
- With the driver present, the A5 persistence stack imports cleanly and
  exposes the Pattern-1 entry points.
"""
from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIREMENTS_PATH = os.path.join(REPO_ROOT, "requirements.txt")

_PSYCOPG3_REQ_RE = re.compile(r"^\s*psycopg(\[[^\]]*\])?\s*>=\s*3(\.\d+)?\s*,\s*<\s*4", re.MULTILINE)


def test_requirements_declares_psycopg3_with_binary_extra():
    with open(REQUIREMENTS_PATH, "r", encoding="utf-8") as fh:
        text = fh.read()
    assert _PSYCOPG3_REQ_RE.search(text), (
        "requirements.txt must declare psycopg3 (psycopg>=3.x,<4.0); "
        "the A5 allocator path imports psycopg (D8.1)."
    )
    assert "psycopg[binary]" in text, (
        "A5 driver must use the [binary] wheel extra so no PostgreSQL "
        "client libraries/compiler are required in the slim runtime image."
    )


def test_legacy_pipeline_import_does_not_require_psycopg():
    """A5-only import guard: blocking the psycopg import must not break
    `import prediction_pipeline` (H: legacy import must not require a
    working A5 driver at import time)."""
    code = (
        "import sys\n"
        "class _Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'psycopg' or name.startswith('psycopg.'):\n"
        "            raise ImportError('psycopg blocked for D8.1 import guard test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker())\n"
        "import prediction_pipeline  # must import cleanly without psycopg\n"
        "print('LEGACY-IMPORT-OK')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("A5_PIPELINE_DSN", None)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=300,
    )
    assert proc.returncode == 0, (
        f"legacy prediction_pipeline import failed with psycopg blocked:\n"
        f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
    )
    assert "LEGACY-IMPORT-OK" in proc.stdout


def test_a5_persistence_stack_imports_with_driver():
    """With the driver installed, the A5 Pattern-1 persistence entry points
    import and expose the exact API the pipeline and allocator rely on."""
    import psycopg  # noqa: F401  (driver must be importable now)

    persistence = importlib.import_module("prediction_persistence")
    assert callable(persistence.persist_prediction)
    assert persistence.RETRYABLE_SQLSTATES == frozenset({"40001", "40P01"})

    version_stamp = importlib.import_module("version_stamp")
    assert hasattr(version_stamp, "PostgresAllocator")


def test_psycopg_version_major_is_three():
    import psycopg

    major = int(psycopg.__version__.split(".")[0])
    assert major == 3, f"psycopg major version must be 3 (API contract), got {psycopg.__version__}"