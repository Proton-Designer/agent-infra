"""What a sentence of his does and does not say. No model: fixed words, and when unsure the answer is "it doesn't say that".

Used twice: an agent that saves a fact must quote him, and the hub checks that the quote really says it (`supports`); and the
hub reads his own messages for the few statements it can recognise by itself (`statuses`). Both err towards saving nothing."""

from __future__ import annotations

import re

from hub.facts.rules import Mode

LIVE, PAUSED, ENDED = "live", "paused", "ended"
# the loose list: a status word anywhere in a clause. Only ever used to spot a contradiction, never to save
STATUS: dict[str, str] = {
    ENDED: r"ended|over|shut(?:ting)? (?:it |this |that )?down|closed(?: down)?|dead|killed|killing|dropped|dropping|"
    r"stopped|quit|done with|no longer (?:doing|running|working on|active|a thing)|not (?:doing|running|working on)|"
    r"finished with|wound down|abandoned|scrapped",
    PAUSED: r"paused|pausing|on hold|on pause|put(?:ting)? (?:it |this |that )?(?:aside|on ice)|shelved|on the back ?burner|"
    r"hold(?:ing)? off on|pause",
    LIVE: r"live|active|running|restarted|restarting|resumed|resuming|back on|started|launched|relaunched|resume|restart",
}  # fmt: skip
_STATUS = {k: re.compile(rf"\b(?:{v})\b", re.I) for k, v in STATUS.items()}
_VALUE_OF = {"active": LIVE, "running": LIVE, "live": LIVE, "paused": PAUSED, "on hold": PAUSED,
             "ended": ENDED, "over": ENDED, "stopped": ENDED, "closed": ENDED, "inactive": ENDED}  # fmt: skip

# The strict list: the whole clause must be one of these shapes, with @ where the name stands. "Blue Kite is over" is one;
# "the Blue Kite meeting is over", "Blue Kite is over budget" and "I stopped by Blue Kite" are not.
_LEAD = (
    r"[-*•#\s]*(?:(?:ok|okay|so|yes|yeah|yep|well|fyi|btw|by the way|update|note|reminder|decision|news|heads up|"
    r"actually|sadly|also|and|please|just|as of (?:now|today))\b:?\s*)*"
)
_ADV = r"(?:(?:now|just|officially|finally|completely|fully|already|totally|currently|also|sadly|all)\s+)*"
_NOW = r"now|right now|officially|completely|as of (?:now|today)"
_GOOD = rf"{_NOW}|for good|permanently"
_MONTH = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
)
_PAST = (
    rf"{_GOOD}|today|yesterday|(?:earlier )?this (?:week|month|year)|"
    rf"last (?:week|month|year|spring|summer|fall|autumn|winter|{_MONTH})|in {_MONTH}(?: \d{{4}})?|in \d{{4}}"
)
_WHILE = (
    rf"{_NOW}|today|this (?:week|month)|last (?:week|month)|yesterday|indefinitely|temporarily|until .+|"
    r"for (?:now|the moment|the time being|a while|a bit)"
)
_AGAIN = rf"{_NOW}|again|today|this week|yesterday"
_MORE = r"any ?more|any longer"
_WHO = r"(?:(?:i|we)(?:'ve|'m|'re| have| am| are)?\s+|(?:im|ive|weve)\s+)?"
_IS = r"(?:'s| is| are| has been)"
# status, shape, what may follow it
_SHAPES: tuple[tuple[str, str, str], ...] = (
    (ENDED, rf"@{_IS} {_ADV}(?:over|ended|dead|stopped|shut down|closed down|abandoned|scrapped|wound down|"
            rf"no longer (?:active|running|live|a thing|happening))", _GOOD),
    (ENDED, rf"@{_IS} {_ADV}closed", r"for good|permanently"),
    (ENDED, rf"@{_IS} not (?:active|running|live|a thing|happening) (?:{_MORE})", _GOOD),
    (ENDED, r"@(?: was| has)? (?:officially |just )?(?:ended|shut down|closed down|wound down)", _PAST),
    (ENDED, rf"{_WHO}{_ADV}(?:shut down|closed down|wound down|ended|killed|dropped|stopped|quit|abandoned|scrapped) @", _PAST),
    (ENDED, rf"{_WHO}{_ADV}(?:shut|closed|wound) @ down", _PAST),
    (ENDED, rf"{_WHO}{_ADV}(?:shutting down|closing down|winding down|killing|dropping|scrapping) @", _GOOD),
    (ENDED, rf"{_WHO}{_ADV}(?:done|finished|through) with @", rf"{_GOOD}|{_MORE}"),
    (ENDED, rf"{_WHO}{_ADV}(?:no longer|stopped) (?:doing|running|working on) @", rf"{_GOOD}|{_MORE}"),
    (ENDED, rf"{_WHO}(?:not|don't|do not) (?:do|doing|run|running|work on|working on) @ (?:{_MORE})", _GOOD),
    (PAUSED, rf"@{_IS} {_ADV}(?:paused|on hold|on pause|on ice|shelved|on the back ?burner)", _WHILE),
    (PAUSED, rf"{_WHO}{_ADV}(?:pause|paused|pausing|shelve|shelved|shelving) @", _WHILE),
    (PAUSED, rf"{_WHO}{_ADV}(?:put|putting) @ (?:on hold|on pause|on ice|aside|on the back ?burner)", _WHILE),
    (LIVE, rf"@{_IS} {_ADV}(?:live|active|running|up and running|back on|restarted|resumed|relaunched)", _AGAIN),
    (LIVE, rf"{_WHO}{_ADV}(?:restarted|restarting|resume|resumed|resuming|relaunched|relaunching|unpaused?|launched) @", _AGAIN),
)  # fmt: skip
_CLEAR = tuple(
    (status, re.compile(rf"{_LEAD}{shape}(?: (?:{tail})){{0,2}}[\s.!]*", re.I))
    for status, shape, tail in _SHAPES
)

