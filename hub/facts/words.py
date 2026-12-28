"""What a sentence of his does and does not say. No model: fixed words, and when unsure the answer is "it doesn't say that".

Used twice: an agent that saves a fact must quote him, and the hub checks that the quote really says it (`supports`); and the
hub reads his own messages for the few statements it can recognise by itself (`statuses`). Both err towards saving nothing."""

from __future__ import annotations

import re

from hub.facts.rules import Mode

LIVE, PAUSED, ENDED = "live", "paused", "ended"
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
             "ended": ENDED, "stopped": ENDED, "closed": ENDED, "inactive": ENDED}  # fmt: skip

_ASKS = re.compile(
    r"\?|^\W*(?:is|are|was|were|am|do|does|did|has|have|had|can|could|should|shall|will|would|who|what|when|where|"
    r"why|which|how|isn't|aren't|didn't|doesn't|don't you|hasn't|wasn't)\b",
    re.I,
)
_SUPPOSES = re.compile(
    r"\b(?:what if|if (?:i|we|you|they|it|he|she|the|this|that|my|our)\b|suppose|supposing|imagine|hypothetically|"
    r"let's say|lets say|say we|maybe|perhaps|might|may (?:have|be|end|stop|pause)|could|would|should|"
    r"(?:thinking|thought|think) (?:about|of)|considering|wonder(?:ing)?|not sure|unless|"
    r"(?:want|going|plan|planning|hope|hoping|like|about|need|trying|ready) to|gonna|wanna|pretend|"
    r"for example|e\.g\.)\b",
    re.I,
)
# he reports what somebody else says: not his own statement
_OTHERS = re.compile(
    r"\b(?:(?:he|she|they|it|someone|somebody|everyone|people|the (?:mail|email|agent|bot|note|doc|lead)|alfred|gemini|"
    r"chatgpt|claude|jarvis) (?:still )?(?:said|says|say|thinks?|thought|told|tells|claims?|keeps? (?:saying|thinking|telling))|"
    r"(?:keeps?|kept) (?:saying|thinking|telling)|according to|supposedly|apparently)\b",
    re.I,
)
_NEGATED = re.compile(r"\b(?:not|never|no|isn't|wasn't|hasn't|haven't|didn't|don't|doesn't|aint|ain't|without|nor)\b", re.I)  # fmt: skip
_QUOTED = re.compile(r"^\s*>.*$", re.M)
_FENCE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_SENTENCE = re.compile(r"(?<=[.!?;\n])\s+|\n+")
_CLAUSE = re.compile(r"\s*(?:,|\bbut\b|\band\b|\bwhile\b|\bso\b|\bbecause\b|:|—|–| - )\s*", re.I)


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


def names(text: str, name: str) -> bool:
    """The name is in the text as whole words, however it is spaced or hyphenated."""
    k = key(name)
    if not k:
        return False
    pattern = r"[\W_]*".join(re.escape(ch) for ch in k)
    return re.search(rf"(?<![^\W_]){pattern}(?:'s|s')?(?![^\W_])", text.casefold()) is not None


def own_words(body: str) -> str:
    """His message without what he quoted or pasted: block quotes and code."""
    return _FENCE.sub(" ", _QUOTED.sub(" ", body))


def sentences(body: str) -> list[str]:
    return [s for s in (flat(x) for x in _SENTENCE.split(own_words(body))) if s]


def mode(sentence: str) -> Mode:
    s = flat(sentence)
    if _SUPPOSES.search(s) or _OTHERS.search(s):
        return Mode.SUPPOSES
    if _ASKS.search(s):
        return Mode.ASKS
    return Mode.STATES


def _status_in(clause: str) -> str | None:
    """The one status a clause gives, or None when it gives none, two, or a negated one."""
    found: set[str] = set()
    for status, pattern in _STATUS.items():
        for m in pattern.finditer(clause):
            before = clause[: m.start()].split()[-3:]
            # "not running" and "no longer active" are statuses of their own and match from their first word
            if _NEGATED.search(" ".join(before)):
                return None
            found.add(status)
    if ENDED in found and re.search(r"\b(?:not|no longer)\b", clause, re.I):
        found.discard(
            LIVE
        )  # "not running", "no longer active": the LIVE word is part of the ended phrase
    return found.pop() if len(found) == 1 else None


def statuses(body: str, aliases: dict[str, str]) -> list[tuple[str, str, str]]:
    """(subject id, status, sentence) for each clear statement about a known subject. `aliases`: name as written -> subject id.
    One clause must hold exactly one known name and exactly one status."""
    out: list[tuple[str, str, str]] = []
    for sentence in sentences(body):
        if mode(sentence) is not Mode.STATES:
            continue
        for clause in _CLAUSE.split(sentence):
            subjects = {sid for name, sid in aliases.items() if names(clause, name)}
            status = _status_in(clause)
            if len(subjects) == 1 and status:
                out.append((subjects.pop(), status, sentence))
    return out


def supports(quote: str, value: str, subject_names: list[str]) -> str | None:
    """Why the quote does NOT say this, or None when it does. `subject_names` empty = the fact is about him."""
    q = flat(quote)
    if mode(q) is not Mode.STATES:
        return "the quote asks or supposes; it does not state"
    if subject_names and not any(names(q, n) for n in subject_names):
        return "the quote does not name the subject"
    status = _VALUE_OF.get(flat(value).casefold())
    if status is not None:
        found = {_status_in(c) for c in _CLAUSE.split(q)} - {None}
        return None if found == {status} else "the quote does not give that status"
    have = {w for w in re.findall(r"\w+", q.casefold())}
    missing = [w for w in re.findall(r"\w+", value.casefold()) if w not in have]
    return f"not in the quote: {', '.join(missing[:5])}" if missing else None
