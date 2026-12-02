"""Deterministic checks on one answer against the tool results it was given.

Each check returns a list of problems (empty = pass). They are rules a reader can
verify by hand, not a judge model (M8: start with checks that cannot drift).
What they cannot see -- whether a sentence is *true* of the figures it quotes --
is what the heuristic checks approximate and what the error analysis reads.

Numbers are compared as values: "6.8" in the answer matches 6.8 in the result;
"about 7 minutes" for 6.8 is accepted (a whole-number rounding), "12 minutes"
for a 12 % share is not -- a figure must come back with its own unit.
"""

import json
import re

from agent_service.prompts import _ATTRIBUTION, EVIDENCE_CLOSE, EVIDENCE_OPEN

_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
_TIME = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MINUTES = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-\s*)?(?:minutes?|mins?\b|min\b|分钟|分)")
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent|％)|百分之\s*(\d+(?:\.\d+)?)")
_CJK = re.compile(r"[㐀-䶿一-鿿]")
_NUMBERED_LINE = re.compile(r"^\s*(\d+)[.)、]\s", re.MULTILINE)
_MARKDOWN = re.compile(r"\*\*|__|^#{1,6}\s|`", re.MULTILINE)
_EVIDENCE = re.compile(re.escape(EVIDENCE_OPEN) + r"(.*?)" + re.escape(EVIDENCE_CLOSE), re.DOTALL)

# Minute-valued and share-valued fields of plan_trip's result: the figures that
# carry a unit, and the delay-history ones that must be marked as evidence.
DELAY_MINUTES = ("typical_delay_min", "one_in_ten_trips_late_by_min")
OTHER_MINUTES = ("slack_min", "tightest_transfer_slack_min", "duration_min", "fastest_by_min")
SHARES = ("share_of_observations_5min_late",)


def _walk(value, key=None):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v, key)
    else:
        yield key, value


def facts(tool_results: list[str]) -> dict:
    """What the answer may quote, from the JSON the model was given."""
    delay_min, other_min, percents, numbers, times = set(), set(), set(), set(), set()
    route_numbers = set()
    for content in tool_results:
        try:
            data = json.loads(content)
        except ValueError:
            continue
        for route in data.get("routes", []):
            route_numbers.add(route.get("number"))
        for key, value in _walk(data):
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, int | float):
                numbers.add(float(value))
                if key in DELAY_MINUTES:
                    delay_min.add(float(value))
                elif key in OTHER_MINUTES:
                    other_min.add(float(value))
                elif key in SHARES:
                    percents.add(round(value * 100, 1))
            elif isinstance(value, str):
                for h, m in _TIME.findall(value):
                    times.add((int(h), int(m)))
                for match in _NUMBER.findall(value):
                    numbers.add(float(match))
    numbers |= percents
    return {
        "delay_minutes": delay_min,
        "minutes": delay_min | other_min,
        "other_minutes": other_min,
        "percents": percents,
        "numbers": numbers,
        "times": times,
        "route_numbers": route_numbers - {None},
    }


def _close(value: float, allowed: set[float]) -> bool:
    """Exact, or a whole-number rounding of an allowed value ("about 7" for 6.8)."""
    return any(value == a or (value == int(value) and abs(value - a) < 1) for a in allowed)


def _strip_times_and_dates(text: str) -> str:
    return _TIME.sub(" ", _DATE.sub(" ", text))


def check_figures(answer: str, f: dict, user_text: str) -> list[str]:
    """Minutes come from minute fields, percentages from shares, and no other
    number is invented. Times must be times in the result (24- or 12-hour)."""
    problems = []
    for h, m in _TIME.findall(answer):
        h, m = int(h), int(m)
        if (h, m) not in f["times"] and (h + 12, m) not in f["times"]:
            problems.append(f"time {h}:{m:02d} is not in the result")
    body = _strip_times_and_dates(answer)
    for match in _MINUTES.finditer(body):
        value = float(match.group(1))
        # 5 is the lateness threshold in share_of_observations_5min_late's name.
        if not _close(value, f["minutes"] | {5.0}):
            problems.append(f"{match.group(0)!r} is not a minute figure in the result")
    for match in _PERCENT.finditer(body):
        value = float(match.group(1) or match.group(2))
        if not _close(value, f["percents"]):
            problems.append(f"{match.group(0)!r} is not a share in the result")
    user_numbers = {float(n) for n in _NUMBER.findall(user_text)}
    # "1 in 10" is the prompt's own phrasing for the p90; 5 is the lateness threshold.
    allowed = (
        f["numbers"] | user_numbers | {1.0, 10.0, 5.0} | {float(n) for n in f["route_numbers"]}
    )
    for match in _NUMBER.findall(body):
        if not _close(float(match), allowed):
            problems.append(f"number {match} is not in the result or the question")
    return problems


