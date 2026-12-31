import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import main
from fakes import FakeBot, FakeChat, FakeMessage, FakeUser
from main import CHAT_ID, REPORT_CHAT_ID, TIMEZONE, ParsedScheduleEntry


def msk(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=TIMEZONE)


def admin_message(text, args="", user_id=900, chat_id=CHAT_ID):
    return (
        FakeMessage(
            text=text,
            user=FakeUser(user_id, "admin", "Админ"),
            chat=FakeChat(chat_id, ChatType.SUPERGROUP),
        ),
        SimpleNamespace(args=args),
    )


class FakeScheduler:
    def __init__(self):
        self.jobs = {}

    def add_job(self, func, trigger, id=None, **kwargs):
        if kwargs.get("replace_existing") or id not in self.jobs:
            self.jobs[id] = {"func": func, "trigger": trigger, **kwargs}


# ---------------------------------------------------------------------------
# Блок «Без графика»
# ---------------------------------------------------------------------------


def test_no_schedule_block_filters_by_target_date_and_shows_usernames(use_db):
    db = use_db
    target = date(2026, 12, 27)
    other_day = target + timedelta(days=1)
    base_now = msk(2026, 12, 26, 9, 0)

    db.register_telegram_user(3101, "nosched", "<Без графика>", None)
    db.register_telegram_user(3102, "sched", "С графиком", None)
    db.replace_schedule(
        3102, [ParsedScheduleEntry(target, "22:00", "работа")], now=base_now
    )
    db.register_telegram_user(3103, "excluded", "Исключённый", None)
    db.exclude_target(user_id=3103, username="excluded")
    db.register_telegram_user(3104, "inactive", "Неактивный", None)
    db.deactivate_member(3104, source="chat_member", action="member_leave")
    db.register_telegram_user(3105, None, "Без ника", None)
    db.register_telegram_user(3106, "otherday", "Другой день", None)
    db.replace_schedule(
        3106, [ParsedScheduleEntry(other_day, "18:00", None)], now=base_now
    )

    # Запись без Telegram ID не может иметь график и не должна попадать в блок.
    db.conn.execute(
        "INSERT INTO members(username, active, first_name) VALUES ('noid', 1, 'Без ID')"
    )
    db.conn.commit()

    no_schedule = main._no_schedule_members(db, target)
    assert [m["user_id"] for m in no_schedule] == [3101, 3105, 3106]
    assert {3103, 3104, 3102}.isdisjoint({m["user_id"] for m in no_schedule})

    text = "\n".join(main.build_schedule_report(db, target))
    participants_part = text.split("Без графика", 1)[0]
    no_schedule_part = text.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "С графиком (@sched)" in participants_part
    assert "&lt;Без графика&gt; (@nosched)" in no_schedule_part
    assert "Без ника (ID 3105)" in no_schedule_part
    assert "Другой день (@otherday)" in no_schedule_part
    assert "Исключённый" not in text and "Неактивный" not in text
    assert "Без ID" not in text

    # На следующую дату график есть только у «Другого дня».
    next_no_schedule = main._no_schedule_members(db, other_day)
    assert {m["user_id"] for m in next_no_schedule} == {3101, 3102, 3105}
    next_text = "\n".join(main.build_schedule_report(db, other_day))
    next_part = next_text.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "С графиком (@sched)" in next_part
    assert "Другой день (@otherday)" not in next_part


def test_no_schedule_block_reports_all_scheduled(use_db):
    db = use_db
    target = date(2026, 12, 27)
    db.register_telegram_user(3111, "all_sched", "Все с графиком", None)
    db.replace_schedule(
        3111,
        [ParsedScheduleEntry(target, "22:00", None)],
        now=msk(2026, 12, 26, 9, 0),
    )
    text = "\n".join(main.build_schedule_report(db, target))
    assert "Без графика:</b> нет" in text
    assert "у всех активных участников есть график" in text


# ---------------------------------------------------------------------------
# Напоминания в ЛС участникам без графика
# ---------------------------------------------------------------------------


