import asyncio
import html
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, Message, ChatMemberUpdated
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID_RAW = os.getenv("CHAT_ID", "").strip()
TIMEZONE = ZoneInfo("Europe/Moscow")
DB_PATH = os.getenv("DB_PATH", "imperium.sqlite3")
POLL_HOUR = int(os.getenv("POLL_HOUR", "17"))
POLL_MINUTE = int(os.getenv("POLL_MINUTE", "0"))
MENTION_CHUNK_LIMIT = 3500

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в .env")
if not CHAT_ID_RAW:
    raise RuntimeError("Укажи CHAT_ID в .env")
CHAT_ID = int(CHAT_ID_RAW)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("imperium-bot")

DEFAULT_QUESTION = "Клановый Сбор на {date}"
DEFAULT_OPTIONS = [
    "Могу быть раньше (указать во сколько)",
    "Беру выходной(семья, друзья, обстоятельства)",
    "Не смогу быть(работа, учёба, проблемы)",
    "Приду под конец графика в 22:00-23:00",
    "Буду в 21:00. Сильно задерживаюсь",
    "Опоздаю на час. Буду в 20:00",
    "Буду ровно в 19:00",
]

INITIAL_MEMBERS = [
    "KarmaTXS", "Lanxiik", "stepchikyoy", "Gojo_Rin", "Fluorine009",
    "Lezi2wazzes", "WERSHIWSHIY", "TheManchik", "Ssouppkc", "vvvvdid",
    "Infel1ce", "zelki_as1", "p_unknown_y", "Wipaopu", "gloryOF33",
    "Urajimirusan", "DenchikX13", "EmperorNichnar", "Sportsman7",
    "Pinki_play2872", "Katay_Tayama", "Bavvmak", "Varela_Happy",
    "TRLX_143", "swear_jall0d", "stepashkabebe", "ACCEPTIKTG",
]
EXCLUDED_DEFAULT = [
    "grecha0228", "Solifeto", "Zabivala150", "Bazanparmezan",
    "Wagner202004", "FACTORYFERLNEIN", "AmantirVellus", "WARRESSTEllER",
]

class EditTemplate(StatesGroup):
    waiting_for_template = State()

def now_msk():
    return datetime.now(TIMEZONE)

def today_key():
    return now_msk().date().isoformat()

def date_for_tomorrow():
    return (now_msk().date() + timedelta(days=1)).strftime("%d.%m.%Y")

def normalize_username(value: str) -> str:
    return value.strip().lstrip("@").lower()

