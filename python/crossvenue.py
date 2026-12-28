"""Pairing the same question across two venues.

The feature is simple to describe — "show me this Kalshi market's price on
Polymarket" — and the hard part is entirely in refusing to be confidently
wrong. A mispaired market does not degrade gracefully: it renders as a large,
inviting price difference between two markets that are not the same question,
which is the single most dangerous number this app could print.

That is not hypothetical. Measured against live data from both venues, a plain
token-overlap matcher scored these as STRONG matches:

    "Will Barack Obama be the Democratic nominee"  ->  "Will Michelle Obama win…"
    "Will Mark Cuban be the Democratic nominee"    ->  "Will Mark Kelly win…"
    "Will Jon Stewart be the Democratic nominee"   ->  "Will Jon Ossoff win…"
    "Will John Fetterman be the Democratic nominee"->  "Will John Thune win…"

…while REJECTING the true "Marco Rubio"/"Marco Rubio" pair, because the
boilerplate ("will … be the democratic presidential nominee") swamps the one
token that carries the meaning. Every one of those false pairs would have shown
a double-digit "spread" between two different people.

So the matcher is built around three rules:

  1. **Rarity decides.** Tokens are weighted by inverse document frequency
     across both corpora, so shared boilerplate contributes almost nothing and
     a surname carries the match.
  2. **Names are identity.** If each side names a proper noun the other does
     not, they are different questions however much else agrees. `Barack` vs
     `Michelle` is disqualifying; `nomination` vs `presidency` is not, because
     it is two phrasings of one thing.
  3. **Confidence is reported, not hidden.** Anything below the confident
     threshold is offered as a candidate for the user to confirm, and no price
     difference is computed until a pair is confident. Under it, the panel
     shows the candidate and says why it is unsure.

And even a perfect pairing is not an arbitrage: Kalshi settles under CFTC
exchange rules against named sources, Polymarket settles via the UMA optimistic
oracle. Two identically-worded markets can resolve differently. Nothing here
returns a field called "edge" or "arb".
"""
from __future__ import annotations

import logging
import math
import re
from collections import Counter
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger("crossvenue")

# Confident enough to show a price comparison.
CONFIDENT = 0.55
# The most a pair can score once something says the matcher cannot be sure of
# it (see "Not sure, whatever the words say" in score_pair). Under CONFIDENT,
# so the pair is offered as a candidate and never priced.
UNSURE_CAP = 0.50
# Worth offering as a candidate for the user to eyeball.
CANDIDATE = 0.34

# Words that carry no identity. Deliberately includes the prediction-market
# boilerplate both venues wrap every question in.
STOP = {
    "will", "the", "a", "an", "be", "is", "are", "to", "of", "in", "on", "at",
    "by", "for", "and", "or", "this", "that", "it", "there", "before", "after",
    "than", "with", "from", "vs", "v", "have", "has", "had", "do", "does",
    "any", "up", "down", "out", "get", "who", "what", "when", "next", "win",
    "wins", "won", "winner", "nominee", "nomination", "election", "elections",
    "presidential", "president", "presidency", "market", "markets", "party",
    "above", "below", "over", "under", "between", "end", "close", "closing",
}

_WORD = re.compile(r"[a-z0-9$.']+")
# A capitalised run, ignoring the sentence-initial word (every title starts
# with "Will"/"Who", which is not a name).
_PROPER = re.compile(r"(?<!^)(?<![.!?]\s)\b([A-Z][A-Za-z.'\-]{1,})")


def tokens(text: str) -> list[str]:
    out = []
    for w in _WORD.findall((text or "").lower()):
        w = w.strip(".'")
        if len(w) > 1 and w not in STOP:
            out.append(w)
    return out


def proper_nouns(text: str) -> set[str]:
    """Tokens that look like a NAME rather than merely a rare word.

    This is what separates "Stewart vs Ossoff" (two people — disqualifying)
    from "nomination vs presidency" (one question, two phrasings — fine)."""
    out: set[str] = set()
    for w in _PROPER.findall(text or ""):
        wl = w.lower().strip(".'-")
        if len(wl) > 1 and wl not in STOP:
            out.add(wl)
    return out


