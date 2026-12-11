"""Route cards: plan_trip's result as the user sees it, written by code [2026-12-02].

Three eval rounds (docs/agent/evidence/2026-12-01-prompt-only-failures) showed
that asking the model to restate routes, figures and risks fails at a low,
non-converging rate: a 27 % share quoted as 10 %, list order not matching the
route numbers, a low-risk connection called tight, "route 1 is 20 minutes
faster than the fastest route". Those are facts the code already has, so the
code writes them (M5) and the model only recommends (prompts.py).

One module renders three views of one TripResult, so they cannot disagree (M2):
- cards(): what the chat shows, one card per route;
- model_view(): what the model reads -- route numbers, lines, stations, risk
  labels and the comparison winners, and no figure it could misquote; no
  "unknown" label either, which the model would otherwise mention;
- history_text(): what the next request carries of this answer, so "where do I
  change on route 2" can be answered; stations and lines only, no figures.
"""

import re

from agent_service.trip_plan import Leg, Route, TripResult

ATTRIBUTION = {
    "zh": "根据 Transit 最近的数据清洗结果（截至 {as_of}）",
    "en": "According to Transit's latest processed data (through {as_of})",
}

_WORDS = {
    "zh": {
        "route": "路线 {n}",
        "direct": "直达",
        "transfers": "换乘 {k} 次",
        "span": "{dep} 上车 → {arr} 下车",
        "minutes": "含步行全程 {m} 分钟",
        "towards": "往 {h}",
        "shortest": "用时最短",
        "shortest_by": "用时最短，少 {m} 分钟",
        "arrives_first": "最早到达",
        "fewest_transfers": "换乘最少",
        "most_transfer_slack": "换乘最从容",
        "transfer": "在 {at} 换乘，留有 {m} 分钟",
        "delay": "{line} 在{window} 通常晚约 {typ} 分钟；每 10 班有 1 班晚 {p90} 分钟或更多；"
        "{pct}% 的观测晚 5 分钟以上。",
        "high": "{at} 换乘风险高：前一段车通常晚到的时间就超过了换乘余量。",
        "elevated": "{at} 换乘有一定风险：前一段车约每 10 班有 1 班晚到会赶不上。",
        "low": "{at} 换乘比较从容。",
        "weekday": "工作日",
        "bound": {"NB": "北行", "SB": "南行", "EB": "东行", "WB": "西行"},
        "saturday": "周六",
        "sunday": "周日",
        "shown": "（已向用户展示以下路线卡片）",
        "board": "在 {stop} 上车",
        "change": "在 {stop} 换乘 {line}",
        "alight": "在 {stop} 下车",
        "colon": "：",
        "comma": "，",
    },
    "en": {
        "route": "Route {n}",
        "direct": "Direct",
        "transfers": "{k} transfer{s}",
        "span": "Board {dep} → off {arr}",
        "minutes": "{m} min door to door",
        "towards": "towards {h}",
        "shortest": "Shortest trip",
        "shortest_by": "Shortest trip, {m} min less",
        "arrives_first": "Arrives first",
        "fewest_transfers": "Fewest transfers",
        "most_transfer_slack": "Most time to transfer",
        "transfer": "Change at {at}, {m} min to make it",
        "delay": "The {line} on {window} is usually about {typ} min late; 1 trip in 10 is "
        "{p90} min late or more; {pct}% of observations are 5 min late or more.",
        "high": "The transfer at {at} is high risk: the arriving line is usually later than "
        "the time you have.",
        "elevated": "The transfer at {at} carries some risk: about 1 arrival in 10 is late "
        "enough to miss it.",
        "low": "The transfer at {at} is comfortable.",
        "weekday": "weekdays",
        "bound": {"NB": "northbound", "SB": "southbound", "EB": "eastbound", "WB": "westbound"},
        "saturday": "Saturdays",
        "sunday": "Sundays",
        "shown": "(The user was shown these route cards.)",
        "board": "board at {stop}",
        "change": "change at {stop} to the {line}",
        "alight": "get off at {stop}",
        "colon": ": ",
        "comma": ", ",
    },
}


def _number(value: float) -> str:
    """6.0 -> "6", 6.8 -> "6.8": no trailing ".0" on a card."""
    return f"{value:g}"


_BOUND = re.compile(r"^(NB|SB|EB|WB)\s+(.*)$")


def stop_name(raw: str, lang: str) -> str:
    """A bus stop as people say it [2026-12-02]: Google passes TransLink's stop names
    through, e.g. "WB W Hastings St @ Richards St" -> "W Hastings St & Richards St
    (westbound)". Station names are left as they are."""
    match = _BOUND.match(raw)
    name, bound = (match.group(2), match.group(1)) if match else (raw, None)
    name = name.replace(" @ ", " & ")
    return f"{name} ({_WORDS[lang]['bound'][bound]})" if bound else name


def _line(leg: Leg) -> str:
    return leg.line or leg.line_name or leg.mode.title()


def _window(window: str, words: dict) -> str:
    """ "weekday 08:00-09:00" -> "工作日 08:00-09:00" / "weekdays 08:00-09:00"."""
    day, _, hours = window.partition(" ")
    return f"{words.get(day, day)} {hours}".strip()