class Database:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._create()

    def _create(self):
        cur = self.conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER UNIQUE,
                username TEXT UNIQUE COLLATE NOCASE,
                first_name TEXT,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS excluded (
                username TEXT PRIMARY KEY COLLATE NOCASE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_runs (
                date TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                poll_message_id INTEGER
            )
        """)
        self.conn.commit()

        for username in INITIAL_MEMBERS:
            self.add_seed_member(username)
        for username in EXCLUDED_DEFAULT:
            self.conn.execute(
                "INSERT OR IGNORE INTO excluded(username) VALUES (?)",
                (username,),
            )
        self.conn.commit()

        if self.get_setting("template") is None:
            self.set_template(DEFAULT_QUESTION, DEFAULT_OPTIONS, remaining=None)

    def add_seed_member(self, username):
        self.conn.execute(
            """INSERT OR IGNORE INTO members(username, active)
               VALUES (?, 1)""",
            (normalize_username(username),),
        )

    def add_member(self, user_id, username, first_name):
        uname = normalize_username(username) if username else None
        # Keep the Telegram ID as the stable identity if a user changes username.
        existing_by_id = self.conn.execute(
            "SELECT id, username FROM members WHERE user_id=?", (user_id,)
        ).fetchone()
        if existing_by_id:
            if uname:
                placeholder = self.conn.execute(
                    "SELECT id, user_id FROM members WHERE username=? COLLATE NOCASE",
                    (uname,),
                ).fetchone()
                if placeholder and placeholder["user_id"] is None and placeholder["id"] != existing_by_id["id"]:
                    self.conn.execute("DELETE FROM members WHERE id=?", (placeholder["id"],))
                self.conn.execute(
                    "UPDATE members SET username=?, first_name=?, active=1 WHERE user_id=?",
                    (uname, first_name or "", user_id),
                )
            else:
                self.conn.execute(
                    "UPDATE members SET first_name=?, active=1 WHERE user_id=?",
                    (first_name or "", user_id),
                )
        elif uname:
            # Link a preloaded username to its Telegram ID when that person joins.
            self.conn.execute(
                """INSERT INTO members(user_id, username, first_name, active)
                   VALUES (?, ?, ?, 1)
                   ON CONFLICT(username) DO UPDATE SET
                     user_id=excluded.user_id,
                     first_name=excluded.first_name,
                     active=1""",
                (user_id, uname, first_name or ""),
            )
        else:
            self.conn.execute(
                "INSERT INTO members(user_id, username, first_name, active) VALUES (?, NULL, ?, 1)",
                (user_id, first_name or ""),
            )
        self.conn.commit()

    def remove_member(self, user_id):
        self.conn.execute("DELETE FROM members WHERE user_id=?", (user_id,))
        self.conn.commit()

    def update_member(self, user_id, username, first_name):
        self.add_member(user_id, username, first_name)

    def list_members(self):
        return self.conn.execute(
            "SELECT * FROM members WHERE active=1 ORDER BY COALESCE(username, first_name)"
        ).fetchall()

    def exclude(self, username):
        self.conn.execute(
            "INSERT OR IGNORE INTO excluded(username) VALUES (?)",
            (normalize_username(username),),
        )
        self.conn.commit()

    def include(self, username):
        self.conn.execute(
            "DELETE FROM excluded WHERE username=? COLLATE NOCASE",
            (normalize_username(username),),
        )
        self.conn.commit()

    def is_excluded(self, username):
        if not username:
            return False
        return self.conn.execute(
            "SELECT 1 FROM excluded WHERE username=? COLLATE NOCASE",
            (normalize_username(username),),
        ).fetchone() is not None

    def list_excluded(self):
        return self.conn.execute(
            "SELECT username FROM excluded ORDER BY username COLLATE NOCASE"
        ).fetchall()

    def get_setting(self, key):
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_setting(self, key, value):
        self.conn.execute(
            """INSERT INTO settings(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, value),
        )
        self.conn.commit()

    def set_template(self, question, options, remaining=None):
        data = {"question": question, "options": options, "remaining": remaining}
        self.set_setting("template", json.dumps(data, ensure_ascii=False))

    def get_template(self):
        raw = self.get_setting("template")
        if not raw:
            return {"question": DEFAULT_QUESTION, "options": DEFAULT_OPTIONS, "remaining": None}
        return json.loads(raw)

    def already_ran(self, date_key):
        return self.conn.execute(
            "SELECT 1 FROM daily_runs WHERE date=?", (date_key,)
        ).fetchone() is not None

    def record_run(self, date_key, kind, message_id):
        self.conn.execute(
            """INSERT OR REPLACE INTO daily_runs(date, kind, poll_message_id)
               VALUES (?, ?, ?)""",
            (date_key, kind, message_id),
        )
        self.conn.commit()

    def get_run(self, date_key):
        return self.conn.execute(
            "SELECT * FROM daily_runs WHERE date=?", (date_key,)
        ).fetchone()

    def consume_template_use(self):
        template = self.get_template()
        remaining = template.get("remaining")
        if remaining is not None:
            remaining -= 1
            if remaining <= 0:
                self.set_template(DEFAULT_QUESTION, DEFAULT_OPTIONS, remaining=None)
                return True
            template["remaining"] = remaining
            self.set_setting("template", json.dumps(template, ensure_ascii=False))
        return False

db = Database(DB_PATH)
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

