import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import uuid
from contextlib import closing
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID") or 0)
# Адрес Mini App (https). Пока пусто — бот работает только с каталогом в чате.
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "").strip()
# Ссылка на Telegram-канал, например https://t.me/mychannel (пусто — кнопки не будет)
CHANNEL_URL = (os.getenv("CHANNEL_URL") or "").strip()
# Username менеджера без @, например manager_name (пусто — кнопки не будет)
MANAGER_USERNAME = (os.getenv("MANAGER_USERNAME") or "").strip().lstrip("@")

# Порт локального HTTP-сервера для заказов из Mini App (наружу его открывает Caddy/nginx по HTTPS)
API_PORT = int(os.getenv("API_PORT") or 8081)
_u = urlsplit(WEBAPP_URL)
# Откуда браузер имеет право слать заказы: адрес витрины без пути
API_ALLOWED_ORIGIN = f"{_u.scheme}://{_u.netloc}" if _u.scheme and _u.netloc else ""

BASE_DIR = Path(__file__).parent
# Один общий каталог для бота и для Mini App
CATALOG_PATH = BASE_DIR / "webapp" / "catalog.json"

DEFAULT_WELCOME = (
    "<b>Добро пожаловать в {shop_name}!</b>\n\n"
    "Подписки PlayStation в одном месте:\n\n"
    "• Выбирайте PS Plus Essential, Extra, Deluxe и EA Play\n"
    "• Игры PlayStation и пополнение кошелька PSN (Украина)\n"
    "• Сроки: 1, 3 и 12 месяцев, цены в рублях\n"
    "• Оформите заказ, и менеджер поможет с оплатой и активацией\n"
    "• Остались вопросы? Нажмите «Поддержка»"
)

dp = Dispatcher()


# ---------- Каталог ----------

def load_catalog() -> dict:
    """Читаем каталог при каждом запросе: правки цен работают без перезапуска.

    Приводим новый формат (tiers/periods) к виду «разделы → товары → варианты»,
    с которым работают экраны чата.
    """
    with CATALOG_PATH.open(encoding="utf-8") as f:
        raw = json.load(f)
    period_titles = {p["id"]: p["title"] for p in raw["periods"]}
    products = []
    for t in raw["tiers"]:
        options = [
            {"id": pid, "title": period_titles[pid], "price": price}
            for pid, price in t["prices"].items()
            if pid in period_titles
        ]
        products.append(
            {
                "id": t["id"],
                "title": t["title"],
                "description": t.get("short", ""),
                "options": options,
            }
        )
    # Игры: отдельный список, в чатовые экраны не попадает, нужен для заказов из корзины
    games = [
        {
            "id": g["id"],
            "title": g["title"],
            "description": g.get("desc", ""),
            "options": [{"id": "g", "title": "Игра", "price": int(g["price"])}],
        }
        for g in raw.get("games", [])
    ]
    return {
        "shop_name": raw["shop_name"],
        "games": games,
        "welcome_text": raw.get("welcome_text") or DEFAULT_WELCOME,
        "currency": raw["currency"],
        "ua_account_fee": int(raw.get("ua_account_fee", 80)),
        "uah_rate": float(raw.get("uah_rate", 5)),
        "uah_min": int(raw.get("uah_min", 200)),
        "uah_max": int(raw.get("uah_max", 50000)),
        "categories": [{"id": "psplus", "title": "🎮 PlayStation Plus", "products": products}],
    }


def find_category(catalog: dict, cat_id: str) -> dict | None:
    return next((c for c in catalog["categories"] if c["id"] == cat_id), None)


def find_product(category: dict, prod_id: str) -> dict | None:
    return next((p for p in category["products"] if p["id"] == prod_id), None)


def find_option(product: dict, opt_id: str) -> dict | None:
    return next((o for o in product["options"] if o["id"] == opt_id), None)


def money(catalog: dict, value) -> str:
    return f"{value:,}".replace(",", " ") + f" {catalog['currency']}"


# ---------- Экраны чата ----------

def main_menu(catalog: dict) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    for cat in catalog["categories"]:
        kb.button(text=cat["title"], callback_data=f"cat:{cat['id']}")
    kb.adjust(1)
    text = f"<b>{html.escape(catalog['shop_name'])}</b>\n\nВыберите раздел:"
    return text, kb.as_markup()


def category_screen(catalog: dict, category: dict) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    for p in category["products"]:
        kb.button(text=p["title"], callback_data=f"prod:{category['id']}:{p['id']}")
    kb.button(text="⬅️ Назад", callback_data="menu")
    kb.adjust(1)
    return f"<b>{html.escape(category['title'])}</b>\n\nВыберите товар:", kb.as_markup()


def product_screen(catalog: dict, category: dict, product: dict) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    for o in product["options"]:
        kb.button(
            text=f"{o['title']} — {money(catalog, o['price'])}",
            callback_data=f"buy:{category['id']}:{product['id']}:{o['id']}",
        )
    kb.button(text="⬅️ Назад", callback_data=f"cat:{category['id']}")
    kb.adjust(1)
    text = (
        f"<b>{html.escape(product['title'])}</b>\n"
        f"{html.escape(product['description'])}\n\n"
        "Выберите срок:"
    )
    return text, kb.as_markup()