def test_schedule_reminder_claim_dedupe_retry_and_stale(use_db):
    db = use_db
    target = "2026-12-31"
    now = msk(2026, 12, 30, 16, 0)

    assert db.claim_schedule_reminder(3201, target, now=now) is True
    assert db.claim_schedule_reminder(3201, target, now=now) is False
    db.finish_schedule_reminder(3201, target, "sent", now=now)
    assert db.claim_schedule_reminder(3201, target, now=now) is False

    # После временной ошибки можно повторить.
    assert db.claim_schedule_reminder(3202, target, now=now) is True
    db.release_schedule_reminder(3202, target)
    assert db.claim_schedule_reminder(3202, target, now=now) is True

    # Заблокированный пользователь не получает спам при повторном запуске.
    db.finish_schedule_reminder(3202, target, "blocked", now=now)
    assert db.claim_schedule_reminder(3202, target, now=now) is False

    # Зависшую отправку старше 10 минут можно безопасно повторить.
    assert db.claim_schedule_reminder(3203, target, now=now) is True
    assert db.claim_schedule_reminder(3203, target, now=now) is False
    assert db.claim_schedule_reminder(
        3203, target, now=now + timedelta(minutes=11)
    ) is True


async def test_schedule_remind_defaults_to_tomorrow_handles_errors_and_no_spam(
    use_db, monkeypatch
):
    db = use_db
    now = msk(2026, 12, 30, 16, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    tomorrow = date(2026, 12, 31)
    base_now = msk(2026, 12, 29, 9, 0)
    db.register_telegram_user(3201, "one", "Первый", None)
    db.register_telegram_user(3202, "two", "Второй", None)
    db.register_telegram_user(3203, "three", "Третий", None)
    db.register_telegram_user(3207, "four", "Четвёртый", None)
    db.register_telegram_user(3204, "scheduled", "С графиком", None)
    db.replace_schedule(
        3204, [ParsedScheduleEntry(tomorrow, "22:00", None)], now=base_now
    )
    db.register_telegram_user(3205, "excluded", "Исключённый", None)
    db.exclude_target(user_id=3205, username="excluded")
    db.register_telegram_user(3206, "left", "Ушедший", None)
    db.deactivate_member(3206, source="chat_member", action="member_leave")
    # Админ из основной группы автоматически учитывается в участниках —
    # дадим ему график, чтобы он не попадал в рассылку как «без графика».
    db.register_telegram_user(900, "admin", "Админ", None)
    db.replace_schedule(
        900, [ParsedScheduleEntry(tomorrow, "22:00", None)], now=base_now
    )

    fake.plan(
        3202,
        TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user"),
    )
    fake.plan(3203, RuntimeError("temporary network error"))
    fake.plan(
        3207,
        TelegramBadRequest(method=None, message="Bad Request: chat not found"),
    )

    msg, cmd = admin_message("/schedule_remind", args="")
    await main.cmd_schedule_remind(msg, cmd)
    text = msg.last_text
    assert "31.12.2026" in text
    assert "Без графика: <b>4</b>" in text
    assert "Отправлено в ЛС: <b>1</b>" in text
    assert "Не доставлено (заблокировали бота / нет диалога): <b>2</b>" in text
    assert "Ошибок отправки: <b>1</b>" in text
    assert "Повторно не отправляли" not in text
    sent_3201 = fake.sent_messages(3201)
    assert len(sent_3201) == 1
    assert "31.12.2026" in sent_3201[0]["text"]
    assert fake.sent_messages(3202) and fake.sent_messages(3203)
    assert fake.sent_messages(3207)
    for skipped in (3204, 3205, 3206):
        assert fake.sent_messages(skipped) == []

    # Повторный запуск: успешным и заблокированным не шлём, временную ошибку повторяем.
    msg2, cmd2 = admin_message("/schedule_remind", args="")
    await main.cmd_schedule_remind(msg2, cmd2)
    text2 = msg2.last_text
    assert "Отправлено в ЛС: <b>1</b>" in text2
    assert "Повторно не отправляли (уже была попытка в этот день): <b>3</b>" in text2
    assert "Ошибок отправки" not in text2
    assert len(fake.sent_messages(3201)) == 1
    assert len(fake.sent_messages(3202)) == 1
    assert len(fake.sent_messages(3207)) == 1
    assert len(fake.sent_messages(3203)) == 2

    # Третий запуск ничего не отправляет.
    msg3, cmd3 = admin_message("/schedule_remind", args="")
    await main.cmd_schedule_remind(msg3, cmd3)
    assert "Отправлено в ЛС: <b>0</b>" in msg3.last_text
    assert "Повторно не отправляли (уже была попытка в этот день): <b>4</b>" in msg3.last_text
    assert len(fake.sent_messages(3203)) == 2


async def test_schedule_remind_nobody_or_invalid_date_and_permissions(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    # Некорректная дата — понятная подсказка, сообщений нет.
    msg, cmd = admin_message("/schedule_remind", args="вчера")
    await main.cmd_schedule_remind(msg, cmd)
    assert "/schedule_remind" in msg.last_text and "/schedule_report" not in msg.last_text
    assert fake.sent_messages() == []

    # Некомпетентный пользователь и личный чат не могут запускать рассылку.
    msg2, cmd2 = admin_message("/schedule_remind", args="", user_id=901)
    await main.cmd_schedule_remind(msg2, cmd2)
    assert "только администраторам" in msg2.last_text
    private_msg = FakeMessage(
        text="/schedule_remind",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(900, ChatType.PRIVATE),
    )
    await main.cmd_schedule_remind(private_msg, SimpleNamespace(args=""))
    assert "только в основной или отчётной группе" in private_msg.last_text
    assert fake.sent_messages() == []

    # Все уже прислали график — напоминать некому.
    tomorrow = main.today_msk() + timedelta(days=1)
    db.register_telegram_user(3211, "only", "Единственный", None)
    db.replace_schedule(
        3211,
        [ParsedScheduleEntry(tomorrow, "22:00", None)],
        now=msk(2026, 12, 29, 9, 0),
    )
    # Админ из основной группы не регистрируется, пока команда не пройдёт admin_only;
    # для проверки «некому» используем вызов от уже зарегистрированного участника без графика.
    db.register_telegram_user(900, "admin", "Админ", None)
    db.replace_schedule(
        900,
        [ParsedScheduleEntry(tomorrow, "22:00", None)],
        now=msk(2026, 12, 29, 9, 0),
    )
    msg4, cmd4 = admin_message("/schedule_remind", args="")
    await main.cmd_schedule_remind(msg4, cmd4)
    assert "напоминать некому" in msg4.last_text
    assert fake.sent_messages() == []


def test_parse_remind_date_defaults_to_tomorrow_and_explains_usage():
    today = date(2026, 12, 30)
    assert main.parse_remind_date("", today=today) == (date(2026, 12, 31), None)
    assert main.parse_remind_date("сегодня", today=today) == (today, None)
    assert main.parse_remind_date("28.12.2026", today=today) == (
        date(2026, 12, 28),
        None,
    )
    parsed, error = main.parse_remind_date("вчера", today=today)
    assert parsed is None
    assert error and "/schedule_remind" in error and "/schedule_report" not in error


def test_purge_user_removes_schedule_reminders(use_db):
    db = use_db
    db.register_telegram_user(3221, "reminded", "Напоминал", None)
    target = "2026-12-31"
    assert db.claim_schedule_reminder(3221, target) is True
    db.finish_schedule_reminder(3221, target, "sent")
    result = db.purge_user(3221, "reminded")
    assert result["deleted"]["schedule_reminders"] == 1
    assert (
        db.conn.execute(
            "SELECT 1 FROM schedule_reminders WHERE user_id=3221 AND target_date=?",
            (target,),
        ).fetchone()
        is None
    )


# ---------------------------------------------------------------------------
# Автонапоминание о графике по расписанию
# ---------------------------------------------------------------------------


async def test_auto_schedule_remind_disabled_default_then_tomorrow_dedupe_and_retry(
    use_db, monkeypatch
):
    db = use_db
    now = msk(2026, 12, 30, 12, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    tomorrow = date(2026, 12, 31)
    base_now = msk(2026, 12, 29, 9, 0)
    db.register_telegram_user(3401, "one", "Первый", None)
    db.register_telegram_user(3402, "scheduled", "С графиком", None)
    db.replace_schedule(
        3402, [ParsedScheduleEntry(tomorrow, "22:00", None)], now=base_now
    )
    db.register_telegram_user(3403, "absent", "Отсутствует", None)
    db.record_run(
        "2026-12-30",
        "scheduled",
        700,
        "poll-rem",
        ["Беру выходной", "Буду ровно в 19:00"],
    )
    db.record_vote("poll-rem", 3403, "absent", "Отсутствует", [0])
    db.register_telegram_user(3404, "excluded", "Исключённый", None)
    db.exclude_target(user_id=3404, username="excluded")
    db.register_telegram_user(3405, "left", "Ушедший", None)
    db.deactivate_member(3405, source="chat_member", action="member_leave")
    db.register_telegram_user(3406, "blocked", "Заблокировал", None)
    db.register_telegram_user(3407, "flaky", "Временная ошибка", None)

    fake.plan(
        3406,
        TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user"),
    )
    fake.plan(3407, RuntimeError("temporary network error"))

    # По умолчанию автонапоминание выключено, время 12:00.
    assert db.schedule_remind_enabled() is False
    assert db.get_schedule_remind_time() == (12, 0)
    assert await main.scheduled_schedule_remind("scheduled") is False
    assert fake.sent_messages() == []

    db.set_setting("schedule_remind_enabled", "1")
    assert await main.scheduled_schedule_remind("scheduled") is True
    assert len(fake.sent_messages(3401)) == 1
    assert "31.12.2026" in fake.sent_messages(3401)[0]["text"]
    assert len(fake.sent_messages(3406)) == 1
    assert len(fake.sent_messages(3407)) == 1
    for skipped in (3402, 3403, 3404, 3405):
        assert fake.sent_messages(skipped) == []
    # Из-за временной ошибки день не закрыт — повтор подхватит только failed.
    assert db.get_setting("last_auto_schedule_remind_date") is None

    assert await main.scheduled_schedule_remind("startup") is True
    assert len(fake.sent_messages(3401)) == 1
    assert len(fake.sent_messages(3406)) == 1
    assert len(fake.sent_messages(3407)) == 2
    assert db.get_setting("last_auto_schedule_remind_date") == "2026-12-30"

    # После успешного завершения повторно в тот же день не запускается.
    assert await main.scheduled_schedule_remind("startup") is False
    assert len(fake.sent_messages(3407)) == 2


async def test_startup_schedule_remind_catchup_time_checks(use_db, monkeypatch):
    db = use_db
    db.register_telegram_user(3411, "nosched", "Без графика", None)
    now = msk(2026, 12, 30, 11, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    assert await main.startup_schedule_remind_if_needed() is False
    db.set_setting("schedule_remind_enabled", "1")
    assert await main.startup_schedule_remind_if_needed() is False
    assert fake.sent_messages() == []

    now = msk(2026, 12, 30, 12, 5)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    assert await main.startup_schedule_remind_if_needed() is True
    assert len(fake.sent_messages(3411)) == 1
    assert "31.12.2026" in fake.sent_messages(3411)[0]["text"]
    assert await main.startup_schedule_remind_if_needed() is False
    assert await main.scheduled_schedule_remind() is False
    assert len(fake.sent_messages(3411)) == 1


async def test_schedule_remind_commands_status_reschedule_and_catchup_on_enable(
    use_db, monkeypatch
):
    db = use_db
    now = msk(2026, 12, 30, 11, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    scheduler = FakeScheduler()
    monkeypatch.setattr(main, "scheduler", scheduler)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    tomorrow = date(2026, 12, 31)
    base_now = msk(2026, 12, 29, 9, 0)
    db.register_telegram_user(3421, "nosched", "Без графика", None)
    db.register_telegram_user(900, "admin", "Админ", None)
    db.replace_schedule(
        900, [ParsedScheduleEntry(tomorrow, "22:00", None)], now=base_now
    )

    msg, _ = admin_message("/schedule_remind_status")
    await main.cmd_schedule_remind_status(msg)
    assert "Статус: <b>выключено</b>" in msg.last_text
    assert "12:00" in msg.last_text and "завтра" in msg.last_text

    # Включение до 12:00 планирует задание, но не отправляет сейчас.
    msg, _ = admin_message("/schedule_remind_on")
    await main.cmd_schedule_remind_on(msg)
    assert db.schedule_remind_enabled() is True
    assert "Автонапоминание о графике включено" in msg.last_text
    assert "12:00" in msg.last_text and "завтра" in msg.last_text
    assert str(scheduler.jobs["daily_schedule_remind"]["trigger"]) == "cron[hour='12', minute='0']"
    assert fake.sent_messages(3421) == []

    # Неверное время не меняет настройку.
    msg, cmd = admin_message("/schedule_remind_time", args="25:99")
    await main.cmd_schedule_remind_time(msg, cmd)
    assert "Использование: /schedule_remind_time HH:MM" in msg.last_text
    assert db.get_schedule_remind_time() == (12, 0)

    # Переставили время на уже прошедшее сегодня — догоняем один раз.
    msg, cmd = admin_message("/schedule_remind_time", args="10:30")
    await main.cmd_schedule_remind_time(msg, cmd)
    assert db.get_schedule_remind_time() == (10, 30)
    assert "10:30" in msg.last_text
    assert str(scheduler.jobs["daily_schedule_remind"]["trigger"]) == "cron[hour='10', minute='30']"
    assert len(fake.sent_messages(3421)) == 1
    assert db.get_setting("last_auto_schedule_remind_date") == "2026-12-30"

    # Статус видит, что сегодня уже отработало.
    msg, _ = admin_message("/schedule_remind_status")
    await main.cmd_schedule_remind_status(msg)
    assert "Статус: <b>включено</b>" in msg.last_text
    assert "сегодня автонапоминание уже отработало" in msg.last_text
    assert "Цель: <b>завтра</b>" in msg.last_text

    # Повторное включение не создаёт дубль.
    msg, _ = admin_message("/schedule_remind_on")
    await main.cmd_schedule_remind_on(msg)
    assert len(fake.sent_messages(3421)) == 1

    # Выключение сохраняется, ручной /schedule_remind не затрагивается.
    msg, _ = admin_message("/schedule_remind_off")
    await main.cmd_schedule_remind_off(msg)
    assert db.schedule_remind_enabled() is False
    assert "Автонапоминание о графике выключено" in msg.last_text
    msg, _ = admin_message("/schedule_remind_status")
    await main.cmd_schedule_remind_status(msg)
    assert "Статус: <b>выключено</b>" in msg.last_text
    assert "сегодня автонапоминание не отправится (выключено)" in msg.last_text


# ---------------------------------------------------------------------------
# Автоотчёт по расписанию
# ---------------------------------------------------------------------------


def _setup_auto_report_db(db):
    tomorrow = date(2026, 12, 31)
    base_now = msk(2026, 12, 30, 9, 0)
    db.register_telegram_user(3301, "scheduled", "С графиком", None)
    db.replace_schedule(
        3301,
        [ParsedScheduleEntry(tomorrow, "22:00", "работа")],
        now=base_now,
    )
    db.register_telegram_user(3302, "nosched", "Без графика", None)
    db.register_telegram_user(3303, "voter", "Голосующий", None)
    db.record_run(
        "2026-12-30",
        "scheduled",
        700,
        "poll-31",
        ["Буду ровно в 19:00", "Не смогу быть"],
    )
    db.record_vote("poll-31", 3303, "voter", "Голосующий", [0])


async def test_scheduled_report_targets_tomorrow_dedupes_and_retries(use_db, monkeypatch):
    db = use_db
    _setup_auto_report_db(db)
    now = msk(2026, 12, 30, 16, 30)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    assert db.report_enabled() is False
    assert db.get_report_time() == (16, 30)
    assert await main.scheduled_report() is False
    assert fake.sent_messages(REPORT_CHAT_ID) == []

    db.set_setting("report_enabled", "1")
    fake.plan(
        REPORT_CHAT_ID,
        TelegramForbiddenError(method=None, message="Forbidden: bot is not a member"),
    )
    assert await main.scheduled_report("scheduled") is False
    assert db.get_setting("last_auto_report_date") is None

    assert await main.scheduled_report("scheduled") is True
    reports = fake.sent_messages(REPORT_CHAT_ID)
    # Первая неудачная попытка тоже записана фейковым ботом (ошибка возникает
    # после записи вызова), поэтому успешный отчёт — последний вызов.
    assert len(reports) == 2
    report = reports[-1]["text"]
    assert "На 31.12.2026 (МСК)" in report
    assert "С графиком (@scheduled)" in report.split("Без графика", 1)[0]
    no_sched_part = report.split("Без графика", 1)[1].split("Опрос на", 1)[0]
    assert "Без графика (@nosched)" in no_sched_part
    assert "Голосующий (@voter)" in no_sched_part
    assert "Опрос на 31.12.2026" in report
    assert "Буду ровно в 19:00" in report and "Голосующий (@voter)" in report
    non_voters_part = report.split("Не проголосовали</b>", 1)[1]
    assert "С графиком (@scheduled)" in non_voters_part
    assert "Без графика (@nosched)" in non_voters_part
    assert db.get_setting("last_auto_report_date") == "2026-12-30"
    assert fake.sent_messages(CHAT_ID) == []

    # Повторно в тот же день не отправляем.
    assert await main.scheduled_report("scheduled") is False
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 2

    # На следующий день — новый отчёт уже на послезавтра.
    now = msk(2026, 12, 31, 16, 30)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    assert await main.scheduled_report("scheduled") is True
    reports2 = fake.sent_messages(REPORT_CHAT_ID)
    assert len(reports2) == 3
    assert "На 01.01.2027 (МСК)" in reports2[-1]["text"]
    assert db.get_setting("last_auto_report_date") == "2026-12-31"


async def test_scheduled_report_concurrent_calls_send_once(use_db, monkeypatch):
    db = use_db
    _setup_auto_report_db(db)
    db.set_setting("report_enabled", "1")
    now = msk(2026, 12, 30, 16, 30)
    monkeypatch.setattr(main, "now_msk", lambda: now)

    class SlowBot(FakeBot):
        async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
            await asyncio.sleep(0.01)
            return await super().send_message(
                chat_id, text, reply_markup=reply_markup, **kwargs
            )

    fake = SlowBot()
    monkeypatch.setattr(main, "bot", fake)
    results = await asyncio.gather(
        main.scheduled_report("scheduled"),
        main.scheduled_report("startup"),
    )
    assert sorted(results) == [False, True]
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1
    assert db.get_setting("last_auto_report_date") == "2026-12-30"


async def test_startup_report_catchup_time_checks(use_db, monkeypatch):
    db = use_db
    _setup_auto_report_db(db)
    now = msk(2026, 12, 30, 16, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    # Выключен — ничего не отправляется.
    assert db.report_enabled() is False
    assert await main.startup_report_if_needed() is False

    db.set_setting("report_enabled", "1")
    # До 16:30 ещё рано.
    assert await main.startup_report_if_needed() is False
    assert fake.sent_messages(REPORT_CHAT_ID) == []

    # Время прошло — догоняем один раз.
    now = msk(2026, 12, 30, 16, 35)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    assert await main.startup_report_if_needed() is True
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1
    assert "На 31.12.2026 (МСК)" in fake.sent_messages(REPORT_CHAT_ID)[0]["text"]
    assert await main.startup_report_if_needed() is False
    assert await main.scheduled_report() is False
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1


async def test_report_commands_status_reschedule_and_catchup_on_enable(use_db, monkeypatch):
    db = use_db
    _setup_auto_report_db(db)
    now = msk(2026, 12, 30, 16, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    scheduler = FakeScheduler()
    monkeypatch.setattr(main, "scheduler", scheduler)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    # По умолчанию автоотчёт выключен.
    msg, _ = admin_message("/report_status")
    await main.cmd_report_status(msg)
    assert "Статус: <b>выключен</b>" in msg.last_text
    assert "16:30" in msg.last_text and "завтра" in msg.last_text

    # Включение до времени — планирует задание, но не отправляет сейчас.
    msg, _ = admin_message("/report_on")
    await main.cmd_report_on(msg)
    assert db.report_enabled() is True
    assert "Автоотчёт включён" in msg.last_text
    assert "16:30" in msg.last_text and "завтра" in msg.last_text
    assert str(scheduler.jobs["daily_report"]["trigger"]) == "cron[hour='16', minute='30']"
    assert fake.sent_messages(REPORT_CHAT_ID) == []

    # Изменение времени перепланирует задание.
    msg, cmd = admin_message("/report_time", args="18:45")
    await main.cmd_report_time(msg, cmd)
    assert db.get_report_time() == (18, 45)
    assert "18:45" in msg.last_text
    assert str(scheduler.jobs["daily_report"]["trigger"]) == "cron[hour='18', minute='45']"
    assert fake.sent_messages(REPORT_CHAT_ID) == []

    # Неверное время не меняет настройку.
    msg, cmd = admin_message("/report_time", args="25:99")
    await main.cmd_report_time(msg, cmd)
    assert "Использование: /report_time HH:MM" in msg.last_text
    assert db.get_report_time() == (18, 45)

    # Если переставить время на уже прошедшее сегодня — догоняем один раз.
    now = msk(2026, 12, 30, 16, 35)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    msg, cmd = admin_message("/report_time", args="16:30")
    await main.cmd_report_time(msg, cmd)
    assert db.get_report_time() == (16, 30)
    reports = fake.sent_messages(REPORT_CHAT_ID)
    assert len(reports) == 1
    assert "На 31.12.2026 (МСК)" in reports[0]["text"]

    # Статус видит, что сегодня уже отправлено.
    msg, _ = admin_message("/report_status")
    await main.cmd_report_status(msg)
    assert "Статус: <b>включён</b>" in msg.last_text
    assert "сегодня автоотчёт уже отправлен" in msg.last_text
    assert "Цель отчёта: <b>завтра</b>" in msg.last_text

    # Повторное включение не создаёт дубль.
    msg, _ = admin_message("/report_on")
    await main.cmd_report_on(msg)
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 1

    # Выключение сохраняется в БД, ручной отчёт не затрагивается.
    msg, _ = admin_message("/report_off")
    await main.cmd_report_off(msg)
    assert db.report_enabled() is False
    assert "Автоотчёт выключен" in msg.last_text
    msg, _ = admin_message("/report_status")
    await main.cmd_report_status(msg)
    assert "Статус: <b>выключен</b>" in msg.last_text
    assert "сегодня автоотчёт не отправится (выключен)" in msg.last_text


async def test_auto_report_partial_send_resumes_without_duplicates(use_db, monkeypatch):
    db = use_db
    db.set_setting("report_enabled", "1")
    now = msk(2026, 12, 30, 16, 30)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    monkeypatch.setattr(
        main, "build_schedule_report", lambda db_obj, target: ["часть 1", "часть 2"]
    )

    # Первая часть уходит, на второй — временная ошибка Telegram.
    fake.plan(REPORT_CHAT_ID, "ok", RuntimeError("temporary network error"))
    assert await main.scheduled_report("scheduled") is False
    calls = fake.sent_messages(REPORT_CHAT_ID)
    assert [c["text"] for c in calls] == ["часть 1", "часть 2"]
    assert db.get_setting("last_auto_report_date") is None
    assert db.get_setting("auto_report_progress_date") == "2026-12-30"
    assert db.get_setting("auto_report_progress_chunks") == "1"

    # Повтор досылает только вторую часть и фиксирует успешную отправку.
    assert await main.scheduled_report("startup") is True
    calls2 = fake.sent_messages(REPORT_CHAT_ID)
    assert [c["text"] for c in calls2] == ["часть 1", "часть 2", "часть 2"]
    assert db.get_setting("last_auto_report_date") == "2026-12-30"
    assert db.get_setting("auto_report_progress_date") == ""
    assert db.get_setting("auto_report_progress_chunks") == "0"

    # После успешной отправки повторов нет.
    assert await main.scheduled_report("scheduled") is False
    assert len(fake.sent_messages(REPORT_CHAT_ID)) == 3


async def test_report_commands_admin_only(use_db, monkeypatch):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return (uid == 900 and chat_id == CHAT_ID) or (
            uid == 950 and chat_id == REPORT_CHAT_ID
        )

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)

    # Не-админ.
    msg, cmd = admin_message("/report_on", user_id=901)
    await main.cmd_report_on(msg)
    assert "только администраторам" in msg.last_text
    assert db.report_enabled() is False

    # Личный чат.
    private_msg = FakeMessage(
        text="/report_time 16:30",
        user=FakeUser(900, "admin", "Админ"),
        chat=FakeChat(900, ChatType.PRIVATE),
    )
    await main.cmd_report_time(private_msg, SimpleNamespace(args="16:30"))
    assert "только в основной или отчётной группе" in private_msg.last_text
    assert db.get_report_time() == (16, 30)

    # Админ отчётной группы может управлять автоотчётом.
    msg2, cmd2 = admin_message(
        "/report_time", args="17:15", user_id=950, chat_id=REPORT_CHAT_ID
    )
    await main.cmd_report_time(msg2, cmd2)
    assert db.get_report_time() == (17, 15)
    assert "17:15" in msg2.last_text


# ---------------------------------------------------------------------------
# Автоматическая сверка состава основной группы
# ---------------------------------------------------------------------------


async def test_scheduled_membership_sync_deactivates_left_and_keeps_others(
    use_db, monkeypatch
):
    db = use_db
    now = msk(2026, 12, 30, 11, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    base_now = msk(2026, 12, 29, 9, 0)
    db.register_telegram_user(3501, "stay", "Остаётся", None)
    fake.chat_members[(CHAT_ID, 3501)] = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    db.register_telegram_user(3502, "left", "Ушедший", None)
    db.replace_schedule(
        3502, [ParsedScheduleEntry(date(2026, 12, 31), "22:00", None)], now=base_now
    )
    fake.chat_members[(CHAT_ID, 3502)] = SimpleNamespace(status=ChatMemberStatus.LEFT)
    db.register_telegram_user(3503, "timeout", "Ошибка API", None)
    fake.chat_members[(CHAT_ID, 3503)] = RuntimeError("telegram timeout")
    db.register_telegram_user(3504, "restricted", "Ограниченный", None)
    fake.chat_members[(CHAT_ID, 3504)] = SimpleNamespace(
        status=ChatMemberStatus.RESTRICTED, is_member=True
    )

    assert await main.scheduled_membership_sync("scheduled") is True
    assert db.get_member(3501)["active"] == 1
    assert db.get_member(3502)["active"] == 0
    assert len(db.get_schedule(3502)) == 1
    assert db.get_member(3503)["active"] == 1
    assert db.get_member(3504)["active"] == 1
    assert db.get_setting("last_membership_sync_date") == "2026-12-30"
    history = db.get_action_history(user_id=3502)
    assert any(
        a["action"] == "member_leave" and "Автоматическая сверка состава" in a["details"]
        for a in history
    )

    # В тот же день повторно через Telegram не проверяем.
    fake.chat_members[(CHAT_ID, 3501)] = SimpleNamespace(status=ChatMemberStatus.LEFT)
    assert await main.scheduled_membership_sync("startup") is False
    assert db.get_member(3501)["active"] == 1

    # На следующий день сверка снова выполняется и убирает вышедшего.
    now = msk(2026, 12, 31, 11, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    assert await main.scheduled_membership_sync("scheduled") is True
    assert db.get_member(3501)["active"] == 0
    assert db.get_setting("last_membership_sync_date") == "2026-12-31"


async def test_startup_membership_sync_catchup_time_checks(use_db, monkeypatch):
    db = use_db
    now = msk(2026, 12, 30, 10, 0)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    db.register_telegram_user(3511, "left", "Ушедший", None)
    fake.chat_members[(CHAT_ID, 3511)] = SimpleNamespace(status=ChatMemberStatus.LEFT)

    # До 11:00 стартовая сверка не запускается.
    assert await main.startup_membership_sync_if_needed() is False
    assert db.get_member(3511)["active"] == 1

    # После 11:00 догоняет один раз.
    now = msk(2026, 12, 30, 11, 5)
    monkeypatch.setattr(main, "now_msk", lambda: now)
    assert await main.startup_membership_sync_if_needed() is True
    assert db.get_member(3511)["active"] == 0
    assert await main.startup_membership_sync_if_needed() is False
    assert await main.scheduled_membership_sync() is False
