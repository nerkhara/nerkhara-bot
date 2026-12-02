#!/usr/bin/env python3
"""Telegram bot for live Tehran free-market currency prices + daily car prices.

Price sources:
- Currency: NerkhAra free API (https://nerkhara.com/api)
  Free, no API key, no signup, commercial use allowed.
  Terms: show the source name + link and the reading time with the numbers.
  Rates regenerate every 10 minutes; this bot caches for 5 minutes.
- Cars: Hamrah Mechanic (https://www.hamrah-mechanic.com) daily price list,
  read the same way the site's own pages do (Next.js page data, no key, no
  login). Unofficial: the site's endpoints are undocumented and can change,
  so the bot caches aggressively and logs failures clearly.
  Personal, non-commercial use only. Source shown with every answer.

Run: set BOT_TOKEN env var, then `python bot.py`.
On Railway the bot also serves a tiny health endpoint on $PORT.
"""

import html
import logging
import os
import re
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
CACHE_TTL = 300  # seconds; NerkhAra regenerates every 10 minutes
TEHRAN_OFFSET = timedelta(hours=3, minutes=30)

# Curated order for /price
MAIN_IDS = [
    "usd", "eur", "gbp", "aed", "try", "usdt",
    "chf", "cad", "cny", "jpy",
    "gold-18k", "coin-emami", "btc",
]

# Button layout on /start: (label, callback data)
KEYBOARD = [
    [("دلار", "cur:usd"), ("یورو", "cur:eur")],
    [("پوند", "cur:gbp"), ("درهم", "cur:aed")],
    [("لیر", "cur:try"), ("تتر", "cur:usdt")],
    [("طلای ۱۸ عیار", "cur:gold-18k"), ("سکه امامی", "cur:coin-emami")],
    [("بیت‌کوین", "cur:btc")],
    [("همهٔ قیمت‌ها", "all")],
]

# Plain-text names users may type
TEXT_ALIASES = {
    "دلار": "usd", "usd": "usd", "dollar": "usd",
    "یورو": "eur", "eur": "eur", "euro": "eur",
    "پوند": "gbp", "gbp": "gbp",
    "درهم": "aed", "aed": "aed",
    "لیر": "try", "try": "try",
    "تتر": "usdt", "usdt": "usdt",
    "طلا": "gold-18k", "طلای ۱۸ عیار": "gold-18k",
    "سکه": "coin-emami", "سکه امامی": "coin-emami",
    "بیت کوین": "btc", "بیت‌کوین": "btc", "btc": "btc",
}

# --- Car prices (Hamrah Mechanic, unofficial public page data) -------------
HM_SITE = "https://www.hamrah-mechanic.com"
HM_SOURCE_NAME = "همراه مکانیک"
HM_CACHE_TTL = 300      # seconds; car prices change at most daily
HM_BRANDS_TTL = 3600    # seconds; the brand list almost never changes
HM_BUILD_TTL = 3600     # seconds; Next.js buildId changes on site deploys

# Popular brands shown on /car, matched by Persian name against the site's
# own live brand list (so the slugs are always right). Anything missing
# from the live list is skipped silently.
CURATED_BRANDS = [
    "ایران خودرو", "سایپا", "کرمان موتور", "مدیران خودرو",
    "بهمن موتور", "فردا موتورز", "چانگان", "تیگو",
]

