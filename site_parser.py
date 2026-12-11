"""Pure parsers for the public MoscowSim homepage."""
import re
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Comment

BASE_URL = "https://moscowsim.ru/"
RESULTS_HOST = "www.moscowsim.ru"
MOSCOW = ZoneInfo("Europe/Moscow")


def normalize(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def with_query_value(url, key, value):
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key]
    return urlunsplit(parts._replace(query=urlencode(params + [(key, str(value))]), fragment=""))


def with_page(url, page):
    """Replace (not append) the page parameter, preserving the other filters."""
    return with_query_value(url, "page", page)


def parse_result_links(soup):
    """Return overall result link followed by individual locations for the same stage."""
    overall = None
    candidates = []
    for anchor in soup.select("a[href]"):
        url = urljoin(BASE_URL, anchor["href"])
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in {"moscowsim.ru", RESULTS_HOST}:
            continue
        if not re.fullmatch(r"/clubs/\d+/time-attack/?", parts.path):
            continue
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        name = anchor.get_text(" ", strip=True).strip(" →›")
        if not name or not re.search(r"\w", name):
            continue
        # The homepage can publish HTTP and relative links. The results app uses HTTPS on www.
        result_url = with_page(parts._replace(scheme="https", netloc=RESULTS_HOST).geturl(), 1)
        if params.get("club"):
            candidates.append((name, result_url, parts.path, params.get("id")))
        elif normalize(name) == "общие результаты":
            overall = (name, result_url, parts.path, params.get("id"))
        elif not overall and ("результат" in normalize(name) or "общий" in normalize(name)):
            overall = (name, result_url, parts.path, params.get("id"))

    if not overall:
        return [], []
    links, names = [overall[1]], []
    seen = set()
    for name, url, path, stage in candidates:
        key = normalize(name)
        if (path, stage) != overall[2:] or key in seen:
            continue
        seen.add(key)
        links.append(url)
        names.append(name)
    return links, names


VENUE_NAME_ALIASES = {
    "музей заповедник коломенское": "гмз коломенское",
    "сквер гольяново": "гольяново",
    "мичуриский олимпийская деревня": "мичуринский",
    "мичуринский олимпийская деревня": "мичуринский",
    "соколово мещерская юровская": "соколово мещерская",
}


def venue_key(name):
    key = re.sub(r"\W+", " ", normalize(name)).strip()
    return VENUE_NAME_ALIASES.get(key, key)


def resolve_venue_links(links, names, leaderboard):
    """Use the results selector when homepage club IDs disagree with it."""
    selector = leaderboard.select_one("select#id_club")
    if selector is None:
        return links

    club_ids = {}
    for option in selector.select("option[value]"):
        club = re.fullmatch(r"club:(\d+)", option["value"])
        if club:
            club_ids[venue_key(option.get_text(" ", strip=True))] = club[1]
    if not club_ids:
        return links

    missing = [name for name in names if venue_key(name) not in club_ids]
    if missing:
        raise ValueError(f"В таблице результатов не найдены площадки: {', '.join(missing)}")
    return [links[0], *(
        with_query_value(link, "club", club_ids[venue_key(name)])
        for name, link in zip(names, links[1:])
    )]


MONTHS = dict(zip(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(),
    range(1, 13),
))


def competition_days(soup):
    """Read the published Russian date ranges. Return None if the format is unknown."""
    text = normalize(soup.get_text(" ", strip=True))
    match = re.search(
        r"дни работы\s*:\s*([\d\s,–—-]+)\s+(" + "|".join(MONTHS) + r")\s+(\d{4})",
        text,
    )
    if not match:
        return None
    ranges, month, year = match.groups()
    days = set()
    try:
        for item in ranges.strip().split(","):
            endpoints = re.split(r"\s*[-–—]\s*", item.strip())
            first, last = int(endpoints[0]), int(endpoints[-1])
            if len(endpoints) > 2 or first > last:
                return None
            days.update(date(int(year), MONTHS[month], day) for day in range(first, last + 1))
    except ValueError:
        return None
    return days or None


def parse_bonus_locations(soup, result_links=None):
    """Extract venue names ONLY from the bonus block, matching current result cards.

    The Tilda block may use plain text, links or nested spans/strong tags.
    None means the block cannot be parsed, not that there are no bonus venues.
    """
    nodes = [
        str(node).strip()
        for node in soup.find_all(string=True)
        if not isinstance(node, Comment)
        and node.parent.name not in {"script", "style", "noscript", "template"} and str(node).strip()
    ]
    flattened = normalize(" ".join(nodes))
    heading = re.search(r"\bбонусные\s+площадки\b", flattened)
    if not heading:
        return None
    remainder = flattened[heading.end():]
    boundary = re.search(
        r"\b(?:на\s+указанных|статус\s+бонусной|победители\s+и|призеры\s+забирают|общие\s+результаты)\b",
        remainder,
    )
    if not boundary:
        return None
    block = remainder[:boundary.start()]
    if re.search(r"\b(?:нет|отсутствуют|не\s+предусмотрены)\b", block):
        return []
    links, names = parse_result_links(soup) if result_links is None else result_links
    found = []
    unmatched = block
    for name, link in zip(names, links[1:]):
        pattern = r"(?<!\w)" + re.escape(normalize(name)) + r"(?!\w)"
        match = re.search(pattern, block)
        if match:
            found.append((match.start(), name, link))
            unmatched = re.sub(pattern, "", unmatched)
    if re.search(r"[а-яa-z0-9]", unmatched):
        # Do not silently drop a newly published venue we cannot identify.
        return None
    return [(name, link) for _, name, link in sorted(found)] or None


def bonus_schedule(html, now=None, *, result_links=None):
    """Return the Moscow date, the published calendar and applicable bonus venues."""
    today = (now or datetime.now(MOSCOW)).astimezone(MOSCOW).date()
    soup = BeautifulSoup(html, "html.parser")
    days = competition_days(soup)
    venues = [] if days is not None and today not in days else parse_bonus_locations(soup, result_links)
    return today, days, venues


def bonus_message(html, now=None, *, describe_routes=None, result_links=None):
    """Format the live homepage information for the competition's Moscow date."""
    today, days, bonuses = bonus_schedule(html, now, result_links=result_links)
    header = f"🎁 Бонусные площадки — {today:%d.%m.%Y} (МСК)"
    source = f"\n\nИсточник: {BASE_URL}"
    if days is not None and today not in days:
        next_day = min((day for day in days if day > today), default=None)
        upcoming = f"\nБлижайший день соревнований: {next_day:%d.%m.%Y}." if next_day else ""
        return header + "\nСегодня соревнования не проводятся по опубликованному графику." + upcoming + source
    if bonuses is None:
        return header + "\nНе удалось распознать бонусные площадки на сайте. Проверьте источник." + source
    if not bonuses:
        return header + "\nНа сайте указано, что бонусных площадок нет." + source
    if days is None:
        header += "\n⚠️ Не удалось подтвердить расписание на сегодня. Ниже текущий список сайта."
    route_labels, route_note = describe_routes([name for name, _ in bonuses]) if describe_routes else ({}, "")
    lines = [header, ""]
    for number, (name, link) in enumerate(bonuses, 1):
        details = f" — {route_labels[name]}" if name in route_labels else ""
        lines.append(f"{number}. {name}{details}")
        if link:
            lines.append(link)
    if route_note:
        lines.append(f"\n{route_note}")
    lines.append("\nСписок опубликован на сайте; статус площадок может измениться.")
    return "\n".join(lines) + source
