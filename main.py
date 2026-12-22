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
from aiogram.types import BotCommand, Message, ChatMemberUpdated, PollAnswer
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
REMINDER_HOUR_DEFAULT = int(os.getenv("REMINDER_HOUR", "17"))
REMINDER_MINUTE_DEFAULT = int(os.getenv("REMINDER_MINUTE", "25"))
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

REMINDER_HEADER = (
    "Империум — напоминание!\n\n"
    "Следующие участники ещё не проголосовали в сегодняшнем опросе:\n\n"
)
REMINDER_FOOTER = "\n\nПожалуйста, отметьтесь в опросе!"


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


def parse_hhmm(value: str):
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


class Database:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._create()
        self._migrate()
        self._seed()
        self._defaults()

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
        cur.execute("""
            CREATE TABLE IF NOT EXISTS poll_votes (
                poll_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                option_ids TEXT NOT NULL DEFAULT '[]',
                voted_at TEXT NOT NULL,
                PRIMARY KEY (poll_id, user_id)
            )
        """)
        self.conn.commit()

    def _table_columns(self, table):
        return {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self):
        """Safe migrations: only ADD COLUMN / CREATE TABLE, never drop data."""
        cur = self.conn.cursor()
        run_cols = self._table_columns("daily_runs")
        if "poll_id" not in run_cols:
            cur.execute("ALTER TABLE daily_runs ADD COLUMN poll_id TEXT")
        if "reminder_sent" not in run_cols:
            cur.execute(
                "ALTER TABLE daily_runs ADD COLUMN reminder_sent INTEGER NOT NULL DEFAULT 0"
            )
        if "reminder_sent_at" not in run_cols:
            cur.execute("ALTER TABLE daily_runs ADD COLUMN reminder_sent_at TEXT")
        self.conn.commit()

    def _seed(self):
        """Seed the initial list only once, so removed members cannot come back."""
        if self.get_setting("seed_members_done") is None:
            has_members = self.conn.execute(
                "SELECT 1 FROM members LIMIT 1"
            ).fetchone() is not None
            if not has_members:
                for username in INITIAL_MEMBERS:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO members(username, active) VALUES (?, 1)",
                        (normalize_username(username),),
                    )
            self.set_setting("seed_members_done", "1")
        if self.get_setting("seed_excluded_done") is None:
            has_excluded = self.conn.execute(
                "SELECT 1 FROM excluded LIMIT 1"
            ).fetchone() is not None
            if not has_excluded:
                for username in EXCLUDED_DEFAULT:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO excluded(username) VALUES (?)",
                        (username,),
                    )
            self.set_setting("seed_excluded_done", "1")
        if self.get_setting("template") is None:
            self.set_template(DEFAULT_QUESTION, DEFAULT_OPTIONS, remaining=None)

    def _defaults(self):
        if self.get_setting("reminder_enabled") is None:
            self.set_setting("reminder_enabled", "1")
        if self.get_setting("reminder_time") is None:
            self.set_setting(
                "reminder_time",
                f"{REMINDER_HOUR_DEFAULT:02d}:{REMINDER_MINUTE_DEFAULT:02d}",
            )

    def add_member(self, user_id, username, first_name=None):
        """Create or refresh a member. Telegram ID is the stable identity."""
        uname = normalize_username(username) if username else None
        name = first_name or ""
        existing = self.conn.execute(
            "SELECT id, username, first_name, active FROM members WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if existing:
            same_state = (
                existing["username"] == uname
                and (existing["first_name"] or "") == name
                and existing["active"] == 1
            )
            if same_state:
                return False
            if uname:
                other = self.conn.execute(
                    "SELECT id, user_id FROM members WHERE username=? COLLATE NOCASE",
                    (uname,),
                ).fetchone()
                if other and other["id"] != existing["id"]:
                    if other["user_id"] is None:
                        self.conn.execute("DELETE FROM members WHERE id=?", (other["id"],))
                    else:
                        # Username now belongs to another Telegram account.
                        self.conn.execute(
                            "UPDATE members SET username=NULL WHERE id=?", (other["id"],)
                        )
            self.conn.execute(
                "UPDATE members SET username=?, first_name=?, active=1 WHERE user_id=?",
                (uname, name, user_id),
            )
            self.conn.commit()
            return True

        placeholder = None
        if uname:
            placeholder = self.conn.execute(
                "SELECT id, user_id FROM members WHERE username=? COLLATE NOCASE",
                (uname,),
            ).fetchone()
        if placeholder is not None and placeholder["user_id"] is None:
            self.conn.execute(
                "UPDATE members SET user_id=?, username=?, first_name=?, active=1 WHERE id=?",
                (user_id, uname, name, placeholder["id"]),
            )
        else:
            if placeholder is not None:
                self.conn.execute(
                    "UPDATE members SET username=NULL WHERE id=?", (placeholder["id"],)
                )
            self.conn.execute(
                "INSERT INTO members(user_id, username, first_name, active) VALUES (?, ?, ?, 1)",
                (user_id, uname, name),
            )
        self.conn.commit()
        return True

    def remove_member(self, user_id, username=None):
        cur = self.conn.execute("DELETE FROM members WHERE user_id=?", (user_id,))
        if cur.rowcount == 0 and username:
            self.conn.execute(
                "DELETE FROM members WHERE user_id IS NULL AND username=? COLLATE NOCASE",
                (normalize_username(username),),
            )
        self.conn.commit()

    def forget_member(self, value: str) -> bool:
        value = (value or "").strip().lstrip("@")
        if not value:
            return False
        if value.isdigit():
            cur = self.conn.execute(
                "DELETE FROM members WHERE user_id=?", (int(value),)
            )
        else:
            cur = self.conn.execute(
                "DELETE FROM members WHERE username=? COLLATE NOCASE",
                (normalize_username(value),),
            )
        self.conn.commit()
        return cur.rowcount > 0

    def update_member(self, user_id, username, first_name):
        return self.add_member(user_id, username, first_name)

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

    def reminder_enabled(self) -> bool:
        return (self.get_setting("reminder_enabled") or "1") == "1"

    def get_reminder_time(self):
        raw = self.get_setting("reminder_time")
        parsed = parse_hhmm(raw) if raw else None
        return parsed or (REMINDER_HOUR_DEFAULT, REMINDER_MINUTE_DEFAULT)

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

    def record_run(self, date_key, kind, message_id, poll_id=None):
        self.conn.execute(
            """INSERT INTO daily_runs(date, kind, poll_message_id, poll_id, reminder_sent, reminder_sent_at)
               VALUES (?, ?, ?, ?, 0, NULL)
               ON CONFLICT(date) DO UPDATE SET
                 kind=excluded.kind,
                 poll_message_id=excluded.poll_message_id,
                 poll_id=excluded.poll_id,
                 reminder_sent=0,
                 reminder_sent_at=NULL""",
            (date_key, kind, message_id, poll_id),
        )
        self.conn.commit()

    def get_run(self, date_key):
        return self.conn.execute(
            "SELECT * FROM daily_runs WHERE date=?", (date_key,)
        ).fetchone()

    def record_vote(self, poll_id, user_id, username, first_name, option_ids):
        self.conn.execute(
            """INSERT INTO poll_votes(poll_id, user_id, username, first_name, option_ids, voted_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(poll_id, user_id) DO UPDATE SET
                 username=excluded.username,
                 first_name=excluded.first_name,
                 option_ids=excluded.option_ids,
                 voted_at=excluded.voted_at""",
            (
                poll_id,
                user_id,
                normalize_username(username) if username else None,
                first_name or "",
                json.dumps(list(option_ids or [])),
                now_msk().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()

    def remove_vote(self, poll_id, user_id):
        self.conn.execute(
            "DELETE FROM poll_votes WHERE poll_id=? AND user_id=?", (poll_id, user_id)
        )
        self.conn.commit()

    def get_voter_ids(self, poll_id):
        rows = self.conn.execute(
            "SELECT user_id FROM poll_votes WHERE poll_id=?", (poll_id,)
        ).fetchall()
        return {row["user_id"] for row in rows}

    def claim_reminder(self, date_key) -> bool:
        """Atomically mark today's reminder as sent. Prevents duplicate sends."""
        cur = self.conn.execute(
            """UPDATE daily_runs
               SET reminder_sent=1, reminder_sent_at=?
               WHERE date=? AND reminder_sent=0""",
            (now_msk().isoformat(timespec="seconds"), date_key),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def release_reminder(self, date_key):
        self.conn.execute(
            "UPDATE daily_runs SET reminder_sent=0, reminder_sent_at=NULL WHERE date=?",
            (date_key,),
        )
        self.conn.commit()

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
scheduler = None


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
    if message.from_user and not message.from_user.is_bot:
        db.add_member(
            message.from_user.id,
            message.from_user.username,
            message.from_user.first_name,
        )
    return True


def mention_token(username, user_id, first_name):
    if username:
        return f"@{html.escape(username)}"
    if user_id:
        name = html.escape(first_name or "Участник")
        return f'<a href="tg://user?id={user_id}">{name}</a>'
    return None


def chunk_tokens(tokens, limit=MENTION_CHUNK_LIMIT):
    chunks = []
    current = []
    current_len = 0
    for token in tokens:
        add_len = len(token) + (1 if current else 0)
        if current and current_len + add_len > limit:
            chunks.append(" ".join(current))
            current, current_len = [], 0
        current.append(token)
        current_len += add_len
    if current:
        chunks.append(" ".join(current))
    return chunks


def render_mentions():
    tokens = []
    for member in db.list_members():
        if db.is_excluded(member["username"]):
            continue
        token = mention_token(member["username"], member["user_id"], member["first_name"])
        if token:
            tokens.append(token)
    return chunk_tokens(tokens)


def build_reminder_messages(non_voters):
    tokens = []
    for member in non_voters:
        token = mention_token(member["username"], member["user_id"], member["first_name"])
        if token:
            tokens.append(token)
    if not tokens:
        return []
    chunks = chunk_tokens(tokens)
    total = len(chunks)
    messages = []
    for index, chunk in enumerate(chunks, start=1):
        part = ""
        if total > 1:
            part = f"(часть {index}/{total})\n"
        messages.append(REMINDER_HEADER + part + chunk + REMINDER_FOOTER)
    return messages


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
    poll_id = None
    try:
        if poll_message.poll is not None:
            poll_id = poll_message.poll.id
    except Exception:
        poll_id = None
    db.record_run(date_key, kind, poll_message.message_id, poll_id)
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


async def send_reminder_for_today(reason: str = "scheduled") -> bool:
    if not db.reminder_enabled():
        log.info("Reminder skipped (%s): disabled", reason)
        return False
    date_key = today_key()
    run = db.get_run(date_key)
    if not run or run["kind"] == "skipped" or not run["poll_message_id"]:
        log.info("Reminder skipped (%s): no poll today (%s)", reason, date_key)
        return False
    if run["reminder_sent"]:
        log.info("Reminder skipped (%s): already sent for %s", reason, date_key)
        return False
    poll_id = run["poll_id"]
    if not poll_id:
        log.warning("Reminder skipped (%s): poll_id unknown for %s", reason, date_key)
        return False
    hour, minute = db.get_reminder_time()
    now = now_msk()
    reminder_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < reminder_dt:
        log.info("Reminder skipped (%s): too early (%s < %02d:%02d)", reason, now.strftime("%H:%M"), hour, minute)
        return False

    voters = db.get_voter_ids(poll_id)
    non_voters = []
    for member in db.list_members():
        if db.is_excluded(member["username"]):
            continue
        if member["user_id"] is not None and member["user_id"] in voters:
            continue
        non_voters.append(member)

    messages = build_reminder_messages(non_voters)
    if not messages:
        if db.claim_reminder(date_key):
            log.info("Reminder not needed for %s (%s): all voted or no one to mention", date_key, reason)
        return False

    if not db.claim_reminder(date_key):
        log.info("Reminder skipped (%s): already claimed for %s", reason, date_key)
        return False
    try:
        for text in messages:
            await bot.send_message(CHAT_ID, text, disable_web_page_preview=True)
    except Exception:
        db.release_reminder(date_key)
        log.exception("Reminder sending failed for %s", date_key)
        return False
    log.info("Reminder sent for %s (%s), non-voters: %d", date_key, reason, len(non_voters))
    return True


async def scheduled_reminder():
    await send_reminder_for_today(reason="scheduled")


def reschedule_reminder_job():
    if scheduler is None:
        return
    hour, minute = db.get_reminder_time()
    scheduler.add_job(
        scheduled_reminder,
        CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE),
        id="daily_reminder",
        replace_existing=True,
    )


@dp.message(Command("start", "help"))
async def cmd_help(message: Message):
    if message.chat.id != CHAT_ID:
        await message.answer("Добавь меня в рабочую супергруппу и выдай права администратора.")
        return
    await message.answer(
        "<b>Империум-бот: команды</b>\n"
        "Команды работают в основной группе и только для администраторов.\n\n"
        "<b>Опрос</b>\n"
        "/now — опубликовать опрос сейчас\n"
        "/skip — отменить сегодняшний автоматический опрос\n"
        "/edit 3 — изменить следующие 3 опроса\n"
        "/edit forever — изменить опрос навсегда\n"
        "/edit reset — вернуть стандартный опрос\n\n"
        "<b>Участники и упоминания</b>\n"
        "/members — показать размер списка участников\n"
        "/excluded — показать список исключений\n"
        "/exclude @username — не упоминать человека (остаётся в списке)\n"
        "/include @username — снова упоминать человека из исключений\n"
        "/forget @username или ID — убрать человека из списка упоминаний. Вернётся, если снова напишет в группу или проголосует\n"
        "/cleanup — проверить участников через Telegram и убрать вышедших из списка\n\n"
        "<b>Напоминание о голосовании</b>\n"
        "/reminder_on — включить напоминания\n"
        "/reminder_off — выключить напоминания\n"
        "/reminder_status — показать состояние и время напоминаний\n"
        "/reminder_time 17:25 — изменить время напоминания (МСК)\n\n"
        "<b>Проверка</b>\n"
        "/preview — показать будущий опрос\n"
        "/status — показать настройки и расписание\n"
        "/test — прислать тестовое упоминание участников\n"
        "/help — эта справка"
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
                "Использование:\n"
                "/edit 3 — изменить следующие 3 опроса\n"
                "/edit forever — изменить навсегда\n"
                "/edit reset — вернуть стандартный опрос"
            )
            return
    await state.set_state(EditTemplate.waiting_for_template)
    await state.update_data(remaining=remaining)
    await message.answer(
        f"Отправь следующим сообщением новый шаблон ({mode_text}).\n\n"
        "Первая строка — заголовок, далее каждый вариант ответа с новой строки.\n"
        "Для автоматической даты используй {date}.\n\n"
        "Пример:\nКлановый сбор на {date}\nБуду\nНе буду"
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
    excluded_rows = db.list_excluded()
    net_members = max(0, len(members) - len(excluded_rows))
    await message.answer(
        f"Известно участников: <b>{len(members)}</b> (<b>{net_members}</b> с учётом исключений)\n"
        f"Будут упомянуты: <b>{len(eligible)}</b>\n"
        f"Исключено в списке: <b>{len(excluded_rows)}</b>\n\n"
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
    today_status = "уже обработан" if run else f"ожидает публикации в {POLL_HOUR:02d}:{POLL_MINUTE:02d} МСК"
    hour, minute = db.get_reminder_time()
    reminder_state = "включены" if db.reminder_enabled() else "выключены"
    await message.answer(
        f"<b>Статус бота</b>\n"
        f"Сегодня: {today_status}\n"
        f"Шаблон: {mode}\n"
        f"Известных участников: {len(db.list_members())}\n"
        f"Исключений: {len(db.list_excluded())}\n"
        f"Напоминания: {reminder_state}, время {hour:02d}:{minute:02d} МСК"
    )


@dp.message(Command("test"))
async def cmd_test(message: Message):
    if not await admin_only(message):
        return
    await message.answer("Тест упоминаний:")
    await send_mentions()


@dp.message(Command("forget"))
async def cmd_forget(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    arg = (command.args or "").strip()
    if not arg:
        await message.answer(
            "Использование: /forget @username\n"
            "Например: /forget @old_name\n"
            "Можно указать Telegram ID: /forget 123456789\n\n"
            "Участник удаляется только из списка упоминаний. "
            "Если он снова напишет в группу или проголосует, бот добавит его заново с актуальным username."
        )
        return
    removed = db.forget_member(arg)
    clean = arg.lstrip("@")
    label = clean if clean.isdigit() else f"@{html.escape(clean)}"
    if removed:
        await message.answer(f"{label} удалён(а) из списка упоминаний.")
    else:
        await message.answer(f"{label} не найден(а) в списке упоминаний.")


@dp.message(Command("cleanup"))
async def cmd_cleanup(message: Message):
    if not await admin_only(message):
        return
    members = db.list_members()
    checked = 0
    removed = 0
    errors = 0
    no_id = 0
    removed_labels = []
    active_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    for member in members:
        uid = member["user_id"]
        if uid is None:
            no_id += 1
            continue
        checked += 1
        try:
            chat_member = await bot.get_chat_member(CHAT_ID, uid)
        except Exception as exc:
            errors += 1
            log.warning("Cleanup: cannot check user id=%s: %s", uid, exc)
            continue
        status = chat_member.status
        in_chat = status in active_statuses or (
            status == ChatMemberStatus.RESTRICTED
            and bool(getattr(chat_member, "is_member", False))
        )
        if not in_chat:
            db.remove_member(uid)
            removed += 1
            label = (
                f"@{member['username']}"
                if member["username"]
                else (member["first_name"] or str(uid))
            )
            removed_labels.append(html.escape(label))
    lines = [
        "<b>Проверка участников</b>",
        f"Проверено по Telegram ID: {checked}",
        f"Удалено (вышли или исключены): {removed}",
    ]
    if removed_labels:
        lines.append(", ".join(removed_labels))
    lines.append(f"Ошибок проверки: {errors}")
    if no_id:
        lines.append(
            f"Записей без Telegram ID: {no_id} — их проверить нельзя, "
            "вышедших убери вручную через /forget @username"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("reminder_on"))
async def cmd_reminder_on(message: Message):
    if not await admin_only(message):
        return
    db.set_setting("reminder_enabled", "1")
    reschedule_reminder_job()
    hour, minute = db.get_reminder_time()
    await message.answer(
        f"Автоматические напоминания включены. Время: {hour:02d}:{minute:02d} МСК."
    )


@dp.message(Command("reminder_off"))
async def cmd_reminder_off(message: Message):
    if not await admin_only(message):
        return
    db.set_setting("reminder_enabled", "0")
    await message.answer("Автоматические напоминания выключены.")


@dp.message(Command("reminder_status"))
async def cmd_reminder_status(message: Message):
    if not await admin_only(message):
        return
    hour, minute = db.get_reminder_time()
    enabled = db.reminder_enabled()
    run = db.get_run(today_key())
    if not run or run["kind"] == "skipped" or not run["poll_message_id"]:
        today_line = "сегодня опроса ещё нет"
    elif run["reminder_sent"]:
        today_line = "напоминание по сегодняшнему опросу уже отправлено"
    elif not enabled:
        today_line = "напоминание не будет отправлено (функция выключена)"
    else:
        today_line = f"напоминание по сегодняшнему опросу запланировано на {hour:02d}:{minute:02d} МСК"
    await message.answer(
        "<b>Напоминания о голосовании</b>\n"
        f"Статус: <b>{'включены' if enabled else 'выключены'}</b>\n"
        f"Время: <b>{hour:02d}:{minute:02d} МСК</b>\n"
        f"Сегодня: {today_line}"
    )


@dp.message(Command("reminder_time"))
async def cmd_reminder_time(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    parsed = parse_hhmm(command.args or "")
    if not parsed:
        await message.answer(
            "Использование: /reminder_time HH:MM\nНапример: /reminder_time 17:25"
        )
        return
    hour, minute = parsed
    db.set_setting("reminder_time", f"{hour:02d}:{minute:02d}")
    reschedule_reminder_job()
    await message.answer(f"Время напоминания изменено: {hour:02d}:{minute:02d} МСК.")
    await send_reminder_for_today(reason="time_change")


@dp.message(F.chat.id == CHAT_ID)
async def on_group_message(message: Message):
    if message.chat.id != CHAT_ID:
        return
    user = message.from_user
    if user and not user.is_bot:
        db.add_member(user.id, user.username, user.first_name)


@dp.poll_answer()
async def on_poll_answer(answer: PollAnswer):
    user = answer.user
    if not user or user.is_bot:
        return
    db.add_member(user.id, user.username, user.first_name)
    if answer.option_ids:
        db.record_vote(
            answer.poll_id,
            user.id,
            user.username,
            user.first_name,
            answer.option_ids,
        )
    else:
        db.remove_vote(answer.poll_id, user.id)
    log.info("Poll answer: poll=%s user=%s options=%s", answer.poll_id, user.id, answer.option_ids)


@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    if event.chat.id != CHAT_ID:
        return
    user = event.new_chat_member.user
    new_status = event.new_chat_member.status
    active_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    is_active = new_status in active_statuses or (
        new_status == ChatMemberStatus.RESTRICTED
        and bool(getattr(event.new_chat_member, "is_member", False))
    )
    if is_active:
        db.add_member(user.id, user.username, user.first_name)
        log.info("Member joined/updated: id=%s username=%s", user.id, user.username)
    else:
        db.remove_member(user.id, user.username)
        log.info("Member left/removed: id=%s", user.id)


async def main():
    global scheduler
    await bot.set_my_commands([
        BotCommand(command="now", description="Опубликовать опрос сейчас"),
        BotCommand(command="skip", description="Пропустить сегодняшний опрос"),
        BotCommand(command="edit", description="Изменить или сбросить опрос"),
        BotCommand(command="exclude", description="Не упоминать участника"),
        BotCommand(command="include", description="Снова упоминать участника"),
        BotCommand(command="forget", description="Убрать участника из списка упоминаний"),
        BotCommand(command="cleanup", description="Убрать вышедших из списка упоминаний"),
        BotCommand(command="reminder_on", description="Включить напоминания о голосовании"),
        BotCommand(command="reminder_off", description="Выключить напоминания о голосовании"),
        BotCommand(command="reminder_status", description="Показать состояние напоминаний"),
        BotCommand(command="reminder_time", description="Изменить время напоминания (HH:MM)"),
        BotCommand(command="members", description="Показать размер списка участников"),
        BotCommand(command="excluded", description="Показать список исключений"),
        BotCommand(command="preview", description="Показать будущий опрос"),
        BotCommand(command="status", description="Показать настройки и расписание"),
        BotCommand(command="test", description="Прислать тестовое упоминание"),
        BotCommand(command="help", description="Справка по командам"),
    ])
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        scheduled_poll,
        CronTrigger(hour=POLL_HOUR, minute=POLL_MINUTE, timezone=TIMEZONE),
        id="daily_poll",
        replace_existing=True,
    )
    reschedule_reminder_job()
    hour, minute = db.get_reminder_time()
    scheduler.start()
    log.info("Bot started. Daily poll at %02d:%02d Europe/Moscow", POLL_HOUR, POLL_MINUTE)
    log.info(
        "Reminders: enabled=%s, time=%02d:%02d Europe/Moscow",
        db.reminder_enabled(),
        hour,
        minute,
    )
    try:
        await send_reminder_for_today(reason="startup")
        await dp.start_polling(
            bot,
            allowed_updates=["message", "chat_member", "poll_answer"],
        )
    finally:
        scheduler.shutdown(wait=False)
        db.conn.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
