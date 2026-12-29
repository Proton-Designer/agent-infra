"""What a recorded shell command proves about a named check: did the check run as named, and is the command's exit status the check's?

`shlex` splits the words; this module knows the few constructs that carry a status through: `&&`, pipes under `pipefail`, `;` under
`set -e`, subshells and groups, `sh -c`, and the wrappers our own rules ask for. Everything else proves nothing. A run that was
narrowed (`-k`, `--lf`, `--deselect`, PYTEST_ADDOPTS, ...) does not prove the wider one."""

from __future__ import annotations

import itertools
import re
import shlex
from collections.abc import Iterable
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
    noexec: bool = False  # the shell reads and runs nothing

    def at_worst(self, other: Flags) -> Flags:
        """What holds whichever of the two holds."""
        return Flags(
            self.errexit and other.errexit,
            self.pipefail and other.pipefail,
            self.noexec or other.noexec,
        )


@dataclass(frozen=True)
class Env:
    """The variables that change what a check does."""

    addopts: str = ""  # PYTEST_ADDOPTS
    makeflags: str = ""

    def assign(self, word: str) -> Env:
        m = _ASSIGN.fullmatch(word)
        name = _WATCHED.get(m[1]) if m else None
        return replace(self, **{name: m[2]}) if m and name else self

    def without(self, names: Iterable[str]) -> Env:
        return replace(self, **{_WATCHED[n]: "" for n in names if n in _WATCHED})


@dataclass(frozen=True)
class Command:
    """One simple command without the wrappers around it."""

    words: list[str]  # the program without its folder
    env: Env = Env()  # as this command sees it
    path: str = ""  # the program as it was called
    folders: list[str] = field(default_factory=list)  # where a wrapper made it run


_OPERATOR = re.compile(r"&&|\|\||\|&|;;|&>>|&>|>&|<&|<<<|<<-?|>>|>\||<>|[;&|()<>]")
_CONTROL = ("&&", "||", ";", "|", "&", "|&", ";;")
_GOES_ON = ("&&", "||", "|", "|&")
_HIDDEN = {c: chr(0xE000 + i) for i, c in enumerate("&|;()<>")}
_SHOWN = str.maketrans({v: k for k, v in _HIDDEN.items()})
_OUTPUT = chr(0xE0FF)  # stands for what a `...` prints: what runs in there has a status of its own
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
_WATCHED = {"PYTEST_ADDOPTS": "addopts", "MAKEFLAGS": "makeflags", "GNUMAKEFLAGS": "makeflags"}


def plain(command: str) -> str:
    return " ".join(command.replace("`", "").split())


def _quoted_hidden(text: str) -> str:
    """`text` with every quoted or escaped operator character replaced: shlex drops the quotes and with them the difference. What
    shlex does not know is taken out: a comment (to the hook's " ; ", a line's end), `...`, and the escapes of $'...'."""
    out, quote, i = [], "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            i += 1
            if quote == "$":
                c = _OUTPUT  # some character: which one says nothing about what ran
            else:
                out.append(c)
                c = _HIDDEN.get(text[i], text[i])
        elif c == "`" and quote not in ("'", "$"):
            end = re.compile(r"(?:[^`\\]|\\.)*`").match(text, i + 1)
            if not end:
                raise ValueError("an open `")
            i, c = end.end() - 1, _OUTPUT
        elif quote:
            if c == ("'" if quote == "$" else quote):
                quote = ""
            else:
                c = _HIDDEN.get(c, c)
        elif c in "'\"":
            quote = "$" if c == "'" and text[i - 1 : i] == "$" else c
        elif c == "#" and (not i or text[i - 1] in " ;&|()<>"):
            end = text.find(" ; ", i)
            i = len(text) if end < 0 else end
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _no_heredocs(words: list[str]) -> list[str]:
    """Without the text of a heredoc, which nobody runs (a newer hook leaves it out itself). [] when its end is not in sight."""
    out: list[str] = []
    i = 0
    while i < len(words):
        t = words[i]
        i += 1
        if not _is(t, "<<", "<<-") or i >= len(words):
            out.append(t)
            continue
        end = words[i]
        if words[i + 1 : i + 3] == [")", ")"]:  # arithmetic: it shifts bits
            out += [t, end]
            i += 1
            continue
        while i < len(words) and not _is(words[i], ";"):
            i += 1
        while i < len(words) and not (_is(words[i], ";") and words[i + 1 : i + 2] == [end]):
            i += 1
        if i >= len(words):
            return []
        i += 2
    return out