# Words that make a different name of the word beside them: "New England" is
# not "England", "Manchester United" is not "Manchester City", "Michigan State"
# is not "Michigan". An agent got "New England wins" (an NFL game) paired with
# Polymarket's "Will England win?" at 0.59, confident, 9c apart, on the one
# shared word (2026-12-26). A first name is not one of these: "Donald Trump"
# and "Trump" stay the same person.
_NAME_QUALIFIERS = {
    "new", "north", "south", "east", "west", "northern", "southern", "eastern",
    "western", "central", "upper", "lower", "great", "greater", "little",
    "saint", "st", "san", "santa", "los", "las", "real", "atletico", "inter",
    "sporting", "dynamo", "united", "city", "state", "tech",
}
_RAW_WORD = re.compile(r"[A-Za-z0-9']+")


def name_qualifiers(text: str, name: str) -> set[str]:
    """The qualifier words standing directly beside `name` in `text`."""
    words = [w.lower().strip("'") for w in _RAW_WORD.findall(text or "")]
    out: set[str] = set()
    for i, w in enumerate(words):
        if w != name:
            continue
        for j in (i - 1, i + 1):
            if 0 <= j < len(words) and words[j] in _NAME_QUALIFIERS:
                out.add(words[j])
    return out


def qualified_differently(k_text: str, p_text: str, shared: set[str]) -> Optional[str]:
    """"new england vs england" when a shared name carries a qualifier on one
    side that the other side's title never says; None when none does."""
    k_words = {w.lower() for w in _RAW_WORD.findall(k_text or "")}
    p_words = {w.lower() for w in _RAW_WORD.findall(p_text or "")}
    for name in sorted(shared):
        if name in _NAME_QUALIFIERS:
            continue
        kq, pq = name_qualifiers(k_text, name), name_qualifiers(p_text, name)
        for q in sorted(kq - p_words):
            return f"{q} {name} vs {name}" if q not in ("united", "city", "state", "tech") else f"{name} {q} vs {name}"
        for q in sorted(pq - k_words):
            return f"{name} vs {q} {name}" if q not in ("united", "city", "state", "tech") else f"{name} vs {name} {q}"
    return None


_NUMBER = re.compile(r"\$?\s?([0-9][0-9,]*(?:\.[0-9]+)?)")


def numbers(text: str) -> set[float]:
    """Strikes and thresholds, read from the RAW text.

    Not from the tokens: the word splitter breaks "$150,000" on the comma into
    "$150" and "000", so "$150,000" and "$200,000" both contained "000" and
    looked like they shared a number. Two different Bitcoin strikes scored 0.93
    and would have been shown as the same market — a caught-by-test near miss
    of exactly the kind this module exists to prevent."""
    out: set[float] = set()
    for raw in _NUMBER.findall(text or ""):
        try:
            out.add(float(raw.replace(",", "")))
        except ValueError:
            continue
    return out


# ── Semantic qualifiers ─────────────────────────────────────────────────────
#
# Some words are boilerplate for OVERLAP purposes but load-bearing for MEANING.
# "president", "nominee" and "election" are in STOP because they appear in
# nearly every political title and would otherwise dominate the token score —
# but stopping them also erased the only difference between:
#
#   "nominee for the VICE Presidency"  vs  "win the PRESIDENTIAL nomination"
#   "Presidential NOMINEE"             vs  "win the presidential ELECTION"
#
# Both pairs were scored confident against live data (0.93 and 0.83) and would
# have shown a price difference between two genuinely different questions about
# the same person. So the words stay out of the token score and are read here
# instead, as canonical concepts that must AGREE.

_OFFICE_PATTERNS = [
    ("vice_president", r"vice[\s-]?presid|\bvp\b"),
    ("president", r"presiden"),
    ("senate", r"\bsenat"),
    ("house", r"\bhouse of representatives\b|\bcongressional\b"),
    ("governor", r"\bgovernor\b|\bgubernatorial\b"),
    ("mayor", r"\bmayor\b|\bmayoral\b"),
]

