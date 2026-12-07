"""Telegram bot for vrznv: self-service price calculator and order intake."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime
from decimal import Decimal
from html import escape as quote
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from dotenv import load_dotenv

from pricing import (
    RUB_PER_CNY,
    SHIPPING_PER_KG,
    calculate_total,
    format_decimal,
    format_money,
    parse_positive_decimal,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "0").strip()
ADMIN_CONTACT = os.getenv("ADMIN_CONTACT", "").strip().lstrip("@")
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "vrznv_orders.sqlite3")))
try:
    ADMIN_ID = int(ADMIN_ID_RAW)
except ValueError:
    ADMIN_ID = 0

PLATFORMS = {
    "poizon": "Poizon / Dewu",
    "taobao": "Taobao",
    "1688": "1688",
    "pinduoduo": "Pinduoduo",
    "weidian": "Weidian",
}

STATUSES = {
    "new": "Новая",
    "in_work": "В работе",
    "waiting": "Ожидает уточнения",
    "bought": "Выкуплена",
    "shipping": "В доставке",
    "received": "Получена",
    "declined": "Отменена",
}

CATEGORIES = {
    "shoes": "Кроссовки, ботинки, кеды",
    "hoodies": "Толстовки, кофты, зипки, бомберы",
    "tshirts": "Футболки, шорты, поло",
    "pants": "Штаны, джинсы, брюки",
    "underwear": "Носки, нижнее белье, майки",
    "bags": "Сумки, рюкзаки",
    "hats": "Головные уборы",
    "other": "Техника, аксессуары и прочее",
}


class Calculator(StatesGroup):
    price = State()
    weight = State()


class OrderForm(StatesGroup):
    platform = State()
    category = State()
    link = State()
    price = State()
    details = State()
    quantity = State()
    weight = State()
    city = State()
    comment = State()


class AdminReply(StatesGroup):
    text = State()


router = Router()

# Один активный экран бота на чат: предыдущее меню/подсказка удаляется,
# когда появляется новое. Сообщения пользователя, уведомления о новых заявках,
# ответы клиенту и уведомления о статусах не удаляются.
LAST_SCREENS: dict[int, int] = {}


async def show_screen(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    disable_link_preview: bool = False,
) -> Message:
    previous_id = LAST_SCREENS.get(chat_id)
    if previous_id:
        try:
            await bot.delete_message(chat_id, previous_id)
        except Exception:
            pass  # сообщение уже удалено, старше 48 ч или недоступно — не критично
    sent = await bot.send_message(
        chat_id,
        text,
        reply_markup=reply_markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True) if disable_link_preview else None,
    )
    LAST_SCREENS[chat_id] = sent.message_id
    return sent


def db_connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    with db_connect() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                platform TEXT NOT NULL,
                category TEXT,
                product_link TEXT NOT NULL,
                price_cny TEXT,
                details TEXT,
                quantity INTEGER NOT NULL,
                weight_kg TEXT,
                city TEXT NOT NULL,
                comment TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            )"""
        )
        columns = [row["name"] for row in connection.execute("PRAGMA table_info(orders)")]
        if "category" not in columns:
            connection.execute("ALTER TABLE orders ADD COLUMN category TEXT")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS dialogues (
                user_id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.commit()


def add_order(data: dict[str, Any], message: Message) -> int:
    user = message.from_user
    created = datetime.now().astimezone().isoformat(timespec="seconds")
    with db_connect() as connection:
        cursor = connection.execute(
            """INSERT INTO orders
            (user_id, username, full_name, platform, category, product_link, price_cny,
             details, quantity, weight_kg, city, comment, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)""",
            (
                user.id,
                user.username,
                user.full_name,
                data["platform"],
                data.get("category"),
                data["product_link"],
                data.get("price_cny"),
                data.get("details"),
                data["quantity"],
                data.get("weight_kg"),
                data["city"],
                data.get("comment"),
                created,
            ),
        )
        connection.commit()
        return int(cursor.lastrowid)


def get_order(order_id: int) -> sqlite3.Row | None:
    with db_connect() as connection:
        return connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def get_orders(status: str | None = None, limit: int = 15) -> list[sqlite3.Row]:
    with db_connect() as connection:
        if status:
            rows = connection.execute(
                "SELECT * FROM orders WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
            ).fetchall()
        else:
            rows = connection.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(rows)


def count_new_orders() -> int:
    with db_connect() as connection:
        row = connection.execute("SELECT COUNT(*) AS count FROM orders WHERE status = 'new'").fetchone()
        return int(row["count"])


def update_status(order_id: int, status: str) -> bool:
    if status not in STATUSES:
        return False
    with db_connect() as connection:
        cursor = connection.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        connection.commit()
        return cursor.rowcount > 0


def set_dialogue(user_id: int, order_id: int) -> None:
    """Привязывает чат клиента к заявке: ответы клиента пойдут менеджеру."""
    with db_connect() as connection:
        connection.execute(
            """INSERT INTO dialogues (user_id, order_id, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 order_id = excluded.order_id,
                 updated_at = excluded.updated_at""",
            (user_id, order_id, datetime.now().astimezone().isoformat(timespec="seconds")),
        )
        connection.commit()


def get_dialogue(user_id: int) -> int | None:
    with db_connect() as connection:
        row = connection.execute("SELECT order_id FROM dialogues WHERE user_id = ?", (user_id,)).fetchone()
        return int(row["order_id"]) if row else None


def close_dialogue(user_id: int) -> None:
    with db_connect() as connection:
        connection.execute("DELETE FROM dialogues WHERE user_id = ?", (user_id,))
        connection.commit()


def is_admin(user_id: int | None) -> bool:
    return bool(ADMIN_ID and user_id == ADMIN_ID)


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧮 Рассчитать стоимость", callback_data="menu:calc")],
        [InlineKeyboardButton(text="📦 Оставить заявку на выкуп", callback_data="menu:order")],
        [InlineKeyboardButton(text="❓ Как это работает", callback_data="menu:how")],
        [InlineKeyboardButton(text="💬 Написать в чат", callback_data="menu:contact")],
    ])


