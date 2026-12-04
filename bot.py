#!/usr/bin/env python3
"""Telegram bot for live Tehran free-market currency prices.

Price source: Arzbin API (https://www.arzbin.com) as primary
(free tier, API key in ARZBIN_API_KEY), with the NerkhAra free API
(https://nerkhara.com/api) as automatic fallback.
- Arzbin terms: mention Arzbin as the data source near the value.
- NerkhAra terms: show the source name + link and the reading time.
- Rates regenerate every ~10 minutes; this bot caches for 5 minutes.

Run: set BOT_TOKEN env var (and ARZBIN_API_KEY for Arzbin), then `python bot.py`.
On Railway the bot also serves a tiny health endpoint on $PORT.
"""

import html
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("nerkhara-bot")

# Some sandboxes inject NO_PROXY entries (e.g. "[::1]") that httpx cannot
# parse into proxy patterns, which crashes its client at construction.
# The bot uses direct egress, so drop those two variables. Other proxy
# variables are left alone.
os.environ.pop("no_proxy", None)
os.environ.pop("NO_PROXY", None)

API_URL = "https://nerkhara.com/api/v1/latest.json"
SOURCE_URL = "https://nerkhara.com"
SOURCE_NAME = "نرخ‌آرا"
CACHE_TTL = 300  # seconds; sources regenerate every ~10 minutes
TEHRAN_OFFSET = timedelta(hours=3, minutes=30)

# Arzbin (primary source, free tier, Bearer API key in ARZBIN_API_KEY).
# Fiat rates response shape is documented; gold/crypto shapes are not,
# so those two are parsed defensively and fall back to NerkhAra items.
ARZBIN_BASE = "https://hub.arzbin.com"
ARZBIN_RATES_URL = f"{ARZBIN_BASE}/api/v1/market/rates"
ARZBIN_GOLD_URL = f"{ARZBIN_BASE}/api/v1/market/gold"
ARZBIN_CRYPTO_URL = f"{ARZBIN_BASE}/api/v1/market/crypto"
ARZBIN_SOURCE = ("ارزبین", "https://www.arzbin.com")
NERKHARA_SOURCE = ("نرخ‌آرا", "https://nerkhara.com")

FA_NAMES = {
    # Currencies
    "usd": "دلار آمریکا", "eur": "یورو", "gbp": "پوند انگلیس",
    "aed": "درهم امارات", "omr": "ریال عمان", "kwd": "دینار کویت",
    "bhd": "دینار بحرین", "qar": "ریال قطر", "sar": "ریال عربستان",
    "iqd": "دینار عراق", "try": "لیر ترکیه", "usdt": "تتر",
    "chf": "فرانک سوئیس", "cad": "دلار کانادا", "aud": "دلار استرالیا",
    "cny": "یوان چین", "jpy": "ین ژاپن", "afn": "افغانی افغانستان",
    "rub": "روبل روسیه", "inr": "روپیه هند", "pkr": "روپیه پاکستان",
    "myr": "رینگیت مالزی", "sgd": "دلار سنگاپور", "hkd": "دلار هنگ‌کنگ",
    "thb": "بات تایلند", "krw": "وون کره جنوبی", "azn": "منات آذربایجان",
    "amd": "درام ارمنستان", "gel": "لاری گرجستان", "tmt": "منات ترکمنستان",
    "kzt": "تنگه قزاقستان", "uzs": "سوم ازبکستان", "kgs": "سوم قرقیزستان",
    "tjs": "سومونی تاجیکستان", "dkk": "کرون دانمارک", "sek": "کرون سوئد",
    "nok": "کرون نروژ", "nzd": "دلار نیوزیلند", "brl": "رئال برزیل",
    "mxn": "پزو مکزیک", "zar": "راند آفریقای جنوبی", "uah": "گریونا اوکراین",
    "lbp": "پوند لبنان", "syp": "پوند سوریه", "idr": "روپیه اندونزی",
    # Gold & coin
    "gold-18k": "طلای ۱۸ عیار", "gold-24k": "طلای ۲۴ عیار",
    "gold-mesghal": "مثقال طلا", "coin-emami": "سکه امامی",
    "coin-bahar-azadi": "سکه بهار آزادی", "coin-half": "نیم‌سکه",
    "coin-quarter": "ربع‌سکه", "coin-gram": "سکه گرمی",
    # Metals & energy
    "xau": "انس طلا", "xag": "انس نقره", "xpt": "انس پلاتین",
    "xpd": "انس پالادیوم", "silver-999": "نقره ۹۹۹",
    "brent": "نفت برنت", "wti": "نفت وست تگزاس",
    "opec-basket": "سبد نفتی اوپک", "natural-gas": "گاز طبیعی",
    "brent-spot": "نفت برنت فیزیکی", "wti-spot": "نفت وست تگزاس فیزیکی",
    # Crypto
    "btc": "بیت‌کوین", "eth": "اتریوم", "sol": "سولانا", "xrp": "ریپل",
    "bnb": "BNB", "doge": "DOGE", "ada": "ADA", "trx": "TRX",
    "ton": "TON", "ltc": "LTC", "bch": "BCH", "dot": "پولکادات",
    "paxg": "پکس گلد",
}

