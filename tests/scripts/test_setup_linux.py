"""scripts/setup-linux.sh and integrations/systemd in a temporary HOME with fakes of every tool that would change the machine (sudo,
apt, systemctl, loginctl, uv, curl, claude): a dry run changes nothing, a second run changes nothing, a token is asked for and never
shown, and the units start from the checkout's own .venv and come back after a crash."""

from __future__ import annotations

import configparser
import hashlib
import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SETUP = ROOT / "scripts" / "setup-linux.sh"
UNITS = ROOT / "integrations" / "systemd" / "install-units.sh"
LIMIT = ROOT / "integrations" / "systemd" / "uv-cache-limit.sh"
NODE = "agent-infra-hub-node.service"
SUP = "agent-infra-team-supervisor.service"
TIMER, LIMITER = "agent-infra-uv-cache.timer", "agent-infra-uv-cache.service"
URL = "https://hub.example.ts.net:8443"
TOKEN = "goodtoken0123456789abcdef"

LOGGED = '#!/bin/bash\necho "$(basename "$0") $*" >> "$ST/calls"\n'
FAKES = {
    "uname": '#!/bin/bash\ncase "$1" in -m) echo "${MACHINE_KIND:-x86_64}" ;; *) echo "${KERNEL:-Linux}" ;; esac\n',
    "id": '#!/bin/bash\ncase "$1" in -un) echo agent ;; *) echo "${WHO:-1000}" ;; esac\n',
    "dpkg-query": '#!/bin/bash\nfor p; do :; done\ngrep -qx "$p" "$ST/missing" 2>/dev/null && exit 1\nprintf installed\n',
    "sudo": LOGGED + '"$@"\n',
    "apt-get": LOGGED + 'case "$*" in *install*) rm -f "$ST/missing" ;; esac\n',
    "systemctl": LOGGED,
    "loginctl": LOGGED + 'case "$1" in enable-linger) : > "$ST/linger" ;; show-user) [ -e "$ST/linger" ] && echo yes || echo no ;; esac\n',
    "uv": LOGGED + '[ "$1" = --version ] && echo "uv 9.9.9"; exit 0\n',
    "git": LOGGED,
    "tmux": "#!/bin/bash\n",
    "claude": "#!/bin/bash\n",
}  # fmt: skip


