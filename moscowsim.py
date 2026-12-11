import asyncio
import logging
import math
import time
import os
import sys
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime
from pathlib import Path

import requests
import numpy as np
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Location, LinkPreviewOptions
from telegram.helpers import escape_markdown
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults, MessageHandler,
    PersistenceInput, PicklePersistence, filters,
)

from http_client import create_https_session
from site_parser import (
    BASE_URL, RESULTS_HOST, bonus_message, bonus_schedule, normalize, parse_result_links, resolve_venue_links, with_page,
)

from geocode import (
    fetch_track_routes,
    format_route_label,
    format_track_name_link,
    geocode_query,
    nearest_tracks,
    resolve_user_geo,
)

NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
# Telegram API request URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

def load_env_file(path: str = ".env") -> None:
    env_path = os.path.join(os.path.dirname(__file__), path)
    if not os.path.exists(env_path):
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())
load_env_file()
# Конфигурация
BOT_TOKEN = os.getenv("BOT_TOKEN")
START_URL = BASE_URL
LOCAL_DATA_DIR = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share") / "moscow-bot"

# Хранилище состояний пользователей с временем создания
user_states: Dict[int, Dict[str, Any]] = {}

# Кэш для данных
cache = {}
cache_ttl = 300  # 5 минут

session = create_https_session(BASE_URL, f"https://{RESULTS_HOST}/")
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
})

def get_cached_or_fetch(url: str, ttl: int = 300):
    """Get data from cache or fetch from URL"""
    now = time.monotonic()
    if url in cache:
        data, timestamp = cache[url]
        if now - timestamp < ttl:
            return data
    
    try:
        result = session.get(url, timeout=(5, 20))
        result.raise_for_status()
        cache[url] = (result, time.monotonic())
        return result
    except requests.RequestException as e:
        logger.error(f"Error fetching {url}: {e}")
        return None

def cleanup_old_states():
    """Remove old user states older than 30 minutes"""
    now = datetime.now()
    to_delete = [uid for uid, data in user_states.items() 
                 if 'created_at' in data and (now - data['created_at']).total_seconds() > 1800]
    for uid in to_delete:
        del user_states[uid]

def time_to_seconds(t: str) -> float:
    """Convert a valid positive race time to seconds."""
    try:
        t = t.strip().replace(",", ".")
        if ":" in t:
            m, sec = t.split(":")
            seconds = float(sec)
            if not 0 <= seconds < 60 or int(m) < 0:
                return float("inf")
            value = int(m) * 60 + seconds
        else:
            value = float(t)
        return value if math.isfinite(value) and value > 0 else float("inf")
    except (ValueError, AttributeError, TypeError):
        return float("inf")


def parse_racetime_row(tr) -> Optional[Dict[str, Any]]:
    """Parse valid laps for pilots without badges."""
    if tr.select_one("span.badge"):
        return None
    # The desktop table gives the rank cell the racetime class as well.
    cells = tr.select("td.racetime:not(.first)")
    if len(cells) != 4:
        return None
    sector_texts = [cell.get_text(strip=True) for cell in cells[:3]]
    lap_text = cells[-1].get_text(strip=True)
    lap_sec = time_to_seconds(lap_text)
    if not math.isfinite(lap_sec):
        return None
    return {
        "lap": lap_text,
        "lap_sec": lap_sec,
        "sectors": sector_texts,
        "sector_secs": [time_to_seconds(s) for s in sector_texts],
    }


def get_links():
    """Get the current overall result and matched venue links."""
    resp = get_cached_or_fetch(START_URL)
    if resp is None:
        return [], []
    try:
        return get_homepage_results(BeautifulSoup(resp.text, "html.parser"))
    except SourceUnavailableError as error:
        logger.warning("%s", error)
        return [], []


def get_max_pages(soup):
    """Extract the maximum page number from the paginator select element"""
    try:
        paginator_select = soup.find("select", {"id": "id_results_paginator"})
        
        if paginator_select:
            options = paginator_select.find_all("option")
            page_numbers = []
            for option in options:
                value = option.get("value")
                if value and value.isdigit():
                    page_numbers.append(int(value))
            
            if page_numbers:
                return max(page_numbers)
    except Exception as e:
        logger.error(f"Error finding max pages: {e}")
    
    return 1

class SourceUnavailableError(RuntimeError):
    """The leaderboard is unavailable or no longer has the expected structure."""