_ASKS = re.compile(
    r"\?|^\W*(?:is|are|was|were|am|do|does|did|has|have|had|can|could|should|shall|will|would|who|what|when|where|"
    r"why|which|how|isn't|aren't|didn't|doesn't|don't you|hasn't|wasn't)\b",
    re.I,
)
_SUPPOSES = re.compile(
    r"\b(?:if|once|assuming|provided|i (?:think|guess|believe)|suppose|supposing|imagine|hypothetically|"
    r"let's say|lets say|say we|maybe|perhaps|might|may (?:have|be|end|stop|pause)|could|would|should|"
    r"(?:thinking|thought|think) (?:about|of)|considering|wonder(?:ing)?|not sure|unless|"
    r"(?:want|going|plan|planning|hope|hoping|like|about|need|trying|ready) to|gonna|wanna|pretend|"
    r"for example|e\.g\.)\b",
    re.I,
)
# he reports what somebody else says: not his own statement
_OTHERS = re.compile(
    r"\b(?:(?!(?:i|we)\b)[\w'.-]+ (?:still )?(?:said|says|thinks?|thought|told|tells|claims?|claimed|wrote|writes|"
    r"keeps? (?:saying|thinking|telling))|(?:keeps?|kept) (?:saying|thinking|telling)|"
    r"(?:they|people|you) say|according to|supposedly|apparently)\b",
    re.I,
)
# said anywhere in the message, it takes the rest of it back
_NOT_MEANT = re.compile(
    r"\b(?:just kidding|jk|joking|not true|isn't true|untrue|not serious|scratch that|never said|didn't say|"
    r"(?:for|as) (?:an )?example|test message|placeholder)\b",
    re.I,
)
# "Actually it's over": a correction that names nobody
_CORRECTS = re.compile(r"^\W*(?:(?:actually|no|wait|well|i mean|or rather|sorry)\b\W*)*(?:it|that|this|actually|no)\b", re.I)  # fmt: skip
# a heading with a list under it ("Slogans:") says what the lines are; only these say that they are his news
_HEADING = re.compile(r":\s*$")
_NEWS = re.compile(r"^\W*(?:updates?|status|news|decisions?|fyi|heads up)\s*:\s*$", re.I)
_ARTICLE = re.compile(r"\b(?:the|my|our) @", re.I)
_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s")
_NEGATED = re.compile(r"\b(?:not|never|no|isn't|wasn't|hasn't|haven't|didn't|don't|doesn't|can't|cannot|won't|aint|ain't|without|nor)\b", re.I)  # fmt: skip
_QUOTED = re.compile(r"^\s*>.*$", re.M)
# from here on it is a mail or chat he pasted, not his words
_PASTED = re.compile(
    r"^[ \t*]*(?:-+ ?(?:original|forwarded) message|begin forwarded message|(?:from|subject|sent)[ \t]*:|on .{5,120} wrote:).*",
    re.I | re.M | re.S,
)
_SPOKEN = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”")
_FENCE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_SENTENCE = re.compile(r"(?<=[.!?;\n])\s+|\n+")
_CLAUSE = re.compile(
    r"\s*(?:[,;()]|\bbut\b|\band\b|\bwhile\b|\bso\b|\bbecause\b|\bsince\b|—|–| - )\s*", re.I
)


def key(name: str) -> str:
    """How names are compared: letters and digits only, so "Home Base", "home-base" and "HomeBase" are one."""
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def flat(text: str) -> str:
    return " ".join(text.replace("’", "'").replace("‘", "'").split())


def contains(text: str, quote: str) -> bool:
    """The quote stands in the text word for word (case, spacing and curly quotes aside), at word boundaries."""
    q = flat(quote).casefold()
    if len(q) < 3:
        return False
    return re.search(rf"(?<!\w){re.escape(q)}(?!\w)", flat(text).casefold()) is not None