def confirm_screen(
    catalog: dict, category: dict, product: dict, option: dict
) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    kb.button(
        text="✅ Оформить заявку",
        callback_data=f"order:{category['id']}:{product['id']}:{option['id']}",
    )
    kb.button(text="⬅️ Назад", callback_data=f"prod:{category['id']}:{product['id']}")
    kb.adjust(1)
    text = (
        "<b>Ваш выбор</b>\n"
        f"{html.escape(product['title'])} — {html.escape(option['title'])}\n"
        f"Цена: <b>{money(catalog, option['price'])}</b>\n\n"
        "Нажмите «Оформить заявку», и мы свяжемся с вами для оплаты."
    )
    return text, kb.as_markup()


async def show(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass  # сообщение не изменилось — игнорируем
    await callback.answer()


ORDER_COUNTER_FILE = BASE_DIR / "order_counter.txt"


def next_order_number() -> int:
    """Сквозной номер заявки: хранится в файле рядом с ботом."""
    try:
        number = int(ORDER_COUNTER_FILE.read_text().strip()) + 1
    except (FileNotFoundError, ValueError):
        number = 1
    try:
        ORDER_COUNTER_FILE.write_text(str(number))
    except OSError:
        logging.exception("Не удалось сохранить номер заявки")
    return number


async def send_admin_order(bot: Bot, user: User, source: str, lines: list[str], total: str) -> None:
    """Шлём администратору заявку (одна или несколько позиций) с номером, временем и кнопкой."""
    if not ADMIN_ID:
        raise RuntimeError("ADMIN_ID is not configured")
    number, now = save_new_order(user.id, lines, total)
    name = html.escape(user.full_name)
    username = f"@{user.username}" if user.username else "нет username"
    text = (
        f"🛒 <b>Новая заявка №{number}</b>\n"
        f"Время: {now} (МСК)\n"
        f"Откуда: {source}\n"
        + "\n".join(lines)
        + f"\nИтого: <b>{total}</b>\n"
        f"Клиент: <a href=\"tg://user?id={user.id}\">{name}</a> ({username})\n"
        f"ID: <code>{user.id}</code>"
    )
    link = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"
    markup = order_markup(number, user.id, 'new', link)
    try:
        await bot.send_message(ADMIN_ID, text + "\n\nСтатус: Новая заявка", reply_markup=markup)
    except TelegramBadRequest:
        # Сохраняем кнопки статусов, даже если Telegram отклонил ссылку на клиента.
        await bot.send_message(ADMIN_ID, text + "\n\nСтатус: Новая заявка", reply_markup=order_markup(number, user.id, 'new'))


async def notify_admin(
    bot: Bot, user: User, catalog: dict, product: dict, option: dict, source: str
) -> None:
    """Заявка на один товар. Цену берём из каталога бота, а не от клиента."""
    price = money(catalog, option["price"])
    line = f"Товар: {html.escape(product['title'])} — {html.escape(option['title'])}"
    await send_admin_order(bot, user, source, [line], price)


def parse_cart(catalog: dict, raw: str) -> list[tuple[dict, dict, int]] | None:
    """Разбираем корзину из ссылки: c_ex-12m-2_de-3m-1 (тариф-срок-количество).

    Тариф ищем по началу id (ex -> extra); если подходит не ровно один, считаем ссылку ошибочной.
    Цены берём из каталога, а не от клиента.
    """
    products = list(catalog["categories"][0]["products"]) + list(catalog.get("games", []))
    items = []
    for chunk in raw.split("_"):
        bits = chunk.split("-")
        if len(bits) != 3 or not bits[2].isdigit():
            return None
        code, period_id, qty = bits[0], bits[1], int(bits[2])
        if not 1 <= qty <= 9:
            return None
        exact = [p for p in products if p["id"] == code] if code else []
        found = exact if exact else ([p for p in products if p["id"].startswith(code)] if code else [])
        if len(found) != 1:
            return None
        option = find_option(found[0], period_id)
        if not option:
            return None
        items.append((found[0], option, qty))
    return items or None


def client_receipt(lines: list[str], total: str, ua: bool, email: str, comment: str) -> str:
    """Сообщение клиенту после заявки: состав, аккаунт, комментарий и как пойдёт дальше."""
    if ua:
        account = "🔑 Аккаунт: создадим новый украинский"
    elif email:
        account = f"📧 Аккаунт: <code>{html.escape(email)}</code>"
    else:
        account = "📧 Аккаунт: менеджер уточнит в чате"
    parts = [
        "✅ <b>Заявка принята!</b>",
        "",
        "\n".join(lines),
        f"Итого: <b>{total}</b>",
        "",
        account,
    ]
    if comment:
        parts.append(f"💬 Комментарий: {html.escape(comment)}")
    parts += [
        "",
        "🔐 <b>Пароль в магазине вводить не нужно.</b> Менеджер напишет вам в этом чате "
        "и, если он понадобится, запросит его здесь. Не публикуйте пароль в открытых чатах и группах.",
        "",
        "⏱ Менеджер скоро свяжется с вами в Telegram. Пожалуйста, оставайтесь на связи.",
    ]
    return "\n".join(parts)


RECENT_ORDERS: dict[tuple, float] = {}
DUPLICATE_WINDOW = 90  # секунд


def is_duplicate_order(user_id: int, key: str) -> bool:
    """True, если такую же заявку этот клиент уже отправлял в последние 90 секунд."""
    now = time.monotonic()
    for k in [k for k, t in RECENT_ORDERS.items() if now - t > DUPLICATE_WINDOW]:
        del RECENT_ORDERS[k]
    if (user_id, key) in RECENT_ORDERS:
        return True
    RECENT_ORDERS[(user_id, key)] = now
    return False


DUPLICATE_TEXT = "Эта заявка уже принята, повторно отправлять не нужно. Менеджер скоро свяжется с вами."

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,20}$")


