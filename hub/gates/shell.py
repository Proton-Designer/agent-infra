"""What a recorded shell command proves about a named check: did the check run as named, and is the command's exit status the check's?

`shlex` splits the words; this module knows the few constructs that carry a status through: `&&`, pipes under `pipefail`, `;` under
`set -e`, subshells and groups, `sh -c`, and the wrappers our own rules ask for. Everything else proves nothing. A run that was
narrowed (`-k`, `--lf`, `--deselect`, PYTEST_ADDOPTS, ...) does not prove the wider one."""

from __future__ import annotations

import itertools
import re
import shlex
from dataclasses import dataclass, field, replace

CUT = "\u2026"  # ends a command too long to keep whole: it then proves nothing


class Op(str):
    """An operator of the shell. The same characters inside quotes are a plain word."""


class Group(list[str]):
    """The words inside `( ... )` or `{ ...; }`."""

    subshell = True


@dataclass(frozen=True)
class Flags:
    errexit: bool = False
    pipefail: bool = False


@dataclass(frozen=True)
class Command:
    """One simple command without the wrappers around it."""

    words: list[str]
    addopts: str = ""  # PYTEST_ADDOPTS as this command sees it
    folders: list[str] = field(default_factory=list)  # where a wrapper made it run


_OPERATOR = re.compile(r"&&|\|\||\|&|;;|&>>|&>|>&|<&|<<<|<<-?|>>|>\||<>|[;&|()<>]")
_CONTROL = ("&&", "||", ";", "|", "&", "|&", ";;")
_HIDDEN = {c: chr(0xE000 + i) for i, c in enumerate("&|;()<>")}
_SHOWN = str.maketrans({v: k for k, v in _HIDDEN.items()})


def plain(command: str) -> str:
    return " ".join(command.replace("`", "").split())


def _quoted_hidden(text: str) -> str:
    """`text` with every quoted or escaped operator character replaced: shlex drops the quotes and with them the difference."""
    out, quote, i = [], "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            out.append(c)
            i += 1
            c = _HIDDEN.get(text[i], text[i])
        elif quote:
            if c == quote:
                quote = ""
            else:
                c = _HIDDEN.get(c, c)
        elif c in "'\"":
            quote = c
        out.append(c)
        i += 1
    return "".join(out)