def tokens(command: str) -> list[str]:
    """Shell words, operators apart (`Op`), quotes honoured; [] when it cannot be read."""
    out: list[str] = []
    try:
        text = _quoted_hidden(" ".join(command.split()))
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        for t in lex:
            if t and set(t) <= set(_HIDDEN):
                out += [Op(o) for o in _OPERATOR.findall(t)]
            else:
                out.append(t.translate(_SHOWN))
    except ValueError:
        return []
    return _no_heredocs(out)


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
        elif t == ";" and _is(t, ";") and ops and not parts[-1] and ops[-1] in _GOES_ON:
            pass  # the line ended after `&&`: the command goes on in the next one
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


_SAYS_ONLY = {"--help", "-h", "--version", "-V"}  # with one of these a wrapper runs nothing


def _unwrap(words: list[str], env: Env = Env()) -> Command:
    """The command inside the wrappers our own rules ask for: agent-job, uv run, env, nice, timeout, `python -m`."""
    w = _without_redirections(words)
    folders: list[str] = []
    while w:
        head = w[0].rsplit("/", 1)[-1]
        if m := _ASSIGN.fullmatch(w[0]):
            env = env.assign(m[0])
            w = w[1:]
        elif head in _WRAPPERS:
            rest = w[1:]
            if head == "agent-job":
                if rest[:1] == [] or rest[0] not in _LANES:
                    break  # status, pass: runs nothing
                rest = rest[1:]
            given, rest = _options(rest, _WRAPPERS[head])
            names = {n for n, _ in given}
            if names & _SAYS_ONLY or (head == "command" and "-v" in names):
                break
            if head == "env":
                env = Env() if "-i" in names else env.without(v for n, v in given if n == "-u")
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
            if _SAYS_ONLY & {n for n, _ in given}:
                break
            folders += [v for n, v in given if n == "--directory"]
            w = rest  # `-m x` / `--module x`: the option is gone, the module's name is what runs
        elif head == "perl" and w[1:2] == ["-e"] and "exec @ARGV" in " ".join(w[2:3]):
            w = w[3:]
        elif re.fullmatch(r"python[\d.]*", head):
            given, rest = _options(w[1:], {"-X", "-W", "-m"})
            at = next((i for i, (n, _) in enumerate(given) if n == "-m"), -1)
            if at < 0 or not given[at][1] or _SAYS_ONLY & {n[:2] for n, _ in given[:at]}:
                break
            after = w[1 + sum(2 if n in ("-X", "-W", "-m") else 1 for n, _ in given[: at + 1]) :]
            w = [given[at][1], *after]
        else:
            break
    return Command([w[0].rsplit("/", 1)[-1], *w[1:]], env, w[0], folders) if w else Command([])


# ---- narrowed runs -------------------------------------------------------------------------------------------------------------
_NO_RUN = {"--collect-only", "--co", "--dry-run", "--help", "--version"}
_NARROWS = {
    "pytest": {
        "--deselect", "--ignore", "--ignore-glob", "--lf", "--last-failed", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
        "--setup-only", "--setup-plan", "--fixtures", "--fixtures-per-test", "--markers", "--cache-show", "--picked", "--testmon",
        "--config-file",
    },
    "ruff": {
        "--exit-zero", "-e", "--select", "--ignore", "--extend-ignore", "--per-file-ignores", "--exclude", "--extend-exclude", "-h",
    },
    "go": {"-run", "-skip", "-short", "-list"},
    "cargo": {"--no-run", "--exclude", "--skip"},
}  # fmt: skip
# programs whose arguments are what to look at: a path given to a check that named none makes it a smaller one
_TAKES_PATHS = {"pytest": 0, "ruff": 1, "pyright": 0, "mypy": 0}  # words before the paths
_BARE = re.compile(r"-[qvxsl]+|--(?:quiet|verbose|exitfirst|ff|nf|check|strict|frozen)")
# for make the other way round: what leaves a check whole. -i hides its failure, -n and -t run nothing, -f and -C are other rules
_MAKE_KEEPS = re.compile(
    r"-[jkswOBlSdr\d]+|--(?:jobs|keep-going|silent|quiet|(?:no-)?print-directory|output-sync|always-make|load-average|trace)"
)
_NARROWING_VARS = re.compile(
    r"(?:SHELL|\.SHELLFLAGS|MAKEFILES|ARGS|PYTEST_?ARGS|TEST_?ARGS|TESTS?|ONLY|SKIP|FILTER|K)"
)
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
        if program == "make" and a.startswith("-") and not _MAKE_KEEPS.fullmatch(name):
            return True
        if program == "make" and (m := _ASSIGN.fullmatch(a)):
            if _env_narrows(program, Env().assign(a)) or m[2].split()[:1] in _DO_NOTHING:
                return True
            if m[2] and _NARROWING_VARS.fullmatch(m[1]):
                return True
        if program == "pytest" and a.startswith("-") and not a.startswith("--"):
            for c in a[1:]:  # -k, -m, also inside a cluster (-qk expr)
                if c in "kmchV":
                    return True
                if c in "npoWr":  # the rest is its value
                    break
        if program == "pytest" and name in ("-o", "--override-ini"):
            if _INI.match(value or "".join(extra[i + 1 : i + 2])):
                return True
    return False