def leaderboard_rows(soup):
    """Read the desktop table when mobile duplicates omit sector times."""
    table = soup.select_one("table.table-desktop")
    return (soup if table is None else table).select("tr[data-id]")


def fetch_leaderboard_page(url):
    response = get_cached_or_fetch(url)
    if response is None:
        raise SourceUnavailableError(f"Не удалось загрузить {url}")
    soup = BeautifulSoup(response.text, "html.parser")
    if not soup.find("table") or "лучший круг" not in soup.get_text(" ", strip=True).casefold():
        raise SourceUnavailableError(f"Не распознана таблица результатов: {url}")
    rows = leaderboard_rows(soup)
    if rows and not any(len(row.select("td.racetime:not(.first)")) == 4 for row in rows):
        raise SourceUnavailableError(f"Изменилась структура результатов: {url}")
    return soup


def get_homepage_results(soup):
    links, names = parse_result_links(soup)
    if not names:
        return links, names
    try:
        return resolve_venue_links(links, names, fetch_leaderboard_page(links[0])), names
    except ValueError as error:
        raise SourceUnavailableError(str(error)) from error


def find_users_by_last_name(last_name: str, base_url: str) -> list:
    """Find all users across pages, never reporting a partial search as complete."""
    last_name = normalize(last_name)
    first = fetch_leaderboard_page(with_page(base_url, 1))
    max_page = get_max_pages(first)
    found_users = []
    seen_ids = set()
    for page in range(1, max_page + 1):
        soup = first if page == 1 else fetch_leaderboard_page(with_page(base_url, page))
        for tr in leaderboard_rows(soup):
            name_cell = tr.select_one("td.first.nowrap")
            if not name_cell:
                continue
            full_name = name_cell.get_text(" ", strip=True)
            if not normalize(full_name).startswith(last_name):
                continue
            entry = parse_racetime_row(tr)
            tr_id = tr["data-id"]
            if entry and tr_id not in seen_ids:
                found_users.append({"id": tr_id, "name": full_name, "time": entry["lap"], "page": page})
                seen_ids.add(tr_id)
    return found_users


def parse_leaderboard_page(soup, my_tr_id: str, results: List, all_entries: List, seen_ids: set) -> Optional[Dict[str, Any]]:
    """Parse one leaderboard page into accumulated result lists."""
    my_entry = None

    for tr in leaderboard_rows(soup):
        entry = parse_racetime_row(tr)
        if not entry:
            continue

        data_id = tr.get("data-id")
        if data_id in seen_ids:
            continue
        seen_ids.add(data_id)
        all_entries.append(entry)
        if data_id == my_tr_id:
            my_entry = entry

        results.append(entry)

    return my_entry

