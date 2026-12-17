"""Second opinion on a semantic match: do the two prompts ask about the same specifics?

Embeddings say what a question is about, not which invoice, which environment or which way round, so
"How much does Ada owe Chidi?" and "How much does Chidi owe Ada?" score 0.99. This check rejects a match
when the prompts differ in any of:

- anchors: numbers, IDs, versions, times, number words, and words capitalised in either prompt (names,
  products, acronyms); compared as counts, ignoring case;
- the order of shared anchors (direction: from Lagos to Ibadan vs from Ibadan to Lagos);
- negation (not, never, without, n't, no longer...);
- words from a list where swapping one changes the answer: opposites, environments, relative times,
  units, formats;
- exactly one content word swapped for another ("access key" vs "secret key"). Rewordings mostly change
  small words, and this costs the odd true synonym ("ship" vs "deliver").

It is deliberately strict: a false reject costs one model call, a false hit serves a wrong answer.
It can't see a changed noun when the rest is reworded too; the similarity threshold has to.
"""
from __future__ import annotations

import re
from collections import Counter

_TOKEN = re.compile(r"#?\w+(?:['.\-:/]\w+)*")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")
_SENTENCE_START = re.compile(r"(?:^|[.?!]\s+)[\"'(]*(\w+)")

NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "twenty", "thirty", "forty", "fifty", "hundred", "thousand", "million", "billion", "half", "quarter",
    "double", "twice", "dozen",
}
NEGATIONS = {"not", "no", "never", "without", "none", "nobody", "nothing", "neither", "nor", "cannot",
             "longer"}  # "no longer"
OPPOSITES = [
    ("enable", "disable"), ("up", "down"), ("grant", "revoke"), ("highest", "lowest"), ("open", "close"),
    ("earliest", "latest"), ("increase", "decrease"), ("add", "remove"), ("start", "stop"), ("buy", "sell"),
    ("accept", "decline"), ("allow", "deny"), ("min", "max"), ("minimum", "maximum"), ("before", "after"),
    ("above", "below"), ("more", "less"), ("most", "least"), ("first", "last"), ("import", "export"),
    ("upload", "download"), ("push", "pull"), ("win", "lose"), ("include", "exclude"),
    ("ascending", "descending"), ("oldest", "newest"), ("encrypt", "decrypt"), ("lock", "unlock"),
    ("pass", "fail"), ("success", "failure"), ("input", "output"), ("inbound", "outbound"),
    ("credit", "debit"), ("deposit", "withdraw"), ("join", "leave"), ("approve", "reject"),
    ("connect", "disconnect"), ("over", "under"), ("previous", "next"), ("largest", "smallest"),
    ("fastest", "slowest"), ("cheapest", "dearest"), ("best", "worst"), ("high", "low"),
]
ENVIRONMENTS = {"prod", "production", "staging", "stage", "dev", "development", "qa", "test", "testing", "uat",
                "sandbox", "live", "canary", "stable", "beta", "alpha", "preview", "main", "backup",
                "integration", "release", "local", "primary", "secondary", "replica"}
RELATIVE_TIMES = {"today", "tonight", "tomorrow", "yesterday", "now", "morning", "afternoon", "evening",
                  "night", "week", "weekend", "month", "quarter", "year", "annual", "annually", "daily",
                  "weekly", "monthly", "hourly", "yearly", "day", "hour", "minute", "second", "ago"}
UNITS = {"metre", "meter", "metres", "meters", "feet", "foot", "inch", "inches", "mile", "miles", "km",
         "kg", "kilogram", "gram", "pound", "pounds", "ounce", "litre", "liter", "gallon", "percent",
         "percentage", "byte", "bytes", "kb", "mb", "gb", "tb", "gigabyte", "gigabytes", "megabyte",
         "terabyte", "celsius", "fahrenheit", "kelvin", "dollar", "dollars", "euro", "euros", "naira",
         "usd", "eur", "gbp", "ngn", "cent", "cents", "second", "seconds", "millisecond", "ms"}
FORMATS = {"json", "csv", "yaml", "xml", "html", "markdown", "table", "sentence", "paragraph",
           "page", "word", "words", "bullet", "bullets", "summary", "tweet", "email", "essay", "pdf"}
WATCHED = {w for pair in OPPOSITES for w in pair} | ENVIRONMENTS | RELATIVE_TIMES | UNITS | FORMATS
_NEGATING_PREFIXES = ("un", "dis", "non", "in", "im", "de")
_PRONOUNS = {"i", "i'm", "i've", "i'd", "i'll"}
# Words a rewording may freely add, drop or swap.
FUNCTION_WORDS = set("""
a an the this that these those it its it's there there's here of to for from with by about as at on into onto
and or but if so than then also just please kindly me my mine we our us you your yours i i'm i've i'd they them
their he she him her his is are was were be been being am do does did done doing have has had having can could
will would shall should may might must need what what's which who who's whom whose when where where's why how
how's any some all each every much many way tell give show let know help like want get go
""".split())


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s", "e"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


_WATCHED_STEMS = {_stem(w) for w in WATCHED}


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(_THOUSANDS.sub("", text))


def _capitalised(text: str) -> set[str]:
    """Lowercased words written with a capital anywhere except the start of a sentence."""
    starts = {m.start(1) for m in _SENTENCE_START.finditer(text)}
    out = set()
    for m in _TOKEN.finditer(_THOUSANDS.sub("", text)):
        word = m.group()
        if any(c.isupper() for c in word[1:]) or (word[0].isupper() and m.start() not in starts):
            if word.lower() not in _PRONOUNS:
                out.add(word.lower())
    return out


def _is_anchor(word: str, capitalised: set[str]) -> bool:
    return (any(c.isdigit() for c in word) or word in capitalised
            or any(part in NUMBER_WORDS for part in word.split("-")))


def _negations(words: list[str]) -> int:
    return sum(w in NEGATIONS or w.endswith("n't") for w in words)


def mismatch(a: str, b: str) -> str | None:
    """Why the two prompts may need different answers, or None if no difference was found."""
    wa, wb = [w.lower() for w in _tokens(a)], [w.lower() for w in _tokens(b)]
    capitalised = _capitalised(a) | _capitalised(b)

    anchors_a = [w for w in wa if _is_anchor(w, capitalised)]
    anchors_b = [w for w in wb if _is_anchor(w, capitalised)]
    if Counter(anchors_a) != Counter(anchors_b):
        return "anchors"
    if list(dict.fromkeys(anchors_a)) != list(dict.fromkeys(anchors_b)):
        return "order"
    if _negations(wa) != _negations(wb):
        return "negation"
    for sa, sb in (set(wa), set(wb)), ({_stem(w) for w in wa}, {_stem(w) for w in wb}):
        for w in sa ^ sb:
            if any(w.startswith(p) and w[len(p):] in sa | sb for p in _NEGATING_PREFIXES):
                return "negation"
    if Counter(s for s in map(_stem, wa) if s in _WATCHED_STEMS) != Counter(
            s for s in map(_stem, wb) if s in _WATCHED_STEMS):
        return "watched_word"
    ca, cb = _content(wa), _content(wb)
    if len(ca - cb) == 1 and len(cb - ca) == 1:
        return "swapped_word"
    return None


def _content(words: list[str]) -> set[str]:
    return {_stem(w.removesuffix("'s")) for w in words if w not in FUNCTION_WORDS}
