import asyncio
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

DB_PATH = Path("orders.db")
UPLOADS_DIR = Path("uploads")
UPLOADS_DIR.mkdir(exist_ok=True)

SERVICES = {
    "Авито — 990 ₽": 990,
    "Карточка Ozon/WB — 1 490 ₽": 1490,
    "Полный комплект — 2 990 ₽": 2990,
}

STATUSES = ["Новый", "В работе", "Готов", "Завершён"]

SERVICE, TITLE, DESC, PHOTO, CONTACT = range(5)

MAIN_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("Каталог услуг"), KeyboardButton("Оформить заказ")],
        [KeyboardButton("Мои заказы"), KeyboardButton("Связаться с менеджером")],
    ],
    resize_keyboard=True,
)


def get_admin_ids() -> set[int]:
    raw = os.getenv("ADMIN_IDS", "")
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                service TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                photo_path TEXT,
                contact TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Новый'
            )
            """
        )
        conn.commit()


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args) -> None:
        pass


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Привет! Это SMART VISUAL — оформление карточек и рекламных картинок для Авито, Ozon и WB.\n"
        "Выберите раздел в меню ниже:",
        reply_markup=MAIN_MENU,
    )


async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = ["Стартовые пакеты:"]
    for name, price in SERVICES.items():
        lines.append(f"• {name} (от {price} ₽)")
    await update.message.reply_text("\n".join(lines), reply_markup=MAIN_MENU)


async def manager_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    manager = os.getenv("MANAGER_USERNAME", "").strip().lstrip("@")
    if manager:
        text = (
            f"Напишите менеджеру в личку: @{manager}\n"
            f"Ссылка: https://t.me/{manager}\n"
            "Или оформите заявку через «Оформить заказ»."
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Написать менеджеру", url=f"https://t.me/{manager}")]]
        )
        await update.message.reply_text(text, reply_markup=keyboard)
        await update.message.reply_text("Меню:", reply_markup=MAIN_MENU)
    else:
        await update.message.reply_text(
            "Контакт менеджера пока не настроен. Оформите заявку через «Оформить заказ».",
            reply_markup=MAIN_MENU,
        )


async def my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, service, title, status FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (user_id,),
        ).fetchall()

    if not rows:
        await update.message.reply_text("У вас пока нет заказов.", reply_markup=MAIN_MENU)
        return

    text = "\n".join(f"#{r[0]} — {r[1]} | {r[2]} | Статус: {r[3]}" for r in rows)
    await update.message.reply_text(text, reply_markup=MAIN_MENU)


async def order_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    keyboard = [[KeyboardButton(name)] for name in SERVICES]
    keyboard.append([KeyboardButton("Отмена")])
    await update.message.reply_text(
        "Выберите услугу:",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True),
    )
    return SERVICE


async def order_service(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip()
    if choice == "Отмена":
        await update.message.reply_text("Оформление отменено.", reply_markup=MAIN_MENU)
        return ConversationHandler.END
    if choice not in SERVICES:
        await update.message.reply_text("Выберите услугу из списка кнопок.")
        return SERVICE

    context.user_data["service"] = choice
    await update.message.reply_text("Введите название товара:")
    return TITLE


async def order_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["title"] = update.message.text.strip()
    await update.message.reply_text("Опишите товар, характеристики и пожелания к стилю:")
    return DESC


async def order_desc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["desc"] = update.message.text.strip()
    await update.message.reply_text("Отправьте фото товара (или напишите «Пропустить»):")
    return PHOTO


async def order_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    photo_path = None
    if update.message.photo:
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()
        photo_path = str(UPLOADS_DIR / f"{update.effective_user.id}_{photo.file_unique_id}.jpg")
        await tg_file.download_to_drive(photo_path)
    elif (update.message.text or "").strip().lower() != "пропустить":
        await update.message.reply_text("Пришлите фото или напишите «Пропустить».")
        return PHOTO

    context.user_data["photo_path"] = photo_path
    await update.message.reply_text("Оставьте контакт для связи (@username или телефон):")
    return CONTACT


async def order_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    contact = update.message.text.strip()
    user = update.effective_user
    data = context.user_data
    photo_path = data.get("photo_path")

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO orders (user_id, username, service, title, description, photo_path, contact, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Новый')
            """,
            (
                user.id,
                user.username or "",
                data["service"],
                data["title"],
                data["desc"],
                photo_path,
                contact,
            ),
        )
        order_id = cur.lastrowid
        conn.commit()

    payment_url = os.getenv("PAYMENT_URL", "").strip()
    manager = os.getenv("MANAGER_USERNAME", "").strip().lstrip("@")
    buttons = []
    if payment_url.startswith(("http://", "https://")):
        buttons.append([InlineKeyboardButton("Перейти к оплате", url=payment_url)])
    if manager:
        buttons.append([InlineKeyboardButton("Уточнить у менеджера", url=f"https://t.me/{manager}")])

    client_text = f"Заявка #{order_id} принята! Статус: Новый."
    if not payment_url:
        client_text += "\nСсылка на оплату появится после согласования деталей с менеджером."

    if buttons:
        await update.message.reply_text(client_text, reply_markup=InlineKeyboardMarkup(buttons))
    await update.message.reply_text("Главное меню:", reply_markup=MAIN_MENU)

    username_line = f"@{user.username}" if user.username else "нет username"
    link_line = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"
    admin_text = (
        f"Новая заявка #{order_id}\n"
        f"Услуга: {data['service']}\n"
        f"Товар: {data['title']}\n"
        f"Описание: {data['desc']}\n"
        f"Контакт: {contact}\n"
        f"ID клиента: {user.id}\n"
        f"Аккаунт: {username_line} ({link_line})"
    )

    for admin_id in get_admin_ids():
        try:
            await context.bot.send_message(chat_id=admin_id, text=admin_text)
            if photo_path and Path(photo_path).exists():
                with open(photo_path, "rb") as f:
                    await context.bot.send_photo(
                        chat_id=admin_id,
                        photo=f,
                        caption=f"Фото к заявке #{order_id}",
                    )
        except Exception:
            pass

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Действие отменено.", reply_markup=MAIN_MENU)
    return ConversationHandler.END