async def process_cart_order(
    message: Message,
    bot: Bot,
    raw: str,
    ua: bool = False,
    email: str = "",
    comment: str = "",
    source: str = "Mini App (корзина)",
) -> None:
    """Общая обработка заказа из корзины: проверка, уведомление админу, ответ клиенту."""
    if is_duplicate_order(message.from_user.id, f"cart|{raw}|{ua}|{email}|{comment}"):
        await message.answer(DUPLICATE_TEXT)
        return
    catalog = load_catalog()
    items = parse_cart(catalog, raw)
    if not items or len(items) > 8:
        await message.answer("Не удалось разобрать корзину. Откройте магазин заново.")
        return
    fee = catalog["ua_account_fee"] if ua else 0
    total = sum(option["price"] * qty for _, option, qty in items) + fee

    admin_lines = [
        f"• {html.escape(p['title'])} — {html.escape(o['title'])} × {qty} = {money(catalog, o['price'] * qty)}"
        for p, o, qty in items
    ]
    if ua:
        admin_lines.append(f"• Новый украинский аккаунт = {money(catalog, fee)}")
        account_line = "Аккаунт: нужно создать украинский"
    elif email:
        account_line = f"Аккаунт (email): <code>{html.escape(email)}</code>"
    else:
        account_line = "Аккаунт: не указан, уточните в чате"
    admin_lines.append(account_line)
    if comment:
        admin_lines.append(f"💬 Комментарий клиента: {html.escape(comment)}")
    await send_admin_order(bot, message.from_user, source, admin_lines, money(catalog, total))

    markup = None
    if MANAGER_USERNAME:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Поддержка", url=f"https://t.me/{MANAGER_USERNAME}")]]
        )
    client_lines = [
        f"• {html.escape(p['title'])} — {html.escape(o['title'])} × {qty}" for p, o, qty in items
    ]
    if ua:
        client_lines.append("• Новый украинский аккаунт")
    await message.answer(
        client_receipt(client_lines, money(catalog, total), ua, email, comment),
        reply_markup=markup,
    )


async def handle_cart_order(message: Message, bot: Bot, raw: str) -> None:
    """Заказ из корзины по ссылке /start c_ex-12m-2_de-3m-1[_u] (суффикс _u: нужен новый аккаунт)."""
    ua = raw.endswith("_u")
    if ua:
        raw = raw[:-2]
    await process_cart_order(message, bot, raw, ua=ua)

def uah(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₴"


async def process_wallet_order(
    message: Message,
    bot: Bot,
    amount: int,
    ua: bool = False,
    email: str = "",
    comment: str = "",
    source: str = "Mini App (кошелёк)",
) -> None:
    """Пополнение кошелька PSN (Украина). Курс и лимиты берём из каталога, а не от клиента."""
    if is_duplicate_order(message.from_user.id, f"wallet|{amount}|{ua}|{email}|{comment}"):
        await message.answer(DUPLICATE_TEXT)
        return
    catalog = load_catalog()
    if not catalog["uah_min"] <= amount <= catalog["uah_max"]:
        await message.answer(
            f"Сумма пополнения: от {uah(catalog['uah_min'])} до {uah(catalog['uah_max'])}. "
            "Откройте магазин заново."
        )
        return
    rate = catalog["uah_rate"]
    rate_c = int(round(rate * 100))  # курс в копейках
    rub = (amount * rate_c + 50) // 100  # как на странице: округление .5 вверх
    fee = catalog["ua_account_fee"] if ua else 0
    total = rub + fee
    rate_text = f"{rate:.2f}".replace(".", ",")

    admin_lines = [f"• Пополнение кошелька PSN (Украина): {uah(amount)} × {rate_text} = {money(catalog, rub)}"]
    if ua:
        admin_lines.append(f"• Новый украинский аккаунт = {money(catalog, fee)}")
        admin_lines.append("Аккаунт: нужно создать украинский")
    elif email:
        admin_lines.append(f"Аккаунт (email): <code>{html.escape(email)}</code>")
    else:
        admin_lines.append("Аккаунт: не указан, уточните в чате")
    if comment:
        admin_lines.append(f"💬 Комментарий клиента: {html.escape(comment)}")
    await send_admin_order(bot, message.from_user, source, admin_lines, money(catalog, total))

    markup = None
    if MANAGER_USERNAME:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Поддержка", url=f"https://t.me/{MANAGER_USERNAME}")]]
        )
    client_lines = [f"• Пополнение кошелька PSN (Украина): {uah(amount)}"]
    if ua:
        client_lines.append("• Новый украинский аккаунт")
    await message.answer(
        client_receipt(client_lines, money(catalog, total), ua, email, comment),
        reply_markup=markup,
    )


