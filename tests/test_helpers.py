import io
import logging
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus, ChatType

import main
from fakes import FakeBot, FakeChat, FakeMessage, FakeUser, buttons, button_data
from main import (
    CHAT_ID,
    REPORT_CHAT_ID,
    TIMEZONE,
    ParsedScheduleEntry,
)


# ---------------------------------------------------------------------------
# Клавиатуры и тексты
# ---------------------------------------------------------------------------


def test_menu_keyboard_has_four_required_real_buttons():
    kb = main.menu_keyboard()
    assert buttons(kb) == ["Отправить график", "Текущая информация", "Продлить график", "Инструкция"]
    assert button_data(kb, "Отправить график") == "menu:new"
    assert button_data(kb, "Текущая информация") == "menu:info"
    assert button_data(kb, "Продлить график") == "menu:extend"
    assert button_data(kb, "Инструкция") == "menu:help"
    assert "Личный кабинет графика" in main.MENU_TEXT
    # Все callback-данные укладываются в лимит Telegram 64 байта.
    for row in kb.inline_keyboard:
        for b in row:
            assert len(b.callback_data.encode("utf-8")) <= 64


def test_callback_data_lengths_for_all_dynamic_keyboards():
    nonce = "abcdef0123"
    markups = [
        main.confirm_keyboard(nonce),
        main.extend_keyboard(nonce, 30),
        main.extend_keyboard(nonce, 3),
        main.after_save_keyboard(),
        main.expired_keyboard(),
        main.expired_notification_keyboard(),
        main.info_keyboard({"discord_nickname": None}, None),
        main.info_keyboard({"discord_nickname": "nick"}, {"expired": False}),
        main.info_keyboard({"discord_nickname": "nick"}, {"expired": True}),
    ]
    for kb in markups:
        for row in kb.inline_keyboard:
            for b in row:
                assert len(b.callback_data.encode("utf-8")) <= 64, b.callback_data


def test_keyboard_variants():
    kb = main.extend_keyboard("n1", 3)
    assert buttons(kb)[:3] == ["+1 день", "+3 дня", "+7 дней"]
    assert "Другое количество" in buttons(kb) and "Отмена" in buttons(kb)
    assert not any("как сейчас" in b for b in buttons(kb))

    kb2 = main.extend_keyboard("n1", 10)
    assert "+10 дней (как сейчас)" in buttons(kb2)
    assert button_data(kb2, "+10 дней (как сейчас)") == "extend:apply:n1:10"

    assert buttons(main.expired_keyboard()) == ["Отправить новый график", "В меню"]
    assert buttons(main.expired_notification_keyboard()) == [
        "Отправить новый график", "Продлить график", "В меню"
    ]
    info_none = main.info_keyboard({"discord_nickname": None}, None)
    assert "Отправить график" in buttons(info_none) and "Указать Discord-ник" in buttons(info_none)
    info_active = main.info_keyboard({"discord_nickname": "Nick"}, {"expired": False})
    assert "Продлить график" in buttons(info_active) and "Отправить новый" in buttons(info_active)
    assert "Изменить Discord-ник" in buttons(info_active)
    info_expired = main.info_keyboard({"discord_nickname": "Nick"}, {"expired": True})
    assert "Отправить новый график" in buttons(info_expired)
    assert "Продлить график" not in buttons(info_expired)


