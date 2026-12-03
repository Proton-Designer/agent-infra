"""DISK-LEAK: a headless Edge launch must not run the component updater (it unpacks ~150 MB into a temp folder that a
killed browser leaves behind) and keeps its temp files under the test's own folder."""

from __future__ import annotations

import subprocess
from pathlib import Path

from scripts import console_qa as qa


def test_launch_args_stop_the_updater_and_background_networking():
    args = qa.browser_args("/x/edge", Path("/p"), 9222)
    assert "--disable-component-update" in args and "--disable-background-networking" in args
    assert args[0] == "/x/edge" and "--headless=new" in args and "--user-data-dir=/p" in args


def test_the_browser_gets_its_own_tmpdir_inside_the_test_folder(tmp_path, monkeypatch):
    seen: dict[str, object] = {}

    def fake_popen(args, **kw):
        seen.update(args=args, env=kw["env"])
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    qa.start_browser("/x/edge", tmp_path, 9222)
    scratch = tmp_path / "browser-tmp"
    assert scratch.is_dir() and seen["env"]["TMPDIR"] == str(scratch)  # type: ignore[index]
    assert "--disable-component-update" in seen["args"]  # type: ignore[operator]