# Complete list, grouped for display (popular first within each group).
GROUPS = [
    ("💱 ارزها", [
        "usd", "eur", "gbp", "aed", "omr", "kwd", "bhd", "qar", "sar",
        "iqd", "try", "usdt", "chf", "cad", "aud", "cny", "jpy", "afn",
        "rub", "inr", "pkr", "myr", "sgd", "hkd", "thb", "krw", "azn",
        "amd", "gel", "tmt", "kzt", "uzs", "kgs", "tjs", "dkk", "sek",
        "nok", "nzd", "brl", "mxn", "zar", "uah", "lbp", "syp", "idr",
    ]),
    ("🥇 طلا", ["gold-18k", "gold-24k", "gold-mesghal"]),
    ("🪙 سکه", [
        "coin-emami", "coin-bahar-azadi", "coin-half",
        "coin-quarter", "coin-gram",
    ]),
    ("⛏ فلزات", ["xau", "xag", "xpt", "xpd", "silver-999"]),
    ("🛢 انرژی", [
        "brent", "wti", "opec-basket", "natural-gas",
        "brent-spot", "wti-spot",
    ]),
    ("₿ رمزارز", [
        "btc", "eth", "sol", "xrp", "bnb", "doge", "ada",
        "trx", "ton", "ltc", "bch", "dot", "paxg",
    ]),
]
ALL_IDS = [cid for _title, ids in GROUPS for cid in ids]

# Button layout on /start: (label, callback data)
KEYBOARD = [
    [("دلار", "cur:usd"), ("یورو", "cur:eur")],
    [("پوند", "cur:gbp"), ("درهم", "cur:aed")],
    [("لیر", "cur:try"), ("تتر", "cur:usdt")],
    [("طلای ۱۸ عیار", "cur:gold-18k"), ("سکه امامی", "cur:coin-emami")],
    [("بیت‌کوین", "cur:btc"), ("ریال عمان", "cur:omr")],
    [("همهٔ قیمت‌ها", "all")],
]

# Plain-text names users may type: every Persian name and Latin id,
# plus a few short forms.
TEXT_ALIASES = {}
for _cid, _fa_name in FA_NAMES.items():
    TEXT_ALIASES[_fa_name.lower()] = _cid
    TEXT_ALIASES[_cid] = _cid
TEXT_ALIASES.update({
    "دلار": "usd", "dollar": "usd", "euro": "eur",
    "پوند": "gbp", "درهم": "aed", "عمان": "omr",
    "لیر": "try", "تتر": "usdt",
    "طلا": "gold-18k", "سکه": "coin-emami",
    "بیت کوین": "btc", "نفت": "brent", "نقره": "silver-999",
    "اتریوم": "eth", "سولانا": "sol",
    "ریال سعودی": "sar", "سعودی": "sar", "کویت": "kwd",
    "بحرین": "bhd", "قطر": "qar", "عراق": "iqd",
    "افغانی": "afn", "روبل": "rub", "یوان": "cny", "ین": "jpy",
    "وون": "krw", "درام": "amd", "لاری": "gel", "تنگه": "kzt",
    "رئال": "brl", "پزو": "mxn", "راند": "zar", "گریونا": "uah",
    "بات": "thb", "رینگیت": "myr", "فرانک": "chf",
})

FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(s: str) -> str:
    """Latin digits -> Persian digits, ',' -> '٬', '.' -> '٫'."""
    return str(s).replace(",", "٬").replace(".", "٫").translate(FA_DIGITS)


def format_price(item: dict) -> str:
    price = item.get("price")
    unit = item.get("unit")
    if price is None:
        return "—"
    if unit == "IRT":
        if abs(price) < 100:  # tiny rates (e.g. Lebanese pound) need decimals
            return f"{fa(f'{price:,.2f}')} تومان"
        return f"{fa(f'{round(price):,}')} تومان"
    if unit == "USD":
        return f"${fa(f'{price:,.2f}')}"
    if unit == "USDT":
        return f"{fa(f'{price:,.2f}')} تتر"
    return fa(str(price))


def format_change(pct) -> str:
    if pct is None:
        return ""
    arrow = "▲" if pct > 0 else ("▼" if pct < 0 else "•")
    sign = "+" if pct > 0 else ""
    return f"{arrow} {fa(f'{sign}{pct:.1f}')}٪"


def tehran_time(iso: str | None) -> str:
    """UTC ISO timestamp -> HH:MM in Tehran (UTC+3:30, no DST)."""
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone(TEHRAN_OFFSET))
    return fa(dt.strftime("%H:%M"))


_cache: dict = {"at": 0.0, "items": None, "generated_utc": None, "sources": []}


async def fetch_nerkhara(client: httpx.AsyncClient) -> tuple[dict, str | None]:
    """NerkhAra free API (no key). Returns ({id: item}, generated_utc)."""
    resp = await client.get(
        API_URL, headers={"User-Agent": "nerkhara-bot/1.0"}
    )
    resp.raise_for_status()
    data = resp.json()
    items = {it["id"]: it for it in data.get("items", [])}
    return items, data.get("generated_utc")


def _parse_arzbin_side(data, wanted: tuple[str, ...]) -> dict:
    """Best-effort parse of Arzbin gold/crypto responses (shape undocumented)."""
    out: dict = {}
    entries: list = []
    if isinstance(data, dict):
        entries = data.get("data") or data.get("items") or []
    elif isinstance(data, list):
        entries = data
    fa_name = {
        "gold-18k": "طلای ۱۸ عیار",
        "coin-emami": "سکه امامی",
        "btc": "بیت‌کوین",
    }
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code") or entry.get("id") or "").lower()
        name = str(entry.get("name") or "")
        price = None
        for key in ("sell", "price", "value", "price_toman", "toman"):
            if entry.get(key) is not None:
                price = entry.get(key)
                break
        if price is None:
            continue
        target = None
        if "gold-18k" in wanted and ("18" in code or "18" in name or "gold" in code):
            target = "gold-18k"
        elif "coin-emami" in wanted and (
            "emami" in code or "emami" in name or "coin" in code
        ):
            target = "coin-emami"
        elif "btc" in wanted and ("btc" in code or "bitcoin" in code):
            target = "btc"
        if not target:
            continue
        unit = "IRT"
        if target == "btc":
            # Crypto may be quoted in USD; use the magnitude as a heuristic
            # when no unit is given (BTC in USD is 5-6 figures, in تومان 12).
            unit_field = str(entry.get("unit") or entry.get("currency") or "").upper()
            if unit_field in ("IRT", "TOMAN", "IRR"):
                unit = "IRT"
            elif unit_field in ("USD", "$"):
                unit = "USD"
            else:
                unit = "IRT" if float(price) > 1_000_000 else "USD"
        change = entry.get("change_pct") or entry.get("change24h")
        out[target] = {
            "id": target,
            "name": {"fa": fa_name[target]},
            "price": float(price),
            "unit": unit,
            "change_pct": change,
            "low_24h": None,
            "high_24h": None,
        }
    return out


