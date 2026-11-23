"""scripts/os_demo.py (TASK-104) is a browser demo tool, not run in the suite: only check it imports and wires up its pieces."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_demo_script_imports_and_reuses_the_console_qa_tool():
    spec = importlib.util.spec_from_file_location("os_demo", ROOT / "scripts" / "os_demo.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.main) and mod.PIN.isdigit() and 6 <= len(mod.PIN) <= 8
    assert mod.q.PROD_PORT == 8700  # it inherits the refusal to touch the production hub