class Box:
    def __init__(self, tmp: Path) -> None:
        self.home, self.bin, self.st = tmp / "home", tmp / "bin", tmp / "st"
        for d in (self.home, self.bin, self.st, tmp / "systemd"):
            d.mkdir()
        for name, text in FAKES.items():
            self.fake(name, text)
        (tmp / "os-release").write_text('NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n')
        self.fake("python", '#!/bin/bash\necho "ok      Python"\n')
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "ST": str(self.st),
            "VENV_PYTHON": str(self.bin / "python"),
            "OS_RELEASE": str(tmp / "os-release"),
            "SYSTEMD_DIR": str(tmp / "systemd"),
            "RESOLVER_SHELL": "bash -c",
            "LC_ALL": "C",
        }
        self.units = self.home / ".config/systemd/user"
        self.tokens = (
            self.home / ".local/state/agent-hub/node.token",
            self.home / ".local/state/agent-teams/tokens/team-provisioner",
        )

    def fake(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run(self, script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        (self.st / "calls").unlink(missing_ok=True)
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env=self.env | env, stdin=subprocess.DEVNULL)  # fmt: skip

    def calls(self, tool: str) -> list[str]:
        f = self.st / "calls"
        lines = f.read_text().splitlines() if f.exists() else []
        return [x.removeprefix(tool + " ") for x in lines if x.startswith(tool + " ")]

    def store_tokens(self) -> None:
        for t in self.tokens:
            t.write_text(TOKEN + "\n")
            t.chmod(0o600)

    def unit(self, name: str) -> configparser.RawConfigParser:
        p = configparser.RawConfigParser(strict=False, interpolation=None)
        p.optionxform = str  # type: ignore[assignment,method-assign]
        p.read(self.units / name)
        return p


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


# ------------------------------------------------------------------------------------------------ the units
def test_without_tokens_the_units_are_there_and_nothing_starts(box):
    r = box.run(UNITS, "workbench", URL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("NEEDS YOU") == 2 and "hub agent create node-workbench" in r.stdout
    asked = box.calls("systemctl")
    assert f"--user enable {NODE}" in asked and f"--user enable {SUP}" in asked
    assert not [x for x in asked if "start" in x]
    assert all(t.parent.stat().st_mode & 0o777 == 0o700 for t in box.tokens)


def test_with_tokens_they_start_and_a_second_run_disturbs_nothing(box):
    box.run(UNITS, "workbench", URL)
    box.store_tokens()
    r = box.run(UNITS, "workbench", URL)
    assert r.returncode == 0 and "NEEDS YOU" not in r.stdout and TOKEN not in r.stdout + r.stderr
    assert f"--user start {NODE}" in box.calls("systemctl")
    before = {f.name: f.read_text() for f in box.units.iterdir()}
    r = box.run(UNITS, "workbench", URL)
    assert "nothing changed" in r.stdout
    assert not [x for x in box.calls("systemctl") if "restart" in x]
    assert {f.name: f.read_text() for f in box.units.iterdir()} == before  # and no temporary file
    r = box.run(UNITS, "workbench", URL + "1")  # another hub: both take it up
    assert {f"--user restart {NODE}", f"--user restart {SUP}"} <= set(box.calls("systemctl"))


def test_a_token_that_others_can_read_starts_nothing(box):
    box.run(UNITS, "workbench", URL)
    box.store_tokens()
    box.tokens[0].chmod(0o644)
    r = box.run(UNITS, "workbench", URL)
    assert "must be yours alone" in r.stdout and TOKEN not in r.stdout
    asked = box.calls("systemctl")
    assert f"--user start {NODE}" not in asked and f"--user start {SUP}" in asked


@pytest.mark.parametrize(("name", "module"), [(NODE, "hub_node"), (SUP, "hub_teams supervise")])
def test_a_service_runs_from_the_checkout_comes_back_and_carries_no_secret(box, name, module):
    box.run(UNITS, "workbench", URL)
    box.store_tokens()
    box.run(UNITS, "workbench", URL)
    text = (box.units / name).read_text()
    assert "__" not in "".join(x for x in text.splitlines() if x[:1] != "#") and TOKEN not in text
    u = box.unit(name)
    assert u["Service"]["ExecStart"] == f"{ROOT}/.venv/bin/python -m {module}"
    assert u["Service"]["Restart"] == "always" and u["Install"]["WantedBy"] == "default.target"
    assert u["Unit"]["StartLimitIntervalSec"] == "0"  # it never gives up
    assert u["Service"]["KillMode"] == "process"  # the teams' tmux server outlives it


def test_uninstall_takes_the_units_away_and_keeps_the_tokens(box):
    box.run(UNITS, "workbench", URL)
    box.store_tokens()
    r = box.run(UNITS, "--uninstall")
    assert r.returncode == 0 and list(box.units.iterdir()) == []
    assert f"--user disable --now {SUP}" in box.calls("systemctl")
    assert all(t.exists() for t in box.tokens)


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (("Work Bench", URL), {}),
        (("workbench", URL + "|e id"), {}),
        (("workbench", "hub.example"), {}),
        (("workbench", URL), {"UV_CACHE_MAX_GB": "0"}),
        (("workbench", URL), {"WHO": "0"}),
        (("workbench",), {}),
    ],
)
def test_what_does_not_belong_in_a_unit_is_refused_before_anything_is_written(box, args, env):
    r = box.run(UNITS, *args, **env)
    assert r.returncode == 1 and r.stderr and not box.units.exists() and not box.calls("systemctl")


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd")
def test_systemd_itself_accepts_every_unit(box, tmp_path):
    box.run(UNITS, "workbench", URL, UV_CACHE_MAX_GB="5")
    assert (box.units / TIMER).exists()
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    r = subprocess.run(
        ["systemd-analyze", "verify", "--user", *sorted(str(f) for f in box.units.iterdir())],
        capture_output=True, text=True, env={**os.environ, "HOME": str(box.home), "XDG_RUNTIME_DIR": str(run)},
    )  # fmt: skip
    said = [x for x in r.stderr.splitlines() if "agent-infra" in x and "not executable" not in x]
    assert said == []


