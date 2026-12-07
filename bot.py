import asyncio
import html
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import feedparser
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
CONFIG_PATH = Path("config.json")
SEEN_PATH = DATA_DIR / "seen.json"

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
        path.write_text(json.dumps(default, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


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
    # Relevance heuristic only; not a market-price or authenticity estimate.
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
    SEEN_PATH.write_text(json.dumps(list(seen)[-10000:], ensure_ascii=False), encoding="utf-8")


async def notify(bot, chat_id, item, source):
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


async def poll_sources(app):
    config = read_json(CONFIG_PATH, DEFAULT_CONFIG)
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not chat_id:
        log.warning("TELEGRAM_CHAT_ID is not set; skipping polling")
        return

    seen = load_seen()
    sent = 0
    for feed_url in config.get("feeds", []):
        try:
            parsed = await asyncio.to_thread(feedparser.parse, feed_url)
            for entry in parsed.entries[:100]:
                uid = str(getattr(entry, "id", "") or getattr(entry, "link", "") or getattr(entry, "title", ""))
                if not uid or uid in seen:
                    continue
                seen.add(uid)
                item = analyze_entry(entry, config)
                if item and sent < int(config.get("max_alerts_per_cycle", 20)):
                    await notify(app.bot, chat_id, item, urlparse(feed_url).netloc or "RSS/Atom")
                    sent += 1
                    await asyncio.sleep(0.25)
        except Exception:
            log.exception("Feed failed: %s", feed_url)

    save_seen(seen)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Я Avito Hunter — режим HIDDEN GEMS. Ищу винтажные, архивные и необычные вещи "
        "по подключённым RSS/Atom-источникам.\nКоманды: /status, /help."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Я ищу только недооценённые винтажные и необычные вещи: материалы, эпохи, архивные "
        "коллекции и редкие маркировки.\n\n"
        "Для работы нужны разрешённые RSS/Atom-источники. Обычная страница поиска Avito "
        "не является RSS-лентой; не добавляй её в config.json."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = read_json(CONFIG_PATH, DEFAULT_CONFIG)
    await update.message.reply_text(
        f"Режим: HIDDEN GEMS\n"
        f"Источников: {len(config.get('feeds', []))}\n"
        f"Интервал: {config.get('poll_minutes', 15)} минут\n"
        f"Ключевых слов: {len(config.get('hidden_gems_keywords', []))}"
    )


async def chat_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram chat ID: {update.effective_chat.id}")


async def post_init(app):
    config = read_json(CONFIG_PATH, DEFAULT_CONFIG)
    interval = max(5, int(config.get("poll_minutes", 15))) * 60
    app.job_queue.run_repeating(
        lambda context: asyncio.create_task(poll_sources(app)),
        interval=interval,
        first=5,
    )


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN environment variable.")
    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("id", chat_id_command))
    app.run_polling()


if __name__ == "__main__":
    main()