def _named(name: str) -> str:
    """The name as a pattern: whole words, however it is spaced or hyphenated."""
    return rf"(?<![^\W_]){r'[\W_]*'.join(re.escape(ch) for ch in key(name))}(?![^\W_])"


def names(text: str, name: str) -> bool:
    """The name is in the text (a possessive counts, a plural or a longer word does not)."""
    if not key(name):
        return False
    return re.search(_named(name), flat(text).casefold()) is not None


def own_words(body: str) -> str:
    """His message without what he quoted or pasted: block quotes, code, a pasted mail."""
    return _PASTED.sub(" ", _FENCE.sub(" ", _QUOTED.sub(" ", body)))


def sentences(body: str) -> list[str]:
    return [s for s in (flat(x) for x in _SENTENCE.split(own_words(body))) if s]


def around(body: str, quote: str) -> str | None:
    """The whole sentence(s) of his own words the quote stands in: "Blue Kite is over" cut out of "I doubt Blue Kite is over"
    says something he did not."""
    all_ = sentences(body)
    for size in range(1, len(all_) + 1):
        for i in range(len(all_) - size + 1):
            part = " ".join(all_[i : i + size])
            if contains(_SPOKEN.sub(" … ", part), quote):
                return part
    return None


def mode(sentence: str) -> Mode:
    s = flat(sentence)
    if _SUPPOSES.search(s) or _OTHERS.search(s):
        return Mode.SUPPOSES
    if _ASKS.search(s):
        return Mode.ASKS
    return Mode.STATES


def status_of(value: str) -> str | None:
    """live, paused or ended for the words an agent may use for them; None for anything else."""
    return _VALUE_OF.get(flat(value).casefold())


def statuses(body: str, aliases: dict[str, str]) -> list[tuple[str, str, str]]:
    """(subject id, status, sentence) for each clear statement about a known subject. `aliases`: name as written -> subject id.
    Nothing is saved for a subject the message gives two statuses, and nothing at all when a part of it takes the rest back."""
    if _NOT_MEANT.search(flat(body)):
        return []
    known = {key(name): sid for name, sid in aliases.items() if key(name)}
    if not known:
        return []
    # the longest first, so "Harbor Cafe Two" is never read as "Harbor Cafe"
    find = re.compile("|".join(_named(k) for k in sorted(known, key=len, reverse=True)), re.I)
    out: list[tuple[str, str, str]] = []
    loose: set[str] = set()
    listed = False  # under a heading that is not news
    for sentence in sentences(body):
        if _HEADING.search(sentence):
            listed = not _NEWS.search(sentence)
            continue
        if listed and _ITEM.search(sentence):
            continue
        listed = False
        plain = mode(sentence) is Mode.STATES
        met: list[str] = []

        def mark(m: re.Match[str], met: list[str] = met) -> str:
            sid = known.get(key(m.group()))
            if sid is None:
                return m.group()
            met.append(sid)
            return "@"

        marked = find.sub(mark, _SPOKEN.sub(" … ", sentence).replace("@", "…"))
        for clause in _CLAUSE.split(marked):
            here = [met.pop(0) for _ in range(clause.count("@"))]
            if not here and _CORRECTS.search(clause):
                loose |= {s for s, p in _STATUS.items() if p.search(clause)}
            if len(here) == 1 and plain:
                plainer = _ARTICLE.sub("@", clause.strip())
                found = {s for s, p in _CLEAR if p.fullmatch(plainer)}
                out += [(here[0], status, sentence) for status in found]
    says: dict[str, set[str]] = {}
    for sid, status, _ in out:
        says.setdefault(sid, set()).add(status)
    return [o for o in out if len(says[o[0]]) == 1 and loose <= {o[1]}]


def supports(
    quote: str, value: str, subject_names: list[str], within: str | None = None
) -> str | None:
    """Why the quote does NOT say this, or None when it does. `subject_names` empty = the fact is about him. `within` = the
    sentence the quote was cut from: that has to say it too."""
    q, whole = flat(quote), flat(within or quote)
    if mode(whole) is not Mode.STATES:
        return "the quote asks or supposes; it does not state"
    if subject_names and not any(names(q, n) for n in subject_names):
        return "the quote does not name the subject"
    status = status_of(value)
    if status is not None and subject_names:
        it = dict.fromkeys(subject_names, "it")
        clear = all({s for _, s, _ in statuses(text, it)} == {status} for text in (q, whole))
        return None if clear else "the quote does not give that status"
    have = set(re.findall(r"\w+", q.casefold()))
    missing = [w for w in re.findall(r"\w+", flat(value).casefold()) if w not in have]
    if missing:
        return f"not in the quote: {', '.join(missing[:5])}"
    if _NEGATED.search(whole) and not _NEGATED.search(flat(value)):
        return "the quote says it is not so"
    return None
