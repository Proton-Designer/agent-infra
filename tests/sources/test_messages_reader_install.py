"""install.sh and uninstall.sh of the Messages reader: only reviewed files are built, everything made is root's alone, the reader
runs as the user, and no deploy script touches it. In the copies tested here a made-up folder stands for "/", the user who runs
the tests for root, and codesign and launchctl are fakes."""

from __future__ import annotations

import fcntl
import hashlib
import os
import plistlib
import pty
import pwd
import re
import select
import shutil
import subprocess
import sys
import termios
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.launchd_lib import plist_is_valid
from tests.sources.reader import FOLDER, compiler

ROOT = Path(__file__).resolve().parents[2]
LABEL = "com.agent-infra.messages-reader"
SOURCES = ("locked.h", "list.h", "reader.c", "allow.c", "chats.c", "uninstall.sh")
CHATS = "com.agent-infra.messages-chats"
FAKE_LAUNCHCTL = """#!/bin/sh
echo "$@" >> "@LOG@"
case "$1" in
  bootstrap) n="${3##*/}"; touch "@LOG@.loaded.${n%.plist}" ;;
  bootout) [ -e "@LOG@.stubborn" ] || rm -f "@LOG@.loaded.${2#system/}" ;;
  print) [ -e "@LOG@.loaded.${2#system/}" ] || exit 1; echo "state = running" ;;
esac
"""


def the_user() -> int:
    """Whose Messages they are: not root, also where the tests run as root."""
    return os.getuid() or pwd.getpwnam("nobody").pw_uid


