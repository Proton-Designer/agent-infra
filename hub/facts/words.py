"""What a sentence of his does and does not say. No model: fixed words, and when unsure the answer is "it doesn't say that".

Used twice: an agent that saves a fact must quote him, and the hub checks that the quote really says it (`supports`); and the
hub reads his own messages for the few statements it can recognise by itself (`statuses`). Both err towards saving nothing."""

from __future__ import annotations

import re
from collections.abc import Sequence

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
_DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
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
    (ENDED, rf"{_WHO}{_ADV}(?:shut down|closed down|wound down|ended|killed|dropped|stopped|abandoned|scrapped) @", _PAST),
    (ENDED, rf"(?:i|we)(?:'ve| have)? {_ADV}quit @", _PAST),
    (ENDED, rf"{_WHO}{_ADV}(?:shut|closed|wound) @ down", _PAST),
    (ENDED, rf"{_WHO}{_ADV}(?:shutting down|closing down|winding down|killing|dropping|scrapping) @", _GOOD),
    (ENDED, rf"{_WHO}{_ADV}(?:done|finished|through) with @", rf"{_GOOD}|{_MORE}"),
    (ENDED, rf"{_WHO}{_ADV}(?:no longer|stopped) (?:doing|running|working on) @", rf"{_GOOD}|{_MORE}"),
    (ENDED, rf"{_WHO}not (?:doing|running|working on) @ (?:{_MORE})", _GOOD),
    # with "I": "don't run Blue Kite anymore" alone is an order about a script
    (ENDED, rf"(?:i|we) (?:don't|do not|won't) (?:do|run|work on) @ (?:{_MORE})", _GOOD),
    (PAUSED, rf"@{_IS} {_ADV}(?:paused|on hold|on pause|on ice|shelved|on the back ?burner)", _WHILE),
    (PAUSED, rf"{_WHO}{_ADV}(?:pause|paused|pausing|shelve|shelved|shelving) @", _WHILE),
    (PAUSED, rf"{_WHO}{_ADV}(?:put|putting) @ (?:on hold|on pause|on ice|aside|on the back ?burner)", _WHILE),
    (LIVE, rf"@{_IS} {_ADV}(?:live|active|back on|restarted|resumed|relaunched)", _AGAIN),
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
# a statement about himself: only these shapes for where he lives, is and works (they stand on the Now card), with @ where
# the value stands and ME for "I", "we" or his name. NOW holds today, LATER only from a date on
_HOW = (
    r"(?:(?:now|just|officially|finally|already|currently|also|still|permanently|recently|all)\s+)*"
)
_THERE = r"(?:(?:back|over|out|down|up)\s+)?(?:(?:in|to|into|at)\s+)?(?:(?:the|a|an|my|our|new|place|apartment|house|flat|in|at)\s+)*"
_OF_HIS = r"(?:my|our|ME's)\s+(?:(?:new|current|permanent|home|job|day)\s+)?"
_JOB_AT = r"(?:(?:at|for|with|as|in)\s+)?(?:(?:a|an|the|my|our)\s+)?"
_ABOUT_HIM: dict[str, tuple[str, str]] = {
    "home": (
        rf"ME(?:'re|'m|'ve| am| are| is| have| has)?\s+{_HOW}(?:lives?|living|resides?|residing|moved|relocated|based|settled)\s+{_THERE}@|"
        rf"{_OF_HIS}(?:home|address|place|apartment|house|city|base)(?:'s| is)(?: now)?\s+(?:(?:in|at)\s+)?@|"
        rf"@ is (?:now |officially )?{_OF_HIS}(?:home|address|base|city)",
        rf"ME(?:'re|'m|'ll| am| are| is| will)?\s+{_HOW}(?:be\s+)?(?:mov(?:e|ing)|relocat(?:e|ing)|live|living)\s+{_THERE}@",
    ),
    "location": (
        rf"ME(?:'re|'m| am| are| is)\s+{_HOW}(?:(?:staying|travell?ing|visiting|away|out|over|back|here|on (?:a |my |our )?(?:trip|vacation|holiday))\s+)?"
        r"(?:(?:in|at|to|visiting)\s+)?(?:the\s+)?@|"
        rf"ME(?:'ve| have| has)?\s+{_HOW}(?:landed|arrived|got) (?:in|at|to)\s+@",
        rf"ME(?:'re|'m|'ll| am| are| is| will)?\s+{_HOW}(?:be\s+)?(?:fly(?:ing)?|head(?:ing)?|driving|off|leaving|in|at)\s+(?:(?:to|for)\s+)?@",
    ),
    "job": (
        rf"ME(?:'re|'m|'ve| am| are| is| have| has)?\s+{_HOW}(?:works?|working|started|started work|started working|employed|joined|got a job|got hired)\s+{_JOB_AT}@|"
        rf"ME(?:'re|'m| am| are| is)\s+{_HOW}(?:(?:a|an|the|our)\s+)@|"
        rf"{_OF_HIS}(?:job|title|role|employer|position|company)(?:'s| is)(?: now)?\s+{_JOB_AT}@",
        rf"ME(?:'re|'m|'ll| am| are| is| will)?\s+{_HOW}(?:be\s+)?(?:start(?:ing)?|join(?:ing)?)\s+(?:work(?:ing)?\s+)?{_JOB_AT}@",
    ),
}  # fmt: skip
_WHICH = {"home": "home", "city": "home", "address": "home", "residence": "home", "location": "location", "travel": "location",
          "trip": "location", "job": "job", "employer": "job", "work": "job", "workplace": "job", "company": "job",
          "title": "job", "role": "job", "position": "job"}  # fmt: skip
