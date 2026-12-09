import asyncio
import csv
import io
import logging
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    ChatPermissions,
    FSInputFile,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
GROUP_ID = int(os.environ["GROUP_ID"])
DB_PATH = os.getenv("DB_PATH", "community.db")

# ================= ПРИВЕТСТВИЕ =================
# Картинка: положи файл сюда -> musician_bot/assets/welcome.jpg
# (если файла нет, бот отправит просто текст)
WELCOME_IMAGE = Path(__file__).parent / "assets" / "welcome.png"

# >>> ТЕКСТ ПРИВЕТСТВИЯ ВСТАВЛЯТЬ СЮДА <<<
# Можно использовать HTML (<b>жирный</b>, <i>курсив</i>) и {mention} -
# вместо него подставится ссылка на нового участника. Лимит подписи к фото: 1024 символа.
WELCOME_TEXT = "Привет, {mention} ! Добро пожаловать в ArhMusicHub, место для всех интересующихся музыкой людей!"

# В какую тему отправлять приветствие (ID темы). 0 = основной чат (General).
WELCOME_THREAD_ID = int(os.getenv("WELCOME_THREAD_ID", "0")) or None

# ================= АНТИСПАМ =================
FLOOD_MESSAGES = 5        # больше стольки сообщений...
FLOOD_SECONDS = 8         # ...за столько секунд = флуд
NEWBIE_HOURS = 24         # первые N часов новичок не может слать ссылки и пересылки
MAX_WARNS = 3             # столько нарушений -> мут
MUTE_HOURS = 24           # длительность мута
STOP_WORDS = [            # слова/фразы (в нижнем регистре), которые удаляются сразу
    "казино", "ставки на спорт", "быстрый заработок", "заработок на дому",
    "крипто сигналы", "инвестиции под", "ищу сотрудников", "пишите в лс",
]

GOALS = {
    "mates": "Поиск единомышленников",
    "exp": "Обмен опытом",
    "band": "Создание музыкального коллектива",
}

router = Router()


class Form(StatesGroup):
    name = State()
    age = State()
    city = State()
    activity = State()
    goal = State()


# ---------- База данных ----------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS applications (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                username TEXT,
                name TEXT,
                age INTEGER,
                city TEXT,
                activity TEXT,
                goal TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL,
                joined_at TEXT
            )"""
        )
        try:  # для баз, созданных предыдущей версией бота
            await db.execute("ALTER TABLE applications ADD COLUMN joined_at TEXT")
        except aiosqlite.OperationalError:
            pass
        await db.commit()


async def db_create_request(user_id: int, chat_id: int, username: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO applications (user_id, chat_id, username, status, created_at)
               VALUES (?, ?, ?, 'new', ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 chat_id=excluded.chat_id, username=excluded.username,
                 status='new', created_at=excluded.created_at""",
            (user_id, chat_id, username, datetime.now().isoformat(timespec="seconds")),
        )
        await db.commit()


