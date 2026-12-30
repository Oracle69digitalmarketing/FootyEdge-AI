"""A5 operational observability helpers (D8.5).

The A5 pipeline DSN carries credentials and must NEVER appear verbatim in
logs, health payloads, or reports. These helpers produce the shared,
secret-safe shape used by the /api/health endpoint, the nightly cron logs,
and the D8.2/D8.8 verification steps.

Design rules (A5-D8 hard constraints):
- masking touches only the password; scheme/user/host/port/db remain visible
  so an operator can diagnose connectivity without reading the credential;
- reachability probes are best-effort and never raise (observability must
  never break the web service or the pipeline);
- the A5 mode is defined solely by the presence of A5_PIPELINE_DSN
  (unset = legacy path), matching prediction_pipeline.run_pipeline().
"""
import os
from urllib.parse import urlparse

A5_DSN_ENV = "A5_PIPELINE_DSN"


def sanitize_dsn(dsn):
    """Return a display-safe copy of a DSN with only the password masked."""
    if not dsn:
        return ""
    try:
        p = urlparse(dsn)
    except Exception:
        return "<unparseable-dsn>"
    userinfo = p.username or ""
    if userinfo and p.password:
        userinfo += ":***"
    netloc = ""
    if userinfo:
        netloc = userinfo + "@"
    if p.hostname:
        netloc += p.hostname
        if p.port:
            netloc += ":" + str(p.port)
    return f"{p.scheme}://{netloc}{p.path}"


def a5_mode_info():
    """Secret-safe, structured description of the current A5 pipeline mode.

    Returns a dict that is safe to embed in /api/health or log verbatim:
    {enabled, dsn_configured, mode: "a5"|"legacy", dsn_masked, reachable, detail}
    `reachable` is None here (config-only view); callers that want a live
    probe use a5_reachability() and fill it in.
    """
    dsn = os.environ.get(A5_DSN_ENV)
    if not dsn:
        return {
            "enabled": False,
            "dsn_configured": False,
            "mode": "legacy",
            "dsn_masked": None,
            "reachable": None,
            "detail": "A5_PIPELINE_DSN not set; pipeline runs the legacy write path",
        }
    return {
        "enabled": True,
        "dsn_configured": True,
        "mode": "a5",
        "dsn_masked": sanitize_dsn(dsn),
        "reachable": None,
        "detail": "A5_PIPELINE_DSN set; pipeline runs the A5 transaction path",
    }


def a5_reachability(dsn, timeout=3):
    """Best-effort probe of the A5 Postgres DSN (SELECT 1).

    Returns (reachable, detail) where reachable is bool and detail is a short
    operator-safe string. NEVER raises: a monitoring failure must not take
    down the endpoint or the pipeline that embeds it.
    """
    try:
        import psycopg
    except Exception as e:
        return False, f"psycopg-import-failed:{type(e).__name__}"
    try:
        conn = psycopg.connect(dsn, connect_timeout=timeout, autocommit=True)
    except Exception as e:
        diag = getattr(e, "diag", None)
        sqlstate = getattr(diag, "sqlstate", None)
        detail = f"connect-failed:{type(e).__name__}"
        if sqlstate:
            detail += f":sqlstate={sqlstate}"
        return False, detail
    try:
        conn.execute("SELECT 1")
        return True, "ok"
    except Exception as e:
        return False, f"query-failed:{type(e).__name__}"
    finally:
        try:
            conn.close()
        except Exception:
            pass