_DO_NOTHING = (["true"], [":"], ["echo"], ["/bin/true"], ["/usr/bin/true"])


def _env_narrows(program: str, env: Env) -> bool:
    try:
        opts, flags = shlex.split(env.addopts), shlex.split(env.makeflags)
    except ValueError:
        return True
    if flags and not flags[0].startswith("-") and "=" not in flags[0]:
        flags[0] = "-" + flags[0]  # make takes the first letters without a dash
    if program == "make" and _narrows("make", [f for f in flags if f != "--"]):
        return True
    return _narrows("pytest", opts) or bool(_paths(opts))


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
    called, named = ("/" + c.path.removeprefix("./") for c in (cmd, want))
    if not (called.endswith(named) or named.endswith(called)):
        return False  # another folder's script of that name
    extra = _extra(here, there)
    if extra is None:
        return False
    program = there[0]
    if _narrows(program, extra):
        return False
    if (first := _TAKES_PATHS.get(program)) is not None:
        if not _paths(there[1 + first :]) and _paths(here[1 + first :]):
            return False
    return cmd.env == want.env or not _env_narrows(program, cmd.env)


# ---- does the status come through? ----------------------------------------------------------------------------------------------
_OPENERS = ("then", "else", "do", "if", "elif", "while", "until", "!")
_CLOSERS = ("fi", "done", "esac", "else", "elif", "}")
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")


def _set_flags(args: list[str], flags: Flags) -> tuple[Flags, str, list[str]]:
    """(the flags after `set`-like arguments, the letters given, the words after them)."""
    w, letters = list(args), ""
    while w and len(w[0]) > 1 and w[0][0] in "-+":
        a, w = w[0], w[1:]
        if a == "--":
            break
        if a.startswith("--"):
            if a in ("--rcfile", "--init-file"):
                w = w[1:]
            if a in _SAYS_ONLY:
                flags = replace(flags, noexec=True)
            continue
        on = a[0] == "-"
        letters += a[1:] if on else ""
        if "e" in a[1:]:
            flags = replace(flags, errexit=on)
        if "n" in a[1:] and on:
            flags = replace(flags, noexec=True)
        for _ in range(a[1:].count("o") + a[1:].count("O")):
            name, w = "".join(w[:1]), w[1:]
            if name in ("pipefail", "errexit", "noexec"):
                flags = replace(flags, **{name: on})
    return flags, letters, w


def _script(words: list[str]) -> tuple[str, Flags]:
    """The script of `sh -c <script>` and the flags it starts with; "" for anything else."""
    if not words or words[0] not in _SHELLS:
        return "", Flags()
    flags, letters, rest = _set_flags(words[1:], Flags())
    return (rest[0] if rest and "c" in letters and not flags.noexec else ""), flags


def _command_word(part: list[str]) -> list[str]:
    return list(itertools.dropwhile(_OPENERS.__contains__, part))