# ------------------------------------------------------------------------------------------------ uv's cache
def test_the_cache_of_a_computer_that_had_uv_before_is_left_alone_unless_asked(box):
    def limit() -> str | None:
        return box.unit(LIMITER)["Service"]["Environment"] if (box.units / TIMER).exists() else None

    def run(**env: str) -> str:
        r = box.run(UNITS, "workbench", URL, **env)
        assert r.returncode == 0, r.stderr
        return r.stdout

    assert "left alone" in run() and limit() is None
    assert not [x for x in box.calls("systemctl") if TIMER in x]
    assert (
        "under 20 GB" in run(UV_CACHE_MAX_GB="20")
        and "UV_CACHE_MAX_GB=20" in (box.units / LIMITER).read_text()
    )
    assert f"--user enable --now {TIMER}" in box.calls("systemctl")
    assert "under 20 GB" in run() and limit()  # asked once: a later run keeps it, with its number
    assert "left alone" in run(UV_CACHE_MAX_GB="off") and limit() is None
    assert (
        f"--user disable --now {TIMER}" in box.calls("systemctl")
        and not (box.units / LIMITER).exists()
    )
    assert "left alone" in run() and limit() is None
    (
        box.home / ".local/state/agent-hub/uv-from-setup"
    ).touch()  # setup-linux.sh brought uv: its cache is the hosts' own
    assert "under 5 GB" in run() and limit()


@pytest.mark.parametrize(
    ("size_mb", "prune_helps", "expect"),
    [(1, True, []), (3, True, ["cache prune --ci"]), (3, False, ["cache prune --ci", "cache clean"])],
)  # fmt: skip
def test_the_cache_is_pruned_and_only_then_emptied(box, size_mb, prune_helps, expect):
    cache = box.home / "cache"
    cache.mkdir()
    (cache / "x").write_bytes(os.urandom(size_mb * 1024 * 1024))
    gone = f': > "{cache}/x"'
    box.fake("uv", f'#!/bin/bash\n[ "$2" = dir ] && {{ echo "{cache}"; exit; }}\necho "uv $*" >> "$ST/calls"\n'
             + (gone if prune_helps else f'[ "$2" = clean ] && {gone}') + "\nexit 0\n")  # fmt: skip
    limit = box.st / "limit.sh"  # the real script with megabytes for gigabytes
    limit.write_text(LIMIT.read_text().replace("* 1024 * 1024 ))", "* 1024 ))"))
    r = box.run(limit, UV_CACHE_MAX_GB="2")
    assert r.returncode == 0, r.stderr
    assert box.calls("uv") == expect


# ------------------------------------------------------------------------------------------------ the whole set-up
def test_a_dry_run_changes_nothing(box):
    (box.st / "missing").write_text("zsh\njq\n")
    r = box.run(SETUP, "workbench", URL, "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "apt: install zsh jq" in r.stdout and list(box.home.iterdir()) == []
    for tool in ("sudo", "apt-get", "systemctl", "git"):
        assert box.calls(tool) == []
    assert not (box.st / "linger").exists()


def checkout(box: Box, tmp_path: Path) -> Path:
    """A clone as git makes it: no .venv yet."""
    repo = tmp_path / "checkout"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SETUP, repo / "scripts")
    for part in ("systemd", "launchd"):
        shutil.copytree(ROOT / "integrations" / part, repo / "integrations" / part)
    return repo


