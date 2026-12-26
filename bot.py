import asyncio
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("smart_visual_bot")

DB_PATH = (os.getenv("DB_PATH") or "orders.db").strip() or "orders.db"
YANDEX_API = "https://cloud-api.yandex.net/v1/disk"

SERVICE, TITLE, DESCRIPTION, PHOTO, CONTACT = range(5)

SERVICES_CATALOG = [
    ("Авито — 990 ₽", "Оформление и продающий текст для объявления на Авито."),
    ("Карточки товаров", "Визуал и структура карточек для маркетплейсов."),
    ("Визуал / фото", "Обработка и подготовка фотографий товара."),
]


def get_bot_token() -> str:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN (или BOT_TOKEN) в Environment.")


def get_admin_chat_id() -> int:
    for name in ("ADMIN_CHAT_ID", "ADMIN_ID"):
        raw = (os.getenv(name) or "").strip()
        if raw:
            return int(raw)
    raise RuntimeError("Не задан ADMIN_CHAT_ID (или ADMIN_ID) в Environment.")


def get_manager_contact() -> str:
    for name in ("MANAGER_CONTACT", "MANAGER_USERNAME"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return "@Samohin"


def get_payment_url() -> str:
    for name in ("PAYMENT_URL", "BANK_PAYMENT_URL"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def get_yandex_folder() -> str:
    raw = (os.getenv("YANDEX_FOLDER") or "/Заказы").strip()
    return "/" + raw.strip("/")


def get_openai_config() -> tuple[str, str, str]:
    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    base_url = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip().rstrip("/")
    model = (os.getenv("OPENAI_MODEL") or "gpt-4o-mini").strip()
    return api_key, base_url, model


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    return cleaned or "file.jpg"


async def ensure_yandex_folder(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    folder: str,
) -> None:
    parts = [p for p in folder.split("/") if p]
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        resp = await client.put(
            f"{YANDEX_API}/resources",
            headers=headers,
            params={"path": current},
        )
        if resp.status_code in (200, 201):
            logger.info("Я.Диск: создана папка %s", current)
        elif resp.status_code == 409:
            continue
        else:
            logger.error(
                "Я.Диск: ошибка создания папки %s (HTTP %s): %s",
                current,
                resp.status_code,
                resp.text[:500],
            )
            resp.raise_for_status()


async def upload_to_yandex(file_url: str, file_name: str) -> str:
    token = (os.environ.get("YANDEX_TOKEN") or "").strip()
    if not token:
        raise ValueError("Переменная YANDEX_TOKEN не задана на Render.")

    folder = get_yandex_folder()
    safe_name = _safe_filename(file_name)
    remote_path = f"{folder}/{safe_name}"
    headers = {"Authorization": f"OAuth {token}"}

    async with httpx.AsyncClient(timeout=30.0) as client:
        await ensure_yandex_folder(client, headers, folder)

        resp = await client.get(
            f"{YANDEX_API}/resources/upload",
            params={"path": remote_path, "overwrite": "true"},
            headers=headers,
        )
        if resp.status_code >= 400:
            logger.error(
                "Я.Диск: ошибка получения upload URL для %s (HTTP %s): %s",
                remote_path,
                resp.status_code,
                resp.text[:500],
            )
            resp.raise_for_status()
        upload_url = resp.json().get("href")
        if not upload_url:
            raise RuntimeError(f"Я.Диск: нет href в ответе upload для {remote_path}")

        file_resp = await client.get(file_url)
        if file_resp.status_code >= 400:
            logger.error(
                "Telegram: ошибка скачивания файла %s (HTTP %s)",
                file_url,
                file_resp.status_code,
            )
            file_resp.raise_for_status()

        put_resp = await client.put(upload_url, content=file_resp.content)
        if put_resp.status_code >= 400:
            logger.error(
                "Я.Диск: ошибка загрузки файла %s (HTTP %s): %s",
                remote_path,
                put_resp.status_code,
                put_resp.text[:500],
            )
            put_resp.raise_for_status()

        pub_resp = await client.put(
            f"{YANDEX_API}/resources/publish",
            params={"path": remote_path},
            headers=headers,
        )
        if pub_resp.status_code >= 400:
            logger.error(
                "Я.Диск: ошибка публикации %s (HTTP %s): %s",
                remote_path,
                pub_resp.status_code,
                pub_resp.text[:500],
            )
            pub_resp.raise_for_status()

        meta_resp = await client.get(
            f"{YANDEX_API}/resources",
            params={"path": remote_path},
            headers=headers,
        )
        if meta_resp.status_code >= 400:
            logger.error(
                "Я.Диск: ошибка чтения метаданных %s (HTTP %s): %s",
                remote_path,
                meta_resp.status_code,
                meta_resp.text[:500],
            )
            meta_resp.raise_for_status()

        public_url = meta_resp.json().get("public_url")
        if not public_url:
            raise RuntimeError(f"Я.Диск: не получен public_url для {remote_path}")

        logger.info("Я.Диск: файл загружен %s -> %s", remote_path, public_url)
        return public_url


async def generate_ai_draft(order: dict, feedback: str | None = None) -> str:
    api_key, base_url, model = get_openai_config()
    if not api_key:
        raise RuntimeError("Не задан OPENAI_API_KEY в Environment.")

    photo_line = order.get("photo_url") or "нет"
    feedback_block = (
        f"\nКомментарий заказчика/админа на доработку: {feedback}"
        if feedback
        else ""
    )

    system_prompt = (
        "Ты старший копирайтер, маркетолог и продюсер визуала для e-commerce и Авито. "
        "По заявке клиента подготовь готовый пакет на русском языке без воды:\n"
        "1. Заголовок и продающий текст объявления/поста\n"
        "2. Описание товара/услуги (выгоды, характеристики, закрытие возражений)\n"
        "3. Структура карточки (блоки слайдов/экранов 1..5 с короткими текстами)\n"
        "4. ТЗ на визуал/фото (свет, ракурс, фон, акценты)"
    )

    user_prompt = (
        f"Заявка #{order['order_id']}\n"
        f"Услуга: {order['service']}\n"
        f"Товар/тема: {order['title']}\n"
        f"Описание от клиента: {order['description']}\n"
        f"Фото (Я.Диск): {photo_line}"
        f"{feedback_block}"
    )

    payload = {
        "model": model,
        "temperature": 0.7,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=payload,
        )
        if resp.status_code >= 400:
            logger.error(
                "ИИ: ошибка генерации для заявки #%s (HTTP %s): %s",
                order["order_id"],
                resp.status_code,
                resp.text[:500],
            )
            resp.raise_for_status()

        data = resp.json()
        choices = data.get("choices") or []
        content = (
            ((choices[0].get("message") or {}).get("content") or "").strip()
            if choices
            else ""
        )
        if not content:
            raise RuntimeError("ИИ вернул пустой ответ.")
        return content


def start_health_server() -> None:
    port_raw = (os.getenv("PORT") or "").strip()
    if not port_raw:
        return
    port = int(port_raw)

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Порт %s открыт для проверки Render.", port)


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT,
                service TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                photo_url TEXT,
                contact TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                ai_draft TEXT,
                ai_feedback TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "ai_draft" not in cols:
            conn.execute("ALTER TABLE orders ADD COLUMN ai_draft TEXT")
        if "ai_feedback" not in cols:
            conn.execute("ALTER TABLE orders ADD COLUMN ai_feedback TEXT")
        if "updated_at" not in cols:
            conn.execute("ALTER TABLE orders ADD COLUMN updated_at TIMESTAMP")
        conn.commit()


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("Каталог услуг"), KeyboardButton("Оформить заказ")],
            [KeyboardButton("Мои заказы"), KeyboardButton("Связаться с менеджером")],
        ],
        resize_keyboard=True,
    )