def platform_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Poizon / Dewu", callback_data="platform:poizon")],
        [InlineKeyboardButton(text="Taobao", callback_data="platform:taobao")],
        [InlineKeyboardButton(text="1688", callback_data="platform:1688")],
        [InlineKeyboardButton(text="Pinduoduo", callback_data="platform:pinduoduo")],
        [InlineKeyboardButton(text="Weidian", callback_data="platform:weidian")],
        [InlineKeyboardButton(text="↩️ В меню", callback_data="menu:home")],
    ])


def category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"cat:{key}")]
        for key, label in CATEGORIES.items()
    ] + [[InlineKeyboardButton(text="✖️ Отменить", callback_data="flow:cancel")]])


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖️ Отменить", callback_data="flow:cancel")]])


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🆕 Новые заявки ({count_new_orders()})", callback_data="admin:list:new")],
        [InlineKeyboardButton(text="📋 Все последние заявки", callback_data="admin:list:all")],
        [InlineKeyboardButton(text="💰 Текущие тарифы", callback_data="admin:rates")],
    ])


def client_chat_url(order: sqlite3.Row) -> str:
    """Прямая ссылка на чат с клиентом: по username, иначе по Telegram ID."""
    if order["username"]:
        return f"https://t.me/{order['username']}"
    return f"tg://user?id={order['user_id']}"


