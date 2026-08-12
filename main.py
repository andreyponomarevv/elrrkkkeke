import asyncio
import logging
import os
from typing import Dict

import aiosqlite
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder

from pyrogram import Client
from pyrogram.enums import ChatType
from pyrogram.errors import (
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeInvalid,
    SessionPasswordNeeded,
)

# ================= 1. ЛОГИРОВАНИЕ =================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8")
    ]
)
logger = logging.getLogger("BroadcastBot")

# ================= 2. КОНФИГУРАЦИЯ И .ENV =================
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_ID_RAW = os.getenv("API_ID")
API_HASH = os.getenv("API_HASH")
RAW_USERS = os.getenv("ALLOWED_USERS", "")

if not BOT_TOKEN or not API_ID_RAW or not API_HASH:
    raise ValueError("ОШИБКА: Проверьте файл .env! Не найдены BOT_TOKEN, API_ID или API_HASH.")

API_ID = int(API_ID_RAW)
ALLOWED_USERS = [int(uid.strip()) for uid in RAW_USERS.split(",") if uid.strip()]
DB_PATH = "bot_data.db"

# Глобальный словарь для отслеживания активных задач {phone: asyncio.Task}
ACTIVE_TASKS: Dict[str, asyncio.Task] = {}


# ================= 3. БАЗА ДАННЫХ SQLITE (ТОЛЬКО ДЛЯ АККАУНТОВ И ТЕКСТА) =================
async def init_db():
    """Инициализация базы данных SQLite"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                phone TEXT PRIMARY KEY,
                session TEXT NOT NULL,
                name TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        await db.execute("""
            INSERT OR IGNORE INTO settings (key, value)
            VALUES ('broadcast_text', 'Ваш текст рассылки по умолчанию')
        """)
        await db.commit()

async def get_broadcast_text() -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key = 'broadcast_text'") as cursor:
            row = await cursor.fetchone()
            return row[0] if row else "Текст не задан"

async def set_broadcast_text(text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE settings SET value = ? WHERE key = 'broadcast_text'", (text,))
        await db.commit()

async def add_account_db(phone: str, session: str, name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO accounts (phone, session, name) VALUES (?, ?, ?) "
            "ON CONFLICT(phone) DO UPDATE SET session = excluded.session, name = excluded.name",
            (phone, session, name)
        )
        await db.commit()

async def get_accounts_db() -> Dict[str, Dict[str, str]]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT phone, session, name FROM accounts") as cursor:
            rows = await cursor.fetchall()
            return {row[0]: {"session": row[1], "name": row[2]} for row in rows}


# ================= 4. FSM И ИНИЦИАЛИЗАЦИЯ БОТА =================
class AddAccount(StatesGroup):
    phone = State()
    code = State()
    two_fa = State()

class SetText(StatesGroup):
    text = State()

class LaunchBroadcast(StatesGroup):
    select_acc = State()
    delay_between_chats = State()
    delay_between_rounds = State()

bot = Bot(token=BOT_TOKEN)
# Используем простейший MemoryStorage: данные шагов живут в оперативной памяти
dp = Dispatcher(storage=MemoryStorage())

@dp.message.outer_middleware()
async def check_access(handler, event: types.Message, data):
    if event.from_user and event.from_user.id not in ALLOWED_USERS:
        await event.answer("⛔ У вас нет доступа к этому боту.")
        return
    return await handler(event, data)

@dp.callback_query.outer_middleware()
async def check_access_cb(handler, event: types.CallbackQuery, data):
    if event.from_user and event.from_user.id not in ALLOWED_USERS:
        await event.answer("⛔ У вас нет доступа.", show_alert=True)
        return
    return await handler(event, data)


# ================= 5. ИНТЕРФЕЙС И ХЕНДЛЕРЫ =================
async def main_kb():
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Добавить аккаунт", callback_data="add_acc")
    builder.button(text="✏ Изменить текст", callback_data="set_text")
    builder.button(text="🚀 Запустить рассылку", callback_data="start_broadcast")
    
    if ACTIVE_TASKS:
        builder.button(text=f"⏹ Остановить рассылку ({len(ACTIVE_TASKS)})", callback_data="stop_menu")
        
    builder.adjust(1)
    return builder.as_markup()

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    text = await get_broadcast_text()
    accounts = await get_accounts_db()
    
    await message.answer(
        f"🤖 **Панель управления рассылкой**\n\n"
        f"**Текущий текст рассылки:**\n`{text}`\n\n"
        f"**Подключено аккаунтов в БД:** {len(accounts)}\n"
        f"**Активных рассылок:** {len(ACTIVE_TASKS)}",
        parse_mode="Markdown",
        reply_markup=await main_kb()
    )

# --- Добавление аккаунта ---
@dp.callback_query(F.data == "add_acc")
async def start_add_acc(call: types.CallbackQuery, state: FSMContext):
    await call.message.answer("📲 Введите номер телефона (`+79991112233`):", parse_mode="Markdown")
    await state.set_state(AddAccount.phone)
    await call.answer()

@dp.message(AddAccount.phone)
async def process_phone(message: types.Message, state: FSMContext):
    phone = message.text.strip().replace(" ", "").replace("-", "")
    client = Client(f"sessions/{phone}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
    await client.connect()
    
    try:
        sent_code = await client.send_code(phone)
        # Сохраняем клиент напрямую в состояние (MemoryStorage это легко позволяет!)
        await state.update_data(client=client, phone=phone, phone_code_hash=sent_code.phone_code_hash)
        
        await message.answer("📩 Введите код подтверждения из Telegram:")
        await state.set_state(AddAccount.code)
    except Exception as e:
        logger.error(f"Ошибка отправки кода на {phone}: {e}")
        await client.disconnect()
        await message.answer(f"❌ Ошибка отправки кода: {e}")
        await state.clear()

@dp.message(AddAccount.code)
async def process_code(message: types.Message, state: FSMContext):
    data = await state.get_data()
    client: Client = data.get("client")
    phone = data.get("phone")
    
    if not client:
        await message.answer("❌ Сессия не найдена. Попробуйте заново.")
        await state.clear()
        return

    try:
        await client.sign_in(phone, data["phone_code_hash"], message.text.strip())
        session_str = await client.export_session_string()
        me = await client.get_me()
        
        await add_account_db(phone, session_str, me.first_name or "Без имени")
        await client.disconnect()
        
        logger.info(f"Аккаунт {phone} ({me.first_name}) успешно добавлен.")
        await message.answer(f"✅ Аккаунт **{me.first_name}** (`{phone}`) сохранён в БД!", parse_mode="Markdown", reply_markup=await main_kb())
        await state.clear()
        
    except SessionPasswordNeeded:
        await message.answer("🔐 Введите пароль 2FA:")
        await state.set_state(AddAccount.two_fa)
    except PhoneCodeInvalid:
        await message.answer("❌ Неверный код. Введите ещё раз:")
    except Exception as e:
        logger.error(f"Ошибка входа на {phone}: {e}")
        await client.disconnect()
        await message.answer(f"❌ Ошибка авторизации: {e}")
        await state.clear()

@dp.message(AddAccount.two_fa)
async def process_2fa(message: types.Message, state: FSMContext):
    data = await state.get_data()
    client: Client = data.get("client")
    phone = data.get("phone")
    
    if not client:
        await message.answer("❌ Сессия не найдена. Попробуйте заново.")
        await state.clear()
        return
    
    try:
        await client.check_password(message.text.strip())
        session_str = await client.export_session_string()
        me = await client.get_me()
        
        await add_account_db(phone, session_str, me.first_name or "Без имени")
        await client.disconnect()
        
        logger.info(f"Аккаунт {phone} ({me.first_name}) с 2FA добавлен.")
        await message.answer(f"✅ Аккаунт **{me.first_name}** (`{phone}`) сохранён в БД!", parse_mode="Markdown", reply_markup=await main_kb())
        await state.clear()
    except PasswordHashInvalid:
        await message.answer("❌ Неверный пароль. Попробуйте снова:")
    except Exception as e:
        logger.error(f"Ошибка 2FA для {phone}: {e}")
        await client.disconnect()
        await message.answer(f"❌ Ошибка: {e}")
        await state.clear()

# --- Изменение текста ---
@dp.callback_query(F.data == "set_text")
async def start_set_text(call: types.CallbackQuery, state: FSMContext):
    await call.message.answer("✏ Пришлите новый текст для рассылки:")
    await state.set_state(SetText.text)
    await call.answer()

@dp.message(SetText.text)
async def process_set_text(message: types.Message, state: FSMContext):
    await set_broadcast_text(message.text)
    logger.info(f"Текст рассылки изменен пользователем {message.from_user.id}")
    await message.answer("✅ Новый текст сохранён!", reply_markup=await main_kb())
    await state.clear()

# --- Запуск рассылки ---
@dp.callback_query(F.data == "start_broadcast")
async def start_broadcast_flow(call: types.CallbackQuery, state: FSMContext):
    accounts = await get_accounts_db()
    if not accounts:
        await call.message.answer("❌ Нет доступных аккаунтов в БД!")
        await call.answer()
        return

    builder = InlineKeyboardBuilder()
    for phone, info in accounts.items():
        status = " (🚀 Работает)" if phone in ACTIVE_TASKS else ""
        builder.button(text=f"{info['name']} ({phone}){status}", callback_data=f"select_acc_{phone}")
    builder.adjust(1)
    
    await call.message.answer("👤 Выберите аккаунт для запуска:", reply_markup=builder.as_markup())
    await state.set_state(LaunchBroadcast.select_acc)
    await call.answer()

@dp.callback_query(LaunchBroadcast.select_acc, F.data.startswith("select_acc_"))
async def process_select_acc(call: types.CallbackQuery, state: FSMContext):
    phone = call.data.replace("select_acc_", "")
    
    if phone in ACTIVE_TASKS:
        await call.message.answer(f"⚠️ Для аккаунта `{phone}` рассылка уже запущена!")
        await call.answer()
        await state.clear()
        return

    await state.update_data(selected_phone=phone)
    await call.message.answer("⏱ Укажите КД **между группами (в минутах)** (например: `2` или `0.5`):", parse_mode="Markdown")
    await state.set_state(LaunchBroadcast.delay_between_chats)
    await call.answer()

@dp.message(LaunchBroadcast.delay_between_chats)
async def process_delay_chats(message: types.Message, state: FSMContext):
    try:
        delay = float(message.text.replace(",", "."))
        await state.update_data(chat_delay=delay)
        await message.answer("😴 Укажите паузу **между кругами (в минутах)** (например: `30`):", parse_mode="Markdown")
        await state.set_state(LaunchBroadcast.delay_between_rounds)
    except ValueError:
        await message.answer("❌ Введите число!")

@dp.message(LaunchBroadcast.delay_between_rounds)
async def process_delay_rounds(message: types.Message, state: FSMContext):
    try:
        round_delay = float(message.text.replace(",", "."))
        data = await state.get_data()
        
        chat_delay = data["chat_delay"]
        phone = data["selected_phone"]
        
        await message.answer(
            f"🚀 **Рассылка запущена!**\n\n"
            f"👤 Аккаунт: `{phone}`\n"
            f"⏱ КД между чатами: {chat_delay} мин.\n"
            f"😴 Отдых между кругами: {round_delay} мин.",
            parse_mode="Markdown",
            reply_markup=await main_kb()
        )
        
        await state.clear()
        
        task = asyncio.create_task(run_broadcast_loop(phone, chat_delay, round_delay, message.chat.id))
        ACTIVE_TASKS[phone] = task
        
    except ValueError:
        await message.answer("❌ Введите число!")

# --- Меню остановки ---
@dp.callback_query(F.data == "stop_menu")
async def stop_menu_handler(call: types.CallbackQuery):
    if not ACTIVE_TASKS:
        await call.message.answer("⚠️ Нет активных рассылок.")
        await call.answer()
        return

    builder = InlineKeyboardBuilder()
    for phone in ACTIVE_TASKS.keys():
        builder.button(text=f"🛑 Остановить {phone}", callback_data=f"stop_acc_{phone}")
    builder.button(text="🛑 ОСТАНОВИТЬ ВСЕ", callback_data="stop_all_accs")
    builder.adjust(1)

    await call.message.answer("Выберите рассылку для остановки:", reply_markup=builder.as_markup())
    await call.answer()

@dp.callback_query(F.data.startswith("stop_acc_"))
async def stop_single_acc(call: types.CallbackQuery):
    phone = call.data.replace("stop_acc_", "")
    task = ACTIVE_TASKS.get(phone)
    if task:
        task.cancel()
        await call.message.answer(f"🛑 Запрос на остановку `{phone}` отправлен.", parse_mode="Markdown")
    else:
        await call.message.answer("⚠️ Рассылка для этого аккаунта не найдена.")
    await call.answer()

@dp.callback_query(F.data == "stop_all_accs")
async def stop_all_accs(call: types.CallbackQuery):
    count = len(ACTIVE_TASKS)
    for phone, task in list(ACTIVE_TASKS.items()):
        task.cancel()
    await call.message.answer(f"🛑 Все активные рассылки ({count} шт.) остановлены.")
    await call.answer()


# ================= 6. ЛОГИКА РАССЫЛКИ (PYROGRAM) =================
async def run_broadcast_loop(phone: str, chat_delay: float, round_delay: float, notify_chat_id: int):
    logger.info(f"[{phone}] Старт рассылки (КД: {chat_delay}м / Пауза: {round_delay}м)")
    
    accounts = await get_accounts_db()
    account_info = accounts.get(phone)
    
    if not account_info:
        await bot.send_message(notify_chat_id, f"❌ Аккаунт `{phone}` не найден в БД!")
        ACTIVE_TASKS.pop(phone, None)
        return

    client = Client(
        name=f"session_{phone}",
        api_id=API_ID,
        api_hash=API_HASH,
        session_string=account_info["session"],
        in_memory=True
    )

    try:
        await client.start()
        
        while True:
            text = await get_broadcast_text()
            sent_count = 0
            fail_count = 0
            
            async for dialog in client.get_dialogs():
                if dialog.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
                    try:
                        await client.send_message(dialog.chat.id, text)
                        sent_count += 1
                        logger.info(f"[{phone}] Успешно отправлено в {dialog.chat.id}")
                        await asyncio.sleep(chat_delay * 60)
                        
                    except FloodWait as e:
                        logger.warning(f"[{phone}] FloodWait: пауза на {e.value} сек.")
                        await bot.send_message(
                            notify_chat_id, 
                            f"⏳ [{phone}] **FloodWait!** Telegram попросил подождать {e.value} сек."
                        )
                        await asyncio.sleep(e.value)
                        
                    except Exception as e:
                        fail_count += 1
                        logger.error(f"[{phone}] Ошибка отправки в {dialog.chat.id}: {e}")
                        await asyncio.sleep(2)

            await bot.send_message(
                notify_chat_id, 
                f"✅ **[{phone}] Круг завершен!**\nУспешно: {sent_count}\nОшибок: {fail_count}\n\n😴 Отдых {round_delay} мин."
            )
            logger.info(f"[{phone}] Круг завершен. Успешно: {sent_count}, Ошибок: {fail_count}")
            await asyncio.sleep(round_delay * 60)

    except asyncio.CancelledError:
        logger.info(f"[{phone}] Рассылка остановлена пользователем.")
        await bot.send_message(notify_chat_id, f"⏹ **Рассылка для `{phone}` остановлена.**", parse_mode="Markdown")
    except Exception as e:
        logger.exception(f"[{phone}] Ошибка цикла рассылки:")
        await bot.send_message(notify_chat_id, f"❌ [{phone}] Рассылка остановлена из-за ошибки: {e}")
    finally:
        ACTIVE_TASKS.pop(phone, None)
        if client.is_connected:
            await client.stop()


# ================= 7. ТОЧКА ВХОДА =================
async def main():
    if not os.path.exists("sessions"):
        os.makedirs("sessions")
        
    await init_db()
    logger.info("БД инициализирована. Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())