def services_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("Авито — 990 ₽"), KeyboardButton("Карточки товаров")],
            [KeyboardButton("Визуал / фото"), KeyboardButton("Отмена")],
        ],
        resize_keyboard=True,
    )


def photo_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("Без фото"), KeyboardButton("Отмена")]],
        resize_keyboard=True,
    )


def admin_review_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Одобрить и отправить", callback_data=f"ai_send:{order_id}"),
                InlineKeyboardButton("На доработку", callback_data=f"ai_retry:{order_id}"),
            ],
            [
                InlineKeyboardButton("Отклонить", callback_data=f"ai_reject:{order_id}"),
            ],
        ]
    )


def payment_kb(payment_url: str) -> InlineKeyboardMarkup | None:
    if not payment_url:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Перейти к оплате", url=payment_url)]]
    )


async def send_review_card(
    context: ContextTypes.DEFAULT_TYPE,
    admin_chat_id: int,
    order: dict,
    draft_text: str,
) -> None:
    photo_line = order.get("photo_url") or "—"
    header = (
        f"ИИ подготовил черновик по заявке #{order['order_id']}\n"
        f"Услуга: {order['service']}\n"
        f"Товар: {order['title']}\n"
        f"Описание: {order['description']}\n"
        f"Контакт: {order['contact']}\n"
        f"Фото с диска: {photo_line}\n\n"
        f"--- ЧЕРНОВИК ---\n{draft_text}"
    )
    await context.bot.send_message(
        chat_id=admin_chat_id,
        text=header[:4096],
        reply_markup=admin_review_kb(order["order_id"]),
    )