def parse_leaderboard(
    url: str,
    my_tr_id: str,
    stop_at_user: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Parse leaderboard pages; optionally stop once the user's row is found."""
    results = []
    all_entries = []
    my_entry = None
    seen_ids = set()
    first = fetch_leaderboard_page(with_page(url, 1))
    max_page = get_max_pages(first)
    for page in range(1, max_page + 1):
        soup = first if page == 1 else fetch_leaderboard_page(with_page(url, page))
        page_my_entry = parse_leaderboard_page(soup, my_tr_id, results, all_entries, seen_ids)
        if page_my_entry:
            my_entry = page_my_entry
            if stop_at_user:
                break
    results.sort(key=lambda e: e["lap_sec"])
    return results, all_entries, my_entry


def count_faster_than(entries: List[Dict[str, Any]], my_time_sec: float) -> int:
    """Count racers with a faster lap than the user's time."""
    if my_time_sec == float('inf'):
        return 0
    return sum(1 for e in entries if e["lap_sec"] < my_time_sec)

def apply_faster_counts(my_time_sec: float, overall_stats: Dict, recommendations: Dict) -> None:
    """Update faster-than counts using the user's reference lap time."""
    if overall_stats.get("all_entries") is not None:
        overall_my_sec = my_time_sec
        overall_my_entry = overall_stats.get("my_entry")
        if overall_my_entry:
            overall_my_sec = overall_my_entry["lap_sec"]
        faster_count = count_faster_than(overall_stats["all_entries"], overall_my_sec)
        overall_stats["faster_count"] = faster_count
        overall_stats["position"] = faster_count + 1 if overall_my_sec != float('inf') else None

    for data in recommendations.values():
        track_my_sec = my_time_sec
        track_my_entry = data.get("my_entry")
        if track_my_entry:
            track_my_sec = track_my_entry["lap_sec"]
        all_entries = data.get("all_entries", [])
        data["faster_count"] = count_faster_than(all_entries, track_my_sec)

def get_recommendations(my_tr_id: str) -> Tuple[Optional[str], Optional[Dict[str, Any]], Dict, Dict]:
    """Get user's time, full entry with sectors, and per-track recommendations."""
    links, locations = get_links()
    
    if not links:
        return None, None, {}, {}
    
    my_time = None

    my_entry = None
    recommendations = {}
    overall_stats = {}

    for i, link in enumerate(links):
        entries, all_entries, my_entry_from_page = parse_leaderboard(
            link, my_tr_id, stop_at_user=(i == 0)
        )
        if my_entry_from_page and not my_entry:
            my_entry = my_entry_from_page
            my_time = my_entry_from_page["lap"]

        if i == 0:
            overall_stats = {"all_entries": all_entries, "my_entry": my_entry_from_page}
        elif i - 1 < len(locations):
            top_entries = entries[:3]
            recommendations[locations[i - 1]] = {
                "top_times": [e["lap"] for e in top_entries],
                "top_entries": top_entries,
                "my_entry": my_entry_from_page,
                "all_entries": all_entries,
            }

    if my_time:
        apply_faster_counts(time_to_seconds(my_time), overall_stats, recommendations)

    return my_time, my_entry, recommendations, overall_stats

def calculate_stats(my_time: str, recommendations: Dict) -> Dict:
    """Calculate placement statistics"""
    if isinstance(my_time, str):
        my_time_sec = time_to_seconds(my_time)
    else:
        my_time_sec = my_time

    improvements = {'1st': [], '2nd': [], '3rd': []}
    location_improvements = {'1st': [], '2nd': [], '3rd': []}

    for loc, data in recommendations.items():
        top = data["top_times"]
        if len(top) < 3:
            continue
            
        top_sec = [time_to_seconds(t) for t in top]

        imp_1 = max(0, my_time_sec - top_sec[0])
        imp_2 = max(0, my_time_sec - top_sec[1])
        imp_3 = max(0, my_time_sec - top_sec[2])

        improvements['1st'].append(imp_1)
        improvements['2nd'].append(imp_2)
        improvements['3rd'].append(imp_3)

        location_improvements['1st'].append((loc, imp_1, top[0]))
        location_improvements['2nd'].append((loc, imp_2, top[1]))
        location_improvements['3rd'].append((loc, imp_3, top[2]))

    results = {}
    for position in ['1st', '2nd', '3rd']:
        if location_improvements[position]:
            sorted_locations = sorted(location_improvements[position], key=lambda x: x[1])
            top_3_easiest = sorted_locations[:3]

            results[position] = {
                'mean': np.mean(improvements[position]) if improvements[position] else 0,
                'easiest_locations': top_3_easiest
            }
        else:
            results[position] = {
                'mean': 0,
                'easiest_locations': []
            }

    return results

def calculate_sector_stats(recommendations: Dict) -> Dict:
    """Average sector delta vs top-3 on each track."""
    if not recommendations:
        return {}

    sector_labels = ["S1", "S2", "S3"]
    positions = ["1st", "2nd", "3rd"]
    results = {position: {label: [] for label in sector_labels} for position in positions}

    for data in recommendations.values():
        my_at_track = data.get("my_entry")
        top_entries = data.get("top_entries", [])
        if not my_at_track or len(top_entries) < 3:
            continue

        my_sectors = my_at_track["sector_secs"]
        for idx, position in enumerate(positions):
            rival_sectors = top_entries[idx].get("sector_secs", [])
            if len(rival_sectors) < 3:
                continue

            for s_idx, label in enumerate(sector_labels):
                if math.isfinite(my_sectors[s_idx]) and math.isfinite(rival_sectors[s_idx]):
                    results[position][label].append(my_sectors[s_idx] - rival_sectors[s_idx])

    sector_stats = {}
    for position in positions:
        sector_stats[position] = {
            label: np.mean(deltas) if deltas else None
            for label, deltas in results[position].items()
        }

    return sector_stats

def format_sector_delta(delta: Optional[float]) -> str:
    if delta is None:
        return "—"
    if abs(delta) < 0.001:
        return "✅"
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.2f} сек"