async def db_save_form(user_id: int, data: dict):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE applications
               SET name=?, age=?, city=?, activity=?, goal=?, status='pending'
               WHERE user_id=?""",
            (data["name"], data["age"], data["city"], data["activity"], data["goal"], user_id),
        )
        await db.commit()


async def db_get(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM applications WHERE user_id=?", (user_id,))
        return await cur.fetchone()


async def db_set_status(user_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE applications SET status=? WHERE user_id=?", (status, user_id))
        await db.commit()


async def db_set_joined(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE applications SET joined_at=? WHERE user_id=?",
            (datetime.now().isoformat(timespec="seconds"), user_id),
        )
        await db.commit()


async def db_is_newbie(user_id: int) -> bool:
    row = await db_get(user_id)
    if not row or not row["joined_at"]:
        return False
    joined = datetime.fromisoformat(row["joined_at"])
    return datetime.now() - joined < timedelta(hours=NEWBIE_HOURS)


# ---------- Заявка на вступление ----------
def start_form_kb(bot_username: str):
    # Кнопка-ссылка: человек открывает бота и нажимает Start.
    # Так бот получает постоянное право писать ему (без лимита по времени).
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Заполнить анкету", url=f"https://t.me/{bot_username}?start=form")
    return kb.as_markup()


@router.chat_join_request(F.chat.id == GROUP_ID)
async def on_join_request(req: ChatJoinRequest, bot: Bot):
    await db_create_request(req.from_user.id, req.chat.id, req.from_user.username)
    me = await bot.me()
    try:
        await bot.send_message(
            req.user_chat_id,
            "👋 Привет! Это сообщество музыкантов.\n\n"
            "Чтобы мы приняли твою заявку, ответь на 5 коротких вопросов.\n"
            "Нажми кнопку ниже, а в открывшемся боте — «Запустить» (Start).",
            reply_markup=start_form_kb(me.username),
        )
    except TelegramForbiddenError:
        pass


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    row = await db_get(message.from_user.id)
    if row and row["status"] == "new":
        await state.clear()
        await state.set_state(Form.name)
        await message.answer("Отлично, начинаем! 🎶\n\n1/5. Как тебя зовут?")
    elif row and row["status"] == "pending":
        await message.answer("Твоя анкета уже на рассмотрении. Скоро дадим ответ! ⏳")
    else:
        await message.answer(
            "Чтобы вступить в сообщество, подай заявку на вступление в группу — "
            "и я пришлю анкету."
        )


# ---------- Анкета ----------
@router.callback_query(F.data == "start_form")
async def form_start(call: CallbackQuery, state: FSMContext):
    row = await db_get(call.from_user.id)
    if not row or row["status"] != "new":
        await call.answer("Анкета уже отправлена или заявка не найдена.", show_alert=True)
        return
    try:
        await state.set_state(Form.name)
        await call.message.answer("1/5. Как тебя зовут?")
    except TelegramForbiddenError:
        await call.answer(
            "Нажми Start в чате с ботом (напиши ему /start) и я пришлю анкету.",
            show_alert=True,
        )
        return
    await call.answer()


@router.message(Form.name, F.text)
async def form_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if not 1 < len(name) <= 60:
        await message.answer("Напиши имя (до 60 символов).")
        return
    await state.update_data(name=name)
    await state.set_state(Form.age)
    await message.answer("2/5. Сколько тебе лет? (числом)")


@router.message(Form.age, F.text)
async def form_age(message: Message, state: FSMContext):
    text = message.text.strip()
    if not text.isdigit() or not 10 <= int(text) <= 99:
        await message.answer("Введи возраст числом, например: 24")
        return
    await state.update_data(age=int(text))
    await state.set_state(Form.city)
    await message.answer("3/5. Из какого ты города?")


@router.message(Form.city, F.text)
async def form_city(message: Message, state: FSMContext):
    city = message.text.strip()
    if not 1 < len(city) <= 60:
        await message.answer("Напиши название города (до 60 символов).")
        return
    await state.update_data(city=city)
    await state.set_state(Form.activity)
    await message.answer(
        "4/5. Чем занимаешься в музыке?\n"
        "Напиши название группы и/или свой артистский псевдоним."
    )


@router.message(Form.activity, F.text)
async def form_activity(message: Message, state: FSMContext):
    activity = message.text.strip()
    if not 1 < len(activity) <= 200:
        await message.answer("Напиши коротко, до 200 символов.")
        return
    await state.update_data(activity=activity)
    await state.set_state(Form.goal)
    kb = InlineKeyboardBuilder()
    for key, label in GOALS.items():
        kb.button(text=label, callback_data=f"goal:{key}")
    kb.adjust(1)
    await message.answer("5/5. Что хочешь получить от сообщества?", reply_markup=kb.as_markup())


@router.callback_query(Form.goal, F.data.startswith("goal:"))
async def form_goal(call: CallbackQuery, state: FSMContext, bot: Bot):
    goal = GOALS[call.data.split(":", 1)[1]]
    data = await state.get_data()
    data["goal"] = goal
    await state.clear()
    await db_save_form(call.from_user.id, data)

    await call.message.edit_text(f"Цель: {goal}")
    await call.message.answer("Спасибо! 🎶 Анкета отправлена администратору. Ответ придёт сюда.")
    await call.answer()

    user = call.from_user
    uname = f"@{escape(user.username)}" if user.username else "нет username"
    text = (
        "🆕 <b>Новая анкета</b>\n\n"
        f"👤 Имя: {escape(data['name'])}\n"
        f"🎂 Возраст: {data['age']}\n"
        f"📍 Город: {escape(data['city'])}\n"
        f"🎸 Деятельность: {escape(data['activity'])}\n"
        f"🎯 Цель: {escape(goal)}\n\n"
        f"Telegram: {uname}\n"
        f'<a href="tg://user?id={user.id}">Профиль</a> · ID <code>{user.id}</code>'
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Принять", callback_data=f"adm:ok:{user.id}")
    kb.button(text="❌ Отклонить", callback_data=f"adm:no:{user.id}")
    await bot.send_message(ADMIN_ID, text, reply_markup=kb.as_markup())


# ---------- Решение админа ----------
@router.callback_query(F.data.startswith("adm:"))
async def admin_decision(call: CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    _, action, uid = call.data.split(":")
    uid = int(uid)
    row = await db_get(uid)
    if not row:
        await call.answer("Заявка не найдена", show_alert=True)
        return

    try:
        if action == "ok":
            await bot.approve_chat_join_request(row["chat_id"], uid)
            await db_set_status(uid, "approved")
            verdict, user_msg = "✅ Принят", "🎉 Заявка одобрена! Добро пожаловать в сообщество."
        else:
            await bot.decline_chat_join_request(row["chat_id"], uid)
            await db_set_status(uid, "declined")
            verdict, user_msg = "❌ Отклонён", "К сожалению, заявка отклонена."
    except TelegramBadRequest as e:
        await call.answer(f"Ошибка: {e.message}", show_alert=True)
        return

    try:
        await bot.send_message(uid, user_msg)
    except TelegramForbiddenError:
        pass
    await call.message.edit_text(call.message.html_text + f"\n\n<b>{verdict}</b>", reply_markup=None)
    await call.answer()


# ---------- Экспорт для админа ----------
@router.message(Command("export"), F.from_user.id == ADMIN_ID)
async def cmd_export(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, username, name, age, city, activity, goal, status, created_at "
            "FROM applications ORDER BY created_at"
        )
        rows = await cur.fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "username", "name", "age", "city", "activity", "goal", "status", "created_at"])
    writer.writerows(rows)
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM, чтобы Excel читал кириллицу
    await message.answer_document(BufferedInputFile(data, "applications.csv"))


# ---------- Приветствие новичков ----------
_welcome_cache: dict = {}


@router.chat_member(F.chat.id == GROUP_ID, ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def on_member_join(event: ChatMemberUpdated, bot: Bot):
    user = event.new_chat_member.user
    if user.is_bot:
        return
    await db_set_joined(user.id)

    mention = f'<a href="tg://user?id={user.id}">{escape(user.full_name)}</a>'
    text = WELCOME_TEXT.replace("{mention}", mention)
    kwargs = {"chat_id": GROUP_ID, "message_thread_id": WELCOME_THREAD_ID}

    if WELCOME_IMAGE.exists():
        # после первой отправки используем file_id - так быстрее
        photo = _welcome_cache.get("photo") or FSInputFile(WELCOME_IMAGE)
        msg = await bot.send_photo(photo=photo, caption=text, **kwargs)
        _welcome_cache["photo"] = msg.photo[-1].file_id
    else:
        await bot.send_message(text=text, **kwargs)


# ---------- Антиспам ----------
_recent: dict[int, deque] = defaultdict(deque)
_warns: dict[int, int] = defaultdict(int)
_tasks: set = set()


async def _is_admin(bot: Bot, user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    member = await bot.get_chat_member(GROUP_ID, user_id)
    return member.status in ("creator", "administrator")


def _find_violation(message: Message, newbie: bool) -> str | None:
    text = (message.text or message.caption or "").lower()
    entities = message.entities or message.caption_entities or []

    if any(w in text for w in STOP_WORDS):
        return "запрещённые слова"
    if newbie:
        if any(e.type in ("url", "text_link") for e in entities) or "t.me/" in text:
            return "ссылки от новичков запрещены"
        if message.forward_origin:
            return "пересылки от новичков запрещены"

    now = time.monotonic()
    q = _recent[message.from_user.id]
    q.append(now)
    while q and now - q[0] > FLOOD_SECONDS:
        q.popleft()
    if len(q) > FLOOD_MESSAGES:
        return "флуд"
    return None


async def _delete_later(msg: Message, delay: int = 15):
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except TelegramBadRequest:
        pass


async def _punish(message: Message, reason: str, bot: Bot):
    user = message.from_user
    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    _warns[user.id] += 1
    mention = f'<a href="tg://user?id={user.id}">{escape(user.full_name)}</a>'

    if _warns[user.id] >= MAX_WARNS:
        _warns[user.id] = 0
        try:
            await bot.restrict_chat_member(
                GROUP_ID,
                user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS),
            )
        except TelegramBadRequest:
            pass
        notice_text = f"🔇 {mention} получает мут на {MUTE_HOURS} ч. Причина: {reason}."
        await bot.send_message(
            ADMIN_ID, f"🔇 Мут: {mention} (ID <code>{user.id}</code>)\nПричина: {reason}"
        )
    else:
        notice_text = f"⚠️ {mention}, сообщение удалено: {reason}. Предупреждение {_warns[user.id]}/{MAX_WARNS}."

    notice = await bot.send_message(
        GROUP_ID, notice_text, message_thread_id=message.message_thread_id
    )
    task = asyncio.create_task(_delete_later(notice))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@router.message(F.chat.id == GROUP_ID)
@router.edited_message(F.chat.id == GROUP_ID)
async def antispam(message: Message, bot: Bot):
    user = message.from_user
    if not user or user.is_bot or message.sender_chat or message.is_automatic_forward:
        return
    newbie = await db_is_newbie(user.id)
    reason = _find_violation(message, newbie)
    if not reason:
        return
    if await _is_admin(bot, user.id):
        return
    await _punish(message, reason, bot)


async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