_STAGE_PATTERNS = [
    ("nomination", r"\bnominee\b|\bnominat|\bprimary\b|\bprimaries\b"),
    ("general_election", r"\bgeneral election\b|win the [^.]{0,24}election\b"
                         r"|\bbe elected\b|\bbecome (?:the )?president\b"),
]


# A capitalised name, then "and", then another capitalised name.
_NAME_CONJUNCTION = re.compile(
    r"[A-Z][A-Za-z.'-]+\s+and\s+[A-Z][A-Za-z.'-]+")


def conjoins_names(text: str) -> bool:
    """Does this title join two capitalised names with "and"?

    "Will Gavin Newsom AND JD Vance be the 2028 Democratic and Republican
    nominees" is a COMBO market: it pays only if both legs land. Matched
    against Polymarket's "Will Gavin Newsom win the 2028 Democratic
    presidential nomination" it scored 0.78 — confident — on live data
    (2026-08-25), because every rule here was symmetric and the Kalshi side
    merely named someone extra.

    That pair is worse than a random mismatch. P(A and B) <= P(A) by
    construction, so a joint priced against its own single leg does not just
    risk a wrong number — it guarantees a standing, one-directional "spread"
    that is pure artifact, which is the most inviting shape a wrong pair can
    take.
    """
    return bool(_NAME_CONJUNCTION.search(text or ""))


def _first_match(text: str, patterns: list[tuple[str, str]]) -> Optional[str]:
    t = (text or "").lower()
    for name, pattern in patterns:
        if re.search(pattern, t):
            return name
    return None


def office(text: str) -> Optional[str]:
    """Which office a question is about. Ordered so `vice president` is caught
    before the plain `president` substring it contains."""
    return _first_match(text, _OFFICE_PATTERNS)


def stage(text: str) -> Optional[str]:
    """Nomination or the general election — two different questions about the
    same person in the same cycle, and routinely priced tens of cents apart."""
    return _first_match(text, _STAGE_PATTERNS)


# Direction and negation are the sharpest edge a question has, and both were
# invisible to the scorer: `above`, `below`, `over`, `under`, `before`, `after`
# are all STOPWORDS (they are boilerplate for overlap purposes), and they are
# lowercase so they can never reach the proper-noun disqualifier either. A
# question and its exact opposite therefore scored at the very top of the
# scale. Measured on the shipped module:
#
#   "Bitcoin above $120,000 ..." vs "Bitcoin below $120,000 ..."   -> 1.000
#   "Powell remain Fed Chair"    vs "Powell NOT remain Fed Chair"  -> 0.833
#
# Both were CONFIDENT (>= 0.55), and confidence is the only gate on pricing —
# so the panel rendered a permanent, inviting "spread" between a market and
# its own complement. That is the most dangerous number this module can print.

_DIRECTION_PATTERNS = [
    ("above", r"\babove\b|\bover\b|\bgreater\b|\bhigher\b|\bexceed|\bat least\b|\bor more\b|\bup\b"),
    ("below", r"\bbelow\b|\bunder\b|\bless\b|\blower\b|\bbeneath\b|\bat most\b|\bor fewer\b|\bor less\b|\bdown\b"),
]

_NEGATION = re.compile(
    r"\bnot\b|\bno longer\b|\bnever\b|\bfail(?:s|ed)? to\b|\bwithout\b|\bn't\b")


def direction(text: str) -> Optional[str]:
    """Which way a threshold question points, or None when it states neither.

    Deliberately returns None when BOTH appear (e.g. a "between X and Y" range
    names both edges): that is not evidence of a direction, and guessing one
    would be worse than admitting we cannot tell."""
    t = (text or "").lower()
    hits = [name for name, pat in _DIRECTION_PATTERNS if re.search(pat, t)]
    return hits[0] if len(hits) == 1 else None


def negated(text: str) -> bool:
    """Whether the question asks for a thing NOT to happen."""
    return bool(_NEGATION.search((text or "").lower()))


