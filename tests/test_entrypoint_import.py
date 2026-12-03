"""Regression: the `zendesk` entry point must import `server` without recursing.

`from . import server` inside the package's lazy `__getattr__` calls
hasattr(package, "server"), which re-enters `__getattr__` and loops until
RecursionError. In-process tests miss it once `server` is already imported, so
run a fresh interpreter that hits the first-import path the entry point uses.
"""
import os
import subprocess
import sys


def _fresh(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_from_import_server_does_not_recurse():
    r = _fresh("from zendesk_mcp_server import server; print(server.__name__)")
    assert r.returncode == 0, r.stderr[-2000:]
    assert "RecursionError" not in r.stderr
    assert r.stdout.strip().endswith("zendesk_mcp_server.server")


def test_attribute_access_loads_server():
    r = _fresh("import zendesk_mcp_server as p; print(p.server.__name__)")
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.strip().endswith("zendesk_mcp_server.server")
