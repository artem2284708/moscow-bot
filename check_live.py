"""Read-only smoke check against the real public website; no bot token needed."""
import sys

from bs4 import BeautifulSoup

from moscowsim import (
    START_URL,
    SourceUnavailableError,
    fetch_leaderboard_page,
    get_cached_or_fetch,
    get_homepage_results,
    get_max_pages,
    leaderboard_rows,
    parse_racetime_row,
)
from site_parser import bonus_message, parse_bonus_locations, with_page


def main():
    try:
        return check_site()
    except SourceUnavailableError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


def check_site():
    response = get_cached_or_fetch(START_URL, ttl=0)
    if response is None:
        print("ERROR: homepage unavailable", file=sys.stderr)
        return 1
    soup = BeautifulSoup(response.text, "html.parser")
    links, names = get_homepage_results(soup)
    if not links or not names:
        print("ERROR: current leaderboard links not found", file=sys.stderr)
        return 1
    print(f"Locations: {len(names)}")
    print(bonus_message(response.text, result_links=(links, names)))
    if parse_bonus_locations(soup, (links, names)) is None:
        print("ERROR: bonus block not recognized", file=sys.stderr)
        return 1
    for name, link in zip(["Общие результаты", *names], links):
        page = fetch_leaderboard_page(link)
        rows = leaderboard_rows(page)
        parsed = sum(parse_racetime_row(row) is not None for row in rows)
        unbadged_rows = sum(row.select_one("span.badge") is None for row in rows)
        if unbadged_rows and not parsed:
            print(f"ERROR: {name}: no valid parsed laps from {unbadged_rows} unbadged rows", file=sys.stderr)
            return 1
        print(f"{name}: {parsed} valid laps, {get_max_pages(page)} page(s)")
        if get_max_pages(page) > 1:
            page2 = fetch_leaderboard_page(with_page(link, 2))
            first_ids = {row["data-id"] for row in rows}
            second_ids = {row["data-id"] for row in leaderboard_rows(page2)}
            if first_ids and first_ids == second_ids:
                print("ERROR: page 2 repeats page 1", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