def admin_status_keyboard(order: sqlite3.Row) -> InlineKeyboardMarkup:
    order_id = order["id"]
    rows = [
        [InlineKeyboardButton(text="В работе", callback_data=f"status:{order_id}:in_work"),
         InlineKeyboardButton(text="Уточнение", callback_data=f"status:{order_id}:waiting")],
        [InlineKeyboardButton(text="Выкуплена", callback_data=f"status:{order_id}:bought"),
         InlineKeyboardButton(text="В доставке", callback_data=f"status:{order_id}:shipping")],
        [InlineKeyboardButton(text="Получена", callback_data=f"status:{order_id}:received"),
         InlineKeyboardButton(text="Отменена", callback_data=f"status:{order_id}:declined")],
        [InlineKeyboardButton(text="💬 Написать клиенту", url=client_chat_url(order))],
        [InlineKeyboardButton(text="✉️ Ответить через бота", callback_data=f"reply:{order_id}")],
        [InlineKeyboardButton(text="↩️ В админ-меню", callback_data="admin:menu")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def money_input_hint() -> str:
    return "Введи сумму в юанях (¥), например 400. Можно использовать точку или запятую."


# Ссылка ищется внутри любого текста: шеринг из Poizon/Taobao и т.п.
# Китайские символы и скобки в ссылку не попадают, хвостовая пунктуация обрезается.
LINK_PATTERN = re.compile(
    r"https?://[^\s<>«»「」【】（）\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+",
    re.IGNORECASE,
)


def extract_link(value: str) -> str | None:
    """Достаёт первую ссылку из сообщения; окружающий текст отбрасывается."""
    match = LINK_PATTERN.search(value)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?\"')]}")


def customer_order_text(order_id: int, data: dict[str, Any], message: Message) -> str:
    user = message.from_user
    username = f"@{user.username}" if user.username else "не указан"
    price = f"{data['price_cny']} ¥" if data.get("price_cny") else "не указана"
    weight = f"{data['weight_kg']} кг" if data.get("weight_kg") else "не указан"
    details = data.get("details") or "не указаны"
    comment = data.get("comment") or "нет"
    return (
        f"<b>Новая заявка №{order_id}</b>\n\n"
        f"Клиент: {quote(user.full_name)}\n"
        f"Username: {quote(username)}\n"
        f"Telegram ID: <code>{user.id}</code>\n"
        f"Площадка: {quote(data['platform'])}\n"
        f"Категория: {quote(data.get('category') or 'не указана')}\n"
        f"Ссылка: {quote(data['product_link'])}\n"
        f"Цена: {quote(price)}\n"
        f"Размер / цвет / комплектация: {quote(details)}\n"
        f"Количество: {data['quantity']}\n"
        f"Вес: {quote(weight)}\n"
        f"Город: {quote(data['city'])}\n"
        f"Комментарий: {quote(comment)}\n\n"
        f"Статус: <b>{STATUSES['new']}</b>"
    )


def admin_order_text(order: sqlite3.Row) -> str:
    username = f"@{order['username']}" if order["username"] else "не указан"
    price = f"{order['price_cny']} ¥" if order["price_cny"] else "не указана"
    weight = f"{order['weight_kg']} кг" if order["weight_kg"] else "не указан"
    details = order["details"] or "не указаны"
    comment = order["comment"] or "нет"
    created = order["created_at"].replace("T", " ")
    return (
        f"<b>Заявка №{order['id']}</b>\n"
        f"Статус: <b>{STATUSES.get(order['status'], order['status'])}</b>\n"
        f"Создана: {quote(created)}\n\n"
        f"Клиент: {quote(order['full_name'] or 'не указано')}\n"
        f"Username: {quote(username)}\n"
        f"Telegram ID: <code>{order['user_id']}</code>\n"
        f"Площадка: {quote(order['platform'])}\n"
        f"Категория: {quote(order['category'] or 'не указана')}\n"
        f"Ссылка: {quote(order['product_link'])}\n"
        f"Цена: {quote(price)}\n"
        f"Размер / цвет / комплектация: {quote(details)}\n"
        f"Количество: {order['quantity']}\n"
        f"Вес: {quote(weight)}\n"
        f"Город: {quote(order['city'])}\n"
        f"Комментарий: {quote(comment)}"
    )


@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_screen(message.bot, message.chat.id,
        "Привет! Я бот <b>vrznv</b> 🇨🇳\n\n"
        "Здесь можно самостоятельно рассчитать примерную стоимость товара из Китая "
        "или оставить заявку на выкуп.\n\n"
        "Выбери, что нужно:",
        reply_markup=main_menu(),
    )


@router.message(Command("myid"))
async def command_myid(message: Message) -> None:
    await show_screen(message.bot, message.chat.id, f"Твой Telegram ID: <code>{message.from_user.id}</code>")


@router.message(Command("privacy"))
async def command_privacy(message: Message) -> None:
    await show_screen(message.bot, message.chat.id,
        "Для обработки заявки бот сохраняет Telegram ID, имя/username, параметры товара, "
        "город и комментарий. Эти сведения используются для связи по заявке и её сопровождения. "
        "Не отправляй в бот пароли, данные банковских карт или другие секретные сведения."
    )


@router.message(Command("cancel"))
async def command_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await show_screen(message.bot, message.chat.id, "Действие отменено. Возвращаю главное меню.", reply_markup=main_menu())


@router.callback_query(F.data == "flow:cancel")
async def callback_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отменено")
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id, "Действие отменено. Возвращаю главное меню.", reply_markup=main_menu())