async def fetch_arzbin(
    client: httpx.AsyncClient, api_key: str
) -> tuple[dict, str | None]:
    """Arzbin API (Bearer key). Returns ({id: item}, generated_utc)."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "nerkhara-bot/1.0",
    }
    items: dict = {}
    generated = None
    # Fiat rates (documented shape: data[].code/buy/sell/updatedAt).
    resp = await client.get(ARZBIN_RATES_URL, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    for entry in data.get("data", []) or []:
        code = str(entry.get("code", "")).lower()
        sell = entry.get("sell")
        if not code or sell is None:
            continue
        items[code] = {
            "id": code,
            "name": {"fa": FA_NAMES.get(code, entry.get("name") or code.upper())},
            "price": float(sell),
            "unit": "IRT",
            "change_pct": None,
            "low_24h": None,
            "high_24h": None,
        }
        ts = entry.get("updatedAt")
        if ts and (generated is None or ts > generated):
            generated = ts
    if not items:
        raise ValueError("Arzbin returned no usable fiat rates")
    # Gold + crypto: shapes undocumented; parse defensively, skip on failure.
    for url, wanted in (
        (ARZBIN_GOLD_URL, ("gold-18k", "coin-emami")),
        (ARZBIN_CRYPTO_URL, ("btc",)),
    ):
        try:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            items.update(_parse_arzbin_side(resp.json(), wanted))
        except Exception as exc:  # noqa: BLE001
            log.warning("Arzbin %s fetch failed: %s", url, exc)
    return items, generated


async def fetch_latest() -> tuple[dict, str | None, list[tuple[str, str]]]:
    """Return ({id: item}, generated_utc, [(source_name, source_url)]).

    Both sources are merged for the complete list: Arzbin prices win
    where Arzbin has the item, NerkhAra fills everything else. Either
    source alone still works if the other fails. Cached for CACHE_TTL.
    """
    now = time.time()
    if _cache["items"] is not None and now - _cache["at"] < CACHE_TTL:
        return _cache["items"], _cache["generated_utc"], _cache["sources"]
    api_key = os.environ.get("ARZBIN_API_KEY", "").strip()
    arzbin_items, arzbin_generated = None, None
    nk_items, nk_generated = None, None
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        if api_key:
            try:
                arzbin_items, arzbin_generated = await fetch_arzbin(client, api_key)
            except Exception as exc:  # noqa: BLE001
                log.warning("Arzbin fetch failed: %s", exc)
        try:
            nk_items, nk_generated = await fetch_nerkhara(client)
        except Exception as exc:  # noqa: BLE001
            log.warning("NerkhAra fetch failed: %s", exc)
    if arzbin_items is None and nk_items is None:
        raise RuntimeError("both price sources failed")
    items = dict(nk_items or {})
    items.update(arzbin_items or {})  # Arzbin wins where it has the item
    sources = []
    if arzbin_items is not None:
        sources.append(ARZBIN_SOURCE)
    if nk_items is not None:
        sources.append(NERKHARA_SOURCE)
    generated = arzbin_generated or nk_generated
    _cache.update(
        {"at": now, "items": items, "generated_utc": generated, "sources": sources}
    )
    return items, generated, sources


def footer(updated_utc: str | None, sources: list[tuple[str, str]]) -> str:
    when = tehran_time(updated_utc)
    src = "، ".join(
        f"<a href=\"{url}\">{name}</a>" for name, url in sources
    ) or "—"
    return (
        f"آخرین به‌روزرسانی: {when} به وقت تهران\n"
        f"منبع: {src}"
    )


def display_name(item: dict) -> str:
    """Clean Persian name: our FA_NAMES first, then the source's name."""
    cid = item.get("id", "")
    return FA_NAMES.get(cid) or item.get("name", {}).get("fa") or cid


def format_single(
    item: dict, updated_utc: str | None, sources: list[tuple[str, str]]
) -> str:
    name = display_name(item)
    lines = [
        f"<b>{html.escape(name)}</b>",
        f"قیمت: {format_price(item)}",
    ]
    change = format_change(item.get("change_pct"))
    if change:
        lines.append(f"تغییر ۲۴ ساعته: {change}")
    low, high = item.get("low_24h"), item.get("high_24h")
    unit = item.get("unit")
    if low is not None and high is not None:
        if unit == "IRT":
            lines.append(
                f"کمترین ۲۴ ساعت: {fa(f'{round(low):,}')} تومان"
            )
            lines.append(
                f"بیشترین ۲۴ ساعت: {fa(f'{round(high):,}')} تومان"
            )
    lines.append("")
    lines.append(footer(updated_utc, sources))
    return "\n".join(lines)