async def run_ai_pipeline(
    context: ContextTypes.DEFAULT_TYPE,
    order_id: str,
    feedback: str | None = None,
) -> None:
    admin_chat_id = get_admin_chat_id()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not row:
            return
        conn.execute(
            "UPDATE orders SET status = 'ai_processing', ai_feedback = ?, updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
            (feedback, order_id),
        )
        order = dict(row)

    try:
        draft = await generate_ai_draft(order, feedback=feedback)
    except Exception as exc:
        logger.error("Пайплайн ИИ упал для заявки #%s: %s", order_id, exc)
        with get_db() as conn:
            conn.execute(
                "UPDATE orders SET status = 'review_required', updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
                (order_id,),
            )
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text=(
                f"Заявка #{order_id}: ИИ не смог сгенерировать черновик ({exc}). "
                "Можно нажать «На доработку» для повтора или «Отклонить»."
            ),
            reply_markup=admin_review_kb(order_id),
        )
        return

    with get_db() as conn:
        conn.execute(
            "UPDATE orders SET status = 'review_required', ai_draft = ?, updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
            (draft, order_id),
        )

    await send_review_card(context, admin_chat_id, order, draft)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "Привет. Выбери раздел в меню ниже.",
        reply_markup=main_menu_kb(),
    )
    return ConversationHandler.END


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    context.bot_data.pop("awaiting_feedback_order_id", None)
    await update.message.reply_text("Действие отменено.", reply_markup=main_menu_kb())
    return ConversationHandler.END


async def show_catalog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = ["Каталог услуг:"]
    for name, desc in SERVICES_CATALOG:
        lines.append(f"• {name} — {desc}")
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())


async def show_my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    status_map = {
        "new": "Новый",
        "ai_processing": "ИИ разрабатывает",
        "review_required": "На проверке",
        "done": "Готово",
        "rejected": "Отклонён",
    }
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT order_id, service, title, status
            FROM orders
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (user_id,),
        ).fetchall()

    if not rows:
        await update.message.reply_text("У тебя пока нет заявок.", reply_markup=main_menu_kb())
        return

    lines = [
        f"#{r['order_id']} — {r['service']} | {r['title']} | Статус: {status_map.get(r['status'], r['status'])}"
        for r in rows
    ]
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())