# What KIND of market a title describes, where the title says so. A game has
# several markets that all carry the same two team names: who wins, by how
# much, and how many points. A city has a football team and a weather market.
# Names are identity in this module, so those all scored as one question.
# Live, 2026-12-25 (Kalshi "Sydney Kings wins" / "Chicago wins"):
#
#   -> "Spread: Sydney Kings (-4.5)"                              0.878
#   -> "Sydney Kings vs. Illawarra Hawks: O/U 190.5"              0.701
#   -> "Will the highest temperature in Chicago be 33°F or
#       below on December 26?"                                    0.567
#
# all CONFIDENT, the last one priced at 62c against 0.5c. The kind must agree:
# stated on one side only, or differently on each, is not the same question.
_TYPE_PATTERNS = [
    ("point-spread", r"\bspread\b|\bhandicap\b|\(\s*[+\-−]\s*\d+(?:\.\d+)?\s*\)"
                     r"|\bwins? by\b|\bmargin\b"),
    ("over/under", r"\bo\s*/\s*u\b|\bover\s*/\s*under\b|\btotals?\s*:"
                   r"|\btotal (?:points|goals|runs|games|maps|sets|kills|rounds|score)\b"),
    ("temperature", r"\btemperature\b|\btemp\b|\d\s*°|°\s*[fc]\b|\bdegrees\b"),
]


def market_type(text: str) -> Optional[str]:
    """point-spread, over/under or temperature when the title says so, else
    None. None is "an ordinary yes/no question as far as the words go", and it
    does not agree with a title that names a kind."""
    return _first_match(text, _TYPE_PATTERNS)


_VERSUS = re.compile(r"\bvs\.?(?:\s|$)|\bversus\b", re.IGNORECASE)
_QUESTION_START = re.compile(
    r"^\s*(?:will|is|are|was|does|do|did|can|has|have|who|what|which|when|how)\b",
    re.IGNORECASE)


def lists_two_sides(text: str) -> bool:
    """Is this a market BETWEEN two sides ("Packers vs. Bears") rather than a
    yes/no question about one of them?

    Polymarket lists a game as one market with the two teams as its outcomes,
    and the row this app reads carries one price, for one of the two. Kalshi
    lists the same game as two yes/no markets ("Chicago wins", "Green Bay
    wins"). Both Kalshi markets share the game's names with the one Polymarket
    market, so at most one of them can be the side its price is for, and
    nothing in the text says which."""
    t = (text or "").strip()
    return (bool(_VERSUS.search(t)) and not t.endswith("?")
            and not _QUESTION_START.match(t))


def rare_cut(idf: dict[str, float]) -> float:
    """How rare a token must be to count as distinctive: half as rare as the
    rarest token in the corpus. Relative, because idf grows with the corpus
    and a fixed number would mean something else for every size of sweep."""
    return 0.5 * max(idf.values(), default=1.0)


def build_idf(docs: list[list[str]]) -> dict[str, float]:
    df: Counter = Counter()
    for d in docs:
        for t in set(d):
            df[t] += 1
    n = max(1, len(docs))
    return {t: math.log(n / (1 + c)) + 1.0 for t, c in df.items()}


def _parse_dt(v: Any) -> Optional[datetime]:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def _discriminators(toks: list[str], idf: dict[str, float]) -> set[str]:
    """The rarest tokens in a title — the ones that pick this market out of its
    event rather than describing the event."""
    uniq = set(toks)
    if not uniq:
        return set()
    top = max(idf.get(t, 1.0) for t in uniq)
    cut = max(top * 0.62, 2.0)
    return {t for t in uniq if idf.get(t, 1.0) >= cut}


def _phrase(items) -> str:
    """A short, readable list. These strings are rendered verbatim in the UI,
    so a Python list repr would put brackets and quotes on screen."""
    vals = [str(x) for x in sorted(items)][:3]
    if not vals:
        return ""
    if len(vals) == 1:
        return vals[0]
    return ", ".join(vals[:-1]) + " and " + vals[-1]


def _num_phrase(items) -> str:
    def fmt(x: float) -> str:
        return str(int(x)) if float(x).is_integer() else str(x)
    return _phrase([fmt(x) for x in sorted(items)])