# what may follow: the end, a day, and per topic a little more. Never another name ("Springfield Heights"), a second verb or a
# phrase that makes it half true ("on weekends", "in the game", "for a month")
_WHEN = (
    rf"now|again|right now|already|permanently|officially|today|tonight|yesterday|tomorrow|(?:this|next|last) \w+|"
    rf"(?:(?:since|from|on|in|starting|as of|after|before) (?:the )?)?(?:now|today|tomorrow|next \w+|last \w+|\d+\S*|"
    rf"(?:{'|'.join(_DAY_NAMES)})\b|{_MONTH}\b)|with my \w+|for (?:good|now|work|school|college)"
)
_THEN = {
    "home": _WHEN,
    "location": rf"{_WHEN}|(?:until|till|through|to|for) .+",
    "job": rf"{_WHEN}|(?:at|as) .+",
}


_ELSEWHERE = re.compile(
    r"\b(?:then|back|left|moved|moving|returned|before that|not any ?more)\b", re.I
)
_FIRST = re.compile(r"\b(?:i|im|ive|we|weve|me|my|mine|our|ours|us)\b", re.I)
_PERSON = re.compile(
    r"\b(?:he|she|they|him|her|hers|his|them|their|theirs|who|you|your)\b|"
    r"\b(?:my|our|ME's) (?:\w+ ){0,2}?(?:brother|sister|sibling|mom|mum|mother|dad|father|parents?|family|wife|husband|partner|"
    r"girlfriend|boyfriend|fianc\w+|ex|friends?|buddy|roommate|cousin|uncle|aunt|son|daughter|kids?|child|children|nephew|niece|"
    r"grand\w+|boss|manager|team|landlord|lawyer|doctor|dentist|accountant|co-?founder|colleague|coworker|client|customer|"
    r"neighbou?r|teacher|professor|agent|assistant|guy|dog|cat)\b|"
    r"\b(?:heard|hear|know|knew|told|tell|said|say|saw|see|read|remember|met|asked|helped|visited|calling|called|got)\b",
    re.I,
)
_NAME = re.compile(r"(?<=\s)(?!(?:I|I'm|I've|I'll|I'd|My|We|Our|" + "|".join(d.title() for d in _DAY_NAMES) + r")\b)[A-Z][a-z]+\b")  # fmt: skip
_NO_LONGER = re.compile(
    r"\b(?:used to|formerly|former|no longer|any ?more|stopp?(?:ed|ing)?|quit(?:ting)?|left|leaving|previous(?:ly)?|lived|worked|sold|lost|rented|cancell?ed|"
    r"was|were|moved (?:out|away|from)|instead of|rather than|except|hardly|barely|neither|wish)\b",
    re.I,
)
# said anywhere in the message, it takes the rest of it back
_NOT_MEANT = re.compile(
    r"\b(?:kidding|jk|joking|a joke|(?:ha){2,}h?|lol|lmao|rofl|sike|psych|yeah,? right|as if|april fools?|nice try|sarcas\w+|"
    r"in (?:my|your|his) dreams|so to speak|a lie|not true|isn't true|untrue|not serious|scratch that|never said|didn't say|"
    r"(?:for|as) (?:an )?example|test message|placeholder)\b|[😂🤣😜😉]|(?<!\S)/s\b",
    re.I,
)
# "Actually it's over": a correction that names nobody
_CORRECTS = re.compile(r"^\W*(?:(?:actually|no|wait|well|i mean|or rather|sorry)\b\W*)*(?:it|that|this|actually|no)\b", re.I)  # fmt: skip
# a heading with a list under it ("Slogans:") says what the lines are; only these say that they are his news
_HEADING = re.compile(r":\s*$")
_NEWS = re.compile(r"^\W*(?:updates?|status|news|decisions?|fyi|heads up)\s*:\s*$", re.I)
_ARTICLE = re.compile(r"\b(?:the|my|our) @", re.I)
# What else a sentence may hold beside the statement. Before "Blue Kite is over" only words that lead in, or another such
# statement: "in June,", "worst case,", "Sam asked," all make it something else. "we shut down Blue Kite" says itself who
# speaks, so before it anything may stand that is none of these. After it nothing that turns it round
_SPEAKS = re.compile(rf"{_LEAD}(?:i|we|im|i'm|i've|we're|we've)\b", re.I)
_BEFORE_NOT = re.compile(
    r"\b(?:by|next|soon|later|tomorrow|eventually|some ?day|as of|from|starting|in|when|after|before|until|till|every|"
    r"case|option|plan|scenario|idea|goal|draft|story|rule|proposal|todo|test|step|choice|headline|title|subject|"
    r"say|tell|write|reply|respond|email|mail|send|post|text|ask|asked|heard|refuse|believe|doubt|deny|dream(?:s|t|ed)?|joke|hate|fear|"
    r"afraid|worried|sure|dear|(?:hi|hey|hello) \w+|he|she|they|you)\b",
    re.I,
)
_AFTER_NOT = re.compile(
    r"^\W*(?:not|nope|no|said|says|or|if|unless|when|until|till|once|it|it's|its|that|that's|which|this|like|just like|i mean|"
    r"right|the|for (?:him|her|them|you))\b|\bi mean\b|\bback (?:up|on)\b",
    re.I,
)
_ITS_OWN = re.compile(
    r"\W*(?:(?:it|it's|its|that|that's|this|we|i|we've|i've|is|are|was|has|have|been|be|now|again|already|back|then|also|still|"
    r"long|and|or|to)\b\W*)*(?:(?:" + "|".join(STATUS.values()) + r")\b)?",
    re.I,
)
# the next sentence, when it is about the one before: "That's what Sam said.", "False.", "- Sam"
_ABOUT_THAT = re.compile(
    r"^\W*(?:that|that's|thats|this|it|it's|its|or|not|no|nope|wait|false|wrong|incorrect|says|said|signed|quote|unquote|"
    r"at least|actually|right|true|really|nah|i wish|i hope|i guess|who|why|did|says who)\b|\b(?:that|this)\b.*\?|\bif (?:that|this|it)\b|^\s*(?:-|–|—|~)\s*\w+\W*$",
    re.I,
)
_SIGNED = re.compile(r"\s[-–—~]\s*[A-Z]\w+\W*$")  # "Blue Kite is over - Sam"
# the sentence before it, when that says the next one is a text, a question or somebody else's news
_INTRODUCES = re.compile(
    r"\b(?:write|wrote|written|post|publish|send|sent|reply|say|repeat|read|look|tweet|announce|message|text|email|mail|letter|note|notes|"
    r"news|idea|ideas|example|sample|quote|title|name|sign|story|scenarios?|options?|suppose|imagine|called|texted|heard|spoke|"
    r"talked|met|he|she|they|guess|here's|here is|following|below|above)\b",
    re.I,
)
# work on a text: nothing in such a message is his news
_TEXT_WORK = re.compile(
    r"\b(?:translate|rephrase|reword|rewrite|proofread|grammar|spell(?:ing|check)|paraphrase|summari[sz]e|draft|caption|headline|"
    r"tagline|slogan|lyrics|subject line|fiction|screenplay|pretend|role-?play)\b",
    re.I,
)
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
_SENTENCE = re.compile(r"(?<=[.!?\n])\s+|\n+")
_NUMBER = re.compile(r"^(\s*\d+)\.(?=\s)", re.M)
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
    return [
        s for s in (flat(x) for x in _SENTENCE.split(_NUMBER.sub(r"\1)", own_words(body)))) if s
    ]