def get_bonus_report():
    """Read the current bonus venues and the notice shown in the player report."""
    response = get_cached_or_fetch(START_URL, ttl=0)
    if response is None:
        return [], "Не удалось загрузить бонусные площадки."
    today, days, bonuses = bonus_schedule(response.text)
    if days is not None and today not in days:
        return [], "Сегодня соревнования не проводятся по опубликованному графику."
    if bonuses is None:
        return [], "Не удалось распознать бонусные площадки на сайте."
    if not bonuses:
        return [], "На сайте указано, что бонусных площадок нет."
    notice = "Не удалось подтвердить расписание на сегодня. Ниже список с сайта." if days is None else ""
    return [name for name, _ in bonuses], notice


def format_stats_message(
    my_time: str,
    last_name: str,
    recommendations: Dict,
    stats: Dict,
    sector_stats: Optional[Dict] = None,
    overall_stats: Optional[Dict] = None,
    user_geo: Optional[Dict[str, Any]] = None,
):
    """Format statistics into a single message"""
    
    message = (
        "🏁 *ГОНОЧНАЯ СТАТИСТИКА* 🏁\n\n"
        f"👤 *{escape_markdown(last_name)}:* `{my_time}`\n"
    )

    if overall_stats and overall_stats.get("position"):
        faster = overall_stats["faster_count"]
        message += f"📈 Быстрее вас: *{faster}* (зачёт без плашек)\n\n"

    geo_point = resolve_user_geo(user_geo)
    track_names = list(recommendations.keys())
    bonus_names, bonus_notice = get_bonus_report()
    route_names = list(dict.fromkeys([*track_names, *bonus_names]))
    routes_by_track = fetch_track_routes(geo_point, route_names) if geo_point and route_names else {}

    heading = "БОНУСНЫЕ ПЛОЩАДКИ" if bonus_notice else "БОНУСНЫЕ ПЛОЩАДКИ СЕГОДНЯ"
    message += f"🎁 *{heading}*\n"
    if bonus_notice:
        message += f"{bonus_notice}\n"
    for track in bonus_names:
        name_link = format_track_name_link(track, geo_point)
        route = routes_by_track.get(track)
        if route:
            detail = f" — *{format_route_label(route)}*"
        elif geo_point:
            detail = " — время на машине недоступно"
        else:
            detail = ""
        message += f"   • {name_link}{detail}\n"
    message += "\n"

    if geo_point and route_names:
        nearest = nearest_tracks(geo_point, route_names, limit=3)
        if nearest:
            message += "📍 *БЛИЖАЙШИЕ ЛОКАЦИИ*\n"
            for i, (track, route) in enumerate(nearest, 1):
                track_short = format_track_name_link(track, geo_point, max_len=25)
                message += f"   {i}. {track_short} — *{format_route_label(route)}*\n"
            message += "\n"
        driving_count = sum(route.duration_min is not None for route in routes_by_track.values())
        if driving_count < len(route_names):
            message += f"⚠️ Время на машине доступно для {driving_count} из {len(route_names)} локаций.\n\n"
    elif route_names:
        message += "📍 Для расчёта времени на машине отправьте геопозицию или задайте адрес через /location.\n\n"

    message += "────────────────────" + "\n\n"

    # ========== БЛОК 1: ПОЗИЦИИ НА ПОДИУМЕ ==========
    
    podium_data = [
        ('1st', '🥇', '1-ое МЕСТО'),
        ('2nd', '🥈', '2-ое МЕСТО'),
        ('3rd', '🥉', '3-ье МЕСТО')
    ]

    for position, medal, title in podium_data:
        data = stats.get(position, {})

        message += f"{medal} *{title}*\n"
        if data.get("easiest_locations"):
            message += f"   📊 Среднее отставание: {data['mean']:.2f} сек\n"
        else:
            message += "   Пока недостаточно результатов для расчёта.\n"

        if sector_stats:
            sector_means = sector_stats.get(position, {})
            if any(v is not None for v in sector_means.values()):
                message += (
                    f"   ⏱ Сектора (среднее): "
                    f"S1 {format_sector_delta(sector_means.get('S1'))} | "
                    f"S2 {format_sector_delta(sector_means.get('S2'))} | "
                    f"S3 {format_sector_delta(sector_means.get('S3'))}\n"
                )

        message += "\n"

        easiest = data.get('easiest_locations', [])
        if easiest:
            message += f"   🎯 Самые лёгкие локации:\n"
            for i, (loc, seconds, target_time) in enumerate(easiest, 1):
                loc_short = format_track_name_link(loc, geo_point, max_len=23)
                dist_suffix = ""
                if loc in routes_by_track:
                    dist_suffix = f", {format_route_label(routes_by_track[loc])}"
                message += f"      {i}. {loc_short} (`{target_time}`{dist_suffix}) → "
                if seconds < 0.001:
                    message += "✅ \n"
                else:
                    message += f"*{seconds:.2f}* сек\n"
        message += "\n"

    # ========== БЛОК 2: ЛУЧШИЕ ВРЕМЕНА ПО ТРАССАМ ==========
    
    message += "─" * 20 + "\n\n"
    message += "🏆 *ЛУЧШИЕ ВРЕМЕНА НА ЛОКАЦИЯХ* 🏆\n\n"

    # Сортируем локации по среднему времени (более слабый подиум сначала).
    tracks_with_avg = []
    for track, data in recommendations.items():
        top_times = data.get("top_times", [])
        avg_sec = np.mean([time_to_seconds(t) for t in top_times[:3]]) if len(top_times) >= 3 else None
        tracks_with_avg.append((track, data, avg_sec))

    tracks_sorted = sorted(
        tracks_with_avg, key=lambda item: item[2] if item[2] is not None else -math.inf, reverse=True,
    )

    for track, data, avg_sec in tracks_sorted:
        track_link = format_track_name_link(track, geo_point)
        top_times = data.get("top_times", [])
        faster_count = data.get("faster_count")
        
        message += f"📍 {track_link}\n"
        if track in routes_by_track:
            message += f"   🗺 До локации: *{format_route_label(routes_by_track[track])}*\n"
        if top_times:
            message += f"   ⏰ {', '.join(f'`{t}`' for t in top_times[:3])}\n"
            if avg_sec is not None:
                message += f"   📊 Среднее время подиума: `{int(avg_sec//60)}:{avg_sec%60:05.3f}`\n"
            if faster_count is not None:
                message += f"   🏎 Быстрее вас: *{faster_count}*\n"
        else:
            message += "   ⏰ Пока нет результатов в зачёте без плашек.\n"
        message += "\n"
    
    return split_message(message)