def format_all(
    items: dict, updated_utc: str | None, sources: list[tuple[str, str]]
) -> str:
    """The complete list, grouped: currencies, gold, coin, metals,
    energy, crypto. Items missing from both sources are skipped."""
    lines = ["<b>قیمت لحظه‌ای — بازار آزاد تهران</b>"]
    for title, ids in GROUPS:
        group_lines = []
        for cid in ids:
            item = items.get(cid)
            if not item:
                continue
            change = format_change(item.get("change_pct"))
            line = f"{html.escape(display_name(item))}: {format_price(item)}"
            if change:
                line += f" ({change})"
            group_lines.append(line)
        if group_lines:
            lines.append("")
            lines.append(f"<b>{title}</b>")
            lines.extend(group_lines)
    lines.append("")
    lines.append(footer(updated_utc, sources))
    return "\n".join(lines)


def main_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=data) for label, data in row]
        for row in KEYBOARD
    ]
    return InlineKeyboardMarkup(rows)


WELCOME = (
    "سلام! 👋\n"
    "ربات قیمت لحظه‌ای ارز — بازار آزاد تهران.\n\n"
    "یک ارز را انتخاب کن یا بنویس؛ مثلاً «دلار» یا «یورو».\n"
    "دستورها: /price برای لیست کامل قیمت‌ها، /usd و /omr و /gold برای تک‌نرخ."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME, reply_markup=main_keyboard())


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        items, generated, sources = await fetch_latest()
    except Exception as exc:  # noqa: BLE001
        log.exception("fetch failed: %s", exc)
        await update.message.reply_text(
            "فعلاً نتوانستم قیمت بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."
        )
        return
    await update.message.reply_text(
        format_all(items, generated, sources),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


def _single_handler(currency_id: str):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            items, generated, sources = await fetch_latest()
        except Exception as exc:  # noqa: BLE001
            log.exception("fetch failed: %s", exc)
            await update.message.reply_text(
                "فعلاً نتوانستم قیمت بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."
            )
            return
        item = items.get(currency_id)
        if not item:
            await update.message.reply_text("این نرخ فعلاً در دسترس نیست.")
            return
        await update.message.reply_text(
            format_single(item, generated, sources),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )

    return handler


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        items, generated, sources = await fetch_latest()
    except Exception as exc:  # noqa: BLE001
        log.exception("fetch failed: %s", exc)
        await query.edit_message_text(
            "فعلاً نتوانستم قیمت بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."
        )
        return
    data = query.data or ""
    if data == "all":
        text = format_all(items, generated, sources)
    elif data.startswith("cur:"):
        item = items.get(data[4:])
        if not item:
            await query.edit_message_text("این نرخ فعلاً در دسترس نیست.")
            return
        text = format_single(item, generated, sources)
    else:
        return
    await query.edit_message_text(
        text, parse_mode=ParseMode.HTML, reply_markup=main_keyboard()
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip().lower()
    currency_id = TEXT_ALIASES.get(text)
    if not currency_id:
        await update.message.reply_text(
            "متوجه نشدم؛ یک ارز را از دکمه‌ها انتخاب کن یا /price را بزن.",
            reply_markup=main_keyboard(),
        )
        return
    await _single_handler(currency_id)(update, context)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # noqa: D102
        pass


def start_health_server() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server listening on %s", port)


def main() -> None:
    start_health_server()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        log.warning(
            "BOT_TOKEN is not set; running health server only. "
            "Set BOT_TOKEN and redeploy."
        )
        while True:
            time.sleep(60)

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("all", price_cmd))
    # A command for every rate whose id is a valid Telegram command
    # (e.g. /usd, /omr, /sar, /eth), plus /gold and /coin shortcuts.
    for cid in ALL_IDS:
        if cid.replace("_", "").isalnum() and cid.islower():
            app.add_handler(CommandHandler(cid, _single_handler(cid)))
    app.add_handler(CommandHandler("gold", _single_handler("gold-18k")))
    app.add_handler(CommandHandler("coin", _single_handler("coin-emami")))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("Bot starting (polling)...")
    app.run_polling()


if __name__ == "__main__":
    main()