async def handle_wallet_link(message: Message, bot: Bot, raw: str) -> None:
    """Ссылка /start w_<сумма>[_u] (суффикс _u: нужен новый украинский аккаунт)."""
    parts = raw.split("_")
    ua = parts[-1] == "u"
    if ua:
        parts = parts[:-1]
    if len(parts) != 1 or not parts[0].isdigit() or len(parts[0]) > 7:
        await message.answer("Не удалось разобрать заявку. Откройте магазин заново.")
        return
    await process_wallet_order(message, bot, int(parts[0]), ua=ua, source="Mini App (кошелёк, без email)")


# ---------- Обработчики ----------

def find_welcome_photo() -> Path | None:
    """Фото для приветствия: положите welcome.jpg (или .png) рядом с bot.py."""
    for name in ("welcome.jpg", "welcome.jpeg", "welcome.png"):
        path = BASE_DIR / name
        if path.is_file():
            return path
    return None


def start_inline_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(text="Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))])
    else:
        # Пока Mini App не подключён, кнопка открывает каталог в чате
        rows.append([InlineKeyboardButton(text="Открыть магазин", callback_data="open_catalog")])
    if MANAGER_USERNAME:
        rows.append([InlineKeyboardButton(text="Поддержка", url=f"https://t.me/{MANAGER_USERNAME}")])
    if CHANNEL_URL:
        rows.append([InlineKeyboardButton(text="Наш Telegram-канал", url=CHANNEL_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(CommandStart(deep_link=True))
async def cmd_start_order(message: Message, command: CommandObject, bot: Bot) -> None:
    """Заказ из Mini App приходит как /start o_<тариф>_<срок>, например o_deluxe_3m."""
    args = (command.args or "").strip()
    if args.startswith("c_"):
        await handle_cart_order(message, bot, args[2:])
        return
    if args.startswith("w_"):
        await handle_wallet_link(message, bot, args[2:])
        return
    parts = args.split("_")
    if len(parts) != 3 or parts[0] != "o":
        await cmd_start(message)  # незнакомая ссылка: просто показываем приветствие
        return

    if is_duplicate_order(message.from_user.id, f"one|{args}"):
        await message.answer(DUPLICATE_TEXT)
        return
    catalog = load_catalog()
    product = find_product(catalog["categories"][0], parts[1])
    option = find_option(product, parts[2]) if product else None
    if not option:
        await message.answer("Такого варианта нет в каталоге. Откройте магазин заново.")
        return

    await notify_admin(bot, message.from_user, catalog, product, option, "Mini App")
    markup = None
    if MANAGER_USERNAME:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Поддержка", url=f"https://t.me/{MANAGER_USERNAME}")]]
        )
    await message.answer(
        "✅ <b>Заявка принята!</b>\n"
        f"{html.escape(product['title'])} — {html.escape(option['title'])}, "
        f"{money(catalog, option['price'])}\n"
        "Менеджер скоро свяжется с вами в Telegram.",
        reply_markup=markup,
    )


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    catalog = load_catalog()
    text = catalog["welcome_text"].replace("{shop_name}", html.escape(catalog["shop_name"]))
    markup = start_inline_keyboard()
    animation = BASE_DIR / "welcome.mp4"
    animation_sent = False
    if animation.is_file():
        try:
            if len(text) <= 1024:
                await message.answer_animation(FSInputFile(animation), caption=text, reply_markup=markup)
            else:
                await message.answer_animation(FSInputFile(animation))
            animation_sent = True
        except TelegramBadRequest as exc:
            logging.warning("Не удалось отправить анимацию приветствия: %s", exc)
    if animation_sent:
        if len(text) > 1024:
            await message.answer(text, reply_markup=markup)
    else:
        # Если видео отсутствует или Telegram его отклонил, сохраняем старое приветствие.
        photo = find_welcome_photo()
        if photo and len(text) <= 1024:
            await message.answer_photo(FSInputFile(photo), caption=text, reply_markup=markup)
        elif photo:
            await message.answer_photo(FSInputFile(photo))
            await message.answer(text, reply_markup=markup)
        else:
            await message.answer(text, reply_markup=markup)

    # Кнопка «Открыть магазин» под полем ввода. Только из неё Mini App может передать
    # боту email и комментарий (метку ?kb=1 витрина использует, чтобы это понять).
    if WEBAPP_URL:
        sep = "&" if "?" in WEBAPP_URL else "?"
        keyboard = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=f"{WEBAPP_URL}{sep}kb=1"))]],
            resize_keyboard=True,
            is_persistent=True,
        )
    else:
        keyboard = ReplyKeyboardRemove()
    cleanup = await message.answer("·", reply_markup=keyboard)
    try:
        await cleanup.delete()
    except TelegramBadRequest:
        pass


# ---------- Отзывы: отдельная база, не зависит от catalog.json ----------
REVIEWS_DB = BASE_DIR / "lumo_reviews.sqlite3"

class ReviewError(Exception):
    pass


