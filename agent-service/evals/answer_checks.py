"""Deterministic checks on one answer against the tool results it was given.

[2026-12-02] Card mode: the routes, figures, risks and attribution are written by
code (cards.py, covered by unit tests), and the model writes a short
recommendation from a view with no figures in it. So the checks shrink to what
the model still writes:

- figures: no time, duration, delay, percentage or minute count at all; a number
  may only be a route number, part of a line or station name in the result
  ("025", "Oakridge-41st"), or from the user's own message. This replaces
  version 2's "every figure matches the result" check, and it is exact: the
  model has no figure to quote.
- winner: a "most room" claim is about the code's winner (heuristic).
- risk: "tight" only when a risk label is high or elevated (heuristic).
- language, plain text and no route list: the reply language, no Markdown, no
  "1." list (the cards are the list).
- data gaps [2026-12-11]: no talk of what has no data ("risk is unknown", "no
  delay data", "数据不足"). The user's rule, which the cards follow too; the
  browser answer "transfer risk is listed as unknown" broke it. Checked on every
  answer, not only where the result has an unknown label: the fix removes the
  label from the model's view, and the check must still catch the wording then.

Version 2's checks (evidence markers, figure units, numbering order) and the
failures they found are kept with the evidence in docs/agent/evidence/.
"""

import json
import re

_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
_TIME = re.compile(r"\b\d{1,2}:\d{2}\b")
_UNIT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:-\s*)?(?:%|percent|％|minutes?|mins?\b|min\b|分钟|hours?|小时)"
    r"|百分之\s*\d+",
    re.IGNORECASE,
)
_CJK = re.compile(r"[㐀-䶿一-鿿]")
_LIST_LINE = re.compile(r"^\s*(?:\d+[.)、]|[-*•])\s", re.MULTILINE)
_MARKDOWN = re.compile(r"\*\*|__|^#{1,6}\s|`", re.MULTILINE)
_ENGLISH_PROSE = re.compile(r"\b(?:the|is|are|usually|and|of|on|with|minutes?)\b", re.I)


def _strings(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, str):
        yield value


def facts(tool_results: list[str]) -> dict:
    """What the answer may mention, from the views the model was given."""
    names, route_numbers, risks = set(), set(), set()
    winners: dict = {}
    for content in tool_results:
        try:
            data = json.loads(content)
        except ValueError:
            continue
        for text in _strings(data):
            names |= {float(n) for n in _NUMBER.findall(text)}
        for route in data.get("routes", []):
            route_numbers.add(route.get("number"))
            risks |= {r.get("risk") for r in route.get("transfer_risks", [])}
        winners.update(data.get("comparison") or {})
    return {
        "name_numbers": names,
        "route_numbers": route_numbers - {None},
        "risks": risks - {None},
        "comparison": winners,
    }


def check_figures(answer: str, f: dict, user_text: str) -> list[str]:
    problems = [f"time {t} in the answer" for t in _TIME.findall(answer) if t not in user_text]
    problems += [
        f"figure {m.group(0)!r} in the answer"
        for m in _UNIT.finditer(answer)
        if m.group(0) not in user_text
    ]
    allowed = (
        f["name_numbers"]
        | {float(n) for n in f["route_numbers"]}
        | {float(n) for n in _NUMBER.findall(user_text)}
    )
    body = _UNIT.sub(" ", _TIME.sub(" ", answer))
    problems += [
        f"number {n} is not a route number, a name or from the question"
        for n in _NUMBER.findall(body)
        if float(n) not in allowed
    ]
    return problems


def check_language(answer: str, lang: str) -> list[str]:
    """English: no Chinese at all. Chinese: some Chinese, and no English prose in it
    -- place and line names are English, but "the", "is", "usually" are not names."""
    cjk = len(_CJK.findall(answer))
    if lang == "en" and cjk:
        return [f"English expected, found {cjk} Chinese characters"]
    # Card-mode answers can be one short sentence ("路线 2 在 Metrotown Station 换乘 049。").
    if lang == "zh" and cjk < 2:
        return [f"Chinese expected, found only {cjk} Chinese characters"]
    if lang == "zh" and len(_ENGLISH_PROSE.findall(answer)) >= 4:
        return ["English prose inside a Chinese answer"]
    return []


