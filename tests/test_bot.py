"""Offline regressions using synthetic markup shaped like the public December pages."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from bs4 import BeautifulSoup

import geocode
import moscowsim as bot
from site_parser import (
    bonus_message, bonus_schedule, competition_days, parse_bonus_locations, parse_result_links, resolve_venue_links,
    with_page,
)

# Reproduces the observed page's headings, links and calendar, not downloaded HTML.
HOME = """<html>
<div>Дни работы: 11-13, 18-20, 25-27 декабря 2026</div>
<div>БОНУСНЫЕ <strong>ПЛОЩАДКИ</strong></div>
<div><a href="#map">ГРЕКОВА</a></div>
<div><a href="#map">Ореховый бульвар</a></div>
<p>На указанных ярмарочных комплексах у вас есть возможность совершить дополнительную попытку.</p>
<p>Победители и призеры забирают</p>
<a href="https://www.moscowsim.ru/clubs/106/time-attack?club=11&id=54&page=1&q=">Грекова</a>
<a href="http://www.moscowsim.ru/clubs/106/time-attack?id=54">Общие результаты</a>
<a href="https://www.moscowsim.ru/clubs/106/time-attack?club=6&id=54&page=1&q=">Ореховый бульвар</a>
<a href="/clubs/106/time-attack?club=10&id=54&page=1">Авиационная</a>
<a href="/clubs/106/time-attack?club=11&id=54&page=1">Грекова</a>
<a href="/clubs/106/time-attack?club=99&id=53&page=1">Архивная</a>
</html>"""


def response(html):
    return SimpleNamespace(text=html)


def row(id_, name, lap, s1="40.1", badge=""):
    return (
        f'<tr data-id="{id_}"><td class="nowrap first">{name}{badge}</td>'
        f'<td class="text-end racetime">{s1}</td>'
        '<td class="racetime text-end">25.0</td>'
        '<td class="racetime text-end">13.0</td>'
        f'<td class="racetime text-end">{lap}</td></tr>'
    )


def leaderboard(*rows, page_count=1):
    options = "".join(f'<option value="{i}">{i}</option>' for i in range(1, page_count + 1))
    return '<select id="id_results_paginator">' + options + '</select><table><tr><th>Пилот</th><th>Лучший круг</th></tr>' + "".join(rows) + "</table>"


def venue_selector(options):
    entries = "".join(f'<option value="club:{club}">{name}</option>' for club, name in options)
    return BeautifulSoup('<select id="id_club"><option value="tier:1">ПРО</option>' + entries + '</select>', "html.parser")


class SiteParserTest(unittest.TestCase):
    def test_pagination_preserves_filters(self):
        url = with_page("https://www.moscowsim.ru/clubs/106/time-attack?club=11&id=54&page=1&q=&page=1", 2)
        self.assertEqual(parse_qs(urlsplit(url).query, keep_blank_values=True),
                         {"club": ["11"], "id": ["54"], "page": ["2"], "q": [""]})

    def test_current_links_not_dependent_on_order_or_css(self):
        links, names = parse_result_links(BeautifulSoup(HOME, "html.parser"))
        self.assertEqual(names, ["Грекова", "Ореховый бульвар", "Авиационная"])
        self.assertNotIn("club=", links[0])
        self.assertEqual(len(links), len(names) + 1)
        for link in links:
            self.assertEqual((urlsplit(link).scheme, urlsplit(link).netloc), ("https", "www.moscowsim.ru"))

    def test_only_moscowsim_results_links_are_allowed(self):
        source = HOME.replace("http://www.moscowsim.ru/", "http://www.moscowsim.ru@other.example/")
        self.assertEqual(parse_result_links(BeautifulSoup(source, "html.parser")), ([], []))

    def test_leaderboard_venue_ids_override_stale_homepage_ids(self):
        source = HOME + """
            <a href="/clubs/106/time-attack?id=54&club=12">Соколово-Мещерская/Юровская</a>
            <a href="/clubs/106/time-attack?id=54&club=10">Мичуриский, Олимпийская деревня</a>
        """
        soup = BeautifulSoup(source, "html.parser")
        links, names = parse_result_links(soup)
        board = venue_selector([
            (11, "Грекова"), (20, "Ореховый бульвар"), (25, "Авиационная"),
            (6, "Соколово-Мещерская"), (54, "Мичуринский"),
        ])
        links = resolve_venue_links(links, names, board)
        self.assertEqual([parse_qs(urlsplit(url).query)["club"][0] for url in links[1:]], ["11", "20", "25", "6", "54"])
        self.assertIn("club=20", dict(parse_bonus_locations(soup, (links, names)))["Ореховый бульвар"])

    def test_bonus_block_only(self):
        result = parse_bonus_locations(BeautifulSoup(HOME, "html.parser"))
        self.assertEqual([name for name, _ in result], ["Грекова", "Ореховый бульвар"])
        changed = HOME.replace("ГРЕКОВА</a>", "Авиационная</a>")
        self.assertEqual([name for name, _ in parse_bonus_locations(BeautifulSoup(changed, "html.parser"))],
                         ["Авиационная", "Ореховый бульвар"])

    def test_missing_or_unknown_bonus_is_not_empty(self):
        self.assertIsNone(parse_bonus_locations(BeautifulSoup(HOME.replace("БОНУСНЫЕ", "ОБЫЧНЫЕ"), "html.parser")))
        self.assertIsNone(parse_bonus_locations(BeautifulSoup(HOME.replace("ГРЕКОВА</a>", "Новая площадка</a>"), "html.parser")))

    def test_explicit_no_bonus(self):
        source = HOME.replace('<a href="#map">ГРЕКОВА</a>', 'Нет').replace('<a href="#map">Ореховый бульвар</a>', '')
        self.assertEqual(parse_bonus_locations(BeautifulSoup(source, "html.parser")), [])

    def test_moscow_date_and_off_days(self):
        # 21:30 UTC = next day 00:30 MSK, irrespective of server timezone.
        day = datetime(2026, 12, 11, 21, 30, tzinfo=timezone.utc)
        result = bonus_message(HOME, day)
        self.assertIn("12.12.2026", result)
        self.assertIn("Ореховый бульвар", result)
        off = bonus_message(HOME, datetime(2026, 12, 14, 12, tzinfo=timezone.utc))
        self.assertIn("не проводятся", off)
        self.assertIn("18.12.2026", off)

    def test_calendar_not_hard_coded(self):
        soup = BeautifulSoup(HOME.replace("11-13, 18-20, 25-27 декабря 2026", "1–3, 7 января 2027"), "html.parser")
        self.assertEqual(len(competition_days(soup)), 4)

    def test_unknown_schedule_discloses_uncertainty(self):
        result = bonus_message(HOME.replace("Дни работы:", "График:"), datetime(2026, 12, 12, tzinfo=timezone.utc))
        self.assertIn("Не удалось подтвердить расписание", result)


class LeaderboardTest(unittest.TestCase):
    def test_desktop_ranking_and_mobile_duplicate(self):
        desktop_row = row("1", "<span>Семёнов Артём</span>", "01:18.724", s1="39.470")
        desktop_row = desktop_row.replace('<td class="nowrap first">', '<td class="first racetime text-end">1</td><td class="nowrap first">')
        mobile = '<table><tr data-id="1"><td class="first racetime">1</td><td class="first nowrap">Семёнов Артём</td><td class="racetime">01:18.724</td></tr></table>'
        html = mobile + leaderboard(desktop_row).replace("<table>", '<table class="table-desktop">')
        with patch.object(bot, "get_cached_or_fetch", return_value=response(html)):
            url = "https://www.moscowsim.ru/clubs/106/time-attack?id=54"
            self.assertEqual(bot.find_users_by_last_name("семенов", url)[0]["name"], "Семёнов Артём")
            entries, _, mine = bot.parse_leaderboard(url, "1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(mine["sector_secs"], [39.470, 25.0, 13.0])
        self.assertAlmostEqual(mine["lap_sec"], 78.724)

    def test_missing_sectors_and_lap_parse(self):
        html = row("1", "Иванов", "01:18.724", s1="-")
        result = bot.parse_racetime_row(BeautifulSoup(html, "html.parser").tr)
        self.assertAlmostEqual(result["lap_sec"], 78.724)
        self.assertEqual(result["sector_secs"][0], float("inf"))
        for value in ("nan", "inf", "-1", "0", "1:99", "-"):
            self.assertEqual(bot.time_to_seconds(value), float("inf"))

    def test_ties_and_duplicates(self):
        soup = BeautifulSoup(leaderboard(row("1", "Иванов", "1:20.000"),
                                         row("2", "Петров", "1:20.000"),
                                         row("2", "Петров", "1:20.000")), "html.parser")
        entries, all_entries = [], []
        my_entry = bot.parse_leaderboard_page(soup, "2", entries, all_entries, set())
        self.assertEqual(len(entries), 2)
        self.assertEqual(len(all_entries), 2)
        self.assertEqual(my_entry["lap_sec"], 80)

    def test_search_and_rank_through_page_two(self):
        pages = {
            "1": leaderboard(
                row("1", "Петров", "1:18.000"),
                row("3", "Тестов Иван", "1:17.000", badge='<span class="badge">ПРО</span>'),
                row("4", "Тестов Пётр", "1:16.000", badge='<span class="badge">МАСТЕРС</span>'),
                page_count=2,
            ),
            "2": leaderboard(row("2", "Тестов Артём", "1:19.000"), page_count=2),
        }
        def get(url):
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(len(params["page"]), 1)
            return response(pages[params["page"][0]])
        with patch.object(bot, "get_cached_or_fetch", side_effect=get) as fetch:
            url = "https://www.moscowsim.ru/clubs/106/time-attack?id=54&page=1"
            self.assertEqual([pilot["id"] for pilot in bot.find_users_by_last_name("тестов", url)], ["2"])
            entries, _, me = bot.parse_leaderboard(url, "2")
            self.assertEqual(len(entries), 2)
            self.assertEqual(bot.count_faster_than(entries, me["lap_sec"]), 1)
            self.assertEqual(fetch.call_count, 4)

    def test_failed_page_not_empty_result(self):
        with patch.object(bot, "get_cached_or_fetch", side_effect=[response(leaderboard(page_count=2)), None]):
            with self.assertRaises(bot.SourceUnavailableError):
                bot.find_users_by_last_name("тестов", "https://moscowsim.ru/clubs/106/time-attack?id=54")

    def test_http_error_not_cached_and_timeout_set(self):
        result = Mock()
        result.raise_for_status.side_effect = requests.HTTPError("503")
        with patch.object(bot.session, "get", return_value=result) as get:
            bot.cache.clear()
            self.assertIsNone(bot.get_cached_or_fetch("https://moscowsim.ru/"))
            self.assertEqual(bot.cache, {})
            self.assertEqual(get.call_args.kwargs["timeout"], (5, 20))

    def test_refresh_bypasses_cache(self):
        result = Mock()
        with patch.object(bot.session, "get", return_value=result) as get:
            bot.cache.clear()
            bot.get_cached_or_fetch("https://moscowsim.ru/")
            bot.get_cached_or_fetch("https://moscowsim.ru/")
            bot.get_cached_or_fetch("https://moscowsim.ru/", ttl=0)
            self.assertEqual(get.call_count, 2)
            bot.cache.clear()

    def test_sector_deltas_skip_missing(self):
        mine = {"sector_secs": [float("inf"), 25., 13.]}
        top = {"sector_secs": [40., 24., 12.]}
        result = bot.calculate_sector_stats({"Грекова": {"my_entry": mine, "top_entries": [top] * 3}})
        self.assertIsNone(result["1st"]["S1"])
        self.assertEqual(result["1st"]["S2"], 1)

    def test_reports_split_to_fit_telegram(self):
        data = {"top_times": ["1:18.000", "1:19.000", "1:20.000"], "faster_count": 4}
        recs = {f"Тестовая локация {i}": data for i in range(20)}
        with patch.object(bot, "get_bonus_report", return_value=([], "Сегодня бонусных площадок нет.")):
            chunks = bot.format_stats_message("1:21.000", "Тестов", recs, bot.calculate_stats("1:21.000", recs))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= 3800 for part in chunks))
        self.assertEqual(sum(part.count("Среднее время подиума") for part in chunks), 20)

    def test_player_report_shows_bonus_routes_above_nearest_locations(self):
        routes = {"Грекова": geocode.RouteInfo(16.8, 24), "Ореховый бульвар": geocode.RouteInfo(22.1, 30)}
        active_day = datetime(2026, 12, 12, tzinfo=timezone.utc)
        with (
            patch.object(bot, "get_cached_or_fetch", return_value=response(HOME)) as fetch,
            patch.object(bot, "bonus_schedule", side_effect=lambda html: bonus_schedule(html, active_day)),
            patch.object(bot, "fetch_track_routes", return_value=routes),
            patch.object(bot, "nearest_tracks", return_value=list(routes.items())),
        ):
            message = bot.format_stats_message(
                "1:21.000", "Тестов", {"Грекова": {}}, {}, user_geo={"lat": 55.7558, "lon": 37.6176},
            )[0]
            fetch.assert_called_once_with(bot.START_URL, ttl=0)

        bonus_block, nearest_block = message.split("БЛИЖАЙШИЕ ЛОКАЦИИ", 1)
        self.assertIn("БОНУСНЫЕ ПЛОЩАДКИ СЕГОДНЯ", bonus_block)
        self.assertIn("Грекова", bonus_block)
        self.assertIn("🚗 24 мин", bonus_block)
        self.assertIn("Ореховый бульвар", bonus_block)
        self.assertIn("🚗 30 мин", bonus_block)
        self.assertIn("Грекова", nearest_block)

    def test_player_report_keeps_venues_without_a_full_podium(self):
        recommendations = {
            "Соколово-Мещерская/Юровская": {"top_times": [], "faster_count": 0},
            "Мичуриский, Олимпийская деревня": {"top_times": ["1:20.000", "1:21.000"], "faster_count": 2},
        }
        with patch.object(bot, "get_bonus_report", return_value=([], "Сегодня бонусных площадок нет.")):
            report = "\n".join(bot.format_stats_message("1:22.000", "Тестов", recommendations, {}))
        self.assertIn("Соколово-Мещерская/Юровская", report)
        self.assertIn("Пока нет результатов в зачёте без плашек", report)
        self.assertIn("Мичуриский, Олимпийская деревня", report)
        self.assertIn("`1:20.000`, `1:21.000`", report)
        self.assertNotIn("Среднее время подиума", report)


class GeoTest(unittest.TestCase):
    def test_route_cache_key_includes_venues(self):
        geocode._route_cache.clear()
        p = geocode.GeoPoint(55., 37.)
        coords = {"one": geocode.GeoPoint(55.1, 37.), "two": geocode.GeoPoint(55.2, 37.)}
        resp = Mock()
        resp.json.return_value = {"code": "Ok", "durations": [[0, 180]], "distances": [[0, 5000]]}
        with patch.object(geocode.GEOCODE_SESSION, "get", return_value=resp):
            self.assertIn("one", geocode.fetch_track_routes(p, ["one"], coords))
            self.assertIn("two", geocode.fetch_track_routes(p, ["two"], coords))

    def test_current_stage_has_all_twenty_venue_coordinates(self):
        names = [
            "Святоозерская", "Вешняковская", "Грекова", "Площадь Славы",
            "Ключевая", "Соколово-Мещерская/Юровская", "Дмитрия Донского",
            "Профсоюзная", "Теплый стан", "Мичуриский, Олимпийская деревня",
            "Перерва", "Стартовая", "Городецкая", "Ореховый бульвар",
            "Музей-заповедник «Коломенское»", "Сквер Гольяново",
            "Авиационная", "Парк «Бригантина»", "Адмирала Руднева", "Сухонская",
        ]
        coords = geocode.load_track_coords()
        self.assertEqual(len(names), 20)
        for name in names:
            with self.subTest(venue=name):
                point = coords[name]
                self.assertTrue(55 < point.lat < 56.5)
                self.assertTrue(36 < point.lon < 39)
                self.assertIn("rtext=", geocode.format_track_name_link(name))
        self.assertEqual(coords["Мичуриский, Олимпийская деревня"].lat,
                         coords["Мичуринский, Олимпийская деревня"].lat)
        self.assertEqual(coords["Стартовая"].lon, 37.699085)

    def test_new_venue_still_has_map_link(self):
        self.assertIn("https://yandex.ru/maps/", geocode.format_track_name_link("Ореховый бульвар"))
        self.assertIn("Соколово-Мещерская/Юровская", geocode.load_track_coords())
        self.assertIn("по прямой", geocode.format_route_label(geocode.RouteInfo(3.0)))


class CommandTest(unittest.IsolatedAsyncioTestCase):
    async def test_bonus_command_fetches_fresh_data(self):
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        stored_geo = {"lat": 55.7558, "lon": 37.6176}
        context = SimpleNamespace(user_data={"geo": stored_geo})
        routes = {"Грекова": geocode.RouteInfo(16.8, 24), "Ореховый бульвар": geocode.RouteInfo(22.1, 30)}
        active_day = datetime(2026, 12, 12, tzinfo=timezone.utc)
        with (
            patch.object(bot, "get_cached_or_fetch", return_value=response(HOME)) as fetch,
            patch.object(bot, "fetch_leaderboard_page", return_value=venue_selector([
                (11, "Грекова"), (20, "Ореховый бульвар"), (25, "Авиационная"),
            ])),
            patch.object(bot, "fetch_track_routes", return_value=routes) as fetch_routes,
            patch.object(bot, "bonus_message", side_effect=lambda html, **kwargs: bonus_message(html, active_day, **kwargs)),
        ):
            await bot.bonus_command(update, context)
            fetch.assert_called_once_with(bot.START_URL, 0)
            fetch_routes.assert_called_once_with(geocode.GeoPoint(**stored_geo), list(routes))
        reply = update.message.reply_text.await_args.args[0]
        self.assertIn("Грекова — 16.8 км · 🚗 24 мин", reply)
        self.assertIn("Ореховый бульвар — 22.1 км · 🚗 30 мин", reply)
        self.assertIn("club=20", reply)

    def test_bonus_routes_report_missing_driving_time(self):
        with patch.object(bot, "fetch_track_routes", return_value={"Грекова": geocode.RouteInfo(14.7)}):
            labels, note = bot.bonus_route_details(["Грекова"], {"lat": 55.75, "lon": 37.62})
        self.assertIn("по прямой", labels["Грекова"])
        self.assertIn("время на машине сейчас недоступно", note)

    async def test_bonus_command_handles_unavailable_source(self):
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        with patch.object(bot, "get_cached_or_fetch", return_value=None):
            await bot.bonus_command(update, None)
        self.assertIn("Не удалось", update.message.reply_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