def _tags(route: Route, comparison: dict | None, words: dict) -> list[str]:
    if not comparison:
        return []
    tags = []
    if comparison.get("shortest") == route.number:
        by = comparison.get("shortest_by_min")
        tags.append(words["shortest_by"].format(m=by) if by else words["shortest"])
    if comparison.get("arrives_first") == route.number:
        tags.append(words["arrives_first"])
    if comparison.get("fewest_transfers") == route.number:
        tags.append(words["fewest_transfers"])
    if comparison.get("most_transfer_slack") == route.number:
        tags.append(words["most_transfer_slack"])
    return tags


def _evidence(route: Route, lang: str) -> list[str]:
    """Statements from the delay snapshot. Legs without data say nothing (the user's
    rule: what we have no data for is not mentioned)."""
    words = _WORDS[lang]
    lines = []
    for leg in route.legs:
        d = leg.delay
        if d.status != "ok" or d.window is None:
            continue
        lines.append(
            words["delay"].format(
                line=_line(leg),
                window=_window(d.window, words),
                typ=_number(d.typical_delay_min),
                p90=_number(d.one_in_ten_trips_late_by_min),
                pct=round(d.share_of_observations_5min_late * 100),
            )
        )
    for risk in route.transfer_risks:
        if risk.risk in ("high", "elevated", "low"):
            lines.append(words[risk.risk].format(at=stop_name(risk.at, lang)))
    return lines


def _card(route: Route, result: TripResult, lang: str) -> dict:
    words = _WORDS[lang]
    if route.transfers:
        s = "" if route.transfers == 1 else "s"
        transfers = words["transfers"].format(k=route.transfers, s=s)
    else:
        transfers = words["direct"]
    # The span is first boarding to last alighting; the duration is door to door,
    # walks included: labelled so, since 14:04-14:37 next to "38 min" read as an
    # error (browser check 2026-12-02).
    summary = [words["span"].format(dep=route.departure_local, arr=route.arrival_local)]
    if route.duration_min is not None:
        summary.append(words["minutes"].format(m=route.duration_min))
    summary.append(transfers)
    legs = []
    for leg in route.legs:
        towards = words["towards"].format(h=leg.headsign) if leg.headsign else None
        legs.append(
            {
                "mode": leg.mode,
                "line": _line(leg),
                "towards": towards,
                "board": {"stop": stop_name(leg.board.stop, lang), "time": leg.board.time_local},
                "alight": {
                    "stop": stop_name(leg.alight.stop, lang),
                    "time": leg.alight.time_local,
                },
            }
        )
    connections = [
        words["transfer"].format(at=stop_name(r.at, lang), m=_number(r.slack_min))
        for r in route.transfer_risks
        if r.slack_min is not None
    ]
    evidence = _evidence(route, lang)
    return {
        "number": route.number,
        "title": words["route"].format(n=route.number),
        "tags": _tags(route, result.comparison, words),
        "summary": " · ".join(summary),
        "legs": legs,
        "transfers": connections,
        "evidence": (
            {"source": ATTRIBUTION[lang].format(as_of=result.data_as_of), "lines": evidence}
            if evidence
            else None
        ),
    }


def cards(result: TripResult, lang: str) -> dict | None:
    """The chat's route cards, in the reply language. None without routes."""
    if result.status != "ok" or not result.routes:
        return None
    return {
        "routes": [_card(r, result, lang) for r in result.routes],
        "history": history_text(result, lang),
    }


def _stations(route: Route, lang: str) -> str:
    words = _WORDS[lang]
    first, *rest = route.legs
    parts = [_line(first), words["board"].format(stop=stop_name(first.board.stop, lang))]
    parts += [
        words["change"].format(stop=stop_name(leg.board.stop, lang), line=_line(leg))
        for leg in rest
    ]
    parts.append(words["alight"].format(stop=stop_name(route.legs[-1].alight.stop, lang)))
    return words["comma"].join(parts)


def history_text(result: TripResult, lang: str) -> str:
    """This answer's routes as text for the next request's history: numbers, lines
    and stations, no times or figures, so a follow-up has the facts it needs
    and no number the model could misquote from its own history."""
    words = _WORDS[lang]
    lines = [words["shown"]]
    for route in result.routes:
        title = words["route"].format(n=route.number)
        lines.append(f"{title}{words['colon']}{_stations(route, lang)}")
    return "\n".join(lines)


def model_view(result: TripResult, lang: str = "en") -> dict:
    """What the model reads instead of the full result: enough to recommend and to
    answer "which one", no time, duration, delay or slack figure to restate. Stop
    names as the cards show them, so the model and the cards name places alike."""
    routes = [
        {
            "number": r.number,
            "lines": [_line(leg) for leg in r.legs],
            "board_at": stop_name(r.legs[0].board.stop, lang),
            "transfer_at": [stop_name(leg.board.stop, lang) for leg in r.legs[1:]],
            "alight_at": stop_name(r.legs[-1].alight.stop, lang),
            # [2026-12-11] Unknown labels are left out, as on the cards: given
            # "risk": "unknown", the model said "transfer risk is listed as unknown"
            # (browser), against the rule that what has no data is not mentioned.
            "transfer_risks": [
                {"at": stop_name(t.at, lang), "risk": t.risk}
                for t in r.transfer_risks
                if t.risk != "unknown"
            ],
        }
        for r in result.routes
    ]
    comparison = None
    if result.comparison:
        comparison = {k: v for k, v in result.comparison.items() if k != "shortest_by_min"}
    view = {"status": result.status, "routes": routes, "comparison": comparison}
    if result.status == "ok":
        view["shown_to_user"] = "route cards with all times, durations, delays and risks"
    return view