def tokens(command: str) -> list[str]:
    """Shell words, operators apart (`Op`), quotes honoured; [] when it cannot be read."""
    lex = shlex.shlex(_quoted_hidden(plain(command)), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    out: list[str] = []
    try:
        for t in lex:
            if t and set(t) <= set(_HIDDEN):
                out += [Op(o) for o in _OPERATOR.findall(t)]
            else:
                out.append(t.translate(_SHOWN))
    except ValueError:
        return []
    return out


def _is(t: str, *ops: str) -> bool:
    return isinstance(t, Op) and t in ops


def _split(words: list[str]) -> tuple[list[list[str]], list[str]]:
    """(the commands of a list, the operators between them); ([], []) when brackets do not match."""
    parts: list[list[str]] = [[]]
    ops: list[str] = []
    i = 0
    while i < len(words):
        t = words[i]
        brace = t == "{" and not parts[-1]
        if _is(t, "(") or brace:
            depth, j = 1, i + 1
            while j < len(words):
                if brace:  # `}` closes only where a command could start
                    first = _is(words[j - 1], *_CONTROL, "(") or words[j - 1] == "{"
                    depth += (first and words[j] == "{") - (first and words[j] == "}")
                else:
                    depth += _is(words[j], "(") - _is(words[j], ")")
                if not depth:
                    break
                j += 1
            if depth:
                return [], []
            if not parts[
                -1
            ]:  # anywhere else it is a substitution, an array or a function: not a command of this list
                parts[-1] = Group(words[i + 1 : j])
                parts[-1].subshell = not brace  # type: ignore[attr-defined]
            i = j
        elif _is(t, *_CONTROL):
            ops.append(t)
            parts.append([])
        elif not isinstance(parts[-1], Group):  # after a group only redirections can follow
            parts[-1].append(t)
        i += 1
    while len(parts) > 1 and not parts[-1] and ops[-1] == ";":  # a trailing ";" runs nothing
        parts.pop()
        ops.pop()
    return parts, ops


def _without_redirections(words: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for t in words:
        if skip:
            skip = False
        elif isinstance(t, Op):
            if out and out[-1].isdigit():
                out.pop()
            skip = True
        else:
            out.append(t)
    return out


_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_LANES = ("test", "build", "deploy")
# wrapper -> its options that take a value as the next word
_WRAPPERS: dict[str, set[str]] = {
    "time": {"-f", "-o"},
    "heavy.sh": set(),
    "env": {"-u", "--unset", "-C", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "gtimeout": {"-k", "--kill-after", "-s", "--signal"},
    "caffeinate": {"-t", "-w"},
    "stdbuf": {"-i", "-o", "-e"},
    "nohup": set(),
    "exec": {"-a"},
    "command": set(),
    "agent-job": {"--what"},
}
_UV = {
    "--directory", "--project", "--config-file", "--cache-dir", "--color", "--allow-insecure-host", "--with", "--with-editable",
    "--with-requirements", "--extra", "--no-extra", "--group", "--no-group", "--only-group", "--env-file", "--package",
    "--no-install-package", "--index", "--default-index", "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
    "-P", "--upgrade-package", "--reinstall-package", "--refresh-package", "--resolution", "--prerelease", "--exclude-newer",
    "--link-mode", "-C", "--config-setting", "--no-build-package", "--no-binary-package", "--python-platform", "-p", "--python",
}  # fmt: skip


def _options(w: list[str], takes: set[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """([(option, its value)], the words after the options)."""
    seen = []
    while w and w[0].startswith("-") and w[0] != "-":
        name, eq, value = w[0].partition("=")
        w = w[1:]
        if name == "--":
            break
        if name in takes and not eq and w:
            value, w = w[0], w[1:]
        seen.append((name, value))
    return seen, w


def _unwrap(words: list[str], addopts: str = "") -> Command:
    """The command inside the wrappers our own rules ask for: agent-job, uv run, env, nice, timeout, `python -m`."""
    w = _without_redirections(words)
    folders: list[str] = []
    while w:
        head = w[0].rsplit("/", 1)[-1]
        if m := _ASSIGN.fullmatch(w[0]):
            addopts = m[2] if m[1] == "PYTEST_ADDOPTS" else addopts
            w = w[1:]
        elif head in _WRAPPERS:
            rest = w[1:]
            if head == "agent-job":
                if rest[:1] == [] or rest[0] not in _LANES:
                    break  # status, pass: runs nothing
                rest = rest[1:]
            given, rest = _options(rest, _WRAPPERS[head])
            names = [n for n, _ in given]
            if head == "command" and {"-v", "-V"} & set(names):
                break
            if head == "env":
                addopts = "" if {("-u", "PYTEST_ADDOPTS"), ("-i", "")} & set(given) else addopts
                folders += [v for n, v in given if n in ("-C", "--chdir")]
            if head.endswith("timeout"):
                rest = rest[1:]  # how long
            w = rest
        elif head == "uv":
            given, rest = _options(w[1:], _UV)
            if rest[:1] != ["run"]:
                break
            more, rest = _options(rest[1:], _UV)
            given += more
            folders += [v for n, v in given if n == "--directory"]
            w = rest  # `-m x` / `--module x`: the option is gone, the module's name is what runs
        elif head == "perl" and w[1:2] == ["-e"] and "exec @ARGV" in " ".join(w[2:3]):
            w = w[3:]
        elif re.fullmatch(r"python[\d.]*", head):
            given, rest = _options(w[1:], {"-X", "-W", "-m"})
            at = next((i for i, (n, _) in enumerate(given) if n == "-m"), -1)
            if at < 0 or not given[at][1]:
                break
            after = w[1 + sum(2 if n in ("-X", "-W", "-m") else 1 for n, _ in given[: at + 1]) :]
            w = [given[at][1], *after]
        else:
            break
    return Command([w[0].rsplit("/", 1)[-1], *w[1:]] if w else [], addopts, folders)


# ---- narrowed runs -------------------------------------------------------------------------------------------------------------
_NO_RUN = {"--collect-only", "--co", "--dry-run", "--help", "--version"}
_NARROWS = {
    "pytest": {
        "--deselect", "--ignore", "--ignore-glob", "--lf", "--last-failed", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
        "--setup-only", "--setup-plan", "--fixtures", "--fixtures-per-test", "--markers", "--cache-show", "--picked", "--testmon",
    },
    "make": {"-n", "--just-print", "--recon", "-q", "--question", "-t", "--touch"},
    "ruff": {"--exit-zero", "-e", "--select", "--ignore", "--exclude", "--extend-exclude"},
    "go": {"-run", "-skip", "-short", "-list"},
    "cargo": {"--no-run", "--exclude", "--skip"},
}  # fmt: skip
# programs whose arguments are what to look at: a path given to a check that named none makes it a smaller one
_TAKES_PATHS = {"pytest": 0, "ruff": 1, "pyright": 0, "mypy": 0}  # words before the paths
_BARE = re.compile(r"-[qvxsl]+|--(?:quiet|verbose|exitfirst|ff|nf|check|strict|frozen)")
_NARROWING_VARS = re.compile(r"(?:ARGS|PYTEST_?ARGS|TEST_?ARGS|TESTS?|ONLY|SKIP|FILTER|K)")
_INI = re.compile(r"(?:addopts|testpaths|norecursedirs|python_\w+)\b")


def _paths(args: list[str]) -> list[str]:
    """Arguments that are no options ("." is everything). One after an option we do not know may be its value: not counted."""
    return [
        a
        for i, a in enumerate(args)
        if not a.startswith("-")
        and a not in (".", "./")
        and (i == 0 or not args[i - 1].startswith("-") or _BARE.fullmatch(args[i - 1]))
    ]


def _narrows(program: str, extra: list[str]) -> bool:
    """Do these arguments, added to the check, make it look at less, or run nothing?"""
    for i, a in enumerate(extra):
        name, _, value = a.partition("=")
        if name in _NO_RUN or name in _NARROWS.get(program, ()):
            return True
        if program == "make" and (m := _ASSIGN.fullmatch(a)):
            if m[1] == "PYTEST_ADDOPTS" and _addopts_narrow(m[2]):
                return True
            if m[2] and _NARROWING_VARS.fullmatch(m[1]):
                return True
        if program == "pytest" and a.startswith("-") and not a.startswith("--"):
            for c in a[1:]:  # -k, -m, also inside a cluster (-qk expr)
                if c in "km":
                    return True
                if c in "npocWr":  # the rest is its value
                    break
        if program == "pytest" and name in ("-o", "--override-ini"):
            if _INI.match(value or "".join(extra[i + 1 : i + 2])):
                return True
    return False


def _addopts_narrow(value: str) -> bool:
    try:
        args = shlex.split(value)
    except ValueError:
        return True
    return _narrows("pytest", args) or bool(_paths(args))


def _extra(cmd: list[str], want: list[str]) -> list[str] | None:
    """What `cmd` says beyond `want`; None when it is another command. Where plain flags and paths are all that is named, their
    order says nothing."""
    n = len(want)
    if n and cmd[:n] == want:
        return cmd[n:]
    if not want or cmd[:1] != want[:1] or want[0] not in _TAKES_PATHS:
        return None
    if any(a.startswith("-") and not _BARE.fullmatch(a) for a in want[1:]):
        return None
    rest = list(cmd[1:])
    for a in want[1:]:
        if a not in rest or (not a.startswith("-") and a not in _paths(cmd[1:])):
            return None
        rest.remove(a)
    return rest


def _matches(cmd: Command, want: Command) -> bool:
    here, there = ([w.removeprefix("./") or w for w in c.words] for c in (cmd, want))
    extra = _extra(here, there)
    if extra is None:
        return False
    program = there[0]
    if _narrows(program, extra):
        return False
    if (first := _TAKES_PATHS.get(program)) is not None:
        if not _paths(there[1 + first :]) and _paths(here[1 + first :]):
            return False
    return cmd.addopts == want.addopts or not _addopts_narrow(cmd.addopts)


# ---- does the status come through? ----------------------------------------------------------------------------------------------
_OPENERS = ("then", "else", "do", "if", "elif", "while", "until", "!")
_CLOSERS = ("fi", "done", "esac", "else", "elif", "}")
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")


def _set_flags(args: list[str], flags: Flags) -> tuple[Flags, str, list[str]]:
    """(the flags after `set`-like arguments, the letters given, the words after them)."""
    w, letters = list(args), ""
    while w and len(w[0]) > 1 and w[0][0] in "-+":
        a, w = w[0], w[1:]
        if a.startswith("--"):
            if a in ("--rcfile", "--init-file"):
                w = w[1:]
            continue
        on = a[0] == "-"
        letters += a[1:] if on else ""
        if "e" in a[1:]:
            flags = replace(flags, errexit=on)
        for _ in range(a[1:].count("o") + a[1:].count("O")):
            name, w = "".join(w[:1]), w[1:]
            if name in ("pipefail", "errexit"):
                flags = replace(flags, **{name: on})
    return flags, letters, w


def _script(words: list[str]) -> tuple[str, Flags]:
    """The script of `sh -c <script>` and the flags it starts with; "" for anything else."""
    if not words or words[0] not in _SHELLS:
        return "", Flags()
    flags, letters, rest = _set_flags(words[1:], Flags())
    return (rest[0] if rest and "c" in letters and "n" not in letters else ""), flags


def _before(
    parts: list[list[str]], ops: list[str], flags: Flags, addopts: str
) -> tuple[Flags, str]:
    """What `set`, `export` and assignments before a command change for it."""
    for i, p in enumerate(parts):
        if isinstance(p, Group) or not p or ops[i] in ("|", "||", "&", "|&"):
            continue
        if p[0] in ("set", "setopt"):
            args = p[1:] if p[0] == "set" else [x for name in p[1:] for x in ("-o", name)]
            flags = _set_flags(args, flags)[0]
        elif p[0] == "unset" and "PYTEST_ADDOPTS" in p:
            addopts = ""
        elif p[0] == "export" or all(_ASSIGN.fullmatch(x) for x in p):
            for x in p:
                if (m := _ASSIGN.fullmatch(x)) and m[1] == "PYTEST_ADDOPTS":
                    addopts = m[2]
    return flags, addopts


def _reached(parts: list[list[str]], ops: list[str]) -> bool:
    """With the whole list ending in 0, did the command after these run?"""
    k = len(ops)
    while k and ops[k - 1] in ("|", "|&"):  # to the start of its pipeline
        k -= 1
    if k and ops[k - 1] == "||":
        return False
    for i, p in enumerate(parts):
        if isinstance(p, Group):
            if not p.subshell and not _reached(*_split(list(p))):
                return False
            continue
        w = list(itertools.dropwhile(_OPENERS.__contains__, p))
        if w[:1] == ["exec"]:
            return False
        if w[:1] in (["exit"], ["return"]):  # fine only when it leaves with a failure
            code = "".join(w[1:2])
            failed = code in ("", "$?") and i > 0 and ops[i - 1] == "||"
            if not failed and not re.fullmatch(r"[1-9]\d*", code):
                return False
    return True


def _kept(parts: list[list[str]], ops: list[str], flags: Flags) -> bool:
    """Is a failure of the command before these still seen in the list's exit status?"""
    joined = False
    for op in ops:
        if op == "&&":
            joined = True  # `set -e` does not end the shell for it any more
        elif op in ("|", "|&"):
            if not flags.pipefail:
                return False
        elif op == ";" and flags.errexit and not joined:
            return not any(p and p[0] in _CLOSERS for p in parts if not isinstance(p, Group))
        else:
            return False
    return True


def _proves(words: list[str], want: list[str], flags: Flags, addopts: str, sets: bool) -> bool:
    """`sets`: does `set -e` count here (the shell ignores it inside a group that stands before && or ||)?"""
    parts, ops = _split(words)
    steps, joins = _split(want)
    if not steps:
        return False
    n = len(parts) - len(steps)
    if len(steps) > 1:
        # several steps named: the command must end with exactly them
        opts = _before(parts[:n], ops[:n], flags, addopts)[1] if n > 0 else addopts
        led = n == 0 or (
            n > 0 and (ops[n - 1] == "&&" or (ops[n - 1] == ";" and _only_settings(parts[:n])))
        )
        if led and ops[n:] == joins and _reached(parts[:n], ops[:n]):
            if all(
                not isinstance(a, Group)
                and not isinstance(b, Group)
                and _matches(_unwrap(a, opts), _unwrap(b))
                for a, b in zip(parts[n:], steps, strict=True)
            ):
                return True
    single = _unwrap(steps[0]) if len(steps) == 1 and not isinstance(steps[0], Group) else None
    for i, part in enumerate(parts):
        now, opts = _before(parts[:i], ops[:i], flags, addopts)
        now = now if sets else replace(now, errexit=False)
        if not _reached(parts[:i], ops[:i]) or not _kept(parts[i + 1 :], ops[i:], now):
            continue
        if isinstance(part, Group):
            alone = not any(op in ("&&", "||") for op in ops[i : i + 1])
            if _proves(list(part), want, now, opts, sets and alone):
                return True
            continue
        cmd = _unwrap(part, opts)
        if single and _matches(cmd, single):
            return True
        # one shell for several checks: the same rules again inside it, and the shell's own status is judged above
        script, inside = _script(cmd.words)
        if script and _proves(tokens(script), want, inside, cmd.addopts, True):
            return True
    return False


def _only_settings(parts: list[list[str]]) -> bool:
    return all(
        not isinstance(p, Group)
        and p
        and (p[0] in ("set", "setopt", "export", "unset") or all(map(_ASSIGN.fullmatch, p)))
        for p in parts
    )


def ran(command: str, wanted: str) -> bool:
    """Did the command run `wanted` AND is its exit status the command's: nothing after it can swallow a failure (`| tail`,
    `; echo`, `|| true`, `&`), nothing before can have skipped it (`||`), and it was not narrowed. A cut command proves nothing."""
    if command.endswith(CUT):
        return False
    want = tokens(wanted)
    return bool(want) and _proves(tokens(command), want, Flags(), "", True)


def mentions(command: str, wanted: str) -> bool:
    """Does every word of `wanted` stand somewhere in the command? Then it may well have run, in a way that proves nothing."""
    there, want = (
        [w.removeprefix("./") for w in re.findall(r"[^\s'\"()|&;{}]+", plain(text))]
        for text in (command, wanted)
    )
    return bool(want) and set(want) <= set(there)


def _each(words: list[str]) -> list[Command]:
    """Every simple command in it, also inside groups and `sh -c`, in order."""
    out: list[Command] = []
    for part in _split(words)[0]:
        if isinstance(part, Group):
            out += _each(list(part))
            continue
        cmd = _unwrap(part)
        script, _ = _script(cmd.words)
        out.append(replace(cmd, words=[] if script else cmd.words))
        out += _each(tokens(script)) if script else []
    return out


def lines_in(command: str) -> list[str]:
    """The simple commands inside a recorded one, in words `ran` accepts. Which of them it proves is `ran`'s to say."""
    return [shlex.join(c.words) for c in _each(tokens(command)) if c.words]


def folders_in(command: str) -> list[str]:
    """Every folder the command goes to: `cd`, and wrappers that start in one (`uv run --directory`)."""
    out: list[str] = []
    for c in _each(tokens(command)):
        out += c.folders
        if c.words[:1] == ["cd"] and len(c.words) > 1:
            out.append(c.words[1])
    return out
