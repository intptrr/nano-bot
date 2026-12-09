"""Adult tennis registration at Amy Yee, Tennis Center Sand Point and Robinswood.

Seattle Parks lists Amy Yee's registration dates on its tennis page, and
ActiveNet has opened online registration at noon on each of them. Sand Point's
Adults page is read from its site's WordPress REST API, which returns just the
page content as JSON: one table per session with dates and times by membership
type but no year, so each date is placed in the year nearest to today.
Robinswood Tennis Center's Adult Tennis sessions come from Bellevue's CivicRec
catalog: its page embeds a checkout key bound to the session cookie, which the
catalog's JSON endpoints need. Each session's registration line shows when
Bellevue residents can register, without a year; sessions opening at the same
time are grouped under their season names. None of these schedules has a
documented format, so the markup may change without notice; a page that loads
without the expected schedule raises UnrecognizedPageError.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from bs4 import BeautifulSoup, Tag

from ._retry import retry_async

PACIFIC = ZoneInfo("America/Los_Angeles")

UNREACHABLE = "unreachable"
UNRECOGNIZED = "unrecognized"

logger = logging.getLogger(__name__)

_AMY_YEE_OPENS_AT = time(12, 0)
_SAND_POINT_MEMBERSHIP = "Standard Annual"
_SAND_POINT_PROGRAMS = {
    "Adult Workouts & Ball Machine Clinics": "workouts & ball machine",
    "Adult Tennis Clinics": "tennis clinics",
}
_NOT_SCHEDULED = frozenset({"", "n/a", "tbd"})

_ROBINSWOOD_CATALOG_URL = "https://wa-bellevue.civicrec.com/WA/bellevue-wa/catalog"
_ROBINSWOOD_SESSIONS_URL = (
    _ROBINSWOOD_CATALOG_URL + "/getActivitySessions/{key}/19898/239318"
)
_ROBINSWOOD_LOCATION = "36936"
_ROBINSWOOD_MAX_PAGES = 20

_AMY_YEE_DATE = re.compile(r"([A-Z][a-z]+ \d{1,2}, \d{4})\s*\((.+)\)")
_SAND_POINT_DATE = re.compile(
    r"([A-Z][a-z]+ \d{1,2})\s*\((\d{1,2}:\d{2}\s*[AP]M)\)", re.IGNORECASE
)
_ROBINSWOOD_OPENS_ON = re.compile(
    r"Registration: Opens on ([A-Z][a-z]{2} \d{1,2}) - (\d{1,2}:\d{2} [AP]M)"
)
_ROBINSWOOD_WINDOW = re.compile(
    r"Registration: ([A-Z][a-z]{2} \d{1,2}) (Noon|\d{1,2}(?::\d{2})?[ap])-"
)
_ROBINSWOOD_SEASON = re.compile(r" - (.+?) \(\d+\)$")

_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"
    ),
}

_JSON_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}


class _TransientHTTPError(Exception):
    """Raised internally to trigger a retry on a transient HTTP status."""


class UnrecognizedPageError(Exception):
    """Raised when a page loads without the expected registration schedule."""


_RETRY_EXCEPTIONS: tuple[type[BaseException], ...] = (
    aiohttp.ClientConnectionError,
    aiohttp.ServerDisconnectedError,
    asyncio.TimeoutError,
    _TransientHTTPError,
)


@dataclass(slots=True, frozen=True)
class Opening:
    center: str
    term: str
    opens_at: datetime
    url: str


Reader = Callable[[date], Awaitable[list[tuple[str, datetime]]]]


@dataclass(slots=True, frozen=True)
class Center:
    name: str
    page_url: str
    read: Reader


@dataclass(slots=True, frozen=True)
class CenterStatus:
    center: Center
    openings: tuple[Opening, ...] = ()
    problem: str | None = None


async def _request_text(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    description: str,
    **kwargs: Any,
) -> str:
    async def _request() -> str:
        async with session.request(method, url, **kwargs) as resp:
            if resp.status in _RETRY_STATUSES:
                raise _TransientHTTPError(f"HTTP {resp.status} from {description}")
            resp.raise_for_status()
            return await resp.text()

    return await retry_async(
        _request,
        logger=logger,
        description=description,
        retry_exceptions=_RETRY_EXCEPTIONS,
    )


async def _fetch_text(url: str, description: str) -> str:
    async with aiohttp.ClientSession(
        timeout=_HTTP_TIMEOUT, headers=_HEADERS
    ) as session:
        return await _request_text(session, "GET", url, description)


def _load_html(page: str) -> BeautifulSoup:
    return BeautifulSoup(page, "html.parser")


def _load_wordpress_page(body: str) -> BeautifulSoup:
    try:
        content = json.loads(body)[0]["content"]["rendered"]
    except (ValueError, LookupError, TypeError) as exc:
        raise UnrecognizedPageError(
            "No page content in the WordPress response"
        ) from exc
    return BeautifulSoup(content, "html.parser")


def _parse_datetime(text: str, layout: str) -> datetime:
    try:
        return datetime.strptime(text, layout)
    except ValueError as exc:
        raise UnrecognizedPageError(f"Unreadable date {text!r}") from exc


def _nearest_date(month_day: str, today: date, layout: str = "%B %d") -> date:
    days = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            days.append(datetime.strptime(f"{month_day} {year}", f"{layout} %Y").date())
        except ValueError:
            continue
    if not days:
        raise UnrecognizedPageError(f"Unreadable date {month_day!r}")
    return min(days, key=lambda day: abs(day - today))


def _schedule_heading(soup: BeautifulSoup, text: str) -> Tag:
    heading = soup.find(
        lambda tag: tag.name in ("h2", "h3", "h4") and text in tag.get_text()
    )
    if heading is None:
        raise UnrecognizedPageError(f"No {text!r} heading")
    return heading


def _parse_amy_yee(soup: BeautifulSoup, today: date) -> list[tuple[str, datetime]]:
    heading = _schedule_heading(soup, "Upcoming Registration Dates")
    dates = heading.find_next("ul")
    lines = (
        [item.get_text(" ", strip=True) for item in dates.find_all("li")]
        if dates
        else []
    )
    if not lines:
        raise UnrecognizedPageError("No dates under the registration heading")
    openings = []
    for line in lines:
        match = _AMY_YEE_DATE.fullmatch(line)
        if not match:
            raise UnrecognizedPageError(f"Unreadable registration date {line!r}")
        day = _parse_datetime(match.group(1), "%B %d, %Y").date()
        openings.append(
            (match.group(2).strip(), datetime.combine(day, _AMY_YEE_OPENS_AT, PACIFIC))
        )
    return openings


def _sand_point_opening(cell: str, today: date) -> datetime:
    match = _SAND_POINT_DATE.fullmatch(cell)
    if not match:
        raise UnrecognizedPageError(f"Unreadable registration time {cell!r}")
    month_day, clock = match.groups()
    opens = _parse_datetime(clock.upper().replace(" ", ""), "%I:%M%p").time()
    return datetime.combine(_nearest_date(month_day, today), opens, PACIFIC)


def _column(header: list[str], program: str, title: str) -> int:
    for index, cell in enumerate(header):
        if program.lower() in cell.lower():
            return index
    raise UnrecognizedPageError(f"No {program!r} column in {title!r}")


def _parse_sand_point(soup: BeautifulSoup, today: date) -> list[tuple[str, datetime]]:
    heading = _schedule_heading(soup, "Registration Schedule")
    title = heading.get_text(" ", strip=True)
    session = title.replace("Registration Schedule", "").strip()
    table = heading.find_next("table")
    rows = [
        [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
        for row in (table.find_all("tr") if table else [])
    ]
    if not rows:
        raise UnrecognizedPageError(f"No table under {title!r}")
    header, *body = rows
    membership = _SAND_POINT_MEMBERSHIP.lower()
    row = next(
        (cells for cells in body if cells and cells[0].lower() == membership), None
    )
    if row is None:
        raise UnrecognizedPageError(f"No {_SAND_POINT_MEMBERSHIP!r} row in {title!r}")
    programs: dict[datetime, list[str]] = {}
    for program, label in _SAND_POINT_PROGRAMS.items():
        column = _column(header, program, title)
        cell = row[column] if column < len(row) else ""
        if cell.lower() in _NOT_SCHEDULED:
            continue
        programs.setdefault(_sand_point_opening(cell, today), []).append(label)
    return [
        (" \u00b7 ".join(filter(None, [session, ", ".join(labels)])), opens_at)
        for opens_at, labels in programs.items()
    ]


def _robinswood_clock(text: str) -> time:
    if text.lower() == "noon":
        return time(12, 0)
    clock = text.upper().replace(" ", "")
    if not clock.endswith("M"):
        clock += "M"
    return _parse_datetime(clock, "%I:%M%p" if ":" in clock else "%I%p").time()


def _robinswood_opening(line: str, today: date) -> datetime:
    match = _ROBINSWOOD_OPENS_ON.match(line) or _ROBINSWOOD_WINDOW.match(line)
    if not match:
        raise UnrecognizedPageError(f"Unreadable registration line {line!r}")
    month_day, clock = match.groups()
    return datetime.combine(
        _nearest_date(month_day, today, "%b %d"), _robinswood_clock(clock), PACIFIC
    )


def _robinswood_season(name: str) -> str:
    match = _ROBINSWOOD_SEASON.search(name)
    if not match:
        raise UnrecognizedPageError(f"No season in session {name!r}")
    return match.group(1)


def _parse_robinswood(
    sessions: list[dict[str, Any]], today: date
) -> list[tuple[str, datetime]]:
    if not sessions:
        raise UnrecognizedPageError("No Adult Tennis sessions listed")
    seasons: dict[datetime, set[str]] = {}
    for session in sessions:
        try:
            name, line = session["text"], session["basicInfo"][0]
        except (LookupError, TypeError) as exc:
            raise UnrecognizedPageError("A session has no registration line") from exc
        opens_at = _robinswood_opening(line, today)
        seasons.setdefault(opens_at, set()).add(_robinswood_season(name))
    return [(", ".join(sorted(names)), opens_at) for opens_at, names in seasons.items()]


def _checkout_key(page: str) -> str:
    holder = BeautifulSoup(page, "html.parser").find(attrs={"data-page-data": True})
    try:
        return json.loads(holder["data-page-data"])["checkoutData"]["key"]
    except (ValueError, LookupError, TypeError) as exc:
        raise UnrecognizedPageError("No checkout key on the catalog page") from exc


def _session_page(body: str) -> tuple[list[dict[str, Any]], int]:
    try:
        payload = json.loads(body)
        return payload["items"], int(payload["itemCount"])
    except (ValueError, LookupError, TypeError) as exc:
        raise UnrecognizedPageError("Unreadable Adult Tennis sessions") from exc


async def _read_robinswood(today: date) -> list[tuple[str, datetime]]:
    async with aiohttp.ClientSession(
        timeout=_HTTP_TIMEOUT, headers=_HEADERS
    ) as session:
        catalog = await _request_text(
            session, "GET", _ROBINSWOOD_CATALOG_URL, "Robinswood catalog page"
        )
        url = _ROBINSWOOD_SESSIONS_URL.format(key=_checkout_key(catalog))
        sessions: list[dict[str, Any]] = []
        for page in range(1, _ROBINSWOOD_MAX_PAGES + 1):
            body = await _request_text(
                session,
                "POST",
                url,
                "Robinswood sessions",
                data=[("location[]", _ROBINSWOOD_LOCATION), ("page", str(page))],
                headers=_JSON_HEADERS,
            )
            items, total = _session_page(body)
            sessions.extend(items)
            if not items or len(sessions) >= total:
                return _parse_robinswood(sessions, today)
    raise UnrecognizedPageError("Too many pages of Adult Tennis sessions")


def _page_reader(
    description: str,
    source_url: str,
    load: Callable[[str], BeautifulSoup],
    parse: Callable[[BeautifulSoup, date], list[tuple[str, datetime]]],
) -> Reader:
    async def read(today: date) -> list[tuple[str, datetime]]:
        return parse(load(await _fetch_text(source_url, description)), today)

    return read


AMY_YEE = Center(
    name="Amy Yee Tennis Center",
    page_url="https://www.seattle.gov/parks/sports/tennis#adult",
    read=_page_reader(
        "Amy Yee Tennis Center page",
        "https://www.seattle.gov/parks/sports/tennis",
        _load_html,
        _parse_amy_yee,
    ),
)

SAND_POINT = Center(
    name="Tennis Center Sand Point",
    page_url="https://tenniscentersandpoint.com/classes-programs/adults/",
    read=_page_reader(
        "Tennis Center Sand Point page",
        "https://tenniscentersandpoint.com/wp-json/wp/v2/pages"
        "?slug=adults&_fields=content",
        _load_wordpress_page,
        _parse_sand_point,
    ),
)

ROBINSWOOD = Center(
    name="Robinswood Tennis Center",
    page_url=_ROBINSWOOD_CATALOG_URL
    + "?filter=c2VhcmNoPSZsb2NhdGlvbiU1QjM2OTM2JTVEPTE=",
    read=_read_robinswood,
)

CENTERS = (AMY_YEE, SAND_POINT, ROBINSWOOD)


async def center_status(center: Center, today: date) -> CenterStatus:
    try:
        found = await center.read(today)
    except UnrecognizedPageError:
        logger.exception("%s page not recognized", center.name)
        return CenterStatus(center, problem=UNRECOGNIZED)
    except Exception:
        logger.exception("%s check failed", center.name)
        return CenterStatus(center, problem=UNREACHABLE)
    openings = sorted(
        (
            Opening(center.name, term, opens_at, center.page_url)
            for term, opens_at in found
        ),
        key=lambda opening: opening.opens_at,
    )
    return CenterStatus(center, tuple(openings))


async def check_centers(today: date) -> list[CenterStatus]:
    return list(
        await asyncio.gather(*(center_status(center, today) for center in CENTERS))
    )