def review_db():
    db = sqlite3.connect(REVIEWS_DB, timeout=5)
    os.chmod(REVIEWS_DB, 0o600)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS reviews (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL,
            rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5), text TEXT NOT NULL,
            date TEXT NOT NULL, created INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected'))
        );
        CREATE INDEX IF NOT EXISTS reviews_user_time ON reviews(user_id, created);
        CREATE TABLE IF NOT EXISTS shop_orders (
            order_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
            created INTEGER NOT NULL, date TEXT NOT NULL, items TEXT NOT NULL,
            total TEXT NOT NULL, status TEXT NOT NULL
                CHECK(status IN ('new','payment','working','done','cancelled')),
            updated INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS shop_orders_user ON shop_orders(user_id, order_id);
        CREATE TABLE IF NOT EXISTS completed_orders (
            order_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, completed INTEGER NOT NULL
        );
    """)
    return db


ORDER_STATUS = {'new': 'Новая заявка', 'payment': 'Ожидает оплаты',
                'working': 'В работе', 'done': 'Выполнено', 'cancelled': 'Отменено'}


def save_new_order(uid: int, lines: list[str], total: str):
    # В историю попадают только товары и итог, без email и комментариев.
    items = [html.unescape(re.sub(r'<[^>]*>', '', line)).removeprefix('• ').removeprefix('Товар: ')
             for line in lines if line.startswith(('• ', 'Товар: '))]
    stamp = int(time.time())
    date = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M')
    with closing(review_db()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        maximum = db.execute('SELECT MAX(n) FROM (SELECT MAX(order_id) n FROM shop_orders UNION ALL SELECT MAX(order_id) n FROM completed_orders)').fetchone()[0] or 0
        number = max(next_order_number(), maximum + 1)
        # Keep the legacy counter in sync for rollback to the previous bot.
        ORDER_COUNTER_FILE.write_text(str(number))
        db.execute('INSERT INTO shop_orders VALUES (?,?,?,?,?,?,?,?)',
                   (number, uid, stamp, date, json.dumps(items, ensure_ascii=False), total, 'new', stamp))
    return number, date


def order_markup(number, uid, status, link=None):
    rows = [[InlineKeyboardButton(text='Написать клиенту', url=link)]] if link else []
    if status not in ('done', 'cancelled'):
        rows.extend([[InlineKeyboardButton(text=ORDER_STATUS[s], callback_data=f'order_status:{number}:{uid}:{s}')]
                     for s in ('payment', 'working') if s != status])
        rows.append([InlineKeyboardButton(text='✅ Заказ выполнен', callback_data=f'order_done:{number}:{uid}')])
        rows.append([InlineKeyboardButton(text='❌ Отменить заказ', callback_data=f'order_status:{number}:{uid}:cancelled')])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def change_order_status(number, uid, status, allow_legacy=False):
    if status not in ORDER_STATUS or status == 'new':
        return False
    with closing(review_db()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT user_id,status FROM shop_orders WHERE order_id=?', (number,)).fetchone()
        if row:
            if row['user_id'] != uid or row['status'] in ('done','cancelled') or row['status'] == status:
                return False
            db.execute('UPDATE shop_orders SET status=?,updated=? WHERE order_id=? AND user_id=?',
                       (status,int(time.time()),number,uid))
        elif not (allow_legacy and status == 'done'):
            return False
        if status == 'done':
            inserted = db.execute('INSERT OR IGNORE INTO completed_orders VALUES (?,?,?)',
                                  (number,uid,int(time.time()))).rowcount
            if not inserted and not row:
                return False
        return True


def customer_orders(uid):
    # Старые выполненные заказы учитываем один раз, даже без состава и суммы.
    with closing(review_db()) as db:
        db.execute('BEGIN')
        records = db.execute('SELECT order_id,date,items,total,status FROM shop_orders WHERE user_id=? ORDER BY order_id DESC', (uid,)).fetchall()
        legacy = db.execute('SELECT c.order_id,c.completed FROM completed_orders c WHERE c.user_id=? AND NOT EXISTS (SELECT 1 FROM shop_orders o WHERE o.order_id=c.order_id) ORDER BY c.order_id DESC', (uid,)).fetchall()
        result = [dict(r, items=json.loads(r['items'])) for r in records]
        result.extend(dict(order_id=r['order_id'], date=datetime.fromtimestamp(r['completed'], ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M'), items=[], total=None, status='done', legacy=True) for r in legacy)
    result.sort(key=lambda r:r['order_id'], reverse=True)
    return {'total':len(result), 'completed':sum(r['status']=='done' for r in result), 'orders':result}


async def update_admin_order_message(callback, number, uid, status):
    try:
        markup = callback.message.reply_markup
        link = next((b.url for row in markup.inline_keyboard for b in row if b.url), None) if markup else None
        text = callback.message.html_text
        for label in ORDER_STATUS.values():
            suffix = '\n\nСтатус: ' + label
            if text.endswith(suffix):
                text = text[:-len(suffix)]
                break
        await callback.message.edit_text(text + '\n\nСтатус: ' + ORDER_STATUS[status], reply_markup=order_markup(number,uid,status,link))
    except Exception:
        logging.warning('Не удалось обновить сообщение заказа', exc_info=True)


@dp.callback_query(F.data.startswith('order_status:'))
async def cb_order_status(callback: CallbackQuery) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer('Нет доступа.', show_alert=True)
        return
    parts = (callback.data or '').split(':')
    if len(parts)!=4 or not all(v.isdigit() for v in parts[1:3]) or parts[3] not in ('payment','working','cancelled'):
        await callback.answer('Некорректная заявка.', show_alert=True)
        return
    number,uid = map(int,parts[1:3])
    status = parts[3]
    if not change_order_status(number,uid,status):
        await callback.answer('Статус уже установлен или заказ закрыт.', show_alert=True)
        return
    await callback.answer(ORDER_STATUS[status])
    await update_admin_order_message(callback,number,uid,status)


def published_reviews():
    with closing(review_db()) as db:
        return [dict(row) for row in db.execute(
            "SELECT id, name, date, text, rating FROM reviews WHERE status='approved' ORDER BY created,id"
        )]


async def submit_review(message, bot, rv):
    stars = rv.get('stars')
    text = rv.get('text')
    if type(stars) is not int or not 1 <= stars <= 5 or not isinstance(text, str) or not text.strip() or len(text.strip()) > 500:
        raise ReviewError('Укажите оценку и текст отзыва (до 500 символов).')
    if not ADMIN_ID:
        raise ReviewError('Приём отзывов временно недоступен.')
    text = text.strip()
    user = message.from_user
    uid = user.id
    name = (user.full_name or 'Покупатель')[:100]
    now = int(time.time())
    rid = uuid.uuid4().hex
    date = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y')
    with closing(review_db()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        same = db.execute("SELECT id FROM reviews WHERE user_id=? AND rating=? AND text=? AND created>? AND status IN ('pending','approved')", (uid, stars, text, now-86400)).fetchone()
        if same:
            return
        count = db.execute('SELECT COUNT(*) FROM reviews WHERE user_id=? AND created>?', (uid, now-86400)).fetchone()[0]
        if count >= 3:
            raise ReviewError('Не более трёх отзывов в сутки. Попробуйте завтра.')
        db.execute('INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?)', (rid, uid, name, stars, text, date, now, 'pending'))
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='✅ Опубликовать', callback_data=f'rv_publish:{rid}'),
        InlineKeyboardButton(text='❌ Отклонить', callback_data=f'rv_reject:{rid}'),
    ]])
    who = '@' + user.username if user.username else str(uid)
    try:
        await bot.send_message(ADMIN_ID, f'💬 <b>Новый отзыв</b>\n{html.escape(name)} ({html.escape(who)})\n' + '★'*stars + '☆'*(5-stars) + '\n' + html.escape(text), reply_markup=markup)
    except Exception:
        with closing(review_db()) as db, db:
            db.execute("DELETE FROM reviews WHERE id=? AND status='pending'", (rid,))
        logging.exception('Не удалось доставить отзыв администратору')
        raise ReviewError('Не удалось отправить отзыв. Попробуйте ещё раз.')
    try:
        await message.answer('✅ Спасибо! Отзыв отправлен на проверку. После одобрения он появится в магазине.')
    except Exception:
        logging.warning('Не удалось уведомить клиента об отправке отзыва', exc_info=True)


@dp.callback_query(F.data.startswith("rv_"))
async def cb_review_moderate(callback: CallbackQuery) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer('Нет доступа.', show_alert=True)
        return
    action, _, rid = (callback.data or '').partition(':')
    if action not in ('rv_publish', 'rv_reject') or not re.fullmatch(r'[0-9a-f]{32}', rid):
        await callback.answer('Это старая заявка. Попросите клиента отправить отзыв повторно.', show_alert=True)
        return
    status = 'approved' if action == 'rv_publish' else 'rejected'
    with closing(review_db()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT user_id,status FROM reviews WHERE id=?', (rid,)).fetchone()
        changed = bool(row and row['status'] == 'pending' and db.execute('UPDATE reviews SET status=? WHERE id=? AND status=\'pending\'', (status,rid)).rowcount)
    if not changed:
        await callback.answer('Отзыв уже обработан или не найден.', show_alert=True)
        return
    label = '✅ Опубликован' if status == 'approved' else '❌ Отклонён'
    await callback.answer(label)
    try:
        await callback.message.edit_text(callback.message.html_text + '\n\n' + label, reply_markup=None)
    except Exception:
        logging.warning('Не удалось обновить сообщение модерации', exc_info=True)
    try:
        await callback.bot.send_message(row['user_id'], '✅ Ваш отзыв опубликован! Спасибо за покупку.' if status == 'approved' else 'Ваш отзыв не прошёл проверку. Вы можете написать новый.')
    except Exception:
        logging.warning('Не удалось уведомить автора отзыва', exc_info=True)


@dp.callback_query(F.data.startswith('order_done:'))
async def cb_order_done(callback: CallbackQuery) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer('Нет доступа.', show_alert=True)
        return
    parts = (callback.data or '').split(':')
    if len(parts) != 3 or not all(v.isdigit() for v in parts[1:]):
        await callback.answer('Некорректная заявка.', show_alert=True)
        return
    number, uid = map(int, parts[1:])
    if not change_order_status(number, uid, 'done', allow_legacy=True):
        await callback.answer('Заказ уже закрыт или не найден.')
        return
    markup = None
    if WEBAPP_URL:
        from urllib.parse import urlsplit, urlunsplit, urlencode, parse_qsl
        u = urlsplit(WEBAPP_URL)
        query = urlencode([*[(k,v) for k,v in parse_qsl(u.query) if k != 'review'], ('review','1')])
        url = urlunsplit((u.scheme,u.netloc,u.path,query,u.fragment))
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='⭐ Оставить отзыв', web_app=WebAppInfo(url=url))]])
    try:
        await callback.bot.send_message(uid, f'✅ Заказ №{number} выполнен! Спасибо, что выбрали LUMO. Будем рады вашему отзыву о покупке.', reply_markup=markup)
    except Exception:
        logging.warning('Заказ выполнен, но приглашение не доставлено', exc_info=True)
        await callback.answer('Заказ выполнен. Не удалось отправить приглашение клиенту.', show_alert=True)
    else:
        await callback.answer('Заказ выполнен. Клиенту отправлено приглашение оставить отзыв.')
    await update_admin_order_message(callback,number,uid,'done')


@dp.callback_query(F.data == "open_catalog")
async def cb_open_catalog(callback: CallbackQuery) -> None:
    # Приветствие может быть фото, которое нельзя «переписать» в текст, поэтому шлём новое сообщение
    text, markup = main_menu(load_catalog())
    await callback.message.answer(text, reply_markup=markup)
    await callback.answer()


@dp.message(F.web_app_data)
async def on_webapp_order(message: Message, bot: Bot) -> None:
    try:
        data = json.loads(message.web_app_data.data)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        await message.answer("Не удалось прочитать заказ. Попробуйте ещё раз.")
        return
    await handle_webapp_payload(message, bot, data)


async def handle_webapp_payload(message, bot: Bot, data: dict) -> None:
    """Разбор заказа или отзыва из Mini App. message — Message или ApiMessage (заказ по HTTP)."""
    # Отзыв клиента
    if 'review' in data:
        try:
            if not isinstance(data['review'], dict):
                raise ReviewError('Некорректный отзыв.')
            await submit_review(message, bot, data['review'])
        except ReviewError as e:
            if isinstance(message, ApiMessage):
                raise
            await message.answer(html.escape(str(e)))
        return
    # Пополнение кошелька PSN (Украина)
    if "wallet" in data:
        amount = data.get("wallet")
        if isinstance(amount, bool) or not isinstance(amount, int):
            await message.answer("Не удалось прочитать заказ. Попробуйте ещё раз.")
            return
        ua = data.get("ua") is True
        email = str(data.get("email") or "").strip()[:254]
        if not ua and email and not EMAIL_RE.match(email):
            await message.answer("Email аккаунта указан неверно. Откройте магазин и оформите заказ заново.")
            return
        comment = str(data.get("comment") or "").strip()[:300]
        await process_wallet_order(message, bot, amount, ua=ua, email=email, comment=comment)
        return

    # Новый формат: корзина с данными аккаунта
    if "items" in data:
        items = data.get("items")
        if not isinstance(items, list) or not items or not all(isinstance(i, str) for i in items):
            await message.answer("Не удалось прочитать заказ. Попробуйте ещё раз.")
            return
        ua = data.get("ua") is True
        email = str(data.get("email") or "").strip()[:254]
        if not ua and email and not EMAIL_RE.match(email):
            await message.answer("Email аккаунта указан неверно. Откройте магазин и оформите заказ заново.")
            return
        comment = str(data.get("comment") or "").strip()[:300]
        await process_cart_order(message, bot, "_".join(items), ua=ua, email=email, comment=comment)
        return

    # Старый формат: один тариф
    try:
        tier_id, period_id = str(data["tier"]), str(data["period"])
    except (KeyError, TypeError):
        await message.answer("Не удалось прочитать заказ. Попробуйте ещё раз.")
        return
    catalog = load_catalog()
    category = catalog["categories"][0]
    product = find_product(category, tier_id)
    option = find_option(product, period_id) if product else None
    if not option:
        await message.answer("Такого варианта нет в каталоге. Откройте магазин заново.")
        return
    await notify_admin(bot, message.from_user, catalog, product, option, "Mini App")
    await message.answer(
        "✅ <b>Заявка принята!</b>\n"
        f"{html.escape(product['title'])} — {html.escape(option['title'])}, "
        f"{money(catalog, option['price'])}\n"
        "Менеджер скоро свяжется с вами в Telegram."
    )


@dp.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery) -> None:
    text, markup = main_menu(load_catalog())
    await show(callback, text, markup)


@dp.callback_query(F.data.startswith("cat:"))
async def cb_category(callback: CallbackQuery) -> None:
    catalog = load_catalog()
    category = find_category(catalog, callback.data.split(":")[1])
    if not category:
        await callback.answer("Раздел не найден", show_alert=True)
        return
    text, markup = category_screen(catalog, category)
    await show(callback, text, markup)


@dp.callback_query(F.data.startswith("prod:"))
async def cb_product(callback: CallbackQuery) -> None:
    _, cat_id, prod_id = callback.data.split(":")
    catalog = load_catalog()
    category = find_category(catalog, cat_id)
    product = find_product(category, prod_id) if category else None
    if not product:
        await callback.answer("Товар не найден", show_alert=True)
        return
    text, markup = product_screen(catalog, category, product)
    await show(callback, text, markup)


@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(callback: CallbackQuery) -> None:
    _, cat_id, prod_id, opt_id = callback.data.split(":")
    catalog = load_catalog()
    category = find_category(catalog, cat_id)
    product = find_product(category, prod_id) if category else None
    option = find_option(product, opt_id) if product else None
    if not option:
        await callback.answer("Вариант не найден", show_alert=True)
        return
    text, markup = confirm_screen(catalog, category, product, option)
    await show(callback, text, markup)


@dp.callback_query(F.data.startswith("order:"))
async def cb_order(callback: CallbackQuery, bot: Bot) -> None:
    _, cat_id, prod_id, opt_id = callback.data.split(":")
    catalog = load_catalog()
    category = find_category(catalog, cat_id)
    product = find_product(category, prod_id) if category else None
    option = find_option(product, opt_id) if product else None
    if not option:
        await callback.answer("Вариант не найден", show_alert=True)
        return

    await notify_admin(bot, callback.from_user, catalog, product, option, "Каталог в чате")

    kb = InlineKeyboardBuilder()
    kb.button(text="🏠 В меню", callback_data="menu")
    await show(
        callback,
        "✅ <b>Заявка принята!</b>\nМенеджер скоро свяжется с вами в Telegram.",
        kb.as_markup(),
    )


# ---------- Запуск ----------

# ---------- HTTP-приём заказов из Mini App ----------

class ApiMessage:
    """Заменяет Message для заказа, пришедшего по HTTP: нужны только from_user и answer."""

    def __init__(self, bot: Bot, user: User) -> None:
        self._bot = bot
        self.from_user = user

    async def answer(self, text: str, reply_markup=None, **kwargs):
        return await self._bot.send_message(self.from_user.id, text, reply_markup=reply_markup, **kwargs)


def validate_init_data(init_data: str, max_age: int = 86400) -> dict | None:
    """Проверяет подпись Telegram (initData) и возвращает данные пользователя или None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash", "")
        if not received:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None
        age = time.time() - int(pairs.get("auth_date", "0"))
        if not -60 <= age <= max_age:
            return None
        user = json.loads(pairs.get("user", ""))
        return user if isinstance(user, dict) and type(user.get("id")) is int and user["id"] > 0 else None
    except (ValueError, TypeError):
        return None


def _cors(request: web.Request) -> dict:
    origin = request.headers.get("Origin", "")
    if not API_ALLOWED_ORIGIN or origin != API_ALLOWED_ORIGIN:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Vary": "Origin",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
    }


