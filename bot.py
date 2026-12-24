import asyncio
import logging
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramConflictError
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("smart_visual_bot")

DB_PATH = os.getenv("DB_PATH", "orders.db").strip() or "orders.db"

router = Router()


def load_config() -> tuple[str, int]:
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token or ":" not in token:
        logger.error("BOT_TOKEN не задан или имеет неверный формат.")
        sys.exit(1)

    raw_admin_id = (os.getenv("ADMIN_CHAT_ID") or "").strip()
    try:
        admin_chat_id = int(raw_admin_id)
    except ValueError:
        logger.error("ADMIN_CHAT_ID должен быть целым числом, получено: %r", raw_admin_id)
        sys.exit(1)

    return token, admin_chat_id


class OrderStates(StatesGroup):
    service = State()
    title = State()
    description = State()
    photo = State()
    contact = State()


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
                photo_file_id TEXT,
                contact TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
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
        keyboard=[[KeyboardButton(text="Оформить заказ")]],
        resize_keyboard=True,
    )


def services_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Авито"), KeyboardButton(text="Карточки товаров")],
            [KeyboardButton(text="Визуал / фото"), KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True,
    )


def photo_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Без фото"), KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True,
    )


def admin_order_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="В работу", callback_data=f"order_ok:{order_id}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"order_no:{order_id}"),
            ]
        ]
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет. Нажми «Оформить заказ», чтобы отправить заявку.",
        reply_markup=main_menu_kb(),
    )


@router.message(F.text == "Отмена")
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Заявка отменена.", reply_markup=main_menu_kb())


@router.message(F.text == "Оформить заказ")
async def order_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(OrderStates.service)
    await message.answer("Выбери услугу:", reply_markup=services_kb())


@router.message(OrderStates.service)
async def order_service(message: Message, state: FSMContext) -> None:
    service = (message.text or "").strip()
    if not service:
        await message.answer("Выбери услугу кнопкой ниже.")
        return
    await state.update_data(service=service)
    await state.set_state(OrderStates.title)
    await message.answer("Напиши заголовок заказа:", reply_markup=ReplyKeyboardRemove())


@router.message(OrderStates.title)
async def order_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("Заголовок не может быть пустым.")
        return
    await state.update_data(title=title)
    await state.set_state(OrderStates.description)
    await message.answer("Опиши задачу коротко:")


@router.message(OrderStates.description)
async def order_description(message: Message, state: FSMContext) -> None:
    description = (message.text or "").strip()
    if not description:
        await message.answer("Описание не может быть пустым.")
        return
    await state.update_data(description=description)
    await state.set_state(OrderStates.photo)
    await message.answer("Отправь фото или нажми «Без фото».", reply_markup=photo_kb())


@router.message(OrderStates.photo, F.photo)
async def order_photo(message: Message, state: FSMContext) -> None:
    file_id = message.photo[-1].file_id
    await state.update_data(photo_file_id=file_id)
    await state.set_state(OrderStates.contact)
    await message.answer(
        "Укажи контакт для связи (телефон или @username):",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(OrderStates.photo, F.text == "Без фото")
async def order_no_photo(message: Message, state: FSMContext) -> None:
    await state.update_data(photo_file_id=None)
    await state.set_state(OrderStates.contact)
    await message.answer(
        "Укажи контакт для связи (телефон или @username):",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(OrderStates.photo)
async def order_photo_invalid(message: Message) -> None:
    await message.answer("Пришли картинку или нажми «Без фото».")


async def send_order_to_admin(bot: Bot, admin_chat_id: int, order: dict) -> None:
    username = f"@{order['username']}" if order.get("username") else "—"
    text = (
        f"Заявка #{order['order_id']}\n"
        f"Услуга: {order['service']}\n"
        f"Заголовок: {order['title']}\n"
        f"Описание: {order['description']}\n"
        f"Контакт: {order['contact']}\n"
        f"Клиент: {username} (ID: {order['user_id']})"
    )
    kb = admin_order_kb(order["order_id"])

    if order.get("photo_file_id"):
        await bot.send_photo(
            chat_id=admin_chat_id,
            photo=order["photo_file_id"],
            caption=text[:1024],
            reply_markup=kb,
        )
    else:
        await bot.send_message(
            chat_id=admin_chat_id,
            text=text,
            reply_markup=kb,
        )


@router.message(OrderStates.contact)
async def order_contact(message: Message, state: FSMContext, bot: Bot) -> None:
    contact = (message.text or "").strip()
    if not contact:
        await message.answer("Контакт не может быть пустым.")
        return

    admin_chat_id = int(os.environ["ADMIN_CHAT_ID"].strip())
    data = await state.get_data()
    order_id = uuid.uuid4().hex[:8]
    order = {
        "order_id": order_id,
        "user_id": message.from_user.id,
        "username": message.from_user.username,
        "service": data["service"],
        "title": data["title"],
        "description": data["description"],
        "photo_file_id": data.get("photo_file_id"),
        "contact": contact,
    }

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, user_id, username, service, title, description, photo_file_id, contact
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order["order_id"],
                order["user_id"],
                order["username"],
                order["service"],
                order["title"],
                order["description"],
                order["photo_file_id"],
                order["contact"],
            ),
        )

    await send_order_to_admin(bot, admin_chat_id, order)
    await state.clear()
    await message.answer(
        f"Заявка #{order_id} принята. Скоро свяжемся.",
        reply_markup=main_menu_kb(),
    )


@router.callback_query(F.data.startswith(("order_ok:", "order_no:")))
async def admin_order_decision(callback: CallbackQuery, bot: Bot) -> None:
    admin_chat_id = int(os.environ["ADMIN_CHAT_ID"].strip())
    if callback.message and callback.message.chat.id != admin_chat_id:
        await callback.answer("Нет прав", show_alert=True)
        return

    action, order_id = callback.data.split(":", 1)
    new_status = "in_progress" if action == "order_ok" else "rejected"
    status_label = "В работе" if action == "order_ok" else "Отклонена"

    with get_db() as conn:
        row = conn.execute(
            "SELECT user_id, status FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not row:
            await callback.answer("Заявка не найдена", show_alert=True)
            return
        conn.execute(
            "UPDATE orders SET status = ? WHERE order_id = ?",
            (new_status, order_id),
        )
        client_user_id = row["user_id"]

    await callback.answer(f"Статус: {status_label}")

    if callback.message:
        suffix = f"\n\nСтатус: {status_label}"
        try:
            if callback.message.photo:
                await callback.message.edit_caption(
                    caption=(callback.message.caption or "")[: 1024 - len(suffix)] + suffix
                )
            else:
                await callback.message.edit_text((callback.message.text or "") + suffix)
        except Exception as exc:
            logger.warning("Не удалось обновить карточку админа: %s", exc)

    try:
        client_text = (
            f"По заявке #{order_id} статус обновлён: {status_label}."
            if action == "order_ok"
            else f"К сожалению, заявка #{order_id} отклонена."
        )
        await bot.send_message(chat_id=client_user_id, text=client_text)
    except Exception as exc:
        logger.warning("Не удалось уведомить клиента %s: %s", client_user_id, exc)


async def main() -> None:
    token, _ = load_config()
    init_db()

    bot = Bot(token=token)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)

    while True:
        try:
            logger.info("Запуск polling...")
            await dp.start_polling(bot)
            break
        except TelegramConflictError:
            logger.warning("Конфликт polling (другой экземпляр ещё закрывается). Повтор через 5 сек...")
            await asyncio.sleep(5)
        except Exception:
            logger.exception("Неожиданная ошибка polling. Повтор через 5 сек...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
