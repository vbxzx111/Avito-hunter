import asyncio
import html
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import feedparser
from telegram import Bot

CONFIG_PATH = Path("config.json")
DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
SEEN_PATH = DATA_DIR / "seen.json"
CHAT_PATH = DATA_DIR / "chat_id.json"
INIT_PATH = DATA_DIR / "initialized.json"

DEFAULT_CONFIG = {
    "feeds": [],
    "hidden_gems_keywords": ["винтаж", "vintage", "архив", "archive", "deadstock"],
    "exclude": ["реплика", "копия", "подделка", "не оригинал"],
    "poll_minutes": 15,
    "max_alerts_per_cycle": 20,
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("avito-hunter")


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_price(text: str):
    matches = re.findall(r"(?<!\d)(\d{1,3}(?:[ \u00a0]?\d{3})+|\d{4,7})(?!\d)", text)
    prices = []
    for match in matches:
        value = int(re.sub(r"\D", "", match))
        if 100 <= value <= 5_000_000:
            prices.append(value)
    return min(prices) if prices else None


def analyze_entry(entry, config):
    title = str(getattr(entry, "title", "") or "")
    raw_summary = str(getattr(entry, "summary", "") or "")
    summary = re.sub(r"<[^>]+>", " ", raw_summary)
    content = f"{title} {summary}".lower()

    if any(word.lower() in content for word in config.get("exclude", [])):
        return None
    hits = [word for word in config.get("hidden_gems_keywords", []) if word.lower() in content]
    if not hits:
        return None

    price = parse_price(f"{title} {summary}")
    score = min(95, 30 + 10 * len(set(hits)))
    if price is not None and price < 5000:
        score = min(95, score + 8)
    return {
        "title": title[:240],
        "link": str(getattr(entry, "link", "") or ""),
        "price": price,
        "hits": list(dict.fromkeys(hits))[:10],
        "score": score,
        "summary": re.sub(r"\s+", " ", summary).strip()[:450],
    }


def load_seen():
    return set(read_json(SEEN_PATH, []))


def save_seen(seen):
    write_json(SEEN_PATH, list(seen)[-10000:])


async def resolve_chat_id(bot: Bot):
    configured = os.getenv("TELEGRAM_CHAT_ID")
    if configured:
        return str(configured)

    cached = read_json(CHAT_PATH, {})
    if cached.get("chat_id"):
        return str(cached["chat_id"])

    # First-run convenience: send /start to the bot, then this run discovers your chat.
    updates = await bot.get_updates(timeout=5, limit=100)
    for update in reversed(updates):
        chat = update.effective_chat
        if chat:
            chat_id = str(chat.id)
            write_json(CHAT_PATH, {"chat_id": chat_id})
            return chat_id
    return None


async def notify(bot: Bot, chat_id, item, source):
    price_text = f"{item['price']:,} ₽".replace(",", " ") if item["price"] else "не удалось распознать"
    message = (
        "🕵️ <b>AVITO HUNTER — HIDDEN GEMS</b>\n\n"
        f"<b>{html.escape(item['title'])}</b>\n"
        f"Цена: <b>{price_text}</b>\n"
        f"Релевантность: <b>{item['score']}/100</b>\n"
        f"Совпадения: {html.escape(', '.join(item['hits']))}\n"
        f"Источник: {html.escape(source)}\n"
    )
    if item["summary"]:
        message += f"\n{html.escape(item['summary'])}\n"
    if item["link"]:
        safe_link = html.escape(item["link"], quote=True)
        message += f'\n<a href="{safe_link}">Открыть объявление</a>'
    message += (
        "\n\n⚠️ Балл отражает совпадение с поисковыми словами. "
        "Он не подтверждает рыночную стоимость, оригинальность или состояние вещи."
    )
    await bot.send_message(chat_id=chat_id, text=message, parse_mode="HTML", disable_web_page_preview=False)


async def run_once():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("В GitHub Secrets не задан TELEGRAM_BOT_TOKEN.")

    config = read_json(CONFIG_PATH, DEFAULT_CONFIG)
    async with Bot(token=token) as bot:
        chat_id = await resolve_chat_id(bot)
        if not chat_id:
            log.error("Не найден chat_id. Открой бота в Telegram и отправь /start, затем запусти workflow ещё раз.")
            raise SystemExit(2)

        feeds = config.get("feeds", [])
        if not feeds:
            if not read_json(INIT_PATH, {}).get("message_sent"):
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "✅ Avito Hunter подключён к GitHub Actions. Проверка по расписанию настроена.\n\n"
                        "⚠️ Пока нет источников объявлений: в config.json список feeds пуст. "
                        "Поэтому поиск ещё не ведётся. Нужен разрешённый RSS/Atom-источник или официальный доступ к данным."
                    ),
                )
                write_json(INIT_PATH, {"message_sent": True})
            return

        seen = load_seen()
        sent = 0
        for feed_url in feeds:
            try:
                parsed = await asyncio.to_thread(feedparser.parse, feed_url)
                for entry in parsed.entries[:100]:
                    uid = str(getattr(entry, "id", "") or getattr(entry, "link", "") or getattr(entry, "title", ""))
                    if not uid or uid in seen:
                        continue
                    seen.add(uid)
                    item = analyze_entry(entry, config)
                    if item and sent < int(config.get("max_alerts_per_cycle", 20)):
                        await notify(bot, chat_id, item, urlparse(feed_url).netloc or "RSS/Atom")
                        sent += 1
                        await asyncio.sleep(0.25)
            except Exception:
                log.exception("Feed failed: %s", feed_url)
        save_seen(seen)
        log.info("Готово. Новых уведомлений: %s", sent)


if __name__ == "__main__":
    if "--once" not in sys.argv:
        raise SystemExit("Этот вариант запускается через GitHub Actions. Используй команду: python bot.py --once")
    asyncio.run(run_once())