def test_formatting_helpers():
    assert main.plural_days(1) == "1 день"
    assert main.plural_days(2) == "2 дня"
    assert main.plural_days(5) == "5 дней"
    assert main.plural_days(11) == "11 дней"
    assert main.plural_days(21) == "21 день"
    assert main.plural_days(22) == "22 дня"
    assert main.plural_days(25) == "25 дней"
    assert main.format_date_ru(date(2026, 12, 28)) == "28.12.2026"
    assert main.format_date_ru("2026-12-28") == "28.12.2026"
    assert main.format_date_ru("не дата") == "не дата"
    assert main.format_timestamp("2026-12-27T10:15:00+03:00") == "27.12.2026 10:15"
    assert main.expiry_for_date(date(2026, 12, 28)) == "2026-12-28T23:59:59+03:00"
    assert main.parse_hhmm("17:25") == (17, 25)
    assert main.parse_hhmm("9:05") == (9, 5)
    assert main.parse_hhmm("24:00") is None
    assert main.parse_hhmm("abc") is None
    assert main.format_member_name("Иван", "Петров", "ivan", 1) == "Иван Петров"
    assert main.format_member_name("Иван", None, "ivan", 1, with_username=True) == "Иван (@ivan)"
    assert main.format_member_name(None, None, "ivan", 1) == "@ivan"
    assert main.format_member_name(None, None, None, 5) == "ID 5"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Nick", "Nick"),
        ("  @Nick_01  ", "Nick_01"),
        ("Игрок 123", "Игрок 123"),
        ("Player#1234", "Player#1234"),
        ("a.b-c d", "a.b-c d"),
        ("a" * 64, "a" * 64),
    ],
)
def test_normalize_discord_nick_valid(raw, expected):
    assert main.normalize_discord_nick(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "a" * 65, "bad\nnick", "bad@nick", "emoji😀", None, 123])
def test_normalize_discord_nick_invalid(raw):
    assert main.normalize_discord_nick(raw) is None