def split_message(message: str, limit: int = 3800) -> list[str]:
    """Keep complete Markdown lines/venue paragraphs within Telegram's limit."""
    chunks = []
    current = ""
    for paragraph in message.split("\n\n"):
        candidate = current + "\n\n" + paragraph if current else paragraph
        if len(candidate.encode("utf-16-le")) // 2 <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


async def send_long_message(update: Update, text_messages: list, reply_markup=None):
    """Отправляет длинное сообщение по частям с поддержкой Markdown"""
    for i, msg in enumerate(text_messages):
        # Только к последнему сообщению добавляем кнопку обновления
        markup = reply_markup if i == len(text_messages) - 1 else None
        
        if update.callback_query:
            if i == 0:
                await update.callback_query.edit_message_text(
                    msg, 
                    reply_markup=markup,
                    parse_mode='Markdown',
                    link_preview_options=NO_LINK_PREVIEW,
                )
            else:
                await update.callback_query.message.reply_text(
                    msg, 
                    reply_markup=markup,
                    parse_mode='Markdown',
                    link_preview_options=NO_LINK_PREVIEW,
                )
        else:
            await update.message.reply_text(
                msg, 
                reply_markup=markup,
                parse_mode='Markdown',
                link_preview_options=NO_LINK_PREVIEW,
            )
        
        # Небольшая задержка между сообщениями
        if i < len(text_messages) - 1:
            await asyncio.sleep(0.3)