def _before(parts: list[list[str]], ops: list[str], flags: Flags, env: Env) -> tuple[Flags, Env]:
    """What `set`, `export` and assignments before a command change for it. What may not have run (`x && set -e;`, inside an `if`)
    can only take away."""

    def surely(i: int, w: list[str]) -> bool:
        first = i == 0 or ops[i - 1] in (";", "&")
        return w == parts[i] and (first or all(op == "&&" for op in ops[i:]))

    for i, p in enumerate(parts):
        if isinstance(p, Group):
            if not p.subshell:
                inner, joins = _split(list(p))
                flags = flags.at_worst(_before(inner, [*joins, ";"], flags, env)[0])
            continue
        w = _command_word(p)
        if not w or ops[i] in ("|", "&", "|&"):
            continue
        if w[0] in ("set", "setopt"):
            args = w[1:] if w[0] == "set" else [x for name in w[1:] for x in ("-o", name)]
            changed = _set_flags(args, flags)[0]
            flags = changed if surely(i, w) else flags.at_worst(changed)
        elif w[0] == "eval":
            flags = flags.at_worst(Flags(noexec=flags.noexec))  # whatever it says
        elif w[0] == "unset" and surely(i, w):
            env = env.without(w[1:])
        elif w[0] in _DECLARES or all(_ASSIGN.fullmatch(x) for x in w):
            for x in w:
                env = env.assign(x)
    return flags, env


_DECLARES = ("export", "declare", "typeset", "readonly", "local")
_LEAVES = re.compile(r"\b(?:exit|return|exec)\b")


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
        w = _command_word(p)
        if w[:1] == ["exec"]:
            return False
        if w[:1] in (["trap"], ["eval"]) and _LEAVES.search(" ".join(w[1:])):
            return False  # with a status we cannot tell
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


def _renamed(words: list[str]) -> set[str]:
    """The names a text gives a meaning of its own: functions and aliases."""
    out = {words[i + 1] for i, t in enumerate(words[:-1]) if t == "function"}
    out |= {words[i - 1] for i in range(1, len(words) - 1) if _call_brackets(words, i)}
    for i, t in enumerate(words):
        if t == "alias":
            rest = itertools.takewhile(lambda w: not isinstance(w, Op), words[i + 1 :])
            out |= {w.partition("=")[0] for w in rest if "=" in w}
    return out


def _call_brackets(words: list[str], i: int) -> bool:
    return (
        _is(words[i], "(") and _is(words[i + 1], ")") and not words[i - 1].endswith(("=", "$"))
    )  # `a=()` is an array


def _proves(words: list[str], want: list[str], flags: Flags, env: Env, sets: bool) -> bool:
    """`sets`: does `set -e` count here (the shell ignores it inside a group that stands before && or ||)?"""
    parts, ops = _split(words)
    steps, joins = _split(want)
    if not steps:
        return False
    n = len(parts) - len(steps)
    renamed = _renamed(words)
    if len(steps) > 1:
        # several steps named: the command must end with exactly them
        opts = _before(parts[:n], ops[:n], flags, env)[1] if n > 0 else env
        led = n == 0 or (
            n > 0 and (ops[n - 1] == "&&" or (ops[n - 1] == ";" and _only_settings(parts[:n])))
        )
        if led and not renamed and ops[n:] == joins and _reached(parts[:n], ops[:n]):
            if all(
                not isinstance(a, Group)
                and not isinstance(b, Group)
                and _matches(_unwrap(a, opts), _unwrap(b))
                for a, b in zip(parts[n:], steps, strict=True)
            ):
                return True
    single = _unwrap(steps[0]) if len(steps) == 1 and not isinstance(steps[0], Group) else None
    for i, part in enumerate(parts):
        now, opts = _before(parts[:i], ops[:i], flags, env)
        now = now if sets else replace(now, errexit=False)
        if now.noexec or (renamed and renamed & {w.rsplit("/", 1)[-1] for w in part}):
            continue
        if not _reached(parts[:i], ops[:i]) or not _kept(parts[i + 1 :], ops[i:], now):
            continue
        if isinstance(part, Group):
            alone = not any(op in ("&&", "||") for op in ops[i : i + 1])
            if _proves(list(part), want, now, opts, sets and alone):
                return True
            continue
        if any(_is(w, ")") for w in part):  # the end of a substitution whose start was masked
            continue
        cmd = _unwrap(part, opts)
        if single and _matches(cmd, single):
            return True
        # one shell for several checks: the same rules again inside it, and the shell's own status is judged above
        script, inside = _script(cmd.words)
        if script and _proves(tokens(script), want, inside, cmd.env, True):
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
    want = tokens(plain(wanted))
    return bool(want) and _proves(tokens(command), want, Flags(), Env(), True)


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