def test_saved_schedule_text_and_confirmation():
    entries2 = [
        ParsedScheduleEntry(date(2026, 12, 26), "22:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 27), "22:00", "школа"),
    ]
    added = main.saved_schedule_text({"status": "added"}, entries2)
    assert "График сохранён" in added
    assert "Дней: <b>2</b>" in added
    assert "26.12.2026 – 27.12.2026" in added and "Окончание: <b>27.12.2026</b>" in added
    updated = main.saved_schedule_text({"status": "updated"}, entries2[:1])
    assert "График обновлён" in updated and "Период: <b>26.12.2026</b>" in updated

    confirm = main.format_confirmation_text(entries2, date(2026, 12, 26), has_existing=True)
    assert "<b>Проверь свой график</b>" in confirm
    assert "26.12.2026" in confirm and "до 22:00" in confirm and "Причина: школа" in confirm
    assert "заменит текущий" in confirm

    many = [
        ParsedScheduleEntry(date(2026, 12, 26) + timedelta(days=i), "22:00", f"причина {i} " + "очень длинная " * 5)
        for i in range(40)
    ]
    block, omitted = main.render_entries_block(many, max_chars=600)
    assert omitted > 0
    assert "… и ещё" in main.format_confirmation_text(many, date(2026, 12, 26))


def test_render_entries_groups_consecutive_days_when_many():
    # >10 дней: одинаковое время и причина подряд группируются в диапазон.
    entries = [
        ParsedScheduleEntry(date(2026, 12, 26) + timedelta(days=i), "22:00", "школа")
        for i in range(12)
    ]
    block, omitted = main.render_entries_block(entries, max_chars=3200)
    assert omitted == 0
    assert "26.12.2026 – 07.12.2027" not in block  # другой год не должен склеиваться через границу
    assert "26.12.2026 – 06.01.2027" in block
    assert "(12 дней)" in block
    assert block.count("Причина: школа") == 1
    # Разные причины/время разрывают группу.
    entries2 = [
        ParsedScheduleEntry(date(2026, 12, 26), "22:00", "школа"),
        ParsedScheduleEntry(date(2026, 12, 27), "22:00", "работа"),
        ParsedScheduleEntry(date(2026, 12, 28), "22:00", "работа"),
        ParsedScheduleEntry(date(2026, 12, 30), "22:00", "работа"),  # разрыв по дате
    ]
    groups = main.group_schedule_entries(entries2)
    assert [(g["start"].isoformat(), g["end"].isoformat(), g["days"]) for g in groups] == [
        ("2026-12-26", "2026-12-26", 1),
        ("2026-12-27", "2026-12-28", 2),
        ("2026-12-30", "2026-12-30", 1),
    ]


def test_format_schedule_info_text_no_schedule_and_active():
    member = {"user_id": 5, "first_name": "Иван", "last_name": None, "username": "ivan", "discord_nickname": None}
    text = main.format_schedule_info_text(member, [], date(2026, 12, 26))
    assert "Участник:</b> Иван" in text
    assert "Telegram ID:</b> <code>5</code>" in text
    assert "Discord:</b> не указан" in text
    assert "нет сохранённого графика" in text
    rows = [
        {"schedule_date": "2026-12-26", "until_time": "22:00", "reason": "школа"},
        {"schedule_date": "2026-12-27", "until_time": "23:00", "reason": None},
    ]
    text2 = main.format_schedule_info_text({**member, "discord_nickname": "Nick#1"}, rows, date(2026, 12, 26))
    assert "Discord:</b> Nick#1" in text2
    assert "Статус:</b> действует" in text2
    assert "Дата окончания:</b> 27.12.2026 (23:59 МСК)" in text2
    assert "до 22:00" in text2 and "Причина: школа" in text2 and "до 23:00" in text2
    text3 = main.format_schedule_info_text(member, rows, date(2026, 12, 28))
    assert "Статус:</b> срок истёк" in text3
    assert "График истёк" in text3 and "Отправить новый график" in text3


def test_extend_texts():
    rows = [
        {"schedule_date": "2026-12-26", "until_time": "22:00", "reason": "школа"},
        {"schedule_date": "2026-12-27", "until_time": "23:00", "reason": "работа"},
    ]
    summary = {"rows": rows, "last_date": "2026-12-27", "span_days": 2}
    panel = main.extend_panel_text(summary)
    assert "Продление графика" in panel
    assert "Последний день: <b>27.12.2026</b>" in panel
    assert "Время: до <b>23:00</b>" in panel and "Причина: работа" in panel
    success = main.extend_success_text(
        {
            "days": 3,
            "start_date": "2026-12-28",
            "end_date": "2026-12-30",
            "until_time": "23:00",
            "reason": "работа",
        }
    )
    assert "График продлён на 3 дня" in success
    assert "28.12.2026 – 30.12.2026" in success
    assert "Новая дата окончания: <b>30.12.2026</b>" in success
    assert "Причина: работа" in success


# ---------------------------------------------------------------------------
# Аргументы команд
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", (15, None, None)),
        ("30", (30, None, None)),
        ("1", (1, None, None)),
        ("100", (100, None, None)),
        ("101", (20, 101, None)),
        ("123456789", (20, 123456789, None)),
        ("@User_Name", (20, None, "user_name")),
        ("  @user   30 ", (30, None, "user")),
        ("123456789 30", (30, 123456789, None)),
        ("123456789 1", (1, 123456789, None)),
    ],
)
def test_parse_history_args_valid(raw, expected):
    limit, user_id, username, error = main.parse_history_args(raw)
    assert error is None
    assert (limit, user_id, username) == expected


@pytest.mark.parametrize(
    "raw",
    ["abc", "@bad-name", "@u 0", "@u 101", "@u 30 extra", "0", "1 2 3", "123456 0", "-5", "123456 abc"],
)
def test_parse_history_args_invalid(raw):
    limit, user_id, username, error = main.parse_history_args(raw)
    assert error is not None and "/history" in error