@router.callback_query(F.data == "menu:home")
async def callback_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id, "Главное меню:", reply_markup=main_menu())


@router.callback_query(F.data == "menu:how")
async def callback_how(callback: CallbackQuery) -> None:
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id,
            "<b>Как проходит заказ</b>\n\n"
            "1. Ты отправляешь ссылку на товар.\n"
            "2. Указываешь размер, цвет и город.\n"
            "3. Уточняется наличие и рассчитывается заказ.\n"
            "4. После согласования условий оформляется выкуп.\n"
            "5. Доставка и получение согласуются по параметрам отправления.\n\n"
            "Ориентировочный срок доставки — около 25 дней.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="↩️ Назад", callback_data="menu:home")],
            ]),
        )


@router.callback_query(F.data == "menu:contact")
async def callback_contact(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.message:
        return
    if ADMIN_CONTACT and re.fullmatch(r"[A-Za-z0-9_]{5,32}", ADMIN_CONTACT):
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💬 Написать в чат", url=f"https://t.me/{ADMIN_CONTACT}")],
            [InlineKeyboardButton(text="↩️ В меню", callback_data="menu:home")],
        ])
        await show_screen(callback.bot, callback.message.chat.id, "Для связи можно написать менеджеру напрямую:", reply_markup=keyboard)
    else:
        await show_screen(callback.bot, callback.message.chat.id,
            "Чтобы связаться с менеджером, оставь заявку через бота. Он получит её и сможет написать тебе в Telegram."
        )


# Calculator flow
@router.callback_query(F.data == "menu:calc")
async def callback_calc(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Calculator.price)
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id,
            "<b>Калькулятор стоимости</b> 🧮\n\n" + money_input_hint(),
            reply_markup=cancel_keyboard(),
        )


@router.message(Calculator.price)
async def calculator_price(message: Message, state: FSMContext) -> None:
    try:
        price = parse_positive_decimal(message.text or "", "Цена")
    except ValueError as exc:
        await show_screen(message.bot, message.chat.id, str(exc))
        return
    await state.update_data(price_cny=str(price))
    await state.set_state(Calculator.weight)
    await show_screen(message.bot, message.chat.id,
        "Теперь введи примерный вес товара в килограммах. Например: 1 или 0,8.\n\n"
        "Доставка для предварительного расчёта — 800 ₽/кг.",
        reply_markup=cancel_keyboard(),
    )


@router.message(Calculator.weight)
async def calculator_weight(message: Message, state: FSMContext) -> None:
    try:
        weight = parse_positive_decimal(message.text or "", "Вес")
    except ValueError as exc:
        await show_screen(message.bot, message.chat.id, str(exc))
        return

    data = await state.get_data()
    price = Decimal(data["price_cny"])
    breakdown = calculate_total(price, weight)
    await state.clear()
    await show_screen(message.bot, message.chat.id,
        "<b>Предварительный расчёт vrznv</b>\n\n"
        f"Товар: {format_decimal(price)} ¥ × {format_decimal(RUB_PER_CNY)} ₽ = "
        f"{format_money(breakdown.goods_rub)} ₽\n"
        f"Доставка: {format_decimal(weight)} кг × {format_money(SHIPPING_PER_KG)} ₽ = "
        f"{format_money(breakdown.shipping_rub)} ₽\n\n"
        f"<b>Итого: {format_money(breakdown.total_rub)} ₽</b>\n\n"
        "Расчёт ориентировочный. Курс фиксируется на момент выкупа; его актуальность "
        "уточняется перед покупкой. Доставка зависит от города, фактического веса и объёма. "
        "Окончательную стоимость менеджер подтвердит перед выкупом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Оставить заявку на выкуп", callback_data="menu:order")],
            [InlineKeyboardButton(text="↩️ В главное меню", callback_data="menu:home")],
        ]),
    )


