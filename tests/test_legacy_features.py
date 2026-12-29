import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus, ChatType

import main
from fakes import FakeBot, FakeChat, FakeMessage, FakeUser, buttons, make_fsm_factory
from main import CHAT_ID, REPORT_CHAT_ID, TIMEZONE, ParsedScheduleEntry, ScheduleFlow

FIXED_NOW = datetime(2026, 12, 27, 18, 0, 0, tzinfo=TIMEZONE)


@pytest.fixture
def fixed_now(monkeypatch):
    monkeypatch.setattr(main, "now_msk", lambda: FIXED_NOW)
    return FIXED_NOW


@pytest.fixture
def fsm():
    return make_fsm_factory()


def _group_msg(user, chat_id=CHAT_ID, text="", args=""):
    msg = FakeMessage(
        text=text,
        user=user,
        chat=FakeChat(chat_id, ChatType.SUPERGROUP),
    )
    return msg


# ---------------------------------------------------------------------------
# Опросы и упоминания (старая логика)
# ---------------------------------------------------------------------------


async def test_publish_poll_records_run_consumes_template_and_blocks_repeat(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    db.exclude_target(username="karmatxs")
    db.set_template("Сбор на {date}", ["Буду", "Не буду"], remaining=1)

    assert await main.publish_poll("scheduled") is True
    polls = fake.sent_polls()
    assert len(polls) == 1
    poll = polls[0]
    assert poll["chat_id"] == CHAT_ID
    assert poll["question"] == "Сбор на 28.12.2026"
    assert poll["options"] == ["Буду", "Не буду"]
    assert poll["is_anonymous"] is False and poll["allows_multiple_answers"] is False

    run = db.get_run("2026-12-27")
    assert run is not None
    assert run["kind"] == "scheduled"
    assert run["poll_message_id"] == 500 and run["poll_id"] == "poll-1"
    assert run["reminder_sent"] == 0
    # Снимок вариантов сохранён в daily_runs и не зависит от возврата шаблона.
    assert json.loads(run["poll_options"]) == ["Буду", "Не буду"]
    # Временный шаблон на 1 использование вернулся к стандартному.
    assert db.get_template()["question"] == main.DEFAULT_QUESTION
    assert db.get_template()["remaining"] is None

    # Упоминания ушли в основную группу, исключённый не упомянут.
    mention_msgs = [c for c in fake.sent_messages(CHAT_ID) if "отметьтесь" in c["text"]]
    assert len(mention_msgs) == 1
    assert "@karmatxs" not in mention_msgs[0]["text"]
    assert "@lanxiik" in mention_msgs[0]["text"]

    # Повторная автоматическая публикация заблокирована (без сообщения).
    before = len(fake.calls)
    assert await main.publish_poll("scheduled") is False
    assert len(fake.calls) == before
    assert len(fake.sent_polls()) == 1
    # Ручная попытка с force=True сообщает, что опрос уже был.
    assert await main.publish_poll("manual", force=True) is False
    assert "уже публиковался" in fake.sent_messages(CHAT_ID)[-1]["text"]
    assert len(fake.sent_polls()) == 1


async def test_now_command_from_report_group_publishes_to_main_group(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    checked = []

    async def fake_is_admin(uid, chat_id):
        checked.append((uid, chat_id))
        return uid == 950 and chat_id == REPORT_CHAT_ID

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(950, "repadmin", "Реадмин")
    msg = _group_msg(admin, chat_id=REPORT_CHAT_ID, text="/now")
    await main.cmd_now(msg)
    assert checked == [(950, REPORT_CHAT_ID)]
    assert len(fake.sent_polls()) == 1
    assert fake.sent_polls()[0]["chat_id"] == CHAT_ID
    assert fake.sent_messages(REPORT_CHAT_ID) == []
    # Админ отчётной группы не становится активным участником основной.
    assert db.get_member(950)["active"] == 0

    # Не-админ отчётной группы не может запустить опрос.
    msg2 = _group_msg(FakeUser(951, "notadmin", "Неадмин"), chat_id=REPORT_CHAT_ID, text="/now")
    await main.cmd_now(msg2)
    assert "только администраторам" in msg2.last_text
    assert len(fake.sent_polls()) == 1


async def test_edit_template_dialog_admin_only(use_db, monkeypatch, fsm):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(900, "admin", "Админ")
    state = fsm(900)

    msg = _group_msg(admin, text="/edit 2")
    await main.cmd_edit(msg, SimpleNamespace(args="2"), state)
    assert await state.get_state() == main.EditTemplate.waiting_for_template.state
    assert "новый шаблон" in msg.last_text and "на 2 публикации" in msg.last_text

    # Слишком мало строк — понятная ошибка, состояние сохраняется.
    bad = _group_msg(admin, text="Заголовок\nОдин вариант")
    await main.receive_template(bad, state)
    assert "от 2 до 10 вариантов" in bad.last_text
    assert await state.get_state() == main.EditTemplate.waiting_for_template.state

    good = _group_msg(admin, text="Новый сбор на {date}\nБуду\nНе смогу\nОпоздаю")
    await main.receive_template(good, state)
    assert "Шаблон сохранён на 2 публикации(й)" in good.last_text
    assert await state.get_state() is None
    tpl = db.get_template()
    assert tpl["question"] == "Новый сбор на {date}"
    assert tpl["options"] == ["Буду", "Не смогу", "Опоздаю"]
    assert tpl["remaining"] == 2

    # /edit reset возвращает стандартный шаблон.
    reset_msg = _group_msg(admin, text="/edit reset")
    await main.cmd_edit(reset_msg, SimpleNamespace(args="reset"), state)
    assert db.get_template()["question"] == main.DEFAULT_QUESTION
    assert db.get_template()["remaining"] is None

    # Не-админ не может менять шаблон.
    na = _group_msg(FakeUser(901, "user", "Юзер"), text="/edit 2")
    await main.cmd_edit(na, SimpleNamespace(args="2"), state)
    assert "только администраторам" in na.last_text
    assert db.get_template()["question"] == main.DEFAULT_QUESTION


# ---------------------------------------------------------------------------
# Напоминания о голосовании (старая логика)
# ---------------------------------------------------------------------------


async def test_reminder_skips_excluded_and_voters_and_sends_once(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    db.exclude_target(username="karmatxs")
    db.set_setting("reminder_enabled", "1")
    db.set_setting("reminder_time", "17:25")
    voter = FakeUser(9001, "voter_user", "Голосующий")
    nonvoter = FakeUser(9002, "nonvoter", "Неголосовавший")
    db.register_telegram_user(voter.id, voter.username, voter.first_name)
    db.register_telegram_user(nonvoter.id, nonvoter.username, nonvoter.first_name)
    await main.on_poll_answer(SimpleNamespace(poll_id="poll-1", option_ids=[0], user=voter))
    db.record_run("2026-12-27", "scheduled", 500, "poll-1")

    assert await main.send_reminder_for_today(reason="test") is True
    messages = fake.sent_messages(CHAT_ID)
    text = "\n".join(m["text"] for m in messages)
    assert "ещё не проголосовали" in text
    assert "@nonvoter" in text
    assert "@voter_user" not in text and "Голосующий" not in text
    assert "@karmatxs" not in text
    assert db.get_run("2026-12-27")["reminder_sent"] == 1

    # Повторный запуск ничего не отправляет.
    before = len(fake.calls)
    assert await main.send_reminder_for_today(reason="repeat") is False
    assert len(fake.calls) == before

    # Если функция выключена — тоже не отправляет.
    db.set_setting("reminder_enabled", "0")
    assert await main.send_reminder_for_today(reason="disabled") is False


async def test_reminder_releases_claim_on_send_failure(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    db.set_setting("reminder_enabled", "1")
    db.set_setting("reminder_time", "17:25")
    db.record_run("2026-12-27", "scheduled", 500, "poll-1")
    fake.plan(CHAT_ID, RuntimeError("telegram timeout"))
    assert await main.send_reminder_for_today(reason="fail") is False
    assert db.get_run("2026-12-27")["reminder_sent"] == 0
    # Повторная попытка после восстановления связи проходит.
    assert await main.send_reminder_for_today(reason="retry") is True
    assert db.get_run("2026-12-27")["reminder_sent"] == 1
    assert len(fake.sent_messages(CHAT_ID)) >= 1


async def test_reminder_too_early_or_no_poll_or_skipped(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)
    db.set_setting("reminder_enabled", "1")
    db.set_setting("reminder_time", "19:00")  # позже текущего времени 18:00
    db.record_run("2026-12-27", "scheduled", 500, "poll-1")
    assert await main.send_reminder_for_today(reason="early") is False
    assert fake.sent_messages(CHAT_ID) == []
    # Если сегодня опрос пропущен — напоминания нет.
    db.set_setting("reminder_time", "17:25")
    db.record_run("2026-12-27", "skipped", 0)
    assert await main.send_reminder_for_today(reason="skipped") is False
    assert fake.sent_messages(CHAT_ID) == []


# ---------------------------------------------------------------------------
# Участники: /forget, /cleanup
# ---------------------------------------------------------------------------


async def test_forget_and_cleanup_deactivate_without_deleting_schedule(use_db, monkeypatch, fixed_now):
    db = use_db
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return uid == 900

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(900, "admin", "Админ")
    user = FakeUser(9101, "cleanup_user", "Уходящий")
    db.register_telegram_user(user.id, user.username, user.first_name)
    db.replace_schedule(user.id, [ParsedScheduleEntry(fixed_now.date(), "22:00", None)], now=fixed_now)
    assert db.get_member(user.id)["active"] == 1

    # /forget мягко деактивирует, график и запись сохраняются.
    forget_msg = _group_msg(admin, text="/forget @cleanup_user")
    await main.cmd_forget(forget_msg, SimpleNamespace(args="@cleanup_user"))
    assert "убран(а) из списка упоминаний" in forget_msg.last_text
    assert db.get_member(user.id)["active"] == 0
    assert len(db.get_schedule(user.id)) == 1

    # Вернулся -> снова активен с тем же графиком.
    db.register_telegram_user(user.id, user.username, user.first_name, source="group_message")
    assert db.get_member(user.id)["active"] == 1
    assert len(db.get_schedule(user.id)) == 1

    # /cleanup проверяет активных пользователей с Telegram ID через Telegram API.
    fake.chat_members[(CHAT_ID, 900)] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
    fake.chat_members[(CHAT_ID, user.id)] = SimpleNamespace(status=ChatMemberStatus.LEFT)
    cleanup_msg = _group_msg(admin, text="/cleanup")
    await main.cmd_cleanup(cleanup_msg)
    text = cleanup_msg.last_text
    assert "Отмечено неактивными (вышли или исключены): 1" in text
    assert "Записи, графики и история не удаляются физически" in text
    assert db.get_member(user.id)["active"] == 0
    assert len(db.get_schedule(user.id)) == 1
    assert any(a["action"] == "member_leave" for a in db.get_action_history(user_id=user.id))


# ---------------------------------------------------------------------------
# Понятные сообщения при ошибках SQLite
# ---------------------------------------------------------------------------


async def test_db_errors_in_admin_commands_return_friendly_messages(use_db, monkeypatch, fixed_now):
    fake = FakeBot()
    monkeypatch.setattr(main, "bot", fake)

    async def fake_is_admin(uid, chat_id):
        return True

    monkeypatch.setattr(main, "is_chat_admin", fake_is_admin)
    admin = FakeUser(930, "dbadmin", "Админ БД")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    for attr in (
        "already_ran",
        "record_run",
        "get_template",
        "get_run",
        "get_reminder_time",
        "reminder_enabled",
        "list_excluded",
        "list_members",
        "is_excluded",
        "get_action_history",
        "set_setting",
    ):
        monkeypatch.setattr(use_db, attr, boom)
    monkeypatch.setattr(main, "build_schedule_report", boom)

    async def check(handler, msg, *args):
        await handler(msg, *args)
        assert "ошибки базы данных" in msg.last_text, msg.last_text

    await check(main.cmd_skip, _group_msg(admin, text="/skip"))
    await check(main.cmd_preview, _group_msg(admin, text="/preview"))
    await check(main.cmd_status, _group_msg(admin, text="/status"))
    await check(main.cmd_excluded, _group_msg(admin, text="/excluded"))
    await check(main.cmd_members, _group_msg(admin, text="/members"))
    await check(main.cmd_reminder_on, _group_msg(admin, text="/reminder_on"))
    await check(main.cmd_reminder_off, _group_msg(admin, text="/reminder_off"))
    await check(main.cmd_reminder_status, _group_msg(admin, text="/reminder_status"))
    await check(
        main.cmd_reminder_time,
        _group_msg(admin, text="/reminder_time 18:00"),
        SimpleNamespace(args="18:00"),
    )
    await check(
        main.cmd_schedule_report,
        _group_msg(admin, text="/schedule_report завтра"),
        SimpleNamespace(args="завтра"),
    )
    await check(
        main.cmd_history,
        _group_msg(admin, text="/history"),
        SimpleNamespace(args=""),
    )
    # Ни одна команда не должна была ничего отправить в чат/отчётную группу.
    assert fake.sent_messages(CHAT_ID) == []
    assert fake.sent_messages(REPORT_CHAT_ID) == []