def score_pair(
    k_text: str, p_text: str, idf: dict[str, float],
    k_close: Any = None, p_close: Any = None,
    rare: Optional[float] = None,
) -> tuple[float, list[str]]:
    """(confidence 0..1, reasons). The reasons are shown to the user verbatim —
    a pairing the user cannot audit is a pairing they should not trade on.

    `rare` is rare_cut(idf), passed in by a caller that scores many pairs
    against one corpus."""
    kt, pt = tokens(k_text), tokens(p_text)
    ka, pa = set(kt), set(pt)
    if not ka or not pa:
        return 0.0, ["nothing to compare"]
    # Set by any rule below that means "this cannot be called the same
    # question, however well the words agree". Applied last, after the date
    # bonus, so nothing can lift such a pair back over CONFIDENT.
    unsure = False

    shared = ka & pa
    w_shared = sum(idf.get(t, 1.0) for t in shared)
    w_all = sum(idf.get(t, 1.0) for t in ka | pa)
    conf = (w_shared / w_all) if w_all else 0.0
    why: list[str] = []

    kd, pd = _discriminators(kt, idf), _discriminators(pt, idf)
    if kd and pd:
        shared_d = kd & pd
        kp, pp = proper_nouns(k_text), proper_nouns(p_text)
        # Only PROPER NOUNS count as identity, and only rare ones.
        only_k = {t for t in (kd - pd) & kp if idf.get(t, 1.0) >= 3.0}
        only_p = {t for t in (pd - kd) & pp if idf.get(t, 1.0) >= 3.0}

        if only_k and only_p:
            # Each side names something the other never mentions. This is the
            # Barack/Michelle case, and it is disqualifying regardless of how
            # much boilerplate agrees.
            conf *= 0.12
            why.append(
                f"different names ({_phrase(only_k)} vs {_phrase(only_p)})")
        elif shared_d and qualified_differently(k_text, p_text, shared_d):
            # The shared word is half of a different name on one side.
            conf *= 0.12
            why.append(f"different names ({qualified_differently(k_text, p_text, shared_d)})")
        elif shared_d:
            conf = min(1.0, conf + 0.22)
            why.append(f"both name {_phrase(shared_d)}")
        else:
            conf *= 0.15
            why.append(
                f"no shared key terms ({_phrase(kd)} vs {_phrase(pd)})")

    # Numbers are strikes and thresholds — the same symmetric test as names.
    #
    # "Requires a shared number" is not enough: both
    #   "Will Bitcoin reach $150,000 by December 31, 2026?"  and
    #   "Will Bitcoin reach $200,000 by December 31, 2026?"
    # contain 31 and 2026, so their number sets always intersect and two
    # different Bitcoin strikes scored 0.93. What matters is whether each side
    # carries a number the other one does not.
    k_nums, p_nums = numbers(k_text), numbers(p_text)
    only_kn, only_pn = k_nums - p_nums, p_nums - k_nums
    if only_kn and only_pn:
        conf *= 0.35
        why.append(
            f"different numbers ({_num_phrase(only_kn)} vs {_num_phrase(only_pn)})")
    elif k_nums and p_nums and (k_nums & p_nums):
        why.append(f"same numbers ({_num_phrase(k_nums & p_nums)})")

    # Office and stage must agree when both sides state one. Same person, same
    # cycle, different office (or nomination vs general election) is a
    # different market — and the prices differ accordingly, which is exactly
    # what made the false pair look like an opportunity.
    k_off, p_off = office(k_text), office(p_text)
    if k_off and p_off and k_off != p_off:
        conf *= 0.10
        why.append(f"different office: {k_off.replace('_', ' ')} vs "
                   f"{p_off.replace('_', ' ')}")
    k_stage, p_stage = stage(k_text), stage(p_text)
    if k_stage and p_stage and k_stage != p_stage:
        conf *= 0.10
        why.append(f"different stage: {k_stage.replace('_', ' ')} vs "
                   f"{p_stage.replace('_', ' ')}")
    elif bool(k_stage) != bool(p_stage):
        # One side names its stage and the other does not. That is UNKNOWN,
        # not agreement — and reading a missing stage as a matching one paired
        # "Will Donald Trump announce a run for President" with "Will Donald
        # Trump win the 2028 US Presidential Election" at 0.59 confident on
        # live data: 23.0c against 1.95c, a 21c difference between announcing
        # a candidacy and winning an election.
        conf *= 0.45
        stated = (k_stage or p_stage).replace("_", " ")
        why.append(f"only one side says it is about the {stated}")

    # Opposite sides of the same threshold are not the same question — they are
    # complements, and their prices sum to ~100c by construction, so pairing
    # them manufactures a permanent maximum-width "spread".
    k_dir, p_dir = direction(k_text), direction(p_text)
    if k_dir and p_dir and k_dir != p_dir:
        conf *= 0.05
        why.append(f"opposite directions: {k_dir} vs {p_dir}")

    # Same for an explicit negation on one side only.
    if negated(k_text) != negated(p_text):
        conf *= 0.05
        why.append("one side asks for the opposite outcome")

    # A combined market is not the same question as one of its legs.
    if conjoins_names(k_text) != conjoins_names(p_text):
        conf *= 0.20
        why.append("one side combines two names, the other names one")

    # ── Not sure, whatever the words say ──
    #
    # The kind of market must agree (see _TYPE_PATTERNS).
    k_type, p_type = market_type(k_text), market_type(p_text)
    if k_type != p_type:
        conf *= 0.5
        unsure = True
        if k_type and p_type:
            why.append(f"different kinds of market: {k_type} vs {p_type}")
        else:
            kind = k_type or p_type
            why.append(f"only one side is {'an' if kind[0] in 'aeiou' else 'a'} "
                       f"{kind} market")

    # A Polymarket market between two sides has one price, for one of them.
    if lists_two_sides(p_text):
        unsure = True
        why.append(
            "Polymarket lists this as one market between two sides, so its "
            "price is for one of them and may not be this one")

    # One distinctive word is not an identity. "Chicago wins" (a football
    # game) shares its only rare word with every market about Chicago, and
    # +0.22 for the shared name and +0.10 for the date carried it over the
    # line. With fewer than two the pair can be offered, never priced.
    #
    # Unless the two are the same sentence: every word of the Kalshi title is
    # in Polymarket's, Polymarket names nothing distinctive of its own, the
    # numbers are the same and they close within two days of each other. The
    # rule above alone took the price off "Oscars 2027: Best Picture / Hamnet"
    # against "Will Hamnet win Best Picture at the 2027 Oscars?" and off
    # "recession in 2027": one-word outcomes are most of what Kalshi lists.
    cut = rare_cut(idf) if rare is None else rare
    k_rare = {t for t in ka if idf.get(t, 1.0) >= cut}
    kdt, pdt = _parse_dt(k_close), _parse_dt(p_close)
    days = abs((kdt - pdt).total_seconds()) / 86400.0 if kdt and pdt else None
    same_sentence = (
        ka <= pa and k_nums == p_nums and days is not None and days <= 2
        and not {t for t in pa - ka if idf.get(t, 1.0) >= cut})
    if len(k_rare) < 2 and not same_sentence:
        unsure = True
        why.append(
            f"the Kalshi title has only one distinctive word ({_phrase(k_rare)})"
            if k_rare else "the Kalshi title has no distinctive word")

    # The same holds the other way round: "Will England win?" names one thing
    # and says nothing about which contest, so it can be offered, never priced.
    p_rare = {t for t in pa if idf.get(t, 1.0) >= cut}
    if len(p_rare) < 2 and len(k_rare) >= 2 and not same_sentence:
        unsure = True
        why.append(
            f"the Polymarket question has only one distinctive word ({_phrase(p_rare)})"
            if p_rare else "the Polymarket question has no distinctive word")

    if days is not None:
        if days <= 2:
            conf = min(1.0, conf + 0.10)
            why.append("same close date")
        elif days > 30:
            conf *= 0.4
            why.append(f"close dates {days:.0f} days apart")
    else:
        why.append("close dates could not be compared")

    conf = max(0.0, min(1.0, conf))
    if unsure:
        conf = min(conf, UNSURE_CAP)
    return round(conf, 3), why


