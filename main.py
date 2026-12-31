import asyncio
import csv
import html
import io
import json
import logging
import os
import re
import sqlite3
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PollAnswer,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

def resolve_db_path(raw_path: str, data_dir: Optional[str] = None) -> str:
    """Путь к файлу SQLite с защитой от потери базы при обновлении кода на хостинге.

    Абсолютный путь и ``:memory:`` используются как есть. Относительный ``DB_PATH``
    переносится в ``DATA_DIR`` (если задан) или в существующую папку ``/app/data``,
    чтобы база не лежала рядом с ``main.py`` и не затиралась обновлением из Git.
    """
    raw = (raw_path or "").strip() or "imperium.sqlite3"
    if raw == ":memory:":
        return raw
    path = Path(raw).expanduser()
    if path.is_absolute():
        return str(path)
    if data_dir is None:
        data_dir = os.getenv("DATA_DIR", "").strip()
        if not data_dir and Path("/app/data").is_dir():
            data_dir = "/app/data"
    if data_dir:
        return str(Path(data_dir).expanduser() / path)
    return str(path)


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID_RAW = os.getenv("CHAT_ID", "").strip()
REPORT_CHAT_ID_RAW = os.getenv("REPORT_CHAT_ID", "").strip() or "-1004475647982"
TIMEZONE_NAME = "Europe/Moscow"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
DB_PATH_RAW = os.getenv("DB_PATH", "imperium.sqlite3").strip() or "imperium.sqlite3"
DB_PATH = resolve_db_path(DB_PATH_RAW)
POLL_HOUR = int(os.getenv("POLL_HOUR", "17"))
POLL_MINUTE = int(os.getenv("POLL_MINUTE", "0"))
REMINDER_HOUR_DEFAULT = int(os.getenv("REMINDER_HOUR", "17"))
REMINDER_MINUTE_DEFAULT = int(os.getenv("REMINDER_MINUTE", "25"))
REPORT_HOUR_DEFAULT = 16
REPORT_MINUTE_DEFAULT = 30
SCHEDULE_REMINDER_HOUR_DEFAULT = 12
SCHEDULE_REMINDER_MINUTE_DEFAULT = 0
MEMBERSHIP_SYNC_HOUR = 11
MEMBERSHIP_SYNC_MINUTE = 0
MENTION_CHUNK_LIMIT = 3500
BACKUP_HOUR = 4
BACKUP_MINUTE = 0
try:
    BACKUP_KEEP = max(1, int(os.getenv("BACKUP_KEEP", "14") or "14"))
except ValueError:
    BACKUP_KEEP = 14
PURGE_CONFIRM_TTL_SECONDS = 15 * 60

SCHEMA_VERSION = 2
MAX_DURATION_DAYS = 365
MAX_AHEAD_DAYS = 366
MAX_REASON_LEN = 200
MAX_SCHEDULE_TEXT_LEN = 4000

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в .env")
if not CHAT_ID_RAW:
    raise RuntimeError("Укажи CHAT_ID в .env")
try:
    CHAT_ID = int(CHAT_ID_RAW)
    REPORT_CHAT_ID = int(REPORT_CHAT_ID_RAW)
except ValueError as exc:
    raise RuntimeError("CHAT_ID и REPORT_CHAT_ID должны быть числами (например, -1001234567890)") from exc
if CHAT_ID == 0 or REPORT_CHAT_ID == 0:
    raise RuntimeError("CHAT_ID и REPORT_CHAT_ID не могут быть равны 0")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


def redact_token(value: Any) -> str:
    text = str(value)
    if BOT_TOKEN:
        text = text.replace(BOT_TOKEN, "***")
    return text