def _spot(all_: list[str], quote: str) -> tuple[int, int] | None:
    """Which sentences the quote stands in: from, up to. No more of them than the quote itself has, or a long message takes
    minutes."""
    for size in range(1, min(len(all_), len(sentences(quote)) + 1) + 1):
        for i in range(len(all_) - size + 1):
            if contains(_SPOKEN.sub(" … ", " ".join(all_[i : i + size])), quote):
                return i, i + size
    return None


def around(body: str, quote: str) -> str | None:
    """The whole sentence(s) of his own words the quote stands in: "Blue Kite is over" cut out of "I doubt Blue Kite is over"
    says something he did not."""
    all_ = sentences(body)
    spot = _spot(all_, quote)
    return " ".join(all_[slice(*spot)]) if spot else None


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


def _stands(clauses: list[str], clear: list[set[str]], subjects: list[list[str]], i: int) -> bool:
    """Nothing beside this clause in its sentence makes it something else."""
    for j in range(i):
        c = clauses[j]
        if clear[j] or re.fullmatch(_LEAD, c.strip() + " ", re.I):
            continue
        if (
            subjects[j]
            or not _SPEAKS.search(clauses[i])
            or _BEFORE_NOT.search(c)
            or _NEGATED.search(c)
        ):
            return False
    for c, about in zip(clauses[i + 1 :], subjects[i + 1 :], strict=True):
        if about and subjects[i][0] not in about:
            continue  # it speaks of another one
        # "live again" and "we restarted it" are about this one, "the oven is live" is not
        more = c if about else _ITS_OWN.match(c + " ").group()  # type: ignore[union-attr]
        others = {s for s, p in _STATUS.items() if p.search(more)} - clear[i]
        if others or _AFTER_NOT.search(c) or _NEGATED.search(c):
            return False
    return True