def check_plain_text(answer: str) -> list[str]:
    problems = ["Markdown in the answer"] if _MARKDOWN.search(answer) else []
    if _LIST_LINE.search(answer):
        problems.append("a list in the answer (the cards are the list)")
    return problems


# [2026-12-02] With two routes "more room" is the claim too ("想换乘更从容的话选路线 2").
_SUPERLATIVE = re.compile(
    # Up to two words between: "the most transfer slack" (2026-12-03 false positive).
    r"(?:most|more) (?:\w+ ){0,2}(?:time|room|slack|buffer)|roomi|"
    r"最充裕|最宽裕|余量最|时间最多|最从容|更从容|更充裕|更宽裕|余量更",
    re.IGNORECASE,
)
_ROUTE_NAMED = re.compile(r"(?:route|option|路线|方案|第)\s*(\d)|(\d)\s*号", re.IGNORECASE)


def _gap(mention: re.Match, claim: re.Match) -> int:
    """Characters between a route mention and a claim, whichever comes first."""
    if mention.end() <= claim.start():
        return claim.start() - mention.end()
    return max(0, mention.start() - claim.end())


def _subject(text: str, claim: re.Match) -> int | None:
    named = [(_gap(m, claim), int(m.group(1) or m.group(2))) for m in _ROUTE_NAMED.finditer(text)]
    return min(named)[1] if named else None


def check_named_winner(answer: str, winner: int | None) -> list[str]:
    """Heuristic: each "most room" claim is about the code's winner: the route named
    nearest to the claim in its clause, or, when the clause names none, in its
    sentence ("take Route 2: it has the most slack"). Other routes may be named
    for contrast. Brittle (M8); read the misses."""
    if winner is None:
        return []
    claims = 0
    for sentence in re.split(r"[.!?。！？\n]", answer):
        for clause in re.split(r"[；;，,：:]", sentence):
            for claim in _SUPERLATIVE.finditer(clause):
                subject = _subject(clause, claim)
                if subject is None:
                    whole = next(
                        m for m in _SUPERLATIVE.finditer(sentence) if m.group(0) == claim.group(0)
                    )
                    subject = _subject(sentence, whole)
                if subject is None:
                    continue
                claims += 1
                if subject != winner:
                    return [
                        f"'most room' is said of route {subject}, expected {winner}: "
                        f"{sentence[:80]!r}"
                    ]
    return [] if claims else [f"no sentence names the route with the most room ({winner})"]


_TIGHT = re.compile(r"(?<!not )\btight\b|\brisky\b|偏紧|很紧|较紧|太紧|紧凑|来不及|偏小", re.I)


def check_risk_wording(answer: str, f: dict) -> list[str]:
    """No "tight" when every risk label is low or unknown. Heuristic (word list).
    The reverse (a high risk left unmentioned) is no longer required: the card
    states every risk, and the model may recommend on other grounds."""
    if _TIGHT.search(answer) and f["risks"] <= {"low", "unknown"}:
        return [f"calls a connection tight, but the risks are {sorted(f['risks']) or 'none'}"]
    return []


# Phrases about missing data or an unknown label, in either language (word list).
_DATA_GAP = re.compile(
    r"\bunknown\b|\bnot known\b|\bno (?:\w+ ){0,2}data\b|\b(?:insufficient|not enough|"
    r"too little|limited) (?:\w+ ){0,2}data\b|\bdata (?:is|are) (?:missing|unavailable)\b|"
    r"未知|不明|没有(?:\S{0,4})数据|无数据|数据不足|缺少数据|暂无数据|无法评估|无法判断",
    re.IGNORECASE,
)


def check_data_gaps(answer: str) -> list[str]:
    """Heuristic (word list): the answer does not mention what has no data."""
    found = [m.group(0) for m in _DATA_GAP.finditer(answer)]
    return [f"mentions missing data: {found!r}"] if found else []