class TokenRedactionFilter(logging.Filter):
    """Не даёт токену бота попасть в логи ни через сообщение, ни через traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not BOT_TOKEN:
            return True
        if isinstance(record.msg, str) and BOT_TOKEN in record.msg:
            record.msg = record.msg.replace(BOT_TOKEN, "***")
        if record.args:
            if isinstance(record.args, tuple):
                cleaned = []
                for arg in record.args:
                    if isinstance(arg, str):
                        cleaned.append(arg.replace(BOT_TOKEN, "***"))
                    elif isinstance(arg, BaseException):
                        cleaned.append(redact_token(arg))
                    else:
                        cleaned.append(arg)
                record.args = tuple(cleaned)
            elif isinstance(record.args, dict):
                record.args = {
                    key: (val.replace(BOT_TOKEN, "***") if isinstance(val, str) else val)
                    for key, val in record.args.items()
                }
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            except Exception:
                record.exc_text = str(record.exc_info[1]) if record.exc_info[1] else "exception"
            record.exc_info = None
        if record.exc_text and BOT_TOKEN in record.exc_text:
            record.exc_text = record.exc_text.replace(BOT_TOKEN, "***")
        if record.stack_info and BOT_TOKEN in record.stack_info:
            record.stack_info = record.stack_info.replace(BOT_TOKEN, "***")
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(TokenRedactionFilter())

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

EXPIRY_TEXT = (
    "Срок действия твоего графика завершился. Если график изменился или ты хочешь "
    "продолжить его действие, отправь боту новую информацию. Если ничего не изменилось, "
    "просто продли текущий график."
)

MENU_TEXT = (
    "<b>Личный кабинет графика</b>\n\n"
    "Здесь ты можешь:\n"
    "• отправить свой график;\n"
    "• посмотреть текущий график;\n"
    "• продлить его;\n"
    "• прочитать инструкцию.\n\n"
    "Выбери нужный раздел кнопкой ниже. Все даты и время — по Москве (МСК)."
)

NEW_SCHEDULE_PROMPT = (
    "Отправь график одним сообщением — просто напиши, до какого времени ты будешь в игре.\n\n"
    "Пример:\n"
    "Сегодня до 22:00\n"
    "Причина: школа\n\n"
    "Или на несколько дней сразу:\n"
    "До 23:00\n"
    "Срок: 3 дня\n\n"
    "Даты и время — по Москве (МСК). После отправки я покажу, что понял, и попрошу подтвердить."
)

INSTRUCTION_TEXT = (
    "<b>Инструкция по отправке графика</b>\n\n"
    "<b>1. Напиши, до какого времени ты доступен</b>\n"
    "Например:\n"
    "Сегодня до 22:00\n\n"
    "Можно добавить причину:\n"
    "Завтра до 23:00\n"
    "Причина: работа\n\n"
    "<b>2. Если график на несколько дней</b>\n"
    "Укажи дату и срок:\n"
    "До 23:00\n"
    "Срок: 3 дня\n\n"
    "График будет действовать 3 дня подряд, начиная с указанной даты (если дата не указана — с сегодня).\n\n"
    "<b>3. Несколько дней в одном сообщении</b>\n"
    "Пиши каждый день с новой строки:\n"
    "Сегодня до 21:00\n"
    "Завтра до 22:30\n"
    "28.12.2026 до 23:00\n"
    "Причина: работа\n\n"
    "<b>4. Подтверди график</b>\n"
    "Я покажу, что понял, и дам две кнопки:\n"
    "• «Всё верно» — сохранить график;\n"
    "• «Исправить» — изменить текст.\n\n"
    "<b>5. Что важно помнить</b>\n"
    "• Время — в формате ЧЧ:ММ, даты и время — по Москве (Europe/Moscow).\n"
    "• Даты: «сегодня», «завтра», «послезавтра» или ДД.ММ.ГГГГ.\n"
    "• Если дату не указать, график будет на сегодня. Без «Срок» — только на одну дату.\n"
    "• «Причина» и «Срок» относятся к ближайшей строке с датой и временем над ними.\n"
    "• «Причина» необязательна. Если её нет, в отчёте будет указано, что ты будешь сидеть полный график (т.к. не написал причину).\n"
    "• Новый график заменяет старый. «Продлить график» добавляет дни с тем же временем и причиной.\n"
    "• Когда срок графика закончится, я один раз напишу тебе в личные сообщения."
)

GROUP_HELP_TEXT = (
    "<b>Империум-бот: что я умею</b>\n\n"
    "<b>Для всех участников</b>\n"
    "• Открой диалог с ботом и нажми /start — там можно отправить график, посмотреть его, продлить или прочитать инструкцию.\n"
    "• Каждый день в 17:00 (МСК) я публикую опрос о сборе на завтра. Отметься в нём.\n"
    "• Если не проголосовал — я напомню.\n\n"
    "<b>Для администраторов</b>\n"
    "Команды ниже работают в основной и отчётной группах и только для администраторов этой группы.\n\n"
    "<b>Опрос</b>\n"
    "/now — опубликовать опрос сейчас\n"
    "/skip — отменить опрос на сегодня\n"
    "/edit 3 — изменить следующие 3 опроса\n"
    "/edit forever — изменить опрос навсегда\n"
    "/edit reset — вернуть стандартный опрос\n\n"
    "<b>Отчёт</b>\n"
    "/schedule_report — отчёт по графикам и опросу на сегодня (в отчётную группу)\n"
    "/schedule_report завтра — отчёт на завтра\n"
    "/schedule_report 28.12.2026 — отчёт на конкретную дату\n"
    "/schedule_remind [дата] — напомнить в ЛС тем, у кого нет графика (по умолчанию на завтра; повторно в тот же день не шлёт)\n"
    "/schedule_remind_on — включить ежедневное автонапоминание о графике на завтра\n"
    "/schedule_remind_off — выключить автонапоминание о графике\n"
    "/schedule_remind_time 12:00 — время автонапоминания о графике (МСК)\n"
    "/schedule_remind_status — состояние автонапоминания о графике\n"
    "/report_on — включить ежедневный автоотчёт на завтра в отчётную группу\n"
    "/report_off — выключить автоотчёт\n"
    "/report_time 16:30 — время автоотчёта на завтра (МСК)\n"
    "/report_status — состояние автоотчёта\n"
    "/stats [N] — статистика голосов, пропусков и активности\n"
    "/export votes — CSV с голосами и пропусками\n"
    "/export report [дата] — CSV с данными отчёта\n"
    "/history — последние события журнала\n"
    "/history @username или ID — история участника\n\n"
    "<b>Участники</b>\n"
    "/members — размер списка участников\n"
    "/excluded — список исключений\n"
    "/exclude @username или ID — не упоминать и не включать в отчёты (можно ответом на сообщение)\n"
    "/include @username или ID — вернуть в учёт\n"
    "/forget @username или ID — убрать из упоминаний; вернётся, если снова напишет в группу или проголосует\n"
    "/cleanup — проверить участников, отметить вышедших неактивными и убрать устаревшие записи (автосверка также идёт ежедневно в 11:00 МСК)\n"
    "/cleanup purge — показать неактивных и удалить их данные после подтверждения (навсегда)\n"
    "/delete_user @username или ID — навсегда удалить все данные о человеке (можно ответом на сообщение)\n\n"
    "<b>Резервные копии</b>\n"
    "/backup — создать копию базы данных прямо сейчас\n"
    f"Автобэкап — каждый день в {BACKUP_HOUR:02d}:{BACKUP_MINUTE:02d} МСК, хранятся последние {BACKUP_KEEP} копий\n\n"
    "<b>Напоминания</b>\n"
    "/reminder_on — включить\n"
    "/reminder_off — выключить\n"
    "/reminder_status — состояние и время\n"
    "/reminder_time 17:25 — изменить время (МСК)\n\n"
    "<b>Проверка</b>\n"
    "/preview — показать будущий опрос\n"
    "/status — настройки и расписание\n"
    "/test — тестовое упоминание\n"
    "/help — эта справка"
)

ACTION_LABELS = {
    "schedule_add": "Добавил(а) график",
    "schedule_update": "Обновил(а) график",
    "schedule_extend": "Продлил(а) график",
    "schedule_expire": "Истёк срок графика",
    "member_join": "Вступил(а) в группу",
    "member_return": "Вернулся(лась) в группу",
    "member_leave": "Вышел(ла) из группы",
    "member_forget": "Убран(а) из списка упоминаний",
    "exclude": "Исключён(а) из учёта",
    "include": "Возвращён(а) в учёт",
    "discord_set": "Указан Discord-ник",
}

SOURCE_LABELS = {
    "chat_member": "событие chat_member",
    "group_message": "сообщение в основной группе",
    "poll_answer": "голосование в опросе",
    "admin_command": "команда администратора в основной группе",
    "schedule_dm": "проверка членства при работе с графиком",
    "cleanup": "проверка команды /cleanup",
    "membership_sync": "автоматическая сверка состава",
    "dm": "личный диалог с ботом",
}


class EditTemplate(StatesGroup):
    waiting_for_template = State()


class ScheduleFlow(StatesGroup):
    waiting_schedule = State()
    waiting_confirm = State()
    waiting_extend = State()
    waiting_extend_days = State()
    waiting_discord = State()


# ---------------------------------------------------------------------------
# Общие утилиты
# ---------------------------------------------------------------------------

def now_msk() -> datetime:
    return datetime.now(TIMEZONE)


def today_msk() -> date:
    return now_msk().date()


def now_iso() -> str:
    return now_msk().isoformat(timespec="seconds")


def today_key() -> str:
    return today_msk().isoformat()


def date_for_tomorrow() -> str:
    return (today_msk() + timedelta(days=1)).strftime("%d.%m.%Y")


def normalize_username(value: Optional[str]) -> str:
    return (value or "").strip().lstrip("@").lower()


def normalize_discord_nick(value: Optional[str]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return None
    raw = raw.lstrip("@").strip()
    raw = re.sub(r"\s+", " ", raw)
    if not (1 <= len(raw) <= 64):
        return None
    if not re.fullmatch(r"[\w.\-# ]+", raw, re.UNICODE):
        return None
    return raw


def parse_hhmm(value: str):
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def format_date_ru(value) -> str:
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value[:10])
        except ValueError:
            return value
    if isinstance(value, datetime):
        value = value.date()
    return value.strftime("%d.%m.%Y")


def format_timestamp(value: Optional[str]) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TIMEZONE)
        return dt.astimezone(TIMEZONE).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return str(value)


def plural_days(n: int) -> str:
    n = abs(int(n))
    n10 = n % 10
    n100 = n % 100
    if n10 == 1 and n100 != 11:
        return f"{n} день"
    if 2 <= n10 <= 4 and not (12 <= n100 <= 14):
        return f"{n} дня"
    return f"{n} дней"


def expiry_for_date(d: date) -> str:
    """График на дату действует до 23:59:59 МСК этого дня."""
    return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=TIMEZONE).isoformat(timespec="seconds")


def format_member_name(
    first_name: Optional[str],
    last_name: Optional[str] = None,
    username: Optional[str] = None,
    user_id: Optional[int] = None,
    *,
    with_username: bool = False,
) -> str:
    name = " ".join(p for p in [(first_name or "").strip(), (last_name or "").strip()] if p).strip()
    uname = normalize_username(username) if username else ""
    if name and with_username and uname:
        return f"{name} (@{uname})"
    if name:
        return name
    if uname:
        return f"@{uname}"
    if user_id is not None:
        return f"ID {user_id}"
    return "Неизвестный участник"


def format_report_member_name(
    first_name: Optional[str],
    last_name: Optional[str] = None,
    username: Optional[str] = None,
    user_id: Optional[int] = None,
) -> str:
    """Имя для отчёта: всегда с @username, а без username — с Telegram ID."""
    label = format_member_name(
        first_name,
        last_name,
        username,
        user_id,
        with_username=True,
    )
    if username:
        return label
    if user_id is not None and label and f"ID {user_id}" not in label:
        return f"{label} (ID {user_id})"
    return label


def _row_get(row: Any, key: str, default=None):
    if row is None:
        return default
    try:
        if isinstance(row, dict):
            return row.get(key, default)
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def actor_fields(actor: Any) -> tuple[Optional[int], Optional[str]]:
    if actor is None:
        return None, None
    uid = getattr(actor, "id", None)
    if uid is None and isinstance(actor, dict):
        uid = actor.get("id") or actor.get("user_id")
    if uid is None:
        return None, None
    first = (getattr(actor, "first_name", None) or (actor.get("first_name") if isinstance(actor, dict) else None) or "").strip()
    last = (getattr(actor, "last_name", None) or (actor.get("last_name") if isinstance(actor, dict) else None) or "").strip()
    uname = normalize_username(getattr(actor, "username", None) or (actor.get("username") if isinstance(actor, dict) else None))
    name = " ".join(p for p in [first, last] if p) or (f"@{uname}" if uname else f"ID {uid}")
    if uname and first:
        name = f"{name} (@{uname})"
    return uid, name


# ---------------------------------------------------------------------------
# Парсер личного графика
# ---------------------------------------------------------------------------

class ScheduleParseError(ValueError):
    """Понятная пользователю ошибка разбора графика."""


@dataclass(frozen=True)
class ParsedScheduleEntry:
    schedule_date: date
    until_time: str
    reason: Optional[str] = None


_REL_DATE_RE = re.compile(r"^(сегодня|завтра|после\s*завтра)\b", re.IGNORECASE)
_ABS_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)")
_TIME_RE = re.compile(r"^(?:до\s+)?(\d{1,2})\s*[:.]\s*(\d{2})$", re.IGNORECASE)
_ATTR_START_RE = re.compile(r"^(причина|срок)\b", re.IGNORECASE)
_REASON_MARK_RE = re.compile(r"(?:^|[,;]\s*)причина\b\s*[:\-–—]?\s*", re.IGNORECASE)
_DURATION_RE = re.compile(r"(?:^|[,;\s])срок\b\s*[:\-–—]?\s*(\d{1,3})\s*([а-яёa-z.]*)", re.IGNORECASE)
_DURATION_INSIDE_REASON_RE = re.compile(r"[,;]\s*срок\b\s*[:\-–—]?\s*\d.*$", re.IGNORECASE)


def _strip_inline_attributes(line: str) -> tuple[str, Optional[str], Optional[int]]:
    """Выделяет из строки «Причина: ...» и «Срок: N дней», возвращает остаток (дату/время)."""
    working = line.strip()
    reason: Optional[str] = None
    duration: Optional[int] = None

    m = _REASON_MARK_RE.search(working)
    if m:
        before = working[:m.start()].strip(" ,;")
        rest = working[m.end():].strip()
        if not rest:
            raise ScheduleParseError("После «Причина» укажи текст причины или убери эту строку.")
        if _REASON_MARK_RE.search(rest):
            raise ScheduleParseError("В одной строке указано несколько причин. Оставь одну.")
        inside = _DURATION_INSIDE_REASON_RE.search(rest)
        if inside:
            duration_part = rest[inside.start():].strip(" ,;")
            reason_text = rest[:inside.start()].strip(" ,;")
            before = f"{before}, {duration_part}".strip(" ,;")
        else:
            reason_text = rest.strip(" ,;")
        if not reason_text:
            raise ScheduleParseError("После «Причина» укажи текст причины или убери эту строку.")
        reason_text = re.sub(r"\s+", " ", reason_text)
        if len(reason_text) > MAX_REASON_LEN:
            raise ScheduleParseError(f"Слишком длинная причина: максимум {MAX_REASON_LEN} символов.")
        reason = reason_text
        working = before

    if re.search(r"\bсрок\b", working, re.IGNORECASE):
        matches = list(_DURATION_RE.finditer(working))
        if not matches:
            raise ScheduleParseError("Не удалось понять срок. Напиши, например: «Срок: 3 дня».")
        values = []
        for dm in matches:
            val = int(dm.group(1))
            unit = (dm.group(2) or "").strip().lower()
            if unit and not unit.startswith("д"):
                raise ScheduleParseError("Не удалось понять срок. Пример: «Срок: 3 дня».")
            values.append(val)
        if len(set(values)) > 1:
            raise ScheduleParseError("Противоречие: в одной строке указаны разные сроки.")
        duration = values[0]
        if not (1 <= duration <= MAX_DURATION_DAYS):
            raise ScheduleParseError(f"Срок должен быть от 1 до {MAX_DURATION_DAYS} дней.")
        parts = []
        pos = 0
        for dm in matches:
            parts.append(working[pos:dm.start()])
            pos = dm.end()
        parts.append(working[pos:])
        working = "".join(parts).strip(" ,;")

    return working.strip(" ,;").strip(), reason, duration


def _parse_date_time_body(body: str, today: date) -> tuple[date, str]:
    raw = (body or "").strip()
    if not raw:
        raise ScheduleParseError("Не указаны дата и время. Пример: «Сегодня до 22:00».")
    raw = re.sub(r"^на\s+", "", raw, flags=re.IGNORECASE).strip()
    anchor = today
    rest = raw

    m = _REL_DATE_RE.match(raw)
    if m:
        token = re.sub(r"\s+", "", m.group(1).lower())
        delta = {"сегодня": 0, "завтра": 1, "послезавтра": 2}[token]
        anchor = today + timedelta(days=delta)
        rest = raw[m.end():].strip()
    else:
        m = _ABS_DATE_RE.match(raw)
        if m:
            d, mo, y = map(int, m.groups())
            try:
                anchor = date(y, mo, d)
            except ValueError:
                raise ScheduleParseError(
                    f"Дата {d:02d}.{mo:02d}.{y:04d} не существует. Проверь день и месяц."
                )
            rest = raw[m.end():].strip()
        elif re.match(r"^\d", raw) and not _TIME_RE.fullmatch(raw):
            raise ScheduleParseError(
                "Не удалось распознать дату. Используй «сегодня», «завтра», «послезавтра» "
                "или ДД.ММ.ГГГГ (например, 28.12.2026)."
            )

    if anchor < today:
        raise ScheduleParseError(
            f"Дата {format_date_ru(anchor)} уже прошла. Укажи сегодняшнюю или будущую дату."
        )
    if anchor > today + timedelta(days=MAX_AHEAD_DAYS):
        raise ScheduleParseError(
            f"Слишком далёкая дата: можно указать дату не дальше чем на {MAX_AHEAD_DAYS} дней вперёд."
        )

    rest = rest.strip(" ,;").strip()
    if not rest:
        raise ScheduleParseError("Не указано время. Пример: «Сегодня до 22:00».")
    tm = _TIME_RE.fullmatch(rest)
    if not tm:
        if anchor == today and rest == raw and not re.search(r"\d", raw):
            raise ScheduleParseError(
                f"Не удалось распознать строку «{raw}». Пример: «Сегодня до 22:00» или «28.12.2026 до 22:00»."
            )
        raise ScheduleParseError(
            "Не удалось распознать время. Укажи время в формате ЧЧ:ММ, например: «Сегодня до 22:00»."
        )
    hours = int(tm.group(1))
    minutes = int(tm.group(2))
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ScheduleParseError(
            f"Неправильное время «{hours:02d}:{minutes:02d}»: часы должны быть от 00 до 23, минуты от 00 до 59."
        )
    return anchor, f"{hours:02d}:{minutes:02d}"


def parse_schedule_text(text: str, today: Optional[date] = None) -> list[ParsedScheduleEntry]:
    """Разбирает текст графика в список записей по датам (Europe/Moscow)."""
    today = today or today_msk()
    if not isinstance(text, str):
        raise ScheduleParseError("Отправь график текстом.")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ScheduleParseError("Сообщение пустое. Отправь график текстом, например: «Сегодня до 22:00».")
    if len(text) > MAX_SCHEDULE_TEXT_LEN:
        raise ScheduleParseError(f"Сообщение слишком длинное. Отправь график короче (до {MAX_SCHEDULE_TEXT_LEN} символов).")

    blocks: list[list[str]] = []
    current_block: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if line:
            current_block.append(line)
        elif current_block:
            blocks.append(current_block)
            current_block = []
    if current_block:
        blocks.append(current_block)

    raw_entries: list[dict] = []
    for block in blocks:
        current: Optional[dict] = None
        for line in block:
            if _ATTR_START_RE.match(line):
                body, reason, duration = _strip_inline_attributes(line)
                if body:
                    raise ScheduleParseError(
                        f"Не удалось понять строку «{line}». Пример: «Причина: школа» или «Срок: 3 дня»."
                    )
                if current is None:
                    raise ScheduleParseError(
                        f"Строка «{line}» должна идти сразу после строки с датой и временем "
                        "(или укажи причину и срок в одной строке)."
                    )
                if reason is not None:
                    if current["reason"] is not None and current["reason"].lower() != reason.lower():
                        raise ScheduleParseError(
                            f"Противоречие: для {format_date_ru(current['date'])} указаны разные причины."
                        )
                    current["reason"] = reason
                if duration is not None:
                    if current["explicit_duration"] and current["duration"] != duration:
                        raise ScheduleParseError(
                            f"Противоречие: для {format_date_ru(current['date'])} указаны разные сроки."
                        )
                    current["duration"] = duration
                    current["explicit_duration"] = True
            else:
                body, reason, duration = _strip_inline_attributes(line)
                anchor, time_str = _parse_date_time_body(body, today)
                current = {
                    "date": anchor,
                    "time": time_str,
                    "reason": reason,
                    "duration": duration or 1,
                    "explicit_duration": duration is not None,
                }
                raw_entries.append(current)

    if not raw_entries:
        raise ScheduleParseError("В сообщении нет ни одной строки с датой и временем. Пример: «Сегодня до 22:00».")

    merged: dict[date, dict] = {}
    for entry in raw_entries:
        for i in range(entry["duration"]):
            d = entry["date"] + timedelta(days=i)
            if d > today + timedelta(days=MAX_AHEAD_DAYS):
                raise ScheduleParseError(
                    f"Срок выходит за допустимый предел ({MAX_AHEAD_DAYS} дней вперёд). Уменьши срок или сдвинь дату."
                )
            existing = merged.get(d)
            if existing is None:
                merged[d] = {"until_time": entry["time"], "reason": entry["reason"]}
                continue
            if existing["until_time"] != entry["time"]:
                raise ScheduleParseError(
                    f"Противоречие: на {format_date_ru(d)} указано разное время — "
                    f"до {existing['until_time']} и до {entry['time']}. Оставь один вариант."
                )
            r1 = (existing["reason"] or "").strip()
            r2 = (entry["reason"] or "").strip()
            if r1 and r2 and r1.lower() != r2.lower():
                raise ScheduleParseError(
                    f"Противоречие: на {format_date_ru(d)} указаны разные причины — «{r1}» и «{r2}»."
                )
            if not r1 and r2:
                existing["reason"] = entry["reason"]

    return [
        ParsedScheduleEntry(d, merged[d]["until_time"], merged[d]["reason"])
        for d in sorted(merged)
    ]


def looks_like_schedule(text: str) -> bool:
    low = (text or "").lower()
    if re.search(r"\d{1,2}[:.]\d{2}", low):
        return True
    return bool(re.search(r"\b(сегодня|завтра|послезавтра|причина|срок|до)\b", low))


def parse_report_date(raw: str, today: Optional[date] = None) -> tuple[Optional[date], Optional[str]]:
    today = today or today_msk()
    value = (raw or "").strip().lower()
    value = re.sub(r"^на\s+", "", value)
    if value in ("", "сегодня"):
        return today, None
    if value == "завтра":
        return today + timedelta(days=1), None
    if value in ("послезавтра", "после завтра"):
        return today + timedelta(days=2), None
    usage = (
        "Использование:\n"
        "/schedule_report — на сегодня\n"
        "/schedule_report завтра — на завтра\n"
        "/schedule_report 28.12.2026 — на конкретную дату"
    )
    m = _ABS_DATE_RE.fullmatch(value)
    if m:
        d, mo, y = map(int, m.groups())
        try:
            return date(y, mo, d), None
        except ValueError:
            return None, f"Дата {d:02d}.{mo:02d}.{y:04d} не существует. Проверь день и месяц.\n\n{usage}"
    return None, "Не удалось понять дату.\n\n" + usage


def parse_remind_date(raw: str, today: Optional[date] = None) -> tuple[Optional[date], Optional[str]]:
    """Дата для /schedule_remind: без аргумента — завтра, иначе как у отчёта."""
    today = today or today_msk()
    if not (raw or "").strip():
        return today + timedelta(days=1), None
    target, error = parse_report_date(raw, today=today)
    if not error:
        return target, None
    first_line = error.split("\n\n", 1)[0]
    usage = (
        "Использование:\n"
        "/schedule_remind — на завтра\n"
        "/schedule_remind сегодня — на сегодня\n"
        "/schedule_remind 28.12.2026 — на конкретную дату"
    )
    return None, f"{first_line}\n\n{usage}"


# ---------------------------------------------------------------------------
# База данных
# ---------------------------------------------------------------------------

class Database:
    def __init__(self, path: str):
        self.path = str(path)
        self._is_memory = self.path == ":memory:"
        self.backup_path: Optional[str] = None
        self.journal_mode: Optional[str] = None

        if not self._is_memory:
            parent = Path(self.path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(self.path, timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 10000")
        try:
            self.conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error:
            pass
        if not self._is_memory:
            try:
                mode = self.conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                self.journal_mode = str(mode).lower()
            except sqlite3.Error as exc:
                log.warning("Не удалось включить WAL для %s: %s", self.path, exc)
        try:
            self.conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.Error:
            pass

        self._prepare_schema()
        self._seed()
        self._defaults()

    # ----- схема и миграции ------------------------------------------------

    def _table_columns(self, table: str) -> set[str]:
        return {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}

    def _has_user_tables(self) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone() is not None

    def _backup_before_migration(self) -> Optional[str]:
        if self._is_memory:
            return None
        stamp = now_msk().strftime("%Y%m%d-%H%M%S")
        backup_path = f"{self.path}.backup-{stamp}.sqlite3"
        counter = 1
        while os.path.exists(backup_path):
            backup_path = f"{self.path}.backup-{stamp}-{counter}.sqlite3"
            counter += 1
        try:
            dest = sqlite3.connect(backup_path)
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
        except Exception:
            log.exception("Не удалось создать резервную копию SQLite перед миграцией")
            raise
        self.backup_path = backup_path
        log.info("Создана резервная копия SQLite перед миграцией: %s", backup_path)
        return backup_path

    def _create_legacy_tables(self):
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER UNIQUE,
                    username TEXT UNIQUE COLLATE NOCASE,
                    first_name TEXT,
                    active INTEGER NOT NULL DEFAULT 1
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS excluded (
                    username TEXT PRIMARY KEY COLLATE NOCASE
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_runs (
                    date TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    poll_message_id INTEGER,
                    poll_options TEXT
                )
            """)
            self.conn.execute("""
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

    def _add_missing_columns(self):
        member_cols = self._table_columns("members")
        for name, ddl in (
            ("last_name", "TEXT"),
            ("discord_nickname", "TEXT"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ):
            if name not in member_cols:
                self.conn.execute(f"ALTER TABLE members ADD COLUMN {name} {ddl}")
        run_cols = self._table_columns("daily_runs")
        if "poll_id" not in run_cols:
            self.conn.execute("ALTER TABLE daily_runs ADD COLUMN poll_id TEXT")
        if "reminder_sent" not in run_cols:
            self.conn.execute(
                "ALTER TABLE daily_runs ADD COLUMN reminder_sent INTEGER NOT NULL DEFAULT 0"
            )
        if "reminder_sent_at" not in run_cols:
            self.conn.execute("ALTER TABLE daily_runs ADD COLUMN reminder_sent_at TEXT")
        if "poll_options" not in run_cols:
            # Снимок вариантов ответа на момент публикации опроса (JSON-список).
            self.conn.execute("ALTER TABLE daily_runs ADD COLUMN poll_options TEXT")
        self.conn.commit()

    def _create_extended_tables(self):
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS exclusions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    username TEXT COLLATE NOCASE,
                    created_at TEXT NOT NULL,
                    created_by INTEGER,
                    source TEXT
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    schedule_date TEXT NOT NULL,
                    until_time TEXT NOT NULL,
                    reason TEXT,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(user_id, schedule_date)
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schedule_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    schedule_date TEXT NOT NULL,
                    until_time TEXT NOT NULL,
                    reason TEXT,
                    expires_at TEXT,
                    change_type TEXT NOT NULL,
                    batch_id TEXT,
                    created_at TEXT NOT NULL,
                    archived_at TEXT
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schedule_expiry_state (
                    user_id INTEGER PRIMARY KEY,
                    last_expires_at TEXT NOT NULL,
                    notified_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sent',
                    last_schedule_date TEXT
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS schedule_reminders (
                    user_id INTEGER NOT NULL,
                    target_date TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sending',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, target_date)
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS action_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    username TEXT,
                    first_name TEXT,
                    action TEXT NOT NULL,
                    details TEXT,
                    actor_id INTEGER,
                    actor_name TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            indexes = [
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_exclusions_user_id ON exclusions(user_id) WHERE user_id IS NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_exclusions_username ON exclusions(username) WHERE username IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS idx_members_active ON members(active)",
                "CREATE INDEX IF NOT EXISTS idx_schedules_date ON schedules(schedule_date)",
                "CREATE INDEX IF NOT EXISTS idx_schedules_user_date ON schedules(user_id, schedule_date)",
                "CREATE INDEX IF NOT EXISTS idx_schedule_history_user_date ON schedule_history(user_id, schedule_date)",
                "CREATE INDEX IF NOT EXISTS idx_action_history_user_id ON action_history(user_id, created_at)",
                "CREATE INDEX IF NOT EXISTS idx_action_history_created_at ON action_history(created_at)",
                "CREATE INDEX IF NOT EXISTS idx_action_history_action ON action_history(action)",
            ]
            for sql in indexes:
                self.conn.execute(sql)

    def _prepare_schema(self):
        had_tables = self._has_user_tables()
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if had_tables and version < SCHEMA_VERSION:
            self._backup_before_migration()
        self._create_legacy_tables()
        self._add_missing_columns()
        self._create_extended_tables()
        if version < SCHEMA_VERSION:
            try:
                with self.conn:
                    self._run_data_migrations()
                    self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    self.conn.execute(
                        "INSERT INTO settings(key, value) VALUES('schema_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (str(SCHEMA_VERSION),),
                    )
            except Exception:
                log.exception("Ошибка миграции SQLite. Резервная копия: %s", self.backup_path)
                raise
            log.info(
                "SQLite schema v%s готова (было v%s); резервная копия: %s",
                SCHEMA_VERSION,
                version,
                self.backup_path or "не требовалась (новая база)",
            )

    def _run_data_migrations(self):
        now = now_iso()
        self.conn.execute(
            "UPDATE members SET created_at = COALESCE(created_at, ?), updated_at = COALESCE(updated_at, ?)",
            (now, now),
        )
        # Переносим старые исключения по username в новую таблицу exclusions.
        # Старая таблица excluded не удаляется и не очищается.
        for row in self.conn.execute("SELECT username FROM excluded").fetchall():
            self._insert_exclusion_no_commit(None, row["username"], source="legacy")

    # ----- настройки -------------------------------------------------------

    def get_setting(self, key):
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key, value):
        with self.conn:
            self.conn.execute(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (key, value),
            )

    def _seed(self):
        """Начальный список только при первом запуске; старые данные не перезаписываются."""
        if self.get_setting("seed_members_done") is None:
            has_members = self.conn.execute("SELECT 1 FROM members LIMIT 1").fetchone() is not None
            if not has_members:
                now = now_iso()
                with self.conn:
                    for username in INITIAL_MEMBERS:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO members(username, active, created_at, updated_at) VALUES (?, 1, ?, ?)",
                            (normalize_username(username), now, now),
                        )
            self.set_setting("seed_members_done", "1")
        if self.get_setting("seed_excluded_done") is None:
            has_excluded = self.conn.execute("SELECT 1 FROM exclusions LIMIT 1").fetchone() is not None
            if not has_excluded:
                with self.conn:
                    for username in EXCLUDED_DEFAULT:
                        self._insert_exclusion_no_commit(None, username, source="seed")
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
        if self.get_setting("report_enabled") is None:
            self.set_setting("report_enabled", "0")
        if self.get_setting("report_time") is None:
            self.set_setting(
                "report_time",
                f"{REPORT_HOUR_DEFAULT:02d}:{REPORT_MINUTE_DEFAULT:02d}",
            )

    # ----- участники -------------------------------------------------------

    def _get_member_row(self, user_id=None, username=None):
        if user_id is not None:
            row = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            if row:
                return row
        uname = normalize_username(username) if username else None
        if uname:
            return self.conn.execute(
                "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()
        return None

    def get_member(self, user_id):
        return self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()

    def get_member_by_username(self, username):
        uname = normalize_username(username)
        if not uname:
            return None
        return self.conn.execute(
            "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
        ).fetchone()

    def _resolve_exclusion_for_member_no_commit(self, user_id, username):
        if user_id is None:
            return
        uname = normalize_username(username) if username else None
        row_uid = self.conn.execute(
            "SELECT id, username FROM exclusions WHERE user_id=?", (user_id,)
        ).fetchone()
        row_uname = None
        if uname:
            row_uname = self.conn.execute(
                "SELECT id, user_id FROM exclusions WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()
        if row_uid is not None:
            if uname and not row_uid["username"]:
                self.conn.execute("UPDATE exclusions SET username=? WHERE id=?", (uname, row_uid["id"]))
            if row_uname is not None and row_uname["id"] != row_uid["id"] and row_uname["user_id"] is None:
                self.conn.execute("DELETE FROM exclusions WHERE id=?", (row_uname["id"],))
        elif row_uname is not None and row_uname["user_id"] is None:
            self.conn.execute("UPDATE exclusions SET user_id=? WHERE id=?", (user_id, row_uname["id"]))

    def register_telegram_user(
        self,
        user_id: int,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        *,
        make_active: bool = True,
        source: str = "group",
        log_event: bool = True,
        now: Optional[datetime] = None,
    ) -> dict:
        """Создаёт/обновляет участника по Telegram ID.

        make_active=True  — пометить активным (вступил, написал в группе, проголосовал).
        make_active=False — обновить профиль, не меняя active (новый участник создаётся неактивным).
        """
        if user_id is None:
            return {"status": "noop", "changed": False, "member_id": None, "active": False}
        uname = normalize_username(username) if username else None
        first = (first_name or "").strip() or None
        last = (last_name or "").strip() or None
        now_str = (now or now_msk()).isoformat(timespec="seconds")
        source_label = SOURCE_LABELS.get(source, source)

        with self.conn:
            by_uid = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            by_uname = None
            if uname:
                by_uname = self.conn.execute(
                    "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
                ).fetchone()

            status = "unchanged"
            action: Optional[str] = None
            details: Optional[str] = None
            final_active = False
            member_id = None

            if by_uid is not None:
                other = by_uname if (by_uname is not None and by_uname["id"] != by_uid["id"]) else None
                if other is not None:
                    # Не удаляем старую запись физически: сохраняем её историю,
                    # но освобождаем username и снимаем активность, чтобы не было дублей.
                    self.conn.execute(
                        "UPDATE members SET username=NULL, active=0, updated_at=? WHERE id=?",
                        (now_str, other["id"]),
                    )
                old_active = bool(by_uid["active"])
                new_active = True if make_active else old_active
                final_active = new_active
                member_id = by_uid["id"]
                changed_fields = (
                    by_uid["username"] != uname
                    or (by_uid["first_name"] or None) != first
                    or (by_uid["last_name"] or None) != last
                )
                if changed_fields or new_active != old_active:
                    self.conn.execute(
                        "UPDATE members SET username=?, first_name=?, last_name=?, active=?, updated_at=? WHERE id=?",
                        (uname, first, last, 1 if new_active else 0, now_str, by_uid["id"]),
                    )
                if make_active and not old_active:
                    status = "returned"
                    action = "member_return"
                    details = f"Участник вернулся(лась) в основную группу ({source_label})."
                elif changed_fields or new_active != old_active:
                    status = "updated"
                self._resolve_exclusion_for_member_no_commit(user_id, uname)

            elif by_uname is not None and by_uname["user_id"] is None:
                # Привязываем Telegram ID к старой записи-placeholder, сохраняя её id и историю.
                # Без подтверждения членства (make_active=False) placeholder не должен
                # автоматически считаться активным участником основной группы.
                old_active = bool(by_uname["active"])
                new_active = True if make_active else False
                final_active = new_active
                member_id = by_uname["id"]
                self.conn.execute(
                    "UPDATE members SET user_id=?, username=?, first_name=?, last_name=?, active=?, updated_at=? WHERE id=?",
                    (user_id, uname, first, last, 1 if new_active else 0, now_str, by_uname["id"]),
                )
                if make_active:
                    if old_active:
                        status = "linked"
                        action = "member_join"
                        details = (
                            f"Аккаунт @{uname or user_id} привязан к Telegram ID {user_id} ({source_label})."
                        )
                    else:
                        status = "returned"
                        action = "member_return"
                        details = (
                            f"Участник вернулся(лась) в основную группу; запись @{uname or user_id} "
                            f"привязана к Telegram ID {user_id} ({source_label})."
                        )
                else:
                    status = "linked_inactive"
                self._resolve_exclusion_for_member_no_commit(user_id, uname)

            else:
                if by_uname is not None:
                    # username теперь принадлежит другому Telegram-аккаунту
                    self.conn.execute(
                        "UPDATE members SET username=NULL, updated_at=? WHERE id=?",
                        (now_str, by_uname["id"]),
                    )
                new_active = True if make_active else False
                final_active = new_active
                cur = self.conn.execute(
                    "INSERT INTO members(user_id, username, first_name, last_name, active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, uname, first, last, 1 if new_active else 0, now_str, now_str),
                )
                member_id = cur.lastrowid
                status = "created" if new_active else "created_inactive"
                if new_active:
                    action = "member_join"
                    details = f"Участник вступил(а) в основную группу ({source_label})."
                self._resolve_exclusion_for_member_no_commit(user_id, uname)

            if action and log_event:
                self._log_action_no_commit(
                    user_id=user_id,
                    username=uname,
                    first_name=first,
                    action=action,
                    details=details,
                    created_at=now_str,
                )
            return {
                "status": status,
                "changed": status != "unchanged",
                "member_id": member_id,
                "active": final_active,
            }

    def add_member(self, user_id, username, first_name=None, last_name=None):
        """Совместимость со старым кодом: создать/обновить и сделать активным."""
        return self.register_telegram_user(
            user_id, username, first_name, last_name, make_active=True, source="group"
        )["changed"]

    def update_member(self, user_id, username, first_name, last_name=None):
        return self.add_member(user_id, username, first_name, last_name)

    def sync_profile(self, user_id, username=None, first_name=None, last_name=None) -> dict:
        """Обновить профиль (DM, отчётная группа), не делая нового пользователя активным."""
        return self.register_telegram_user(
            user_id, username, first_name, last_name, make_active=False, source="dm", log_event=False
        )

    def deactivate_member(
        self,
        user_id: int,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        *,
        source: str = "leave",
        action: str = "member_leave",
        actor: Any = None,
        details: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict:
        """Помечает участника неактивным, не удаляя запись, графики и историю."""
        uname = normalize_username(username) if username else None
        first = (first_name or "").strip() or None
        last = (last_name or "").strip() or None
        now_str = (now or now_msk()).isoformat(timespec="seconds")
        actor_id, actor_name = actor_fields(actor)
        source_label = SOURCE_LABELS.get(source, source)

        with self.conn:
            row = None
            if user_id is not None:
                row = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            if row is None and uname:
                candidate = self.conn.execute(
                    "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
                ).fetchone()
                if candidate is not None and (candidate["user_id"] is None or candidate["user_id"] == user_id):
                    row = candidate

            if row is None:
                if action == "member_leave" and user_id is not None:
                    self.conn.execute(
                        "INSERT INTO members(user_id, username, first_name, last_name, active, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 0, ?, ?)",
                        (user_id, uname, first, last, now_str, now_str),
                    )
                    self._log_action_no_commit(
                        user_id=user_id,
                        username=uname,
                        first_name=first,
                        action=action,
                        details=details or f"Участник вышел(ла) из основной группы или был(а) удалён(а) ({source_label}).",
                        actor_id=actor_id,
                        actor_name=actor_name,
                        created_at=now_str,
                    )
                    return {"status": "created_inactive", "changed": True}
                return {"status": "not_found", "changed": False}

            safe_uname = uname
            if uname:
                conflict = self.conn.execute(
                    "SELECT id FROM members WHERE username=? COLLATE NOCASE AND id<>?",
                    (uname, row["id"]),
                ).fetchone()
                if conflict is not None:
                    safe_uname = None
            link_uid = row["user_id"] if row["user_id"] is not None else user_id
            new_uname = safe_uname or row["username"]
            new_first = first or row["first_name"]
            new_last = last or row["last_name"]
            self.conn.execute(
                "UPDATE members SET user_id=COALESCE(user_id, ?), username=COALESCE(?, username), "
                "first_name=COALESCE(?, first_name), last_name=COALESCE(?, last_name), updated_at=? WHERE id=?",
                (link_uid, safe_uname, first, last, now_str, row["id"]),
            )
            if bool(row["active"]):
                self.conn.execute("UPDATE members SET active=0 WHERE id=?", (row["id"],))
                if action == "member_leave":
                    default_details = (
                        f"Участник вышел(ла) из основной группы или был(а) удалён(а) ({source_label})."
                    )
                elif action == "member_forget":
                    default_details = "Убран(а) из списка упоминаний администратором. Запись и история сохранены."
                else:
                    default_details = f"Участник отмечен(а) неактивным(ой) ({source_label})."
                self._log_action_no_commit(
                    user_id=row["user_id"] if row["user_id"] is not None else user_id,
                    username=new_uname,
                    first_name=new_first,
                    action=action,
                    details=details or default_details,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    created_at=now_str,
                )
                return {"status": "deactivated", "changed": True}
            return {"status": "unchanged", "changed": False}

    def remove_member(self, user_id, username=None):
        """Совместимость: раньше удалял запись, теперь безопасно деактивирует."""
        result = self.deactivate_member(user_id, username, source="cleanup", action="member_leave")
        return result["changed"]

    def forget_member(self, value: str, actor: Any = None) -> bool:
        raw = (value or "").strip().lstrip("@")
        if not raw:
            return False
        if raw.lstrip("-").isdigit():
            row = self.conn.execute("SELECT * FROM members WHERE user_id=?", (int(raw),)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM members WHERE username=? COLLATE NOCASE", (normalize_username(raw),)
            ).fetchone()
        if row is None or not row["active"]:
            return False
        result = self.deactivate_member(
            row["user_id"],
            row["username"],
            row["first_name"],
            row["last_name"],
            source="admin",
            action="member_forget",
            actor=actor,
        )
        return result["changed"]

    def list_members(self):
        return self.conn.execute(
            "SELECT * FROM members WHERE active=1 ORDER BY COALESCE(username, first_name)"
        ).fetchall()

    def list_all_members(self):
        return self.conn.execute(
            "SELECT * FROM members ORDER BY "
            "COALESCE(NULLIF(TRIM(first_name), ''), NULLIF(TRIM(last_name), ''), username, ''), id"
        ).fetchall()

    def list_inactive_members(self):
        return self.conn.execute(
            "SELECT * FROM members WHERE active=0 ORDER BY "
            "COALESCE(NULLIF(TRIM(first_name), ''), NULLIF(TRIM(last_name), ''), username, ''), id"
        ).fetchall()

    def count_active_members(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM members WHERE active=1").fetchone()[0])

    def set_discord_nickname(self, user_id: int, nickname: str, now: Optional[datetime] = None) -> bool:
        nick = (nickname or "").strip()
        if not nick:
            return False
        now_str = (now or now_msk()).isoformat(timespec="seconds")
        with self.conn:
            row = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                cur = self.conn.execute(
                    "INSERT INTO members(user_id, active, discord_nickname, created_at, updated_at) VALUES (?, 0, ?, ?, ?)",
                    (user_id, nick, now_str, now_str),
                )
                self._log_action_no_commit(
                    user_id=user_id,
                    action="discord_set",
                    details=f"Указан Discord-ник: {nick}",
                    created_at=now_str,
                )
                return True
            old = row["discord_nickname"]
            if old == nick:
                return False
            self.conn.execute(
                "UPDATE members SET discord_nickname=?, updated_at=? WHERE user_id=?",
                (nick, now_str, user_id),
            )
            details = f"Указан Discord-ник: {nick}" + (f" (было: {old})" if old else "")
            self._log_action_no_commit(
                user_id=user_id,
                username=row["username"],
                first_name=row["first_name"],
                action="discord_set",
                details=details,
                created_at=now_str,
            )
            return True

    # ----- исключения ------------------------------------------------------

    def _insert_exclusion_no_commit(
        self,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        *,
        source: str = "manual",
        created_by: Optional[int] = None,
    ) -> bool:
        uname = normalize_username(username) if username else None
        if user_id is None and not uname:
            return False

        member = None
        if user_id is not None:
            member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
        if member is None and uname:
            member = self.conn.execute(
                "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()
        if member is not None:
            if user_id is None:
                user_id = member["user_id"]
            if uname is None and member["username"]:
                uname = normalize_username(member["username"])

        row_uid = None
        if user_id is not None:
            row_uid = self.conn.execute("SELECT * FROM exclusions WHERE user_id=?", (user_id,)).fetchone()
        row_uname = None
        if uname:
            row_uname = self.conn.execute(
                "SELECT * FROM exclusions WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()

        newly_added = False
        now = now_iso()
        if row_uid is not None and row_uname is not None and row_uid["id"] != row_uname["id"]:
            self.conn.execute("DELETE FROM exclusions WHERE id=?", (row_uname["id"],))
            self.conn.execute(
                "UPDATE exclusions SET username=COALESCE(username, ?) WHERE id=?",
                (uname, row_uid["id"]),
            )
        elif row_uid is not None:
            if uname and not row_uid["username"]:
                self.conn.execute("UPDATE exclusions SET username=? WHERE id=?", (uname, row_uid["id"]))
        elif row_uname is not None:
            if user_id is not None and row_uname["user_id"] is None:
                self.conn.execute("UPDATE exclusions SET user_id=? WHERE id=?", (user_id, row_uname["id"]))
        else:
            self.conn.execute(
                "INSERT INTO exclusions(user_id, username, created_at, created_by, source) VALUES (?, ?, ?, ?, ?)",
                (user_id, uname, now, created_by, source),
            )
            newly_added = True

        if uname:
            # Зеркало в старой таблице excluded для обратной совместимости.
            self.conn.execute("INSERT OR IGNORE INTO excluded(username) VALUES (?)", (uname,))
        return newly_added

    def exclude_target(
        self,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        *,
        actor: Any = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        source: str = "manual",
    ) -> tuple[bool, Optional[sqlite3.Row]]:
        uname = normalize_username(username) if username else None
        member = None
        if user_id is not None:
            member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
        if member is None and uname:
            member = self.conn.execute(
                "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()
        if member is not None:
            if user_id is None:
                user_id = member["user_id"]
            if uname is None and member["username"]:
                uname = normalize_username(member["username"])
            first_name = first_name or member["first_name"]
            last_name = last_name or member["last_name"]
        actor_id, actor_name = actor_fields(actor)
        with self.conn:
            added = self._insert_exclusion_no_commit(
                user_id=user_id, username=uname, source=source, created_by=actor_id
            )
            if added:
                target_desc = []
                if first_name:
                    target_desc.append(first_name)
                if uname:
                    target_desc.append(f"@{uname}")
                if user_id is not None:
                    target_desc.append(f"ID {user_id}")
                details = (
                    f"Исключён(а) из учёта администратором {actor_name or '—'}: "
                    + (", ".join(target_desc) or "—")
                )
                self._log_action_no_commit(
                    user_id=user_id,
                    username=uname,
                    first_name=first_name,
                    action="exclude",
                    details=details[:500],
                    actor_id=actor_id,
                    actor_name=actor_name,
                )
        row = self.conn.execute(
            "SELECT * FROM exclusions WHERE (user_id IS NOT NULL AND user_id=?) "
            "OR (username IS NOT NULL AND username=? COLLATE NOCASE) ORDER BY id LIMIT 1",
            (user_id, uname or ""),
        ).fetchone()
        return added, row

    def include_target(
        self,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        *,
        actor: Any = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
    ) -> bool:
        uname = normalize_username(username) if username else None
        member = None
        if user_id is not None:
            member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
        if member is None and uname:
            member = self.conn.execute(
                "SELECT * FROM members WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone()
        if member is not None:
            if user_id is None:
                user_id = member["user_id"]
            if uname is None and member["username"]:
                uname = normalize_username(member["username"])
            first_name = first_name or member["first_name"]
            last_name = last_name or member["last_name"]

        conds = []
        params: list[Any] = []
        if user_id is not None:
            conds.append("e.user_id = ?")
            params.append(user_id)
        if uname:
            conds.append("e.username = ? COLLATE NOCASE")
            params.append(uname)
        if not conds:
            return False
        actor_id, actor_name = actor_fields(actor)
        with self.conn:
            rows = self.conn.execute(
                "SELECT e.id, e.user_id, e.username, m.username AS member_username, "
                "m.first_name, m.last_name FROM exclusions e "
                "LEFT JOIN members m ON m.user_id = e.user_id WHERE " + " OR ".join(conds),
                params,
            ).fetchall()
            if not rows:
                return False
            ids = sorted({r["id"] for r in rows})
            usernames = {normalize_username(r["username"]) for r in rows if r["username"]}
            if uname:
                usernames.add(uname)
            for row_id in ids:
                self.conn.execute("DELETE FROM exclusions WHERE id=?", (row_id,))
            for u in usernames:
                self.conn.execute("DELETE FROM excluded WHERE username=? COLLATE NOCASE", (u,))
            snap = rows[0]
            snap_uid = user_id if user_id is not None else snap["user_id"]
            snap_uname = uname or snap["username"] or (normalize_username(snap["member_username"]) if snap["member_username"] else None)
            snap_first = first_name or snap["first_name"]
            target_desc = []
            if snap_first:
                target_desc.append(snap_first)
            if snap_uname:
                target_desc.append(f"@{snap_uname}")
            if snap_uid is not None:
                target_desc.append(f"ID {snap_uid}")
            details = (
                f"Возвращён(а) в учёт администратором {actor_name or '—'}: "
                + (", ".join(target_desc) or "—")
            )
            self._log_action_no_commit(
                user_id=snap_uid,
                username=snap_uname,
                first_name=snap_first,
                action="include",
                details=details[:500],
                actor_id=actor_id,
                actor_name=actor_name,
            )
            return True

    def exclude(self, username):
        """Совместимость со старым API."""
        value = (username or "").strip().lstrip("@")
        if value.lstrip("-").isdigit():
            added, _ = self.exclude_target(user_id=int(value))
            return added
        added, _ = self.exclude_target(username=value)
        return added

    def include(self, username):
        """Совместимость со старым API."""
        value = (username or "").strip().lstrip("@")
        if value.lstrip("-").isdigit():
            return self.include_target(user_id=int(value))
        return self.include_target(username=value)

    def is_excluded(self, user_id=None, username=None) -> bool:
        if isinstance(user_id, str) and username is None:
            username = user_id
            user_id = None
        if user_id is not None:
            if self.conn.execute("SELECT 1 FROM exclusions WHERE user_id=?", (user_id,)).fetchone():
                return True
        uname = normalize_username(username) if username else None
        if uname:
            if self.conn.execute(
                "SELECT 1 FROM exclusions WHERE username=? COLLATE NOCASE", (uname,)
            ).fetchone():
                return True
        return False

    def list_excluded(self):
        return self.conn.execute(
            "SELECT e.id, e.user_id, e.username, e.created_at, e.created_by, e.source, "
            "m.username AS member_username, m.first_name AS first_name, m.last_name AS last_name "
            "FROM exclusions e LEFT JOIN members m ON m.user_id = e.user_id "
            "ORDER BY COALESCE(m.first_name, e.username, ''), e.id"
        ).fetchall()

    def cleanup_placeholder_members(
        self, actor: Any = None, now: Optional[datetime] = None
    ) -> list[dict]:
        """Убирает из активных стартовые записи без Telegram ID (placeholder-ы).

        Физически ничего не удаляется: запись, график и история сохраняются.
        Когда человек проявится в группе и его username совпадёт с записью,
        register_telegram_user привяжет Telegram ID и вернёт запись в активные.
        """
        rows = self.conn.execute(
            "SELECT * FROM members WHERE active=1 AND user_id IS NULL ORDER BY id"
        ).fetchall()
        changed: list[dict] = []
        for row in rows:
            result = self.deactivate_member(
                None,
                row["username"],
                row["first_name"],
                row["last_name"],
                source="cleanup",
                action="member_forget",
                actor=actor,
                details=(
                    "Проверка /cleanup: запись без Telegram ID убрана из списка упоминаний. "
                    "Запись и история сохранены; при появлении в группе с тем же username "
                    "Telegram ID привяжется автоматически."
                ),
                now=now,
            )
            if result.get("changed"):
                changed.append(dict(row))
        return changed

    def cleanup_ghost_exclusions(self) -> list[dict]:
        """Удаляет устаревшие username-only исключения из legacy/seed без участника.

        Исключения администратора (source='admin_command' и т.п.), записи с
        Telegram ID и исключения, совпадающие с существующим участником, не трогаются.
        """
        rows = self.conn.execute(
            "SELECT e.* FROM exclusions e "
            "WHERE e.user_id IS NULL AND LOWER(COALESCE(e.source, '')) IN ('legacy', 'seed') "
            "AND e.username IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM members m WHERE m.username = e.username COLLATE NOCASE)"
        ).fetchall()
        if not rows:
            return []
        removed: list[dict] = []
        with self.conn:
            for row in rows:
                self.conn.execute("DELETE FROM exclusions WHERE id=?", (row["id"],))
                self.conn.execute(
                    "DELETE FROM excluded WHERE username=? COLLATE NOCASE", (row["username"],)
                )
                removed.append(dict(row))
        return removed

    def purge_user(
        self, user_id: Optional[int] = None, username: Optional[str] = None
    ) -> dict:
        """Безвозвратно удаляет все сохранённые данные о человеке.

        Ищет по Telegram ID и/или username во всех таблицах: members, exclusions,
        excluded, schedules, schedule_history, schedule_expiry_state,
        schedule_reminders, action_history, poll_votes. В журнал действий запись
        не добавляется, чтобы не оставлять упоминаний об удалённом человеке.
        """
        uname = normalize_username(username) if username else None
        if user_id is None and not uname:
            return {"found": False, "deleted": {}, "display": {}}

        ids: set[int] = set()
        unames: set[str] = set()
        if user_id is not None:
            try:
                ids.add(int(user_id))
            except (TypeError, ValueError):
                pass
        if uname:
            unames.add(uname)

        def add_id(value: Any) -> None:
            if value is None:
                return
            try:
                ids.add(int(value))
            except (TypeError, ValueError):
                pass

        def add_uname(value: Any) -> None:
            norm = normalize_username(value) if value else None
            if norm:
                unames.add(norm)

        display: dict[str, Any] = {
            "user_id": user_id,
            "username": uname,
            "first_name": None,
            "last_name": None,
        }

        with self.conn:
            # Собираем все связанные идентификаторы (ID и username) из members/exclusions.
            member_rows: list[sqlite3.Row] = []
            exclusion_rows: list[sqlite3.Row] = []
            if ids:
                ph = ",".join("?" for _ in ids)
                id_params = tuple(sorted(ids))
                member_rows += self.conn.execute(
                    f"SELECT * FROM members WHERE user_id IN ({ph})", id_params
                ).fetchall()
                exclusion_rows += self.conn.execute(
                    f"SELECT * FROM exclusions WHERE user_id IN ({ph})", id_params
                ).fetchall()
            if unames:
                ph = ",".join("?" for _ in unames)
                uname_params = tuple(sorted(unames))
                member_rows += self.conn.execute(
                    f"SELECT * FROM members WHERE username IN ({ph}) COLLATE NOCASE",
                    uname_params,
                ).fetchall()
                exclusion_rows += self.conn.execute(
                    f"SELECT * FROM exclusions WHERE username IN ({ph}) COLLATE NOCASE",
                    uname_params,
                ).fetchall()

            for row in member_rows + exclusion_rows:
                add_id(row["user_id"])
                add_uname(row["username"])
            for row in member_rows:
                if row["first_name"] and display["first_name"] is None:
                    display["first_name"] = row["first_name"]
                    display["last_name"] = row["last_name"]
                if row["user_id"] is not None and display["user_id"] is None:
                    display["user_id"] = row["user_id"]
                if row["username"] and display["username"] is None:
                    display["username"] = normalize_username(row["username"])
            for row in exclusion_rows:
                if row["username"] and display["username"] is None:
                    display["username"] = normalize_username(row["username"])
                if row["user_id"] is not None and display["user_id"] is None:
                    display["user_id"] = row["user_id"]

            id_list = sorted(ids)
            uname_list = sorted(unames)
            id_ph = ",".join("?" for _ in id_list)
            un_ph = ",".join("?" for _ in uname_list)
            deleted: dict[str, int] = {}

            # Таблицы, где человек хранится только по Telegram ID.
            for table in (
                "schedules",
                "schedule_history",
                "schedule_expiry_state",
                "schedule_reminders",
            ):
                if id_list:
                    cur = self.conn.execute(
                        f"DELETE FROM {table} WHERE user_id IN ({id_ph})", id_list
                    )
                    deleted[table] = max(cur.rowcount, 0)
                else:
                    deleted[table] = 0

            # Таблицы с user_id и username (в action_history также actor_id).
            for table in ("members", "exclusions", "poll_votes", "action_history"):
                parts: list[str] = []
                params: list[Any] = []
                if id_list:
                    parts.append(f"user_id IN ({id_ph})")
                    params.extend(id_list)
                if uname_list:
                    parts.append(f"username IN ({un_ph})")
                    params.extend(uname_list)
                if table == "action_history" and id_list:
                    parts.append(f"actor_id IN ({id_ph})")
                    params.extend(id_list)
                if parts:
                    cur = self.conn.execute(
                        f"DELETE FROM {table} WHERE " + " OR ".join(parts), params
                    )
                    deleted[table] = max(cur.rowcount, 0)
                else:
                    deleted[table] = 0

            # Зеркало старой таблицы excluded хранит только username.
            if uname_list:
                cur = self.conn.execute(
                    f"DELETE FROM excluded WHERE username IN ({un_ph}) COLLATE NOCASE",
                    uname_list,
                )
                deleted["excluded"] = max(cur.rowcount, 0)
            else:
                deleted["excluded"] = 0

        found = any(count > 0 for count in deleted.values())
        return {"found": found, "deleted": deleted, "display": display}

    def purge_inactive_members(
        self,
        only_keys: Optional[Iterable[tuple[Optional[int], Optional[str]]]] = None,
    ) -> dict:
        """Безвозвратно удаляет все данные неактивных участников (active=0).

        Для каждого неактивного участника вызывается purge_user, поэтому
        очищаются все таблицы, связанные с человеком. Активные участники
        не затрагиваются. Если передан ``only_keys`` (набор пар
        ``(user_id, username)``), удаляются только перечисленные неактивные
        записи — это защищает подтверждение /cleanup purge от удаления
        участников, которых не было в показанном списке.
        """
        allowed = None
        if only_keys is not None:
            allowed = {
                (
                    int(uid) if uid is not None else None,
                    normalize_username(uname) if uname else None,
                )
                for uid, uname in only_keys
            }
        rows = self.list_inactive_members()
        deleted_totals: dict[str, int] = {}
        purged: list[dict] = []
        for row in rows:
            uid = row["user_id"]
            uname = row["username"]
            if uid is None and not uname:
                continue
            key = (
                int(uid) if uid is not None else None,
                normalize_username(uname) if uname else None,
            )
            if allowed is not None and key not in allowed:
                continue
            result = self.purge_user(uid, uname)
            if not result.get("found"):
                continue
            for table, count in (result.get("deleted") or {}).items():
                deleted_totals[table] = deleted_totals.get(table, 0) + int(count or 0)
            purged.append(
                {
                    "user_id": uid,
                    "username": uname,
                    "first_name": row["first_name"],
                    "last_name": row["last_name"],
                    "deleted": result.get("deleted") or {},
                }
            )
        return {"count": len(purged), "users": purged, "deleted": deleted_totals}

    # ----- опросы и напоминания (старая логика) ----------------------------

    def reminder_enabled(self) -> bool:
        return (self.get_setting("reminder_enabled") or "1") == "1"

    def get_reminder_time(self):
        raw = self.get_setting("reminder_time")
        parsed = parse_hhmm(raw) if raw else None
        return parsed or (REMINDER_HOUR_DEFAULT, REMINDER_MINUTE_DEFAULT)

    def report_enabled(self) -> bool:
        return (self.get_setting("report_enabled") or "0") == "1"

    def get_report_time(self):
        raw = self.get_setting("report_time")
        parsed = parse_hhmm(raw) if raw else None
        return parsed or (REPORT_HOUR_DEFAULT, REPORT_MINUTE_DEFAULT)

    def schedule_remind_enabled(self) -> bool:
        return (self.get_setting("schedule_remind_enabled") or "0") == "1"

    def get_schedule_remind_time(self):
        raw = self.get_setting("schedule_remind_time")
        parsed = parse_hhmm(raw) if raw else None
        return parsed or (SCHEDULE_REMINDER_HOUR_DEFAULT, SCHEDULE_REMINDER_MINUTE_DEFAULT)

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

    def record_run(self, date_key, kind, message_id, poll_id=None, poll_options=None):
        options_json = None
        if poll_options is not None:
            options_json = json.dumps([str(option) for option in poll_options], ensure_ascii=False)
        with self.conn:
            self.conn.execute(
                """INSERT INTO daily_runs(date, kind, poll_message_id, poll_id, poll_options, reminder_sent, reminder_sent_at)
                   VALUES (?, ?, ?, ?, ?, 0, NULL)
                   ON CONFLICT(date) DO UPDATE SET
                     kind=excluded.kind,
                     poll_message_id=excluded.poll_message_id,
                     poll_id=excluded.poll_id,
                     poll_options=excluded.poll_options,
                     reminder_sent=0,
                     reminder_sent_at=NULL""",
                (date_key, kind, message_id, poll_id, options_json),
            )

    def get_run(self, date_key):
        return self.conn.execute(
            "SELECT * FROM daily_runs WHERE date=?", (date_key,)
        ).fetchone()

    def list_poll_runs(self):
        """Все реально опубликованные опросы (без пропусков) по возрастанию даты."""
        return self.conn.execute(
            "SELECT * FROM daily_runs WHERE kind <> 'skipped' "
            "AND poll_id IS NOT NULL AND poll_id <> '' ORDER BY date"
        ).fetchall()

    def get_all_poll_votes(self):
        return self.conn.execute(
            "SELECT * FROM poll_votes ORDER BY poll_id, voted_at, user_id"
        ).fetchall()

    def get_member_activity_map(self) -> dict[int, str]:
        """Последняя известная активность участника: голос, график или действие."""
        rows = self.conn.execute(
            """
            SELECT user_id, MAX(ts) AS last_ts FROM (
                SELECT user_id, voted_at AS ts FROM poll_votes WHERE user_id IS NOT NULL
                UNION ALL
                SELECT user_id, created_at AS ts FROM action_history WHERE user_id IS NOT NULL
                UNION ALL
                SELECT user_id, updated_at AS ts FROM schedules WHERE user_id IS NOT NULL
            )
            GROUP BY user_id
            """
        ).fetchall()
        return {int(row["user_id"]): row["last_ts"] for row in rows if row["last_ts"]}

    def get_schedule_day_counts(self) -> dict[int, int]:
        rows = self.conn.execute(
            "SELECT user_id, COUNT(*) AS cnt FROM schedules GROUP BY user_id"
        ).fetchall()
        return {int(row["user_id"]): int(row["cnt"]) for row in rows}

    # ----- напоминания участникам без графика -------------------------------

    def claim_schedule_reminder(
        self,
        user_id: int,
        target_date: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Атомарно занимает отправку напоминания о графике на дату.

        Повторно напоминать в тот же день не даём: статусы sent/blocked
        блокируют повтор. После временной ошибки (failed) или зависшей
        отправки старше 10 минут можно попробовать снова.
        """
        now_dt = now or now_msk()
        now_str = now_dt.isoformat(timespec="seconds")
        stale_before = (now_dt - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO schedule_reminders(user_id, target_date, status, updated_at)
                VALUES (?, ?, 'sending', ?)
                ON CONFLICT(user_id, target_date) DO UPDATE SET
                    status = 'sending',
                    updated_at = excluded.updated_at
                WHERE schedule_reminders.status = 'failed'
                   OR (schedule_reminders.status = 'sending'
                       AND schedule_reminders.updated_at < ?)
                """,
                (user_id, target_date, now_str, stale_before),
            )
            return cur.rowcount == 1

    def finish_schedule_reminder(
        self,
        user_id: int,
        target_date: str,
        status: str,
        now: Optional[datetime] = None,
    ):
        now_str = (now or now_msk()).isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                "UPDATE schedule_reminders SET status=?, updated_at=? "
                "WHERE user_id=? AND target_date=?",
                (status, now_str, user_id, target_date),
            )

    def release_schedule_reminder(self, user_id: int, target_date: str):
        with self.conn:
            self.conn.execute(
                "UPDATE schedule_reminders SET status='failed' "
                "WHERE user_id=? AND target_date=? AND status='sending'",
                (user_id, target_date),
            )

    def record_vote(self, poll_id, user_id, username, first_name, option_ids):
        with self.conn:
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
                    now_iso(),
                ),
            )

    def remove_vote(self, poll_id, user_id):
        with self.conn:
            self.conn.execute(
                "DELETE FROM poll_votes WHERE poll_id=? AND user_id=?", (poll_id, user_id)
            )

    def get_voter_ids(self, poll_id):
        rows = self.conn.execute(
            "SELECT user_id FROM poll_votes WHERE poll_id=?", (poll_id,)
        ).fetchall()
        return {row["user_id"] for row in rows}

    def get_poll_votes_with_members(self, poll_id):
        """Голоса опроса вместе с текущими данными участников (для отчёта)."""
        return self.conn.execute(
            "SELECT pv.poll_id, pv.user_id, pv.username AS vote_username, "
            "pv.first_name AS vote_first_name, pv.option_ids, pv.voted_at, "
            "m.user_id AS member_user_id, m.username AS username, m.first_name AS first_name, "
            "m.last_name AS last_name, m.active AS member_active "
            "FROM poll_votes pv LEFT JOIN members m ON m.user_id = pv.user_id "
            "WHERE pv.poll_id = ? ORDER BY pv.voted_at, pv.user_id",
            (poll_id,),
        ).fetchall()

    def claim_reminder(self, date_key) -> bool:
        """Атомарно помечает сегодняшнее напоминание отправленным."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE daily_runs
                   SET reminder_sent=1, reminder_sent_at=?
                   WHERE date=? AND reminder_sent=0""",
                (now_iso(), date_key),
            )
            return cur.rowcount == 1

    def release_reminder(self, date_key):
        with self.conn:
            self.conn.execute(
                "UPDATE daily_runs SET reminder_sent=0, reminder_sent_at=NULL WHERE date=?",
                (date_key,),
            )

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

    # ----- личные графики --------------------------------------------------

    def get_schedule(self, user_id: int):
        return self.conn.execute(
            "SELECT * FROM schedules WHERE user_id=? ORDER BY schedule_date", (user_id,)
        ).fetchall()

    def get_schedule_summary(self, user_id: int, now: Optional[datetime] = None) -> Optional[dict]:
        rows = self.get_schedule(user_id)
        if not rows:
            return None
        today = (now or now_msk()).date()
        first_date = date.fromisoformat(rows[0]["schedule_date"])
        last_date = date.fromisoformat(rows[-1]["schedule_date"])
        return {
            "rows": rows,
            "count": len(rows),
            "first_date": first_date.isoformat(),
            "last_date": last_date.isoformat(),
            "expires_at": rows[-1]["expires_at"],
            "expired": last_date < today,
            "span_days": (last_date - first_date).days + 1,
            "last_until_time": rows[-1]["until_time"],
            "last_reason": rows[-1]["reason"],
        }

    def replace_schedule(
        self,
        user_id: int,
        entries: Iterable[Any],
        now: Optional[datetime] = None,
    ) -> dict:
        """Полностью заменяет текущий график пользователя, сохраняя старую версию в истории."""
        norm = normalize_schedule_entries(entries)
        if not norm:
            raise ValueError("График пуст.")
        now_dt = now or now_msk()
        now_str = now_dt.isoformat(timespec="seconds")
        new_sig = [(d.isoformat(), t, r) for d, t, r in norm]
        last_expires = expiry_for_date(norm[-1][0])

        with self.conn:
            member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            if member is None:
                self.conn.execute(
                    "INSERT INTO members(user_id, active, created_at, updated_at) VALUES (?, 0, ?, ?)",
                    (user_id, now_str, now_str),
                )
                member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()

            old = self.conn.execute(
                "SELECT * FROM schedules WHERE user_id=? ORDER BY schedule_date", (user_id,)
            ).fetchall()
            old_sig = [(r["schedule_date"], r["until_time"], r["reason"] or None) for r in old]
            if old_sig == new_sig:
                return {
                    "status": "unchanged",
                    "count": len(norm),
                    "old_count": len(old),
                    "first_date": new_sig[0][0],
                    "last_date": new_sig[-1][0],
                    "expires_at": last_expires,
                }

            had_old = bool(old)
            batch_id = uuid.uuid4().hex[:12]
            for row in old:
                self.conn.execute(
                    "INSERT INTO schedule_history(user_id, schedule_date, until_time, reason, expires_at, "
                    "change_type, batch_id, created_at, archived_at) VALUES (?, ?, ?, ?, ?, 'replaced', ?, ?, ?)",
                    (
                        user_id,
                        row["schedule_date"],
                        row["until_time"],
                        row["reason"],
                        row["expires_at"],
                        batch_id,
                        row["created_at"],
                        now_str,
                    ),
                )
            self.conn.execute("DELETE FROM schedules WHERE user_id=?", (user_id,))

            change_type = "updated" if had_old else "added"
            for d, t, r in norm:
                exp = expiry_for_date(d)
                self.conn.execute(
                    "INSERT INTO schedules(user_id, schedule_date, until_time, reason, expires_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, d.isoformat(), t, r, exp, now_str, now_str),
                )
                self.conn.execute(
                    "INSERT INTO schedule_history(user_id, schedule_date, until_time, reason, expires_at, "
                    "change_type, batch_id, created_at, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (user_id, d.isoformat(), t, r, exp, change_type, batch_id, now_str),
                )

            action = "schedule_update" if had_old else "schedule_add"
            details = schedule_details_text(
                norm, "Заменён график" if had_old else "Добавлен график"
            )
            if had_old:
                details = f"Было дней: {len(old)}. {details}"
            self._log_action_no_commit(
                user_id=user_id,
                username=member["username"],
                first_name=member["first_name"],
                action=action,
                details=details[:500],
                created_at=now_str,
            )
            return {
                "status": "updated" if had_old else "added",
                "count": len(norm),
                "old_count": len(old),
                "first_date": new_sig[0][0],
                "last_date": new_sig[-1][0],
                "expires_at": last_expires,
                "batch_id": batch_id,
            }

    def extend_schedule(self, user_id: int, days: int, now: Optional[datetime] = None) -> dict:
        """Добавляет дни после последнего дня графика с временем и причиной последнего дня."""
        if not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= MAX_DURATION_DAYS):
            raise ValueError(f"Количество дней должно быть от 1 до {MAX_DURATION_DAYS}.")
        now_dt = now or now_msk()
        today = now_dt.date()
        now_str = now_dt.isoformat(timespec="seconds")

        with self.conn:
            rows = self.conn.execute(
                "SELECT * FROM schedules WHERE user_id=? ORDER BY schedule_date", (user_id,)
            ).fetchall()
            if not rows:
                return {"status": "no_schedule"}
            latest = rows[-1]
            last_date = date.fromisoformat(latest["schedule_date"])
            if last_date < today:
                return {"status": "expired", "last_date": latest["schedule_date"]}
            start = last_date + timedelta(days=1)
            end = start + timedelta(days=days - 1)
            if end > today + timedelta(days=MAX_AHEAD_DAYS):
                raise ValueError(
                    f"Нельзя продлить график дальше чем на {MAX_AHEAD_DAYS} дней вперёд от сегодняшней даты. "
                    "Уменьши количество дней."
                )
            member = self.conn.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()
            batch_id = uuid.uuid4().hex[:12]
            until_time = latest["until_time"]
            reason = latest["reason"]
            last_exp = None
            for i in range(days):
                d = start + timedelta(days=i)
                exp = expiry_for_date(d)
                last_exp = exp
                self.conn.execute(
                    "INSERT INTO schedules(user_id, schedule_date, until_time, reason, expires_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, d.isoformat(), until_time, reason, exp, now_str, now_str),
                )
                self.conn.execute(
                    "INSERT INTO schedule_history(user_id, schedule_date, until_time, reason, expires_at, "
                    "change_type, batch_id, created_at, archived_at) VALUES (?, ?, ?, ?, ?, 'extended', ?, ?, NULL)",
                    (user_id, d.isoformat(), until_time, reason, exp, batch_id, now_str),
                )
            details = (
                f"Продлён на {plural_days(days)}: {format_date_ru(start)}–{format_date_ru(end)}, "
                f"время: до {until_time}"
            )
            if reason:
                details += f", причина: {reason}"
            self._log_action_no_commit(
                user_id=user_id,
                username=member["username"] if member else None,
                first_name=member["first_name"] if member else None,
                action="schedule_extend",
                details=details[:500],
                created_at=now_str,
            )
            return {
                "status": "extended",
                "days": days,
                "added": days,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "until_time": until_time,
                "reason": reason,
                "expires_at": last_exp,
                "previous_last_date": latest["schedule_date"],
                "batch_id": batch_id,
            }

    def get_schedule_rows_for_date(self, date_str: str):
        return self.conn.execute(
            "SELECT s.id, s.user_id, s.schedule_date, s.until_time, s.reason, s.expires_at, "
            "s.created_at, s.updated_at, m.username, m.first_name, m.last_name, "
            "m.discord_nickname, m.active AS member_active "
            "FROM schedules s JOIN members m ON m.user_id = s.user_id "
            "WHERE s.schedule_date=? ORDER BY s.until_time, "
            "COALESCE(NULLIF(TRIM(m.first_name), ''), NULLIF(TRIM(m.last_name), ''), m.username, '')",
            (date_str,),
        ).fetchall()

    def count_schedules_for_date(self, date_str: str) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM schedules WHERE schedule_date=?", (date_str,)
            ).fetchone()[0]
        )

    def get_schedule_history(self, user_id: Optional[int] = None, limit: int = 50):
        if user_id is None:
            return self.conn.execute(
                "SELECT * FROM schedule_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM schedule_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()

    def get_expired_schedule_candidates(self, today: Optional[date] = None) -> list[dict]:
        """Пользователи, у которых последний день графика уже прошёл (по МСК)."""
        today = today or today_msk()
        rows = self.conn.execute(
            "SELECT s.user_id, MAX(s.schedule_date) AS last_date, MAX(s.expires_at) AS max_expires_at, "
            "m.username, m.first_name, m.last_name "
            "FROM schedules s LEFT JOIN members m ON m.user_id = s.user_id "
            "GROUP BY s.user_id HAVING MAX(s.schedule_date) < ? ORDER BY s.user_id",
            (today.isoformat(),),
        ).fetchall()
        result = []
        for row in rows:
            last_date = date.fromisoformat(row["last_date"])
            result.append(
                {
                    "user_id": row["user_id"],
                    "last_date": row["last_date"],
                    "expires_at": expiry_for_date(last_date),
                    "username": row["username"],
                    "first_name": row["first_name"],
                }
            )
        return result

    def claim_expiry_notification(
        self,
        user_id: int,
        expires_at: str,
        last_schedule_date: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Атомарно занимает уведомление об окончании. Одно уведомление на каждый срок.

        Повторный захват возможен для нового срока, после временной ошибки (failed)
        или для «зависшей» отправки старше 10 минут (например, процесс упал во время отправки).
        """
        now_dt = now or now_msk()
        now_str = now_dt.isoformat(timespec="seconds")
        stale_before = (now_dt - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO schedule_expiry_state(user_id, last_expires_at, notified_at, status, last_schedule_date)
                VALUES (?, ?, ?, 'sending', ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    last_expires_at = excluded.last_expires_at,
                    notified_at = excluded.notified_at,
                    status = 'sending',
                    last_schedule_date = excluded.last_schedule_date
                WHERE schedule_expiry_state.last_expires_at != excluded.last_expires_at
                   OR schedule_expiry_state.status = 'failed'
                   OR (schedule_expiry_state.status = 'sending' AND schedule_expiry_state.notified_at < ?)
                """,
                (user_id, expires_at, now_str, last_schedule_date, stale_before),
            )
            return cur.rowcount == 1

    def finish_expiry_notification(
        self,
        user_id: int,
        expires_at: str,
        status: str,
        now: Optional[datetime] = None,
    ):
        now_str = (now or now_msk()).isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                "UPDATE schedule_expiry_state SET status=?, notified_at=? "
                "WHERE user_id=? AND last_expires_at=?",
                (status, now_str, user_id, expires_at),
            )

    def release_expiry_claim(self, user_id: int, expires_at: str):
        with self.conn:
            self.conn.execute(
                "UPDATE schedule_expiry_state SET status='failed' "
                "WHERE user_id=? AND last_expires_at=? AND status='sending'",
                (user_id, expires_at),
            )

    # ----- история действий ------------------------------------------------

    def _log_action_no_commit(
        self,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        action: str = "",
        details: Optional[str] = None,
        actor_id: Optional[int] = None,
        actor_name: Optional[str] = None,
        created_at: Optional[str] = None,
    ):
        self.conn.execute(
            "INSERT INTO action_history(user_id, username, first_name, action, details, actor_id, actor_name, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id,
                normalize_username(username) if username else None,
                first_name or None,
                action,
                details,
                actor_id,
                actor_name,
                created_at or now_iso(),
            ),
        )

    def log_action(
        self,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        first_name: Optional[str] = None,
        action: str = "",
        details: Optional[str] = None,
        actor: Any = None,
        actor_id: Optional[int] = None,
        actor_name: Optional[str] = None,
        created_at: Optional[str] = None,
    ):
        if actor is not None and actor_id is None:
            actor_id, actor_name = actor_fields(actor)
        with self.conn:
            self._log_action_no_commit(
                user_id=user_id,
                username=username,
                first_name=first_name,
                action=action,
                details=details,
                actor_id=actor_id,
                actor_name=actor_name,
                created_at=created_at,
            )

    def get_action_history(
        self,
        limit: int = 15,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
    ):
        limit = max(1, min(int(limit), 100))
        uname = normalize_username(username) if username else None
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None and uname:
            clauses.append("(user_id = ? OR username = ? COLLATE NOCASE)")
            params.extend([user_id, uname])
        elif user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        elif uname:
            clauses.append("username = ? COLLATE NOCASE")
            params.append(uname)
        sql = "SELECT * FROM action_history"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return self.conn.execute(sql, params).fetchall()

    def close(self):
        try:
            if not self._is_memory:
                try:
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
            self.conn.close()
        except Exception:
            log.exception("Ошибка закрытия SQLite")


# ---------------------------------------------------------------------------
# Резервные копии базы данных
# ---------------------------------------------------------------------------

def resolve_backup_dir(db_path: Optional[str] = None) -> Optional[str]:
    """Папка для резервных копий: BACKUP_DIR или <папка базы>/backups."""
    raw = os.getenv("BACKUP_DIR", "").strip()
    if raw:
        return str(Path(raw).expanduser())
    path = db_path if db_path is not None else DB_PATH
    if not path or path == ":memory:":
        return None
    return str(Path(path).expanduser().resolve().parent / "backups")


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} Б"


def list_db_backups(db_obj: Optional[Database] = None) -> list[Path]:
    db_obj = db_obj or db
    backup_dir = resolve_backup_dir(db_obj.path)
    if not backup_dir:
        return []
    folder = Path(backup_dir)
    if not folder.exists():
        return []
    stem = Path(db_obj.path).stem
    pattern = re.compile(
        r"^" + re.escape(stem) + r"-\d{8}-\d{6}-[a-z0-9_-]+(?:-\d+)?\.sqlite3$"
    )
    files = [p for p in folder.iterdir() if p.is_file() and pattern.fullmatch(p.name)]
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return files


def create_db_backup(
    db_obj: Optional[Database] = None,
    reason: str = "manual",
    *,
    keep: Optional[int] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Создаёт согласованную резервную копию SQLite и удаляет старые копии."""
    db_obj = db_obj or db
    if getattr(db_obj, "_is_memory", False) or db_obj.path == ":memory:":
        raise RuntimeError("База в памяти не поддерживает резервное копирование")
    backup_dir = resolve_backup_dir(db_obj.path)
    if not backup_dir:
        raise RuntimeError("Не удалось определить папку для резервных копий")
    folder = Path(backup_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or now_msk()).strftime("%Y%m%d-%H%M%S")
    safe_reason = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(reason or "manual")).strip("-").lower()
    safe_reason = safe_reason or "manual"
    stem = Path(db_obj.path).stem
    filename = f"{stem}-{stamp}-{safe_reason}.sqlite3"
    target = folder / filename
    counter = 1
    while target.exists():
        counter += 1
        target = folder / f"{stem}-{stamp}-{safe_reason}-{counter}.sqlite3"
    temp = target.with_name(target.name + ".part")
    if temp.exists():
        temp.unlink()
    try:
        dest = sqlite3.connect(str(temp))
        try:
            db_obj.conn.backup(dest)
        finally:
            dest.close()
        check = sqlite3.connect(str(temp))
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if integrity != "ok":
            raise sqlite3.DatabaseError(f"integrity_check: {integrity}")
        os.replace(temp, target)
    except Exception:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise

    keep_n = max(1, int(keep if keep is not None else BACKUP_KEEP))
    removed = 0
    backups = list_db_backups(db_obj)
    for old in backups[keep_n:]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            log.warning("Не удалось удалить старую резервную копию: %s", old)
    kept = len(list_db_backups(db_obj))
    log.info(
        "Резервная копия SQLite создана: %s (%d байт), удалено старых: %d",
        target,
        target.stat().st_size,
        removed,
    )
    return {
        "path": str(target),
        "filename": target.name,
        "dir": str(folder),
        "size": target.stat().st_size,
        "removed": removed,
        "kept": kept,
    }


# ---------------------------------------------------------------------------
# Представление графиков, отчётов и истории
# ---------------------------------------------------------------------------

def normalize_schedule_entries(entries: Iterable[Any]) -> list[tuple[date, str, Optional[str]]]:
    norm: dict[date, tuple[str, Optional[str]]] = {}
    for entry in entries:
        if isinstance(entry, ParsedScheduleEntry):
            d, t, r = entry.schedule_date, entry.until_time, entry.reason
        elif isinstance(entry, dict):
            d = entry.get("date") or entry.get("schedule_date")
            t = entry.get("until_time")
            r = entry.get("reason")
        else:
            d, t, r = entry
        if isinstance(d, str):
            d = date.fromisoformat(d)
        if not isinstance(d, date):
            raise ValueError("Некорректная дата в графике.")
        parsed = parse_hhmm(t or "")
        if not parsed:
            raise ValueError(f"Некорректное время в графике: {t!r}. Ожидается формат ЧЧ:ММ.")
        t = f"{parsed[0]:02d}:{parsed[1]:02d}"
        r = (r or "").strip() or None
        if r and len(r) > MAX_REASON_LEN:
            r = r[:MAX_REASON_LEN]
        norm[d] = (t, r)
    return [(d, norm[d][0], norm[d][1]) for d in sorted(norm)]


def schedule_details_text(norm: list[tuple[date, str, Optional[str]]], prefix: str) -> str:
    first, last = norm[0][0], norm[-1][0]
    times = sorted({t for _, t, _ in norm})
    reasons: list[str] = []
    for _, _, r in norm:
        if r and r not in reasons:
            reasons.append(r)
    details = (
        f"{prefix}: дней {len(norm)}, период {format_date_ru(first)}–{format_date_ru(last)}, "
        f"время: " + ", ".join(f"до {t}" for t in times)
    )
    if reasons:
        details += "; причины: " + "; ".join(reasons)
    return details


def _display_entries(entries: Iterable[Any]) -> list[dict]:
    return [
        {"date": d, "until_time": t, "reason": r}
        for d, t, r in normalize_schedule_entries(entries)
    ]


def group_schedule_entries(entries: Iterable[Any]) -> list[dict]:
    groups: list[dict] = []
    for e in _display_entries(entries):
        key_time = e["until_time"]
        key_reason = e["reason"] or ""
        if (
            groups
            and groups[-1]["until_time"] == key_time
            and (groups[-1]["reason"] or "") == key_reason
            and groups[-1]["end"] + timedelta(days=1) == e["date"]
        ):
            groups[-1]["end"] = e["date"]
            groups[-1]["days"] += 1
        else:
            groups.append(
                {
                    "start": e["date"],
                    "end": e["date"],
                    "until_time": key_time,
                    "reason": e["reason"],
                    "days": 1,
                }
            )
    return groups


def render_entries_block(entries: Iterable[Any], max_chars: int = 3200) -> tuple[str, int]:
    """Возвращает HTML-блок с датами и временем и число дней, не поместившихся в лимит."""
    items = _display_entries(entries)
    blocks: list[tuple[list[str], int]] = []
    if len(items) <= 10:
        for e in items:
            block = [f"<b>{format_date_ru(e['date'])}</b> — до {e['until_time']}"]
            if e["reason"]:
                block.append(f"Причина: {html.escape(e['reason'])}")
            blocks.append((block, 1))
    else:
        for g in group_schedule_entries(items):
            if g["start"] == g["end"]:
                title = f"<b>{format_date_ru(g['start'])}</b>"
            else:
                title = (
                    f"<b>{format_date_ru(g['start'])} – {format_date_ru(g['end'])}</b> "
                    f"({plural_days(g['days'])})"
                )
            block = [f"{title} — до {g['until_time']}"]
            if g["reason"]:
                block.append(f"Причина: {html.escape(g['reason'])}")
            blocks.append((block, g["days"]))

    out: list[str] = []
    used = 0
    omitted = 0
    for block, days in blocks:
        block_text = "\n".join(block)
        add_len = len(block_text) + (2 if out else 0)
        if out and used + add_len > max_chars:
            omitted += days
            continue
        out.append(block_text)
        used += add_len
    return "\n\n".join(out), omitted


def format_confirmation_text(entries: Iterable[Any], today: date, has_existing: bool = False) -> str:
    block, omitted = render_entries_block(entries, max_chars=2900)
    lines = ["<b>Проверь свой график</b>", "", block]
    if omitted:
        lines += ["", f"… и ещё {plural_days(omitted)} (при сохранении учтутся все дни)."]
    if has_existing:
        lines += ["", "После подтверждения новый график заменит текущий."]
    lines += ["", "Проверь, правильно ли бот распознал информацию."]
    return "\n".join(lines)


def format_schedule_info_text(member: Any, rows: Iterable[Any], today: date) -> str:
    rows = list(rows)
    uid = _row_get(member, "user_id")
    name = format_member_name(
        _row_get(member, "first_name"),
        _row_get(member, "last_name"),
        _row_get(member, "username"),
        uid,
    )
    lines = ["<b>Личный кабинет графика</b>", "", f"<b>Участник:</b> {html.escape(name)}"]
    if uid is not None:
        lines.append(f"<b>Telegram ID:</b> <code>{uid}</code>")
    discord = _row_get(member, "discord_nickname")
    lines.append(f"<b>Discord:</b> {html.escape(discord) if discord else 'не указан'}")
    if not rows:
        lines += [
            "",
            "У тебя пока нет сохранённого графика.",
            "Нажми «Отправить график», чтобы добавить его.",
        ]
        return "\n".join(lines)

    entries = [
        {"date": r["schedule_date"], "until_time": r["until_time"], "reason": r["reason"]}
        for r in rows
    ]
    last_date = date.fromisoformat(rows[-1]["schedule_date"])
    expired = last_date < today
    lines += [
        "",
        f"<b>Статус:</b> {'срок истёк' if expired else 'действует'}",
        f"<b>Дата окончания:</b> {format_date_ru(last_date)} (23:59 МСК)",
        "",
        "<b>Текущий график:</b>",
    ]
    block, omitted = render_entries_block(entries, max_chars=2500)
    lines.append(block)
    if omitted:
        lines.append(f"… и ещё {plural_days(omitted)} (всего дней: {len(entries)}).")
    if expired:
        lines += ["", "График истёк. Нажми «Отправить новый график», чтобы снова его указать."]
    lines += ["", "Часовой пояс: Europe/Moscow (МСК)."]
    return "\n".join(lines)


def format_exclusion_label(row: Any) -> str:
    uid = _row_get(row, "user_id")
    uname = _row_get(row, "username") or _row_get(row, "member_username")
    first = _row_get(row, "first_name")
    last = _row_get(row, "last_name")
    parts: list[str] = []
    full_name = " ".join(p for p in [(first or "").strip(), (last or "").strip()] if p).strip()
    if full_name:
        parts.append(full_name)
    if uname:
        parts.append("@" + normalize_username(uname))
    if uid is not None:
        parts.append(f"ID {uid}")
    return html.escape(" — ".join(parts) if parts else "неизвестно")


def _poll_options_for_run(db_obj: Database, run: Any) -> list[str]:
    """Варианты ответа опроса: снимок из daily_runs, для старых опросов — текущий шаблон."""
    raw = _row_get(run, "poll_options")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [str(option) for option in parsed]
        except (TypeError, ValueError):
            pass
    try:
        template = db_obj.get_template()
    except (sqlite3.Error, TypeError, ValueError):
        return []
    options = template.get("options") if isinstance(template, dict) else None
    if not isinstance(options, list):
        return []
    return [str(option) for option in options]


def _vote_option_index(raw: Any) -> Optional[int]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, list) and parsed:
        first = parsed[0]
        if isinstance(first, int) and not isinstance(first, bool):
            return first
    return None


def _non_voter_members(db_obj: Database, voted_ids: set) -> list[Any]:
    """Активные участники с Telegram ID, не исключённые и не голосовавшие в опросе."""
    non_voters: list[Any] = []
    for member in db_obj.list_members():
        uid = member["user_id"]
        if uid is None:
            continue
        if db_obj.is_excluded(uid, member["username"]):
            continue
        if uid in voted_ids:
            continue
        non_voters.append(member)
    non_voters.sort(
        key=lambda m: (
            (m["first_name"] or m["last_name"] or m["username"] or "").lower(),
            m["user_id"] or 0,
        )
    )
    return non_voters


REPORT_DIVIDER = "━━━━━━━━━━━━━━━━━━━━"


def _vote_option_label(raw: Any, options: list[str]) -> tuple[Optional[int], str]:
    """Возвращает (индекс варианта, подпись) для сохранённого ответа опроса."""
    index = _vote_option_index(raw)
    if index is None:
        return None, "Вариант не указан"
    if 0 <= index < len(options):
        return index, options[index]
    return index, f"Вариант {index + 1}"


ABSENCE_OPTION_MARKERS = (
    "выходн",
    "не смогу",
    "не буду",
    "не приду",
    "меня не будет",
    "отсутств",
)


def is_absence_vote_option(option_text: Any) -> bool:
    """Вариант опроса означает, что участника не будет на сборе."""
    text = str(option_text or "").strip().lower().replace("ё", "е")
    return any(marker in text for marker in ABSENCE_OPTION_MARKERS)


def _poll_absence_voter_ids(db_obj: Database, target_date: date) -> set[int]:
    """Кто проголосовал в опросе на дату за отсутствие (выходной/не сможет быть)."""
    run_date = (target_date - timedelta(days=1)).isoformat()
    run = db_obj.get_run(run_date)
    kind = _row_get(run, "kind")
    poll_id = _row_get(run, "poll_id")
    if run is None or kind == "skipped" or not poll_id:
        return set()
    options = _poll_options_for_run(db_obj, run)
    absent_ids: set[int] = set()
    for row in db_obj.get_poll_votes_with_members(poll_id):
        _, label = _vote_option_label(row["option_ids"], options)
        if is_absence_vote_option(label):
            try:
                absent_ids.add(int(row["user_id"]))
            except (TypeError, ValueError):
                continue
    return absent_ids


def _scheduled_report_rows(db_obj: Database, target_date: date) -> list[Any]:
    """Активные неисключённые участники с графиком на дату, как в отчёте.

    Если участник в опросе на эту дату выбрал «Беру выходной» / «Не смогу быть»
    (или аналогичный вариант отсутствия), его график в отчёте не показывается.
    """
    absent_ids = _poll_absence_voter_ids(db_obj, target_date)
    rows = db_obj.get_schedule_rows_for_date(target_date.isoformat())
    items = []
    for row in rows:
        if not row["member_active"]:
            continue
        if db_obj.is_excluded(row["user_id"], row["username"]):
            continue
        if row["user_id"] in absent_ids:
            continue
        items.append(row)
    items.sort(
        key=lambda r: (
            r["until_time"],
            (r["first_name"] or r["last_name"] or r["username"] or "").lower(),
            r["user_id"],
        )
    )
    return items


def _no_schedule_members(db_obj: Database, target_date: date) -> list[Any]:
    """Активные неисключённые участники с Telegram ID без графика на дату.

    Проголосовавших за отсутствие не показываем и не просим у них график:
    они уже сообщили, что их не будет.
    """
    absent_ids = _poll_absence_voter_ids(db_obj, target_date)
    rows = db_obj.get_schedule_rows_for_date(target_date.isoformat())
    scheduled_ids = {row["user_id"] for row in rows if row["user_id"] is not None}
    members: list[Any] = []
    for member in db_obj.list_members():
        uid = member["user_id"]
        if uid is None:
            continue
        if db_obj.is_excluded(uid, member["username"]):
            continue
        if uid in scheduled_ids:
            continue
        if uid in absent_ids:
            continue
        members.append(member)
    members.sort(
        key=lambda m: (
            (m["first_name"] or m["last_name"] or m["username"] or "").lower(),
            m["user_id"] or 0,
        )
    )
    return members


def _append_no_schedule_block(
    lines: list[str], no_schedule: list[Any], target_date: date
) -> list[str]:
    lines.append("")
    lines.append(REPORT_DIVIDER)
    if not no_schedule:
        lines.append(
            "✅ <b>Без графика:</b> нет — у всех активных участников есть график "
            f"на {format_date_ru(target_date)}."
        )
        return lines
    lines.append(f"📭 <b>Без графика</b> на {format_date_ru(target_date)} — {len(no_schedule)}:")
    for member in no_schedule:
        name = format_report_member_name(
            member["first_name"],
            member["last_name"],
            member["username"],
            member["user_id"],
        )
        lines.append(f"— {html.escape(name)}")
    return lines


def _append_non_voters_block(lines: list[str], non_voters: list[Any]) -> list[str]:
    lines.append("")
    lines.append(REPORT_DIVIDER)
    if not non_voters:
        lines.append("✅ <b>Не проголосовали:</b> нет — все активные участники уже проголосовали.")
        return lines
    lines.append(f"🙋 <b>Не проголосовали</b> — {len(non_voters)}:")
    for member in non_voters:
        name = format_report_member_name(
            member["first_name"],
            member["last_name"],
            member["username"],
            member["user_id"],
        )
        lines.append(f"— {html.escape(name)}")
    return lines


def _build_poll_report_lines(db_obj: Database, target_date: date) -> list[str]:
    """Блок отчёта с результатами опроса, который был опубликован накануне на target_date.

    Правило фильтра то же, что и для графиков: показываются только активные
    участники, не находящиеся в исключениях. После результатов отдельным
    блоком перечисляются активные участники с Telegram ID, которые не голосовали.
    """
    date_label = format_date_ru(target_date)
    header = f"<b>Опрос на {date_label}</b>"
    run_date = (target_date - timedelta(days=1)).isoformat()
    run = db_obj.get_run(run_date)
    kind = _row_get(run, "kind")
    poll_id = _row_get(run, "poll_id")
    if run is None or kind == "skipped" or not poll_id:
        return [
            "",
            REPORT_DIVIDER,
            f"📈 {header} — опрос на эту дату не найден.",
        ]

    options = _poll_options_for_run(db_obj, run)
    vote_rows = db_obj.get_poll_votes_with_members(poll_id)
    total = len(vote_rows)
    voted_ids = {row["user_id"] for row in vote_rows}
    non_voters = _non_voter_members(db_obj, voted_ids)
    eligible_count = 0
    groups: dict[Any, dict[str, Any]] = {}
    for row in vote_rows:
        uid = row["user_id"]
        member_exists = row["member_user_id"] is not None
        if member_exists and not row["member_active"]:
            continue
        member_username = row["username"]
        vote_username = row["vote_username"]
        if db_obj.is_excluded(uid, member_username):
            continue
        if (
            vote_username
            and normalize_username(vote_username) != normalize_username(member_username)
            and db_obj.is_excluded(uid, vote_username)
        ):
            continue
        first_name = (row["first_name"] if member_exists else None) or row["vote_first_name"]
        last_name = row["last_name"] if member_exists else None
        username = member_username or vote_username
        name = format_report_member_name(first_name, last_name, username, uid)
        option_index = _vote_option_index(row["option_ids"])
        if option_index is None:
            key: Any = ("none",)
            sort_key = (2, 0)
            label = "Вариант не указан"
        elif 0 <= option_index < len(options):
            key = ("idx", option_index)
            sort_key = (0, option_index)
            label = options[option_index]
        else:
            key = ("unknown", option_index)
            sort_key = (1, option_index)
            label = f"Вариант {option_index + 1}"
        group = groups.setdefault(key, {"sort": sort_key, "label": label, "voters": []})
        group["voters"].append((name.lower(), uid, name))
        eligible_count += 1

    if total == 0:
        lines = [
            "",
            REPORT_DIVIDER,
            f"📈 {header} — голосов пока нет.",
        ]
        return _append_non_voters_block(lines, non_voters)
    if eligible_count == 0:
        lines = [
            "",
            REPORT_DIVIDER,
            f"📈 {header} — проголосовали: 0 из {total} "
            "(все проголосовавшие исключены или неактивны).",
        ]
        return _append_non_voters_block(lines, non_voters)
    if eligible_count == total:
        lines = [
            "",
            REPORT_DIVIDER,
            f"📈 {header} — проголосовали: {total}:",
        ]
    else:
        lines = [
            "",
            REPORT_DIVIDER,
            f"📈 {header} — проголосовали: {eligible_count} из {total}",
            "<i>(исключённые и неактивные не показаны)</i>",
        ]
    lines.append("")
    ordered_groups = sorted(groups.values(), key=lambda g: g["sort"])
    for group_index, group in enumerate(ordered_groups):
        if group_index:
            lines.append("")
        voters = sorted(group["voters"], key=lambda v: (v[0], v[1]))
        lines.append(f"<b>🔹 {html.escape(group['label'])}</b> — {len(voters)}")
        for _, _, name in voters:
            lines.append(f"   — {html.escape(name)}")
    return _append_non_voters_block(lines, non_voters)


def _pack_report_chunks(title: str, lines: list[str], footer: str, limit: int = 3900) -> list[str]:
    """Упаковывает строки отчёта в сообщения Telegram, повторяя заголовок на продолжениях."""
    cont_title = title.replace(
        "<b>График участников</b>", "<b>График участников (продолжение)</b>", 1
    )
    chunks: list[str] = []
    cur_title = title
    cur_lines: list[str] = []
    for line in lines:
        candidate = cur_lines + [line]
        size = len(cur_title) + 2 + len("\n".join(candidate)) + 2 + len(footer)
        if cur_lines and size > limit:
            chunks.append(cur_title + "\n\n" + "\n".join(cur_lines))
            cur_title = cont_title
            cur_lines = [line]
        else:
            cur_lines.append(line)
    chunks.append(cur_title + "\n\n" + "\n".join(cur_lines) + "\n\n" + footer)
    return chunks


def build_schedule_report(db_obj: Database, target_date: date) -> list[str]:
    """Отчёт для второй группы: графики на дату и результаты опроса на эту дату.

    В блок графиков попадают только активные, не исключённые участники,
    у которых есть график на выбранную дату. Если участник в опросе на эту дату
    выбрал вариант отсутствия («Беру выходной», «Не смогу быть» и т.п.), его график
    скрывается, а сам он не попадает в «Без графика». В блок опроса — активные,
    не исключённые участники, проголосовавшие в опросе, опубликованном накануне
    (опрос всегда публикуется на следующую дату).
    """
    items = _scheduled_report_rows(db_obj, target_date)
    no_schedule = _no_schedule_members(db_obj, target_date)
    title = (
        "📊 <b>График участников</b>\n"
        f"🗓 <b>На {format_date_ru(target_date)} (МСК)</b>"
    )
    footer = "🕒 Часовой пояс: Europe/Moscow (МСК)."
    lines: list[str] = [
        REPORT_DIVIDER,
        f"👥 <b>Участники</b> — {len(items)}",
        REPORT_DIVIDER,
    ]
    if not items:
        lines.append("Нет участников с графиком на эту дату.")
    else:
        for row in items:
            name = format_member_name(
                row["first_name"],
                row["last_name"],
                row["username"],
                row["user_id"],
                with_username=True,
            )
            line = f"• {html.escape(name)}"
            discord = (row["discord_nickname"] or "").strip()
            if discord:
                line += f" (Discord: {html.escape(discord)})"
            until = html.escape(row["until_time"])
            if row["reason"]:
                line += f" — до {until} (причина: {html.escape(row['reason'])})"
            else:
                line += f" — будет сидеть полный график до {until} (т.к. не написал причину)"
            lines.append(line)
    lines = _append_no_schedule_block(lines, no_schedule, target_date)
    lines.extend(_build_poll_report_lines(db_obj, target_date))
    return _pack_report_chunks(title, lines, footer)


# ---------------------------------------------------------------------------
# Статистика и CSV-выгрузки
# ---------------------------------------------------------------------------

STATS_USAGE = (
    "Использование:\n"
    "/stats — статистика по всем опросам\n"
    "/stats 10 — статистика по последним 10 опросам (от 1 до 1000)"
)


def parse_stats_limit(raw: str) -> tuple[Optional[int], Optional[str]]:
    value = (raw or "").strip()
    if not value:
        return None, None
    if not value.isdigit():
        return None, STATS_USAGE
    limit = int(value)
    if not 1 <= limit <= 1000:
        return None, STATS_USAGE
    return limit, None


def _vote_percent(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return part * 100.0 / total


def collect_poll_statistics(db_obj: Database, last_polls: Optional[int] = None) -> dict:
    """Собирает статистику по активным неисключённым участникам и опросам."""
    runs = list(db_obj.list_poll_runs())
    if last_polls is not None:
        runs = runs[-last_polls:]
    poll_ids = [run["poll_id"] for run in runs]
    options_by_poll = {
        run["poll_id"]: _poll_options_for_run(db_obj, run) for run in runs
    }

    votes_lookup: dict[tuple[str, int], Any] = {}
    for vote in db_obj.get_all_poll_votes():
        votes_lookup[(vote["poll_id"], int(vote["user_id"]))] = vote

    members = []
    for member in db_obj.list_members():
        uid = member["user_id"]
        if uid is None:
            continue
        if db_obj.is_excluded(uid, member["username"]):
            continue
        members.append(member)

    activity_map = db_obj.get_member_activity_map()
    schedule_counts = db_obj.get_schedule_day_counts()
    option_counts: Counter[str] = Counter()
    member_stats: list[dict] = []
    total_votes = 0

    for member in members:
        uid = int(member["user_id"])
        vote_count = 0
        misses = 0
        favorite_counts: Counter[str] = Counter()
        for poll_id in poll_ids:
            vote = votes_lookup.get((poll_id, uid))
            if vote is None:
                misses += 1
                continue
            vote_count += 1
            label = _vote_option_label(vote["option_ids"], options_by_poll.get(poll_id, []))[1]
            favorite_counts[label] += 1
            option_counts[label] += 1
        total_votes += vote_count
        favorite = None
        favorite_count = 0
        if favorite_counts:
            favorite, favorite_count = sorted(
                favorite_counts.items(), key=lambda item: (-item[1], item[0].lower())
            )[0]
        member_stats.append(
            {
                "user_id": uid,
                "first_name": member["first_name"],
                "last_name": member["last_name"],
                "username": member["username"],
                "votes": vote_count,
                "misses": misses,
                "favorite": favorite,
                "favorite_count": favorite_count,
                "schedule_days": schedule_counts.get(uid, 0),
                "last_activity": activity_map.get(uid),
            }
        )

    member_stats.sort(
        key=lambda item: (
            -item["votes"],
            (item["first_name"] or item["last_name"] or item["username"] or "").lower(),
            item["user_id"],
        )
    )
    return {
        "poll_count": len(poll_ids),
        "eligible_count": len(members),
        "total_possible": len(members) * len(poll_ids),
        "total_votes": total_votes,
        "last_polls": last_polls,
        "option_counts": sorted(
            option_counts.items(), key=lambda item: (-item[1], item[0].lower())
        ),
        "members": member_stats,
    }


def build_statistics_text(
    db_obj: Database, last_polls: Optional[int] = None
) -> list[str]:
    stats = collect_poll_statistics(db_obj, last_polls)
    poll_count = stats["poll_count"]
    total_votes = stats["total_votes"]
    total_possible = stats["total_possible"]
    period = "все опросы" if last_polls is None else f"последние {last_polls} опрос(ов)"
    lines = [
        "📊 <b>Статистика опросов</b>",
        f"Период: {period}",
        f"Активных участников (не исключено): <b>{stats['eligible_count']}</b>",
        f"Опросов учтено: <b>{poll_count}</b>",
        (
            f"Голосов: <b>{total_votes}</b> из {total_possible} "
            f"({_vote_percent(total_votes, total_possible):.0f}%)"
        ),
        "<i>Учитываются только активные неисключённые участники.</i>",
    ]
    if poll_count == 0:
        lines += ["", "Опубликованных опросов пока нет."]
    else:
        lines.append("")
        lines.append("<b>Как голосуют</b>")
        if stats["option_counts"]:
            for label, count in stats["option_counts"]:
                share = _vote_percent(count, total_votes)
                lines.append(
                    f"• {html.escape(label)} — <b>{count}</b> ({share:.0f}%)"
                )
        else:
            lines.append("• Пока нет ни одного голоса.")

    header = "\n".join(lines)
    if not stats["members"]:
        if poll_count > 0:
            header += "\n\nАктивных участников с Telegram ID для расчёта активности нет."
        return [header]

    member_lines: list[str] = []
    for item in stats["members"]:
        name = format_report_member_name(
            item["first_name"],
            item["last_name"],
            item["username"],
            item["user_id"],
        )
        rate = _vote_percent(item["votes"], poll_count)
        favorite = (
            f"«{html.escape(item['favorite'])}» ({item['favorite_count']})"
            if item["favorite"]
            else "—"
        )
        member_lines.append(
            f"• {html.escape(name)} — голосов <b>{item['votes']}/{poll_count}</b> "
            f"({rate:.0f}%), пропусков {item['misses']}; чаще: {favorite}; "
            f"дней графика: {item['schedule_days']}; "
            f"посл. активность: {html.escape(format_timestamp(item['last_activity']))}"
        )
    chunks = chunk_message_lines(
        "👥 <b>Активность участников</b>\n"
        "<i>голоса / пропуски / любимый ответ / график / последняя активность</i>",
        member_lines,
    )
    return [header] + chunks


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    # Защита от формул Excel для текстовых ячеек, введённых пользователями.
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    return text


def _make_csv_bytes(header: list[str], rows: list[list[Any]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerow([_csv_cell(value) for value in header])
    for row in rows:
        writer.writerow([_csv_cell(value) for value in row])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def _plain_member_name(
    first_name: Optional[str], last_name: Optional[str] = None
) -> str:
    return " ".join(
        part for part in [(first_name or "").strip(), (last_name or "").strip()] if part
    ).strip()


def build_votes_csv(db_obj: Database) -> bytes:
    """CSV: все голоса и пропуски по всем опубликованным опросам."""
    header = [
        "Дата опроса",
        "Дата сбора",
        "Poll ID",
        "Статус",
        "User ID",
        "Имя",
        "Username",
        "Вариант №",
        "Вариант",
        "Время голоса",
        "Активен",
        "Исключён",
    ]
    rows: list[list[Any]] = []
    runs = list(db_obj.list_poll_runs())
    members = list(db_obj.list_all_members())

    for run in runs:
        try:
            run_date = date.fromisoformat(run["date"])
        except (TypeError, ValueError):
            continue
        target_date = run_date + timedelta(days=1)
        options = _poll_options_for_run(db_obj, run)
        vote_rows = db_obj.get_poll_votes_with_members(run["poll_id"])
        voted_ids: set[int] = set()
        for vote_row in vote_rows:
            uid = int(vote_row["user_id"])
            voted_ids.add(uid)
            member_exists = vote_row["member_user_id"] is not None
            member_username = vote_row["username"]
            vote_username = vote_row["vote_username"]
            first_name = (vote_row["first_name"] if member_exists else None) or vote_row["vote_first_name"]
            last_name = vote_row["last_name"] if member_exists else None
            username = member_username or vote_username
            option_index, option_label = _vote_option_label(vote_row["option_ids"], options)
            excluded = bool(db_obj.is_excluded(uid, member_username))
            if (
                vote_username
                and normalize_username(vote_username) != normalize_username(member_username)
                and db_obj.is_excluded(uid, vote_username)
            ):
                excluded = True
            rows.append(
                [
                    format_date_ru(run_date),
                    format_date_ru(target_date),
                    run["poll_id"],
                    "Проголосовал",
                    uid,
                    _plain_member_name(first_name, last_name),
                    normalize_username(username),
                    (option_index + 1) if option_index is not None else "",
                    option_label,
                    format_timestamp(vote_row["voted_at"]),
                    "да" if (member_exists and vote_row["member_active"]) else "нет",
                    "да" if excluded else "нет",
                ]
            )

        for member in members:
            uid = member["user_id"]
            if uid is None or int(uid) in voted_ids:
                continue
            excluded = db_obj.is_excluded(uid, member["username"])
            rows.append(
                [
                    format_date_ru(run_date),
                    format_date_ru(target_date),
                    run["poll_id"],
                    "Не проголосовал",
                    uid,
                    _plain_member_name(member["first_name"], member["last_name"]),
                    normalize_username(member["username"]),
                    "",
                    "",
                    "",
                    "да" if member["active"] else "нет",
                    "да" if excluded else "нет",
                ]
            )

    return _make_csv_bytes(header, rows)


def build_report_csv(db_obj: Database, target_date: date) -> bytes:
    """CSV с данными отчёта на дату: графики, без графика, опрос, не проголосовали."""
    header = [
        "Дата отчёта",
        "Блок",
        "Имя",
        "Username",
        "User ID",
        "Время",
        "Причина",
        "Вариант",
        "Время голоса",
        "Discord",
    ]
    report_date = format_date_ru(target_date)
    rows: list[list[Any]] = []

    for row in _scheduled_report_rows(db_obj, target_date):
        rows.append(
            [
                report_date,
                "График",
                _plain_member_name(row["first_name"], row["last_name"]),
                normalize_username(row["username"]),
                row["user_id"],
                f"до {row['until_time']}",
                row["reason"] or "",
                "",
                "",
                row["discord_nickname"] or "",
            ]
        )

    for member in _no_schedule_members(db_obj, target_date):
        rows.append(
            [
                report_date,
                "Без графика",
                _plain_member_name(member["first_name"], member["last_name"]),
                normalize_username(member["username"]),
                member["user_id"],
                "",
                "",
                "",
                "",
                "",
            ]
        )

    run_date = (target_date - timedelta(days=1)).isoformat()
    run = db_obj.get_run(run_date)
    kind = _row_get(run, "kind")
    poll_id = _row_get(run, "poll_id")
    if run is None or kind == "skipped" or not poll_id:
        rows.append(
            [
                report_date,
                "Опрос",
                "",
                "",
                "",
                "",
                "",
                "опрос на эту дату не найден",
                "",
                "",
            ]
        )
    else:
        options = _poll_options_for_run(db_obj, run)
        vote_rows = db_obj.get_poll_votes_with_members(poll_id)
        voted_ids = {int(row["user_id"]) for row in vote_rows}
        for row in vote_rows:
            uid = int(row["user_id"])
            member_exists = row["member_user_id"] is not None
            if member_exists and not row["member_active"]:
                continue
            member_username = row["username"]
            vote_username = row["vote_username"]
            if db_obj.is_excluded(uid, member_username):
                continue
            if (
                vote_username
                and normalize_username(vote_username) != normalize_username(member_username)
                and db_obj.is_excluded(uid, vote_username)
            ):
                continue
            first_name = (row["first_name"] if member_exists else None) or row["vote_first_name"]
            last_name = row["last_name"] if member_exists else None
            username = member_username or vote_username
            _, option_label = _vote_option_label(row["option_ids"], options)
            rows.append(
                [
                    report_date,
                    "Опрос",
                    _plain_member_name(first_name, last_name),
                    normalize_username(username),
                    uid,
                    "",
                    "",
                    option_label,
                    format_timestamp(row["voted_at"]),
                    "",
                ]
            )
        for member in _non_voter_members(db_obj, voted_ids):
            rows.append(
                [
                    report_date,
                    "Не проголосовали",
                    _plain_member_name(member["first_name"], member["last_name"]),
                    normalize_username(member["username"]),
                    member["user_id"],
                    "",
                    "",
                    "",
                    "",
                    "",
                ]
            )

    return _make_csv_bytes(header, rows)


def format_history_text(rows: Iterable[Any], max_chars: int = 3900) -> str:
    rows = list(rows)
    if not rows:
        return "История действий пока пуста."
    lines = ["<b>История действий</b> (время МСК):"]
    total = len(rows)
    shown = 0
    for row in rows:
        ts = format_timestamp(row["created_at"])
        label = ACTION_LABELS.get(row["action"], row["action"])
        name = format_member_name(
            row["first_name"], None, row["username"], row["user_id"]
        )
        head = f"• {ts} — <b>{html.escape(label)}</b> — {html.escape(name)}"
        if row["actor_id"] is not None and row["actor_id"] != row["user_id"]:
            head += f" (администратор: {html.escape(row['actor_name'] or str(row['actor_id']))})"
        details = (row["details"] or "").strip()
        if len(details) > 220:
            details = details[:217] + "…"
        entry = head + (f"\n  {html.escape(details)}" if details else "")
        if len("\n".join(lines)) + len(entry) + 1 > max_chars:
            break
        lines.append(entry)
        shown += 1
    if shown < total:
        lines.append(f"\n… показаны {shown} из {total} событий. Уточни фильтр или количество.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------

_busy_action_keys: set[str] = set()


def _try_lock_action(key: str) -> bool:
    """Синхронная защита от двойного нажатия одной и той же inline-кнопки."""
    if key in _busy_action_keys:
        return False
    _busy_action_keys.add(key)
    return True


def _release_action_lock(key: str) -> None:
    _busy_action_keys.discard(key)


def make_keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


def menu_keyboard() -> InlineKeyboardMarkup:
    return make_keyboard(
        [
            [("Отправить график", "menu:new"), ("Текущая информация", "menu:info")],
            [("Продлить график", "menu:extend"), ("Инструкция", "menu:help")],
        ]
    )


def cancel_keyboard() -> InlineKeyboardMarkup:
    return make_keyboard([[("Отмена", "schedule:cancel")]])


def confirm_keyboard(nonce: str) -> InlineKeyboardMarkup:
    return make_keyboard(
        [
            [("Всё верно", f"confirm:save:{nonce}"), ("Исправить", f"confirm:edit:{nonce}")],
            [("Отмена", "schedule:cancel")],
        ]
    )


def after_save_keyboard() -> InlineKeyboardMarkup:
    return make_keyboard(
        [
            [("Текущая информация", "menu:info"), ("Продлить график", "menu:extend")],
            [("Отправить новый график", "menu:new")],
            [("В меню", "menu:main")],
        ]
    )


def info_keyboard(member: Any, summary: Optional[dict]) -> InlineKeyboardMarkup:
    has_nick = bool(_row_get(member, "discord_nickname"))
    rows: list[list[tuple[str, str]]] = []
    if summary is None:
        rows.append([("Отправить график", "menu:new")])
    elif summary.get("expired"):
        rows.append([("Отправить новый график", "menu:new")])
    else:
        rows.append([("Продлить график", "menu:extend"), ("Отправить новый", "menu:new")])
    rows.append(
        [("Изменить Discord-ник" if has_nick else "Указать Discord-ник", "menu:discord")]
    )
    rows.append([("В меню", "menu:main")])
    return make_keyboard(rows)


def extend_keyboard(nonce: str, span_days: int) -> InlineKeyboardMarkup:
    rows: list[list[tuple[str, str]]] = [
        [
            ("+1 день", f"extend:apply:{nonce}:1"),
            ("+3 дня", f"extend:apply:{nonce}:3"),
            ("+7 дней", f"extend:apply:{nonce}:7"),
        ]
    ]
    if span_days not in (1, 3, 7):
        rows.append(
            [(f"+{plural_days(span_days)} (как сейчас)", f"extend:apply:{nonce}:{span_days}")]
        )
    rows.append([("Другое количество", f"extend:custom:{nonce}"), ("Отмена", "menu:main")])
    return make_keyboard(rows)


def expired_keyboard() -> InlineKeyboardMarkup:
    return make_keyboard(
        [
            [("Отправить новый график", "menu:new")],
            [("В меню", "menu:main")],
        ]
    )


def expired_notification_keyboard() -> InlineKeyboardMarkup:
    return make_keyboard(
        [
            [("Отправить новый график", "menu:new"), ("Продлить график", "menu:extend")],
            [("В меню", "menu:main")],
        ]
    )


# ---------------------------------------------------------------------------
# Глобальные объекты
# ---------------------------------------------------------------------------

db = Database(DB_PATH)
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
scheduler: Optional[AsyncIOScheduler] = None
_expiry_lock = asyncio.Lock()
_auto_report_lock = asyncio.Lock()
_schedule_remind_lock = asyncio.Lock()
_membership_sync_lock = asyncio.Lock()
_purge_confirmations: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# Проверка прав и старая логика опросов/напоминаний
# ---------------------------------------------------------------------------

async def is_chat_admin(user_id: int, chat_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    except Exception as exc:
        log.warning(
            "Не удалось проверить администратора user_id=%s в чате %s: %s",
            user_id,
            chat_id,
            redact_token(exc),
        )
    try:
        admins = await bot.get_chat_administrators(chat_id)
        return any(
            a.user.id == user_id and a.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
            for a in admins
        )
    except Exception as exc:
        log.warning("Не удалось получить список администраторов чата %s: %s", chat_id, redact_token(exc))
        return False


async def is_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    return await is_chat_admin(message.from_user.id, message.chat.id)


async def admin_only(message: Message) -> bool:
    chat_id = message.chat.id
    if chat_id not in (CHAT_ID, REPORT_CHAT_ID):
        await message.answer("Эта команда работает только в основной или отчётной группе.")
        return False
    user = message.from_user
    if user is None or getattr(user, "is_bot", False):
        return False
    if not await is_chat_admin(user.id, chat_id):
        await message.answer("Эта команда доступна только администраторам этой группы.")
        return False
    if chat_id == CHAT_ID:
        db.register_telegram_user(
            user.id,
            user.username,
            user.first_name,
            getattr(user, "last_name", None),
            make_active=True,
            source="admin_command",
        )
    else:
        db.sync_profile(user.id, user.username, user.first_name, getattr(user, "last_name", None))
    return True


def is_chat_member_active(chat_member: Any) -> bool:
    status = getattr(chat_member, "status", None)
    active_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
    if status in active_statuses:
        return True
    if status == ChatMemberStatus.RESTRICTED and bool(getattr(chat_member, "is_member", False)):
        return True
    return False


async def _member_is_in_main_group(user_id: int) -> Optional[bool]:
    """Проверяет текущее членство в основной группе; None — Telegram недоступен."""
    try:
        chat_member = await bot.get_chat_member(CHAT_ID, user_id)
    except Exception as exc:
        log.warning(
            "Не удалось проверить членство user_id=%s в основной группе: %s",
            user_id,
            redact_token(exc),
        )
        return None
    return is_chat_member_active(chat_member)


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
        if db.is_excluded(member["user_id"], member["username"]):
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
    db.record_run(date_key, kind, poll_message.message_id, poll_id, options)
    reverted = db.consume_template_use()
    await send_mentions()
    if reverted:
        await bot.send_message(CHAT_ID, "Временный шаблон использован 3 раза. Возвращён постоянный шаблон.")
    log.info("Poll published: date=%s kind=%s", date_key, kind)
    return True


async def scheduled_poll():
    try:
        if db.already_ran(today_key()):
            log.info("Today's poll skipped: already handled")
            return
        await publish_poll("scheduled")
    except sqlite3.Error:
        log.exception("Ошибка БД при автоматической публикации опроса")
    except Exception as exc:
        log.warning("Не удалось автоматически опубликовать опрос: %s", redact_token(exc))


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
        if db.is_excluded(member["user_id"], member["username"]):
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
    try:
        hour, minute = db.get_reminder_time()
    except sqlite3.Error:
        log.exception("Не удалось перепланировать напоминание: ошибка чтения времени из БД")
        return
    scheduler.add_job(
        scheduled_reminder,
        CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE),
        id="daily_reminder",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


async def scheduled_report(reason: str = "scheduled") -> bool:
    """Публикует ежедневный автоотчёт на завтра в отчётную группу.

    Отчёт строится тем же построителем, что и /schedule_report завтра:
    графики и блок «Без графика» на завтра, плюс результаты сегодняшнего
    опроса, если он уже опубликован. Повторно за один календарный день
    (МСК) автоотчёт не отправляется.
    """
    if _auto_report_lock.locked():
        log.info("Auto report skipped (%s): already running", reason)
        return False
    async with _auto_report_lock:
        try:
            if not db.report_enabled():
                log.info("Auto report skipped (%s): disabled", reason)
                return False
            date_key = today_key()
            if db.get_setting("last_auto_report_date") == date_key:
                log.info("Auto report skipped (%s): already sent for %s", reason, date_key)
                return False
            target_date = today_msk() + timedelta(days=1)
            chunks = build_schedule_report(db, target_date)
            # Если отправка оборвалась на середине (например, Telegram вернул
            # временную ошибку), при повторе досылаем только оставшиеся части,
            # чтобы не задублировать уже опубликованные сообщения.
            start_index = 0
            if db.get_setting("auto_report_progress_date") == date_key:
                try:
                    start_index = int(db.get_setting("auto_report_progress_chunks") or "0")
                except (TypeError, ValueError):
                    start_index = 0
                start_index = max(0, min(start_index, len(chunks)))
            for index in range(start_index, len(chunks)):
                await bot.send_message(
                    REPORT_CHAT_ID,
                    chunks[index],
                    disable_web_page_preview=True,
                )
                db.set_setting("auto_report_progress_date", date_key)
                db.set_setting("auto_report_progress_chunks", str(index + 1))
            if start_index:
                log.info(
                    "Auto report resumed: date=%s from_chunk=%d/%d (%s)",
                    target_date.isoformat(),
                    start_index + 1,
                    len(chunks),
                    reason,
                )
            db.set_setting("last_auto_report_date", date_key)
            db.set_setting("auto_report_progress_date", "")
            db.set_setting("auto_report_progress_chunks", "0")
            log.info(
                "Auto report sent: date=%s chunks=%d (%s)",
                target_date.isoformat(),
                len(chunks),
                reason,
            )
            return True
        except TelegramForbiddenError as exc:
            log.warning(
                "Автоотчёт не отправлен в REPORT_CHAT_ID=%s: нет доступа (%s)",
                REPORT_CHAT_ID,
                redact_token(exc),
            )
        except TelegramBadRequest as exc:
            log.warning(
                "Автоотчёт не отправлен в REPORT_CHAT_ID=%s: %s",
                REPORT_CHAT_ID,
                redact_token(exc),
            )
        except TelegramAPIError as exc:
            log.warning(
                "Временная ошибка Telegram при отправке автоотчёта в REPORT_CHAT_ID=%s: %s",
                REPORT_CHAT_ID,
                redact_token(exc),
            )
        except sqlite3.Error:
            log.exception("Ошибка БД при формировании автоотчёта")
        except Exception:
            log.exception("Не удалось отправить автоотчёт")
        return False


def reschedule_report_job():
    if scheduler is None:
        return
    try:
        hour, minute = db.get_report_time()
    except sqlite3.Error:
        log.exception("Не удалось перепланировать автоотчёт: ошибка чтения времени из БД")
        return
    scheduler.add_job(
        scheduled_report,
        CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE),
        id="daily_report",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


# ---------------------------------------------------------------------------
# Уведомления об окончании графиков
# ---------------------------------------------------------------------------

async def notify_expired_schedules(reason: str = "scheduled"):
    if _expiry_lock.locked():
        log.info("Schedule expiry check skipped (%s): already running", reason)
        return
    async with _expiry_lock:
        try:
            candidates = db.get_expired_schedule_candidates(today_msk())
        except sqlite3.Error:
            log.exception("Не удалось получить список истёкших графиков")
            return
        sent = blocked = failed = skipped = 0
        for cand in candidates:
            uid = cand["user_id"]
            expires_at = cand["expires_at"]
            last_date = cand["last_date"]
            try:
                claimed = db.claim_expiry_notification(uid, expires_at, last_date)
            except sqlite3.Error:
                log.exception("Ошибка БД при фиксации уведомления user_id=%s", uid)
                failed += 1
                continue
            if not claimed:
                skipped += 1
                continue

            base_details = f"Срок действия графика истёк (последний день {format_date_ru(last_date)})."
            try:
                await bot.send_message(
                    uid, EXPIRY_TEXT, reply_markup=expired_notification_keyboard()
                )
            except TelegramForbiddenError as exc:
                log.warning(
                    "Уведомление об окончании графика не доставлено user_id=%s: %s",
                    uid,
                    redact_token(exc),
                )
                try:
                    db.finish_expiry_notification(uid, expires_at, "blocked")
                    db.log_action(
                        uid,
                        cand["username"],
                        cand["first_name"],
                        "schedule_expire",
                        base_details + " Личное сообщение не доставлено: пользователь заблокировал бота или не открывал диалог.",
                    )
                except sqlite3.Error:
                    log.exception("Не удалось сохранить статус уведомления user_id=%s", uid)
                blocked += 1
                continue
            except TelegramBadRequest as exc:
                log.warning(
                    "Уведомление об окончании графика не доставлено user_id=%s: %s",
                    uid,
                    redact_token(exc),
                )
                try:
                    db.finish_expiry_notification(uid, expires_at, "undeliverable")
                    db.log_action(
                        uid,
                        cand["username"],
                        cand["first_name"],
                        "schedule_expire",
                        base_details + " Личное сообщение не доставлено: чат недоступен.",
                    )
                except sqlite3.Error:
                    log.exception("Не удалось сохранить статус уведомления user_id=%s", uid)
                blocked += 1
                continue
            except Exception as exc:
                log.warning(
                    "Временная ошибка отправки уведомления об окончании графика user_id=%s: %s",
                    uid,
                    redact_token(exc),
                )
                try:
                    db.release_expiry_claim(uid, expires_at)
                except sqlite3.Error:
                    log.exception("Не удалось снять блокировку уведомления user_id=%s", uid)
                failed += 1
                continue

            try:
                db.finish_expiry_notification(uid, expires_at, "sent")
                db.log_action(
                    uid,
                    cand["username"],
                    cand["first_name"],
                    "schedule_expire",
                    base_details + " Уведомление отправлено в личные сообщения.",
                )
            except sqlite3.Error:
                log.exception("Не удалось сохранить статус уведомления user_id=%s", uid)
            sent += 1
        log.info(
            "Schedule expiry check (%s): candidates=%d sent=%d blocked=%d failed=%d skipped=%d",
            reason,
            len(candidates),
            sent,
            blocked,
            failed,
            skipped,
        )


# ---------------------------------------------------------------------------
# Вспомогательные функции для Telegram-обработчиков
# ---------------------------------------------------------------------------

async def answer_callback(
    callback: CallbackQuery,
    text: Optional[str] = None,
    *,
    show_alert: bool = False,
):
    """Отвечает на callback и не падает, если запрос уже устарел."""
    try:
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)
    except TelegramAPIError:
        pass


async def edit_callback_text(
    callback: CallbackQuery,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
):
    """Редактирует сообщение с кнопками; при необходимости присылает новое."""
    message = callback.message
    try:
        if message is not None and hasattr(message, "edit_text"):
            await message.edit_text(text, reply_markup=reply_markup)
            return
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        log.warning("Не удалось отредактировать сообщение callback: %s", redact_token(exc))
    except TelegramAPIError as exc:
        log.warning("Не удалось отредактировать сообщение callback: %s", redact_token(exc))
    await bot.send_message(callback.from_user.id, text, reply_markup=reply_markup)


async def _callback_private_ok(callback: CallbackQuery) -> bool:
    message = callback.message
    chat = getattr(message, "chat", None) if message is not None else None
    if chat is None or chat.type != ChatType.PRIVATE:
        await answer_callback(
            callback,
            "Личный кабинет доступен только в личном чате с ботом.",
            show_alert=True,
        )
        return False
    return True


def sync_member_profile(user: Any):
    db.sync_profile(
        user.id,
        getattr(user, "username", None),
        getattr(user, "first_name", None),
        getattr(user, "last_name", None),
    )
    return db.get_member(user.id)


def load_member_cabinet(user: Any):
    member = sync_member_profile(user)
    rows = db.get_schedule(user.id)
    summary = db.get_schedule_summary(user.id)
    return member, rows, summary


async def resolve_membership_for_schedule(user: Any) -> Optional[bool]:
    """Проверяет членство в основной группе перед сохранением графика.

    Возвращает True/False при однозначном ответе Telegram и None при временной
    ошибке API. В любом случае пользователь из ЛС не становится активным
    участником основной группы без подтверждения членства.
    """
    uid = user.id
    username = getattr(user, "username", None)
    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    try:
        chat_member = await bot.get_chat_member(CHAT_ID, uid)
    except Exception as exc:
        log.warning(
            "Не удалось проверить членство user_id=%s в основной группе: %s",
            uid,
            redact_token(exc),
        )
        db.sync_profile(uid, username, first_name, last_name)
        return None

    if is_chat_member_active(chat_member):
        db.register_telegram_user(
            uid,
            username,
            first_name,
            last_name,
            make_active=True,
            source="schedule_dm",
        )
        return True

    db.sync_profile(uid, username, first_name, last_name)
    db.deactivate_member(
        uid,
        username,
        first_name,
        last_name,
        source="schedule_dm",
        action="member_leave",
        details="Проверка членства при сохранении графика: пользователь не состоит в основной группе.",
    )
    return False


def no_schedule_offer_text() -> str:
    return (
        "У тебя пока нет сохранённого графика.\n\n"
        "Нажми «Отправить график» и пришли информацию одним сообщением."
    )


def expired_offer_text(last_date: Optional[str] = None) -> str:
    suffix = f" (последний день: {format_date_ru(last_date)})" if last_date else ""
    return (
        f"Срок действия графика уже истёк{suffix}. Продлить старый график нельзя — "
        "отправь новый график, и он снова начнёт действовать."
    )


def saved_schedule_text(result: dict, entries: Iterable[Any]) -> str:
    norm = normalize_schedule_entries(entries)
    first = format_date_ru(norm[0][0])
    last = format_date_ru(norm[-1][0])
    if result.get("status") == "updated":
        title = "График обновлён"
    else:
        title = "График сохранён"
    if first == last:
        period = first
    else:
        period = f"{first} – {last}"
    return (
        f"<b>{title}</b>\n\n"
        f"Дней: <b>{len(norm)}</b>\n"
        f"Период: <b>{period}</b>\n"
        f"Окончание: <b>{last}</b> (23:59 МСК)\n\n"
        "Текущую информацию и продление можно открыть в меню ниже."
    )


def extend_panel_text(summary: dict, success: Optional[str] = None) -> str:
    rows = list(summary["rows"])
    last = rows[-1]
    lines: list[str] = []
    if success:
        lines += [success, ""]
    lines += ["<b>Продление графика</b>", ""]
    lines.append(
        f"Последний день: <b>{format_date_ru(summary['last_date'])}</b> (23:59 МСК)"
    )
    lines.append(f"Время: до <b>{html.escape(last['until_time'])}</b>")
    if last["reason"]:
        lines.append(f"Причина: {html.escape(last['reason'])}")
    lines += [
        "",
        "Новые дни получат то же время и причину, что и последний день графика. "
        "Выбери, на сколько дней продлить:",
    ]
    return "\n".join(lines)


def extend_success_text(result: dict) -> str:
    days = result["days"]
    start = format_date_ru(result["start_date"])
    end = format_date_ru(result["end_date"])
    period = start if start == end else f"{start} – {end}"
    lines = [
        f"<b>График продлён на {plural_days(days)}</b>",
        "",
        f"Добавленные дни: <b>{period}</b>",
        f"Время: до <b>{html.escape(result['until_time'])}</b>",
    ]
    if result.get("reason"):
        lines.append(f"Причина: {html.escape(result['reason'])}")
    lines.append(
        f"Новая дата окончания: <b>{end}</b> (23:59 МСК)"
    )
    return "\n".join(lines)


def parse_history_args(raw: str) -> tuple[int, Optional[int], Optional[str], Optional[str]]:
    """Разбирает аргументы /history: [limit | @username | ID]."""
    limit = 15
    user_id: Optional[int] = None
    username: Optional[str] = None
    tokens = (raw or "").strip().split()
    usage = (
        "Использование:\n"
        "/history — последние 15 событий\n"
        "/history 30 — последние 30 событий (от 1 до 100)\n"
        "/history @username — события участника\n"
        "/history 123456789 — события по Telegram ID"
    )
    if not tokens:
        return limit, user_id, username, None
    if len(tokens) > 2:
        return limit, user_id, username, usage

    def parse_limit(token: str) -> Optional[int]:
        if not token.isdigit():
            return None
        value = int(token)
        if 1 <= value <= 100:
            return value
        return None

    first = tokens[0]
    if first.startswith("@"):
        uname = normalize_username(first)
        if not re.fullmatch(r"[a-z0-9_]{1,64}", uname):
            return limit, user_id, username, usage
        username = uname
        limit = 20
        if len(tokens) == 2:
            parsed_limit = parse_limit(tokens[1])
            if parsed_limit is None:
                return limit, user_id, username, usage
            limit = parsed_limit
        return limit, user_id, username, None

    if first.isdigit():
        value = int(first)
        if value <= 0:
            return limit, user_id, username, usage
        if len(tokens) == 1 and value <= 100:
            return value, None, None, None
        if len(tokens) == 2:
            parsed_limit = parse_limit(tokens[1])
            if parsed_limit is None:
                return limit, user_id, username, usage
            return parsed_limit, value, None, None
        return 20, value, None, None

    return limit, user_id, username, usage


def extract_admin_target(message: Message, command: CommandObject):
    """Цель для /exclude или /include: @username, Telegram ID или reply."""
    arg = (command.args or "").strip()
    if arg:
        raw = arg.lstrip("@")
        if re.fullmatch(r"-?\d+", raw):
            return {"user_id": int(raw), "username": None, "first_name": None, "last_name": None}, None
        if re.fullmatch(r"[A-Za-z0-9_]{1,64}", raw):
            return {
                "user_id": None,
                "username": normalize_username(raw),
                "first_name": None,
                "last_name": None,
            }, None
        return None, "Не удалось понять цель. Укажи @username, Telegram ID или ответь на сообщение участника."
    reply = message.reply_to_message
    if reply is not None and reply.from_user is not None and not reply.from_user.is_bot:
        target_user = reply.from_user
        return {
            "user_id": target_user.id,
            "username": normalize_username(target_user.username) or None,
            "first_name": target_user.first_name,
            "last_name": getattr(target_user, "last_name", None),
        }, None
    return None, "Укажи @username, Telegram ID или ответь на сообщение участника."


def target_display_label(target: dict) -> str:
    parts: list[str] = []
    if target.get("first_name"):
        parts.append(target["first_name"])
    if target.get("username"):
        parts.append("@" + normalize_username(target["username"]))
    if target.get("user_id") is not None:
        parts.append(f"ID {target['user_id']}")
    return html.escape(" — ".join(parts) if parts else "—")


def chunk_message_lines(prefix: str, lines: list[str], limit: int = 3900) -> list[str]:
    """Разбивает длинный список на HTML-безопасные сообщения по строкам."""
    if not lines:
        return [prefix]
    chunks: list[str] = []
    current = prefix
    base_len = len(prefix)
    for line in lines:
        candidate = current + "\n" + line
        if len(candidate) > limit and len(current) > base_len:
            chunks.append(current)
            current = prefix + "\n" + line
        else:
            current = candidate
    chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# Callback-обработчики личного кабинета
# ---------------------------------------------------------------------------

@dp.callback_query(F.data == "menu:main")
async def cb_menu_main(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    await state.clear()
    await answer_callback(callback)
    await edit_callback_text(callback, MENU_TEXT, reply_markup=menu_keyboard())


@dp.callback_query(F.data == "menu:help")
async def cb_menu_help(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    await state.clear()
    await answer_callback(callback)
    await edit_callback_text(
        callback,
        INSTRUCTION_TEXT,
        reply_markup=make_keyboard(
            [[("Отправить график", "menu:new"), ("В меню", "menu:main")]]
        ),
    )


@dp.callback_query(F.data == "menu:new")
async def cb_menu_new(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    try:
        sync_member_profile(callback.from_user)
    except sqlite3.Error:
        log.exception("Ошибка БД при открытии формы графика user_id=%s", callback.from_user.id)
        await answer_callback(
            callback,
            "Не удалось открыть форму из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
            show_alert=True,
        )
        return
    await state.clear()
    await state.set_state(ScheduleFlow.waiting_schedule)
    await answer_callback(callback)
    await edit_callback_text(
        callback,
        NEW_SCHEDULE_PROMPT,
        reply_markup=cancel_keyboard(),
    )


@dp.callback_query(F.data == "menu:info")
async def cb_menu_info(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    try:
        member, rows, summary = load_member_cabinet(callback.from_user)
    except sqlite3.Error:
        log.exception("Ошибка БД при показе информации user_id=%s", callback.from_user.id)
        await answer_callback(
            callback,
            "Не удалось загрузить информацию из базы данных. Попробуй ещё раз чуть позже.",
            show_alert=True,
        )
        return
    await answer_callback(callback)
    await edit_callback_text(
        callback,
        format_schedule_info_text(member, rows, today_msk()),
        reply_markup=info_keyboard(member, summary),
    )


@dp.callback_query(F.data == "menu:discord")
async def cb_menu_discord(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    try:
        member = sync_member_profile(callback.from_user)
    except sqlite3.Error:
        log.exception("Ошибка БД при открытии формы Discord user_id=%s", callback.from_user.id)
        await answer_callback(
            callback,
            "Не удалось открыть форму из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
            show_alert=True,
        )
        return
    current = member["discord_nickname"] if member else None
    await state.clear()
    await state.set_state(ScheduleFlow.waiting_discord)
    await answer_callback(callback)
    text = (
        "<b>Discord-ник</b>\n\n"
        "Telegram не передаёт боту Discord-ник автоматически, поэтому его нужно указать один раз вручную.\n\n"
    )
    if current:
        text += f"Сейчас указан: <b>{html.escape(current)}</b>\n\n"
    text += (
        "Отправь свой Discord-ник одним сообщением (до 64 символов). "
        "Позже его можно изменить здесь же."
    )
    await edit_callback_text(callback, text, reply_markup=cancel_keyboard())


async def _present_extend_panel(
    callback: CallbackQuery,
    state: FSMContext,
    summary: Optional[dict],
    success: Optional[str] = None,
):
    if summary is None:
        await state.clear()
        await edit_callback_text(
            callback,
            no_schedule_offer_text(),
            reply_markup=make_keyboard(
                [[("Отправить график", "menu:new")], [("В меню", "menu:main")]]
            ),
        )
        return
    if summary.get("expired"):
        await state.clear()
        await edit_callback_text(
            callback,
            expired_offer_text(summary.get("last_date")),
            reply_markup=expired_keyboard(),
        )
        return
    nonce = uuid.uuid4().hex[:10]
    await state.clear()
    await state.update_data(extend_nonce=nonce)
    await edit_callback_text(
        callback,
        extend_panel_text(summary, success=success),
        reply_markup=extend_keyboard(nonce, int(summary.get("span_days") or 1)),
    )


@dp.callback_query(F.data == "menu:extend")
async def cb_menu_extend(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    try:
        sync_member_profile(callback.from_user)
        summary = db.get_schedule_summary(callback.from_user.id)
    except sqlite3.Error:
        log.exception("Ошибка БД при открытии продления user_id=%s", callback.from_user.id)
        await answer_callback(
            callback,
            "Не удалось загрузить график из базы данных. Попробуй ещё раз чуть позже.",
            show_alert=True,
        )
        return
    await answer_callback(callback)
    await _present_extend_panel(callback, state, summary)


@dp.callback_query(F.data == "schedule:cancel")
async def cb_schedule_cancel(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    await state.clear()
    await answer_callback(callback)
    await edit_callback_text(
        callback,
        "Действие отменено.\n\n" + MENU_TEXT,
        reply_markup=menu_keyboard(),
    )


@dp.callback_query(F.data.startswith("confirm:save:"))
async def cb_confirm_save(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    nonce = (callback.data or "")[len("confirm:save:"):]
    lock_key = f"confirm-save:{callback.from_user.id}:{nonce}"
    if not _try_lock_action(lock_key):
        await answer_callback(callback, "График уже сохраняется, подожди пару секунд.", show_alert=True)
        return
    try:
        data = await state.get_data()
        if not nonce or data.get("pending_nonce") != nonce:
            await answer_callback(
                callback,
                "Эта кнопка уже неактивна: график ранее был обработан или действие отменено. "
                "Открой /start и попробуй снова.",
                show_alert=True,
            )
            return
        try:
            entries = normalize_schedule_entries(data.get("pending_entries") or [])
        except ValueError:
            entries = []
        if not entries:
            await state.clear()
            await answer_callback(
                callback,
                "Не удалось найти распознанный график. Отправь его заново.",
                show_alert=True,
            )
            await edit_callback_text(
                callback, NEW_SCHEDULE_PROMPT, reply_markup=cancel_keyboard()
            )
            return

        if entries[-1][0] < today_msk():
            await state.clear()
            await state.set_state(ScheduleFlow.waiting_schedule)
            await answer_callback(
                callback,
                "Дата в графике уже прошла. Отправь график заново.",
                show_alert=True,
            )
            await edit_callback_text(
                callback,
                "Дата в графике уже прошла (наступил следующий день).\n\n"
                "Отправь график заново, например: «Сегодня до 22:00».",
                reply_markup=cancel_keyboard(),
            )
            return

        # Снимаем nonce до начала async-операций, чтобы повторное нажатие не создало дубль.
        await state.update_data(pending_nonce="")
        await answer_callback(callback)
        uid = callback.from_user.id
        try:
            await resolve_membership_for_schedule(callback.from_user)
            result = db.replace_schedule(uid, entries)
        except Exception as exc:
            log.error(
                "Не удалось сохранить график user_id=%s: %s",
                uid,
                redact_token(exc),
                exc_info=exc,
            )
            try:
                await state.update_data(pending_nonce=nonce)
            except Exception:
                pass
            await edit_callback_text(
                callback,
                "⚠️ Не удалось сохранить график из-за временной ошибки базы данных или Telegram.\n\n"
                "Нажми «Всё верно» ещё раз чуть позже. Если ошибка повторится — отправь график заново.",
                reply_markup=confirm_keyboard(nonce),
            )
            return

        await state.clear()
        if result.get("status") == "unchanged":
            await edit_callback_text(
                callback,
                "<b>Такой график уже сохранён</b>\n\n"
                "Изменений нет, поэтому дублировать записи не нужно. "
                "Если хочешь поменять время или даты, нажми «Отправить новый» или измени график через меню.",
                reply_markup=after_save_keyboard(),
            )
            log.info("Schedule duplicate rejected: user_id=%s days=%s", uid, result.get("count"))
            return

        await edit_callback_text(
            callback,
            saved_schedule_text(result, entries),
            reply_markup=after_save_keyboard(),
        )
        log.info(
            "Schedule saved: user_id=%s status=%s days=%s period=%s..%s",
            uid,
            result.get("status"),
            result.get("count"),
            result.get("first_date"),
            result.get("last_date"),
        )
    finally:
        _release_action_lock(lock_key)


@dp.callback_query(F.data.startswith("confirm:edit:"))
async def cb_confirm_edit(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    nonce = (callback.data or "")[len("confirm:edit:"):]
    data = await state.get_data()
    if not nonce or data.get("pending_nonce") != nonce:
        await answer_callback(
            callback,
            "Эта кнопка уже неактивна. Открой /start и отправь график заново.",
            show_alert=True,
        )
        return
    await state.clear()
    await state.set_state(ScheduleFlow.waiting_schedule)
    await answer_callback(callback)
    await edit_callback_text(
        callback,
        "Хорошо, исправь график и отправь его одним сообщением заново.\n\n"
        "Например:\nСегодня до 22:00\nПричина: школа",
        reply_markup=cancel_keyboard(),
    )


@dp.callback_query(F.data.startswith("extend:apply:"))
async def cb_extend_apply(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await answer_callback(callback, "Некорректная кнопка продления.", show_alert=True)
        return
    nonce = parts[2]
    try:
        days = int(parts[3])
    except ValueError:
        await answer_callback(callback, "Некорректное количество дней.", show_alert=True)
        return
    lock_key = f"extend-apply:{callback.from_user.id}:{nonce}"
    if not _try_lock_action(lock_key):
        await answer_callback(callback, "Продление уже выполняется, подожди пару секунд.", show_alert=True)
        return
    try:
        data = await state.get_data()
        if not nonce or data.get("extend_nonce") != nonce:
            await answer_callback(
                callback,
                "Кнопка уже неактивна: график уже продлён или панель обновлена. "
                "Открой «Продлить график» заново.",
                show_alert=True,
            )
            return
        if not (1 <= days <= MAX_DURATION_DAYS):
            await answer_callback(
                callback,
                f"Количество дней должно быть от 1 до {MAX_DURATION_DAYS}.",
                show_alert=True,
            )
            return

        uid = callback.from_user.id
        try:
            result = db.extend_schedule(uid, days)
        except ValueError as exc:
            await answer_callback(callback, str(exc), show_alert=True)
            return
        except sqlite3.Error:
            log.exception("Ошибка БД при продлении графика user_id=%s", uid)
            await answer_callback(
                callback,
                "Не удалось продлить график из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
                show_alert=True,
            )
            return

        status = result.get("status")
        if status == "no_schedule":
            await state.clear()
            await answer_callback(callback)
            await edit_callback_text(
                callback,
                no_schedule_offer_text(),
                reply_markup=make_keyboard(
                    [[("Отправить график", "menu:new")], [("В меню", "menu:main")]]
                ),
            )
            return
        if status == "expired":
            await state.clear()
            await answer_callback(callback)
            await edit_callback_text(
                callback,
                expired_offer_text(result.get("last_date")),
                reply_markup=expired_keyboard(),
            )
            return

        new_nonce = uuid.uuid4().hex[:10]
        await state.update_data(extend_nonce=new_nonce)
        await answer_callback(callback)
        success = extend_success_text(result)
        try:
            summary = db.get_schedule_summary(uid)
        except sqlite3.Error:
            log.exception("Не удалось обновить панель продления user_id=%s", uid)
            summary = None
        if summary is not None and not summary.get("expired"):
            await edit_callback_text(
                callback,
                extend_panel_text(summary, success=success),
                reply_markup=extend_keyboard(new_nonce, int(summary.get("span_days") or 1)),
            )
        else:
            await edit_callback_text(
                callback,
                success,
                reply_markup=after_save_keyboard(),
            )
        log.info(
            "Schedule extended: user_id=%s days=%s new_end=%s",
            uid,
            result.get("days"),
            result.get("end_date"),
        )
    finally:
        _release_action_lock(lock_key)


@dp.callback_query(F.data.startswith("extend:custom:"))
async def cb_extend_custom(callback: CallbackQuery, state: FSMContext):
    if not await _callback_private_ok(callback):
        return
    nonce = (callback.data or "")[len("extend:custom:"):]
    lock_key = f"extend-custom:{callback.from_user.id}:{nonce}"
    if not _try_lock_action(lock_key):
        return
    try:
        data = await state.get_data()
        if not nonce or data.get("extend_nonce") != nonce:
            await answer_callback(
                callback,
                "Кнопка уже неактивна. Открой «Продлить график» заново.",
                show_alert=True,
            )
            return
        await state.set_state(ScheduleFlow.waiting_extend_days)
        await state.update_data(extend_nonce=nonce)
        await answer_callback(callback)
        await edit_callback_text(
            callback,
            "<b>Продление графика на своё количество дней</b>\n\n"
            f"Напиши, на сколько дней продлить график (целое число от 1 до {MAX_DURATION_DAYS}).\n"
            "Время и причина будут взяты из последнего дня графика.",
            reply_markup=cancel_keyboard(),
        )
    finally:
        _release_action_lock(lock_key)


# ---------------------------------------------------------------------------
# Текстовые шаги личного кабинета (вызываются из обработчиков состояний)
# ---------------------------------------------------------------------------

async def handle_schedule_text_input(message: Message, state: FSMContext) -> None:
    text = message.text or ""
    if text.strip().startswith("/"):
        await message.answer(
            "Неизвестная команда. Используй /start для меню или /cancel для отмены.",
            reply_markup=cancel_keyboard(),
        )
        return

    today = today_msk()
    try:
        entries = parse_schedule_text(text, today=today)
    except ScheduleParseError as exc:
        await message.answer(
            "<b>Не удалось распознать график</b>\n\n"
            f"{html.escape(str(exc))}\n\n"
            "Проверь текст и отправь исправленный график ещё раз. Например:\n"
            "Сегодня до 22:00\nПричина: школа",
            reply_markup=cancel_keyboard(),
        )
        return

    uid = message.from_user.id
    try:
        has_existing = bool(db.get_schedule(uid))
    except sqlite3.Error:
        log.exception("Ошибка БД при проверке графика user_id=%s", uid)
        await message.answer(
            "Не удалось проверить текущий график из-за ошибки базы данных. "
            "Попробуй отправить сообщение ещё раз чуть позже.",
            reply_markup=cancel_keyboard(),
        )
        return

    nonce = uuid.uuid4().hex[:12]
    payload = [
        {
            "schedule_date": e.schedule_date.isoformat(),
            "until_time": e.until_time,
            "reason": e.reason,
        }
        for e in entries
    ]
    await state.set_state(ScheduleFlow.waiting_confirm)
    await state.set_data({"pending_nonce": nonce, "pending_entries": payload})
    await message.answer(
        format_confirmation_text(entries, today, has_existing=has_existing),
        reply_markup=confirm_keyboard(nonce),
    )


async def handle_discord_text_input(message: Message, state: FSMContext) -> None:
    text = message.text or ""
    if text.strip().startswith("/"):
        await message.answer(
            "Неизвестная команда. Используй /start для меню или /cancel для отмены.",
            reply_markup=cancel_keyboard(),
        )
        return
    nick = normalize_discord_nick(text)
    if nick is None:
        await message.answer(
            "Не удалось сохранить ник. Отправь Discord-ник одним сообщением: "
            "до 64 символов, без переносов строк (буквы, цифры, точка, дефис, подчёркивание, пробел). "
            "Например: Imperium_Player",
            reply_markup=cancel_keyboard(),
        )
        return
    uid = message.from_user.id
    try:
        db.set_discord_nickname(uid, nick)
        member = db.get_member(uid)
        rows = db.get_schedule(uid)
        summary = db.get_schedule_summary(uid)
    except sqlite3.Error:
        log.exception("Ошибка БД при сохранении Discord-ника user_id=%s", uid)
        await message.answer(
            "Не удалось сохранить Discord-ник из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
            reply_markup=cancel_keyboard(),
        )
        return
    await state.clear()
    await message.answer(
        format_schedule_info_text(member, rows, today_msk()),
        reply_markup=info_keyboard(member, summary),
    )


async def handle_extend_days_input(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text.startswith("/"):
        await message.answer(
            "Неизвестная команда. Используй /start для меню или /cancel для отмены.",
            reply_markup=cancel_keyboard(),
        )
        return
    match = re.fullmatch(r"(\d{1,3})\s*(?:день|дня|дней|дн\.?|д\.?)?", text, re.IGNORECASE)
    if not match:
        await message.answer(
            f"Напиши целое число дней от 1 до {MAX_DURATION_DAYS}. Например: 5",
            reply_markup=cancel_keyboard(),
        )
        return
    days = int(match.group(1))
    if not (1 <= days <= MAX_DURATION_DAYS):
        await message.answer(
            f"Количество дней должно быть от 1 до {MAX_DURATION_DAYS}. Попробуй ещё раз.",
            reply_markup=cancel_keyboard(),
        )
        return
    uid = message.from_user.id
    try:
        result = db.extend_schedule(uid, days)
    except ValueError as exc:
        await message.answer(html.escape(str(exc)), reply_markup=cancel_keyboard())
        return
    except sqlite3.Error:
        log.exception("Ошибка БД при продлении графика user_id=%s", uid)
        await message.answer(
            "Не удалось продлить график из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
            reply_markup=cancel_keyboard(),
        )
        return

    status = result.get("status")
    if status == "no_schedule":
        await state.clear()
        await message.answer(
            no_schedule_offer_text(),
            reply_markup=make_keyboard(
                [[("Отправить график", "menu:new")], [("В меню", "menu:main")]]
            ),
        )
        return
    if status == "expired":
        await state.clear()
        await message.answer(
            expired_offer_text(result.get("last_date")),
            reply_markup=expired_keyboard(),
        )
        return

    await state.clear()
    await message.answer(
        extend_success_text(result),
        reply_markup=after_save_keyboard(),
    )
    log.info(
        "Schedule extended (custom): user_id=%s days=%s new_end=%s",
        uid,
        result.get("days"),
        result.get("end_date"),
    )


# ---------------------------------------------------------------------------
# Команды: справка, опросы, участники, исключения, напоминания
# ---------------------------------------------------------------------------

@dp.message(Command("start", "help"))
async def cmd_start_help(message: Message, state: FSMContext):
    if message.chat.type == ChatType.PRIVATE:
        await state.clear()
        await message.answer(MENU_TEXT, reply_markup=menu_keyboard())
        return
    if message.chat.id in (CHAT_ID, REPORT_CHAT_ID):
        await message.answer(GROUP_HELP_TEXT)
        return
    await message.answer("Добавь меня в рабочую супергруппу и выдай права администратора.")


@dp.message(Command("cancel"), F.chat.type == ChatType.PRIVATE)
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Действие отменено.\n\n" + MENU_TEXT,
        reply_markup=menu_keyboard(),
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
    try:
        already = db.already_ran(key)
    except sqlite3.Error:
        log.exception("Ошибка БД в /skip")
        await message.answer("Не удалось проверить статус сегодняшнего опроса из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    if already:
        await message.answer("Сегодня опрос уже опубликован. Отменить его задним числом нельзя.")
        return
    try:
        db.record_run(key, "skipped", 0)
    except sqlite3.Error:
        log.exception("Ошибка БД в /skip при записи пропуска")
        await message.answer("Не удалось отменить публикацию из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    await message.answer("Сегодняшняя автоматическая публикация отменена. Завтра расписание продолжится.")


@dp.message(Command("edit"))
async def cmd_edit(message: Message, command: CommandObject, state: FSMContext):
    if not await admin_only(message):
        return
    arg = (command.args or "").strip().lower()
    if arg == "reset":
        try:
            db.set_template(DEFAULT_QUESTION, DEFAULT_OPTIONS, remaining=None)
        except sqlite3.Error:
            log.exception("Ошибка БД в /edit reset")
            await message.answer("Не удалось восстановить стандартный опрос из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
            return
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
            mode_text = f"на {remaining} публикации(й)"
        except ValueError:
            await message.answer(
                "Использование:\n"
                "/edit 3 — изменить следующие 3 опроса\n"
                "/edit forever — изменить навсегда\n"
                "/edit reset — вернуть стандартный"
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
    try:
        db.set_template(lines[0], lines[1:], remaining=data.get("remaining"))
    except sqlite3.Error:
        log.exception("Ошибка БД при сохранении шаблона опроса")
        await message.answer("Не удалось сохранить шаблон из-за ошибки базы данных. Попробуй отправить его ещё раз чуть позже.")
        return
    await state.clear()
    duration = "навсегда" if data.get("remaining") is None else f"на {data['remaining']} публикации(й)"
    await message.answer(
        f"Шаблон сохранён {duration}. Дата будет подставляться автоматически, если в заголовке есть {{date}}."
    )


@dp.message(Command("exclude"))
async def cmd_exclude(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    target, error = extract_admin_target(message, command)
    if error:
        await message.answer(html.escape(error))
        return
    try:
        added, row = db.exclude_target(actor=message.from_user, source="admin_command", **target)
    except sqlite3.Error:
        log.exception("Ошибка БД в /exclude от user_id=%s", message.from_user.id if message.from_user else None)
        await message.answer("Не удалось изменить список исключений из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    if target.get("first_name"):
        label = target_display_label(target)
    elif row is not None:
        label = format_exclusion_label(row)
    else:
        label = target_display_label(target)
    if added:
        await message.answer(
            f"{label} добавлен(а) в исключения. Упоминания и отчёты для этого участника отключены; "
            "график и история сохранены."
        )
    else:
        await message.answer(f"{label} уже находится в списке исключений.")


@dp.message(Command("include"))
async def cmd_include(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    target, error = extract_admin_target(message, command)
    if error:
        await message.answer(html.escape(error))
        return
    try:
        removed = db.include_target(actor=message.from_user, **target)
    except sqlite3.Error:
        log.exception("Ошибка БД в /include от user_id=%s", message.from_user.id if message.from_user else None)
        await message.answer("Не удалось изменить список исключений из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    label = target_display_label(target)
    if removed:
        await message.answer(f"{label} убран(а) из исключений и снова будет упоминаться (с учётом графика — в отчётах).")
    else:
        await message.answer(f"{label} не найден(а) в списке исключений.")


@dp.message(Command("excluded"))
async def cmd_excluded(message: Message):
    if not await admin_only(message):
        return
    try:
        rows = db.list_excluded()
    except sqlite3.Error:
        log.exception("Ошибка БД в /excluded")
        await message.answer("Не удалось прочитать список исключений из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    if not rows:
        await message.answer("<b>Исключения:</b>\nСписок пуст.")
        return
    lines = [f"• {format_exclusion_label(row)}" for row in rows]
    chunks = chunk_message_lines("<b>Исключения:</b>", lines)
    for chunk in chunks:
        await message.answer(chunk)


@dp.message(Command("members"))
async def cmd_members(message: Message):
    if not await admin_only(message):
        return
    try:
        members = db.list_members()
        eligible = [m for m in members if not db.is_excluded(m["user_id"], m["username"])]
        excluded_rows = db.list_excluded()
    except sqlite3.Error:
        log.exception("Ошибка БД в /members")
        await message.answer("Не удалось прочитать список участников из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    await message.answer(
        f"Активных участников в списке: <b>{len(members)}</b>\n"
        f"Не исключены (упоминания и отчёты): <b>{len(eligible)}</b>\n"
        f"Исключено в списке: <b>{len(excluded_rows)}</b>\n\n"
        "Важно: это список, собранный из начального набора и событий вступления бота. "
        "Telegram не даёт боту выгрузить полный список старых участников. "
        "Вышедшие отмечаются неактивными без удаления их графиков и истории."
    )


@dp.message(Command("preview"))
async def cmd_preview(message: Message):
    if not await admin_only(message):
        return
    try:
        template = db.get_template()
    except sqlite3.Error:
        log.exception("Ошибка БД в /preview")
        await message.answer("Не удалось получить шаблон из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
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
    try:
        template = db.get_template()
        remaining = template.get("remaining")
        mode = "постоянный шаблон" if remaining is None else f"временный шаблон, осталось публикаций: {remaining}"
        run = db.get_run(today_key())
        today_status = "уже обработан" if run else f"ожидает публикации в {POLL_HOUR:02d}:{POLL_MINUTE:02d} МСК"
        hour, minute = db.get_reminder_time()
        reminder_state = "включены" if db.reminder_enabled() else "выключены"
        report_hour, report_minute = db.get_report_time()
        report_state = "включён" if db.report_enabled() else "выключен"
        schedule_remind_hour, schedule_remind_minute = db.get_schedule_remind_time()
        schedule_remind_state = (
            "включено" if db.schedule_remind_enabled() else "выключено"
        )
        active_count = len(db.list_members())
        excluded_count = len(db.list_excluded())
    except sqlite3.Error:
        log.exception("Ошибка БД в /status")
        await message.answer("Не удалось получить статус из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    await message.answer(
        f"<b>Статус бота</b>\n"
        f"Сегодня: {today_status}\n"
        f"Шаблон: {mode}\n"
        f"Активных участников: {active_count}\n"
        f"Исключений: {excluded_count}\n"
        f"Напоминания: {reminder_state}, время {hour:02d}:{minute:02d} МСК\n"
        f"Автоотчёт на завтра: {report_state}, время {report_hour:02d}:{report_minute:02d} МСК\n"
        f"Автонапоминание о графике на завтра: {schedule_remind_state}, "
        f"время {schedule_remind_hour:02d}:{schedule_remind_minute:02d} МСК\n"
        f"Автосверка состава: ежедневно в {MEMBERSHIP_SYNC_HOUR:02d}:{MEMBERSHIP_SYNC_MINUTE:02d} МСК + при запуске\n"
        "Проверка сроков графиков: ежедневно в 00:00 МСК + при запуске\n"
        f"Автобэкапы базы: ежедневно в {BACKUP_HOUR:02d}:{BACKUP_MINUTE:02d} МСК, "
        f"хранятся последние {BACKUP_KEEP} копий\n"
        f"Папка бэкапов: <code>{html.escape(resolve_backup_dir(db.path) or 'недоступна')}</code>\n"
        f"Отчётная группа: <code>{REPORT_CHAT_ID}</code>"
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
            "Участник отмечается неактивным и убирается из списка упоминаний; "
            "его график и история сохраняются. Если он снова напишет в группу или проголосует, "
            "бот вернёт его в список с актуальным username."
        )
        return
    try:
        removed = db.forget_member(arg, actor=message.from_user)
    except sqlite3.Error:
        log.exception("Ошибка БД в /forget")
        await message.answer("Не удалось изменить список участников из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    clean = arg.lstrip("@")
    label = f"ID {clean}" if re.fullmatch(r"-?\d+", clean) else f"@{html.escape(normalize_username(clean))}"
    if removed:
        await message.answer(
            f"{label} убран(а) из списка упоминаний (отмечен(а) неактивным(ой)). График и история сохранены."
        )
    else:
        await message.answer(f"{label} не найден(а) среди активных участников.")


@dp.message(Command("delete_user"))
async def cmd_delete_user(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    target, error = extract_admin_target(message, command)
    if error:
        await message.answer(
            html.escape(error)
            + "\n\nИспользование: /delete_user @username или ID (можно ответом на сообщение).\n"
            "Команда навсегда удаляет все данные о человеке: запись участника, исключения, "
            "графики, историю графиков, уведомления о сроках и напоминания, голоса в опросах "
            "и журнал действий. Восстановить их будет нельзя."
        )
        return
    try:
        result = db.purge_user(target.get("user_id"), target.get("username"))
    except sqlite3.Error:
        log.exception(
            "Ошибка БД в /delete_user от user_id=%s",
            message.from_user.id if message.from_user else None,
        )
        await message.answer(
            "Не удалось удалить данные из-за ошибки базы данных. Попробуй ещё раз чуть позже."
        )
        return
    display = result.get("display") or {}
    label = target_display_label(
        {
            "user_id": display.get("user_id") if display.get("user_id") is not None else target.get("user_id"),
            "username": display.get("username") or target.get("username"),
            "first_name": display.get("first_name") or target.get("first_name"),
        }
    )
    if not result.get("found"):
        await message.answer(
            f"{label} не найден(а) в данных бота — удалять нечего.\n"
            "Проверь @username или Telegram ID."
        )
        return
    deleted = result.get("deleted") or {}
    lines = [
        f"<b>Удалено безвозвратно:</b> {label}",
        "",
    ]
    table_labels = [
        ("members", "Запись участника"),
        ("exclusions", "Исключения"),
        ("excluded", "Старый список исключений"),
        ("schedules", "Графики"),
        ("schedule_history", "История графиков"),
        ("schedule_expiry_state", "Уведомления о сроках"),
        ("schedule_reminders", "Напоминания о графике"),
        ("poll_votes", "Голоса в опросах"),
        ("action_history", "Журнал действий"),
    ]
    for key, title in table_labels:
        count = int(deleted.get(key) or 0)
        if count:
            lines.append(f"• {title}: {count}")
    lines += [
        "",
        "Вся сохранённая информация об этом человеке удалена из базы. "
        "Если он снова появится в группе, бот создаст новую запись с нуля.",
    ]
    await message.answer("\n".join(lines))


@dp.message(Command("backup"))
async def cmd_backup(message: Message):
    if not await admin_only(message):
        return
    try:
        info = create_db_backup(db, reason="manual")
    except Exception:
        log.exception("Ошибка создания резервной копии по /backup")
        await message.answer(
            "Не удалось создать резервную копию базы. Проверь свободное место и попробуй ещё раз чуть позже."
        )
        return
    lines = [
        "<b>Резервная копия создана</b>",
        f"Файл: <code>{html.escape(info['filename'])}</code>",
        f"Размер: {format_bytes(info['size'])}",
        f"Папка: <code>{html.escape(info['dir'])}</code>",
        f"Копий в папке: {info['kept']} (хранятся последние {BACKUP_KEEP})",
        f"Автобэкап: каждый день в {BACKUP_HOUR:02d}:{BACKUP_MINUTE:02d} МСК",
    ]
    if info.get("removed"):
        lines.append(f"Удалено старых копий: {info['removed']}")
    await message.answer("\n".join(lines))


def _prune_purge_confirmations(now_ts: Optional[float] = None) -> None:
    current = now_ts if now_ts is not None else now_msk().timestamp()
    for token, pending in list(_purge_confirmations.items()):
        created = float(pending.get("created", 0))
        if current - created > PURGE_CONFIRM_TTL_SECONDS:
            _purge_confirmations.pop(token, None)


def _inactive_member_label(row: Any) -> str:
    label = format_member_name(
        row["first_name"],
        row["last_name"],
        row["username"],
        row["user_id"],
        with_username=True,
    )
    uid = row["user_id"]
    if uid is not None and f"ID {uid}" not in label:
        label = f"{label} — ID {uid}"
    return label


async def _start_cleanup_purge(message: Message) -> None:
    try:
        rows = db.list_inactive_members()
    except sqlite3.Error:
        log.exception("Cleanup purge: ошибка БД при чтении неактивных участников")
        await message.answer(
            "Не удалось прочитать список неактивных участников из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    eligible = []
    for row in rows:
        uid = row["user_id"]
        uname = normalize_username(row["username"]) if row["username"] else None
        if uid is None and not uname:
            continue
        eligible.append((row, (uid, uname)))
    skipped = len(rows) - len(eligible)
    if not eligible:
        text = "<b>Массовое удаление неактивных</b>\n\nНеактивных участников для удаления нет."
        if skipped:
            text += f"\nЗаписей без Telegram ID и username (удалить точечно нельзя): {skipped}."
        await message.answer(text)
        return

    _prune_purge_confirmations()
    token = uuid.uuid4().hex[:16]
    _purge_confirmations[token] = {
        "keys": [key for _, key in eligible],
        "actor_id": message.from_user.id if message.from_user else None,
        "chat_id": message.chat.id,
        "created": now_msk().timestamp(),
    }
    header = (
        "<b>Удалить неактивных участников безвозвратно?</b>\n\n"
        f"Найдено неактивных участников: <b>{len(eligible)}</b>\n"
        "Будут удалены их записи, графики, история графиков, уведомления о сроках, "
        "голоса и журнал действий. Активные участники не затрагиваются. "
        "После подтверждения восстановить данные будет нельзя.\n\n"
    )
    lines = [header]
    shown = 0
    used = len(header)
    for row, _ in eligible:
        line = f"• {html.escape(_inactive_member_label(row))}"
        if used + len(line) + 1 > 3300:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    if shown < len(eligible):
        lines.append(f"… и ещё {len(eligible) - shown} — они тоже будут удалены.")
    if skipped:
        lines.append(f"Пропущено записей без Telegram ID и username: {skipped}.")
    lines.append(f"\nПодтверди кнопкой ниже в течение {PURGE_CONFIRM_TTL_SECONDS // 60} минут.")
    await message.answer(
        "\n".join(lines),
        reply_markup=make_keyboard(
            [
                [
                    (
                        f"Удалить навсегда ({len(eligible)})",
                        f"cleanup:purge:confirm:{token}",
                    ),
                    ("Отмена", f"cleanup:purge:cancel:{token}"),
                ]
            ]
        ),
    )


async def _callback_admin_ok(callback: CallbackQuery) -> bool:
    message = callback.message
    chat = getattr(message, "chat", None) if message is not None else None
    chat_id = getattr(chat, "id", None)
    if chat_id not in (CHAT_ID, REPORT_CHAT_ID):
        await answer_callback(
            callback,
            "Эта команда работает только в основной или отчётной группе.",
            show_alert=True,
        )
        return False
    user = callback.from_user
    if user is None or getattr(user, "is_bot", False):
        return False
    if not await is_chat_admin(user.id, chat_id):
        await answer_callback(
            callback,
            "Эта команда доступна только администраторам этой группы.",
            show_alert=True,
        )
        return False
    return True


@dp.callback_query(F.data.startswith("cleanup:purge:cancel:"))
async def cb_cleanup_purge_cancel(callback: CallbackQuery):
    if not await _callback_admin_ok(callback):
        return
    token = (callback.data or "").rsplit(":", 1)[-1]
    _purge_confirmations.pop(token, None)
    await answer_callback(callback, "Удаление отменено.")
    await edit_callback_text(
        callback,
        "Удаление неактивных отменено. Данные не тронуты.",
        reply_markup=None,
    )


@dp.callback_query(F.data.startswith("cleanup:purge:confirm:"))
async def cb_cleanup_purge_confirm(callback: CallbackQuery):
    if not await _callback_admin_ok(callback):
        return
    token = (callback.data or "").rsplit(":", 1)[-1]
    pending = _purge_confirmations.pop(token, None)
    if (
        not pending
        or now_msk().timestamp() - float(pending.get("created", 0))
        > PURGE_CONFIRM_TTL_SECONDS
    ):
        await answer_callback(
            callback,
            "Кнопка уже неактивна: подтверждение истекло или удаление уже выполнено. "
            "Вызови /cleanup purge заново.",
            show_alert=True,
        )
        return
    lock_key = f"cleanup-purge:{token}"
    if not _try_lock_action(lock_key):
        await answer_callback(callback, "Удаление уже выполняется, подожди пару секунд.", show_alert=True)
        return
    try:
        backup_info = None
        backup_failed = False
        try:
            backup_info = create_db_backup(db, reason="before-purge")
        except Exception:
            backup_failed = True
            log.exception("Не удалось создать резервную копию перед /cleanup purge")
        try:
            result = db.purge_inactive_members(only_keys=set(pending.get("keys") or []))
        except sqlite3.Error:
            log.exception("Cleanup purge: ошибка БД при массовом удалении неактивных")
            await answer_callback(
                callback,
                "Не удалось удалить данные из-за ошибки базы данных. Попробуй ещё раз чуть позже.",
                show_alert=True,
            )
            return
        count = int(result.get("count") or 0)
        deleted = result.get("deleted") or {}
        lines = ["<b>Массовое удаление неактивных</b>", ""]
        if count:
            lines.append(f"Удалено участников: <b>{count}</b>")
            table_labels = [
                ("members", "Записи участников"),
                ("exclusions", "Исключения"),
                ("excluded", "Старый список исключений"),
                ("schedules", "Графики"),
                ("schedule_history", "История графиков"),
                ("schedule_expiry_state", "Уведомления о сроках"),
                ("schedule_reminders", "Напоминания о графике"),
                ("poll_votes", "Голоса в опросах"),
                ("action_history", "Журнал действий"),
            ]
            for key, title in table_labels:
                value = int(deleted.get(key) or 0)
                if value:
                    lines.append(f"• {title}: {value}")
        else:
            lines.append(
                "Никого не удалено: записи уже удалены или снова стали активными."
            )
        if backup_info:
            lines.append(
                "\nПеред удалением создана резервная копия: "
                f"<code>{html.escape(backup_info['filename'])}</code>"
            )
        elif backup_failed:
            lines.append(
                "\nРезервную копию перед удалением создать не удалось (подробности в логах)."
            )
        lines.append("Активные участники не затронуты.")
        await answer_callback(callback, f"Удалено: {count}" if count else "Удалять нечего")
        await edit_callback_text(callback, "\n".join(lines), reply_markup=None)
        log.info(
            "Массовое удаление неактивных: удалено=%d, исполнитель=%s",
            count,
            callback.from_user.id if callback.from_user else None,
        )
    finally:
        _release_action_lock(lock_key)


async def sync_membership_with_telegram(
    *,
    actor: Any = None,
    source: str = "cleanup",
    reason: str = "manual",
) -> dict:
    """Сверяет активных участников с составом основной группы через Telegram.

    Вышедшие и исключённые помечаются неактивными без удаления записи, графика
    и истории. Также убираются placeholder-ы без Telegram ID и устаревшие
    username-only исключения из legacy/seed. Ошибки Telegram не меняют статус
    конкретного участника, чтобы временный сбой не выкинул человека из отчёта.
    """
    members = db.list_members()
    checked = 0
    deactivated = 0
    placeholder_deactivated = 0
    removed_exclusions = 0
    errors = 0
    no_id = 0
    removed_labels: list[str] = []

    # 1. Стартовые записи без Telegram ID убираем из упоминаний (без физического удаления).
    try:
        archived = db.cleanup_placeholder_members(actor=actor)
        placeholder_deactivated = len(archived)
    except sqlite3.Error:
        errors += 1
        log.exception("Cleanup: ошибка БД при деактивации записей без Telegram ID")

    # 2. Устаревшие username-only исключения из legacy/seed без участника удаляем.
    try:
        ghosts = db.cleanup_ghost_exclusions()
        removed_exclusions = len(ghosts)
    except sqlite3.Error:
        errors += 1
        log.exception("Cleanup: ошибка БД при очистке устаревших исключений")

    # 3. Проверяем через Telegram участников с Telegram ID.
    details = (
        "Проверка /cleanup: участник не состоит в основной группе. "
        "Запись, график и история сохранены."
        if reason == "manual"
        else "Автоматическая сверка состава: участник не состоит в основной группе. "
        "Запись, график и история сохранены."
    )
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
            log.warning("Cleanup (%s): cannot check user id=%s: %s", reason, uid, redact_token(exc))
            continue
        if is_chat_member_active(chat_member):
            continue
        try:
            result = db.deactivate_member(
                uid,
                member["username"],
                member["first_name"],
                member["last_name"],
                source=source,
                action="member_leave",
                actor=actor,
                details=details,
            )
        except sqlite3.Error:
            errors += 1
            log.exception("Cleanup: ошибка БД при деактивации user_id=%s", uid)
            continue
        if result.get("changed"):
            deactivated += 1
            label = (
                f"@{member['username']}"
                if member["username"]
                else (member["first_name"] or str(uid))
            )
            removed_labels.append(label)

    return {
        "checked": checked,
        "deactivated": deactivated,
        "placeholder_deactivated": placeholder_deactivated,
        "removed_exclusions": removed_exclusions,
        "errors": errors,
        "no_id": no_id,
        "removed_labels": removed_labels,
    }


@dp.message(Command("cleanup"))
async def cmd_cleanup(message: Message, command: Optional[CommandObject] = None):
    if not await admin_only(message):
        return
    arg = ((command.args if command is not None else "") or "").strip().lower()
    if not arg and message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            arg = parts[1].strip().lower()
    if arg == "purge":
        await _start_cleanup_purge(message)
        return
    if arg:
        await message.answer(
            "Использование:\n"
            "/cleanup — проверить участников и отметить вышедших неактивными\n"
            "/cleanup purge — показать неактивных и удалить их данные после подтверждения"
        )
        return
    try:
        result = await sync_membership_with_telegram(
            actor=message.from_user, source="cleanup", reason="manual"
        )
    except sqlite3.Error:
        log.exception("Cleanup: ошибка БД при чтении участников")
        await message.answer(
            "Не удалось прочитать список участников из-за ошибки базы данных. Попробуй ещё раз чуть позже."
        )
        return
    checked = result["checked"]
    deactivated = result["deactivated"]
    placeholder_deactivated = result["placeholder_deactivated"]
    removed_exclusions = result["removed_exclusions"]
    errors = result["errors"]
    no_id = result["no_id"]
    removed_labels = [html.escape(label) for label in result["removed_labels"]]
    lines = [
        "<b>Проверка участников</b>",
        f"Проверено по Telegram ID: {checked}",
        f"Отмечено неактивными (вышли или исключены): {deactivated}",
    ]
    if removed_labels:
        lines.append(", ".join(removed_labels))
    lines.append(f"Убрано из упоминаний записей без Telegram ID: {placeholder_deactivated}")
    lines.append(f"Удалено устаревших исключений без участника: {removed_exclusions}")
    lines.append(f"Ошибок проверки: {errors}")
    if no_id:
        lines.append(
            f"Записей без Telegram ID: {no_id} — их нельзя проверить через Telegram, "
            "они убраны из активных упоминаний"
        )
    try:
        inactive_count = len(db.list_inactive_members())
    except sqlite3.Error:
        inactive_count = 0
    if inactive_count:
        lines.append(f"Неактивных участников в базе: {inactive_count}")
    lines.append(
        "Записи, графики и история не удаляются физически. "
        "Для полного удаления данных одного человека используй /delete_user @username или ID, "
        "а для всех неактивных — /cleanup purge."
    )
    await message.answer("\n".join(lines))


async def scheduled_membership_sync(reason: str = "scheduled") -> bool:
    """Ежедневная автоматическая сверка состава основной группы через Telegram."""
    if _membership_sync_lock.locked():
        log.info("Membership sync skipped (%s): already running", reason)
        return False
    async with _membership_sync_lock:
        try:
            date_key = today_key()
            if db.get_setting("last_membership_sync_date") == date_key:
                log.info(
                    "Membership sync skipped (%s): already done for %s",
                    reason,
                    date_key,
                )
                return False
            result = await sync_membership_with_telegram(
                source="membership_sync", reason=reason
            )
            db.set_setting("last_membership_sync_date", date_key)
            log.info(
                "Membership sync finished (%s): checked=%d deactivated=%d "
                "placeholders=%d ghost_exclusions=%d errors=%d no_id=%d",
                reason,
                result["checked"],
                result["deactivated"],
                result["placeholder_deactivated"],
                result["removed_exclusions"],
                result["errors"],
                result["no_id"],
            )
            return True
        except sqlite3.Error:
            log.exception("Ошибка БД при автоматической сверке состава")
        except Exception:
            log.exception("Не удалось выполнить автоматическую сверку состава")
        return False


async def startup_membership_sync_if_needed() -> bool:
    """Догоняет ежедневную сверку состава, если время прошло и сегодня её не было."""
    try:
        now = now_msk()
        scheduled = now.replace(
            hour=MEMBERSHIP_SYNC_HOUR,
            minute=MEMBERSHIP_SYNC_MINUTE,
            second=0,
            microsecond=0,
        )
        if now < scheduled:
            return False
        if db.get_setting("last_membership_sync_date") == today_key():
            return False
        return await scheduled_membership_sync(reason="startup")
    except sqlite3.Error:
        log.exception("Ошибка БД при стартовой проверке сверки состава")
        return False
    except Exception:
        log.exception("Ошибка стартовой проверки сверки состава")
        return False


@dp.message(Command("reminder_on"))
async def cmd_reminder_on(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("reminder_enabled", "1")
        hour, minute = db.get_reminder_time()
    except sqlite3.Error:
        log.exception("Ошибка БД в /reminder_on")
        await message.answer("Не удалось включить напоминания из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    reschedule_reminder_job()
    await message.answer(
        f"Автоматические напоминания включены. Время: {hour:02d}:{minute:02d} МСК."
    )


@dp.message(Command("reminder_off"))
async def cmd_reminder_off(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("reminder_enabled", "0")
    except sqlite3.Error:
        log.exception("Ошибка БД в /reminder_off")
        await message.answer("Не удалось выключить напоминания из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    await message.answer("Автоматические напоминания выключены.")


@dp.message(Command("reminder_status"))
async def cmd_reminder_status(message: Message):
    if not await admin_only(message):
        return
    try:
        hour, minute = db.get_reminder_time()
        enabled = db.reminder_enabled()
        run = db.get_run(today_key())
    except sqlite3.Error:
        log.exception("Ошибка БД в /reminder_status")
        await message.answer("Не удалось получить статус напоминаний из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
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
    try:
        db.set_setting("reminder_time", f"{hour:02d}:{minute:02d}")
    except sqlite3.Error:
        log.exception("Ошибка БД в /reminder_time")
        await message.answer("Не удалось изменить время напоминания из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    reschedule_reminder_job()
    await message.answer(f"Время напоминания изменено: {hour:02d}:{minute:02d} МСК.")
    await send_reminder_for_today(reason="time_change")


# ---------------------------------------------------------------------------
# Команды отчётов и истории (только администраторы основной/отчётной группы)
# ---------------------------------------------------------------------------

def _report_logic_text() -> str:
    return (
        "Логика автоотчёта: каждый день в заданное время бот публикует в отчётную группу "
        "отчёт на завтра — то же самое, что /schedule_report завтра: графики на завтра, "
        "блок «Без графика» на завтра и результаты сегодняшнего опроса, если он уже "
        "опубликован (включая список не проголосовавших). Если участник проголосовал "
        "за отсутствие («Беру выходной», «Не смогу быть» и т.п.), его график на эту дату "
        "скрывается, а сам он не попадает в «Без графика». Если сегодня автоотчёт уже "
        "отправлялся, повторно он не уйдёт."
    )


@dp.message(Command("report_on"))
async def cmd_report_on(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("report_enabled", "1")
        hour, minute = db.get_report_time()
    except sqlite3.Error:
        log.exception("Ошибка БД в /report_on")
        await message.answer(
            "Не удалось включить автоотчёт из-за ошибки базы данных. Попробуй ещё раз чуть позже."
        )
        return
    reschedule_report_job()
    await message.answer(
        "Автоотчёт включён.\n"
        f"Время: <b>{hour:02d}:{minute:02d} МСК</b>\n"
        f"Куда: отчётная группа <code>{REPORT_CHAT_ID}</code>\n\n"
        + _report_logic_text()
    )
    try:
        await startup_report_if_needed()
    except Exception:
        log.exception("Ошибка отправки автоотчёта после /report_on")


@dp.message(Command("report_off"))
async def cmd_report_off(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("report_enabled", "0")
    except sqlite3.Error:
        log.exception("Ошибка БД в /report_off")
        await message.answer(
            "Не удалось выключить автоотчёт из-за ошибки базы данных. Попробуй ещё раз чуть позже."
        )
        return
    await message.answer(
        "Автоотчёт выключен. Ручной /schedule_report продолжает работать."
    )


@dp.message(Command("report_time"))
async def cmd_report_time(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    parsed = parse_hhmm(command.args or "")
    if not parsed:
        try:
            hour, minute = db.get_report_time()
        except sqlite3.Error:
            hour, minute = REPORT_HOUR_DEFAULT, REPORT_MINUTE_DEFAULT
        await message.answer(
            "Использование: /report_time HH:MM\n"
            f"Например: /report_time 16:30\nСейчас: {hour:02d}:{minute:02d} МСК"
        )
        return
    hour, minute = parsed
    try:
        db.set_setting("report_time", f"{hour:02d}:{minute:02d}")
    except sqlite3.Error:
        log.exception("Ошибка БД в /report_time")
        await message.answer(
            "Не удалось изменить время автоотчёта из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    reschedule_report_job()
    await message.answer(
        f"Время автоотчёта изменено: <b>{hour:02d}:{minute:02d} МСК</b>.\n\n"
        + _report_logic_text()
    )
    try:
        await startup_report_if_needed()
    except Exception:
        log.exception("Ошибка отправки автоотчёта после /report_time")


@dp.message(Command("report_status"))
async def cmd_report_status(message: Message):
    if not await admin_only(message):
        return
    try:
        enabled = db.report_enabled()
        hour, minute = db.get_report_time()
        last_date = db.get_setting("last_auto_report_date")
    except sqlite3.Error:
        log.exception("Ошибка БД в /report_status")
        await message.answer(
            "Не удалось получить статус автоотчёта из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    today = today_key()
    if not enabled:
        today_line = "сегодня автоотчёт не отправится (выключен)"
    elif last_date == today:
        today_line = "сегодня автоотчёт уже отправлен"
    else:
        now = now_msk()
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= scheduled:
            today_line = (
                "сегодня ещё не отправлен — отправится при включении/изменении "
                "времени или перезапуске"
            )
        else:
            today_line = f"сегодня ожидается в {hour:02d}:{minute:02d} МСК"
    await message.answer(
        "<b>Автоотчёт по расписанию</b>\n"
        f"Статус: <b>{'включён' if enabled else 'выключен'}</b>\n"
        f"Время: <b>{hour:02d}:{minute:02d} МСК</b>\n"
        "Цель отчёта: <b>завтра</b>\n"
        f"Отчётная группа: <code>{REPORT_CHAT_ID}</code>\n"
        f"Сегодня: {today_line}\n\n"
        + _report_logic_text()
    )


@dp.message(Command("schedule_report"))
async def cmd_schedule_report(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    target_date, error = parse_report_date(command.args or "")
    if error or target_date is None:
        await message.answer(html.escape(error or "Не удалось понять дату."))
        return
    try:
        chunks = build_schedule_report(db, target_date)
    except sqlite3.Error:
        log.exception("Ошибка БД при формировании отчёта на %s", target_date.isoformat())
        await message.answer("Не удалось сформировать отчёт из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    try:
        for chunk in chunks:
            await bot.send_message(
                REPORT_CHAT_ID,
                chunk,
                disable_web_page_preview=True,
            )
    except TelegramForbiddenError as exc:
        log.warning(
            "Отчёт по графикам не отправлен в REPORT_CHAT_ID=%s: нет доступа (%s)",
            REPORT_CHAT_ID,
            redact_token(exc),
        )
        await message.answer(
            "Не удалось отправить отчёт в отчётную группу: у бота нет доступа к ней. "
            "Проверь REPORT_CHAT_ID и права бота в отчётной группе."
        )
        return
    except TelegramBadRequest as exc:
        log.warning(
            "Отчёт по графикам не отправлен в REPORT_CHAT_ID=%s: %s",
            REPORT_CHAT_ID,
            redact_token(exc),
        )
        await message.answer(
            "Не удалось отправить отчёт в отчётную группу: чат не найден или бот удалён из него. "
            f"Проверь REPORT_CHAT_ID (<code>{REPORT_CHAT_ID}</code>) и права бота."
        )
        return
    except TelegramAPIError as exc:
        log.warning(
            "Временная ошибка Telegram при отправке отчёта в REPORT_CHAT_ID=%s: %s",
            REPORT_CHAT_ID,
            redact_token(exc),
        )
        await message.answer(
            "Telegram временно недоступен, отчёт не отправлен. Попробуй ещё раз чуть позже."
        )
        return

    log.info(
        "Schedule report sent: date=%s chunks=%d by=%s",
        target_date.isoformat(),
        len(chunks),
        message.from_user.id if message.from_user else None,
    )
    if message.chat.id != REPORT_CHAT_ID:
        await message.answer(
            f"Отчёт по графикам и опросу на {format_date_ru(target_date)} отправлен в отчётную группу."
        )


def _schedule_reminder_text(target_date: date) -> str:
    return (
        f"Привет! У тебя пока нет графика на {format_date_ru(target_date)}.\n\n"
        "Пожалуйста, открой этот чат со мной, нажми /start и отправь график. "
        "Например:\n"
        f"{format_date_ru(target_date)} до 22:00\n"
        "Причина: ...\n\n"
        "Если причина не указана — ничего страшного, просто напиши время."
    )


def _schedule_remind_logic_text() -> str:
    return (
        "Логика автонапоминания: каждый день в заданное время бот проверяет активных "
        "неисключённых участников с Telegram ID, у которых нет графика на завтра, "
        "и присылает им напоминание в ЛС. Проголосовавшие за отсутствие "
        "(«Беру выходной», «Не смогу быть» и т.п.) напоминание не получают. "
        "Повторно одному человеку на одну дату напоминание не отправляется; "
        "заблокировавшие бота не получают спам."
    )


async def _send_schedule_reminders_locked(target_date: date, reason: str = "manual") -> dict:
    """Рассылает напоминания без графика. Вызывать под _schedule_remind_lock."""
    members = _no_schedule_members(db, target_date)
    reminder_text = _schedule_reminder_text(target_date)
    sent = blocked = failed = already = 0
    target_key = target_date.isoformat()
    for member in members:
        uid = member["user_id"]
        if uid is None:
            continue
        try:
            claimed = db.claim_schedule_reminder(uid, target_key)
        except sqlite3.Error:
            log.exception("Ошибка БД при фиксации напоминания о графике user_id=%s", uid)
            failed += 1
            continue
        if not claimed:
            already += 1
            continue
        try:
            await bot.send_message(uid, reminder_text, reply_markup=menu_keyboard())
        except TelegramForbiddenError as exc:
            log.warning(
                "Напоминание о графике не доставлено user_id=%s: %s",
                uid,
                redact_token(exc),
            )
            try:
                db.finish_schedule_reminder(uid, target_key, "blocked")
            except sqlite3.Error:
                log.exception("Не удалось сохранить статус напоминания user_id=%s", uid)
            blocked += 1
        except TelegramBadRequest as exc:
            log.warning(
                "Напоминание о графике не доставлено user_id=%s: %s",
                uid,
                redact_token(exc),
            )
            try:
                db.finish_schedule_reminder(uid, target_key, "blocked")
            except sqlite3.Error:
                log.exception("Не удалось сохранить статус напоминания user_id=%s", uid)
            blocked += 1
        except Exception as exc:
            log.warning(
                "Временная ошибка отправки напоминания о графике user_id=%s: %s",
                uid,
                redact_token(exc),
            )
            try:
                db.release_schedule_reminder(uid, target_key)
            except sqlite3.Error:
                log.exception("Не удалось снять блокировку напоминания user_id=%s", uid)
            failed += 1
        else:
            try:
                db.finish_schedule_reminder(uid, target_key, "sent")
            except sqlite3.Error:
                log.exception("Не удалось сохранить статус напоминания user_id=%s", uid)
            sent += 1
    log.info(
        "Schedule reminders for %s (%s): total=%d sent=%d already=%d blocked=%d failed=%d",
        target_date.isoformat(),
        reason,
        len(members),
        sent,
        already,
        blocked,
        failed,
    )
    return {
        "total": len(members),
        "sent": sent,
        "blocked": blocked,
        "failed": failed,
        "already": already,
    }


async def scheduled_schedule_remind(reason: str = "scheduled") -> bool:
    """Ежедневное автонапоминание о графике на завтра."""
    if _schedule_remind_lock.locked():
        log.info("Auto schedule reminder skipped (%s): already running", reason)
        return False
    async with _schedule_remind_lock:
        try:
            if not db.schedule_remind_enabled():
                log.info("Auto schedule reminder skipped (%s): disabled", reason)
                return False
            date_key = today_key()
            if db.get_setting("last_auto_schedule_remind_date") == date_key:
                log.info(
                    "Auto schedule reminder skipped (%s): already done for %s",
                    reason,
                    date_key,
                )
                return False
            target_date = today_msk() + timedelta(days=1)
            stats = await _send_schedule_reminders_locked(target_date, reason=reason)
            if stats["failed"] == 0:
                db.set_setting("last_auto_schedule_remind_date", date_key)
            else:
                log.warning(
                    "Auto schedule reminder for %s had %d failed sends; "
                    "will retry on next startup/time change",
                    date_key,
                    stats["failed"],
                )
            log.info(
                "Auto schedule reminder finished (%s): date=%s total=%d sent=%d "
                "already=%d blocked=%d failed=%d",
                reason,
                target_date.isoformat(),
                stats["total"],
                stats["sent"],
                stats["already"],
                stats["blocked"],
                stats["failed"],
            )
            return True
        except sqlite3.Error:
            log.exception("Ошибка БД при автонапоминании о графике")
        except Exception:
            log.exception("Не удалось выполнить автонапоминание о графике")
        return False


def reschedule_schedule_remind_job():
    if scheduler is None:
        return
    try:
        hour, minute = db.get_schedule_remind_time()
    except sqlite3.Error:
        log.exception(
            "Не удалось перепланировать автонапоминание о графике: ошибка чтения времени из БД"
        )
        return
    scheduler.add_job(
        scheduled_schedule_remind,
        CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE),
        id="daily_schedule_remind",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


async def startup_schedule_remind_if_needed() -> bool:
    """Догоняет автонапоминание о графике, если включено, время прошло и сегодня не было."""
    try:
        if not db.schedule_remind_enabled():
            return False
        hour, minute = db.get_schedule_remind_time()
        now = now_msk()
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < scheduled:
            return False
        if db.get_setting("last_auto_schedule_remind_date") == today_key():
            return False
        return await scheduled_schedule_remind(reason="startup")
    except sqlite3.Error:
        log.exception("Ошибка БД при стартовой проверке автонапоминания о графике")
        return False
    except Exception:
        log.exception("Ошибка стартовой проверки автонапоминания о графике")
        return False


@dp.message(Command("schedule_remind"))
async def cmd_schedule_remind(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    target_date, error = parse_remind_date(command.args or "")
    if error or target_date is None:
        await message.answer(html.escape(error or "Не удалось понять дату."))
        return
    try:
        async with _schedule_remind_lock:
            stats = await _send_schedule_reminders_locked(target_date, reason="manual")
    except sqlite3.Error:
        log.exception("Ошибка БД при поиске участников без графика на %s", target_date.isoformat())
        await message.answer(
            "Не удалось получить список участников без графика из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    if stats["total"] == 0:
        await message.answer(
            f"У всех активных участников уже есть график на {format_date_ru(target_date)} — "
            "напоминать некому."
        )
        return
    lines = [
        f"<b>Напоминания о графике на {format_date_ru(target_date)}</b>",
        f"Без графика: <b>{stats['total']}</b>",
        f"Отправлено в ЛС: <b>{stats['sent']}</b>",
        f"Не доставлено (заблокировали бота / нет диалога): <b>{stats['blocked']}</b>",
    ]
    if stats["already"]:
        lines.append(
            f"Повторно не отправляли (уже была попытка в этот день): <b>{stats['already']}</b>"
        )
    if stats["failed"]:
        lines.append(
            f"Ошибок отправки: <b>{stats['failed']}</b> (можно повторить позже)"
        )
    if stats["blocked"]:
        lines.append(
            "У недоступных участников бот не может открыть диалог первым — "
            "им нужно самим нажать /start в ЛС с ботом."
        )
    await message.answer("\n".join(lines))


@dp.message(Command("schedule_remind_on"))
async def cmd_schedule_remind_on(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("schedule_remind_enabled", "1")
        hour, minute = db.get_schedule_remind_time()
    except sqlite3.Error:
        log.exception("Ошибка БД в /schedule_remind_on")
        await message.answer(
            "Не удалось включить автонапоминание о графике из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    reschedule_schedule_remind_job()
    await message.answer(
        "Автонапоминание о графике включено.\n"
        f"Время: <b>{hour:02d}:{minute:02d} МСК</b>\n"
        "Цель: <b>завтра</b>\n\n"
        + _schedule_remind_logic_text()
    )
    try:
        await startup_schedule_remind_if_needed()
    except Exception:
        log.exception("Ошибка отправки автонапоминания о графике после /schedule_remind_on")


@dp.message(Command("schedule_remind_off"))
async def cmd_schedule_remind_off(message: Message):
    if not await admin_only(message):
        return
    try:
        db.set_setting("schedule_remind_enabled", "0")
    except sqlite3.Error:
        log.exception("Ошибка БД в /schedule_remind_off")
        await message.answer(
            "Не удалось выключить автонапоминание о графике из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    await message.answer(
        "Автонапоминание о графике выключено. Ручной /schedule_remind продолжает работать."
    )


@dp.message(Command("schedule_remind_time"))
async def cmd_schedule_remind_time(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    parsed = parse_hhmm(command.args or "")
    if not parsed:
        try:
            hour, minute = db.get_schedule_remind_time()
        except sqlite3.Error:
            hour, minute = (
                SCHEDULE_REMINDER_HOUR_DEFAULT,
                SCHEDULE_REMINDER_MINUTE_DEFAULT,
            )
        await message.answer(
            "Использование: /schedule_remind_time HH:MM\n"
            f"Например: /schedule_remind_time 12:00\n"
            f"Сейчас: {hour:02d}:{minute:02d} МСК"
        )
        return
    hour, minute = parsed
    try:
        db.set_setting("schedule_remind_time", f"{hour:02d}:{minute:02d}")
    except sqlite3.Error:
        log.exception("Ошибка БД в /schedule_remind_time")
        await message.answer(
            "Не удалось изменить время автонапоминания о графике из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    reschedule_schedule_remind_job()
    await message.answer(
        f"Время автонапоминания о графике изменено: <b>{hour:02d}:{minute:02d} МСК</b>.\n\n"
        + _schedule_remind_logic_text()
    )
    try:
        await startup_schedule_remind_if_needed()
    except Exception:
        log.exception("Ошибка отправки автонапоминания о графике после /schedule_remind_time")


@dp.message(Command("schedule_remind_status"))
async def cmd_schedule_remind_status(message: Message):
    if not await admin_only(message):
        return
    try:
        enabled = db.schedule_remind_enabled()
        hour, minute = db.get_schedule_remind_time()
        last_date = db.get_setting("last_auto_schedule_remind_date")
    except sqlite3.Error:
        log.exception("Ошибка БД в /schedule_remind_status")
        await message.answer(
            "Не удалось получить статус автонапоминания о графике из-за ошибки базы данных. "
            "Попробуй ещё раз чуть позже."
        )
        return
    today = today_key()
    if not enabled:
        today_line = "сегодня автонапоминание не отправится (выключено)"
    elif last_date == today:
        today_line = "сегодня автонапоминание уже отработало"
    else:
        now = now_msk()
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= scheduled:
            today_line = (
                "сегодня ещё не отправлялось — отправится при включении/изменении "
                "времени или перезапуске"
            )
        else:
            today_line = f"сегодня ожидается в {hour:02d}:{minute:02d} МСК"
    await message.answer(
        "<b>Автонапоминание о графике</b>\n"
        f"Статус: <b>{'включено' if enabled else 'выключено'}</b>\n"
        f"Время: <b>{hour:02d}:{minute:02d} МСК</b>\n"
        "Цель: <b>завтра</b>\n"
        f"Сегодня: {today_line}\n\n"
        + _schedule_remind_logic_text()
    )


@dp.message(Command("stats"))
async def cmd_stats(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    limit, error = parse_stats_limit(command.args or "")
    if error:
        await message.answer(html.escape(error))
        return
    try:
        messages = build_statistics_text(db, limit)
    except sqlite3.Error:
        log.exception("Ошибка БД в /stats")
        await message.answer(
            "Не удалось собрать статистику из-за ошибки базы данных. Попробуй ещё раз чуть позже."
        )
        return
    for text in messages:
        await message.answer(text, disable_web_page_preview=True)


EXPORT_USAGE = (
    "Использование:\n"
    "/export votes — CSV со всеми голосами и пропусками\n"
    "/export report — CSV отчёта на сегодня\n"
    "/export report завтра — CSV отчёта на завтра\n"
    "/export report 28.12.2026 — CSV отчёта на дату"
)


@dp.message(Command("export"))
async def cmd_export(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    parts = (command.args or "").strip().split()
    if not parts:
        await message.answer(html.escape(EXPORT_USAGE))
        return
    kind = parts[0].lower()
    if kind in ("votes", "голоса"):
        if len(parts) != 1:
            await message.answer(html.escape(EXPORT_USAGE))
            return
        try:
            data = build_votes_csv(db)
            poll_count = len(db.list_poll_runs())
        except sqlite3.Error:
            log.exception("Ошибка БД при экспорте голосов")
            await message.answer(
                "Не удалось подготовить CSV из-за ошибки базы данных. Попробуй ещё раз чуть позже."
            )
            return
        filename = f"imperium_votes_{now_msk().strftime('%Y%m%d-%H%M%S')}.csv"
        caption = (
            "📄 <b>CSV: голоса и пропуски</b>\n"
            f"Опросов: <b>{poll_count}</b>. В таблице отмечены активность и исключения участников."
        )
    elif kind in ("report", "отчёт", "отчет"):
        target_date, error = parse_report_date(" ".join(parts[1:]))
        if error or target_date is None:
            await message.answer(html.escape(EXPORT_USAGE))
            return
        try:
            data = build_report_csv(db, target_date)
        except sqlite3.Error:
            log.exception("Ошибка БД при экспорте отчёта на %s", target_date.isoformat())
            await message.answer(
                "Не удалось подготовить CSV из-за ошибки базы данных. Попробуй ещё раз чуть позже."
            )
            return
        filename = f"imperium_report_{target_date.isoformat()}.csv"
        caption = f"📄 <b>CSV отчёта на {format_date_ru(target_date)}</b>"
    else:
        await message.answer(html.escape(EXPORT_USAGE))
        return

    try:
        document = BufferedInputFile(data, filename=filename)
        await bot.send_document(message.chat.id, document, caption=caption)
    except TelegramAPIError as exc:
        log.warning("Не удалось отправить CSV-файл: %s", redact_token(exc))
        await message.answer(
            "Не удалось отправить CSV-файл в Telegram. Попробуй ещё раз чуть позже."
        )
        return
    log.info(
        "CSV export sent: kind=%s filename=%s bytes=%d by=%s",
        kind,
        filename,
        len(data),
        message.from_user.id if message.from_user else None,
    )


@dp.message(Command("history"))
async def cmd_history(message: Message, command: CommandObject):
    if not await admin_only(message):
        return
    limit, user_id, username, error = parse_history_args(command.args or "")
    if error:
        await message.answer(html.escape(error))
        return
    if username:
        try:
            member = db.get_member_by_username(username)
        except sqlite3.Error:
            log.exception("Ошибка БД в /history")
            await message.answer("Не удалось прочитать историю из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
            return
        if member is not None and member["user_id"] is not None:
            user_id = member["user_id"]
    try:
        rows = db.get_action_history(limit=limit, user_id=user_id, username=username)
    except sqlite3.Error:
        log.exception("Ошибка БД в /history")
        await message.answer("Не удалось прочитать историю из-за ошибки базы данных. Попробуй ещё раз чуть позже.")
        return
    await message.answer(format_history_text(rows))


# ---------------------------------------------------------------------------
# Обработчики состояний личного кабинета (регистрируются после команд)
# ---------------------------------------------------------------------------

@dp.message(ScheduleFlow.waiting_schedule, F.chat.type == ChatType.PRIVATE, F.text)
async def state_waiting_schedule(message: Message, state: FSMContext):
    await handle_schedule_text_input(message, state)


@dp.message(ScheduleFlow.waiting_discord, F.chat.type == ChatType.PRIVATE, F.text)
async def state_waiting_discord(message: Message, state: FSMContext):
    await handle_discord_text_input(message, state)


@dp.message(ScheduleFlow.waiting_extend_days, F.chat.type == ChatType.PRIVATE, F.text)
async def state_waiting_extend_days(message: Message, state: FSMContext):
    await handle_extend_days_input(message, state)


# ---------------------------------------------------------------------------
# Участники, голосования и личные сообщения вне состояния
# ---------------------------------------------------------------------------

@dp.message(F.chat.id == CHAT_ID)
async def on_group_message(message: Message):
    if message.chat.id != CHAT_ID:
        return
    user = message.from_user
    if user and not user.is_bot:
        try:
            member = db.get_member(user.id)
            if member is not None and not member["active"]:
                # События выхода и старое сообщение могут прийти одновременно.
                # Не возвращаем в отчёты ушедшего участника по устаревшему апдейту:
                # сначала сверяемся с актуальным составом группы.
                confirmed = await _member_is_in_main_group(user.id)
                if confirmed is not True:
                    db.sync_profile(
                        user.id,
                        user.username,
                        user.first_name,
                        getattr(user, "last_name", None),
                    )
                    log.info(
                        "Group message ignored for inactive user_id=%s (member=%s)",
                        user.id,
                        confirmed,
                    )
                    return
            db.register_telegram_user(
                user.id,
                user.username,
                user.first_name,
                getattr(user, "last_name", None),
                make_active=True,
                source="group_message",
            )
        except sqlite3.Error:
            log.exception("Ошибка БД при обновлении участника из сообщения user_id=%s", user.id)


@dp.poll_answer()
async def on_poll_answer(answer: PollAnswer):
    user = answer.user
    if not user or user.is_bot:
        return
    try:
        member = db.get_member(user.id)
        make_active = True
        if member is not None and not member["active"]:
            confirmed = await _member_is_in_main_group(user.id)
            make_active = confirmed is True
        if make_active:
            db.register_telegram_user(
                user.id,
                user.username,
                user.first_name,
                getattr(user, "last_name", None),
                make_active=True,
                source="poll_answer",
            )
        else:
            # Голос всё равно сохраняем, но ушедшего участника не реактивируем.
            db.sync_profile(
                user.id,
                user.username,
                user.first_name,
                getattr(user, "last_name", None),
            )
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
    except sqlite3.Error:
        log.exception("Ошибка БД при обработке голосования poll=%s user=%s", answer.poll_id, user.id)
    log.info("Poll answer: poll=%s user=%s options=%s", answer.poll_id, user.id, answer.option_ids)


@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    if event.chat.id != CHAT_ID:
        return
    user = event.new_chat_member.user
    if user is None or user.is_bot:
        return
    if is_chat_member_active(event.new_chat_member):
        try:
            result = db.register_telegram_user(
                user.id,
                user.username,
                user.first_name,
                getattr(user, "last_name", None),
                make_active=True,
                source="chat_member",
            )
        except sqlite3.Error:
            log.exception("Ошибка БД при вступлении/возврате user_id=%s", user.id)
            return
        log.info(
            "Member joined/returned: id=%s username=%s status=%s",
            user.id,
            user.username,
            result.get("status"),
        )
    else:
        try:
            result = db.deactivate_member(
                user.id,
                user.username,
                user.first_name,
                getattr(user, "last_name", None),
                source="chat_member",
                action="member_leave",
                actor=event.from_user,
            )
        except sqlite3.Error:
            log.exception("Ошибка БД при выходе участника user_id=%s", user.id)
            return
        log.info(
            "Member left/removed: id=%s username=%s status=%s",
            user.id,
            user.username,
            result.get("status"),
        )


@dp.message(F.chat.type == ChatType.PRIVATE, F.text)
async def on_private_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    current_state = await state.get_state()
    if current_state == ScheduleFlow.waiting_confirm.state:
        if looks_like_schedule(text):
            await handle_schedule_text_input(message, state)
            return
        data = await state.get_data()
        nonce = data.get("pending_nonce")
        if nonce:
            await message.answer(
                "Нажми «Всё верно» для сохранения графика или «Исправить», "
                "чтобы отправить другой текст.",
                reply_markup=confirm_keyboard(nonce),
            )
            return
    if text.startswith("/"):
        await message.answer(
            "Неизвестная команда. Открой /start — там личный кабинет графика с кнопками."
        )
        return
    if looks_like_schedule(text):
        await handle_schedule_text_input(message, state)
        return
    await message.answer(
        "Не понял сообщение. Открой /start — там личный кабинет графика с кнопками "
        "«Отправить график», «Текущая информация», «Продлить график» и «Инструкция».",
        reply_markup=menu_keyboard(),
    )


@dp.message(F.chat.type == ChatType.PRIVATE)
async def on_private_other(message: Message, state: FSMContext):
    if message.text is not None:
        return
    await message.answer(
        "Я понимаю только текст. Отправь график текстом или открой /start.",
        reply_markup=menu_keyboard(),
    )


# ---------------------------------------------------------------------------
# Глобальная обработка ошибок
# ---------------------------------------------------------------------------

async def on_error(event: ErrorEvent):
    try:
        log.error(
            "Необработанная ошибка update_id=%s: %s",
            event.update_id,
            redact_token(event.exception),
            exc_info=event.exception,
        )
    except Exception:
        pass
    update = event.update
    try:
        if update.callback_query is not None:
            callback = update.callback_query
            chat = callback.message.chat if callback.message is not None else None
            if chat is None or chat.type == ChatType.PRIVATE:
                await answer_callback(
                    callback,
                    "Произошла ошибка. Попробуй ещё раз чуть позже.",
                    show_alert=True,
                )
        elif update.message is not None:
            message = update.message
            if message.chat.type == ChatType.PRIVATE:
                await message.answer(
                    "Произошла ошибка. Попробуй ещё раз чуть позже. Если не помогает — открой /start."
                )
            elif message.chat.id in (CHAT_ID, REPORT_CHAT_ID):
                await message.answer(
                    "Не удалось выполнить действие из-за технической ошибки. Попробуй ещё раз чуть позже."
                )
    except Exception:
        log.warning("Не удалось отправить пользователю сообщение об ошибке")


dp.errors.register(on_error)


# ---------------------------------------------------------------------------
# Планировщик и запуск
# ---------------------------------------------------------------------------

async def scheduled_expiry_check():
    await notify_expired_schedules(reason="scheduled")


async def startup_report_if_needed() -> bool:
    """Догоняет автоотчёт (на завтра), если включён, время прошло и сегодня не отправляли."""
    try:
        if not db.report_enabled():
            return False
        hour, minute = db.get_report_time()
        now = now_msk()
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < scheduled:
            return False
        if db.get_setting("last_auto_report_date") == today_key():
            return False
        return await scheduled_report(reason="startup")
    except sqlite3.Error:
        log.exception("Ошибка БД при стартовой проверке автоотчёта")
        return False
    except Exception:
        log.exception("Ошибка стартовой проверки автоотчёта")
        return False


async def scheduled_backup():
    try:
        info = create_db_backup(db, reason="auto")
        log.info(
            "Автобэкап базы: %s (%s), копий в папке: %d, удалено старых: %d",
            info["filename"],
            format_bytes(info["size"]),
            info["kept"],
            info["removed"],
        )
    except Exception:
        log.exception("Ошибка автобэкапа базы данных")


async def startup_backup_if_needed():
    """Создаёт стартовую копию, если свежего бэкапа нет (реже раза в ~20 часов)."""
    try:
        backups = list_db_backups(db)
        if backups:
            latest = datetime.fromtimestamp(backups[0].stat().st_mtime, tz=TIMEZONE)
            if now_msk() - latest < timedelta(hours=20):
                return None
        info = create_db_backup(db, reason="startup")
        log.info(
            "Стартовый автобэкап базы: %s (%s)",
            info["filename"],
            format_bytes(info["size"]),
        )
        return info
    except Exception:
        log.exception("Ошибка стартового автобэкапа базы данных")
        return None


def add_scheduler_jobs(sched: AsyncIOScheduler):
    """Регистрирует все задания с replace_existing, чтобы исключить дубли."""
    sched.add_job(
        scheduled_poll,
        CronTrigger(hour=POLL_HOUR, minute=POLL_MINUTE, timezone=TIMEZONE),
        id="daily_poll",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    hour, minute = db.get_reminder_time()
    sched.add_job(
        scheduled_reminder,
        CronTrigger(hour=hour, minute=minute, timezone=TIMEZONE),
        id="daily_reminder",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    schedule_remind_hour, schedule_remind_minute = db.get_schedule_remind_time()
    sched.add_job(
        scheduled_schedule_remind,
        CronTrigger(
            hour=schedule_remind_hour,
            minute=schedule_remind_minute,
            timezone=TIMEZONE,
        ),
        id="daily_schedule_remind",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    sched.add_job(
        scheduled_membership_sync,
        CronTrigger(
            hour=MEMBERSHIP_SYNC_HOUR,
            minute=MEMBERSHIP_SYNC_MINUTE,
            timezone=TIMEZONE,
        ),
        id="daily_membership_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    sched.add_job(
        scheduled_expiry_check,
        CronTrigger(hour=0, minute=0, second=5, timezone=TIMEZONE),
        id="schedule_expiry",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    report_hour, report_minute = db.get_report_time()
    sched.add_job(
        scheduled_report,
        CronTrigger(hour=report_hour, minute=report_minute, timezone=TIMEZONE),
        id="daily_report",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    sched.add_job(
        scheduled_backup,
        CronTrigger(hour=BACKUP_HOUR, minute=BACKUP_MINUTE, timezone=TIMEZONE),
        id="daily_backup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


async def main():
    global scheduler
    commands = [
        BotCommand(command="start", description="Личный кабинет графика (в ЛС)"),
        BotCommand(command="help", description="Справка по командам"),
        BotCommand(command="cancel", description="Отменить действие в личном кабинете"),
        BotCommand(command="schedule_report", description="Отчёт по графикам и опросу в отчётную группу"),
        BotCommand(command="schedule_remind", description="Напомнить в ЛС тем, у кого нет графика"),
        BotCommand(command="schedule_remind_on", description="Включить автонапоминание о графике на завтра"),
        BotCommand(command="schedule_remind_off", description="Выключить автонапоминание о графике"),
        BotCommand(command="schedule_remind_time", description="Время автонапоминания о графике (HH:MM)"),
        BotCommand(command="schedule_remind_status", description="Статус автонапоминания о графике"),
        BotCommand(command="report_on", description="Включить ежедневный автоотчёт на завтра"),
        BotCommand(command="report_off", description="Выключить ежедневный автоотчёт"),
        BotCommand(command="report_time", description="Время автоотчёта на завтра (HH:MM)"),
        BotCommand(command="report_status", description="Статус автоотчёта"),
        BotCommand(command="stats", description="Статистика голосов, пропусков и активности"),
        BotCommand(command="export", description="CSV-выгрузка голосов или отчёта"),
        BotCommand(command="history", description="Журнал действий (для администраторов)"),
        BotCommand(command="now", description="Опубликовать опрос сейчас"),
        BotCommand(command="skip", description="Пропустить сегодняшний опрос"),
        BotCommand(command="edit", description="Изменить или сбросить опрос"),
        BotCommand(command="exclude", description="Не упоминать участника и не включать в отчёты"),
        BotCommand(command="include", description="Снова учитывать участника"),
        BotCommand(command="excluded", description="Показать список исключений"),
        BotCommand(command="forget", description="Убрать участника из списка упоминаний"),
        BotCommand(command="delete_user", description="Навсегда удалить все данные участника"),
        BotCommand(command="cleanup", description="Проверить участников; purge — удалить неактивных"),
        BotCommand(command="backup", description="Создать резервную копию базы данных"),
        BotCommand(command="members", description="Показать размер списка участников"),
        BotCommand(command="reminder_on", description="Включить напоминания о голосовании"),
        BotCommand(command="reminder_off", description="Выключить напоминания о голосовании"),
        BotCommand(command="reminder_status", description="Показать состояние напоминаний"),
        BotCommand(command="reminder_time", description="Изменить время напоминания (HH:MM)"),
        BotCommand(command="preview", description="Показать будущий опрос"),
        BotCommand(command="status", description="Показать настройки и расписание"),
        BotCommand(command="test", description="Прислать тестовое упоминание"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as exc:
        log.warning("Не удалось обновить список команд у Telegram: %s", redact_token(exc))

    # Стартовая очистка: placeholder-ы без Telegram ID не должны попадать в упоминания,
    # а устаревшие legacy/seed-исключения — висеть в /excluded.
    try:
        archived = db.cleanup_placeholder_members()
        ghosts = db.cleanup_ghost_exclusions()
        if archived or ghosts:
            log.info(
                "Стартовая очистка: убрано из упоминаний записей без Telegram ID — %d, "
                "удалено устаревших исключений — %d",
                len(archived),
                len(ghosts),
            )
    except sqlite3.Error:
        log.exception("Ошибка стартовой очистки записей без Telegram ID и устаревших исключений")

    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    add_scheduler_jobs(scheduler)
    hour, minute = db.get_reminder_time()
    scheduler.start()
    log.info("Bot started. Daily poll at %02d:%02d Europe/Moscow", POLL_HOUR, POLL_MINUTE)
    log.info(
        "Reminders: enabled=%s, time=%02d:%02d Europe/Moscow",
        db.reminder_enabled(),
        hour,
        minute,
    )
    log.info("Schedule expiry job: daily at 00:00:05 Europe/Moscow + startup catch-up")
    schedule_remind_hour, schedule_remind_minute = db.get_schedule_remind_time()
    log.info(
        "Auto schedule reminder: enabled=%s, time=%02d:%02d Europe/Moscow",
        db.schedule_remind_enabled(),
        schedule_remind_hour,
        schedule_remind_minute,
    )
    log.info(
        "Automatic membership sync: daily at %02d:%02d Europe/Moscow + startup catch-up",
        MEMBERSHIP_SYNC_HOUR,
        MEMBERSHIP_SYNC_MINUTE,
    )
    report_hour, report_minute = db.get_report_time()
    log.info(
        "Auto report: enabled=%s, time=%02d:%02d Europe/Moscow",
        db.report_enabled(),
        report_hour,
        report_minute,
    )
    log.info(
        "DB backup job: daily at %02d:%02d Europe/Moscow, keep=%d",
        BACKUP_HOUR,
        BACKUP_MINUTE,
        BACKUP_KEEP,
    )
    try:
        try:
            await startup_backup_if_needed()
        except Exception:
            log.exception("Ошибка стартовой проверки резервных копий")
        try:
            await startup_membership_sync_if_needed()
        except Exception:
            log.exception("Ошибка стартовой проверки сверки состава")
        try:
            await startup_schedule_remind_if_needed()
        except Exception:
            log.exception("Ошибка стартовой проверки автонапоминания о графике")
        try:
            await startup_report_if_needed()
        except Exception:
            log.exception("Ошибка стартовой проверки автоотчёта")
        try:
            await send_reminder_for_today(reason="startup")
        except Exception:
            log.exception("Ошибка стартовой проверки напоминаний о голосовании")
        try:
            await notify_expired_schedules(reason="startup")
        except Exception:
            log.exception("Ошибка стартовой проверки сроков графиков")
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "chat_member", "poll_answer"],
        )
    finally:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            log.exception("Ошибка остановки планировщика")
        db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