def get_refresh_keyboard(last_name: str = None, user_id: str = None) -> InlineKeyboardMarkup:
    """Create refresh button with user data"""
    keyboard = []
    
    # Preserve per-report identity when it fits Telegram's callback-data limit.
    callback_data = f"refresh_{last_name}_{user_id}" if last_name and user_id else "refresh"
    if len(callback_data.encode("utf-8")) > 64:
        callback_data = "refresh"
    
    keyboard.append([InlineKeyboardButton("🔄 Обновить статистику", callback_data=callback_data)])
    return InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when /start is issued."""
    user_id = update.effective_user.id
    cleanup_old_states()  # Очищаем старые состояния
    
    await update.message.reply_text(
        "👋 Привет! Я бот для анализа статистики заездов на MoscowSim.ru\n\n"
        "📝 Для начала анализа отправь свою фамилию (например: Иванов)\n\n"
        "ℹ️ Доступные команды:\n"
        "/start - Показать это сообщение\n"
        "/help - Помощь\n"
        "/location - Указать адрес для расчёта расстояний\n"
        "/bonus - Бонусные площадки на сегодня"
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when /help is issued."""
    await update.message.reply_text(
        "📋 Инструкция:\n\n"
        "1. Отправь свою фамилию\n"
        "2. Если найдено несколько пользователей, выбери нужного с помощью кнопок\n"
        "3. Бот покажет статистику зачёта без плашек\n\n"
        "📍 Расстояния до локаций:\n"
        "- /location <адрес> — например: /location метро Кузьминки\n"
        "- или отправь геопозицию через «Поделиться локацией»\n"
        "- время на машине отображается в статистике и в /bonus\n\n"
        "🎁 /bonus — бонусные площадки на сегодня (по МСК)\n"
        "Также можно использовать /start для повторного приветствия"
    )

def bonus_route_details(track_names, stored_geo):
    geo_point = resolve_user_geo(stored_geo)
    if geo_point is None:
        return {}, "Для расчёта времени на машине отправьте геопозицию или задайте адрес через /location."

    routes = fetch_track_routes(geo_point, track_names)
    labels = {name: format_route_label(route) for name, route in routes.items()}
    if any(name not in routes or routes[name].duration_min is None for name in track_names):
        return labels, "Для некоторых площадок время на машине сейчас недоступно."
    return labels, ""


def make_bonus_reply(html, stored_geo):
    soup = BeautifulSoup(html, "html.parser")
    try:
        result_links = get_homepage_results(soup)
    except SourceUnavailableError as error:
        logger.warning("%s", error)
        links, names = parse_result_links(soup)
        result_links = [""] * len(links), names
    return bonus_message(
        html, result_links=result_links,
        describe_routes=lambda names: bonus_route_details(names, stored_geo),
    )


async def bonus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Fetch published bonuses afresh, even just after the date changes."""
    resp = await asyncio.to_thread(get_cached_or_fetch, START_URL, 0)
    if resp is None:
        await update.message.reply_text("❌ Не удалось загрузить актуальные бонусные площадки. Попробуйте позже.")
        return
    stored_geo = context.user_data.get("geo")
    message = await asyncio.to_thread(make_bonus_reply, resp.text, stored_geo)
    await update.message.reply_text(message, link_preview_options=NO_LINK_PREVIEW)


def save_user_geo(context: ContextTypes.DEFAULT_TYPE, lat: float, lon: float, label: Optional[str] = None) -> None:
    context.user_data["geo"] = {"lat": lat, "lon": lon, "label": label}

async def location_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Set user location by address for distance calculations."""
    query = " ".join(context.args).strip() if context.args else ""
    if not query:
        await update.message.reply_text(
            "📍 Отправь адрес после команды, например:\n"
            "`/location метро Кузьминки, Москва`\n\n"
            "Или поделись геопозицией через вложения → «Локация».",
            parse_mode="Markdown",
        )
        return

    searching_msg = await update.message.reply_text(f"🔍 Ищу координаты для «{query}»...")
    point = await asyncio.to_thread(geocode_query, f"{query}, Москва, Россия" if "моск" not in query.lower() else query)
    if not point:
        await searching_msg.edit_text("❌ Адрес не найден. Попробуй уточнить запрос.")
        return

    save_user_geo(context, point.lat, point.lon, point.label)
    await searching_msg.edit_text(
        f"✅ Локация сохранена.\n"
        f"📍 {point.label}\n\n"
        f"Теперь время на машине будет показано в статистике и в /bonus."
    )