# Order intake flow
@router.callback_query(F.data == "menu:order")
async def callback_order(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(OrderForm.platform)
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id,
            "<b>Заявка на выкуп</b> 📦\n\nВыбери площадку, где нашёл товар:",
            reply_markup=platform_keyboard(),
        )


@router.callback_query(F.data.startswith("platform:"), OrderForm.platform)
async def order_platform(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    if key not in PLATFORMS:
        await callback.answer("Неизвестная площадка", show_alert=True)
        return
    await state.update_data(platform=PLATFORMS[key])
    await state.set_state(OrderForm.category)
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id, "Выбери категорию товара:", reply_markup=category_keyboard())


@router.callback_query(F.data.startswith("cat:"), OrderForm.category)
async def order_category(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    if key not in CATEGORIES:
        await callback.answer("Неизвестная категория", show_alert=True)
        return
    await state.update_data(category=CATEGORIES[key])
    await state.set_state(OrderForm.link)
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id,
            "Отправь ссылку на товар. Можно вставить её вместе с текстом из приложения — "
            "бот сам оставит только ссылку.",
            reply_markup=cancel_keyboard())


@router.message(OrderForm.link)
async def order_link(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    link = extract_link(raw)
    if not link:
        await show_screen(message.bot, message.chat.id,
            "Не нашёл в сообщении ссылку. Пришли её ещё раз — можно прямо с текстом из приложения. "
            "Для отмены /cancel.")
        return
    await state.update_data(product_link=link)
    await state.set_state(OrderForm.price)
    prefix = f"Из сообщения взята только ссылка: {quote(link)}\n\n" if raw != link else ""
    await show_screen(message.bot, message.chat.id,
        prefix + "Известна цена товара в юанях? Введи число или отправь 0, если пока не знаешь.")


@router.message(OrderForm.price)
async def order_price(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if raw == "0":
        price = None
    else:
        try:
            price = parse_positive_decimal(raw, "Цена")
        except ValueError as exc:
            await show_screen(message.bot, message.chat.id, str(exc) + " Либо отправь 0, если цена неизвестна.")
            return
    await state.update_data(price_cny=str(price) if price is not None else None)
    await state.set_state(OrderForm.details)
    await show_screen(message.bot, message.chat.id, "Укажи размер, цвет или комплектацию. Если не требуется — отправь 0.")


@router.message(OrderForm.details)
async def order_details(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    await state.update_data(details=None if value == "0" else value[:500])
    await state.set_state(OrderForm.quantity)
    await show_screen(message.bot, message.chat.id, "Сколько единиц товара нужно? Введи целое число, например 1.")


@router.message(OrderForm.quantity)
async def order_quantity(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (1 <= int(raw) <= 1000):
        await show_screen(message.bot, message.chat.id, "Укажи количество целым числом от 1 до 1000.")
        return
    await state.update_data(quantity=int(raw))
    await state.set_state(OrderForm.weight)
    await show_screen(message.bot, message.chat.id, "Известен примерный вес в килограммах? Введи число или 0, если пока неизвестен.")


@router.message(OrderForm.weight)
async def order_weight(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if raw == "0":
        weight = None
    else:
        try:
            weight = parse_positive_decimal(raw, "Вес")
        except ValueError as exc:
            await show_screen(message.bot, message.chat.id, str(exc) + " Либо отправь 0, если вес неизвестен.")
            return
    await state.update_data(weight_kg=str(weight) if weight is not None else None)
    await state.set_state(OrderForm.city)
    await show_screen(message.bot, message.chat.id, "В какой город нужна доставка?")


@router.message(OrderForm.city)
async def order_city(message: Message, state: FSMContext) -> None:
    city = (message.text or "").strip()
    if len(city) < 2 or len(city) > 100:
        await show_screen(message.bot, message.chat.id, "Укажи город (от 2 до 100 символов).")
        return
    await state.update_data(city=city)
    await state.set_state(OrderForm.comment)
    await show_screen(message.bot, message.chat.id, "Есть дополнительные пожелания или вопросы? Напиши их или отправь 0, чтобы пропустить.")


@router.message(OrderForm.comment)
async def order_comment(message: Message, state: FSMContext, bot: Bot) -> None:
    comment = (message.text or "").strip()
    await state.update_data(comment=None if comment == "0" else comment[:1000])
    data = await state.get_data()
    order_id = add_order(data, message)
    await state.clear()

    await show_screen(message.bot, message.chat.id,
        "✅ Заявка отправлена.\n\n"
        "Данные о товаре переданы. Менеджер проверит информацию и свяжется с тобой в Telegram.",
        reply_markup=main_menu()
    )

    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                customer_order_text(order_id, data, message),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Открыть заявку", callback_data=f"admin:order:{order_id}")]
                ]),
            )
        except Exception:
            logging.exception(
                "Не удалось отправить уведомление админу по заявке %s. "
                "Проверь, что админ хотя бы раз нажимал /start в боте.", order_id
            )
    else:
        logging.warning("ADMIN_ID не задан: уведомление по заявке №%s не отправлено.", order_id)


# Admin commands and callbacks
@router.message(Command("admin"))
async def command_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not is_admin(message.from_user.id):
        await show_screen(message.bot, message.chat.id, "Эта команда доступна только администратору.")
        return
    await show_screen(message.bot, message.chat.id, "<b>Админ-панель vrznv</b>", reply_markup=admin_menu_keyboard())


@router.callback_query(F.data == "admin:menu")
async def callback_admin_menu(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id, "<b>Админ-панель vrznv</b>", reply_markup=admin_menu_keyboard())


@router.callback_query(F.data == "admin:rates")
async def callback_admin_rates(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id,
            "<b>Текущие параметры расчёта</b>\n\n"
            f"Курс: {format_decimal(RUB_PER_CNY)} ₽ за 1 ¥\n"
            f"Доставка: около {format_money(SHIPPING_PER_KG)} ₽/кг\n"
            "Срок доставки: ориентировочно 25 дней\n\n"
            "Параметры находятся в файле pricing.py. Перед изменением проверь актуальные условия."
        )


@router.callback_query(F.data.startswith("admin:list:"))
async def callback_admin_list(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    mode = callback.data.rsplit(":", 1)[1]
    orders = get_orders(status="new" if mode == "new" else None, limit=15)
    await callback.answer()
    if not callback.message:
        return
    if not orders:
        await show_screen(callback.bot, callback.message.chat.id, "Заявок пока нет.", reply_markup=admin_menu_keyboard())
        return
    buttons = []
    for order in orders:
        user_label = order["username"] or order["full_name"] or str(order["user_id"])
        label = f"№{order['id']} · {user_label[:22]} · {STATUSES.get(order['status'], order['status'])}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"admin:order:{order['id']}")])
    buttons.append([InlineKeyboardButton(text="↩️ В админ-меню", callback_data="admin:menu")])
    await show_screen(callback.bot, callback.message.chat.id, "<b>Заявки</b> (последние 15):", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("admin:order:"))
async def callback_admin_order(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        order_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер", show_alert=True)
        return
    order = get_order(order_id)
    await callback.answer()
    if not callback.message:
        return
    if order is None:
        await show_screen(callback.bot, callback.message.chat.id, "Заявка не найдена.")
        return
    await show_screen(callback.bot, callback.message.chat.id, admin_order_text(order), reply_markup=admin_status_keyboard(order), disable_link_preview=True)


@router.callback_query(F.data.startswith("status:"))
async def callback_status(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        _, order_id_raw, status = callback.data.split(":", 2)
        order_id = int(order_id_raw)
    except ValueError:
        await callback.answer("Некорректные данные", show_alert=True)
        return
    if status not in STATUSES or not update_status(order_id, status):
        await callback.answer("Не удалось изменить статус", show_alert=True)
        return
    order = get_order(order_id)
    await callback.answer(f"Статус: {STATUSES[status]}")
    if callback.message and order:
        await show_screen(callback.bot, callback.message.chat.id, admin_order_text(order), reply_markup=admin_status_keyboard(order), disable_link_preview=True)
    # Уведомления клиенту: без номера заявки и без имени менеджера.
    if callback.bot and order and status in {"in_work", "bought", "shipping", "received", "declined"}:
        if status == "in_work":
            notice = "Заявка принята в работу. Менеджер согласует детали и напишет в этом чате."
        else:
            notice = (
                f"Статус заявки обновлён: <b>{STATUSES[status]}</b>.\n"
                "По вопросам можно написать в чат."
            )
        try:
            await callback.bot.send_message(order["user_id"], notice)
        except Exception:
            logging.exception("Не удалось уведомить клиента по заявке %s", order_id)
    # Завершённые заявки диалог больше не поддерживают.
    if order and status in {"received", "declined"}:
        close_dialogue(int(order["user_id"]))


@router.callback_query(F.data.startswith("reply:"))
async def callback_reply(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер", show_alert=True)
        return
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await state.clear()
    await state.update_data(reply_user_id=int(order["user_id"]), reply_order_id=order_id)
    await state.set_state(AdminReply.text)
    await callback.answer()
    if callback.message:
        await show_screen(callback.bot, callback.message.chat.id, f"Напиши сообщение клиенту по заявке №{order_id}. Для отмены отправь /cancel.")


@router.message(AdminReply.text)
async def admin_reply_text(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    text = (message.text or "").strip()
    if not text:
        await show_screen(message.bot, message.chat.id, "Сообщение не должно быть пустым. Напиши текст или /cancel.")
        return
    client_id = int(data["reply_user_id"])
    order_id = int(data["reply_order_id"])
    try:
        # Клиент получает только текст менеджера, без приписок.
        await bot.send_message(client_id, quote(text))
        set_dialogue(client_id, order_id)
        await show_screen(message.bot, message.chat.id,
            "Сообщение отправлено клиенту. Если клиент ответит в чат бота, "
            "ответ придёт сюда с кнопкой «Ответить клиенту».")
    except Exception:
        logging.exception("Не удалось отправить ответ клиенту")
        await show_screen(message.bot, message.chat.id, "Не удалось отправить сообщение. Возможно, клиент заблокировал бота.")
    await state.clear()


# Диалог по заявке: ответы клиента вне шагов заявки/калькулятора уходят менеджеру.
@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def client_dialogue(message: Message, bot: Bot) -> None:
    user = message.from_user
    text = (message.text or "").strip()
    if not text:
        return
    order_id = get_dialogue(user.id)
    if order_id is None or not ADMIN_ID:
        await show_screen(message.bot, message.chat.id,
            "Активного диалога по заявке сейчас нет. Оставь заявку или выбери действие в меню.",
            reply_markup=main_menu())
        return
    username = f"@{user.username}" if user.username else "без username"
    try:
        await bot.send_message(
            ADMIN_ID,
            f"💬 Ответ клиента по заявке №{order_id}\n"
            f"От: {quote(user.full_name)} ({quote(username)}, ID <code>{user.id}</code>)\n\n"
            f"{quote(text)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Ответить клиенту", callback_data=f"reply:{order_id}")]
            ]),
        )
    except Exception:
        logging.exception("Не удалось переслать ответ клиента админу по заявке %s", order_id)
        await show_screen(message.bot, message.chat.id, "Не удалось передать сообщение менеджеру. Попробуй позже.")
        return
    await show_screen(message.bot, message.chat.id,
        "Сообщение передано менеджеру. Ответ придёт в этот чат.",
        reply_markup=main_menu())


@router.errors()
async def on_error(event: ErrorEvent) -> bool:
    logging.error("Unhandled update error: %r", event.exception, exc_info=event.exception)
    if event.update.message:
        try:
            await show_screen(event.update.message.bot, event.update.message.chat.id, "Произошла техническая ошибка. Попробуй ещё раз или напиши в чат.")
        except Exception:
            pass
    return True


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Укажи его в .env локально или в переменных окружения на хостинге.")
    if not ADMIN_ID:
        logging.warning("ADMIN_ID не задан. Бот запустится, но уведомления и админ-панель будут недоступны.")
    else:
        logging.info("ADMIN_ID=%s: уведомления о новых заявках включены.", ADMIN_ID)

    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="myid", description="Показать мой Telegram ID"),
        BotCommand(command="cancel", description="Отменить действие"),
        BotCommand(command="privacy", description="Какие данные сохраняет бот"),
    ])
    logging.info("vrznv bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Bot stopped")