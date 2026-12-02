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
  labels and the comparison winners, and no figure it could misquote;
- history_text(): what the next request carries of this answer, so "where do I
  change on route 2" can be answered; stations and lines only, no figures.
"""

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
        "minutes": "{m} 分钟",
        "towards": "往 {h}",
        "fastest": "最快",
        "fastest_by": "最快，早到 {m} 分钟",
        "fewest_transfers": "换乘最少",
        "most_transfer_slack": "换乘最从容",
        "transfer": "在 {at} 换乘，留有 {m} 分钟",
        "delay": "{line} 在{window} 通常晚约 {typ} 分钟；每 10 班有 1 班晚 {p90} 分钟或更多；"
        "{pct}% 的观测晚 5 分钟以上。",
        "high": "{at} 换乘风险高：前一段车通常晚到的时间就超过了换乘余量。",
        "elevated": "{at} 换乘有一定风险：前一段车约每 10 班有 1 班晚到会赶不上。",
        "low": "{at} 换乘比较从容。",
        "weekday": "工作日",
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
        "minutes": "{m} min",
        "towards": "towards {h}",
        "fastest": "Fastest",
        "fastest_by": "Fastest, {m} min sooner",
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
    if comparison.get("fastest") == route.number:
        by = comparison.get("fastest_by_min")
        tags.append(words["fastest_by"].format(m=by) if by else words["fastest"])
    if comparison.get("fewest_transfers") == route.number:
        tags.append(words["fewest_transfers"])
    if comparison.get("most_transfer_slack") == route.number:
        tags.append(words["most_transfer_slack"])
    return tags


def _evidence(route: Route, words: dict) -> list[str]:
    """Statements from the delay snapshot. Legs without data say nothing (the user's
    rule: what we have no data for is not mentioned)."""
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
            lines.append(words[risk.risk].format(at=risk.at))
    return lines


def _card(route: Route, result: TripResult, lang: str) -> dict:
    words = _WORDS[lang]
    if route.transfers:
        s = "" if route.transfers == 1 else "s"
        transfers = words["transfers"].format(k=route.transfers, s=s)
    else:
        transfers = words["direct"]
    summary = [f"{route.departure_local}–{route.arrival_local}"]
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
                "board": {"stop": leg.board.stop, "time": leg.board.time_local},
                "alight": {"stop": leg.alight.stop, "time": leg.alight.time_local},
            }
        )
    connections = [
        words["transfer"].format(at=r.at, m=_number(r.slack_min))
        for r in route.transfer_risks
        if r.slack_min is not None
    ]
    evidence = _evidence(route, words)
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


def _stations(route: Route, words: dict) -> str:
    first, *rest = route.legs
    parts = [_line(first), words["board"].format(stop=first.board.stop)]
    parts += [words["change"].format(stop=leg.board.stop, line=_line(leg)) for leg in rest]
    parts.append(words["alight"].format(stop=route.legs[-1].alight.stop))
    return words["comma"].join(parts)


def history_text(result: TripResult, lang: str) -> str:
    """This answer's routes as text for the next request's history: numbers, lines
    and stations, no times or figures, so a follow-up has the facts it needs
    and no number the model could misquote from its own history."""
    words = _WORDS[lang]
    lines = [words["shown"]]
    for route in result.routes:
        title = words["route"].format(n=route.number)
        lines.append(f"{title}{words['colon']}{_stations(route, words)}")
    return "\n".join(lines)


def model_view(result: TripResult) -> dict:
    """What the model reads instead of the full result: enough to recommend and to
    answer "which one", no time, duration, delay or slack figure to restate."""
    routes = [
        {
            "number": r.number,
            "lines": [_line(leg) for leg in r.legs],
            "board_at": r.legs[0].board.stop,
            "transfer_at": [leg.board.stop for leg in r.legs[1:]],
            "alight_at": r.legs[-1].alight.stop,
            "transfer_risks": [{"at": t.at, "risk": t.risk} for t in r.transfer_risks],
        }
        for r in result.routes
    ]
    comparison = None
    if result.comparison:
        comparison = {k: v for k, v in result.comparison.items() if k != "fastest_by_min"}
    view = {"status": result.status, "routes": routes, "comparison": comparison}
    if result.status == "ok":
        view["shown_to_user"] = "route cards with all times, durations, delays and risks"
    return view
