"""The deploy, the backup and the way back are `python -m ops`: they must run when hub/ cannot be loaded."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# every module of ops, and what `python -m ops` loads at its start, with hub/ made impossible to import
ALONE = """
import importlib, pkgutil, sys
sys.modules["hub"] = None
import ops
for found in pkgutil.walk_packages(ops.__path__, "ops."):
    importlib.import_module(found.name)
"""


@pytest.mark.guard
def test_ops_loads_without_hub():
    got = subprocess.run(
        [sys.executable, "-c", ALONE], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert got.returncode == 0, got.stderr[-2000:]