def _astray(all_: list[str], start: int, end: int) -> bool:
    """The sentences around these make them something else than his statement."""
    if _SIGNED.search(all_[end - 1]):
        return True
    if end < len(all_) and _ABOUT_THAT.search(all_[end]):
        return True
    if (
        not start
        or _NEWS.search(all_[start - 1])
        or re.fullmatch(_LEAD, all_[start - 1] + " ", re.I)
    ):
        return False
    before = all_[start - 1]
    # a short line without a full stop is a heading or a sender
    label = (
        not re.search(r"[.!?,;]$", before) and len(before.split()) <= 4 and not _ITEM.search(before)
    )
    return bool(_INTRODUCES.search(before)) or mode(before) is not Mode.STATES or label


def statuses(body: str, aliases: dict[str, str]) -> list[tuple[str, str, str]]:
    """(subject id, status, sentence) for each clear statement about a known subject. `aliases`: name as written -> subject id.
    Nothing is saved for a subject the message gives two statuses, and nothing at all when a part of it takes the rest back."""
    if taken_back(body):
        return []
    known = {key(name): sid for name, sid in aliases.items() if key(name)}
    if not known:
        return []
    # the longest first, so "Harbor Cafe Two" is never read as "Harbor Cafe"
    find = re.compile("|".join(_named(k) for k in sorted(known, key=len, reverse=True)), re.I)
    out: list[tuple[str, str, str]] = []
    loose: set[str] = set()
    listed = first = False  # under a heading that is not news; its first line, bullet or not
    all_ = sentences(body)
    for n, sentence in enumerate(all_):
        if _HEADING.search(sentence):
            listed = first = not _NEWS.search(sentence)
            continue
        if listed and (first or _ITEM.search(sentence)):
            first = False
            continue
        listed = False
        plain = mode(sentence) is Mode.STATES and not _astray(all_, n, n + 1)
        met: list[str] = []

        def mark(m: re.Match[str], met: list[str] = met) -> str:
            sid = known.get(key(m.group()))
            if sid is None:
                return m.group()
            met.append(sid)
            return "@"

        marked = find.sub(mark, _SPOKEN.sub(" … ", sentence).replace("@", "…"))
        clauses = _CLAUSE.split(marked)
        # what each clause says by itself
        clear = [
            {s for s, p in _CLEAR if p.fullmatch(_ARTICLE.sub("@", c.strip()))} for c in clauses
        ]
        subjects = [[met.pop(0) for _ in range(c.count("@"))] for c in clauses]
        for i, (clause, here) in enumerate(zip(clauses, subjects, strict=True)):
            if not here and _CORRECTS.search(clause):
                loose |= {s for s, p in _STATUS.items() if p.search(clause)}
            if len(here) == 1 and plain:
                if clear[i] and _stands(clauses, clear, subjects, i):
                    out += [(here[0], status, sentence) for status in clear[i]]
    says: dict[str, set[str]] = {}
    for sid, status, _ in out:
        says.setdefault(sid, set()).add(status)
    return [o for o in out if len(says[o[0]]) == 1 and loose <= {o[1]}]