def find_matches(
    kalshi_market: dict, poly_markets: list[dict], limit: int = 4,
) -> list[dict]:
    """Rank Polymarket candidates for one Kalshi market.

    Kalshi puts the outcome in `yesSubTitle` ("Marco Rubio") and the question in
    the title ("Who will win…"), while Polymarket puts the whole thing in one
    question string — so both Kalshi fields are used as the text to match.

    So is the EVENT's title (`eventTitle`), when the row has one. For a game
    it is the only place the other team is named: the market is "Chicago
    wins", the event "Green Bay vs Chicago". Without it the Kalshi side was
    one word, and one word matches anything else about Chicago.
    """
    k_text = " ".join(filter(None, [
        kalshi_market.get("title") or "",
        kalshi_market.get("yesSubTitle") or "",
    ]))
    ev_title = str(kalshi_market.get("eventTitle") or "").strip()
    if ev_title and ev_title.lower() not in k_text.lower():
        # Its own sentence: the first word of a sentence is never read as a
        # name (every title starts with "Will" or "Who").
        k_text = f"{k_text.rstrip('. ')}. {ev_title}"
    p_texts = [(p.get("question") or "") for p in poly_markets]
    idf = build_idf([tokens(k_text)] + [tokens(t) for t in p_texts])
    rare = rare_cut(idf)

    scored: list[dict] = []
    for p, p_text in zip(poly_markets, p_texts):
        conf, why = score_pair(
            k_text, p_text, idf,
            kalshi_market.get("closeTime"), p.get("endDate"), rare,
        )
        if conf < CANDIDATE:
            continue
        scored.append({
            "confidence": conf,
            "confident": conf >= CONFIDENT,
            "reasons": why,
            "market": p,
        })
    scored.sort(key=lambda x: -x["confidence"])
    return scored[:limit]