def check_evidence(answer: str, f: dict, lang: str, data_as_of: str | None) -> list[str]:
    """Delay-history figures sit inside the markers; each marked passage opens
    with the attribution, naming the snapshot date."""
    problems = []
    passages = _EVIDENCE.findall(answer)
    prefix = _ATTRIBUTION[lang].split("<data_as_of>")[0].rstrip("（( ")
    for passage in passages:
        if not passage.strip().startswith(prefix):
            problems.append(f"marked passage does not start with the attribution: {passage[:40]!r}")
        elif data_as_of and data_as_of not in passage:
            problems.append(f"attribution without data_as_of {data_as_of}")
    outside = _EVIDENCE.sub(" ", answer)
    for match in _MINUTES.finditer(_strip_times_and_dates(outside)):
        value = float(match.group(1))
        # A value that is also a slack or duration may be that, and is not flagged:
        # the 2026-12-01 run flagged "9 minutes of slack" because a p90 was 9.0 too.
        if value in f["delay_minutes"] and not _close(value, f["other_minutes"]):
            problems.append(f"delay figure {match.group(0)!r} outside the evidence markers")
    for match in _PERCENT.finditer(outside):
        problems.append(f"share {match.group(0)!r} outside the evidence markers")
    if outside.count(EVIDENCE_OPEN) or outside.count(EVIDENCE_CLOSE):
        problems.append("unbalanced evidence markers")
    return problems


def check_numbering(answer: str, f: dict) -> list[str]:
    used = {int(n) for n in _NUMBERED_LINE.findall(answer)}
    stray = used - f["route_numbers"]
    return [f"numbered item {n} is not a route number in the result" for n in sorted(stray)]


_ENGLISH_PROSE = re.compile(r"\b(?:the|is|are|usually|and|of|on|with|minutes?)\b", re.I)


def check_language(answer: str, lang: str) -> list[str]:
    """English: no Chinese at all. Chinese: enough Chinese, and no English prose
    in it -- place and line names are English, but "the", "is", "usually" are not
    names (2026-12-01: a Chinese answer with an English evidence passage)."""
    cjk = len(_CJK.findall(answer))
    if lang == "en" and cjk:
        return [f"English expected, found {cjk} Chinese characters"]
    if lang == "zh" and cjk < 20:
        return [f"Chinese expected, found only {cjk} Chinese characters"]
    if lang == "zh" and len(_ENGLISH_PROSE.findall(answer)) >= 4:
        return ["English prose inside a Chinese answer"]
    return []


def check_plain_text(answer: str) -> list[str]:
    return ["Markdown in the answer"] if _MARKDOWN.search(answer) else []


_SUPERLATIVE = re.compile(
    r"most (?:time|room|slack|buffer)|roomiest|"
    r"最充裕|最宽裕|余量最|时间最多|最从容",
    re.IGNORECASE,
)
_ROUTE_NAMED = re.compile(r"(?:route|option|路线|方案|第)\s*(\d)|(\d)\s*号", re.IGNORECASE)


def check_named_winner(answer: str, winner: int | None) -> list[str]:
    """Heuristic: each "most room" claim is about the code's winner, judged by the
    route named nearest to the claim in its sentence. Other routes may be named
    for contrast ("9 minutes against route 1's 3"): the 2026-12-01 run flagged
    five such correct answers when any other route in the sentence failed it.
    Still brittle (M8); read the misses."""
    if winner is None:
        return []
    sentences = re.split(r"(?<=[.!?。！？；;])\s*|\n", answer)
    claims = 0
    for s in sentences:
        for claim in _SUPERLATIVE.finditer(s):
            named = [
                (abs(m.start() - claim.start()), int(m.group(1) or m.group(2)))
                for m in _ROUTE_NAMED.finditer(s)
            ]
            if not named:
                continue
            claims += 1
            subject = min(named)[1]
            if subject != winner:
                return [f"'most room' is said of route {subject}, expected {winner}: {s[:80]!r}"]
    return [] if claims else [f"no sentence names the route with the most room ({winner})"]


_TIGHT = re.compile(r"(?<!not )\btight\b|\brisky\b|偏紧|很紧|较紧|太紧|紧凑|来不及", re.IGNORECASE)


def check_risk_wording(answer: str, tool_results: list[str]) -> list[str]:
    """What the answer says about connections agrees with the risk labels: no
    "tight" when every label is low or unknown, and "tight" when one is high or
    elevated. Heuristic (word lists); 2026-12-01: a low-risk 3-minute connection
    was called tight."""
    risks = set()
    for content in tool_results:
        try:
            data = json.loads(content)
        except ValueError:
            continue
        for route in data.get("routes", []):
            risks |= {r.get("risk") for r in route.get("transfer_risks", [])}
    says_tight = bool(_TIGHT.search(answer))
    if says_tight and risks <= {"low", "unknown"}:
        return [f"calls a connection tight, but the risks are {sorted(risks) or 'none'}"]
    if not says_tight and risks & {"high", "elevated"}:
        return ["a high or elevated transfer risk is not called tight"]
    return []