def taken_back(body: str) -> bool:
    """He says somewhere in the message that he did not mean it, or that it is about a text."""
    said = flat(own_words(body))
    return bool(_NOT_MEANT.search(said) or _TEXT_WORK.search(said))


def _with(text: str, value: str) -> list[str]:
    """The clauses of a sentence that hold the value, with @ in its place. A value that does not stand there in one piece stays
    as it is in the one clause that has all its words, if there is one."""
    text = flat(text).replace("@", "…")
    parts = [re.escape(w) for w in re.findall(r"\w+", flat(value))]
    marked, n = re.subn(rf"(?<!\w){r'\W+'.join(parts)}(?!\w)", "@", text, flags=re.I)
    if n:
        return [c for c in _CLAUSE.split(marked) if "@" in c]
    words = set(re.findall(r"\w+", flat(value).casefold()))
    return [c for c in _CLAUSE.split(text) if words <= set(re.findall(r"\w+", c.casefold()))]


def _about_him(text: str, value: str, topic: str | None, me: str, later: bool) -> str | None:
    """Why this sentence does not say it about HIM. Every clause with the value must."""
    clauses = _with(text, value)
    if not clauses:
        return "the quote does not say that in one piece"
    name = re.compile(me, re.I)
    for clause in clauses:
        if topic:
            now, ahead = _ABOUT_HIM[topic]
            who = rf"(?:i|we|{me})"
            c = re.sub(r"\b(i|we)(m|ve)\b", r"\1'\2", clause, flags=re.I)

            def says(shape: str, c: str = c, who: str = who) -> bool:
                return (
                    re.match(
                        rf"{_LEAD}(?:{shape.replace('ME', who)})[\s.!]*(?:$|(?<=\s)(?:{_THEN[topic]})(?!\w))",
                        c,
                        re.I,
                    )
                    is not None
                )

            if not says(now) and not (later and says(ahead)):
                if says(ahead):
                    return (
                        "the quote says that it comes later: give the date it starts, as he said it"
                    )
                return "the quote does not say that he himself lives, is or works there"
        else:
            if not _FIRST.search(clause.replace("@", value)) and not name.search(clause):
                return "the quote is not about him: he says neither I or my nor his name"
            if re.search(_PERSON.pattern.replace("ME", me), clause, re.I) or _NAME.search(name.sub("", clause)):  # fmt: skip
                return "the quote speaks of somebody else"
    if topic and _ELSEWHERE.search(_after(text, value)):
        return "the quote goes on about another place"
    return None


