"""make screens (NIGHT-15): the browser tests that what this branch changed can touch.

    uv run python scripts/screens.py [BASE]          run them; BASE defaults to the merge-base with main
    uv run python scripts/screens.py --hint [BASE]   one line when screen files changed and they have not passed on this state

For each changed file under hub/dashboard/static, hub/dashboard/templates and hub/console: the browser test files that name it, a
route that shows it, or one of its element ids; and always the ones that sweep many pages. Every browser test when it is loaded by
every page, was removed, or nothing names it. A hint for early, not the gate: ship runs them all in `make check`.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCREEN_DIRS = ("hub/dashboard/static/", "hub/dashboard/templates/", "hub/console/")
BASE_PAGE = "hub/dashboard/templates/console/base_console.html"
# the two ways a test gets a real browser (the same as the Makefile's BROWSER_FILES)
BROWSER = re.compile(r"tests\.console\.browser_page|import browser_page|\bq\.find_browser.")
SWEEPS = re.compile(r"\bqa\.PAGES\b|/dashboard/\{")  # goes through many pages: any screen
ROUTE = re.compile(r"""@router\.(?:get|post|put|delete)\(\s*["']([^"']*)["']""")
PREFIX = re.compile(r"""APIRouter\([^)]*?prefix=["']([^"']+)["']""", re.S)
IDS = re.compile(r"""\b(?:id|data-qa)=["']([A-Za-z][\w-]{2,})["']""")
JS_IDS = re.compile(r"""(?:getElementById\(\s*["']|["'`]#|data-qa=\\?["']?)([A-Za-z][\w-]{2,})""")


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    ).stdout


def base_of(root: Path, given: str = "") -> str:
    return given or git(root, "merge-base", "HEAD", "main").strip() or "HEAD"


def changed(root: Path, base: str) -> list[str]:
    """Screen files committed since `base`, plus what is modified or new in the checkout; removed ones too."""
    names = set(git(root, "diff", "--name-only", "--no-renames", f"{base}...HEAD").splitlines())
    names |= set(git(root, "diff", "--name-only", "--no-renames", "HEAD").splitlines())
    names |= set(git(root, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(n for n in names if n.startswith(SCREEN_DIRS))


def browser_tests(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted((root / "tests").rglob("test_*.py")):
        text = p.read_text()
        if BROWSER.search(text) and p.name != "test_browser_tests_are_serial.py":
            out[str(p.relative_to(root))] = text
    return out


class Screens:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.templates = {
            str(p.relative_to(root)): p.read_text()
            for p in (root / "hub/dashboard/templates").rglob("*.html")
        }
        self.python = {
            str(p.relative_to(root)): p.read_text() for p in (root / "hub").rglob("*.py")
        }

    def users(self, template: str) -> set[str]:
        """The template and every template that includes, imports or extends it, however far up."""
        found, todo = {template}, [template]
        while todo:
            name = todo.pop().removeprefix("hub/dashboard/templates/")
            for path, text in self.templates.items():
                if path not in found and re.search(
                    rf"""\{{%-?\s*(?:include|from|import|extends)\s+["']{re.escape(name)}["']""",
                    text,
                ):
                    found.add(path)
                    todo.append(path)
        return found

    def routes_of(self, module: str, seen: set[str] | None = None) -> set[str]:
        """The routes of this module; of one with none, those of the modules that import it."""
        seen = seen if seen is not None else set()
        seen.add(module)
        text = self.python[module]
        prefix = m.group(1) if (m := PREFIX.search(text)) else ""
        routes = {prefix + r for r in ROUTE.findall(text)}
        if routes:
            return routes
        package, stem = module.removesuffix(".py").rsplit("/", 1)
        dotted = package.replace("/", ".")
        imports = re.compile(
            rf"\b{re.escape(dotted)}\.{stem}\b|from {re.escape(dotted)} import [^\n(]*\b{stem}\b"
        )
        for other, body in self.python.items():
            if other not in seen and imports.search(body):
                routes |= self.routes_of(other, seen)
        return routes

    def marks(self, path: str) -> tuple[set[str], set[str], set[str]] | None:
        """(names, routes, element ids) a test may use for this file; None = it is on every page, or nothing can be told."""
        if path == BASE_PAGE or not (self.root / path).is_file():
            return None
        name = Path(path).name
        names, routes, ids = {name}, set(), set()
        if path.startswith("hub/console/"):
            if path not in self.python:
                return None
            routes = self.routes_of(path)
        else:
            if path.startswith("hub/dashboard/static/"):
                ids = set(JS_IDS.findall((self.root / path).read_text(errors="replace")))
                asks = re.compile(rf"""asset\(\s*["']{re.escape(name)}["']""")
                start = [t for t, text in self.templates.items() if asks.search(text)]
            else:
                ids = set(IDS.findall(self.templates[path]))
                start = [path]
            shown = set().union(*(self.users(t) for t in start)) if start else set()
            if not shown or BASE_PAGE in shown:
                return None
            for template in shown:
                inner = template.removeprefix("hub/dashboard/templates/")
                for module, text in self.python.items():
                    if f'"{inner}"' in text or f"'{inner}'" in text:
                        routes |= self.routes_of(module)
        return names, routes, ids


def _names_it(text: str, names: set[str], routes: set[str], ids: set[str]) -> bool:
    if any(n in text for n in names):
        return True
    for route in routes:
        still = route.split("{")[0]
        if route.rstrip("/") == "/dashboard":  # Home: the bare address, not one that goes on
            if re.search(r"""/dashboard/?(?=["'?])""", text):
                return True
            continue
        if len(still.rstrip("/")) <= len("/dashboard"):
            continue  # every dashboard address starts so: it says nothing
        end = r"(?![\w-])" if still == route else ""
        if re.search(re.escape(still) + end, text):
            return True
    return any(re.search(rf"""(?:#|data-qa=\\?["']?|getElementById\(\\?["']){re.escape(i)}(?![\w-])""", text) for i in ids)  # fmt: skip


def choose(root: Path, files: list[str]) -> tuple[list[str], str]:
    """(browser test files to run, why all of them when it is all of them)."""
    tests = browser_tests(root)
    screens = Screens(root)
    chosen: set[str] = set()
    for path in files:
        marks = screens.marks(path)
        if marks is None:
            return list(tests), f"{path} is on every page, gone, or not placed"
        named = {t for t, text in tests.items() if _names_it(text, *marks)}
        if not named:
            return list(tests), f"no browser test names {path}"
        chosen |= named
    if files:
        chosen |= {t for t, text in tests.items() if SWEEPS.search(text)}
    return sorted(chosen), ""


def state(root: Path) -> str:
    """This commit with whatever is modified or new on top of it."""
    h = hashlib.sha256((git(root, "rev-parse", "HEAD") + git(root, "diff", "HEAD")).encode())
    for name in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
        h.update(name.encode() + (root / name).read_bytes())
    return h.hexdigest()


def stamp(root: Path) -> Path:
    return (root / git(root, "rev-parse", "--git-dir").strip()).resolve() / "screens-passed"


def hint(root: Path, base: str) -> str:
    files = changed(root, base)
    mark = stamp(root)
    if not files or (mark.is_file() and mark.read_text().strip() == state(root)):
        return ""
    return f"screens: {len(files)} screen files changed and `make screens` has not passed on this state (a hint, not a block)"


def main(argv: list[str], root: Path = ROOT) -> int:
    args = [a for a in argv[1:] if a != "--hint"]
    base = base_of(root, args[0] if args else "")
    if "--hint" in argv:
        if line := hint(root, base):
            print(line)
        return 0
    files = changed(root, base)
    if not files:
        print("screens: no screen file changed since", base[:12])
        return 0
    tests, why = choose(root, files)
    said = f"all {len(tests)}: {why}" if why else f"{len(tests)} of {len(browser_tests(root))}"
    print(f"screens: {len(files)} screen files changed, browser test files: {said}", flush=True)
    before = state(root)
    done = subprocess.run(
        ["uv", "run", "pytest", "-q", "-n", "4", "--dist", "load", "--maxschedchunk=1", "-m", "serial", *tests],
        cwd=root,
        check=False,
    )  # fmt: skip
    if done.returncode == 0:
        stamp(root).write_text(before + "\n")
    return done.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