def test_extract_admin_target():
    cmd = SimpleNamespace(args="@User_Name")
    target, error = main.extract_admin_target(SimpleNamespace(), cmd)
    assert error is None and target == {"user_id": None, "username": "user_name", "first_name": None, "last_name": None}

    target, error = main.extract_admin_target(SimpleNamespace(), SimpleNamespace(args="123456"))
    assert error is None and target["user_id"] == 123456 and target["username"] is None

    target, error = main.extract_admin_target(SimpleNamespace(), SimpleNamespace(args="@bad name"))
    assert target is None and error

    reply_user = FakeUser(77, "replied", "Отвечающий", "Фамилия")
    msg = FakeMessage(user=FakeUser(1), reply_to_message=SimpleNamespace(from_user=reply_user))
    target, error = main.extract_admin_target(msg, SimpleNamespace(args=""))
    assert error is None
    assert target == {
        "user_id": 77,
        "username": "replied",
        "first_name": "Отвечающий",
        "last_name": "Фамилия",
    }

    # Ответ на сообщение бота не считается целью.
    bot_reply = SimpleNamespace(from_user=FakeUser(2, "bot", is_bot=True))
    msg2 = FakeMessage(user=FakeUser(1), reply_to_message=bot_reply)
    target, error = main.extract_admin_target(msg2, SimpleNamespace(args=""))
    assert target is None and error

    msg3 = FakeMessage(user=FakeUser(1))
    target, error = main.extract_admin_target(msg3, SimpleNamespace(args=""))
    assert target is None and error


# ---------------------------------------------------------------------------
# Права администраторов и членство
# ---------------------------------------------------------------------------