async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Telegram shared location."""
    location: Location = update.message.location
    save_user_geo(context, location.latitude, location.longitude, "Telegram")
    await update.message.reply_text(
        "✅ Геопозиция сохранена. Время на машине появится в статистике и в /bonus."
    )

async def handle_last_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle user's last name input."""
    user_id = update.effective_user.id
    last_name = update.message.text.strip()
    
    if not last_name or len(last_name) > 80:
        await update.message.reply_text("❌ Пожалуйста, введите корректную фамилию")
        return
    
    searching_msg = await update.message.reply_text(f"🔍 Ищу пользователей с фамилией '{last_name}'...")
    
    links, _ = await asyncio.to_thread(get_links)
    if not links:
        await searching_msg.edit_text("❌ Не удалось получить данные с сайта")
        return
    
    try:
        users = await asyncio.to_thread(find_users_by_last_name, last_name.lower(), links[0])
    except SourceUnavailableError as e:
        logger.warning("%s", e)
        await searching_msg.edit_text("❌ Не удалось полностью загрузить результаты. Попробуйте позже.")
        return
    
    if not users:
        await searching_msg.edit_text(f"❌ В зачёте без плашек пилот с фамилией «{last_name}» не найден.")
        return
    
    await searching_msg.delete()
    
    if len(users) == 1:
        # Found single user
        user = users[0]
        await update.message.reply_text(f"✅ Найден пользователь: {user['name']} с временем {user['time']}")
        
        # Show loading indicator
        status_msg = await update.message.reply_text("📊 Загружаю статистику...")
        
        # Get recommendations
        try:
            my_time, my_entry, recommendations, overall_stats = await asyncio.to_thread(get_recommendations, user['id'])
        except SourceUnavailableError as e:
            logger.warning("%s", e)
            await status_msg.edit_text("❌ Не удалось полностью загрузить результаты. Попробуйте обновить позже.")
            return
        if not my_time:
            my_time = user['time']
        apply_faster_counts(time_to_seconds(my_time), overall_stats, recommendations)
        
        if my_time and recommendations:
            stats = calculate_stats(my_time, recommendations)
            sector_stats = calculate_sector_stats(recommendations)
            stats_messages = await asyncio.to_thread(format_stats_message,
                my_time, user['name'], recommendations, stats, sector_stats, overall_stats,
                context.user_data.get('geo'),
            )
            
            await status_msg.delete()
            
            # Сохраняем данные пользователя в context.user_data для обновления
            context.user_data['last_name'] = last_name
            context.user_data['user_id'] = user['id']
            context.user_data['user_name'] = user['name']
            
            # Отправляем сообщения
            await send_long_message(update, stats_messages, get_refresh_keyboard(last_name, user['id']))
        else:
            await status_msg.edit_text("❌ Не удалось загрузить статистику")
    
    else:
        # Multiple users found
        keyboard = []
        for i, user in enumerate(users, 1):
            keyboard.append([InlineKeyboardButton(
                f"{i}. {user['name']} ({user['time']})", 
                callback_data=f"select_{user['id']}"
            )])
        keyboard.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])

        reply_markup = InlineKeyboardMarkup(keyboard)
        
        user_states[user_id] = {
            'users': users,
            'last_name': last_name,
            'created_at': datetime.now()
        }
        
        message = f"🔍 Найдено несколько пользователей с фамилией '{last_name}':\n\nВыберите нужного:"
        
        await update.message.reply_text(message, reply_markup=reply_markup)

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle callback queries from inline keyboards."""
    query = update.callback_query
    user_id = query.from_user.id
    cleanup_old_states()
    await query.answer()
    
    # Обработка кнопки обновления
    if query.data == "refresh" or query.data.startswith("refresh_"):
        # Извлекаем данные из callback_data
        if query.data.startswith("refresh_"):
            parts = query.data.removeprefix("refresh_").rsplit("_", 1)
            if len(parts) == 2:
                last_name, user_id_selected = parts
                user_name = (
                    context.user_data.get("user_name", last_name)
                    if context.user_data.get("user_id") == user_id_selected else last_name
                )
            else:
                # Если данные не сохранились, используем сохраненные в context
                last_name = context.user_data.get('last_name')
                user_id_selected = context.user_data.get('user_id')
                user_name = context.user_data.get('user_name', last_name)
        else:
            last_name = context.user_data.get('last_name')
            user_id_selected = context.user_data.get('user_id')
            user_name = context.user_data.get('user_name', last_name)
        
        if not last_name or not user_id_selected:
            await query.edit_message_text("❌ Не удалось обновить данные. Пожалуйста, введите фамилию заново.")
            return
        
        # Показываем обновление
        await query.edit_message_text("🔄 Обновляю статистику...")
        
        # Получаем свежие данные
        cache.clear()
        try:
            my_time, my_entry, recommendations, overall_stats = await asyncio.to_thread(get_recommendations, user_id_selected)
        except SourceUnavailableError as e:
            logger.warning("%s", e)
            await query.edit_message_text("❌ Не удалось полностью загрузить результаты. Попробуйте обновить позже.")
            return
        
        if my_time and recommendations:
            stats = calculate_stats(my_time, recommendations)
            sector_stats = calculate_sector_stats(recommendations)
            stats_messages = await asyncio.to_thread(format_stats_message,
                my_time, user_name, recommendations, stats, sector_stats, overall_stats,
                context.user_data.get('geo'),
            )
            
            # Сохраняем данные для будущих обновлений
            context.user_data['last_name'] = last_name
            context.user_data['user_id'] = user_id_selected
            context.user_data['user_name'] = user_name
            
            # Отправляем обновленную статистику
            await send_long_message(update, stats_messages, get_refresh_keyboard(last_name, user_id_selected))
        else:
            await query.edit_message_text("❌ Не удалось обновить статистику. Попробуйте позже.")
        return
    
    # Обработка отмены
    if query.data == "cancel":
        await query.edit_message_text("❌ Выбор отменён")
        if user_id in user_states:
            del user_states[user_id]
        return
    
    # Обработка выбора пользователя
    if query.data.startswith("select_"):
        user_id_selected = query.data.replace("select_", "")
        
        # Find the user in stored data
        user_data = user_states.get(user_id, {})
        users = user_data.get('users', [])
        last_name = user_data.get('last_name', '')
        
        selected_user = None
        for user in users:
            if user['id'] == user_id_selected:
                selected_user = user
                break
        
        if not selected_user:
            await query.edit_message_text("❌ Пользователь не найден")
            return
        
        await query.edit_message_text(f"✅ Найден пользователь: {selected_user['name']} с временем {selected_user['time']}")
        
        # Show loading indicator
        status_msg = await query.message.reply_text("📊 Загружаю статистику...")
        
        # Get recommendations
        try:
            my_time, my_entry, recommendations, overall_stats = await asyncio.to_thread(get_recommendations, selected_user['id'])
        except SourceUnavailableError as e:
            logger.warning("%s", e)
            await status_msg.edit_text("❌ Не удалось полностью загрузить результаты. Попробуйте обновить позже.")
            return
        if not my_time:
            my_time = selected_user['time']
        apply_faster_counts(time_to_seconds(my_time), overall_stats, recommendations)
        
        if my_time and recommendations:
            stats = calculate_stats(my_time, recommendations)
            sector_stats = calculate_sector_stats(recommendations)
            stats_messages = await asyncio.to_thread(format_stats_message,
                my_time, selected_user['name'], recommendations, stats, sector_stats, overall_stats,
                context.user_data.get('geo'),
            )
            
            await status_msg.delete()
            
            # Сохраняем данные для обновления
            context.user_data['last_name'] = last_name
            context.user_data['user_id'] = selected_user['id']
            context.user_data['user_name'] = selected_user['name']
            
            # Отправляем сообщения
            await send_long_message(update, stats_messages, get_refresh_keyboard(last_name, selected_user['id']))
        else:
            await status_msg.edit_text("❌ Не удалось загрузить статистику")
        
        # Clean up user state
        if user_id in user_states:
            del user_states[user_id]

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle errors."""
    logger.error(f"Exception while handling an update: {context.error}")
    
    if update and update.effective_message:
        await update.effective_message.reply_text(
            "❌ Произошла ошибка при обработке запроса. Пожалуйста, попробуйте позже."
        )

def main():
    """Start the bot."""
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN environment variable is not set")
        sys.exit(1)
    LOCAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    persistence = PicklePersistence(
        LOCAL_DATA_DIR / "user-data.pickle",
        store_data=PersistenceInput(bot_data=False, chat_data=False, callback_data=False),
        update_interval=5,
    )
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(Defaults(link_preview_options=NO_LINK_PREVIEW))
        .persistence(persistence)
        .build()
    )

    # Add handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("location", location_command))
    application.add_handler(CommandHandler("bonus", bonus_command))
    application.add_handler(MessageHandler(filters.LOCATION, handle_location))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_last_name))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_error_handler(error_handler)

    # Start the bot
    print("🤖 Бот запущен...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