def _about_it(text: str, value: str, subject_names: list[str], attribute: str) -> str | None:
    """Why the value is not said of this subject: it stands in a clause without its name, or belongs to something of theirs
    ("Blue Kite's bookkeeper charges 900" is not Blue Kite's rent)."""
    clauses = [c.replace("@", value) for c in _with(text, value)]
    if not clauses or not all(any(names(c, n) for n in subject_names) for c in clauses):
        return "the quote does not say that about the subject"
    for c in clauses:
        for n in subject_names:
            m = re.search(rf"{_named(n)}'s ((?:\w+\W+){{1,3}})", c.casefold())
            if m and not set(re.findall(r"\w+", m.group(1))) & set(attribute.split("_")):
                return "the quote speaks of something else of theirs"
    return None


def supports(
    quote: str, value: str, subject_names: list[str], within: str | None = None, *,
    body: str | None = None, attribute: str = "", me: Sequence[str] = ("Ayman",), later: bool = False,
) -> str | None:  # fmt: skip
    """Why the quote does NOT say this, or None when it does. `subject_names` empty = the fact is about him, whose own names
    are `me`: then he says it of himself. `within` = the sentence the quote was cut from: that has to say it too. `body` = the
    whole message: it must not take it back. `later` = the fact starts on a date to come."""
    q, whole = flat(quote), flat(within or quote)
    if mode(whole) is not Mode.STATES:
        return "the quote asks or supposes; it does not state"
    if _SIGNED.search(whole):
        return "somebody else's name stands under it"
    if body is not None and taken_back(body):
        return "he takes it back in the same message, or it is a text he wants"
    if body is not None:
        all_ = sentences(body)
        spot = _spot(all_, q)
        if spot and _astray(all_, *spot):
            return "the sentence before or after it makes it something else"
    if subject_names and not any(names(q, n) for n in subject_names):
        return "the quote does not name the subject"
    status = status_of(value)
    if status is not None and subject_names:
        it = dict.fromkeys(subject_names, "it")
        texts = (q, whole) if body is None else (q, whole, body)
        clear = all({s for _, s, _ in statuses(text, it)} == {status} for text in texts)
        return None if clear else "the quote does not give that status"
    have = set(re.findall(r"\w+", q.casefold()))
    missing = [w for w in re.findall(r"\w+", flat(value).casefold()) if w not in have]
    if missing:
        return f"not in the quote: {', '.join(missing[:5])}"
    if _NEGATED.search(whole) and not _NEGATED.search(flat(value)):
        return "the quote says it is not so"
    for text in dict.fromkeys((q, whole)):
        if any(_NO_LONGER.search(c) for c in _with(text, value)):
            return "the quote says that it is no longer so"
        if subject_names:
            why = _about_it(text, value, subject_names, attribute)
        else:
            topic = next((_WHICH[w] for w in attribute.split("_") if w in _WHICH), None)
            why = _about_him(text, value, topic, "|".join(map(_named, filter(key, me))), later)
        if why:
            return why
    return None


def _after(text: str, value: str) -> str:
    """The clauses that follow the value."""
    clauses = _CLAUSE.split(flat(text))
    at = next((i for i, c in enumerate(clauses) if flat(value).casefold() in c.casefold()), len(clauses))  # fmt: skip
    return " ".join(clauses[at + 1 :])