async def contact_manager(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    manager = get_manager_contact()
    handle = manager if manager.startswith("@") else f"@{manager}"
    await update.message.reply_text(
        f"Связаться с менеджером: {handle}",
        reply_markup=main_menu_kb(),
    )


async def order_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Выбери услугу:", reply_markup=services_kb())
    return SERVICE


async def order_service(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    service = (update.message.text or "").strip()
    if service == "Отмена":
        return await cmd_cancel(update, context)
    if not service:
        await update.message.reply_text("Выбери услугу кнопкой ниже.")
        return SERVICE
    context.user_data["service"] = service
    await update.message.reply_text(
        "Напиши заголовок заказа (например, название товара):",
        reply_markup=ReplyKeyboardRemove(),
    )
    return TITLE


async def order_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    title = (update.message.text or "").strip()
    if not title:
        await update.message.reply_text("Заголовок не может быть пустым.")
        return TITLE
    context.user_data["title"] = title
    await update.message.reply_text("Опиши задачу коротко:")
    return DESCRIPTION


async def order_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    description = (update.message.text or "").strip()
    if not description:
        await update.message.reply_text("Описание не может быть пустым.")
        return DESCRIPTION
    context.user_data["description"] = description
    await update.message.reply_text(
        "Отправь фото или нажми «Без фото».",
        reply_markup=photo_kb(),
    )
    return PHOTO


async def order_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    file_id = update.message.photo[-1].file_id
    context.user_data["photo_file_id"] = file_id
    await update.message.reply_text(
        "Укажи контакт для связи (телефон или @username):",
        reply_markup=ReplyKeyboardRemove(),
    )
    return CONTACT


async def order_no_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["photo_file_id"] = None
    await update.message.reply_text(
        "Укажи контакт для связи (телефон или @username):",
        reply_markup=ReplyKeyboardRemove(),
    )
    return CONTACT


async def order_photo_invalid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Пришли картинку или нажми «Без фото».")
    return PHOTO


async def order_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    contact = (update.message.text or "").strip()
    if not contact:
        await update.message.reply_text("Контакт не может быть пустым.")
        return CONTACT

    user = update.effective_user
    admin_chat_id = get_admin_chat_id()
    order_id = uuid.uuid4().hex[:8]
    service = context.user_data["service"]
    title = context.user_data["title"]
    description = context.user_data["description"]
    photo_file_id = context.user_data.get("photo_file_id")

    public_photo_url = None
    if photo_file_id:
        status_msg = await update.message.reply_text("Загружаю фото на Яндекс.Диск...")
        try:
            bot_file = await context.bot.get_file(photo_file_id)
            file_name = f"order_{order_id}_{user.id}.jpg"
            public_photo_url = await upload_to_yandex(bot_file.file_path, file_name)
        except Exception as exc:
            logger.error("Ошибка загрузки на Я.Диск для заявки #%s: %s", order_id, exc)
            await status_msg.edit_text("Не удалось сохранить фото в облако, но заявку принимаем.")
        else:
            await status_msg.delete()

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, user_id, username, service, title, description, photo_url, contact, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ai_processing')
            """,
            (
                order_id,
                user.id,
                user.username,
                service,
                title,
                description,
                public_photo_url,
                contact,
            ),
        )

    username = f"@{user.username}" if user.username else "—"
    text_lines = [
        f"Новая заявка #{order_id} — ИИ взял в работу",
        f"Услуга: {service}",
        f"Товар: {title}",
        f"Описание: {description}",
        f"Контакт: {contact}",
        f"ID клиента: {user.id}",
        f"Аккаунт: {username}",
    ]
    if public_photo_url:
        text_lines.append(f"\nФото с диска: {public_photo_url}")

    admin_delivered = True
    try:
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text="\n".join(text_lines)[:4096],
        )
    except TelegramError as exc:
        admin_delivered = False
        logger.error("Не удалось доставить заявку #%s в ADMIN_CHAT_ID=%s: %s", order_id, admin_chat_id, exc)

    context.user_data.clear()
    payment_url = get_payment_url()
    pay_kb = payment_kb(payment_url)

    if admin_delivered:
        reply = (
            f"Заявка #{order_id} принята. ИИ уже готовит текст, карточку и описание, "
            "после проверки пришлём результат."
        )
        if pay_kb:
            reply += f"\n\nОплатить заказ можно по ссылке: {payment_url}"
    else:
        reply = (
            f"Заявка #{order_id} сохранена, но отправка менеджеру не прошла. "
            "Проверь ADMIN_CHAT_ID."
        )

    await update.message.reply_text(reply, reply_markup=main_menu_kb())
    if admin_delivered and pay_kb:
        await update.message.reply_text(
            "Кнопка для перехода к оплате:",
            reply_markup=pay_kb,
        )

    asyncio.create_task(run_ai_pipeline(context, order_id))
    return ConversationHandler.END


async def admin_ai_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    admin_chat_id = get_admin_chat_id()
    if query.message and query.message.chat_id != admin_chat_id:
        return

    action, order_id = query.data.split(":", 1)

    with get_db() as conn:
        row = conn.execute(
            "SELECT user_id, ai_draft FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not row:
            return
        client_user_id = row["user_id"]
        draft = row["ai_draft"] or ""

    if action == "ai_retry":
        context.bot_data["awaiting_feedback_order_id"] = order_id
        await query.message.reply_text(
            f"Напиши комментарий для доработки заявки #{order_id} (или /cancel для отмены):"
        )
        return

    if action == "ai_reject":
        with get_db() as conn:
            conn.execute(
                "UPDATE orders SET status = 'rejected', updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
                (order_id,),
            )
        try:
            await query.edit_message_text(text=(query.message.text or "") + "\n\nСтатус: Отклонена")
        except TelegramError as exc:
            logger.warning("Не удалось обновить карточку: %s", exc)
        try:
            await context.bot.send_message(
                chat_id=client_user_id,
                text=f"К сожалению, заявка #{order_id} отклонена.",
            )
        except TelegramError as exc:
            logger.warning("Не удалось уведомить клиента %s: %s", client_user_id, exc)
        return

    if action == "ai_send":
        with get_db() as conn:
            conn.execute(
                "UPDATE orders SET status = 'done', updated_at = CURRENT_TIMESTAMP WHERE order_id = ?",
                (order_id,),
            )
        try:
            await query.edit_message_text(text=(query.message.text or "") + "\n\nСтатус: Отправлено клиенту")
        except TelegramError as exc:
            logger.warning("Не удалось обновить карточку: %s", exc)
        try:
            await context.bot.send_message(
                chat_id=client_user_id,
                text=f"Готовый результат по заявке #{order_id}:\n\n{draft}"[:4096],
            )
        except TelegramError as exc:
            logger.warning("Не удалось отправить результат клиенту %s: %s", client_user_id, exc)


async def admin_feedback_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admin_chat_id = get_admin_chat_id()
    if update.effective_chat.id != admin_chat_id:
        return
    order_id = context.bot_data.pop("awaiting_feedback_order_id", None)
    if not order_id:
        return

    feedback = (update.message.text or "").strip()
    await update.message.reply_text(f"Передаю правки ИИ по заявке #{order_id}...")
    asyncio.create_task(run_ai_pipeline(context, order_id, feedback=feedback))


def main() -> None:
    token = get_bot_token()
    admin_chat_id = get_admin_chat_id()
    init_db()
    start_health_server()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(token).build()

    conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Оформить заказ$"), order_start)],
        states={
            SERVICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_service)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_title)],
            DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_description)],
            PHOTO: [
                MessageHandler(filters.PHOTO, order_photo),
                MessageHandler(filters.Regex("^Без фото$"), order_no_photo),
                MessageHandler(filters.Regex("^Отмена$"), cmd_cancel),
                MessageHandler(filters.ALL & ~filters.COMMAND, order_photo_invalid),
            ],
            CONTACT: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_contact)],
        },
        fallbacks=[
            CommandHandler("cancel", cmd_cancel),
            MessageHandler(filters.Regex("^Отмена$"), cmd_cancel),
        ],
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.Regex("^Каталог услуг$"), show_catalog))
    app.add_handler(MessageHandler(filters.Regex("^Мои заказы$"), show_my_orders))
    app.add_handler(MessageHandler(filters.Regex("^Связаться с менеджером$"), contact_manager))
    app.add_handler(CallbackQueryHandler(admin_ai_decision, pattern=r"^ai_(send|retry|reject):"))
    app.add_handler(
        MessageHandler(
            filters.Chat(chat_id=admin_chat_id) & filters.TEXT & ~filters.COMMAND,
            admin_feedback_message,
        )
    )

    logger.info("Запуск бота (ADMIN_CHAT_ID=%s)...", admin_chat_id)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