def venv_python(repo: Path, text: str = "#!/bin/bash\n") -> None:
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").write_text(text)
    (repo / ".venv/bin/python").chmod(0o755)


@pytest.mark.parametrize("lacks", [False, True])
def test_an_environment_that_is_there_keeps_its_python_and_its_packages(box, tmp_path, lacks):
    repo = checkout(box, tmp_path)
    venv_python(repo)
    box.fake("uv", LOGGED + f'[[ "$*" == *--check* ]] && exit {int(lacks)}\nexit 0\n')
    r = box.run(repo / "scripts/setup-linux.sh", "workbench", URL)
    assert r.returncode == 0, r.stdout + r.stderr
    did = [
        x
        for x in box.calls("uv")
        if x.startswith(("sync", "venv", "python")) and "--check" not in x
    ]
    sync = "sync --frozen --no-dev --inexact --python .venv/bin/python"
    assert did == ([f"{sync} --dry-run", f"{sync} -q"] if lacks else [])
    assert ("the others stay as they were" if lacks else "left as it is") in r.stdout
    assert " -> " not in r.stdout and not list(repo.glob(".venv.old-*"))


def test_a_package_at_another_version_is_named_before_it_changes(box, tmp_path):
    repo = checkout(box, tmp_path)
    venv_python(repo)
    box.fake(  # the words of uv 0.11.32
        "uv",
        LOGGED
        + """case "$*" in
  *--check*) exit 1 ;;
  *--dry-run*) printf 'Would uninstall 1 package\\nWould install 2 packages\\n - sample==1.1.1\\n + sample==2.0.0\\n + fresh==3.1\\n' >&2 ;;
  sync*) echo "SYNCED" ;;
esac
""",
    )
    r = box.run(repo / "scripts/setup-linux.sh", "workbench", URL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "        sample 1.1.1 -> 2.0.0\n" in r.stdout and "fresh" not in r.stdout
    assert r.stdout.index("sample 1.1.1") < r.stdout.index("SYNCED")
    assert "1 of them from another version" in r.stdout


@pytest.mark.parametrize("gone", [False, True])
def test_an_environment_that_does_not_run_is_moved_aside(box, tmp_path, gone):
    repo = checkout(box, tmp_path)
    venv_python(repo, "#!/bin/bash\nexit 1\n")
    if gone:  # as after an upgrade: the link to its Python leads nowhere
        (repo / ".venv/bin/python").unlink()
        (repo / ".venv/bin/python").symlink_to("/nowhere/python3")
    (repo / ".venv/mine").write_text("kept")
    made = "test ! -e .venv && mkdir -p .venv/bin && printf '#!/bin/bash\\n' > .venv/bin/python && chmod +x .venv/bin/python"
    box.fake("uv", LOGGED + f'[ "$1" = sync ] && {{ {made} || exit 9; }}\nexit 0\n')
    r = box.run(repo / "scripts/setup-linux.sh", "workbench", URL)
    assert r.returncode == 0, r.stdout + r.stderr
    (old,) = repo.glob(".venv.old-*")
    assert (old / "mine").read_text() == "kept" and not (repo / ".venv/mine").exists()
    assert f"moved to {old}" in r.stdout


def test_an_environment_that_cannot_run_the_hub_is_not_replaced(box, tmp_path):
    repo = checkout(box, tmp_path)
    venv_python(repo)
    box.fake("uv", LOGGED + '[ "$1" = sync ] && exit 2\nexit 0\n')
    r = box.run(repo / "scripts/setup-linux.sh", "workbench", URL)
    assert r.returncode == 1 and "is left as it is" in r.stderr
    assert (repo / ".venv/bin/python").exists() and not box.units.exists()
    assert not [x for x in box.calls("uv") if x.startswith(("venv", "python"))]


def test_it_builds_the_machine_and_the_second_run_only_looks(box, tmp_path):
    (box.st / "missing").write_text("zsh\n")
    repo = checkout(
        box, tmp_path
    )  # a new clone: the .venv of the one this test runs from would be left alone
    made = (
        "mkdir -p .venv/bin; printf '#!/bin/bash\\n' > .venv/bin/python; chmod +x .venv/bin/python"
    )
    box.fake("uv", LOGGED + f'[ "$1" = sync ] && {{ {made}; }}\nexit 0\n')
    setup = repo / "scripts/setup-linux.sh"
    r = box.run(setup, "workbench", URL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert any(x.endswith("zsh") for x in box.calls("apt-get")) and (box.st / "linger").exists()
    assert "sync -q --frozen --no-dev --managed-python" in box.calls("uv")
    assert "the hub tokens" in r.stdout  # what is left is at the end
    box.store_tokens()
    r = box.run(setup, "workbench", URL)
    assert r.returncode == 0 and r.stdout.rstrip().endswith("Done.")
    assert box.calls("sudo") == [] and TOKEN not in r.stdout + r.stderr


def test_without_claude_it_stops_before_the_services_and_says_so(box):
    (box.bin / "claude").unlink()
    r = box.run(SETUP, "workbench", URL)
    assert r.returncode == 0 and "install Claude Code" in r.stdout.split("Done so far.")[1]
    assert box.calls("systemctl") == [] and not box.units.exists()


@pytest.mark.parametrize(
    ("env", "says"),
    [
        ({"KERNEL": "Darwin"}, "setup-macbook.sh"),
        ({"WHO": "0"}, "not as root"),
        ({"SYSTEMD_DIR": "/nowhere"}, "systemd is not running"),
        ({"MACHINE_KIND": "riscv64"}, "no uv build"),
    ],
)
def test_a_machine_it_does_not_know_is_told_why(box, env, says):
    r = box.run(SETUP, "workbench", URL, **env)
    assert r.returncode == 1 and says in r.stderr and list(box.home.iterdir()) == []


@pytest.mark.parametrize("good", [True, False])
def test_uv_is_installed_only_when_it_is_the_pinned_file(box, tmp_path, good):
    (box.bin / "uv").unlink()
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as t:
        for name in ("uv", "uvx"):
            info = tarfile.TarInfo(f"uv-x86_64-unknown-linux-gnu/{name}")
            body = FAKES["uv"].encode()
            info.size, info.mode = len(body), 0o755
            t.addfile(info, io.BytesIO(body))
    (box.st / "uv.tar.gz").write_bytes(data.getvalue())
    box.fake("curl", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\ncp "$ST/uv.tar.gz" "$2"\n')
    if not shutil.which("sha256sum"):
        box.fake("sha256sum", "#!/bin/bash\nshasum -a 256 -c - >/dev/null\n")
    (box.st / "scripts").mkdir()
    script = box.st / "scripts" / "setup-linux.sh"  # the real script with the sum of this file
    text = SETUP.read_text()
    pinned = next(x for x in text.splitlines() if x.startswith("UV_SHA_x86_64="))
    script.write_text(text.replace(pinned, "UV_SHA_x86_64=" + hashlib.sha256(data.getvalue()).hexdigest()) if good else text)  # fmt: skip
    r = box.run(script, "workbench", URL, AGENT_INFRA_DIR=str(ROOT))
    installed = box.home / ".local/bin/uv"
    if good:
        assert r.returncode == 0 and os.access(installed, os.X_OK), r.stdout + r.stderr
        assert (
            box.home / ".local/state/agent-hub/uv-from-setup"
        ).exists()  # its cache is kept small
    else:
        assert r.returncode == 1 and "not the file that was pinned" in r.stderr
        assert not installed.exists()