def compare(kalshi_market: dict, poly_market: dict) -> dict:
    """The two venues' prices side by side.

    `differenceCents` is a PRICE DIFFERENCE and nothing more. It is not an
    edge, not an arb, and the field is named so that no caller can mistake it
    for one — the two contracts settle under different rules, by different
    mechanisms, and can disagree at expiry even when the English matches.
    """
    k_bid, k_ask = kalshi_market.get("yesBid"), kalshi_market.get("yesAsk")
    p_bid, p_ask = poly_market.get("yesBid"), poly_market.get("yesAsk")

    def _mid(b, a):
        return round((b + a) / 2.0, 2) if (b is not None and a is not None) else None

    k_mid, p_mid = _mid(k_bid, k_ask), _mid(p_bid, p_ask)
    diff = round(k_mid - p_mid, 2) if (k_mid is not None and p_mid is not None) else None

    # Where is YES cheaper to BUY right now? Comparing ask to ask is the only
    # like-for-like: a bid on one venue against an ask on the other is not a
    # comparison, it is a spread with extra steps.
    cheaper = None
    if k_ask is not None and p_ask is not None:
        if abs(k_ask - p_ask) >= 0.5:
            cheaper = "kalshi" if k_ask < p_ask else "polymarket"
        else:
            cheaper = "neither"

    return {
        "kalshiBid": k_bid, "kalshiAsk": k_ask, "kalshiMid": k_mid,
        "polyBid": p_bid, "polyAsk": p_ask, "polyMid": p_mid,
        "differenceCents": diff,
        "cheaperToBuyYes": cheaper,
        "askDifferenceCents": (
            round(abs(k_ask - p_ask), 2)
            if (k_ask is not None and p_ask is not None) else None
        ),
    }


VENUE_NOTE = (
    "These are two different venues, not two windows onto one market. Kalshi is "
    "a CFTC-regulated US exchange: contracts settle under published exchange "
    "rules against named sources, and member funds sit in segregated accounts. "
    "Polymarket is an on-chain venue settling through the UMA optimistic "
    "oracle, where a resolution is proposed and can be disputed by token "
    "holders. Two markets asking the same question in English can still settle "
    "differently — so a price difference here is a price difference, not free "
    "money, and it is never presented as one."
)