# Browser-like headers for the site's own page-data calls. If the site ever
# starts answering 403 to plain httpx, the fix is curl-cffi Chrome
# impersonation (the hamrah-mechanic-mcp project uses it); the logs will
# show the status code, so a break is visible instead of silent.
HM_PAGE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,image/apng,*/*;q=0.8,"
    "application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}
HM_DATA_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
    "Referer": HM_SITE + "/",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "x-nextjs-data": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}

_hm_build: dict = {"at": 0.0, "id": None}
_hm_cache: dict = {}  # key -> (at, value)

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
        return f"{fa(f'{round(price):,}')} تومان"
    if unit == "USD":
        return f"${fa(f'{price:,.2f}')}"
    if unit == "USDT":
        return f"{fa(f'{price:,.2f}')} تتر"
    return fa(str(price))


def format_toman(value) -> str:
    """A Hamrah Mechanic price (Toman) -> Persian formatted text."""
    if value is None:
        return "—"
    try:
        return f"{fa(f'{round(float(value)):,}')} تومان"
    except (TypeError, ValueError):
        return "—"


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


_cache: dict = {"at": 0.0, "items": None, "generated_utc": None}


async def fetch_latest() -> tuple[dict, str | None]:
    """Return ({id: item}, generated_utc), cached for CACHE_TTL seconds."""
    now = time.time()
    if _cache["items"] is not None and now - _cache["at"] < CACHE_TTL:
        return _cache["items"], _cache["generated_utc"]
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        resp = await client.get(
            API_URL, headers={"User-Agent": "nerkhara-bot/1.0"}
        )
        resp.raise_for_status()
        data = resp.json()
    items = {it["id"]: it for it in data.get("items", [])}
    _cache.update(
        {"at": now, "items": items, "generated_utc": data.get("generated_utc")}
    )
    return items, data.get("generated_utc")


async def hm_build_id(client: httpx.AsyncClient) -> str:
    """Next.js buildId, read from the home page and kept for an hour."""
    now = time.time()
    if _hm_build["id"] and now - _hm_build["at"] < HM_BUILD_TTL:
        return _hm_build["id"]
    log.info("hm: fetching buildId from home page")
    resp = await client.get(HM_SITE + "/", headers=HM_PAGE_HEADERS)
    resp.raise_for_status()
    m = re.search(rb'"buildId":"([^"]+)"', resp.content)
    if not m:
        raise RuntimeError("hamrah-mechanic: buildId not found on home page")
    _hm_build.update({"at": now, "id": m.group(1).decode()})
    log.info("hm: buildId %s", _hm_build["id"])
    return _hm_build["id"]


async def hm_next_data(page: str) -> dict:
    """The `pageProps` a site page renders from, e.g. 'carprice/saipa'.

    Cached briefly; a 404 refreshes the buildId once and retries, since a
    new site deploy changes it.
    """
    now = time.time()
    hit = _hm_cache.get(page)
    if hit and now - hit[0] < HM_CACHE_TTL:
        return hit[1]
    async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
        build = await hm_build_id(client)
        props: dict = {}
        for attempt in (0, 1):
            url = f"{HM_SITE}/_next/data/{build}/{page}.json"
            resp = await client.get(url, headers=HM_DATA_HEADERS)
            if resp.status_code == 404 and attempt == 0:
                log.info("hm: 404 for %s, refreshing buildId", page)
                _hm_build.update({"at": 0.0, "id": None})
                build = await hm_build_id(client)
                continue
            if resp.status_code != 200:
                log.warning("hm: %s -> HTTP %s", page, resp.status_code)
            resp.raise_for_status()
            props = resp.json().get("pageProps", {})
            break
    _hm_cache[page] = (now, props)
    return props


async def hm_brands() -> list[dict]:
    """[{slug, name}] from the site's own brand list, cached for an hour."""
    now = time.time()
    hit = _hm_cache.get("brands")
    if hit and now - hit[0] < HM_BRANDS_TTL:
        return hit[1]
    props = await hm_next_data("cars-for-sale")
    brands = [
        {
            "slug": b["brandEnglishName"],
            "name": (b.get("brandName") or "").strip(),
        }
        for b in props.get("brands", [])
    ]
    _hm_cache["brands"] = (now, brands)
    log.info("hm: %d brands", len(brands))
    return brands


async def hm_brand_prices(slug: str) -> dict:
    """One brand's models with min/max market prices."""
    props = await hm_next_data(f"carprice/{slug}")
    return {
        "name": (props.get("brandHeader") or {}).get("brandName") or slug,
        "updated": (props.get("modelPriceList") or {}).get("lastUpdateTime"),
        "models": props.get("modelsCardList", []),
    }


async def hm_model_prices(brand: str, model: str) -> dict:
    """One model's trims per year with market prices."""
    props = await hm_next_data(f"carprice/{brand}/{model}")
    pl = props.get("yearsPriceList", {})
    return {
        "name": (props.get("modelDetail") or {}).get("nickName") or model,
        "updated": pl.get("lastUpdateTime"),
        "rows": pl.get("carPriceOtherYearsDetails", []),
    }


def car_footer(updated) -> str:
    lines = []
    if updated:
        lines.append(f"آخرین به‌روزرسانی: {fa(str(updated))}")
    lines.append(
        f"منبع: <a href=\"{HM_SITE}\">{HM_SOURCE_NAME}</a>"
    )
    return "\n".join(lines)


def format_car_brand(data: dict) -> str:
    lines = [f"<b>{html.escape(str(data['name']))} — قیمت روز خودرو</b>", ""]
    models = data.get("models", [])[:25]
    if not models:
        lines.append("برای این برند قیمتی ثبت نشده است.")
    for c in models:
        name = c.get("carName") or c.get("modelEnglishName") or ""
        lo, hi = c.get("minPrice"), c.get("maxPrice")
        if lo is not None and hi is not None and lo != hi:
            price = f"{format_toman(lo)} تا {format_toman(hi)}"
        else:
            price = format_toman(lo if lo is not None else hi)
        years = ""
        if c.get("minYear") and c.get("maxYear"):
            years = f" ({fa(c['minYear'])}–{fa(c['maxYear'])})"
        lines.append(f"{html.escape(str(name))}: {price}{years}")
    if len(data.get("models", [])) > 25:
        lines.append(f"…و {fa(len(data['models']) - 25)} مدل دیگر")
    lines.append("")
    lines.append(car_footer(data.get("updated")))
    return "\n".join(lines)


def format_car_model(data: dict) -> str:
    lines = [f"<b>{html.escape(str(data['name']))}</b>", ""]
    rows = data.get("rows", [])[:20]
    if not rows:
        lines.append("برای این مدل قیمتی ثبت نشده است.")
    for r in rows:
        name = r.get("carTypeName") or r.get("modelName") or ""
        year = r.get("carYear")
        label = html.escape(str(name))
        if year:
            label += f" {fa(year)}"
        lines.append(f"{label}: {format_toman(r.get('marketPrice'))}")
    if len(data.get("rows", [])) > 20:
        lines.append(f"…و {fa(len(data['rows']) - 20)} تیپ دیگر")
    lines.append("")
    lines.append(car_footer(data.get("updated")))
    return "\n".join(lines)


def car_brand_keyboard(brands: list[dict]) -> InlineKeyboardMarkup:
    """Buttons for the popular brands, matched against the live list."""
    picked: list[dict] = []
    for want in CURATED_BRANDS:
        for b in brands:
            if want in b["name"] or b["name"] in want:
                if b not in picked:
                    picked.append(b)
                break
    if len(picked) < 3:  # live names differ from the curated ones; show first 8
        picked = brands[:8]
    rows = []
    for i in range(0, len(picked), 2):
        rows.append(
            [
                InlineKeyboardButton(b["name"], callback_data=f"carbrand:{b['slug']}")
                for b in picked[i:i + 2]
            ]
        )
    return InlineKeyboardMarkup(rows)


def car_model_keyboard(brand_slug: str, models: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for c in models[:25]:
        slug = c.get("modelEnglishName")
        name = c.get("carName") or slug or ""
        if not slug:
            continue
        rows.append(
            [
                InlineKeyboardButton(
                    str(name), callback_data=f"carmodel:{brand_slug}:{slug}"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("◀ برگشت به برندها", callback_data="car:menu")]
    )
    return InlineKeyboardMarkup(rows)


def footer(updated_utc: str | None) -> str:
    when = tehran_time(updated_utc)
    return (
        f"آخرین به‌روزرسانی: {when} به وقت تهران\n"
        f"منبع: <a href=\"{SOURCE_URL}\">{SOURCE_NAME}</a>"
    )


def format_single(item: dict, updated_utc: str | None) -> str:
    name = item.get("name", {}).get("fa") or item.get("id", "")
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
    lines.append(footer(updated_utc))
    return "\n".join(lines)


def format_all(items: dict, updated_utc: str | None) -> str:
    lines = ["<b>قیمت لحظه‌ای ارز — بازار آزاد تهران</b>", ""]
    for cid in MAIN_IDS:
        item = items.get(cid)
        if not item:
            continue
        name = item.get("name", {}).get("fa") or cid
        change = format_change(item.get("change_pct"))
        line = f"{html.escape(name)}: {format_price(item)}"
        if change:
            line += f" ({change})"
        lines.append(line)
    lines.append("")
    lines.append(footer(updated_utc))
    return "\n".join(lines)


def main_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=data) for label, data in row]
        for row in KEYBOARD
    ]
    rows.append(
        [InlineKeyboardButton("🚗 قیمت روز خودرو", callback_data="car:menu")]
    )
    return InlineKeyboardMarkup(rows)


WELCOME = (
    "سلام! 👋\n"
    "ربات قیمت لحظه‌ای ارز — بازار آزاد تهران — و قیمت روز خودرو.\n\n"
    "یک ارز را انتخاب کن یا بنویس؛ مثلاً «دلار» یا «یورو».\n"
    "دستورها: /price برای همهٔ قیمت‌ها، /usd و /eur و /gold برای تک‌نرخ.\n"
    "برای خودرو: /car را بزن یا دکمهٔ «قیمت روز خودرو» را انتخاب کن."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME, reply_markup=main_keyboard())


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        items, generated = await fetch_latest()
    except Exception as exc:  # noqa: BLE001
        log.exception("fetch failed: %s", exc)
        await update.message.reply_text(
            "فعلاً نتوانستم قیمت بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."
        )
        return
    await update.message.reply_text(
        format_all(items, generated),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


def _single_handler(currency_id: str):
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            items, generated = await fetch_latest()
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
            format_single(item, generated),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )

    return handler


CAR_FAIL = "فعلاً نتوانستم قیمت خودرو بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."


async def car_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        brands = await hm_brands()
    except Exception as exc:  # noqa: BLE001
        log.exception("car brands fetch failed: %s", exc)
        await update.message.reply_text(CAR_FAIL)
        return
    if not brands:
        await update.message.reply_text(CAR_FAIL)
        return
    await update.message.reply_text(
        "<b>🚗 قیمت روز خودرو</b>\nیک برند را انتخاب کن:",
        parse_mode=ParseMode.HTML,
        reply_markup=car_brand_keyboard(brands),
    )


async def on_car_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    try:
        if data == "car:menu":
            brands = await hm_brands()
            if not brands:
                raise RuntimeError("empty brand list")
            await query.edit_message_text(
                "<b>🚗 قیمت روز خودرو</b>\nیک برند را انتخاب کن:",
                parse_mode=ParseMode.HTML,
                reply_markup=car_brand_keyboard(brands),
            )
            return
        if data.startswith("carbrand:"):
            slug = data[len("carbrand:"):]
            info = await hm_brand_prices(slug)
            await query.edit_message_text(
                format_car_brand(info),
                parse_mode=ParseMode.HTML,
                reply_markup=car_model_keyboard(slug, info.get("models", [])),
            )
            return
        if data.startswith("carmodel:"):
            _, brand, model = data.split(":", 2)
            info = await hm_model_prices(brand, model)
            back = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "◀ برگشت به مدل‌ها",
                            callback_data=f"carbrand:{brand}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "◀ برگشت به برندها", callback_data="car:menu"
                        )
                    ],
                ]
            )
            await query.edit_message_text(
                format_car_model(info),
                parse_mode=ParseMode.HTML,
                reply_markup=back,
            )
            return
    except Exception as exc:  # noqa: BLE001
        log.exception("car button failed (%s): %s", data, exc)
        try:
            await query.edit_message_text(
                CAR_FAIL,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "◀ برگشت به برندها", callback_data="car:menu"
                            )
                        ]
                    ]
                ),
            )
        except Exception:  # noqa: BLE001
            pass


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        items, generated = await fetch_latest()
    except Exception as exc:  # noqa: BLE001
        log.exception("fetch failed: %s", exc)
        await query.edit_message_text(
            "فعلاً نتوانستم قیمت بگیرم؛ چند دقیقه دیگر دوباره امتحان کن."
        )
        return
    data = query.data or ""
    if data == "all":
        text = format_all(items, generated)
    elif data.startswith("cur:"):
        item = items.get(data[4:])
        if not item:
            await query.edit_message_text("این نرخ فعلاً در دسترس نیست.")
            return
        text = format_single(item, generated)
    else:
        return
    await query.edit_message_text(
        text, parse_mode=ParseMode.HTML, reply_markup=main_keyboard()
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip().lower()
    if text in ("خودرو", "قیمت خودرو", "ماشین", "car", "khodro"):
        await car_cmd(update, context)
        return
    currency_id = TEXT_ALIASES.get(text)
    if not currency_id:
        await update.message.reply_text(
            "متوجه نشدم؛ یک ارز را از دکمه‌ها انتخاب کن، /price را بزن "
            "یا برای خودرو /car را بزن.",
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
    for cmd in ("usd", "eur", "gbp", "aed", "try", "usdt", "chf", "cad", "cny",
                "jpy", "gold", "coin", "btc"):
        cid = {"gold": "gold-18k", "coin": "coin-emami"}.get(cmd, cmd)
        app.add_handler(CommandHandler(cmd, _single_handler(cid)))
    app.add_handler(CommandHandler("car", car_cmd))
    app.add_handler(CommandHandler("khodro", car_cmd))
    # Car callbacks first: the generic handler below would otherwise try a
    # currency fetch for them.
    app.add_handler(CallbackQueryHandler(on_car_button, pattern=r"^car"))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("Bot starting (polling)...")
    app.run_polling()


if __name__ == "__main__":
    main()