@dataclass
class Mac:
    top: Path  # "/"
    repo: Path
    log: Path
    path: str
    typed: tuple[str, ...] = ("a long password", "a long password")  # at the password question

    @property
    def place(self) -> Path:
        return self.top / "Library" / "agent-infra-messages"

    @property
    def plist(self) -> Path:
        return self.top / "Library" / "LaunchDaemons" / f"{LABEL}.plist"

    @property
    def install(self) -> Path:
        return self.repo / "install.sh"

    def run(self, cmd: list[str], **env: str) -> subprocess.CompletedProcess[str]:
        """On a terminal of its own, so that the password question never reaches the one the tests run in."""
        base = {"PATH": self.path, "SUDO_UID": str(the_user()), "HOME": "/nonexistent"}
        master, slave = pty.openpty()
        name, over = os.ttyname(slave), threading.Event()

        def terminal() -> None:
            os.setsid()
            fcntl.ioctl(os.open(name, os.O_RDWR), termios.TIOCSCTTY, 0)

        def answer() -> None:
            out, asked = b"", 0
            while not over.is_set():
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                try:
                    out += os.read(master, 4096)
                except OSError:
                    return
                if out.count(b"Messages password: ") + out.count(b"The same again: ") > asked:
                    line = self.typed[asked] if asked < len(self.typed) else "\x04"
                    asked += 1
                    os.write(master, (line + "\n" if line != "\x04" else line).encode())

        typist = threading.Thread(target=answer)
        typist.start()
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=180, env=base | env, cwd="/", preexec_fn=terminal
            )  # fmt: skip
        finally:
            over.set()
            typist.join()
            os.close(master)
            os.close(slave)

    def command(self) -> str:
        """What install.sh prints for him, without the sudo."""
        said = self.run(["/bin/bash", str(self.install)])
        assert said.returncode == 0 and "Nothing was changed" in said.stdout, said.stderr
        [line] = [x for x in said.stdout.splitlines() if x.startswith("sudo ")]
        assert line.startswith("sudo -k /bin/bash -pc ")
        return line.removeprefix("sudo -k ")

    def go(self, command: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(["/bin/bash", "-c", command or self.command()], **env)

    def seal(self) -> None:
        """The SHA-256 of the files as they are now into install.sh."""
        subprocess.run(["/bin/bash", str(self.repo / "sums.sh")], check=True, timeout=30)

    def made(self) -> list[str]:
        return sorted(p.name for p in self.place.iterdir()) if self.place.exists() else []


def executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    if compiler() is None:
        pytest.skip("no C compiler on this machine: the Messages reader cannot be built")
    top, bin_, tmp = tmp_path / "top", tmp_path / "bin", tmp_path / "var-root"
    for folder in (top, top / "Library", top / "Library" / "LaunchDaemons", bin_, tmp):
        folder.mkdir()
        folder.chmod(0o755)
    log = tmp_path / "calls"
    executable(bin_ / "launchctl", FAKE_LAUNCHCTL.replace("@LOG@", str(log)))
    executable(bin_ / "codesign", f'#!/bin/sh\necho "codesign $@" >> "{log}"\n')
    path = f"{bin_}:/usr/bin:/bin:/usr/sbin:/sbin"
    repo = tmp_path / "the repo" / "messages-reader"
    shutil.copytree(FOLDER, repo)
    for name in ("install.sh", "uninstall.sh"):
        text = (repo / name).read_text()
        for old, new in (
            ("PATH=/usr/bin:/bin:/usr/sbin:/sbin\nexport", f'PATH="{path}"\nexport'),
            ("PATH=/usr/bin:/bin:/usr/sbin:/sbin\nHOME", f'PATH="{path}"\nHOME'),
            ("ROOT_ID=0\n", f"ROOT_ID={os.getuid()}\n"),
            ('TOP=""\n', f'TOP="{top}"\n'),
            ("TMP_AT=/var/root\n", f"TMP_AT={tmp}\n"),
            ("CLANG=/usr/bin/clang\n", f"CLANG={compiler()}\n"),
            ("CODESIGN=/usr/bin/codesign\n", f"CODESIGN={bin_}/codesign\n"),
            ("PLACE=/Library/", f"PLACE={top}/Library/"),
            ("PLIST=/Library/", f"PLIST={top}/Library/"),
            ("GONE_S=25\n", "GONE_S=1\n"),
        ):
            text = text.replace(old, new)
        # the programs are built for the made-up "/", with the user of the tests as root
        text = text.replace(
            "-fPIE\n",
            f"""-fPIE '-DTEST_BASE="{top}"' -DTEST_ROOT_UID={os.getuid()}"""
            + ("" if sys.platform == "darwin" else " -lcrypto")
            + "\n",
        )
        (repo / name).write_text(text)
    made = Mac(top, repo, log, path)
    made.seal()
    return made


@pytest.mark.guard
def test_the_sums_in_install_sh_are_those_of_the_files():
    """After a change of a file: integrations/messages-reader/sums.sh."""
    text = (FOLDER / "install.sh").read_text()
    for name in SOURCES:
        sum_ = hashlib.sha256((FOLDER / name).read_bytes()).hexdigest()
        assert f"\n{sum_}  {name}\n" in text, f"{name} changed: run sums.sh"
    included = {x for n in ("reader.c", "allow.c", "chats.c", "locked.h", "list.h") for x in re.findall(r'#include "(.*?)"', (FOLDER / n).read_text())}  # fmt: skip
    assert included == {"locked.h", "list.h"}


def test_printing_changes_nothing(mac: Mac):
    command = mac.command()
    assert hashlib.sha256(mac.install.read_bytes()).hexdigest() in command
    assert not mac.place.exists() and not mac.log.exists()


def test_install_makes_everything_roots_alone(mac: Mac):
    r = mac.go()
    assert r.returncode == 0, r.stderr
    everything = ["allow-chats", "allowed", "chats-helper", "chats.log", "messages-reader", "password", "reader.log", "uninstall"]  # fmt: skip
    assert mac.made() == everything
    modes = {p.name: p.stat().st_mode & 0o777 for p in mac.place.iterdir()}
    assert modes == {"allow-chats": 0o755, "allowed": 0o644, "chats-helper": 0o755, "chats.log": 0o644, "messages-reader": 0o755, "password": 0o600, "reader.log": 0o644, "uninstall": 0o755}  # fmt: skip
    assert "a long password" not in (mac.place / "password").read_text() + r.stdout + r.stderr
    chats = plistlib.loads((mac.plist.parent / f"{CHATS}.plist").read_bytes())
    # root's own program: no other user name, and a socket that only he may open
    assert (
        chats["ProgramArguments"] == [str(mac.place / "chats-helper")] and "UserName" not in chats
    )
    assert chats["Sockets"] == {
        "Chats": {"SockPathName": str(mac.place / "chats.sock"), "SockPathOwner": the_user(), "SockPathMode": 0o600}
    }  # fmt: skip
    assert mac.place.stat().st_mode & 0o777 == 0o755 and (mac.place / "allowed").read_bytes() == b""
    for path in (mac.place, mac.plist, *mac.place.iterdir()):
        assert path.stat().st_uid == (the_user() if path.name == "reader.log" else os.getuid())
    assert mac.plist.stat().st_mode & 0o777 == 0o644 and plist_is_valid(mac.plist)
    plist = plistlib.loads(mac.plist.read_bytes())
    # launchd starts the program itself, as him; the socket is made by launchd in root's folder
    assert plist["ProgramArguments"] == [str(mac.place / "messages-reader")]
    assert plist["UserName"] == pwd.getpwuid(the_user()).pw_name and plist["Label"] == LABEL
    assert plist["Sockets"] == {
        "Reader": {"SockPathName": str(mac.place / "reader.sock"), "SockPathOwner": the_user(), "SockPathMode": 0o600}
    }  # fmt: skip
    assert "EnvironmentVariables" not in plist and plist["ThrottleInterval"] >= 10
    calls = mac.log.read_text()
    assert f"--sign - --identifier {LABEL} --options runtime" in calls
    assert f"bootstrap system {mac.plist}" in calls and "gui/" not in calls
    assert (
        f"give Full Disk Access to exactly this file:\n  {mac.place / 'messages-reader'}"
        in r.stdout
    )
    assert list((mac.top.parent / "var-root").iterdir()) == []  # its copies are gone


def test_an_installed_reader_is_left_as_it_is(mac: Mac):
    """It holds Full Disk Access: only --replace goes over it."""
    assert mac.go().returncode == 0
    (mac.place / "allowed").write_text("5 chat\n")
    reader = mac.place / "messages-reader"
    was = (
        reader.stat().st_ino,
        reader.stat().st_mtime_ns,
        reader.read_bytes(),
        mac.plist.read_bytes(),
    )
    password = (mac.place / "password").read_text()
    Path(mac.log).write_text("")
    mac.typed = ("another password", "another password")  # a forgotten one is replaced so
    r = mac.go()
    assert r.returncode == 0, r.stderr
    assert "Full Disk Access stays" in r.stdout and "give Full Disk Access" not in r.stdout
    assert (reader.stat().st_ino, reader.stat().st_mtime_ns, reader.read_bytes(), mac.plist.read_bytes()) == was  # fmt: skip
    calls = Path(mac.log).read_text()
    assert f"bootout system/{LABEL}" not in calls and f"--identifier {LABEL}" not in calls
    assert (mac.place / "password").read_text() != password
    assert (mac.place / "allowed").read_text() == "5 chat\n"
    command = mac.command()
    assert command.endswith(' ""')
    assert mac.go(command.removesuffix(' ""') + " --force").returncode == 1
    r = mac.go(command.removesuffix(' ""') + " --replace")
    assert r.returncode == 0, r.stderr
    assert reader.stat().st_ino != was[0] and "give Full Disk Access" in r.stdout
    assert (mac.place / "allowed").read_text() == "5 chat\n"


def test_without_a_password_nothing_changes(mac: Mac):
    mac.typed = ()
    r = mac.go()
    assert r.returncode == 1 and "no password was set" in r.stderr
    assert mac.made() == [] and not mac.plist.exists()
    mac.typed = ("a long password", "a long password")
    assert mac.go().returncode == 0
    held = {p.name: p.stat().st_ino for p in mac.place.iterdir()}
    mac.typed = ()
    assert mac.go().returncode == 1
    assert {p.name: p.stat().st_ino for p in mac.place.iterdir()} == held


@pytest.mark.parametrize("name", ["install.sh", *SOURCES])
def test_a_file_changed_after_the_review_is_not_installed(mac: Mac, name):
    command = mac.command()
    with (mac.repo / name).open("a") as f:
        f.write("\n# one more line\n" if name.endswith(".sh") else "\n/* one more line */\n")
    r = mac.go(command)
    assert r.returncode == 1 and "not the reviewed file" in r.stdout + r.stderr
    assert not mac.place.exists() and not mac.plist.exists()


@pytest.mark.parametrize(
    "folder", ["", "Library", "Library/LaunchDaemons", "Library/agent-infra-messages"]
)
def test_a_folder_others_can_write_is_refused(mac: Mac, folder):
    (mac.top / folder).mkdir(exist_ok=True)
    (mac.top / folder).chmod(0o775)
    r = mac.go()
    assert r.returncode == 1 and "is not root's alone" in r.stderr and mac.made() == []


def test_a_link_in_the_place_is_refused(mac: Mac, tmp_path):
    (tmp_path / "his").mkdir()
    mac.place.symlink_to(tmp_path / "his")
    r = mac.go()
    assert r.returncode == 1 and "is not a folder" in r.stderr
    assert list((tmp_path / "his").iterdir()) == []


def test_it_does_not_build_from_the_repository_itself(mac: Mac):
    mac.repo.chmod(0o775)
    r = mac.run(["/bin/bash", "-p", str(mac.install), str(mac.repo), ""])
    assert r.returncode == 1 and "not root's alone" in r.stderr and not mac.place.exists()
    assert (mac.repo / "reader.c").exists()


def test_not_without_sudo_nor_for_root(mac: Mac):
    for uid in ("0", "", "501x", "-1"):
        r = mac.go(SUDO_UID=uid)
        assert r.returncode == 1 and "with sudo" in r.stderr and not mac.place.exists()
    text = mac.install.read_text().replace(
        f"ROOT_ID={os.getuid()}\n", f"ROOT_ID={os.getuid() + 1}\n"
    )
    mac.install.write_text(text)
    r = mac.go()
    assert r.returncode == 1 and "run the command that install.sh prints" in r.stderr


def test_nothing_of_the_users_environment_reaches_the_build(mac: Mac, tmp_path):
    evil = tmp_path / "evil"
    evil.mkdir()
    mark = tmp_path / "ran"
    for name in ("mktemp", "cp", "shasum", "launchctl", "clang", "id"):
        executable(evil / name, f'#!/bin/sh\ntouch "{mark}"\nexit 1\n')
    (evil / "sqlite3.h").write_text("#error not this one\n")
    (evil / "env").write_text(f'touch "{mark}"\n')
    r = mac.go(
        PATH=f"{evil}:{mac.path}", CPATH=str(evil), BASH_ENV=str(evil / "env"), HOME=str(evil)
    )
    # BASH_ENV is read by the shell that stands for his Terminal here, before the command begins
    mark.unlink(missing_ok=True)
    assert r.returncode == 0, r.stderr
    r = mac.go(
        mac.command().removesuffix(' ""') + " --replace", PATH=f"{evil}:{mac.path}", CPATH=str(evil)
    )
    assert r.returncode == 0 and not mark.exists(), r.stderr


def test_an_old_reader_that_does_not_stop(mac: Mac):
    assert mac.go().returncode == 0
    Path(f"{mac.log}.stubborn").touch()
    first = (mac.place / "messages-reader").stat().st_ino
    r = mac.go(mac.command().removesuffix(' ""') + " --replace")
    assert r.returncode == 1 and "does not stop" in r.stderr
    assert (mac.place / "messages-reader").stat().st_ino == first
    r = mac.run([str(mac.place / "uninstall")])
    assert r.returncode == 1 and "still loaded, nothing was removed" in r.stderr
    assert mac.plist.exists() and "messages-reader" in mac.made()


def test_uninstall_takes_away_what_was_made(mac: Mac):
    assert mac.go().returncode == 0
    assert mac.run([str(mac.place / "uninstall"), "x"]).returncode == 2
    r = mac.run([str(mac.place / "uninstall")])
    assert r.returncode == 0, r.stderr
    assert "Full Disk Access" in r.stdout and not mac.place.exists() and not mac.plist.exists()
    assert mac.go().returncode == 0  # and it can be installed again
    (mac.place / "something").write_text("else")
    r = mac.run([str(mac.place / "uninstall")])
    assert r.returncode == 1 and mac.made() == ["something"]


@pytest.mark.guard
def test_no_deploy_script_builds_or_installs_it():
    named = [
        str(p.relative_to(ROOT))
        for top in ("scripts", "integrations", "ops")
        for p in (ROOT / top).rglob("*.sh")
        if p.parent != FOLDER and ("messages-reader" in p.read_text())
    ]
    assert named == []


def test_the_way_the_hub_wrote_the_list_itself_is_gone():
    for old in ("build.sh", "../launchd/install-messages-reader.sh", f"../launchd/{LABEL}.plist"):
        assert not (FOLDER / old).exists()
    for name in ("reader.c", "allow.c", "chats.c", "locked.h", "list.h"):
        text = (FOLDER / name).read_text()
        assert "agent-infra/messages-reader" not in text
    assert "open(" not in re.sub(r'"[^"]*"|/\*.*?\*/', "", (FOLDER / "reader.c").read_text(), flags=re.S).split("static const char *db_open")[0]  # fmt: skip