async def admin_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in get_admin_ids():
        return
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, service, title, contact, status FROM orders ORDER BY id DESC LIMIT 15"
        ).fetchall()
    if not rows:
        await update.message.reply_text("Заявок пока нет.")
        return
    text = "\n".join(f"#{r[0]} [{r[4]}] {r[1]} — {r[2]} ({r[3]})" for r in rows)
    await update.message.reply_text(text)


async def all_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id in get_admin_ids():
        await admin_orders(update, context)
    else:
        await my_orders(update, context)


async def set_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in get_admin_ids():
        return
    args = context.args
    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text("Формат: /status <id> <Новый|В работе|Готов|Завершён>")
        return
    order_id = int(args[0])
    new_status = " ".join(args[1:])
    if new_status not in STATUSES:
        await update.message.reply_text(f"Допустимые статусы: {', '.join(STATUSES)}")
        return

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
        conn.commit()
    if cur.rowcount == 0:
        await update.message.reply_text("Заказ не найден.")
    else:
        await update.message.reply_text(f"Заказ #{order_id} → {new_status}")


async def deliver_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in get_admin_ids():
        return
    args = context.args
    if not args or not args[0].isdigit():
        await update.message.reply_text(
            "Отправьте фото или файл с подписью: /deliver <id_заказа> [комментарий]"
        )
        return

    order_id = int(args[0])
    note = " ".join(args[1:]).strip()

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id, title FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if not row:
            await update.message.reply_text("Заказ не найден.")
            return
        client_id, title = row
        conn.execute("UPDATE orders SET status = 'Готов' WHERE id = ?", (order_id,))
        conn.commit()

    caption = f"Готовый вариант по заказу #{order_id} ({title})."
    if note:
        caption += f"\n{note}"

    msg = update.message
    try:
        if msg.photo:
            await context.bot.send_photo(
                chat_id=client_id,
                photo=msg.photo[-1].file_id,
                caption=caption,
            )
        elif msg.document:
            await context.bot.send_document(
                chat_id=client_id,
                document=msg.document.file_id,
                caption=caption,
            )
        else:
            await context.bot.send_message(chat_id=client_id, text=caption)
        await update.message.reply_text(f"Материал по заказу #{order_id} отправлен клиенту, статус: Готов.")
    except Exception as exc:
        await update.message.reply_text(f"Не удалось отправить клиенту: {exc}")


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Не задана переменная окружения TELEGRAM_BOT_TOKEN")

    init_db()
    start_health_server()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(token).build()

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Regex("^Оформить заказ$"), order_start),
            CommandHandler("order", order_start),
        ],
        states={
            SERVICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_service)],
            TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_title)],
            DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_desc)],
            PHOTO: [
                MessageHandler(filters.PHOTO | (filters.TEXT & ~filters.COMMAND), order_photo)
            ],
            CONTACT: [MessageHandler(filters.TEXT & ~filters.COMMAND, order_contact)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("catalog", catalog))
    app.add_handler(CommandHandler("manager", manager_contact))
    app.add_handler(CommandHandler("orders", all_orders))
    app.add_handler(CommandHandler("admin_orders", admin_orders))
    app.add_handler(CommandHandler("status", set_status))
    app.add_handler(CommandHandler("deliver", deliver_order))
    app.add_handler(MessageHandler(filters.PHOTO & filters.CaptionRegex(r"^/deliver\b"), deliver_order))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/deliver\b"), deliver_order))
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.Regex("^Каталог услуг$"), catalog))
    app.add_handler(MessageHandler(filters.Regex("^Мои заказы$"), my_orders))
    app.add_handler(MessageHandler(filters.Regex("^Связаться с менеджером$"), manager_contact))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