async def is_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(CHAT_ID, message.from_user.id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    except Exception:
        return False

async def admin_only(message: Message) -> bool:
    if message.chat.id != CHAT_ID:
        await message.answer("Эта команда работает только в основной группе.")
        return False
    if not await is_admin(message):
        await message.answer("Эта команда доступна только администраторам группы.")
        return False
    return True

def render_mentions():
    chunks = []
    current = []
    current_len = 0
    for member in db.list_members():
        username = member["username"]
        user_id = member["user_id"]
        if db.is_excluded(username):
            continue
        if username:
            token = f"@{html.escape(username)}"
        elif user_id:
            name = html.escape(member["first_name"] or "Участник")
            token = f'<a href="tg://user?id={user_id}">{name}</a>'
        else:
            continue
        add_len = len(token) + (1 if current else 0)
        if current and current_len + add_len > MENTION_CHUNK_LIMIT:
            chunks.append(" ".join(current))
            current, current_len = [], 0
        current.append(token)
        current_len += add_len
    if current:
        chunks.append(" ".join(current))
    return chunks

async def send_mentions():
    chunks = render_mentions()
    if not chunks:
        await bot.send_message(CHAT_ID, "Пока нет участников для упоминания.")
        return
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        prefix = "Участники, отметьтесь в опросе:"
        if total > 1:
            prefix = f"Участники, отметьтесь в опросе ({index}/{total}):"
        await bot.send_message(CHAT_ID, f"{prefix}\n{chunk}", disable_web_page_preview=True)

async def publish_poll(kind: str, force: bool = False):
    date_key = today_key()
    if db.already_ran(date_key):
        if force:
            await bot.send_message(CHAT_ID, "Опрос на сегодня уже публиковался. Повторная публикация заблокирована.")
        return False

    template = db.get_template()
    question = template["question"].replace("{date}", date_for_tomorrow())
    options = template["options"]
    if not (2 <= len(options) <= 10):
        await bot.send_message(CHAT_ID, "Ошибка шаблона: в опросе должно быть от 2 до 10 вариантов.")
        return False

    poll_message = await bot.send_poll(
        chat_id=CHAT_ID,
        question=question,
        options=options,
        is_anonymous=False,
        allows_multiple_answers=False,
    )
    db.record_run(date_key, kind, poll_message.message_id)
    reverted = db.consume_template_use()
    await send_mentions()
    if reverted:
        await bot.send_message(CHAT_ID, "Временный шаблон использован 3 раза. Возвращён постоянный шаблон.")
    log.info("Poll published: date=%s kind=%s", date_key, kind)
    return True

async def scheduled_poll():
    if db.already_ran(today_key()):
        log.info("Today's poll skipped: already handled")
        return
    await publish_poll("scheduled")

@dp.message(Command("start", "help"))
async def cmd_help(message: Message):
    if message.chat.id != CHAT_ID:
        await message.answer("Добавь меня в рабочую супергруппу и выдай права администратора.")
        return
    await message.answer(
        "<b>Основные команды Империум-бота</b>\\n"
        "/now — опубликовать опрос сейчас\\n"
        "/skip — пропустить сегодняшний опрос\\n"
        "/edit 3 — изменить следующие 3 опроса\\n"
        "/edit forever — изменить навсегда\\n"
        "/edit reset — вернуть стандартный опрос\\n"
        "/exclude @username — не упоминать человека\\n"
        "/include @username — снова упоминать человека\\n\\n"
        "Дополнительные команды: /excluded, /members, /preview, /status, /test, /help."
    )

@dp.message(Command("now"))
async def cmd_now(message: Message):
    if not await admin_only(message):
        return
    await publish_poll("manual", force=True)

@dp.message(Command("skip"))
async def cmd_skip(message: Message):
    if not await admin_only(message):
        return
    key = today_key()
    if db.already_ran(key):
        await message.answer("Сегодня опрос уже опубликован. Отменить его задним числом нельзя.")
        return
    db.record_run(key, "skipped", 0)
    await message.answer("Сегодняшняя автоматическая публикация отменена. Завтра расписание продолжится.")

@dp.message(Command("edit"))
async def cmd_edit(message: Message, command: CommandObject, state: FSMContext):
    if not await admin_only(message):
        return
    arg = (command.args or "").strip().lower()
    if arg == "reset":
        db.set_template(DEFAULT_QUESTION, DEFAULT_OPTIONS, remaining=None)
        await state.clear()
        await message.answer("Стандартный опрос восстановлен.")
        return
    if arg == "forever":
        remaining = None
        mode_text = "навсегда"
    else:
        try:
            remaining = int(arg)
            if not 1 <= remaining <= 365:
                raise ValueError
        except ValueError:
            await message.answer(
                "Использование:\\n"
                "/edit 3 — изменить следующие 3 опроса\\n"
                "/edit forever — изменить навсегда\\n"
                "/edit reset — вернуть стандартный опрос"
            )
            return
    await state.set_state(EditTemplate.waiting_for_template)
    await state.update_data(remaining=remaining)
    await message.answer(
        f"Отправь следующим сообщением новый шаблон ({mode_text}).\\n\\n"
        "Первая строка — заголовок, далее каждый вариант ответа с новой строки.\\n"
        "Для автоматической даты используй {date}.\\n\\n"
        "Пример:\\nКлановый сбор на {date}\\nБуду\\nНе буду"
    )

@dp.message(EditTemplate.waiting_for_template, F.text)
async def receive_template(message: Message, state: FSMContext):
    if not await admin_only(message):
        await state.clear()
        return
    lines = [line.strip() for line in message.text.splitlines() if line.strip()]
    if len(lines) < 3 or len(lines) > 11:
        await message.answer("Нужно отправить заголовок и от 2 до 10 вариантов ответа. Попробуй ещё раз.")
        return
    data = await state.get_data()
    db.set_template(lines[0], lines[1:], remaining=data.get("remaining"))
    await state.clear()
    duration = "навсегда" if data.get("remaining") is None else f"на {data['remaining']} публикации(й)"
    await message.answer(f"Шаблон сохранён {duration}. Дата будет подставляться автоматически, если в заголовке есть {{date}}.")

@dp.message(Command("exclude"))
async def cmd_exclude(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    username = (command.args or "").strip()
    if not username:
        await message.answer("Пример: /exclude @username")
        return
    db.exclude(username)
    await message.answer(f"@{html.escape(normalize_username(username))} добавлен(а) в исключения.")

@dp.message(Command("include"))
async def cmd_include(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    username = (command.args or "").strip()
    if not username:
        await message.answer("Пример: /include @username")
        return
    db.include(username)
    await message.answer(f"@{html.escape(normalize_username(username))} удалён(а) из исключений и будет упоминаться.")

@dp.message(Command("excluded"))
async def cmd_excluded(message: Message):
    if not await admin_only(message):
        return
    names = [f"@{html.escape(row['username'])}" for row in db.list_excluded()]
    await message.answer("<b>Исключения:</b>\n" + ("\n".join(names) if names else "Список пуст."))

@dp.message(Command("members"))
async def cmd_members(message: Message):
    if not await admin_only(message):
        return
    members = db.list_members()
    eligible = [m for m in members if not db.is_excluded(m["username"])]
    await message.answer(
        f"Известно участников: <b>{len(members)}</b>\n"
        f"Будут упомянуты: <b>{len(eligible)}</b>\n"
        f"Исключены: <b>{len(members)-len(eligible)}</b>\n\n"
        "Важно: это список, собранный из начального набора и событий вступления бота. "
        "Telegram не даёт боту выгрузить полный список старых участников."
    )

@dp.message(Command("preview"))
async def cmd_preview(message: Message):
    if not await admin_only(message):
        return
    template = db.get_template()
    question = template["question"].replace("{date}", date_for_tomorrow())
    await message.answer(
        "<b>Предпросмотр опроса:</b>\n"
        + html.escape(question)
        + "\n\n"
        + "\n".join(f"{i}. {html.escape(option)}" for i, option in enumerate(template["options"], 1))
    )

@dp.message(Command("status"))
async def cmd_status(message: Message):
    if not await admin_only(message):
        return
    template = db.get_template()
    remaining = template.get("remaining")
    mode = "постоянный шаблон" if remaining is None else f"временный шаблон, осталось публикаций: {remaining}"
    run = db.get_run(today_key())
    today_status = "уже обработан" if run else "ожидает публикации в 17:00 МСК"
    await message.answer(
        f"<b>Статус бота</b>\n"
        f"Сегодня: {today_status}\n"
        f"Шаблон: {mode}\n"
        f"Известных участников: {len(db.list_members())}\n"
        f"Исключений: {len(db.list_excluded())}"
    )

@dp.message(Command("test"))
async def cmd_test(message: Message):
    if not await admin_only(message):
        return
    await message.answer("Тест упоминаний:")
    await send_mentions()

@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    if event.chat.id != CHAT_ID:
        return
    user = event.new_chat_member.user
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status
    active_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    if new_status in active_statuses:
        db.add_member(user.id, user.username, user.first_name)
        log.info("Member joined/updated: id=%s username=%s", user.id, user.username)
    elif new_status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        db.remove_member(user.id)
        log.info("Member left: id=%s", user.id)

async def main():
    await bot.set_my_commands([
        BotCommand(command="now", description="Опубликовать опрос сейчас"),
        BotCommand(command="skip", description="Пропустить сегодняшний опрос"),
        BotCommand(command="edit", description="Изменить или сбросить опрос"),
        BotCommand(command="exclude", description="Не упоминать участника"),
        BotCommand(command="include", description="Снова упоминать участника"),
    ])
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        scheduled_poll,
        CronTrigger(hour=POLL_HOUR, minute=POLL_MINUTE, timezone=TIMEZONE),
        id="daily_poll",
        replace_existing=True,
    )
    scheduler.start()
    log.info("Bot started. Daily poll at %02d:%02d Europe/Moscow", POLL_HOUR, POLL_MINUTE)
    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "chat_member"],
        )
    finally:
        scheduler.shutdown(wait=False)
        db.conn.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