async def test_is_chat_admin_paths(use_db, monkeypatch):
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    fake.chat_members[(CHAT_ID, 1)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    fake.chat_members[(CHAT_ID, 2)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    fake.chat_members[(CHAT_ID, 3)] = SimpleNamespace(status=ChatMemberStatus.CREATOR)
    fake.chat_members[(CHAT_ID, 4)] = RuntimeError("telegram down")
    fake.chat_admins[CHAT_ID] = [
        SimpleNamespace(user=FakeUser(4), status=ChatMemberStatus.ADMINISTRATOR),
        SimpleNamespace(user=FakeUser(5), status=ChatMemberStatus.MEMBER),
    ]
    assert await main.is_chat_admin(1, CHAT_ID) is True
    assert await main.is_chat_admin(2, CHAT_ID) is False
    assert await main.is_chat_admin(3, CHAT_ID) is True
    # При ошибке get_chat_member используется резервный get_chat_administrators.
    assert await main.is_chat_admin(4, CHAT_ID) is True
    assert await main.is_chat_admin(5, CHAT_ID) is False

    fake.chat_members[(CHAT_ID, 6)] = RuntimeError("fail1")
    fake.chat_admins[CHAT_ID] = RuntimeError("fail2")
    assert await main.is_chat_admin(6, CHAT_ID) is False


async def test_admin_only_checks_exact_chat_and_activity(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    fake.chat_members[(CHAT_ID, 10)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    fake.chat_members[(CHAT_ID, 11)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    fake.chat_members[(REPORT_CHAT_ID, 10)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    fake.chat_members[(REPORT_CHAT_ID, 11)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)

    # Чужой чат.
    foreign = FakeMessage(user=FakeUser(10), chat=FakeChat(-100999, ChatType.SUPERGROUP))
    assert await main.admin_only(foreign) is False
    assert "только в основной или отчётной группе" in foreign.last_text

    # Не админ в основной группе.
    non_admin = FakeMessage(user=FakeUser(11), chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    assert await main.admin_only(non_admin) is False
    assert "только администраторам" in non_admin.last_text
    assert db.get_member(11) is None

    # Админ основной группы становится активным участником.
    admin_main = FakeMessage(user=FakeUser(10, "admin", "Админ"), chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    assert await main.admin_only(admin_main) is True
    assert db.get_member(10)["active"] == 1

    # Админ отчётной группы: профиль синхронизируется, но активным в основной группе не становится.
    fake.chat_members[(REPORT_CHAT_ID, 20)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    admin_report = FakeMessage(user=FakeUser(20, "repadmin", "Редадмин"), chat=FakeChat(REPORT_CHAT_ID, ChatType.SUPERGROUP))
    assert await main.admin_only(admin_report) is True
    row = db.get_member(20)
    assert row is not None and row["active"] == 0

    # Бот-отправитель не проходит.
    bot_msg = FakeMessage(user=FakeUser(10, "bot", is_bot=True), chat=FakeChat(CHAT_ID, ChatType.SUPERGROUP))
    assert await main.admin_only(bot_msg) is False


async def test_resolve_membership_for_schedule(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    user = FakeUser(301, "Member_User", "Участник")

    # 1) Состоит в группе -> активен.
    fake.chat_members[(CHAT_ID, 301)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    assert await main.resolve_membership_for_schedule(user) is True
    row = db.get_member(301)
    assert row["active"] == 1 and row["username"] == "member_user"
    assert db.get_member_by_username("member_user")["id"] == row["id"]

    # 2) Ограничен, но является участником (restricted + is_member).
    user2 = FakeUser(302, "restricted_user", "Ограниченный")
    fake.chat_members[(CHAT_ID, 302)] = SimpleNamespace(status=ChatMemberStatus.RESTRICTED, is_member=True)
    assert await main.resolve_membership_for_schedule(user2) is True
    assert db.get_member(302)["active"] == 1

    # 3) Точно не в группе -> неактивен, прежняя запись/история сохраняются.
    old_id = db.get_member(301)["id"]
    fake.chat_members[(CHAT_ID, 301)] = SimpleNamespace(status=ChatMemberStatus.LEFT)
    assert await main.resolve_membership_for_schedule(user) is False
    row_left = db.get_member(301)
    assert row_left["active"] == 0 and row_left["id"] == old_id
    assert any(a["action"] == "member_leave" for a in db.get_action_history(user_id=301))

    # 4) Временная ошибка Telegram -> None, активность не меняется (не деактивируем и не активируем).
    fake.chat_members[(CHAT_ID, 302)] = RuntimeError("telegram timeout")
    assert await main.resolve_membership_for_schedule(user2) is None
    assert db.get_member(302)["active"] == 1

    # 4b) Новый пользователь при ошибке API создаётся неактивным (в отчёт не попадёт без подтверждения).
    fake.chat_members[(CHAT_ID, 303)] = RuntimeError("telegram timeout")
    user3 = FakeUser(303, "unknown_status", "Неизвестный")
    assert await main.resolve_membership_for_schedule(user3) is None
    row3 = db.get_member(303)
    assert row3 is not None and row3["active"] == 0

    # 5) Исключённый/кикнутый -> неактивен.
    fake.chat_members[(CHAT_ID, 304)] = SimpleNamespace(status=ChatMemberStatus.KICKED)
    user4 = FakeUser(304, "kicked", "Кикнутый")
    assert await main.resolve_membership_for_schedule(user4) is False
    assert db.get_member(304)["active"] == 0


# ---------------------------------------------------------------------------
# Планировщик
# ---------------------------------------------------------------------------


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def add_job(self, func, trigger, id=None, **kwargs):
        if kwargs.get("replace_existing") or id not in self.jobs:
            self.jobs[id] = {"func": func, "trigger": trigger, **kwargs}


def test_add_scheduler_jobs_ids_replace_existing_and_timezone(use_db, monkeypatch):
    monkeypatch.setattr(main, "db", use_db)
    sched = FakeScheduler()
    main.add_scheduler_jobs(sched)
    main.add_scheduler_jobs(sched)  # повторный вызов не создаёт дублей
    assert set(sched.jobs) == {
        "daily_poll",
        "daily_reminder",
        "daily_schedule_remind",
        "daily_membership_sync",
        "schedule_expiry",
        "daily_report",
        "daily_backup",
    }
    for job_id, job in sched.jobs.items():
        assert job["replace_existing"] is True
        assert job["max_instances"] == 1
        assert job["coalesce"] is True
        assert str(job["trigger"].timezone) == "Europe/Moscow"
    assert str(sched.jobs["daily_poll"]["trigger"]) == "cron[hour='17', minute='0']"
    assert str(sched.jobs["daily_reminder"]["trigger"]) == "cron[hour='17', minute='25']"
    assert str(sched.jobs["daily_schedule_remind"]["trigger"]) == "cron[hour='12', minute='0']"
    assert str(sched.jobs["daily_membership_sync"]["trigger"]) == "cron[hour='11', minute='0']"
    assert str(sched.jobs["schedule_expiry"]["trigger"]) == "cron[hour='0', minute='0', second='5']"
    assert str(sched.jobs["daily_report"]["trigger"]) == "cron[hour='16', minute='30']"
    assert str(sched.jobs["daily_backup"]["trigger"]) == "cron[hour='4', minute='0']"
    assert sched.jobs["daily_poll"]["func"] is main.scheduled_poll
    assert sched.jobs["daily_reminder"]["func"] is main.scheduled_reminder
    assert sched.jobs["daily_schedule_remind"]["func"] is main.scheduled_schedule_remind
    assert sched.jobs["daily_membership_sync"]["func"] is main.scheduled_membership_sync
    assert sched.jobs["schedule_expiry"]["func"] is main.scheduled_expiry_check
    assert sched.jobs["daily_report"]["func"] is main.scheduled_report
    assert sched.jobs["daily_backup"]["func"] is main.scheduled_backup

    # Изменённое время напоминания попадает в задание.
    use_db.set_setting("reminder_time", "09:45")
    monkeypatch.setattr(main, "scheduler", sched)
    main.reschedule_reminder_job()
    assert str(sched.jobs["daily_reminder"]["trigger"]) == "cron[hour='9', minute='45']"
    # Изменённое время автонапоминания о графике перепланирует своё задание.
    use_db.set_setting("schedule_remind_time", "13:20")
    main.reschedule_schedule_remind_job()
    assert str(sched.jobs["daily_schedule_remind"]["trigger"]) == "cron[hour='13', minute='20']"
    # Изменённое время автоотчёта тоже перепланирует задание.
    use_db.set_setting("report_time", "15:10")
    main.reschedule_report_job()
    assert str(sched.jobs["daily_report"]["trigger"]) == "cron[hour='15', minute='10']"
    assert len(sched.jobs) == 7


async def test_startup_and_scheduled_backup_create_and_skip_recent(use_db, monkeypatch):
    monkeypatch.setattr(main, "db", use_db)
    t0 = datetime(2026, 12, 30, 4, 0, 0, tzinfo=TIMEZONE)
    monkeypatch.setattr(main, "now_msk", lambda: t0)

    first = await main.startup_backup_if_needed()
    assert first is not None and os.path.exists(first["path"])
    assert first["filename"].endswith("-startup.sqlite3")
    # Свежая копия есть — повторный старт не плодит файлы.
    assert await main.startup_backup_if_needed() is None

    # Плановая задача создаёт копию с пометкой auto и соблюдает ротацию.
    await main.scheduled_backup()
    names = [p.name for p in main.list_db_backups(use_db)]
    assert any(name.endswith("-auto.sqlite3") for name in names)
    assert len(names) == 2

    # Спустя сутки старт снова делает копию.
    monkeypatch.setattr(main, "now_msk", lambda: t0 + timedelta(days=1))
    # Сдвигаем mtime старой копии в прошлое, как будто она сделана сутки назад.
    for path in main.list_db_backups(use_db):
        stamp = (t0 - timedelta(days=1)).timestamp()
        os.utime(path, (stamp, stamp))
    again = await main.startup_backup_if_needed()
    assert again is not None
    assert len(main.list_db_backups(use_db)) == 3


# ---------------------------------------------------------------------------
# Редактирование токена в логах
# ---------------------------------------------------------------------------


def test_token_redaction_in_logs_and_exceptions():
    token = main.BOT_TOKEN
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(main.TokenRedactionFilter())
    logger = logging.getLogger("redaction-test")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    logger.info("URL: https://api.telegram.org/bot%s/getMe", token)
    logger.info("token in args: %s", f"bad {token} value")
    try:
        raise RuntimeError(f"connection failed for https://api.telegram.org/bot{token}/sendMessage")
    except RuntimeError:
        logger.exception("Ошибка запроса с токеном %s", token)
    handler.flush()
    output = stream.getvalue()
    assert token not in output
    assert "***" in output
    assert "Ошибка запроса" in output and "RuntimeError" in output
    assert "***" in main.redact_token(RuntimeError(f"x{token}y"))