async def api_options(request: web.Request) -> web.Response:
    return web.Response(status=204, headers=_cors(request))


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def api_order(request: web.Request) -> web.Response:
    headers = _cors(request)
    if not headers:
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    try:
        body = await request.json()
        # Публичное чтение только одобренных отзывов, без персональных ID.
        # Используем уже работающий адрес /api/order: nginx/Caddy не надо менять.
        if isinstance(body, dict) and body.get('action') == 'published_reviews':
            return web.json_response({'ok': True, 'reviews': published_reviews()}, headers={**headers, 'Cache-Control': 'no-store'})
        init_data, payload = body.get("initData"), body.get("payload")
        history_request = body.get('action') == 'my_orders'
        if not isinstance(init_data, str) or (not history_request and not isinstance(payload, dict)):
            raise ValueError
    except (ValueError, AttributeError):
        return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400, headers=headers)
    user_data = validate_init_data(init_data)
    if not user_data:
        return web.json_response(
            {"ok": False, "error": "Не удалось подтвердить Telegram. Откройте магазин заново."},
            status=401, headers=headers,
        )
    if history_request:
        try:
            return web.json_response({'ok': True, **customer_orders(user_data['id'])}, headers={**headers, 'Cache-Control': 'no-store'})
        except Exception:
            logging.exception('Не удалось загрузить историю заказов')
            return web.json_response({'ok': False, 'error': 'История временно недоступна'}, status=500, headers={**headers, 'Cache-Control': 'no-store'})
    bot: Bot = request.app["bot"]
    user = User(
        id=user_data["id"],
        is_bot=False,
        first_name=str(user_data.get("first_name") or ""),
        last_name=user_data.get("last_name"),
        username=user_data.get("username"),
    )
    try:
        await handle_webapp_payload(ApiMessage(bot, user), bot, payload)
    except ReviewError as e:
        return web.json_response({'ok': False, 'error': str(e)}, status=400, headers=headers)
    except TelegramForbiddenError:
        return web.json_response(
            {"ok": False, "error": "Сначала откройте чат с ботом и нажмите Start."}, status=409, headers=headers
        )
    except Exception:
        logging.exception("Ошибка при обработке заказа по HTTP")
        return web.json_response(
            {"ok": False, "error": "Не удалось отправить заявку. Попробуйте ещё раз."}, status=500, headers=headers
        )
    return web.json_response({"ok": True}, headers=headers)


async def start_api(bot: Bot) -> web.AppRunner:
    app = web.Application(client_max_size=32 * 1024)
    app["bot"] = bot
    app.router.add_post("/api/order", api_order)
    app.router.add_options("/api/order", api_options)
    app.router.add_get("/api/health", api_health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", API_PORT).start()
    logging.info("HTTP-приём заказов: 127.0.0.1:%s", API_PORT)
    return runner


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Проверьте файл .env.")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    if WEBAPP_URL:
        # Синяя кнопка «Открыть магазин» слева от поля ввода
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception:
            logging.exception("Не удалось настроить кнопку меню")
    runner = await start_api(bot) if WEBAPP_URL else None
    try:
        await dp.start_polling(bot)
    finally:
        if runner:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
